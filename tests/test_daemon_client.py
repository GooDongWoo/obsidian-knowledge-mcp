"""Unit and real-HTTP tests for the stdlib-only daemon HTTP client."""

import io
import json
import subprocess
import sys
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
    _http_json,
    configure_console_utf8,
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
    sleeps = []
    stderr = io.StringIO()

    def fake_http(*args, **kwargs):
        nonlocal http_attempts
        http_attempts += 1
        if http_attempts == 1:
            raise DaemonNotReadyError("Index is indexing; retry shortly.", code="daemon_indexing")
        return {"result": [{"point_id": "after-race"}]}

    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: next(health_calls))
    monkeypatch.setattr("knowledge_mcp.daemon_client._http_json", fake_http)
    monkeypatch.setattr("knowledge_mcp.daemon_client.time.sleep", lambda s: sleeps.append(s))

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
    assert len(sleeps) >= 2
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
        raise TimeoutError("timed out")

    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", lambda *a, **kw: {"status": "ready"})
    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", fail_timeout)

    with pytest.raises(DaemonTimeoutError) as exc:
        sync_via_daemon("127.0.0.1", 28765, timeout=1.0)
    assert exc.value.exit_code == EXIT_TIMEOUT
    assert attempts == 1
    assert "knowledge-mcp status" in str(exc.value)


def test_sync_succeeded_checks_all_models():
    assert sync_succeeded({"m1": {"status": "completed", "failed": 0}}) is True
    assert sync_succeeded({"m1": {"status": "partial", "failed": 1}}) is False
    assert sync_succeeded({"m1": {"status": "partial", "failed": 0}}) is False
    assert sync_succeeded({"m1": {"status": "completed", "failed": 0}, "m2": {"status": "partial", "failed": 0}}) is False


def test_sync_status_fallback_when_status_missing():
    completed_legacy = {"m1": {"added": 1, "failed": 0}}
    partial_legacy = {"m1": {"added": 0, "failed": 1}}
    assert sync_succeeded(completed_legacy) is True
    assert sync_succeeded(partial_legacy) is False
    assert "status=completed" in format_sync_text(completed_legacy)
    assert "status=partial" in format_sync_text(partial_legacy)
    assert sync_succeeded({"m1": {"status": "partial", "failed": 0}}) is False


