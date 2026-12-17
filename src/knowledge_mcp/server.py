"""Read-only FastMCP application for the local knowledge collection."""

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.tools import ToolResult
from mcp.types import TextContent

from .auth import current_auth_identity
from .config import Settings
from .state import OperationLog, run_blocking
from .vault_config import VaultConfig


@dataclass(slots=True)
class KnowledgeApplication:
    settings: Settings
    store: Any
    operation_log: OperationLog | None
    mcp: FastMCP
    runtime_status: dict[str, Any] | None = None
    indexers: dict[str, Any] = field(default_factory=dict)
    index_snapshot: dict[str, Any] = field(default_factory=dict)
    daemon_runtime: Any = None
    auth_store: Any = None
    login_rate_limiter: Any = None
    runtime_settings_store: Any = None
    query_logger: Any = None
    error_logger: Any = None

    def _vault_config(self) -> VaultConfig:
        return getattr(self.settings, "vault_config", None) or VaultConfig.default()

    async def find(
        self,
        *,
        query: str,
        document_type: list[str] | None = None,
        file_type: list[str] | None = None,
        created_from: Any = None,
        created_to: Any = None,
        modified_from: Any = None,
        modified_to: Any = None,
        include_private: bool = False,
        limit: int | None = None,
        embedding_model: Literal["dragonkue/BGE-m3-ko"] | None = None,
        rerank: bool = True,
        transport: str = "mcp",
    ) -> list[dict[str, Any]]:
        from .search import SearchRequest, SearchResult

        if self.runtime_status is not None:
            state = self.runtime_status["state"]
            if state == "indexing":
                raise ToolError("Index is indexing; retry shortly. 인덱싱 중, 잠시 후 재시도하세요.")
            if self.store is None:
                if state == "error":
                    raise ToolError("Initialization failed; inspect knowledge-index-status.")
                raise ToolError("Server is starting; retry shortly.")

        retrieval = self._vault_config().retrieval
        effective_limit = retrieval.default_limit if limit is None else limit
        request = SearchRequest.model_validate(
            {
                "query": query,
                "document_type": document_type,
                "file_type": file_type,
                "created_from": created_from,
                "created_to": created_to,
                "modified_from": modified_from,
                "modified_to": modified_to,
                "include_private": include_private,
                "limit": effective_limit,
                "embedding_model": self.settings.dense_model if embedding_model is None else embedding_model,
                "rerank": rerank,
            },
            context={"max_limit": retrieval.max_limit},
        )
        identity = current_auth_identity.get()
        client_label = identity.label if identity is not None else "local"
        token_id = identity.token_id if identity is not None else "local"
        raw_filters = {
            "document_type": request.document_type,
            "file_type": request.file_type,
            "created_from": request.created_from.isoformat() if request.created_from is not None else None,
            "created_to": request.created_to.isoformat() if request.created_to is not None else None,
            "modified_from": request.modified_from.isoformat() if request.modified_from is not None else None,
            "modified_to": request.modified_to.isoformat() if request.modified_to is not None else None,
            "include_private": request.include_private if request.include_private else None,
            "embedding_model": embedding_model,
        }
        filters = {key: value for key, value in raw_filters.items() if value is not None}

        started = time.perf_counter()
        try:
            results: list[SearchResult] = await self.store.hybrid_search(request)
        except Exception as exc:
            elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
            await run_blocking(
                self.operation_log.record_query,
                elapsed_ms=elapsed_ms,
                rerank_requested=request.rerank,
                error_code="search_failed",
            )
            if self.error_logger is not None:
                try:
                    await run_blocking(
                        self.error_logger.log_exception,
                        "find",
                        exc=exc,
                        client_label=client_label,
                        path=transport,
                    )
                    try:
                        setattr(exc, "_kmcp_error_logged", True)
                    except (AttributeError, TypeError):
                        pass
                except Exception:
                    pass
            if self.query_logger is not None:
                try:
                    await run_blocking(
                        self.query_logger.log_query,
                        client_label=client_label,
                        token_id=token_id,
                        transport=transport,
                        query=request.query,
                        filters=filters,
                        limit=request.limit,
                        rerank_requested=request.rerank,
                        rerank_applied=False,
                        result_count=0,
                        elapsed_ms=elapsed_ms,
                        error_code="search_failed",
                    )
                except Exception:
                    pass
            raise

        elapsed_ms = round((time.perf_counter() - started) * 1000, 3)
        rerank_applied = bool(results) and all(result.rerank_applied for result in results)
        error_code = next((result.rerank_error for result in results if result.rerank_error), None)
        await run_blocking(
            self.operation_log.record_query,
            results=results,
            rerank_requested=request.rerank,
            rerank_applied=rerank_applied,
            error_code=error_code,
            elapsed_ms=elapsed_ms,
        )
        if self.query_logger is not None:
            try:
                await run_blocking(
                    self.query_logger.log_query,
                    client_label=client_label,
                    token_id=token_id,
                    transport=transport,
                    query=request.query,
                    filters=filters,
                    limit=request.limit,
                    rerank_requested=request.rerank,
                    rerank_applied=rerank_applied,
                    result_count=len(results),
                    elapsed_ms=elapsed_ms,
                    error_code=error_code,
                )
            except Exception:
                pass
        return [result.model_dump() for result in results]

    async def status(self) -> dict[str, Any]:
        if self.runtime_status is not None:
            # Status must remain available even while SQLite/model setup or a
            # Qdrant request is blocked. The writer publishes completed results.
            return {
                "collection": self.settings.collection_name, "dense_model": self.settings.dense_model,
                "config_source": self._vault_config().config_source,
                **self.index_snapshot,
                **self.runtime_status,
                **self.embedding_status(),
                **self.reranker_status(),
                "progress": {model: dict(getattr(indexer, "progress", {}))
                             for model, indexer in self.indexers.items()},
            }
        return await self.read_index_status()

    @staticmethod
    def _embedding_status(provider: Any) -> dict[str, Any]:
        if provider is None:
            return {}
        result = {"embedding_precision_policy": getattr(provider, "precision_policy", None),
                  "embedding_effective_dtype": getattr(provider, "effective_dtype", None)}
        device = getattr(provider, "device", None)
        if device is not None:
            result["embedding_device"] = getattr(device, "value", str(device))
        return result

    def embedding_status(self) -> dict[str, Any]:
        """Refresh model facts without loading models or reading index storage."""
        if hasattr(self.store, "stores"):
            cached = self.index_snapshot.get("models", {})
            return {"models": {
                model: {**cached.get(model, {}),
                        **self._embedding_status(getattr(store, "embedding_provider", None))}
                for model, store in self.store.stores.items()
            }}
        return self._embedding_status(getattr(self.store, "embedding_provider", None))

    def reranker_status(self) -> dict[str, Any]:
        reranker = getattr(self.store, "reranker", None)
        if reranker is None:
            return {}
        return {"reranker": getattr(reranker, "status", {
            "model": reranker.model_name, "loaded": reranker.loaded,
            "device": getattr(reranker, "device", None), "last_fallback": None,
        })}

    async def read_index_status(self) -> dict[str, Any]:
        result = dict(await run_blocking(self.operation_log.index_status))
        result.update({
            "collection": self.settings.collection_name,
            "dense_model": self.settings.dense_model,
            "config_source": self._vault_config().config_source,
        })
        if hasattr(self.store, "stores"):
            models = {}
            for model_name, store in self.store.stores.items():
                collection = store.settings.collection_name
                details = {"collection": collection, "point_count": None}
                details.update(await run_blocking(self.operation_log.index_status, collection))
                details.update(self._embedding_status(store.embedding_provider))
                try:
                    async with asyncio.timeout(.25):
                        details["point_count"] = (await store.client.count(collection, exact=True)).count
                except Exception:
                    pass
                models[model_name] = details
            result["models"] = models
            model_statuses = [details.get("status") for details in models.values() if details.get("status")]
            if model_statuses:
                result["status"] = "completed" if all(status == "completed" for status in model_statuses) else "partial"
                result["error_code"] = next(
                    (details.get("error_code") for details in models.values() if details.get("error_code")), None
                )
            default_model = models.get(self.settings.dense_model)
            if default_model is not None:
                result.update({"collection": default_model["collection"],
                               "point_count": default_model["point_count"]})
            result.update(self.reranker_status())
            return result
        provider = getattr(self.store, "embedding_provider", None)
        result.update(self._embedding_status(provider))
        if hasattr(self.store, "client"):
            try:
                async with asyncio.timeout(.25):
                    count = await self.store.client.count(self.settings.collection_name, exact=True)
                result["point_count"] = count.count
            except Exception:
                result["point_count"] = None
        return result


