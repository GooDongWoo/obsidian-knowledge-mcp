import pytest
import sqlite3

from knowledge_mcp.config import Settings
from knowledge_mcp.search import SearchResult
from knowledge_mcp.state import OperationLog


class FakeStore:
    embedding_provider = type("Provider", (), {"device": "cpu"})()

    async def hybrid_search(self, request):
        return [SearchResult(
            point_id="p1", document="Sample body", source_path="note.md",
            document_type="other", file_type="md", security_level="public",
            created_at="2025-01-01T00:00:00Z",
            modified_at="2025-01-02T00:00:00Z", score=0.9,
            start_line=3, end_line=5, embedding_text="internal title\nSample body",
        )]


@pytest.fixture
def settings(tmp_path):
    return Settings(tmp_path, tmp_path / ".knowledge", Settings.DEFAULT_QDRANT_URL,
                    "test", Settings.DEFAULT_DENSE_MODEL, "codex")


@pytest.mark.anyio
async def test_find_tool_returns_source_location_and_logs_only_metrics(settings):
    from knowledge_mcp.server import create_application

    application = create_application(settings, FakeStore(), OperationLog(settings.runtime_dir))
    result = await application.find(query="alpha")
    assert result[0]["source_path"] == "note.md"
    assert result[0]["start_line"] == 3
    assert result[0]["document"] == "Sample body"
    assert "embedding_text" not in result[0]
    db_text = application.operation_log.database_text_for_test()
    assert "alpha" not in db_text
    assert "codex" not in db_text
    assert "note.md" not in db_text
    assert "internal title" not in db_text
    assert "Sample body" not in db_text
    with sqlite3.connect(settings.runtime_dir / "state.sqlite3") as connection:
        assert connection.execute("SELECT result_count, rerank_requested, rerank_applied FROM queries").fetchall() == [(1, 1, 0)]


@pytest.mark.anyio
async def test_find_failure_records_stable_code_without_exception_payload(settings):
    from knowledge_mcp.server import create_application

    class FailingStore:
        async def hybrid_search(self, request):
            raise RuntimeError("sensitive-exception-payload")

    application = create_application(settings, FailingStore(), OperationLog(settings.runtime_dir))
    with pytest.raises(RuntimeError, match="sensitive-exception-payload"):
        await application.find(query="sensitive-query", rerank=True)
    with sqlite3.connect(settings.runtime_dir / "state.sqlite3") as connection:
        assert connection.execute("SELECT result_count, rerank_requested, rerank_applied, error_code FROM queries").fetchall() == [(0, 1, None, "search_failed")]
    assert "sensitive" not in application.operation_log.database_text_for_test()


@pytest.mark.anyio
async def test_find_tool_exposes_only_two_read_only_tools(settings):
    from knowledge_mcp.server import create_application

    application = create_application(settings, FakeStore(), OperationLog(settings.runtime_dir))
    tools = {tool.name: tool for tool in await application.mcp.list_tools()}
    assert set(tools) == {"qdrant-find", "knowledge-index-status"}


@pytest.mark.anyio
async def test_status_tool_is_read_only(settings):
    from knowledge_mcp.server import create_application

    log = OperationLog(settings.runtime_dir)
    application = create_application(settings, FakeStore(), log)
    result = await application.status()
    assert isinstance(result, dict)
    assert result["embedding_device"] == "cpu"
    assert "qdrant-store" not in {tool.name for tool in await application.mcp.list_tools()}


@pytest.mark.anyio
async def test_find_exposes_model_and_rerank_options(settings):
    from knowledge_mcp.server import create_application

    class RecordingStore(FakeStore):
        async def hybrid_search(self, request):
            self.request = request
            return await super().hybrid_search(request)

    store = RecordingStore()
    application = create_application(settings, store, OperationLog(settings.runtime_dir))
    await application.find(query="search", embedding_model="sentence-transformers/all-MiniLM-L6-v2", rerank=True)
    assert store.request.embedding_model == "sentence-transformers/all-MiniLM-L6-v2"
    assert store.request.rerank is True
    tool = next(tool for tool in await application.mcp.list_tools() if tool.name == "qdrant-find")
    assert "embedding_model" in tool.parameters["properties"]
    assert "dragonkue/BGE-m3-ko" not in str(tool.parameters["properties"]["embedding_model"])
    assert "rerank" in tool.parameters["properties"]


