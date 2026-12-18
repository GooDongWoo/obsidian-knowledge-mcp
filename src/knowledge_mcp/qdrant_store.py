"""Local Qdrant schema, safe generation writes, and filtered hybrid retrieval."""

from collections import Counter
from dataclasses import asdict, dataclass, field
import json
from typing import Mapping, Sequence
from uuid import NAMESPACE_URL, uuid5

from qdrant_client import AsyncQdrantClient, models

from .config import Settings, normalize_local_qdrant_url
from .documents import Chunk
from .embedding_protocol import EmbeddingProvider
from .search import SearchRequest, SearchResult, search_filter, usable_embedding_text
from .vault_config import VaultConfig


BM25_OPTIONS = {"tokenizer": "multilingual", "language": "none"}
PAYLOAD_INDEXES = {
    "source_path": models.PayloadSchemaType.KEYWORD,
    "created_at": models.PayloadSchemaType.DATETIME,
    "modified_at": models.PayloadSchemaType.DATETIME,
    "document_type": models.PayloadSchemaType.KEYWORD,
    "file_type": models.PayloadSchemaType.KEYWORD,
    "security_level": models.PayloadSchemaType.KEYWORD,
    "generation": models.PayloadSchemaType.KEYWORD,
}


@dataclass
class CollectionInventory:
    """One paged snapshot, maintained after successful writes by the locked writer."""

    generations: dict[tuple[str | None, str | None], set[str | int]] = field(default_factory=dict)

    def matches(self, source_path: str, generation: str, point_count: int, point_ids: Sequence[str] = ()) -> bool:
        actual = self.generations.get((source_path, generation), set())
        return len(actual) == point_count and (not point_ids or {str(point_id) for point_id in actual} == set(point_ids))

    def remove(self, source_path: str) -> None:
        for key in list(self.generations):
            if key[0] == source_path:
                del self.generations[key]

    def replace(self, source_path: str, generation: str, point_ids: Sequence[str]) -> None:
        self.remove(source_path)
        self.generations[source_path, generation] = set(point_ids)


