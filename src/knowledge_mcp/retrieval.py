"""Request-time model selection and optional reranking."""

from collections import Counter
from typing import Mapping

from .qdrant_store import KnowledgeStore
from .reranker import LocalReranker, RerankError
from .search import SearchRequest, SearchResult
from .vault_config import RetrievalConfig


def _resolve_retrieval_config(
    stores: Mapping[str, KnowledgeStore],
    retrieval_config: RetrievalConfig | None,
) -> RetrievalConfig:
    if retrieval_config is not None:
        return retrieval_config
    for store in stores.values():
        settings = getattr(store, "settings", None)
        vault_config = getattr(settings, "vault_config", None)
        if vault_config is not None and isinstance(getattr(vault_config, "retrieval", None), RetrievalConfig):
            return vault_config.retrieval
    return RetrievalConfig()


class MultiModelStore:
    def __init__(
        self,
        stores: Mapping[str, KnowledgeStore],
        reranker: LocalReranker | None = None,
        *,
        retrieval_config: RetrievalConfig | None = None,
    ):
        self.stores = dict(stores)
        self.reranker = reranker or LocalReranker()
        self.retrieval_config = _resolve_retrieval_config(self.stores, retrieval_config)

    async def hybrid_search(self, request: SearchRequest) -> list[SearchResult]:
        if request.embedding_model not in self.stores:
            raise ValueError(
                f"Unsupported embedding_model: {request.embedding_model!r}; configured: {sorted(self.stores)}"
            )
        candidates = await self.stores[request.embedding_model].hybrid_candidates(request)
        applied, error_code = False, None
        if request.rerank and candidates:
            try:
                candidates = await self.reranker.rerank(
                    request.query, candidates[: self.retrieval_config.rerank_candidates]
                )
                applied = True
            except RerankError as error:
                error_code = error.code
        counts = Counter()
        results = []
        for candidate in candidates:
            if counts[candidate.source_path] >= self.retrieval_config.max_chunks_per_source:
                continue
            counts[candidate.source_path] += 1
            results.append(candidate.model_copy(update={
                "rerank_requested": request.rerank,
                "rerank_applied": applied,
                "rerank_error": error_code,
            }))
            if len(results) >= request.limit:
                break
        return results
