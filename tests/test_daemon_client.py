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
            lambda: find_via_daemon(host, port, {"query": "한글 질의"}, wait=True, wait_timeout=5.0, poll_interval=0.01)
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
