# CLI 직접 질의 및 데몬 경량 HTTP REST API 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 기존 단일 공유 HTTP 데몬(`127.0.0.1:28765`)에 경량 JSON REST 엔드포인트(`/api/find`, `/api/status`, `/api/sync`)를 추가하고, 단일 CLI 진입점(`knowledge-mcp`)에서 `find`/`status`/`sync` 명령으로 데몬에 직접 연결해 MCP 없이도 검색·상태 조회·동기화를 수행할 수 있게 한다.

**Architecture:** 서버 측 REST 어댑터(`src/knowledge_mcp/http_api.py`)는 `@application.mcp.custom_route`로 3개 엔드포인트를 등록해 기존 `KnowledgeApplication` 및 `_DaemonRuntime`에 100% 위임한다. 클라이언트 측 모듈(`src/knowledge_mcp/daemon_client.py`)은 Python 표준 라이브러리만 사용해 프록시 우회 로컬 HTTP 호출, 데몬 자동 기동/준비 대기 루프, JSON/`--text` 포매팅, 종료 코드 매핑을 전담하며, `daemon.py`의 `create_application` import를 지연 래퍼로 분리해 CLI 실행 시 ML/FastMCP/Pydantic 패키지가 로드되지 않게 격리한다.

**Tech Stack:** Python 3.11+, FastMCP 4.0.10 / Starlette (`custom_route`, `JSONResponse`, `HostOriginGuardMiddleware`), Pydantic v2 (`SearchRequest`), Python stdlib (`urllib.request`, `argparse`, `json`), pytest + anyio + httpx2.

**Spec:** [docs/superpowers/specs/2026-11-27-cli-daemon-api-design.md](../specs/2026-11-27-cli-daemon-api-design.md)

## Global Constraints

- 단일 진입점 `knowledge-mcp`만 유지한다 (추가 CLI 별칭 생성 안 함).
- 기존 `/mcp` Streamable HTTP, `/health`, `serve`, `daemon start|stop|status|run`, 오프라인 `index`/`rebuild`/`backfill-embedding-text` 동작을 100% 보존한다.
- `knowledge_mcp.cli` 및 `knowledge_mcp.daemon_client` import 시 `fastmcp`, `mcp`, `pydantic`, `starlette`, `httpx2`, `torch`, `sentence_transformers`, `onnxruntime`, `fastembed`가 로드되지 않아야 한다.
- `/api/*`는 별도 토큰 없이 `127.0.0.1` 바인딩과 FastMCP의 `HostOriginGuardMiddleware` (`Host` `421`, 외부 `Origin` `403`)를 그대로 적용한다.
- 모든 오류 응답은 `{"code": "<stable_code>", "error": "<safe_message>"}` 고정 형식을 사용하며 쿼리 원문·문서 본문·경로·예외 원문을 응답 본문, `state.sqlite3`, `daemon.log`에 남기지 않는다.
- 기본 `stdout` 출력은 MCP와 동일한 JSON(`ensure_ascii=False, indent=2`), `--text`는 사람 친화적 요약, 진행 상태와 오류는 항상 `stderr`로 분리하며 Windows 콘솔 UTF-8 안전 출력을 적용한다.
- 종료 코드 규약: `0` 정상, `1` 일반/검증/실행 오류 또는 `sync` 부분 실패, `2` 데몬 미실행, `3` 데몬 준비 미완료, `4` 타임아웃.
- 실행 중 데몬에 연결할 때는 `KNOWLEDGE_VAULT_ROOT` 환경변수가 없어도 동작해야 하며, 꺼진 데몬을 자동 기동할 때만 `Settings.from_env()`를 호출한다.
- `sync` 요청 전송 후 타임아웃이 발생하면 절대 자동 재전송하지 않는다.

---

## File Map

| 파일 | 작업 | 책임 |
| :--- | :--- | :--- |
| `src/knowledge_mcp/http_api.py` | 신규 | `/api/find`, `/api/status`, `/api/sync` 라우트 등록 및 안전한 HTTP 상태/오류 코드 변환 |
| `src/knowledge_mcp/daemon.py` | 수정 | `create_application` 지연 래퍼화 + `create_daemon_application`에서 `register_http_api` 호출 |
| `src/knowledge_mcp/daemon_client.py` | 신규 | 표준 라이브러리 전용 로컬 HTTP 클라이언트(사내 프록시 우회), 자동 기동/준비 대기, 종료 코드/에러, JSON/`--text` 포매터 |
| `src/knowledge_mcp/cli.py` | 수정 | `find`, `status`, `sync` 서브커맨드 파싱 및 실행, 무환경변수 연결, UTF-8 콘솔 출력 |
| `tests/test_http_api.py` | 신규 | 실제 HTTP Wire (`serve_http`) 기반 REST 계약, 보안(Host/Origin), 프라이버시, MCP 동치성 검증 |
| `tests/test_daemon_client.py` | 신규 | 클라이언트 대기/자동 기동/재시도/타임아웃/포매터/무환경변수 실행 단위·통합 검증 |
| `tests/test_cli_paths.py` | 수정 | 지연 import 격리 검증 강화 + `find`/`status`/`sync` CLI 디스패치·종료 코드 검증 |
| `README.md` | 수정 | 아키텍처 다이어그램 및 CLI/REST API 사용 가이드 추가 |
| `docs/user-guide-ko.md` | 수정 | 한국어 운영 가이드에 CLI 직접 질의·상태·동기화 및 MCP 미등록 환경 운영법 추가 |
| `.agents/skills/querying-obsidian-knowledge/SKILL.md` | 수정 | 에이전트 호출 프로토콜에 CLI 1급 경로 추가 |

---

### Task 1: 서버 경량 HTTP REST API (`http_api.py`) 및 `daemon.py` 지연 import 정리

**Files:**
- Create: `src/knowledge_mcp/http_api.py`
- Modify: `src/knowledge_mcp/daemon.py:17-23,436-453`
- Create: `tests/test_http_api.py`
- Modify: `tests/test_cli_paths.py:231-240`

**Interfaces:**
- Consumes:
  - `KnowledgeApplication.find(...) -> list[dict[str, Any]]` (`src/knowledge_mcp/server.py`)
  - `KnowledgeApplication.status() -> dict[str, Any]` (`src/knowledge_mcp/server.py`)
  - `_DaemonRuntime.sync(*, rebuild: bool = False, force_full_hash: bool = False) -> dict[str, Any]` (`src/knowledge_mcp/daemon.py`)
  - `_DaemonRuntime.status: dict[str, Any]`, `_DaemonRuntime.stopping: bool` (`src/knowledge_mcp/daemon.py`)
- Produces:
  - `register_http_api(application: Any, runtime: Any) -> None` in `src/knowledge_mcp/http_api.py`
  - HTTP endpoints on `application.mcp`: `POST /api/find`, `GET /api/status`, `POST /api/sync`
  - Lazy wrapper `knowledge_mcp.daemon.create_application(*args, **kwargs)` (preserves `patch("knowledge_mcp.daemon.create_application")`)

- [ ] **Step 1: Write failing tests in `tests/test_http_api.py` and extend import-isolation test in `tests/test_cli_paths.py`**