@pytest.mark.anyio
async def test_status_reports_each_model_collection(settings):
    from knowledge_mcp.server import create_application
    from knowledge_mcp.retrieval import MultiModelStore

    class Client:
        async def count(self, collection, *, exact):
            return type("Count", (), {"count": 11})()

    class Store:
        client = Client()
        embedding_provider = FakeStore.embedding_provider

        def __init__(self, collection):
            self.settings = type("Settings", (), {"collection_name": collection})()

    store = MultiModelStore({"BAAI/bge-m3": Store("bge")})
    log = OperationLog(settings.runtime_dir)
    log.record_index(collection_name="bge", generation=None, added=1, changed=0, deleted=0)
    application = create_application(settings, store, log)
    result = await application.status()
    assert result["models"]["BAAI/bge-m3"]["point_count"] == 11
    assert result["reranker"] == {"model": "BAAI/bge-reranker-v2-m3", "loaded": False, "device": None, "last_fallback": None,
                                  "precision_policy": "auto", "effective_dtype": None}
    assert result["collection"] == "bge"
    assert result["point_count"] == 11
    assert result["status"] == "completed"
    assert result["models"]["BAAI/bge-m3"]["status"] == "completed"


@pytest.mark.anyio
async def test_default_model_follows_settings(settings):
    from knowledge_mcp.server import create_application

    class RecordingStore(FakeStore):
        async def hybrid_search(self, request):
            self.request = request
            return await super().hybrid_search(request)

    store = RecordingStore()
    application = create_application(settings, store, OperationLog(settings.runtime_dir))
    await application.find(query="search")
    assert store.request.embedding_model == "BAAI/bge-m3"


@pytest.mark.anyio
async def test_connection_failure_after_index_failure_is_not_an_indexing_error(settings):
    from knowledge_mcp.server import create_application

    class DisconnectedStore:
        async def hybrid_search(self, request):
            raise ConnectionError("Qdrant is unavailable")

    application = create_application(settings, DisconnectedStore(), OperationLog(settings.runtime_dir))
    application.runtime_status = {"state": "error", "last_error": "schema_check_failed"}
    with pytest.raises(ConnectionError, match="Qdrant is unavailable"):
        await application.find(query="query")


@pytest.mark.anyio
async def test_find_while_indexing_returns_english_tool_error(settings):
    from fastmcp.exceptions import ToolError
    from knowledge_mcp.server import create_application

    application = create_application(settings, FakeStore(), OperationLog(settings.runtime_dir))
    application.runtime_status = {"state": "indexing"}
    with pytest.raises(ToolError) as exc:
        await application.find(query="query")
    assert str(exc.value) == "Index is indexing; retry shortly."


@pytest.mark.anyio
async def test_cached_status_refreshes_current_reranker_without_index_reads(settings, monkeypatch):
    from knowledge_mcp.server import create_application
    from knowledge_mcp.retrieval import MultiModelStore
    from test_retrieval import CandidateStore, result
    from types import SimpleNamespace
    import sys

    class CrossEncoder:
        def __init__(self, name, *, device, model_kwargs):
            pass
        def predict(self, pairs, *, batch_size, convert_to_tensor):
            raise RuntimeError("private inference payload")

    monkeypatch.setattr("torch.cuda.is_available", lambda: False)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(CrossEncoder=CrossEncoder))
    store = MultiModelStore({settings.dense_model: CandidateStore([result("a", "one", .9)])})
    application = create_application(settings, store, OperationLog(settings.runtime_dir))
    application.runtime_status = {"state": "ready"}
    application.index_snapshot = {"reranker": {"loaded": False}, "point_count": 17}
    await application.find(query="q")
    status = await application.status()
    assert status["point_count"] == 17
    assert status["reranker"] == {"model": store.reranker.model_name, "loaded": True, "device": "cpu", "last_fallback": "reranker_inference_failed",
                                 "precision_policy": "auto", "effective_dtype": "float32"}


@pytest.mark.anyio
async def test_concurrent_metrics_use_result_outcomes_and_keep_payloads_private(settings):
    import asyncio
    from knowledge_mcp.server import create_application
    from test_retrieval import result

    class Store:
        async def hybrid_search(self, request):
            await asyncio.sleep(0)
            if request.query == "private success":
                return [result("private_id", "private.md", .5).model_copy(update={"rerank_requested": True, "rerank_applied": True})]
            return [result("private_id", "private.md", .9).model_copy(update={"rerank_requested": True, "rerank_applied": False, "rerank_error": "reranker_inference_failed"})]

    application = create_application(settings, Store(), OperationLog(settings.runtime_dir))
    await asyncio.gather(application.find(query="private success"), application.find(query="private fallback"))
    with sqlite3.connect(settings.runtime_dir / "state.sqlite3") as connection:
        rows = connection.execute("SELECT result_count, rerank_requested, rerank_applied, error_code FROM queries").fetchall()
    assert sorted(rows, key=lambda row: row[2]) == [(1, 1, 0, "reranker_inference_failed"), (1, 1, 1, None)]
    assert "private" not in application.operation_log.database_text_for_test()


@pytest.mark.anyio
async def test_empty_search_logs_requested_without_inventing_application(settings):
    from knowledge_mcp.server import create_application

    class Store:
        async def hybrid_search(self, request):
            return []

    application = create_application(settings, Store(), OperationLog(settings.runtime_dir))
    assert await application.find(query="q") == []
    with sqlite3.connect(settings.runtime_dir / "state.sqlite3") as connection:
        assert connection.execute("SELECT rerank_requested, rerank_applied, error_code FROM queries").fetchall() == [(1, 0, None)]


