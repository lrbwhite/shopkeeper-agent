"""
字段召回节点

负责根据关键词从字段向量知识库中召回候选字段
它解决的是“用户问题可能对应哪些数据库字段”的问题
本章的主线是：读取上游字段词表 -> Embedding -> Qdrant 相似度检索 -> 按字段聚合取最高分 -> top-k 截断
"""

from langgraph.runtime import Runtime

from app.agent.context import DataAgentContext
from app.agent.state import DataAgentState
from app.conf.app_config import app_config
from app.core.log import logger
from app.repositories.qdrant.column_qdrant_repository import ColumnHit


async def recall_column(state: DataAgentState, runtime: Runtime[DataAgentContext]):
    """召回和用户问题语义相关的字段元数据"""

    writer = runtime.stream_writer
    step = "召回字段信息"
    writer({"type": "progress", "step": step, "status": "running"})

    try:
        # 字段召回优先只用扩展词：基础词（如“商品”）单独检索会把泛化字段顶到高分，
        # 真正的目标字段反而被挤出截断线；扩展词为空时才退回基础词兜底
        keywords = sorted(set(state["column_keywords"])) or sorted(set(state["keywords"]))
        # context 保存外部运行时工具：向量仓储和 Embedding 客户端
        column_qdrant_repository = runtime.context["column_qdrant_repository"]
        embedding_client = runtime.context["embedding_client"]

        # 关键词一次性批量向量化，把 N 次串行 embedding 调用压缩成 1 次
        embeddings = await embedding_client.aembed_documents(keywords)
        # 仓储内部按配置的并发上限并行检索，返回顺序与关键词顺序一致
        result_groups = await column_qdrant_repository.search_many(
            embeddings, score_threshold=app_config.recall.column_score_threshold
        )

        # 同一字段会以名称 描述 别名等多个视角入库，这里按字段 id 只保留最高分
        best_hits: dict[str, ColumnHit] = {}
        for current_hits in result_groups:
            for hit in current_hits:
                current = best_hits.get(hit.column_info.id)
                if current is None or hit.score > current.score:
                    best_hits[hit.column_info.id] = hit

        # 多个关键词的结果合并后统一按分数排序再截断，避免候选数随关键词数量线性膨胀
        ranked_hits = sorted(
            best_hits.values(), key=lambda hit: hit.score, reverse=True
        )
        retrieved_column_infos = [
            hit.column_info for hit in ranked_hits[: app_config.recall.column_top_k]
        ]
        logger.info(
            f"字段召回：命中 {len(ranked_hits)} 个候选，"
            f"截断后保留 {len(retrieved_column_infos)} 个"
        )

        writer({"type": "progress", "step": step, "status": "success"})
        return {"retrieved_column_infos": retrieved_column_infos}
    except Exception as e:
        logger.error(f"{step} failed: {e}")
        writer({"type": "progress", "step": step, "status": "error"})
        raise
