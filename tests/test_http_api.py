"""Real HTTP wire tests for the daemon JSON REST API (/api/*)."""

import asyncio
import sqlite3
import threading

import anyio
from fastmcp import Client
import httpx2
import pytest

from knowledge_mcp import cli, daemon
from knowledge_mcp.config import Settings
from knowledge_mcp.documents import parse_source
from knowledge_mcp.indexer import IndexRunSummary, KnowledgeIndexer
from knowledge_mcp.qdrant_store import CollectionInventory
from knowledge_mcp.search import SearchResult
from knowledge_mcp.state import OperationLog
from mcp_test_helpers import serve_http
from test_indexer import WordTokenizer
from test_server import FakeStore


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _daemon_settings(tmp_path) -> Settings:
    return Settings(
        tmp_path / "vault",
        tmp_path / "runtime",
        Settings.DEFAULT_QDRANT_URL,
        "http_api_test",
        Settings.DEFAULT_DENSE_MODEL,
        "test",
        project_root=tmp_path,
    )


def _api_base(mcp_url: str) -> str:
    return mcp_url.removesuffix("/mcp")


@pytest.mark.anyio
async def test_api_find_status_sync_happy_path_and_mcp_parity(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    recorded_requests = []
    sync_calls = []

    class RecordingStore(FakeStore):
        async def hybrid_search(self, request):
            recorded_requests.append(request)
            return [
                SearchResult(
                    point_id="p1",
                    document="Body content",
                    source_path="Projects/note.md",
                    document_type="experience",
                    file_type="md",
                    security_level="public",
                    created_at="2025-01-01T00:00:00Z",
                    modified_at="2025-01-02T00:00:00Z",
                    heading_path=["Title", "Subtitle"],
                    start_line=10,
                    end_line=20,
                    code_blocks=["L22-L30 (python)"],
                    related_links_lines="L40-L45",
                    score=0.95,
                    rerank_requested=request.rerank,
                    rerank_applied=request.rerank,
                    rerank_error=None,
                    embedding_text="internal secret title\nBody content",
                )
            ]

    class Indexer:
        async def sync(self, **kwargs):
            sync_calls.append(kwargs)
            return IndexRunSummary(added=1, unchanged=2)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (RecordingStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    async with serve_http(application.mcp) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http, Client(mcp_url) as mcp_client:
            with anyio.fail_after(3):
                while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                    await anyio.sleep(0.01)

            api_find = await http.post(
                f"{base}/api/find",
                json={
                    "query": "CUDA optimization",
                    "document_type": ["experience"],
                    "file_type": ["md"],
                    "created_from": "2025-01-01",
                    "created_to": "2025-12-31",
                    "modified_from": "2025-01-01",
                    "modified_to": "2025-12-31",
                    "include_private": True,
                    "limit": 5,
                    "rerank": False,
                },
            )
            assert api_find.status_code == 200
            api_body = api_find.json()
            assert "result" in api_body and len(api_body["result"]) == 1
            item = api_body["result"][0]
            assert item["source_path"] == "Projects/note.md"
            assert item["code_blocks"] == ["L22-L30 (python)"]
            assert item["related_links_lines"] == "L40-L45"
            assert "embedding_text" not in item

            req = recorded_requests[-1]
            assert req.query == "CUDA optimization"
            assert req.document_type == ["experience"]
            assert req.file_type == ["md"]
            assert req.include_private is True
            assert req.limit == 5
            assert req.rerank is False

            mcp_find = await mcp_client.call_tool("qdrant-find", {"query": "CUDA optimization", "rerank": False, "limit": 5})
            mcp_items = mcp_find.data["result"] if isinstance(mcp_find.data, dict) else mcp_find.data
            assert api_body["result"] == mcp_items

            api_status = await http.get(f"{base}/api/status")
            assert api_status.status_code == 200
            status_body = api_status.json()
            assert status_body["state"] == "ready"
            assert status_body["collection"] == "http_api_test"

            empty_sync = await http.post(f"{base}/api/sync")
            assert empty_sync.status_code == 200
            assert empty_sync.json()[settings.dense_model]["added"] == 1
            assert empty_sync.json()[settings.dense_model]["status"] == "completed"

            flag_sync = await http.post(f"{base}/api/sync", json={"force_full_hash": True})
            assert flag_sync.status_code == 200
            assert sync_calls[-1]["force_full_hash"] is True

    db_text = application.operation_log.database_text_for_test()
    for sensitive in ("CUDA optimization", "Projects/note.md", "Body content", "internal secret title", "L22-L30"):
        assert sensitive not in db_text
    with sqlite3.connect(settings.runtime_dir / "state.sqlite3") as connection:
        rows = connection.execute("SELECT result_count, rerank_requested, rerank_applied FROM queries").fetchall()
    assert len(rows) == 2


@pytest.mark.anyio
async def test_api_lifecycle_states_503_and_status_200(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    settings.vault_root.mkdir()
    (settings.vault_root / "sample.md").write_text("# Example\nBody", encoding="utf-8")
    bootstrap_release = threading.Event()
    parse_release = threading.Event()
    parsing = threading.Event()

    class IndexStore:
        async def ensure_schema(self):
            pass

        async def replace_generation(self, *args, **kwargs):
            return ["point"]

        async def collection_inventory(self):
            return CollectionInventory()

        async def generation_matches(self, *args):
            return True

        async def cleanup_orphans(self, generations, *, inventory):
            pass

    def parser(path, selected):
        parsing.set()
        assert parse_release.wait(8)
        return parse_source(path, selected)

    def dependencies(selected):
        log = OperationLog(selected.runtime_dir)
        return FakeStore(), log, {"test": KnowledgeIndexer(selected, IndexStore(), WordTokenizer(), operation_log=log, parser=parser)}

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: bootstrap_release.wait(8))
    monkeypatch.setattr(cli, "_dependencies", dependencies)

    application = daemon.create_daemon_application(settings)
    try:
        async with serve_http(application.mcp) as mcp_url:
            base = _api_base(mcp_url)
            async with httpx2.AsyncClient() as http:
                status_starting = await http.get(f"{base}/api/status")
                assert status_starting.status_code == 200
                assert status_starting.json()["state"] == "starting"

                find_starting = await http.post(f"{base}/api/find", json={"query": "hello"})
                assert find_starting.status_code == 503
                assert find_starting.json()["code"] == "daemon_starting"

                bootstrap_release.set()
                with anyio.fail_after(3):
                    while not parsing.is_set():
                        await anyio.sleep(0.01)

                status_indexing = await http.get(f"{base}/api/status")
                assert status_indexing.status_code == 200
                assert status_indexing.json()["state"] == "indexing"

                find_indexing = await http.post(f"{base}/api/find", json={"query": "hello"})
                assert find_indexing.status_code == 503
                assert find_indexing.json()["code"] == "daemon_indexing"

                parse_release.set()
                with anyio.fail_after(3):
                    while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                        await anyio.sleep(0.01)

                find_ready = await http.post(f"{base}/api/find", json={"query": "hello"})
                assert find_ready.status_code == 200
                assert len(find_ready.json()["result"]) == 1
    finally:
        bootstrap_release.set()
        parse_release.set()


@pytest.mark.anyio
async def test_api_validation_errors_runtime_errors_and_host_origin_protection(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)

    class FailingStore(FakeStore):
        async def hybrid_search(self, request):
            raise RuntimeError("sensitive-secret-path-payload")

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FailingStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    async with serve_http(application.mcp) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            with anyio.fail_after(3):
                while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                    await anyio.sleep(0.01)

            # 400 invalid JSON / non-object / unknown keys
            bad_json = await http.post(f"{base}/api/find", content=b"{bad", headers={"content-type": "application/json"})
            assert bad_json.status_code == 400 and bad_json.json()["code"] == "invalid_request"

            non_obj = await http.post(f"{base}/api/find", json=["not-an-object"])
            assert non_obj.status_code == 400 and non_obj.json()["code"] == "invalid_request"

            extra_key = await http.post(f"{base}/api/find", json={"query": "ok", "unknown_field": 1})
            assert extra_key.status_code == 400 and extra_key.json()["code"] == "invalid_request"

            bad_sync_key = await http.post(f"{base}/api/sync", json={"unknown": True})
            assert bad_sync_key.status_code == 400 and bad_sync_key.json()["code"] == "invalid_request"

            bad_sync_type = await http.post(f"{base}/api/sync", json={"rebuild": "yes"})
            assert bad_sync_type.status_code == 400 and bad_sync_type.json()["code"] == "invalid_request"

            # 422 validation errors
            missing_query = await http.post(f"{base}/api/find", json={})
            assert missing_query.status_code == 422 and missing_query.json()["code"] == "validation_error"

            blank_query = await http.post(f"{base}/api/find", json={"query": "   "})
            assert blank_query.status_code == 422 and blank_query.json()["code"] == "validation_error"

            bad_limit = await http.post(f"{base}/api/find", json={"query": "ok", "limit": 21})
            assert bad_limit.status_code == 422 and bad_limit.json()["code"] == "validation_error"

            # 500 internal error hides sensitive exception payload
            failed = await http.post(f"{base}/api/find", json={"query": "trigger"})
            assert failed.status_code == 500
            assert failed.json()["code"] == "search_failed"
            assert "sensitive" not in failed.text

            # Host/Origin protection across all /api/* endpoints
            for method, path, body in (
                ("POST", "/api/find", {"query": "ok"}),
                ("GET", "/api/status", None),
                ("POST", "/api/sync", {}),
            ):
                kwargs = {"json": body} if body is not None else {}
                bad_origin = await http.request(method, f"{base}{path}", headers={"Origin": "https://evil.example"}, **kwargs)
                assert bad_origin.status_code == 403
                bad_host = await http.request(method, f"{base}{path}", headers={"Host": "evil.example"}, **kwargs)
                assert bad_host.status_code == 421


@pytest.mark.anyio
async def test_api_bootstrap_failure_returns_503_daemon_unavailable(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)

    def fail(_):
        raise RuntimeError("sensitive-bootstrap-secret")

    monkeypatch.setattr(cli, "ensure_qdrant", fail)
    application = daemon.create_daemon_application(settings)
    async with serve_http(application.mcp) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            with anyio.fail_after(3):
                while (await http.get(f"{base}/api/status")).json()["state"] != "error":
                    await anyio.sleep(0.01)

            find_resp = await http.post(f"{base}/api/find", json={"query": "hello"})
            assert find_resp.status_code == 503
            assert find_resp.json()["code"] == "daemon_unavailable"
            assert "sensitive" not in find_resp.text

            sync_resp = await http.post(f"{base}/api/sync", json={})
            assert sync_resp.status_code == 503
            assert sync_resp.json()["code"] == "daemon_unavailable"
            assert "sensitive" not in sync_resp.text


@pytest.mark.anyio
async def test_api_concurrent_sync_serializes_and_daemon_log_stays_private(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    active = 0
    overlapped = False
    calls = 0

    class SlowIndexer:
        async def sync(self, **kwargs):
            nonlocal active, overlapped, calls
            calls += 1
            active += 1
            if active > 1:
                overlapped = True
            try:
                await asyncio.sleep(0.05)
                return IndexRunSummary(unchanged=1)
            finally:
                active -= 1

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: SlowIndexer()}),
    )

    with daemon.daemon_logging(settings.runtime_dir):
        application = daemon.create_daemon_application(settings)
        async with serve_http(application.mcp) as mcp_url:
            base = _api_base(mcp_url)
            async with httpx2.AsyncClient() as http:
                with anyio.fail_after(3):
                    while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                        await anyio.sleep(0.01)

                r1, r2 = await asyncio.gather(
                    http.post(f"{base}/api/sync", json={}),
                    http.post(f"{base}/api/sync", json={"force_full_hash": True}),
                )
                assert r1.status_code == 200 and r2.status_code == 200
                find_resp = await http.post(f"{base}/api/find", json={"query": "sensitive_query_secret"})
                assert find_resp.status_code == 200

    assert overlapped is False
    assert calls >= 3
    log_text = "".join(p.read_text(encoding="utf-8") for p in settings.runtime_dir.glob("daemon.log*"))
    assert "sensitive_query_secret" not in log_text
    assert "note.md" not in log_text


