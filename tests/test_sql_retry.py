"""
SQL 校验失败 → 修正 → 超限降级 的最小回归测试

不依赖 LLM 与真实数据库，注入假的 dw_mysql_repository，只验证三件事：
1. validate_sql 节点真的调用了仓库的校验逻辑，防止再次塞入硬编码 raise 的调试代码
2. 校验失败时不误发 success 进度事件
3. after_validate 条件边按重试次数正确路由
"""

import os
import unittest

# 配置加载依赖这些环境变量，给占位值即可，测试全程不发起网络调用
os.environ.setdefault("MYSQL_PASSWORD", "test")
os.environ.setdefault("MYSQL_ROOT_PASSWORD", "test")
os.environ.setdefault("EMBEDDING_API_KEY", "test")
os.environ.setdefault("QDRANT_API_KEY", "test")
os.environ.setdefault("LLM_API_KEY", "test")
os.environ.setdefault("LLM_BASE_URL", "http://localhost")

from app.agent.graph import MAX_SQL_RETRY, after_validate
from app.agent.nodes.validate_sql import validate_sql

STEP = "校验SQL"


class FakeDWRepository:
    """记录 validate 调用，并可指定校验失败"""

    def __init__(self, error: Exception | None = None):
        self.error = error
        self.validated: list[str] = []

    async def validate(self, sql: str) -> None:
        self.validated.append(sql)
        if self.error is not None:
            raise self.error


class FakeRuntime:
    """LangGraph Runtime 的最小替身：只需要 context 与 stream_writer"""

    def __init__(self, context: dict):
        self.context = context
        self.events: list[dict] = []
        self.stream_writer = self.events.append


class ValidateSqlNodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_valid_sql_returns_no_error(self):
        repo = FakeDWRepository()
        runtime = FakeRuntime({"dw_mysql_repository": repo})

        result = await validate_sql({"sql": "select 1"}, runtime)

        self.assertEqual(result, {"error": None})
        self.assertEqual(repo.validated, ["select 1"])
        self.assertIn(
            {"type": "progress", "step": STEP, "status": "success"}, runtime.events
        )

    async def test_invalid_sql_returns_error_and_marks_step_failed(self):
        repo = FakeDWRepository(error=RuntimeError("Unknown column 'x' in 'field list'"))
        runtime = FakeRuntime({"dw_mysql_repository": repo})

        result = await validate_sql({"sql": "select x from t"}, runtime)

        self.assertEqual(result, {"error": "Unknown column 'x' in 'field list'"})
        self.assertEqual(repo.validated, ["select x from t"])
        self.assertIn(
            {"type": "progress", "step": STEP, "status": "error"}, runtime.events
        )
        self.assertFalse(any(event["status"] == "success" for event in runtime.events))


class AfterValidateTests(unittest.TestCase):
    def test_validated_sql_goes_to_run_sql(self):
        self.assertEqual(after_validate({"error": None}), "run_sql")

    def test_error_with_retry_budget_goes_to_correct_sql(self):
        self.assertEqual(after_validate({"error": "boom"}), "correct_sql")
        self.assertEqual(after_validate({"error": "boom", "retry_count": 0}), "correct_sql")
        self.assertEqual(
            after_validate({"error": "boom", "retry_count": MAX_SQL_RETRY - 1}),
            "correct_sql",
        )

    def test_error_without_retry_budget_goes_to_failure_exit(self):
        self.assertEqual(
            after_validate({"error": "boom", "retry_count": MAX_SQL_RETRY}),
            "handle_sql_failure",
        )
        self.assertEqual(
            after_validate({"error": "boom", "retry_count": MAX_SQL_RETRY + 5}),
            "handle_sql_failure",
        )


if __name__ == "__main__":
    unittest.main()