def test_http_json_error_mapping(monkeypatch):
    def _raise_http(code: int, body: dict[str, str]):
        def opener(*args, **kwargs):
            raise urllib.error.HTTPError(
                url="http://127.0.0.1:28765/api/find",
                code=code,
                msg="err",
                hdrs=None,
                fp=io.BytesIO(json.dumps(body).encode("utf-8")),
            )

        monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", opener)

    for status_code, expected_code in ((400, "invalid_request"), (422, "validation_error"), (500, "search_failed")):
        _raise_http(status_code, {"code": expected_code, "error": f"bad {status_code}"})
        with pytest.raises(DaemonApiError) as exc:
            _http_json("POST", "127.0.0.1", 28765, "/api/find", payload={"query": "q"}, timeout=1.0)
        assert exc.value.exit_code == EXIT_ERROR
        assert exc.value.code == expected_code
        assert f"bad {status_code}" in str(exc.value)

    _raise_http(503, {"code": "daemon_indexing", "error": "busy"})
    with pytest.raises(DaemonNotReadyError) as exc:
        _http_json("POST", "127.0.0.1", 28765, "/api/find", payload={"query": "q"}, timeout=1.0)
    assert exc.value.exit_code == EXIT_DAEMON_NOT_READY
    assert exc.value.code == "daemon_indexing"

    def raise_refused(*args, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", raise_refused)
    with pytest.raises(DaemonNotRunningError) as exc:
        _http_json("GET", "127.0.0.1", 28765, "/api/status", timeout=1.0)
    assert exc.value.exit_code == EXIT_DAEMON_NOT_RUNNING

    def raise_timeout(*args, **kwargs):
        raise urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", raise_timeout)
    with pytest.raises(DaemonTimeoutError) as exc:
        _http_json("GET", "127.0.0.1", 28765, "/api/status", timeout=1.0)
    assert exc.value.exit_code == EXIT_TIMEOUT


def test_configure_console_utf8_reconfigures_and_tolerates_plain_streams(monkeypatch):
    calls = []

    class ReconfigurableStream:
        def __init__(self, name: str):
            self.name = name

        def reconfigure(self, **kwargs):
            calls.append((self.name, kwargs))

    class PlainStream:
        pass

    monkeypatch.setattr(sys, "stdout", ReconfigurableStream("stdout"))
    monkeypatch.setattr(sys, "stderr", PlainStream())
    configure_console_utf8()
    assert calls == [("stdout", {"encoding": "utf-8", "errors": "replace"})]


def test_text_and_json_formatters_preserve_unicode_and_pointers():
    find_payload = {
        "result": [
            {
                "point_id": "p1",
                "document": "CUDA shared memory optimization — café",
                "source_path": "Projects/cuda.md",
                "heading_path": ["Optimization", "Shared Memory"],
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
    assert "CUDA shared memory optimization — café" in raw_json
    assert json.loads(raw_json) == find_payload

    text = format_find_text(find_payload)
    assert "Found 1 result(s)" in text
    assert "rerank: applied" in text
    assert "Projects/cuda.md:L12-L25" in text
    assert "Optimization > Shared Memory" in text
    assert "code_blocks: L30-L50 (cpp)" in text
    assert "related_links: L80-L85" in text
    assert "CUDA shared memory optimization — café" in text
    assert format_find_text({"result": []}) == "No results found."
    assert "score=0.0000" in format_find_text({"result": [{"source_path": "a.md", "score": None, "document": "x"}]})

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
            lambda: find_via_daemon(host, port, {"query": "sample query"}, wait=True, wait_timeout=5.0, poll_interval=0.01)
        )
        assert found["result"][0]["source_path"] == "note.md"

        status = await anyio.to_thread.run_sync(lambda: status_via_daemon(host, port))
        assert status["state"] == "ready"
        assert status["collection"] == "client_wire"

        synced = await anyio.to_thread.run_sync(lambda: sync_via_daemon(host, port))
        assert synced[settings.dense_model]["unchanged"] == 3
        assert synced[settings.dense_model]["status"] == "completed"
        assert sync_succeeded(synced) is True
        assert "status=completed" in format_sync_text(synced)

        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("NO_PROXY", "")
        assert await anyio.to_thread.run_sync(lambda: daemon.is_daemon_running(port=port, host=host)) is True
        proxied_status = await anyio.to_thread.run_sync(lambda: status_via_daemon(host, port))
        assert proxied_status["state"] == "ready"


def test_bearer_header_sent_on_find_status_sync_and_401_raises_auth_error(monkeypatch):
    from knowledge_mcp.daemon_client import EXIT_AUTH_ERROR, DaemonAuthError

    assert EXIT_AUTH_ERROR == 5

    captured_requests = []

    class FakeResponse:
        def __init__(self, body: dict):
            self.status = 200
            self._raw = json.dumps(body).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_open(req, timeout=None):
        captured_requests.append((req.get_method(), req.full_url, req.get_header("Authorization"), timeout))
        if req.full_url.endswith("/health"):
            return FakeResponse({"status": "ready"})
        if req.full_url.endswith("/api/find"):
            return FakeResponse({"result": []})
        if req.full_url.endswith("/api/status"):
            return FakeResponse({"state": "ready"})
        if req.full_url.endswith("/api/sync"):
            return FakeResponse({"m1": {"status": "completed", "failed": 0}})
        raise AssertionError(f"Unexpected URL: {req.full_url}")

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", fake_open)

    find_via_daemon(
        "127.0.0.1",
        28765,
        {"query": "auth test"},
        token="secret-tok-1",
        base_url="http://100.64.0.10:28765/mcp/",
    )
    status_via_daemon(
        "127.0.0.1",
        28765,
        token="secret-tok-2",
        base_url="http://100.64.0.10:28765",
    )
    sync_via_daemon(
        "127.0.0.1",
        28765,
        token="secret-tok-3",
        base_url="http://100.64.0.10:28765",
    )

    api_calls = [(m, u, auth) for m, u, auth, _ in captured_requests if "/api/" in u]
    assert api_calls == [
        ("POST", "http://100.64.0.10:28765/api/find", "Bearer secret-tok-1"),
        ("GET", "http://100.64.0.10:28765/api/status", "Bearer secret-tok-2"),
        ("POST", "http://100.64.0.10:28765/api/sync", "Bearer secret-tok-3"),
    ]

    def raise_401(req, timeout=None):
        if req.full_url.endswith("/health"):
            return FakeResponse({"status": "ready"})
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=io.BytesIO(json.dumps({"code": "unauthorized", "error": "Authentication required."}).encode("utf-8")),
        )

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", raise_401)
    for call in (
        lambda: find_via_daemon("127.0.0.1", 28765, {"query": "q"}, token="bad"),
        lambda: status_via_daemon("127.0.0.1", 28765, token="bad"),
        lambda: sync_via_daemon("127.0.0.1", 28765, token="bad"),
    ):
        with pytest.raises(DaemonAuthError) as exc:
            call()
        assert exc.value.exit_code == EXIT_AUTH_ERROR
        assert exc.value.code == "unauthorized"


def test_remote_mode_never_auto_starts_and_raises_remote_unreachable(monkeypatch):
    health_calls = []

    def fake_health(host, port, *, timeout=1.0, base_url=None):
        health_calls.append((host, port, timeout, base_url))
        return None

    started = []
    monkeypatch.setattr("knowledge_mcp.daemon_client.get_health", fake_health)

    with pytest.raises(DaemonNotRunningError) as find_exc:
        find_via_daemon(
            "127.0.0.1",
            28765,
            {"query": "remote"},
            timeout=10.0,
            auto_start=True,
            start_daemon=lambda: started.append("find") or 1,
            base_url="http://100.64.0.10:28765",
            remote_mode=True,
        )
    assert find_exc.value.exit_code == EXIT_DAEMON_NOT_RUNNING
    assert find_exc.value.code == "remote_daemon_unreachable"
    assert "http://100.64.0.10:28765" in str(find_exc.value)
    assert "host power/daemon status and network/VPN connectivity" in str(find_exc.value)
    assert "Main PC" not in str(find_exc.value)
    assert "Tailscale" not in str(find_exc.value)

    with pytest.raises(DaemonNotRunningError) as sync_exc:
        sync_via_daemon(
            "127.0.0.1",
            28765,
            timeout=10.0,
            auto_start=True,
            start_daemon=lambda: started.append("sync") or 2,
            base_url="http://100.64.0.10:28765",
            remote_mode=True,
        )
    assert sync_exc.value.exit_code == EXIT_DAEMON_NOT_RUNNING
    assert sync_exc.value.code == "remote_daemon_unreachable"

    with pytest.raises(DaemonNotRunningError) as status_exc:
        status_via_daemon(
            "127.0.0.1",
            28765,
            timeout=10.0,
            base_url="http://100.64.0.10:28765",
            remote_mode=True,
        )
    assert status_exc.value.exit_code == EXIT_DAEMON_NOT_RUNNING
    assert status_exc.value.code == "remote_daemon_unreachable"

    assert started == []
    assert all(timeout == 1.5 and base == "http://100.64.0.10:28765" for _, _, timeout, base in health_calls)

    # Also verify _http_json connection error in remote_mode
    def raise_refused(*args, **kwargs):
        raise urllib.error.URLError(ConnectionRefusedError("refused"))

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", raise_refused)
    with pytest.raises(DaemonNotRunningError) as http_exc:
        _http_json(
            "GET",
            "127.0.0.1",
            28765,
            "/api/status",
            timeout=1.0,
            base_url="http://100.64.0.10:28765",
            remote_mode=True,
        )
    assert http_exc.value.code == "remote_daemon_unreachable"
    assert "http://100.64.0.10:28765" in str(http_exc.value)


def test_login_via_daemon_success_and_error_cases(monkeypatch):
    from knowledge_mcp.daemon_client import EXIT_AUTH_ERROR, DaemonAuthError, login_via_daemon

    captured = {}

    class FakeResponse:
        def __init__(self, body: dict):
            self.status = 200
            self._raw = json.dumps(body).encode("utf-8")

        def read(self):
            return self._raw

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def ok_open(req, timeout=None):
        captured["method"] = req.get_method()
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        captured["timeout"] = timeout
        return FakeResponse({
            "token": "kmcp_tok_abc123",
            "token_id": "tok-1",
            "label": "laptop",
            "created_at": "2026-12-17T00:00:00Z",
        })

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", ok_open)
    result = login_via_daemon("http://100.64.0.10:28765/mcp/", password="pw", label="laptop", timeout=7.5)
    assert result["token"] == "kmcp_tok_abc123"
    assert result["token_id"] == "tok-1"
    assert captured == {
        "method": "POST",
        "url": "http://100.64.0.10:28765/api/auth/login",
        "body": {"password": "pw", "mode": "token", "label": "laptop"},
        "timeout": 7.5,
    }

    # 401 -> DaemonAuthError
    def raise_401(req, timeout=None):
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=401,
            msg="Unauthorized",
            hdrs=None,
            fp=io.BytesIO(json.dumps({"code": "invalid_credentials", "error": "Invalid password."}).encode("utf-8")),
        )

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", raise_401)
    with pytest.raises(DaemonAuthError) as auth_exc:
        login_via_daemon("http://100.64.0.10:28765", password="wrong", label="laptop")
    assert auth_exc.value.exit_code == EXIT_AUTH_ERROR
    assert auth_exc.value.code == "invalid_credentials"

    # 429 -> DaemonApiError(code="rate_limited")
    def raise_429(req, timeout=None):
        raise urllib.error.HTTPError(
            url=req.full_url,
            code=429,
            msg="Too Many Requests",
            hdrs=None,
            fp=io.BytesIO(json.dumps({"code": "rate_limited", "error": "Too many failed attempts."}).encode("utf-8")),
        )

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", raise_429)
    with pytest.raises(DaemonApiError) as rate_exc:
        login_via_daemon("http://100.64.0.10:28765", password="wrong", label="laptop")
    assert rate_exc.value.exit_code == EXIT_ERROR
    assert rate_exc.value.code == "rate_limited"

    # Unreachable -> DaemonNotRunningError
    def raise_unreachable(req, timeout=None):
        raise urllib.error.URLError(ConnectionRefusedError("offline"))

    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", raise_unreachable)
    with pytest.raises(DaemonNotRunningError) as offline_exc:
        login_via_daemon("http://100.64.0.10:28765", password="pw", label="laptop")
    assert offline_exc.value.exit_code == EXIT_DAEMON_NOT_RUNNING
    assert offline_exc.value.code == "remote_daemon_unreachable"

    # Malformed response missing token/token_id -> DaemonApiError
    monkeypatch.setattr("knowledge_mcp.daemon_client._LOCAL_OPENER.open", lambda req, timeout=None: FakeResponse({"token": ""}))
    with pytest.raises(DaemonApiError) as bad_exc:
        login_via_daemon("http://100.64.0.10:28765", password="pw", label="laptop")
    assert bad_exc.value.code == "invalid_response"

    # Invalid URL rejected
    with pytest.raises(ValueError):
        login_via_daemon("ftp://invalid-scheme", password="pw", label="laptop")


@pytest.mark.anyio
async def test_client_login_and_authenticated_roundtrip_against_real_daemon(tmp_path, monkeypatch):
    from knowledge_mcp.daemon_client import EXIT_AUTH_ERROR, DaemonAuthError, login_via_daemon

    settings = Settings(
        tmp_path / "vault",
        tmp_path / "runtime",
        Settings.DEFAULT_QDRANT_URL,
        "auth_wire",
        Settings.DEFAULT_DENSE_MODEL,
        "test",
        project_root=tmp_path,
    )

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=2)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    application.auth_store.set_password("wire-secret-pass-42")

    async with serve_http(
        application.mcp,
        middleware=daemon.build_daemon_middleware(application, require_auth=True),
    ) as mcp_url:
        base_url = mcp_url.removesuffix("/mcp")

        # Unauthenticated status fails with 401 DaemonAuthError
        with pytest.raises(DaemonAuthError) as unauth_exc:
            await anyio.to_thread.run_sync(
                lambda: status_via_daemon("127.0.0.1", 1, base_url=base_url, remote_mode=True)
            )
        assert unauth_exc.value.exit_code == EXIT_AUTH_ERROR

        # Login issues token over real HTTP
        login_res = await anyio.to_thread.run_sync(
            lambda: login_via_daemon(base_url, password="wire-secret-pass-42", label="sub-pc")
        )
        token = login_res["token"]
        token_id = login_res["token_id"]
        assert token and token_id

        # Authenticated find/status/sync succeed using base_url + token + remote_mode
        found = await anyio.to_thread.run_sync(
            lambda: find_via_daemon(
                "127.0.0.1",
                1,
                {"query": "authenticated search"},
                token=token,
                base_url=base_url,
                remote_mode=True,
                wait=True,
                wait_timeout=5.0,
                poll_interval=0.01,
            )
        )
        assert found["result"][0]["source_path"] == "note.md"

        status = await anyio.to_thread.run_sync(
            lambda: status_via_daemon("127.0.0.1", 1, token=token, base_url=base_url, remote_mode=True)
        )
        assert status["state"] == "ready"
        assert status["collection"] == "auth_wire"

        synced = await anyio.to_thread.run_sync(
            lambda: sync_via_daemon("127.0.0.1", 1, token=token, base_url=base_url, remote_mode=True)
        )
        assert synced[settings.dense_model]["unchanged"] == 2

        # Revoking token causes 401 DaemonAuthError
        assert application.auth_store.revoke_token(token_id) is True
        with pytest.raises(DaemonAuthError) as revoked_exc:
            await anyio.to_thread.run_sync(
                lambda: status_via_daemon("127.0.0.1", 1, token=token, base_url=base_url, remote_mode=True)
            )
        assert revoked_exc.value.exit_code == EXIT_AUTH_ERROR