Create `tests/test_http_api.py`:

```python
"""Real HTTP wire tests for the daemon JSON REST API (/api/*)."""

import asyncio
import json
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
                    document="본문 내용",
                    source_path="20_Projects/note.md",
                    document_type="experience",
                    file_type="md",
                    security_level="public",
                    created_at="2025-01-01T00:00:00+09:00",
                    modified_at="2025-01-02T00:00:00+09:00",
                    heading_path=["제목", "소제목"],
                    start_line=10,
                    end_line=20,
                    code_blocks=["L22-L30 (python)"],
                    related_links_lines="L40-L45",
                    score=0.95,
                    rerank_requested=request.rerank,
                    rerank_applied=request.rerank,
                    rerank_error=None,
                    embedding_text="internal secret title\n본문 내용",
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
                    "query": "CUDA 최적화",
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
            assert item["source_path"] == "20_Projects/note.md"
            assert item["code_blocks"] == ["L22-L30 (python)"]
            assert item["related_links_lines"] == "L40-L45"
            assert "embedding_text" not in item

            req = recorded_requests[-1]
            assert req.query == "CUDA 최적화"
            assert req.document_type == ["experience"]
            assert req.file_type == ["md"]
            assert req.include_private is True
            assert req.limit == 5
            assert req.rerank is False

            mcp_find = await mcp_client.call_tool("qdrant-find", {"query": "CUDA 최적화", "rerank": False, "limit": 5})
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

            flag_sync = await http.post(f"{base}/api/sync", json={"force_full_hash": True})
            assert flag_sync.status_code == 200
            assert sync_calls[-1]["force_full_hash"] is True

    db_text = application.operation_log.database_text_for_test()
    for sensitive in ("CUDA 최적화", "20_Projects/note.md", "본문 내용", "internal secret title", "L22-L30"):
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
                find_resp = await http.post(f"{base}/api/find", json={"query": "민감검색어_secret"})
                assert find_resp.status_code == 200

    assert overlapped is False
    assert calls >= 3
    log_text = "".join(p.read_text(encoding="utf-8") for p in settings.runtime_dir.glob("daemon.log*"))
    assert "민감검색어_secret" not in log_text
    assert "note.md" not in log_text
```

Extend `test_cli_import_keeps_ml_out_of_client_process` in `tests/test_cli_paths.py:231-240`:

```python
def test_cli_import_keeps_ml_and_mcp_out_of_client_process():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, knowledge_mcp.cli, knowledge_mcp.daemon; "
            "heavy = {'torch', 'onnxruntime', 'fastembed', 'sentence_transformers', "
            "'fastmcp', 'mcp', 'pydantic', 'starlette', 'httpx2'}; "
            "loaded = heavy & sys.modules.keys(); "
            "assert not loaded, f'Unexpected heavy imports: {sorted(loaded)}'",
        ],
        check=True,
        timeout=30,
    )
```

- [ ] **Step 2: Run failing tests to verify they fail for the expected reasons**