@pytest.mark.anyio
async def test_api_sync_internal_error_returns_500_without_leaking_payload(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)
    calls = 0

    class FailingOnSecondSyncIndexer:
        async def sync(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return IndexRunSummary(unchanged=1)
            raise RuntimeError("sensitive-sync-secret-path")

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: FailingOnSecondSyncIndexer()}),
    )

    application = daemon.create_daemon_application(settings)
    async with serve_http(application.mcp) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            with anyio.fail_after(3):
                while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                    await anyio.sleep(0.01)

            sync_resp = await http.post(f"{base}/api/sync", json={})
            assert sync_resp.status_code == 500
            assert sync_resp.json()["code"] == "sync_failed"
            assert "sensitive" not in sync_resp.text


@pytest.mark.anyio
async def test_api_find_uses_vault_config_limits_and_status_reports_config_source(tmp_path, monkeypatch):
    secret_dir = tmp_path / "secret_cfg_dir"
    secret_dir.mkdir()
    custom_cfg = secret_dir / "custom.yaml"
    custom_cfg.write_text(
        "retrieval:\n  default_limit: 3\n  max_limit: 30\n",
        encoding="utf-8",
    )
    settings = Settings.from_paths(
        vault_root=tmp_path / "vault",
        project_root=tmp_path / "project",
        config_path=custom_cfg,
    )
    recorded_requests = []

    class RecordingStore(FakeStore):
        async def hybrid_search(self, request):
            recorded_requests.append(request)
            return await super().hybrid_search(request)

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (RecordingStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    async with serve_http(application.mcp) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            with anyio.fail_after(3):
                while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                    await anyio.sleep(0.01)

            status_resp = await http.get(f"{base}/api/status")
            assert status_resp.status_code == 200
            assert status_resp.json()["config_source"] == "custom_file"
            assert "secret_cfg_dir" not in status_resp.text
            assert "custom.yaml" not in status_resp.text

            default_find = await http.post(f"{base}/api/find", json={"query": "ok"})
            assert default_find.status_code == 200
            assert recorded_requests[-1].limit == 3

            expanded_find = await http.post(f"{base}/api/find", json={"query": "ok", "limit": 25})
            assert expanded_find.status_code == 200
            assert recorded_requests[-1].limit == 25

            over_limit = await http.post(f"{base}/api/find", json={"query": "ok", "limit": 31})
            assert over_limit.status_code == 422
            assert over_limit.json()["code"] == "validation_error"


@pytest.mark.anyio
async def test_auth_middleware_wire_health_401_session_and_per_client_query_logging(tmp_path, monkeypatch):
    from dataclasses import replace
    import json
    from fastmcp.client.transports import StreamableHttpTransport
    from knowledge_mcp.auth import SESSION_COOKIE_NAME

    settings = replace(_daemon_settings(tmp_path), query_log_enabled=True)

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    application.auth_store.set_password("dashboard-pass-123")
    home_meta, home_token = application.auth_store.issue_token("home-laptop")
    work_meta, work_token = application.auth_store.issue_token("work-pc")
    session_cookie = application.auth_store.create_session_cookie()

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application),
    ) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            with anyio.fail_after(3):
                while True:
                    health = await http.get(f"{base}/health")
                    assert health.status_code == 200
                    body = health.json()
                    assert "pid" not in body
                    if body["status"] == "ready":
                        break
                    await anyio.sleep(0.01)

            # Unauthenticated requests to /api/* and /mcp fail with 401 + Bearer challenge
            for method, path, payload in (
                ("GET", "/api/status", None),
                ("POST", "/api/find", {"query": "secret"}),
                ("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
            ):
                kwargs = {"json": payload} if payload is not None else {}
                resp = await http.request(method, f"{base}{path}", **kwargs)
                assert resp.status_code == 401
                assert resp.json()["code"] == "unauthorized"
                assert resp.headers.get("www-authenticate") == "Bearer"

            # Valid session cookie authenticates /api/*, not /mcp
            session_status = await http.get(
                f"{base}/api/status",
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={session_cookie}"},
            )
            assert session_status.status_code == 200
            assert session_status.json()["state"] == "ready"

            mcp_with_cookie = await http.post(
                f"{base}/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"Cookie": f"{SESSION_COOKIE_NAME}={session_cookie}"},
            )
            assert mcp_with_cookie.status_code == 401

            # Client 1 (home-laptop) authenticates /api/find over HTTP
            http_find = await http.post(
                f"{base}/api/find",
                json={
                    "query": "home laptop query",
                    "document_type": ["diary"],
                    "created_from": "2025-01-01",
                    "include_private": True,
                },
                headers={"Authorization": f"Bearer {home_token}"},
            )
            assert http_find.status_code == 200
            assert len(http_find.json()["result"]) == 1

            # Client 2 (work-pc) authenticates /mcp (qdrant-find) over Streamable HTTP
            work_transport = StreamableHttpTransport(
                mcp_url,
                headers={"Authorization": f"Bearer {work_token}"},
            )
            async with Client(work_transport) as work_client:
                mcp_res = await work_client.call_tool("qdrant-find", {"query": "work pc query"})
                assert not mcp_res.is_error

    # Verify opt-in query.jsonl recorded both with distinct client labels, token_ids, and transports
    query_log_path = settings.runtime_dir / "query.jsonl"
    assert query_log_path.is_file()
    entries = [json.loads(line) for line in query_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 2

    http_entry = entries[0]
    assert http_entry["client_label"] == "home-laptop"
    assert http_entry["token_id"] == home_meta["id"]
    assert http_entry["transport"] == "http"
    assert http_entry["query"] == "home laptop query"
    assert http_entry["filters"] == {
        "document_type": ["diary"],
        "created_from": "2025-01-01",
        "include_private": True,
    }
    assert http_entry["result_count"] == 1
    assert http_entry["error_code"] is None

    mcp_entry = entries[1]
    assert mcp_entry["client_label"] == "work-pc"
    assert mcp_entry["token_id"] == work_meta["id"]
    assert mcp_entry["transport"] == "mcp"
    assert mcp_entry["query"] == "work pc query"
    assert mcp_entry["result_count"] == 1
    assert mcp_entry["error_code"] is None

    # state.sqlite3 MUST remain payload-free
    db_text = application.operation_log.database_text_for_test()
    for sensitive in ("home laptop query", "work pc query", "home-laptop", "work-pc", home_token, work_token, "note.md"):
        assert sensitive not in db_text


@pytest.mark.anyio
async def test_optin_error_trace_captures_search_failure_while_daemon_log_stays_scrubbed(tmp_path, monkeypatch):
    from dataclasses import replace
    import json

    settings = replace(_daemon_settings(tmp_path), query_log_enabled=True, error_trace_log_enabled=True)

    class ExplodingStore(FakeStore):
        async def hybrid_search(self, request):
            raise RuntimeError("sensitive-search-boom token=kmcp_secretValue123")

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (ExplodingStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    with daemon.daemon_logging(settings.runtime_dir):
        application = daemon.create_daemon_application(settings)
        async with serve_http(
            application.mcp,
            middleware=daemon.build_daemon_middleware(application),
        ) as mcp_url:
            base = _api_base(mcp_url)
            async with httpx2.AsyncClient() as http:
                with anyio.fail_after(3):
                    while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                        await anyio.sleep(0.01)

                failed = await http.post(f"{base}/api/find", json={"query": "error-triggering-query"})
                assert failed.status_code == 500
                assert failed.json()["code"] == "search_failed"
                assert "sensitive" not in failed.text

    trace_path = settings.runtime_dir / "error-trace.log"
    assert trace_path.is_file()
    trace_text = trace_path.read_text(encoding="utf-8")
    assert "RuntimeError: sensitive-search-boom token=[REDACTED]" in trace_text
    assert "kmcp_secretValue123" not in trace_text
    assert "operation=find" in trace_text
    assert trace_text.count("Traceback (most recent call last):") == 1
    assert trace_text.count("operation=") == 1
    assert "operation=api_find" not in trace_text

    query_log_path = settings.runtime_dir / "query.jsonl"
    entries = [json.loads(line) for line in query_log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 1
    assert entries[0]["error_code"] == "search_failed"
    assert entries[0]["result_count"] == 0
    assert entries[0]["transport"] == "http"

    daemon_log_text = "".join(p.read_text(encoding="utf-8") for p in settings.runtime_dir.glob("daemon.log*"))
    assert "sensitive-search-boom" not in daemon_log_text
    assert "kmcp_secretValue123" not in daemon_log_text
    assert "error-triggering-query" not in daemon_log_text


@pytest.mark.anyio
async def test_allowed_hosts_accepts_tailscale_ip_and_rejects_evil_host(tmp_path, monkeypatch):
    settings = _daemon_settings(tmp_path)

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application),
        allowed_hosts=["127.0.0.1", "100.64.0.10", "main-pc.ts.net"],
    ) as mcp_url:
        base = _api_base(mcp_url)
        async with httpx2.AsyncClient() as http:
            with anyio.fail_after(3):
                while (await http.get(f"{base}/api/status")).json()["state"] != "ready":
                    await anyio.sleep(0.01)

            ts_ip = await http.get(f"{base}/api/status", headers={"Host": "100.64.0.10:28765"})
            assert ts_ip.status_code == 200

            ts_dns = await http.get(f"{base}/api/status", headers={"Host": "main-pc.ts.net:28765"})
            assert ts_dns.status_code == 200

            evil = await http.get(f"{base}/api/status", headers={"Host": "evil.example.com"})
            assert evil.status_code == 421