class KnowledgeStore:
    def __init__(self, settings: Settings, embedding_provider: EmbeddingProvider):
        normalized_url = normalize_local_qdrant_url(settings.qdrant_url)
        self.settings = settings
        self.embedding_provider = embedding_provider
        self.vault_id = uuid5(NAMESPACE_URL, str(settings.vault_root.resolve()).casefold())
        # This client flag delegates Document inference to our localhost server.
        # It does not select a cloud endpoint or perform client-side BM25.
        self.client = AsyncQdrantClient(url=normalized_url, cloud_inference=True)

    def _vault_config(self) -> VaultConfig:
        return self.settings.vault_config or VaultConfig.default()

    async def ensure_schema(self) -> None:
        name = self.settings.collection_name
        bm25_options = self._vault_config().retrieval.bm25_options()
        metadata = {
            "schema_version": 1, "vault_id": str(self.vault_id),
            "dense_model": self.settings.dense_model,
            "bm25_model": "qdrant/bm25", "bm25_options": bm25_options,
        }
        vector_size = self.embedding_provider.get_vector_size()
        if isinstance(vector_size, bool) or not isinstance(vector_size, int) or vector_size < 1:
            raise ValueError(f"Dense model must report a positive integer vector dimension, got {vector_size!r}")
        if not await self.client.collection_exists(name):
            await self.client.create_collection(
                name, vectors_config={"dense": models.VectorParams(size=vector_size, distance=models.Distance.COSINE)},
                sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
                metadata=metadata,
            )
        info = await self.client.get_collection(name)
        vectors = info.config.params.vectors
        sparse = info.config.params.sparse_vectors
        if (
            not isinstance(vectors, dict) or set(vectors) != {"dense"}
            or vectors["dense"].size != vector_size or vectors["dense"].distance != models.Distance.COSINE
            or not sparse or set(sparse) != {"bm25"} or sparse["bm25"].modifier != models.Modifier.IDF
            or info.config.metadata != metadata
        ):
            raise ValueError("Qdrant schema mismatch; reindex into a new versioned collection")
        for field, expected in PAYLOAD_INDEXES.items():
            existing = info.payload_schema.get(f"metadata.{field}")
            if existing and existing.data_type != expected:
                raise ValueError("Qdrant payload index mismatch; reindex into a new versioned collection")
        for field, expected in PAYLOAD_INDEXES.items():
            if f"metadata.{field}" not in info.payload_schema:
                await self.client.create_payload_index(name, f"metadata.{field}", expected, wait=True)

    async def replace_generation(
        self, source_path: str, generation: str, chunks: Sequence[Chunk], *, file_hash: str,
    ) -> list[str]:
        """Caller holds index_lock and commits the manifest after this returns.

        file_hash identifies source bytes. Generation identifies the complete,
        immutable indexing inputs, including metadata, configuration, parser/
        chunker schema and model identity; callers must change it when any input
        changes. Parsing and all dense embeddings finish before any write.
        A failed upsert never triggers old-point deletion.
        """
        if not source_path or not generation or not file_hash:
            raise ValueError("source_path, generation and file_hash are required")
        if any(c.source_path != source_path or c.security_level not in {"public", "private"} for c in chunks):
            raise ValueError("chunks must belong to the source and have a valid security level")
        indexes = [c.chunk_index for c in chunks]
        if len(set(indexes)) != len(indexes) or any(i < 0 for i in indexes):
            raise ValueError("chunk indexes must be unique and non-negative")
        if not chunks:
            await self.delete_source(source_path)
            return []
        embeddings = await self.embedding_provider.embed_documents([c.embedding_text for c in chunks])
        if len(embeddings) != len(chunks):
            raise ValueError("embedding provider did not return every chunk")
        vector_size = self.embedding_provider.get_vector_size()
        if isinstance(vector_size, bool) or not isinstance(vector_size, int) or vector_size < 1:
            raise ValueError(f"Dense model must report a positive integer vector dimension, got {vector_size!r}")
        bm25_options = self._vault_config().retrieval.bm25_options()
        points = []
        for chunk, dense in zip(chunks, embeddings):
            if len(dense) != vector_size:
                raise ValueError("embedding vector dimension mismatch")
            point_id = str(uuid5(self.vault_id, json.dumps([source_path, generation, chunk.chunk_index], ensure_ascii=False)))
            metadata = asdict(chunk)
            embedding_text = metadata.pop("embedding_text")
            document = metadata.pop("document")
            metadata.update(generation=generation, file_hash=file_hash)
            payload = {"document": document, "embedding_text": embedding_text, "metadata": metadata}
            points.append(models.PointStruct(id=point_id, payload=payload, vector={
                "dense": dense,
                "bm25": models.Document(text=document, model="qdrant/bm25", options=bm25_options),
            }))
        BATCH_SIZE = 64
        for i in range(0, len(points), BATCH_SIZE):
            await self.client.upsert(self.settings.collection_name, points[i:i + BATCH_SIZE], wait=True)
        await self.client.delete(self.settings.collection_name, models.FilterSelector(filter=models.Filter(
            must=[_match("source_path", source_path)],
            must_not=[models.HasIdCondition(has_id=[point.id for point in points])],
        )), wait=True)
        return [str(point.id) for point in points]

    async def delete_source(self, source_path: str) -> None:
        await self.client.delete(self.settings.collection_name, models.FilterSelector(
            filter=models.Filter(must=[_match("source_path", source_path)]),
        ), wait=True)

    async def generation_matches(
        self, source_path: str, generation: str, point_count: int,
        point_ids: Sequence[str] = (),
    ) -> bool:
        """Check generation count and, when available, its exact point IDs."""
        result = await self.client.count(
            self.settings.collection_name,
            count_filter=models.Filter(must=[_match("source_path", source_path), _match("generation", generation)]),
            exact=True,
        )
        if result.count != point_count:
            return False
        if not point_ids:
            return True
        points, _ = await self.client.scroll(
            self.settings.collection_name,
            scroll_filter=models.Filter(must=[_match("source_path", source_path), _match("generation", generation)]),
            limit=max(point_count, 1), with_payload=False, with_vectors=False,
        )
        return {str(point.id) for point in points} == set(point_ids)

    async def collection_inventory(self) -> CollectionInventory:
        """Read only IDs and generation metadata once per page, without vectors/bodies."""
        inventory = CollectionInventory()
        offset = None
        while True:
            points, offset = await self.client.scroll(
                self.settings.collection_name, offset=offset, limit=256,
                with_payload=["metadata.source_path", "metadata.generation"], with_vectors=False,
            )
            for point in points:
                metadata = (point.payload or {}).get("metadata", {})
                path = metadata.get("source_path")
                generation = metadata.get("generation")
                key = (path if isinstance(path, str) else None, generation if isinstance(generation, str) else None)
                inventory.generations.setdefault(key, set()).add(point.id)
            if offset is None:
                break
        return inventory

    async def cleanup_orphans(
        self, completed_generations: Mapping[str, str], *, inventory: CollectionInventory | None = None,
    ) -> None:
        """Remove uncommitted points; the locked writer may reuse its updated snapshot."""
        if inventory is None:
            inventory = await self.collection_inventory()
        orphans = [point_id for (path, generation), point_ids in inventory.generations.items()
                   if path not in completed_generations or generation != completed_generations[path]
                   for point_id in point_ids]
        for start in range(0, len(orphans), 256):
            await self.client.delete(self.settings.collection_name,
                                     models.PointIdsList(points=orphans[start:start + 256]), wait=True)

    async def hybrid_candidates(self, request: SearchRequest) -> list[SearchResult]:
        """Return up to rerank_candidates filtered RRF candidates before source limits or reranking."""
        vault_config = self._vault_config()
        retrieval = vault_config.retrieval
        bm25_options = retrieval.bm25_options()
        filters = search_filter(request, tzinfo=vault_config.metadata.tzinfo)
        dense = await self.embedding_provider.embed_query(request.query)
        response = await self.client.query_points(
            self.settings.collection_name,
            prefetch=[
                models.Prefetch(query=dense, using="dense", filter=filters, limit=retrieval.prefetch_limit),
                models.Prefetch(
                    query=models.Document(text=request.query, model="qdrant/bm25", options=bm25_options),
                    using="bm25", filter=filters, limit=retrieval.prefetch_limit,
                ),
            ],
            query=models.FusionQuery(fusion=models.Fusion.RRF), query_filter=filters,
            limit=retrieval.rerank_candidates, with_payload=True,
        )
        candidates = []
        for point in response.points:
            payload = point.payload or {}
            metadata = dict(payload.get("metadata") or {})
            raw_code_blocks = metadata.pop("code_blocks", None)
            code_blocks = (
                [item for item in raw_code_blocks if isinstance(item, str) and item.strip()]
                if isinstance(raw_code_blocks, list)
                else []
            )
            raw_related = metadata.pop("related_links_lines", None)
            related_links_lines = (
                raw_related if isinstance(raw_related, str) and raw_related.strip() else None
            )
            candidates.append(SearchResult(
                point_id=str(point.id),
                document=payload["document"],
                embedding_text=usable_embedding_text(payload.get("embedding_text")),
                score=point.score,
                code_blocks=code_blocks,
                related_links_lines=related_links_lines,
                **metadata,
            ))
        return candidates

    async def hybrid_search(self, request: SearchRequest) -> list[SearchResult]:
        max_chunks_per_source = self._vault_config().retrieval.max_chunks_per_source
        results = []
        source_counts = Counter()
        for candidate in await self.hybrid_candidates(request):
            source = candidate.source_path
            if source_counts[source] >= max_chunks_per_source:
                continue
            source_counts[source] += 1
            results.append(candidate)
            if len(results) >= request.limit:
                break
        return results


def _match(field: str, value: str) -> models.FieldCondition:
    return models.FieldCondition(key=f"metadata.{field}", match=models.MatchValue(value=value))