Run:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_http_api.py tests/test_cli_paths.py -k "api_ or keeps_ml" -v
```
Expected:
- `tests/test_http_api.py`: FAIL (`404 Not Found` on `/api/*`, because routes are not registered yet)
- `tests/test_cli_paths.py::test_cli_import_keeps_ml_and_mcp_out_of_client_process`: FAIL (`Unexpected heavy imports: ['fastmcp', 'mcp', 'pydantic', ...]`)

- [ ] **Step 3: Implement `src/knowledge_mcp/http_api.py` and update `src/knowledge_mcp/daemon.py`**

Create `src/knowledge_mcp/http_api.py`:

```python
"""Lightweight JSON HTTP endpoints sharing the daemon's domain application."""

from __future__ import annotations

import json
from typing import Any

from fastmcp.exceptions import ToolError
from pydantic import ValidationError
from starlette.responses import JSONResponse


_FIND_ALLOWED_KEYS = frozenset({
    "query",
    "document_type",
    "file_type",
    "created_from",
    "created_to",
    "modified_from",
    "modified_to",
    "include_private",
    "limit",
    "embedding_model",
    "rerank",
})
_SYNC_ALLOWED_KEYS = frozenset({"rebuild", "force_full_hash"})


def _error(code: str, message: str, status_code: int) -> JSONResponse:
    return JSONResponse({"code": code, "error": message}, status_code=status_code)


async def _parse_json_object(request, *, allow_empty: bool = False) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    raw = await request.body()
    if allow_empty and not raw.strip():
        return {}, None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None, _error("invalid_request", "Request body must be valid UTF-8 JSON.", 400)
    if not isinstance(parsed, dict):
        return None, _error("invalid_request", "Request body must be a JSON object.", 400)
    return parsed, None


def register_http_api(application: Any, runtime: Any) -> None:
    """Register /api/find, /api/status, and /api/sync on the FastMCP HTTP app."""

    @application.mcp.custom_route("/api/status", methods=["GET"])
    async def api_status(request):
        return JSONResponse(await application.status())

    @application.mcp.custom_route("/api/find", methods=["POST"])
    async def api_find(request):
        payload, err = await _parse_json_object(request, allow_empty=False)
        if err is not None:
            return err

        extra = set(payload) - _FIND_ALLOWED_KEYS
        if extra:
            return _error("invalid_request", f"Unsupported search field(s): {', '.join(sorted(extra))}.", 400)

        state = runtime.status.get("state")
        if state == "indexing":
            return _error("daemon_indexing", "Index is indexing; retry shortly.", 503)
        if runtime.stopping or application.store is None:
            if state == "starting" and not runtime.stopping:
                return _error("daemon_starting", "Server is starting; retry shortly.", 503)
            return _error("daemon_unavailable", "Initialization failed or server is stopping; inspect knowledge-index-status.", 503)

        if "query" not in payload:
            return _error("validation_error", "Field 'query' is required.", 422)

        try:
            results = await application.find(**payload)
        except ValidationError:
            return _error("validation_error", "Invalid search parameters.", 422)
        except ToolError:
            current_state = runtime.status.get("state")
            if current_state == "indexing":
                return _error("daemon_indexing", "Index is indexing; retry shortly.", 503)
            if current_state == "starting" and not runtime.stopping:
                return _error("daemon_starting", "Server is starting; retry shortly.", 503)
            return _error("daemon_unavailable", "Initialization failed or server is stopping; inspect knowledge-index-status.", 503)
        except Exception:
            return _error("search_failed", "Search failed; inspect knowledge-index-status.", 500)

        return JSONResponse({"result": results})

    @application.mcp.custom_route("/api/sync", methods=["POST"])
    async def api_sync(request):
        payload, err = await _parse_json_object(request, allow_empty=True)
        if err is not None:
            return err

        extra = set(payload) - _SYNC_ALLOWED_KEYS
        if extra:
            return _error("invalid_request", f"Unsupported sync field(s): {', '.join(sorted(extra))}.", 400)

        rebuild = payload.get("rebuild", False)
        force_full_hash = payload.get("force_full_hash", False)
        if type(rebuild) is not bool or type(force_full_hash) is not bool:
            return _error("invalid_request", "Fields 'rebuild' and 'force_full_hash' must be booleans.", 400)

        if runtime.stopping:
            return _error("daemon_unavailable", "Initialization failed or server is stopping; inspect knowledge-index-status.", 503)

        try:
            result = await runtime.sync(rebuild=rebuild, force_full_hash=force_full_hash)
        except ToolError:
            if runtime.stopping or application.store is None:
                return _error("daemon_unavailable", "Initialization failed or server is stopping; inspect knowledge-index-status.", 503)
            return _error("sync_failed", "Index sync failed; inspect knowledge-index-status.", 500)
        except Exception:
            return _error("sync_failed", "Index sync failed; inspect knowledge-index-status.", 500)

        return JSONResponse(result)
```

Modify `src/knowledge_mcp/daemon.py`:
1. Replace top-level `from .server import create_application` (line 21) with a lazy wrapper function so `knowledge_mcp.daemon` stays stdlib-only on import while keeping `patch("knowledge_mcp.daemon.create_application")` intact:

```python
def create_application(*args, **kwargs):
    from .server import create_application as _create_application

    return _create_application(*args, **kwargs)
```

2. In `create_daemon_application(settings: Settings)` (lines 436–453), import and call `register_http_api(application, runtime)`:

```python
def create_daemon_application(settings: Settings):
    """Register tools/health without touching Qdrant, models or the state DB."""
    from .http_api import register_http_api

    runtime = _DaemonRuntime(settings)
    application = create_application(settings, lifespan=runtime.lifespan)
    runtime.application = application
    application.runtime_status = runtime.status

    @application.mcp.tool(name="knowledge-index-sync", description="Trigger synchronization of the local Vault index.")
    async def knowledge_index_sync(rebuild: bool = False, force_full_hash: bool = False) -> dict[str, Any]:
        return await runtime.sync(rebuild=rebuild, force_full_hash=force_full_hash)

    @application.mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        from starlette.responses import JSONResponse

        return JSONResponse({"status": runtime.status["state"], "pid": os.getpid()})

    register_http_api(application, runtime)
    return application
```

- [ ] **Step 4: Run tests to verify Task 1 passes (including existing daemon/wire tests)**

Run:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_http_api.py tests/test_daemon.py tests/test_mcp_wire.py tests/test_cli_paths.py -v
```
Expected: All PASS.

- [ ] **Step 5: Commit Task 1**

```bash
git add src/knowledge_mcp/http_api.py src/knowledge_mcp/daemon.py tests/test_http_api.py tests/test_cli_paths.py
git commit -m "feat(http-api): 데몬 경량 JSON REST 엔드포인트 추가 및 지연 import 경계 정리"
```

---

### Task 2: 표준 라이브러리 전용 데몬 클라이언트, 대기 루프 & 포매터 (`daemon_client.py`)

**Files:**
- Create: `src/knowledge_mcp/daemon_client.py`
- Create: `tests/test_daemon_client.py`

**Interfaces:**
- Consumes:
  - `GET /health`, `POST /api/find`, `GET /api/status`, `POST /api/sync` (from Task 1)
  - Optional `start_daemon: Callable[[], int]` callback injected by caller (`cli.py`)
- Produces (`src/knowledge_mcp/daemon_client.py`):
  - `EXIT_OK = 0`, `EXIT_ERROR = 1`, `EXIT_DAEMON_NOT_RUNNING = 2`, `EXIT_DAEMON_NOT_READY = 3`, `EXIT_TIMEOUT = 4`
  - `DaemonClientError`, `DaemonNotRunningError`, `DaemonNotReadyError`, `DaemonTimeoutError`, `DaemonApiError`
  - `validate_positive_timeout(value: float, name: str) -> float`
  - `configure_console_utf8() -> None`
  - `get_health(host: str, port: int, *, timeout: float = 1.0) -> dict[str, Any] | None`
  - `find_via_daemon(...) -> dict[str, Any]`
  - `status_via_daemon(...) -> dict[str, Any]`
  - `sync_via_daemon(...) -> dict[str, Any]`
  - `sync_succeeded(payload: dict[str, Any]) -> bool`
  - `format_json(data: Any) -> str`
  - `format_find_text(payload: dict[str, Any]) -> str`
  - `format_status_text(payload: dict[str, Any]) -> str`
  - `format_sync_text(payload: dict[str, Any]) -> str`

- [ ] **Step 1: Write failing tests in `tests/test_daemon_client.py`**

Create `tests/test_daemon_client.py`:

```python
"""Unit and real-HTTP tests for the stdlib-only daemon HTTP client."""

import io
import json
import subprocess
import sys
import threading
import urllib.error

import anyio
import pytest

from knowledge_mcp import cli, daemon
from knowledge_mcp.config import Settings
from knowledge_mcp.daemon_client import (
    EXIT_DAEMON_NOT_READY,
    EXIT_DAEMON_NOT_RUNNING,
    EXIT_ERROR,
    EXIT_TIMEOUT,
    DaemonApiError,
    DaemonNotReadyError,
    DaemonNotRunningError,
    DaemonTimeoutError,
    find_via_daemon,
    format_find_text,
    format_json,
    format_status_text,
    format_sync_text,
    status_via_daemon,
    sync_succeeded,
    sync_via_daemon,
    validate_positive_timeout,
)
from knowledge_mcp.indexer import IndexRunSummary
from knowledge_mcp.state import OperationLog
from mcp_test_helpers import serve_http
from test_server import FakeStore


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_daemon_client_import_is_stdlib_only():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, knowledge_mcp.daemon_client; "
            "heavy = {'torch', 'onnxruntime', 'fastembed', 'sentence_transformers', "
            "'fastmcp', 'mcp', 'pydantic', 'starlette', 'httpx2'}; "
            "assert not (heavy & sys.modules.keys())",
        ],
        check=True,
        timeout=30,
    )


def test_validate_positive_timeout_rejects_non_positive_or_non_finite():
    assert validate_positive_timeout(15.0, "--timeout") == 15.0
    for bad in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(DaemonApiError) as exc:
            validate_positive_timeout(bad, "--timeout")
        assert exc.value.exit_code == EXIT_ERROR


def test_status_never_auto_starts_when_daemon_down(monkeypatch):
    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: None)
    with pytest.raises(DaemonNotRunningError) as exc:
        status_via_daemon("127.0.0.1", 28765)
    assert exc.value.exit_code == EXIT_DAEMON_NOT_RUNNING


def test_find_no_auto_start_raises_exit_2(monkeypatch):
    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: None)
    started = []
    with pytest.raises(DaemonNotRunningError) as exc:
        find_via_daemon(
            "127.0.0.1",
            28765,
            {"query": "test"},
            auto_start=False,
            start_daemon=lambda: started.append(True) or 123,
        )
    assert exc.value.exit_code == EXIT_DAEMON_NOT_RUNNING
    assert started == []


def test_find_auto_starts_and_waits_through_starting_and_indexing(monkeypatch):
    states = iter([None, {"status": "starting"}, {"status": "starting"}, {"status": "indexing"}, {"status": "ready"}])
    started = []
    stderr = io.StringIO()

    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: next(states))
    monkeypatch.setattr("knowledge_mcp.daemon_client._http_json", lambda *a, **kw: {"result": [{"point_id": "p1"}]})

    result = find_via_daemon(
        "127.0.0.1",
        28765,
        {"query": "hello"},
        auto_start=True,
        wait=True,
        wait_timeout=5.0,
        start_daemon=lambda: started.append("started") or 999,
        stderr=stderr,
        poll_interval=0.001,
    )
    assert started == ["started"]
    assert result == {"result": [{"point_id": "p1"}]}
    progress = stderr.getvalue()
    assert "starting" in progress.lower()
    assert progress.count("Waiting for daemon (starting)") == 1
    assert progress.count("Waiting for daemon (indexing)") == 1


def test_find_no_wait_fails_fast_when_indexing(monkeypatch):
    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: {"status": "indexing"})
    with pytest.raises(DaemonNotReadyError) as exc:
        find_via_daemon("127.0.0.1", 28765, {"query": "hello"}, wait=False)
    assert exc.value.exit_code == EXIT_DAEMON_NOT_READY


def test_find_retries_once_on_503_indexing_race_when_waiting(monkeypatch):
    health_calls = iter([{"status": "ready"}, {"status": "indexing"}, {"status": "ready"}])
    http_attempts = 0
    stderr = io.StringIO()

    def fake_http(*args, **kwargs):
        nonlocal http_attempts
        http_attempts += 1
        if http_attempts == 1:
            raise DaemonNotReadyError("Index is indexing; retry shortly.", code="daemon_indexing")
        return {"result": [{"point_id": "after-race"}]}

    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: next(health_calls))
    monkeypatch.setattr("knowledge_mcp.daemon_client._http_json", fake_http)

    result = find_via_daemon(
        "127.0.0.1",
        28765,
        {"query": "race"},
        wait=True,
        wait_timeout=5.0,
        stderr=stderr,
        poll_interval=0.001,
    )
    assert http_attempts == 2
    assert result == {"result": [{"point_id": "after-race"}]}


def test_find_wait_timeout_raises_exit_4(monkeypatch):
    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: {"status": "indexing"})
    with pytest.raises(DaemonTimeoutError) as exc:
        find_via_daemon("127.0.0.1", 28765, {"query": "slow"}, wait=True, wait_timeout=0.02, poll_interval=0.005)
    assert exc.value.exit_code == EXIT_TIMEOUT


def test_sync_timeout_never_retries_and_returns_exit_4(monkeypatch):
    attempts = 0

    def fail_timeout(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise DaemonTimeoutError("Request timed out.")

    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: {"status": "ready"})
    monkeypatch.setattr("knowledge_mcp.daemon_client._http_json", fail_timeout)

    with pytest.raises(DaemonTimeoutError) as exc:
        sync_via_daemon("127.0.0.1", 28765, timeout=1.0)
    assert exc.value.exit_code == EXIT_TIMEOUT
    assert attempts == 1
    assert "knowledge-mcp status" in str(exc.value)


def test_sync_succeeded_checks_all_models():
    assert sync_succeeded({"m1": {"status": "completed", "failed": 0}}) is True
    assert sync_succeeded({"m1": {"status": "partial", "failed": 1}}) is False
    assert sync_succeeded({"m1": {"status": "completed", "failed": 0}, "m2": {"status": "partial", "failed": 0}}) is False


def test_text_and_json_formatters_preserve_korean_and_pointers():
    find_payload = {
        "result": [
            {
                "point_id": "p1",
                "document": "CUDA 공유 메모리 최적화 사례",
                "source_path": "20_Projects/cuda.md",
                "heading_path": ["최적화", "공유 메모리"],
                "start_line": 12,
                "end_line": 25,
                "page": None,
                "code_blocks": ["L30-L50 (cpp)"],
                "related_links_lines": "L80-L85",
                "score": 0.9123,
                "rerank_requested": True,
                "rerank_applied": True,
                "rerank_error": None,
            }
        ]
    }
    raw_json = format_json(find_payload)
    assert "CUDA 공유 메모리 최적화 사례" in raw_json
    assert json.loads(raw_json) == find_payload

    text = format_find_text(find_payload)
    assert "Found 1 result(s)" in text
    assert "rerank: applied" in text
    assert "20_Projects/cuda.md:L12-L25" in text
    assert "최적화 > 공유 메모리" in text
    assert "code_blocks: L30-L50 (cpp)" in text
    assert "related_links: L80-L85" in text
    assert "CUDA 공유 메모리 최적화 사례" in text
    assert format_find_text({"result": []}) == "No results found."

    status_text = format_status_text({
        "state": "ready",
        "phase": "idle",
        "collection": "bge_v1",
        "point_count": 42,
        "status": "completed",
        "models": {
            "dragonkue/BGE-m3-ko": {
                "status": "completed",
                "point_count": 42,
                "embedding_effective_dtype": "bfloat16",
                "embedding_device": "cuda",
            }
        },
        "reranker": {"model": "bge-reranker", "loaded": True, "device": "cuda", "last_fallback": None},
    })
    assert "state: ready" in status_text
    assert "point_count: 42" in status_text
    assert "bfloat16" in status_text

    sync_text = format_sync_text({
        "dragonkue/BGE-m3-ko": {
            "status": "completed",
            "added": 2,
            "changed": 1,
            "deleted": 0,
            "unchanged": 10,
            "skipped": 0,
            "failed": 0,
            "error_codes": [],
        }
    })
    assert "dragonkue/BGE-m3-ko" in sync_text
    assert "added=2" in sync_text


@pytest.mark.anyio
async def test_client_roundtrip_against_real_http_daemon(tmp_path, monkeypatch):
    settings = Settings(
        tmp_path / "vault",
        tmp_path / "runtime",
        Settings.DEFAULT_QDRANT_URL,
        "client_wire",
        Settings.DEFAULT_DENSE_MODEL,
        "test",
        project_root=tmp_path,
    )

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=3)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    async with serve_http(application.mcp) as mcp_url:
        host_port = mcp_url.removeprefix("http://").removesuffix("/mcp")
        host, port_str = host_port.split(":")
        port = int(port_str)

        found = await anyio.to_thread.run_sync(
            lambda: find_via_daemon(host, port, {"query": "한글 질의"}, wait=True, wait_timeout=5.0, poll_interval=0.01)
        )
        assert found["result"][0]["source_path"] == "note.md"

        status = await anyio.to_thread.run_sync(lambda: status_via_daemon(host, port))
        assert status["state"] == "ready"
        assert status["collection"] == "client_wire"

        synced = await anyio.to_thread.run_sync(lambda: sync_via_daemon(host, port))
        assert synced[settings.dense_model]["unchanged"] == 3
```

- [ ] **Step 2: Run failing tests to verify they fail**

Run:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daemon_client.py -v
```
Expected: FAIL (`ModuleNotFoundError: No module named 'knowledge_mcp.daemon_client'`).

- [ ] **Step 3: Implement `src/knowledge_mcp/daemon_client.py`**

Create `src/knowledge_mcp/daemon_client.py`:

```python
"""Stdlib-only HTTP client, readiness wait loop, and formatters for CLI daemon commands."""

from __future__ import annotations

import json
import math
import sys
import time
from typing import Any, Callable, TextIO
import urllib.error
import urllib.request


EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DAEMON_NOT_RUNNING = 2
EXIT_DAEMON_NOT_READY = 3
EXIT_TIMEOUT = 4

_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class DaemonClientError(RuntimeError):
    exit_code = EXIT_ERROR

    def __init__(self, message: str, *, code: str | None = None, exit_code: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        if exit_code is not None:
            self.exit_code = exit_code


class DaemonNotRunningError(DaemonClientError):
    exit_code = EXIT_DAEMON_NOT_RUNNING


class DaemonNotReadyError(DaemonClientError):
    exit_code = EXIT_DAEMON_NOT_READY


class DaemonTimeoutError(DaemonClientError):
    exit_code = EXIT_TIMEOUT


class DaemonApiError(DaemonClientError):
    exit_code = EXIT_ERROR


def configure_console_utf8() -> None:
    """Prevent CP949/Windows console encoding errors when printing Korean text."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def validate_positive_timeout(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise DaemonApiError(f"{name} must be a finite positive number.", code="invalid_argument")
    return float(value)


def _is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, TimeoutError):
        return True
    return False


def get_health(host: str, port: int, *, timeout: float = 1.0) -> dict[str, Any] | None:
    """Return parsed /health JSON payload when reachable, or None when unreachable."""
    req = urllib.request.Request(f"http://{host}:{port}/health", method="GET")
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as response:
            if response.status != 200:
                return None
            body = json.loads(response.read().decode("utf-8"))
            return body if isinstance(body, dict) else {"status": "unknown"}
    except Exception:
        return None


def _http_json(
    method: str,
    host: str,
    port: int,
    path: str,
    *,
    payload: dict[str, Any] | None = None,
    timeout: float,
    timeout_message: str | None = None,
) -> dict[str, Any]:
    data: bytes | None = None
    headers: dict[str, str] = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(f"http://{host}:{port}{path}", data=data, headers=headers, method=method)
    try:
        with _LOCAL_OPENER.open(req, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise DaemonApiError("Daemon returned an unexpected response shape.", code="invalid_response")
            return parsed
    except urllib.error.HTTPError as exc:
        body_code: str | None = None
        body_error: str | None = None
        try:
            err_body = json.loads(exc.read().decode("utf-8"))
            if isinstance(err_body, dict):
                body_code = err_body.get("code")
                body_error = err_body.get("error")
        except Exception:
            pass
        message = body_error or f"Daemon returned HTTP {exc.code}."
        if exc.code == 503:
            raise DaemonNotReadyError(message, code=body_code) from None
        raise DaemonApiError(message, code=body_code) from None
    except Exception as exc:
        if _is_timeout_error(exc):
            raise DaemonTimeoutError(timeout_message or f"Request timed out after {timeout}s.", code="timeout") from None
        if isinstance(exc, urllib.error.URLError) or isinstance(exc, OSError):
            raise DaemonNotRunningError(
                f"Daemon is not running on http://{host}:{port}. Run 'knowledge-mcp daemon start' first.",
                code="daemon_not_running",
            ) from None
        if isinstance(exc, DaemonClientError):
            raise
        raise DaemonApiError(f"Unexpected daemon client error: {type(exc).__name__}", code="client_error") from None


def _emit(stderr: TextIO | None, message: str) -> None:
    target = sys.stderr if stderr is None else stderr
    print(message, file=target, flush=True)


def _ensure_ready(
    host: str,
    port: int,
    *,
    wait_states: frozenset[str],
    auto_start: bool,
    wait: bool,
    deadline: float,
    start_daemon: Callable[[], int] | None,
    stderr: TextIO | None,
    poll_interval: float,
) -> None:
    health = get_health(host, port)
    if health is None:
        if not auto_start:
            raise DaemonNotRunningError(
                f"Daemon is not running on http://{host}:{port}. Run 'knowledge-mcp daemon start' or omit --no-auto-start.",
                code="daemon_not_running",
            )
        if start_daemon is None:
            raise DaemonNotRunningError(
                f"Daemon is not running on http://{host}:{port} and no launcher was configured.",
                code="daemon_not_running",
            )
        _emit(stderr, "Daemon is not running; starting...")
        start_daemon()
        health = get_health(host, port)

    last_reported: str | None = None
    while True:
        if health is None:
            if time.monotonic() >= deadline:
                raise DaemonTimeoutError(
                    f"Timed out waiting for daemon listener on http://{host}:{port}.",
                    code="wait_timeout",
                )
            time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
            health = get_health(host, port)
            continue

        state = str(health.get("status", "unknown"))
        if state not in wait_states:
            return
        if not wait:
            raise DaemonNotReadyError(
                f"Daemon is currently '{state}'; retry shortly or omit --no-wait.",
                code=f"daemon_{state}",
            )
        if state != last_reported:
            _emit(stderr, f"Waiting for daemon ({state})...")
            last_reported = state
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DaemonTimeoutError(
                f"Timed out waiting for daemon to leave '{state}' state. Check 'knowledge-mcp status'.",
                code="wait_timeout",
            )
        time.sleep(min(poll_interval, remaining))
        health = get_health(host, port)


def find_via_daemon(
    host: str,
    port: int,
    payload: dict[str, Any],
    *,
    timeout: float = 30.0,
    wait_timeout: float = 120.0,
    auto_start: bool = True,
    wait: bool = True,
    start_daemon: Callable[[], int] | None = None,
    stderr: TextIO | None = None,
    poll_interval: float = 0.5,
) -> dict[str, Any]:
    timeout = validate_positive_timeout(timeout, "--timeout")
    wait_timeout = validate_positive_timeout(wait_timeout, "--wait-timeout")
    deadline = time.monotonic() + wait_timeout

    while True:
        _ensure_ready(
            host,
            port,
            wait_states=frozenset({"starting", "indexing"}),
            auto_start=auto_start,
            wait=wait,
            deadline=deadline,
            start_daemon=start_daemon,
            stderr=stderr,
            poll_interval=poll_interval,
        )
        try:
            return _http_json("POST", host, port, "/api/find", payload=payload, timeout=timeout)
        except DaemonNotReadyError as exc:
            if exc.code in {"daemon_starting", "daemon_indexing"} and wait and time.monotonic() < deadline:
                auto_start = False
                continue
            raise


def status_via_daemon(host: str, port: int, *, timeout: float = 5.0) -> dict[str, Any]:
    timeout = validate_positive_timeout(timeout, "--timeout")
    if get_health(host, port, timeout=min(1.0, timeout)) is None:
        raise DaemonNotRunningError(
            f"Daemon is not running on http://{host}:{port}. Run 'knowledge-mcp daemon start' first.",
            code="daemon_not_running",
        )
    return _http_json("GET", host, port, "/api/status", timeout=timeout)


def sync_via_daemon(
    host: str,
    port: int,
    *,
    rebuild: bool = False,
    force_full_hash: bool = False,
    timeout: float = 300.0,
    wait_timeout: float = 120.0,
    auto_start: bool = True,
    wait: bool = True,
    start_daemon: Callable[[], int] | None = None,
    stderr: TextIO | None = None,
    poll_interval: float = 0.5,
) -> dict[str, Any]:
    timeout = validate_positive_timeout(timeout, "--timeout")
    wait_timeout = validate_positive_timeout(wait_timeout, "--wait-timeout")
    deadline = time.monotonic() + wait_timeout

    _ensure_ready(
        host,
        port,
        wait_states=frozenset({"starting"}),
        auto_start=auto_start,
        wait=wait,
        deadline=deadline,
        start_daemon=start_daemon,
        stderr=stderr,
        poll_interval=poll_interval,
    )
    return _http_json(
        "POST",
        host,
        port,
        "/api/sync",
        payload={"rebuild": bool(rebuild), "force_full_hash": bool(force_full_hash)},
        timeout=timeout,
        timeout_message=(
            f"Sync request timed out after {timeout}s. Do not automatically resend sync; "
            "inspect 'knowledge-mcp status' to check progress."
        ),
    )


def sync_succeeded(payload: dict[str, Any]) -> bool:
    if not payload:
        return False
    for summary in payload.values():
        if not isinstance(summary, dict):
            return False
        if summary.get("failed", 0) > 0 or summary.get("status") != "completed":
            return False
    return True


def format_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2)


def format_find_text(payload: dict[str, Any]) -> str:
    results = payload.get("result", [])
    if not results:
        return "No results found."

    first = results[0]
    if first.get("rerank_applied"):
        rerank_label = "applied"
    elif first.get("rerank_requested"):
        err = first.get("rerank_error")
        rerank_label = f"fallback ({err})" if err else "fallback"
    else:
        rerank_label = "off"

    lines = [f"Found {len(results)} result(s) [rerank: {rerank_label}]"]
    for index, item in enumerate(results, start=1):
        source = item.get("source_path", "")
        start_line = item.get("start_line")
        end_line = item.get("end_line")
        page = item.get("page")
        if start_line is not None and end_line is not None:
            location = f"{source}:L{start_line}-L{end_line}"
        elif page is not None:
            location = f"{source} (page {page})"
        else:
            location = source

        headings = " > ".join(item.get("heading_path") or [])
        score = item.get("score", 0.0)
        header = f"[{index}] score={score:.4f} | {location}"
        if headings:
            header += f" | {headings}"
        lines.append("")
        lines.append(header)

        code_blocks = item.get("code_blocks") or []
        if code_blocks:
            lines.append(f"    code_blocks: {', '.join(code_blocks)}")
        related_links = item.get("related_links_lines")
        if related_links:
            lines.append(f"    related_links: {related_links}")
        document = (item.get("document") or "").strip()
        if document:
            lines.append(document)
    return "\n".join(lines)


def format_status_text(payload: dict[str, Any]) -> str:
    lines = [
        f"state: {payload.get('state', 'unknown')} (phase: {payload.get('phase', 'unknown')})",
        f"collection: {payload.get('collection')} | status: {payload.get('status')} | point_count: {payload.get('point_count')}",
    ]
    if payload.get("last_error"):
        lines.append(f"last_error: {payload['last_error']}")
    if payload.get("warmup_error"):
        lines.append(f"warmup_error: {payload['warmup_error']}")

    models = payload.get("models")
    if isinstance(models, dict) and models:
        lines.append("models:")
        for model_name, details in models.items():
            if not isinstance(details, dict):
                continue
            lines.append(
                f"  - {model_name}: status={details.get('status')}, "
                f"points={details.get('point_count')}, "
                f"device={details.get('embedding_device')}, "
                f"dtype={details.get('embedding_effective_dtype')}"
            )

    reranker = payload.get("reranker")
    if isinstance(reranker, dict) and reranker:
        lines.append(
            f"reranker: {reranker.get('model')} | loaded={reranker.get('loaded')} | "
            f"device={reranker.get('device')} | dtype={reranker.get('effective_dtype')} | "
            f"last_fallback={reranker.get('last_fallback')}"
        )

    progress = payload.get("progress")
    if isinstance(progress, dict) and any(progress.values()):
        lines.append(f"progress: {json.dumps(progress, ensure_ascii=False)}")
    return "\n".join(lines)


def format_sync_text(payload: dict[str, Any]) -> str:
    if not payload:
        return "No models synced."
    lines = []
    for model_name, summary in payload.items():
        if not isinstance(summary, dict):
            lines.append(f"{model_name}: {summary}")
            continue
        errors = summary.get("error_codes") or []
        suffix = f" | errors={','.join(errors)}" if errors else ""
        lines.append(
            f"{model_name}: status={summary.get('status')} "
            f"(added={summary.get('added', 0)}, changed={summary.get('changed', 0)}, "
            f"deleted={summary.get('deleted', 0)}, unchanged={summary.get('unchanged', 0)}, "
            f"skipped={summary.get('skipped', 0)}, failed={summary.get('failed', 0)}){suffix}"
        )
    return "\n".join(lines)
```

- [ ] **Step 4: Run tests to verify Task 2 passes**

Run:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_daemon_client.py -v
```
Expected: All PASS.

- [ ] **Step 5: Commit Task 2**

```bash
git add src/knowledge_mcp/daemon_client.py tests/test_daemon_client.py
git commit -m "feat(cli-client): 표준 라이브러리 전용 데몬 HTTP 클라이언트 및 출력 포매터 추가"
```

---

### Task 3: `cli.py`에 `find`, `status`, `sync` 서브커맨드 통합

**Files:**
- Modify: `src/knowledge_mcp/cli.py:72-225`
- Modify: `tests/test_cli_paths.py`

**Interfaces:**
- Consumes:
  - `DaemonClientError`, `configure_console_utf8`, `find_via_daemon`, `status_via_daemon`, `sync_via_daemon`, `sync_succeeded`, `format_json`, `format_find_text`, `format_status_text`, `format_sync_text` (`src/knowledge_mcp/daemon_client.py`)
  - `Settings.from_env`, `start_daemon_process` (`src/knowledge_mcp/cli.py`)
- Produces:
  - CLI subcommands: `knowledge-mcp find <query...>`, `knowledge-mcp status`, `knowledge-mcp sync`
  - `_split_csv_values(values: list[str] | None) -> list[str] | None`

- [ ] **Step 1: Write failing CLI tests in `tests/test_cli_paths.py`**

Append to `tests/test_cli_paths.py`:

```python
def test_cli_find_parses_multiword_query_and_csv_filters(monkeypatch, capsys):
    import json
    from knowledge_mcp import cli

    captured = {}

    def unexpected_from_env(_):
        raise AssertionError("Settings.from_env should not be called when daemon is running")

    def fake_find(host, port, payload, **kwargs):
        captured["host"] = host
        captured["port"] = port
        captured["payload"] = payload
        captured["kwargs"] = kwargs
        return {
            "result": [
                {
                    "point_id": "p1",
                    "document": "본문",
                    "source_path": "note.md",
                    "heading_path": ["헤딩"],
                    "start_line": 1,
                    "end_line": 3,
                    "score": 0.88,
                    "rerank_requested": False,
                    "rerank_applied": False,
                    "rerank_error": None,
                }
            ]
        }

    monkeypatch.setattr(cli.Settings, "from_env", unexpected_from_env)
    monkeypatch.setattr("knowledge_mcp.daemon_client.find_via_daemon", fake_find)

    code = cli.main([
        "find", "CUDA", "최적화",
        "-n", "5",
        "-t", "diary,experience",
        "-t", "award",
        "-f", "md,txt",
        "--created-from", "2025-01-01",
        "--created-to", "2025-12-31",
        "--modified-from", "2025-02-01",
        "--modified-to", "2025-11-30",
        "--include-private",
        "--no-rerank",
        "--no-auto-start",
        "--no-wait",
        "--port", "29999",
    ])
    assert code == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 29999
    assert captured["payload"] == {
        "query": "CUDA 최적화",
        "limit": 5,
        "document_type": ["diary", "experience", "award"],
        "file_type": ["md", "txt"],
        "created_from": "2025-01-01",
        "created_to": "2025-12-31",
        "modified_from": "2025-02-01",
        "modified_to": "2025-11-30",
        "include_private": True,
        "rerank": False,
    }
    assert captured["kwargs"]["auto_start"] is False
    assert captured["kwargs"]["wait"] is False
    parsed_stdout = json.loads(capsys.readouterr().out)
    assert parsed_stdout["result"][0]["source_path"] == "note.md"


def test_cli_find_text_mode_and_error_exit_codes(monkeypatch, capsys):
    from knowledge_mcp import cli
    from knowledge_mcp.daemon_client import DaemonNotRunningError, DaemonNotReadyError, DaemonTimeoutError

    monkeypatch.setattr(
        "knowledge_mcp.daemon_client.find_via_daemon",
        lambda *a, **kw: {"result": []},
    )
    assert cli.main(["find", "없음", "--text"]) == 0
    assert capsys.readouterr().out.strip() == "No results found."

    for exc, expected_code in (
        (DaemonNotRunningError("not running"), 2),
        (DaemonNotReadyError("indexing"), 3),
        (DaemonTimeoutError("timed out"), 4),
    ):
        monkeypatch.setattr(
            "knowledge_mcp.daemon_client.find_via_daemon",
            lambda *a, _exc=exc, **kw: (_ for _ in ()).throw(_exc),
        )
        assert cli.main(["find", "질의"]) == expected_code
        out = capsys.readouterr()
        assert out.out == ""
        assert str(exc) in out.err


def test_cli_status_and_sync_commands(monkeypatch, capsys):
    import json
    from knowledge_mcp import cli

    monkeypatch.setattr(cli.Settings, "from_env", lambda _: (_ for _ in ()).throw(AssertionError("unexpected from_env")))
    monkeypatch.setattr(
        "knowledge_mcp.daemon_client.status_via_daemon",
        lambda host, port, timeout: {"state": "ready", "phase": "idle", "collection": "c1", "point_count": 10, "status": "completed"},
    )
    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"

    assert cli.main(["status", "--text"]) == 0
    assert "state: ready" in capsys.readouterr().out

    sync_captured = {}

    def fake_sync(host, port, **kwargs):
        sync_captured.update(kwargs)
        return {"m1": {"status": "partial", "added": 0, "changed": 0, "deleted": 0, "unchanged": 1, "skipped": 0, "failed": 1, "error_codes": ["parse_failed"]}}

    monkeypatch.setattr("knowledge_mcp.daemon_client.sync_via_daemon", fake_sync)
    assert cli.main(["sync", "--rebuild", "--force-full-hash"]) == 1
    assert sync_captured["rebuild"] is True
    assert sync_captured["force_full_hash"] is True
    assert json.loads(capsys.readouterr().out)["m1"]["failed"] == 1
```

- [ ] **Step 2: Run failing tests to verify they fail**

Run:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_cli_paths.py -k "cli_find or cli_status_and_sync" -v
```
Expected: FAIL (`SystemExit: 2` — invalid choice `'find'` / `'status'` / `'sync'`).

- [ ] **Step 3: Update `src/knowledge_mcp/cli.py`**

Add helper `_split_csv_values`, register `find`, `status`, `sync` parsers in `_parser()`, and handle them in `main()` BEFORE calling `Settings.from_env(client_name)` so running-daemon queries require no `KNOWLEDGE_VAULT_ROOT`:

```python
def _split_csv_values(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    parsed = [part.strip() for item in values for part in item.split(",") if part.strip()]
    return parsed or None
```

In `_parser()`:

```python
    # find command
    find_parser = subparsers.add_parser("find", help="Search the Vault via the running daemon")
    find_parser.add_argument("query", nargs="+", help="Search query text")
    find_parser.add_argument("-n", "--limit", type=int, default=8, help="Max results (1-20)")
    find_parser.add_argument("-t", "--document-type", action="append", help="Filter by document_type (repeatable or comma-separated)")
    find_parser.add_argument("-f", "--file-type", action="append", help="Filter by file_type (md, txt, pdf; repeatable or comma-separated)")
    find_parser.add_argument("--created-from", default=None, help="Filter created date from (YYYY-MM-DD)")
    find_parser.add_argument("--created-to", default=None, help="Filter created date to (YYYY-MM-DD)")
    find_parser.add_argument("--modified-from", default=None, help="Filter modified date from (YYYY-MM-DD)")
    find_parser.add_argument("--modified-to", default=None, help="Filter modified date to (YYYY-MM-DD)")
    find_parser.add_argument("--include-private", action="store_true", help="Include security: private documents")
    find_parser.add_argument("--no-rerank", action="store_true", help="Disable cross-encoder reranking")
    find_parser.add_argument("--embedding-model", default=None, help="Explicit embedding model name")
    find_parser.add_argument("--text", action="store_true", help="Print human-readable summary instead of JSON")
    find_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    find_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
    find_parser.add_argument("--timeout", type=float, default=30.0, help="HTTP request timeout in seconds")
    find_parser.add_argument("--wait-timeout", type=float, default=120.0, help="Daemon readiness wait timeout in seconds")
    find_parser.add_argument("--no-auto-start", action="store_true", help="Fail instead of starting a stopped daemon")
    find_parser.add_argument("--no-wait", action="store_true", help="Fail immediately if daemon is starting or indexing")
    find_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")

    # status command
    status_parser = subparsers.add_parser("status", help="Inspect daemon and index status")
    status_parser.add_argument("--text", action="store_true", help="Print human-readable summary instead of JSON")
    status_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    status_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
    status_parser.add_argument("--timeout", type=float, default=5.0, help="HTTP request timeout in seconds")

    # sync command
    sync_parser = subparsers.add_parser("sync", help="Trigger incremental sync via the running daemon")
    sync_parser.add_argument("--rebuild", action="store_true", help="Delete collection and rebuild index from scratch")
    sync_parser.add_argument("--force-full-hash", action="store_true", help="Read and hash every source even when file stats match")
    sync_parser.add_argument("--text", action="store_true", help="Print human-readable summary instead of JSON")
    sync_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    sync_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
    sync_parser.add_argument("--timeout", type=float, default=300.0, help="HTTP request timeout in seconds")
    sync_parser.add_argument("--wait-timeout", type=float, default=120.0, help="Daemon readiness wait timeout in seconds")
    sync_parser.add_argument("--no-auto-start", action="store_true", help="Fail instead of starting a stopped daemon")
    sync_parser.add_argument("--no-wait", action="store_true", help="Fail immediately if daemon is still starting")
    sync_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
```

In `main(argv)`:

```python
def main(argv: list[str] | None = None) -> int:
    from . import daemon_client

    args = _parser().parse_args(argv)
    command = args.command or "serve"
    client_name = getattr(args, "client", "codex")
    host = getattr(args, "host", DEFAULT_DAEMON_HOST)
    port = getattr(args, "port", DEFAULT_DAEMON_PORT)

    try:
        if command in {"find", "status", "sync"}:
            daemon_client.configure_console_utf8()

            def _launch_daemon() -> int:
                return start_daemon_process(Settings.from_env(client_name), port=port, host=host)

            if command == "find":
                payload: dict[str, object] = {
                    "query": " ".join(args.query),
                    "limit": args.limit,
                    "include_private": args.include_private,
                    "rerank": not args.no_rerank,
                }
                document_type = _split_csv_values(args.document_type)
                if document_type is not None:
                    payload["document_type"] = document_type
                file_type = _split_csv_values(args.file_type)
                if file_type is not None:
                    payload["file_type"] = file_type
                for field in ("created_from", "created_to", "modified_from", "modified_to", "embedding_model"):
                    value = getattr(args, field)
                    if value is not None:
                        payload[field] = value

                result = daemon_client.find_via_daemon(
                    host,
                    port,
                    payload,
                    timeout=args.timeout,
                    wait_timeout=args.wait_timeout,
                    auto_start=not args.no_auto_start,
                    wait=not args.no_wait,
                    start_daemon=_launch_daemon,
                )
                print(daemon_client.format_find_text(result) if args.text else daemon_client.format_json(result))
                return daemon_client.EXIT_OK

            if command == "status":
                result = daemon_client.status_via_daemon(host, port, timeout=args.timeout)
                print(daemon_client.format_status_text(result) if args.text else daemon_client.format_json(result))
                return daemon_client.EXIT_OK

            result = daemon_client.sync_via_daemon(
                host,
                port,
                rebuild=args.rebuild,
                force_full_hash=args.force_full_hash,
                timeout=args.timeout,
                wait_timeout=args.wait_timeout,
                auto_start=not args.no_auto_start,
                wait=not args.no_wait,
                start_daemon=_launch_daemon,
            )
            print(daemon_client.format_sync_text(result) if args.text else daemon_client.format_json(result))
            return daemon_client.EXIT_OK if daemon_client.sync_succeeded(result) else daemon_client.EXIT_ERROR

        settings = Settings.from_env(client_name)
        # Keep existing lines 147-218 (daemon / serve / backfill-embedding-text / index / rebuild) verbatim here.
    except daemon_client.DaemonClientError as exc:
        print(f"knowledge-mcp: {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        print(f"knowledge-mcp: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
```

- [ ] **Step 4: Run tests to verify Task 3 passes**

Run:
```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_cli_paths.py tests/test_daemon_client.py tests/test_http_api.py -v
```
Expected: All PASS.

- [ ] **Step 5: Commit Task 3**

```bash
git add src/knowledge_mcp/cli.py tests/test_cli_paths.py
git commit -m "feat(cli): 데몬 연결형 find/status/sync CLI 서브커맨드 추가"
```

---

### Task 4: 문서·스킬 동기화 및 전체 테스트 회귀 검증

**Files:**
- Modify: `README.md`
- Modify: `docs/user-guide-ko.md`
- Modify: `.agents/skills/querying-obsidian-knowledge/SKILL.md`

**Interfaces:**
- Documents verified REST endpoints (`/api/find`, `/api/status`, `/api/sync`), CLI commands (`knowledge-mcp find`, `knowledge-mcp status`, `knowledge-mcp sync`), flags (`--text`, `--no-auto-start`, `--no-wait`, `--limit/-n`, `-t/--document-type`, `-f/--file-type`, `--no-rerank`, `--include-private`, `--rebuild`, `--force-full-hash`), exit codes (`0`, `1`, `2`, `3`, `4`), and agent CLI fallback/direct usage.

- [ ] **Step 1: Update `README.md`**

Update:
1. ASCII architecture diagram (around lines 76–97) to show both `[ AI MCP Clients ] -> serve -> /mcp` and `[ CLI / AI Agent Shell ] -> knowledge-mcp find|status|sync -> /api/find, /api/status, /api/sync` connecting to the single HTTP daemon (`127.0.0.1:28765`).
2. Add a concise **4.4 Direct CLI Queries (Without MCP Registration)** subsection showing `knowledge-mcp find`, `knowledge-mcp status`, `knowledge-mcp sync`, `--text`, auto-start/wait flags, exit codes (`0`/`1`/`2`/`3`/`4`), and noting that an already-running daemon can be queried without re-exporting `KNOWLEDGE_VAULT_ROOT`.
3. In Section 6, note the 1:1 HTTP REST parity (`POST /api/find`, `GET /api/status`, `POST /api/sync`) sharing the same `HostOriginGuardMiddleware` and privacy guarantees as `/mcp`.

- [ ] **Step 2: Update `docs/user-guide-ko.md`**

Update:
1. Section 1 ASCII architecture diagram to reflect both MCP (`/mcp`) and CLI REST (`/api/*`) paths on the single HTTP daemon.
2. Add **3.4 데몬 연결형 CLI 직접 질의 (`find`, `status`, `sync`)** right after `3.3` with PowerShell/CMD examples (JSON 기본 출력, `--text` 요약 출력, 필터 옵션, `--no-auto-start`/`--no-wait`, 종료 코드 표, 사내 MCP 미등록 환경에서의 단독 운영 방법).

- [ ] **Step 3: Update `.agents/skills/querying-obsidian-knowledge/SKILL.md`**

Update:
1. Section 1 (`Tool Invocation Architecture and Client-Specific Protocols`): Add **CLI Direct Mode (No-MCP / Corporate Policy Environments)** as a first-class invocation method alongside Native Bindings and Antigravity Lazy MCP:
   - Prefer MCP when `obsidian_knowledge` is registered.
   - When MCP is unavailable or restricted by policy, invoke `knowledge-mcp find`, `knowledge-mcp status`, and `knowledge-mcp sync` via shell instead of falling back to plain grep/PowerShell keyword search.
2. Section 2 (`A. Search`, `B. Index Status Check`, `C. Index Synchronization`): Add exact CLI invocation examples (`knowledge-mcp find "<query>" --limit 8`, `knowledge-mcp status`, `knowledge-mcp sync`), note default stdout is MCP-parity JSON (`{"result": [...]}`), and note exit codes (`0`/`1`/`2`/`3`/`4`) and no-retry-on-sync-timeout rule.

- [ ] **Step 4: Run full regression test suite**

Run:
```powershell
.\.venv\Scripts\python.exe -m pytest
```
Expected: All existing and new tests PASS (`0 failed`).

- [ ] **Step 5: Commit Task 4**

```bash
git add README.md docs/user-guide-ko.md .agents/skills/querying-obsidian-knowledge/SKILL.md
git commit -m "docs(cli): 데몬 REST API·CLI 직접 질의 가이드 및 에이전트 스킬 갱신"
```