def create_application(settings: Settings, store: Any = None, operation_log: OperationLog | None = None,
                       *, lifespan=None) -> KnowledgeApplication:
    mcp = FastMCP("obsidian-knowledge", lifespan=lifespan)
    application = KnowledgeApplication(settings, store, operation_log, mcp)
    default_limit = application._vault_config().retrieval.default_limit

    @mcp.tool(
        name="qdrant-find",
        description=("Search the local Obsidian Vault with dense plus BM25 hybrid retrieval. "
                     "Reranking defaults to true. Scores are cross-encoder relevance scores when "
                     "rerank_applied is true; otherwise RRF fusion scores. "
                     "Results report rerank_requested, rerank_applied and stable rerank_error."),
    )
    async def qdrant_find(
        query: str,
        document_type: list[str] | None = None,
        file_type: list[str] | None = None,
        created_from: str | None = None,
        created_to: str | None = None,
        modified_from: str | None = None,
        modified_to: str | None = None,
        include_private: bool = False,
        limit: int | None = default_limit,
        embedding_model: Literal["dragonkue/BGE-m3-ko"] | None = None,
        rerank: bool = True,
    ) -> list[dict[str, Any]]:
        results = await application.find(
            query=query,
            document_type=document_type,
            file_type=file_type,
            created_from=created_from,
            created_to=created_to,
            modified_from=modified_from,
            modified_to=modified_to,
            include_private=include_private,
            limit=limit,
            embedding_model=embedding_model,
            rerank=rerank,
        )
        # Keep FastMCP 2's per-result text contract while exposing modern
        # structured output using the inferred list schema's result envelope.
        return ToolResult(
            content=[TextContent(type="text", text=json.dumps(item, ensure_ascii=False, indent=2))
                     for item in results],
            structured_content={"result": results},
        )

    @mcp.tool(name="knowledge-index-status", description="Show the local Vault index status.")
    async def knowledge_index_status() -> dict[str, Any]:
        return await application.status()

    return application
