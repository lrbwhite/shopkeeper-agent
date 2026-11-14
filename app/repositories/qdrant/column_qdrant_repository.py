"""
字段向量仓储

管理字段向量集合并把已经准备好的 point 批量写入 Qdrant

Service 层负责决定一个字段要拆成哪些 point
Repository 只关心集合存在和向量点如何稳定落库
"""

import asyncio
from dataclasses import dataclass

from qdrant_client import AsyncQdrantClient
from qdrant_client.http.models import PointStruct
from qdrant_client.models import Distance, PointIdsList, VectorParams

from app.conf.app_config import app_config
from app.entities.column_info import ColumnInfo
from app.repositories.qdrant.retry import with_transport_retry


@dataclass
class ColumnHit:
    """带相似度分数的字段命中，供召回节点按字段聚合与截断"""

    column_info: ColumnInfo
    score: float


class ColumnQdrantRepository:
    """负责字段向量集合的创建 写入和基础检索"""

    collection_name = "column_info_collection"

    def __init__(self, client: AsyncQdrantClient):
        self.client = client

    async def ensure_collection(self):
        """确保字段向量集合存在，并按配置中的维度初始化"""
        if not await self.client.collection_exists(self.collection_name):
            await self.client.create_collection(
                collection_name=self.collection_name,
                vectors_config=VectorParams(
                    size=app_config.qdrant.embedding_size, distance=Distance.COSINE
                ),
            )

    async def reconcile(self, keep_ids: set[str]) -> int:
        """删除不属于本次构建结果的向量点，返回值被删除的点数"""
        existing_ids: list[str] = []
        offset = None
        while True:
            points, offset = await self.client.scroll(
                collection_name=self.collection_name,
                limit=100,
                offset=offset,
                with_payload=False,
                with_vectors=False,
            )
            existing_ids.extend(str(point.id) for point in points)
            if offset is None:
                break

        stale_ids = [point_id for point_id in existing_ids if point_id not in keep_ids]
        if stale_ids:
            await self.client.delete(
                collection_name=self.collection_name,
                points_selector=PointIdsList(points=stale_ids),
            )
        return len(stale_ids)

    async def upsert(
        self,
        ids: list[str],
        embeddings: list[list[float]],
        payloads: list[dict],
        batch_size: int = 10,
    ):
        """分批 upsert 字段向量点，避免一次提交过多 point"""
        points: list[PointStruct] = [
            PointStruct(id=id, vector=embedding, payload=payload)
            for id, embedding, payload in zip(ids, embeddings, payloads)
        ]
        for i in range(0, len(points), batch_size):
            await self.client.upsert(
                collection_name=self.collection_name, points=points[i : i + batch_size]
            )

    async def search(
        self, embedding: list[float], score_threshold: float = 0.6, limit: int = 20
    ) -> list[ColumnHit]:
        """按向量相似度检索字段元数据，并保留相似度分数"""
        result = await with_transport_retry(
            lambda: self.client.query_points(
                collection_name=self.collection_name,
                query=embedding,
                limit=limit,
                score_threshold=score_threshold,
            ),
            action="字段向量检索",
        )
        # Qdrant 只保存字段元数据 payload，业务层继续使用 ColumnInfo；
        # 分数留在命中结果里，上游才能按字段聚合和截断
        return [
            ColumnHit(column_info=ColumnInfo(**point.payload), score=point.score)
            for point in result.points
        ]

    async def search_many(
        self,
        embeddings: list[list[float]],
        score_threshold: float = 0.6,
        limit: int = 20,
    ) -> list[list[ColumnHit]]:
        """按并发上限批量检索，返回顺序与传入向量顺序一致"""
        semaphore = asyncio.Semaphore(app_config.recall.max_concurrency)

        async def search_one(embedding: list[float]) -> list[ColumnHit]:
            # 并发数由配置控制，避免一次召回把 Qdrant Cloud 连接池打满
            async with semaphore:
                return await self.search(embedding, score_threshold, limit)

        return await asyncio.gather(
            *(search_one(embedding) for embedding in embeddings)
        )