@pytest.mark.anyio
async def test_find_tool_exposes_code_blocks_and_related_links_without_logging_them(settings):
    import json
    from fastmcp import Client
    from knowledge_mcp.server import create_application

    class PointerStore(FakeStore):
        async def hybrid_search(self, request):
            return [
                SearchResult(
                    point_id="p1",
                    document="Body content",
                    source_path="note.md",
                    document_type="other",
                    file_type="md",
                    security_level="public",
                    created_at="2025-01-01T00:00:00Z",
                    modified_at="2025-01-02T00:00:00Z",
                    score=0.9,
                    start_line=3,
                    end_line=5,
                    code_blocks=["L10-L14 (python)"],
                    related_links_lines="L20-L26",
                    embedding_text="internal title\nBody content",
                )
            ]

    application = create_application(settings, PointerStore(), OperationLog(settings.runtime_dir))
    async with Client(application.mcp) as client:
        tool_result = await client.call_tool("qdrant-find", {"query": "pointer search"})

    text_payload = json.loads(tool_result.content[0].text)
    structured = tool_result.data["result"] if isinstance(tool_result.data, dict) else tool_result.data
    assert text_payload["code_blocks"] == ["L10-L14 (python)"]
    assert text_payload["related_links_lines"] == "L20-L26"
    assert structured[0]["code_blocks"] == ["L10-L14 (python)"]
    assert structured[0]["related_links_lines"] == "L20-L26"
    assert "embedding_text" not in text_payload

    db_text = application.operation_log.database_text_for_test()
    for sensitive in ("pointer search", "note.md", "Body content", "L10-L14 (python)", "L20-L26", "internal title"):
        assert sensitive not in db_text


@pytest.mark.anyio
async def test_find_uses_configured_default_limit_and_enforces_max_limit(tmp_path):
    from fastmcp import Client
    from mcp.shared.exceptions import MCPError
    from pydantic import ValidationError
    from knowledge_mcp.server import create_application

    vault = tmp_path / "vault"
    vault.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".knowledge.yaml").write_text(
        "retrieval:\n  default_limit: 3\n  max_limit: 30\n",
        encoding="utf-8",
    )
    settings = Settings.from_paths(vault_root=vault, project_root=project)

    class RecordingStore(FakeStore):
        async def hybrid_search(self, request):
            self.request = request
            return await super().hybrid_search(request)

    store = RecordingStore()
    application = create_application(settings, store, OperationLog(settings.runtime_dir))

    await application.find(query="search")
    assert store.request.limit == 3

    await application.find(query="search", limit=25)
    assert store.request.limit == 25

    with pytest.raises(ValidationError):
        await application.find(query="search", limit=31)

    async with Client(application.mcp) as client:
        await client.call_tool("qdrant-find", {"query": "search"})
        assert store.request.limit == 3

        await client.call_tool("qdrant-find", {"query": "search", "limit": None})
        assert store.request.limit == 3

        await client.call_tool("qdrant-find", {"query": "search", "limit": 25})
        assert store.request.limit == 25

        with pytest.raises(MCPError) as exc:
            await client.call_tool("qdrant-find", {"query": "search", "limit": 31})
        assert exc.value.code == -32602


@pytest.mark.anyio
async def test_status_exposes_config_source_without_host_paths(tmp_path):
    import json
    from knowledge_mcp.server import create_application

    vault = tmp_path / "vault"
    vault.mkdir()
    project = tmp_path / "project"
    project.mkdir()

    default_settings = Settings.from_paths(vault_root=vault, project_root=project)
    default_app = create_application(default_settings, FakeStore(), OperationLog(default_settings.runtime_dir))
    assert (await default_app.status())["config_source"] == "defaults"
    default_app.runtime_status = {"state": "ready"}
    assert (await default_app.status())["config_source"] == "defaults"

    (project / ".knowledge.yaml").write_text("types:\n  default: note\n", encoding="utf-8")
    file_settings = Settings.from_paths(vault_root=vault, project_root=project)
    file_app = create_application(file_settings, FakeStore(), OperationLog(file_settings.runtime_dir))
    assert (await file_app.status())["config_source"] == "file"

    secret_dir = tmp_path / "secret_host_dir"
    secret_dir.mkdir()
    custom_file = secret_dir / "custom_vault.yaml"
    custom_file.write_text("types:\n  default: custom\n", encoding="utf-8")
    custom_settings = Settings.from_paths(vault_root=vault, project_root=project, config_path=custom_file)
    custom_app = create_application(custom_settings, FakeStore(), OperationLog(custom_settings.runtime_dir))
    custom_status = await custom_app.status()
    assert custom_status["config_source"] == "custom_file"
    serialized = json.dumps(custom_status)
    assert "secret_host_dir" not in serialized
    assert "custom_vault.yaml" not in serialized
