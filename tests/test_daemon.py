from pathlib import Path
import signal
import sys
from unittest.mock import MagicMock, patch
import pytest

from knowledge_mcp.config import Settings
from knowledge_mcp.daemon import (
    get_daemon_pid,
    is_daemon_running,
    run_daemon,
    start_daemon_process,
    stop_daemon_process,
)


@pytest.fixture
def settings(tmp_path):
    return Settings(
        tmp_path / "vault",
        tmp_path / "vault" / ".knowledge",
        Settings.DEFAULT_QDRANT_URL,
        "test_collection",
        Settings.DEFAULT_DENSE_MODEL,
        "codex",
        project_root=tmp_path / "project",
    )


def test_get_daemon_pid(tmp_path):
    runtime_dir = tmp_path / ".knowledge"
    runtime_dir.mkdir(parents=True)
    assert get_daemon_pid(runtime_dir) is None

    (runtime_dir / "daemon.pid").write_text("12345\n", encoding="utf-8")
    assert get_daemon_pid(runtime_dir) == 12345

    (runtime_dir / "daemon.pid").write_text("invalid", encoding="utf-8")
    assert get_daemon_pid(runtime_dir) is None


def test_separate_clients_serialize_daemon_startup(tmp_path):
    import subprocess
    import sys

    script = tmp_path / "start.py"
    script.write_text('''
import sys, time
from pathlib import Path
from types import SimpleNamespace
import knowledge_mcp.daemon as daemon
from knowledge_mcp.config import Settings
root = Path(sys.argv[1])
settings = Settings(root / 'vault', root / 'runtime', Settings.DEFAULT_QDRANT_URL,
                    'test', Settings.DEFAULT_DENSE_MODEL, 'test', project_root=root)
ready = root / 'ready'
daemon.is_daemon_running = lambda **_: ready.exists()
def launch(*args, **kwargs):
    with (root / 'starts').open('a') as log:
        log.write('start\\n')
    time.sleep(0.3)
    (settings.runtime_dir / 'daemon.pid').write_text('4242')
    ready.touch()
    return SimpleNamespace(pid=4242, poll=lambda: None)
daemon.subprocess.Popen = launch
assert daemon.start_daemon_process(settings, timeout=5) == 4242
''', encoding="utf-8")
    children = [subprocess.Popen([sys.executable, str(script), str(tmp_path)]) for _ in range(2)]
    try:
        assert [child.wait(timeout=30) for child in children] == [0, 0]
        assert (tmp_path / "starts").read_text().splitlines() == ["start"]
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()


def test_is_daemon_running_success():
    class DummyResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    with patch("urllib.request.urlopen", return_value=DummyResponse()) as mock_open:
        assert is_daemon_running() is True
        assert mock_open.call_args.args[0] == "http://127.0.0.1:28765/health"


def test_is_daemon_running_failure():
    with patch("urllib.request.urlopen", side_effect=OSError("Connection refused")):
        assert is_daemon_running(port=28765) is False


def test_start_daemon_process_already_running(settings):
    with patch("knowledge_mcp.daemon.is_daemon_running", return_value=True), \
         patch("knowledge_mcp.daemon.get_daemon_pid", return_value=42):
        pid = start_daemon_process(settings, port=28765)
        assert pid == 42


def test_start_daemon_process_launches(settings):
    mock_proc = MagicMock()
    mock_proc.pid = 9999
    mock_proc.poll.return_value = None

    running_states = [False, False, True]

    def fake_is_running(port=28765, host="127.0.0.1"):
        return running_states.pop(0) if running_states else True

    with patch("knowledge_mcp.daemon.is_daemon_running", side_effect=fake_is_running), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        pid = start_daemon_process(settings, port=28765, timeout=5.0)
        assert pid == 9999
        assert mock_popen.called
        assert mock_popen.call_args.kwargs["stdout"] == __import__("subprocess").DEVNULL
        assert mock_popen.call_args.kwargs["stderr"] == __import__("subprocess").DEVNULL


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only headless process flags")
def test_start_daemon_process_win32_headless(settings):
    import subprocess
    from knowledge_mcp.service import CREATE_BREAKAWAY_FROM_JOB

    mock_proc = MagicMock()
    mock_proc.pid = 9999
    mock_proc.poll.return_value = None

    with patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("sys.platform", "win32"), \
         patch("pathlib.Path.is_file", return_value=True), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        start_daemon_process(settings, port=28765, timeout=5.0)
        assert mock_popen.called
        kwargs = mock_popen.call_args.kwargs
        assert kwargs["creationflags"] == (
            subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | CREATE_BREAKAWAY_FROM_JOB
        )
        assert kwargs["startupinfo"] is not None
        assert kwargs["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW
        assert kwargs["startupinfo"].wShowWindow == subprocess.SW_HIDE
        args = mock_popen.call_args.args[0]
        assert args[0].endswith("pythonw.exe")


def test_start_daemon_process_posix_session(settings):
    mock_proc = MagicMock()
    mock_proc.pid = 9999
    mock_proc.poll.return_value = None

    with patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("sys.platform", "linux"), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        pid = start_daemon_process(settings, port=28765, timeout=5.0)
        assert pid == 9999
        assert mock_popen.called
        kwargs = mock_popen.call_args.kwargs
        assert kwargs.get("start_new_session") is True
        assert "creationflags" not in kwargs
        assert "startupinfo" not in kwargs


def test_stop_daemon_process(settings):
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    (settings.runtime_dir / "daemon.pid").write_text("9999", encoding="utf-8")

    running_states = [True, False]

    def fake_is_running(port=28765, host="127.0.0.1"):
        return running_states.pop(0) if running_states else False

    with patch("knowledge_mcp.daemon.is_daemon_running", side_effect=fake_is_running), \
         patch("subprocess.run") as mock_run, \
         patch("os.kill") as mock_kill:
        stopped = stop_daemon_process(settings, port=28765, timeout=2.0)
        assert stopped is True
        assert not (settings.runtime_dir / "daemon.pid").exists()
        if sys.platform == "win32":
            assert mock_run.called
            assert mock_run.call_args.args[0] == ["taskkill", "/F", "/PID", "9999"]
        else:
            mock_kill.assert_called_once_with(9999, signal.SIGTERM)


def test_stop_daemon_process_posix(settings):
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    (settings.runtime_dir / "daemon.pid").write_text("9999", encoding="utf-8")

    with patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[True, False]), \
         patch("sys.platform", "linux"), \
         patch("subprocess.run") as mock_run, \
         patch("os.kill") as mock_kill:
        stopped = stop_daemon_process(settings, port=28765, timeout=2.0)
        assert stopped is True
        assert not (settings.runtime_dir / "daemon.pid").exists()
        assert not mock_run.called
        mock_kill.assert_called_once_with(9999, signal.SIGTERM)


def test_startup_timeout_terminates_owned_child_before_unlock(settings):
    process = MagicMock(pid=9999)
    process.poll.return_value = None
    with patch("knowledge_mcp.daemon.is_daemon_running", return_value=False), \
         patch("subprocess.Popen", return_value=process), \
         patch("subprocess.run") as kill:
        with pytest.raises(TimeoutError):
            start_daemon_process(settings, timeout=0)
    if sys.platform == "win32":
        assert kill.call_args.args[0] == ["taskkill", "/F", "/T", "/PID", "9999"]
    else:
        process.terminate.assert_called_once()
    process.wait.assert_called_once()


def test_startup_timeout_terminates_owned_child_posix(settings):
    process = MagicMock(pid=9999)
    process.poll.return_value = None
    with patch("knowledge_mcp.daemon.is_daemon_running", return_value=False), \
         patch("sys.platform", "linux"), \
         patch("subprocess.Popen", return_value=process), \
         patch("subprocess.run") as kill:
        with pytest.raises(TimeoutError):
            start_daemon_process(settings, timeout=0)
    process.terminate.assert_called_once()
    assert not kill.called
    process.wait.assert_called_once()


def test_run_daemon_registers_tools_and_runs_streamable_http(settings):
    class FakeIndexer:
        async def sync(self, assume_locked=False):
            from knowledge_mcp.indexer import IndexRunSummary
            return IndexRunSummary(added=1)

    class FakeStore:
        stores = {}

    mcp_mock = MagicMock()
    tools = {}

    def fake_tool(*args, **kwargs):
        def decorator(fn):
            tools[kwargs.get("name", fn.__name__)] = fn
            return fn
        return decorator

    mcp_mock.tool = fake_tool
    mcp_mock.custom_route = MagicMock(return_value=lambda fn: fn)

    with patch("knowledge_mcp.cli.ensure_qdrant"), \
         patch("knowledge_mcp.cli._dependencies", return_value=(FakeStore(), MagicMock(), {"m": FakeIndexer()})), \
         patch("knowledge_mcp.daemon.create_application") as mock_create_app:
        mock_create_app.return_value = MagicMock(mcp=mcp_mock)
        run_daemon(settings)

        assert "knowledge-index-sync" in tools
        assert mcp_mock.run.called
        kwargs = mcp_mock.run.call_args[1]
        assert kwargs["transport"] == "http"
        assert kwargs["path"] == "/mcp"
        assert kwargs["host_origin_protection"] is True
        assert "127.0.0.1" in kwargs["allowed_hosts"]
        assert kwargs["port"] == 28765


def test_daemon_logging_rotates_during_one_process_without_sensitive_text(tmp_path, monkeypatch):
    import logging
    import sys
    import knowledge_mcp.daemon as daemon

    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_MAX_BYTES", "256")
    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_BACKUP_COUNT", "2")
    with daemon.daemon_logging(tmp_path):
        for _ in range(100):
            logging.getLogger("third_party").error("sensitive-query and private/path.md")
            print("sensitive-document", file=sys.stderr)
        try:
            raise RuntimeError("sensitive-exception")
        except RuntimeError:
            logging.exception("sensitive-error")
        logging.error("ignored", extra={"event_code": "sensitive"})
    files = sorted(tmp_path.glob("daemon.log*"))
    assert len(files) == 3
    assert all(path.stat().st_size <= 256 for path in files)
    stored = "".join(path.read_text(encoding="utf-8") for path in files)
    assert "runtime_message" in stored
    assert "runtime_stderr" in stored
    assert "sensitive" not in stored
    assert "private/path.md" not in stored


def test_daemon_failure_log_has_no_exception_payload(settings):
    with patch("knowledge_mcp.daemon.create_daemon_application", side_effect=RuntimeError("sensitive-vault-path")):
        with pytest.raises(RuntimeError, match="sensitive-vault-path"):
            run_daemon(settings)
    stored = (settings.runtime_dir / "daemon.log").read_text(encoding="utf-8")
    assert "daemon_failed" in stored
    assert "sensitive" not in stored


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["bootstrap", "index", "warmup"])
async def test_lifecycle_failures_are_visible_and_existing_search_remains_usable(settings, monkeypatch, failure):
    import asyncio
    from fastmcp import Client
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    def fail(*args):
        raise RuntimeError("sensitive-content")

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(failed=1, error_codes=["schema_check_failed"]) if failure == "index" else IndexRunSummary()

    store = FakeStore()
    store.reranker = type("Reranker", (), {
        "warmup": fail, "model_name": "test-reranker", "loaded": False,
    })()
    monkeypatch.setattr(cli, "ensure_qdrant", fail if failure == "bootstrap" else lambda _: None)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (store, OperationLog(settings.runtime_dir), {"test": Indexer()}))
    application = daemon.create_daemon_application(settings)
    async with Client(application.mcp) as client:
        async with asyncio.timeout(3):
            while True:
                status = (await client.call_tool("knowledge-index-status", {})).data
                if status["state"] in {"error", "ready"} and (failure != "warmup" or status.get("warmup_error")):
                    break
                await asyncio.sleep(.01)
        assert status["state"] == ("ready" if failure == "warmup" else "error")
        result = await client.call_tool("qdrant-find", {"query": "query"}, raise_on_error=False)
        assert result.is_error == (failure == "bootstrap")
        if failure == "bootstrap":
            assert "failed" in result.content[0].text and "indexing" not in result.content[0].text
        assert "sensitive" not in str(status)
        if failure == "index":
            assert status["last_error"] == "schema_check_failed"


@pytest.mark.anyio
async def test_lifespan_cancels_initial_sync_and_closes_client_on_owning_loop(settings, monkeypatch):
    import asyncio
    from fastmcp import Client
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    started = asyncio.Event()
    cancelled = asyncio.Event()
    closed = asyncio.Event()
    owner = asyncio.get_running_loop()

    class Indexer:
        async def sync(self, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

    class QdrantClient:
        async def close(self):
            assert asyncio.get_running_loop() is owner
            assert cancelled.is_set()
            closed.set()

    store = FakeStore()
    store.client = QdrantClient()
    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (store, OperationLog(settings.runtime_dir), {"test": Indexer()}))
    application = daemon.create_daemon_application(settings)
    async with Client(application.mcp):
        await asyncio.wait_for(started.wait(), 3)
    assert cancelled.is_set() and closed.is_set()
    assert (await application.status())["last_error"] == "sync_cancelled"
    assert application.operation_log.index_status()["error_code"] == "sync_cancelled"


@pytest.mark.anyio
async def test_initial_and_manual_sync_share_writer_queue_and_keep_model_status(settings, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from fastmcp import Client
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    initial = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    active = 0
    hash_options = []

    class Indexer:
        async def sync(self, **kwargs):
            nonlocal calls, active
            calls += 1
            hash_options.append(kwargs.get("force_full_hash", False))
            active += 1
            assert active == 1
            try:
                initial.set()
                await release.wait()
                await asyncio.sleep(.03)
                log.record_index(collection_name=settings.collection_name, generation=None, added=1, changed=0, deleted=0)
                return IndexRunSummary(added=1)
            finally:
                active -= 1

    class QdrantClient:
        async def count(self, collection, exact):
            return SimpleNamespace(count=7)
        async def close(self):
            pass

    store = FakeStore()
    store.stores = {"test": SimpleNamespace(settings=settings, client=QdrantClient(), embedding_provider=store.embedding_provider)}
    store.reranker = SimpleNamespace(model_name="test-reranker", loaded=False)
    log = OperationLog(settings.runtime_dir)
    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (store, log, {"test": Indexer()}))
    application = daemon.create_daemon_application(settings)
    async with Client(application.mcp) as client:
        await asyncio.wait_for(initial.wait(), 2)
        first = asyncio.create_task(client.call_tool("knowledge-index-sync", {"force_full_hash": True}))
        second = asyncio.create_task(client.call_tool("knowledge-index-sync", {}))
        await asyncio.sleep(.05)
        assert calls == 1
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        assert calls == 3
        assert sorted(hash_options) == [False, False, True]
        status = (await client.call_tool("knowledge-index-status", {})).data
        assert status["state"] == "ready"
        assert status["models"]["test"]["point_count"] == 7
        assert status["models"]["test"]["status"] == "completed"
        assert status["reranker"]["model"] == "test-reranker"


def test_daemon_logging_restores_streams_and_handlers_after_failure(tmp_path, capsys):
    import logging
    import sys
    import knowledge_mcp.daemon as daemon

    stdout, stderr = sys.stdout, sys.stderr
    root = logging.getLogger()
    handlers = root.handlers[:]
    with pytest.raises(RuntimeError):
        with daemon.daemon_logging(tmp_path, console=True):
            print("interactive diagnostic", file=sys.stderr)
            raise RuntimeError("failure")
    assert sys.stdout is stdout
    assert sys.stderr is stderr
    assert root.handlers == handlers
    print("after cleanup", file=sys.stderr)
    assert "interactive diagnostic" in capsys.readouterr().err
    assert "interactive diagnostic" not in (tmp_path / "daemon.log").read_text(encoding="utf-8")


def test_start_daemon_process_delegates_to_installed_os_service(settings):
    from knowledge_mcp.service import ServiceStatus

    fake_service = MagicMock()
    fake_service.status.return_value = ServiceStatus(
        installed=True, mode="on-demand", backend="windows-task-scheduler", target="ObsidianKnowledgeDaemon"
    )

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, False, True]), \
         patch("knowledge_mcp.daemon.get_daemon_pid", return_value=7777), \
         patch("subprocess.Popen") as mock_popen:
        pid = start_daemon_process(settings, port=28765, timeout=5.0)
        assert pid == 7777
        fake_service.start.assert_called_once()
        mock_popen.assert_not_called()


def test_start_daemon_process_falls_back_to_popen_when_service_start_fails(settings):
    from knowledge_mcp.service import ServiceStatus

    fake_service = MagicMock()
    fake_service.status.return_value = ServiceStatus(
        installed=True, mode="on-demand", backend="windows-task-scheduler", target="ObsidianKnowledgeDaemon"
    )
    fake_service.start.side_effect = RuntimeError("schtasks blocked")
    mock_proc = MagicMock(pid=8888)
    mock_proc.poll.return_value = None

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        pid = start_daemon_process(settings, port=28765, timeout=5.0)
        assert pid == 8888
        fake_service.start.assert_called_once()
        assert mock_popen.called


def test_stop_daemon_process_stops_installed_os_service_first(settings):
    from knowledge_mcp.service import ServiceStatus

    fake_service = MagicMock()
    fake_service.status.return_value = ServiceStatus(
        installed=True, mode="on-demand", backend="systemd-user", target="unit"
    )

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", return_value=False):
        assert stop_daemon_process(settings, port=28765, timeout=1.0) is True
        fake_service.stop.assert_called_once()


def test_run_daemon_disables_console_when_background_or_stderr_none(settings, monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_DAEMON_BACKGROUND", raising=False)
    console_values = []

    from contextlib import contextmanager

    @contextmanager
    def fake_daemon_logging(runtime_dir, *, console=False):
        console_values.append(console)
        yield

    with patch("knowledge_mcp.daemon.daemon_logging", side_effect=fake_daemon_logging), \
         patch("knowledge_mcp.daemon._run_daemon"):
        run_daemon(settings, background=True)
        with patch("sys.stderr", None):
            run_daemon(settings, background=False)
        run_daemon(settings, background=False)

    assert console_values == [False, False, True]


@pytest.mark.anyio
async def test_idle_watchdog_fires_only_when_ready_and_inactive(tmp_path, monkeypatch):
    import asyncio
    import threading
    from dataclasses import replace
    from fastmcp import Client
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    settings = replace(
        Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project"),
        daemon_idle_timeout_minutes=1,
    )
    shutdown_called = asyncio.Event()
    bootstrap_release = threading.Event()
    sync_started = asyncio.Event()
    sync_release = asyncio.Event()

    class Indexer:
        async def sync(self, **kwargs):
            sync_started.set()
            await sync_release.wait()
            return IndexRunSummary()

    def gated_ensure_qdrant(_):
        assert bootstrap_release.wait(5)

    monkeypatch.setattr(cli, "ensure_qdrant", gated_ensure_qdrant)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (FakeStore(), OperationLog(settings.runtime_dir), {"m": Indexer()}))

    try:
        application = daemon.create_daemon_application(
            settings,
            idle_timeout_seconds=0.05,
            idle_poll_interval=0.01,
            on_idle_shutdown=shutdown_called.set,
        )
        runtime = application.daemon_runtime

        async with Client(application.mcp):
            # Bootstrap (starting) blocks idle shutdown even after timeout elapses
            assert application.runtime_status["state"] == "starting"
            await asyncio.sleep(0.1)
            assert not shutdown_called.is_set()
            bootstrap_release.set()

            # Active sync (indexing) blocks idle shutdown even after timeout elapses
            await asyncio.wait_for(sync_started.wait(), timeout=2.0)
            await asyncio.sleep(0.1)
            assert not shutdown_called.is_set()
            sync_release.set()

            async with asyncio.timeout(2):
                while application.runtime_status["state"] != "ready":
                    await asyncio.sleep(0.01)

            # Active request blocks idle shutdown
            runtime.active_requests = 1
            await asyncio.sleep(0.1)
            assert not shutdown_called.is_set()

            # Releasing active request allows idle shutdown after elapsed timeout
            runtime.active_requests = 0
            runtime.record_activity()
            await asyncio.wait_for(shutdown_called.wait(), timeout=2.0)
    finally:
        bootstrap_release.set()
        sync_release.set()


@pytest.mark.anyio
async def test_idle_activity_middleware_tracks_api_but_ignores_health(tmp_path):
    from knowledge_mcp.daemon import _IdleActivityMiddleware, _DaemonRuntime

    runtime = _DaemonRuntime(Settings.from_paths(vault_root=tmp_path / "v", project_root=tmp_path / "p"))
    initial = runtime.last_activity
    seen_active = []

    async def inner(scope, receive, send):
        seen_active.append((scope["path"], runtime.active_requests))

    mw = _IdleActivityMiddleware(inner, runtime=runtime)

    await mw({"type": "http", "path": "/health"}, None, None)
    assert seen_active[-1] == ("/health", 0)
    assert runtime.last_activity == initial

    await mw({"type": "http", "path": "/api/find"}, None, None)
    assert seen_active[-1] == ("/api/find", 1)
    assert runtime.active_requests == 0
    assert runtime.last_activity >= initial


def test_run_daemon_injects_idle_middleware_and_restores_sigterm_handler(settings, monkeypatch):
    import knowledge_mcp.daemon as daemon
    from starlette.middleware import Middleware

    application = daemon.create_daemon_application(settings)
    captured: dict[str, object] = {}

    def fake_run(**kwargs):
        captured["kwargs"] = kwargs
        captured["pid_exists_during_run"] = (settings.runtime_dir / "daemon.pid").is_file()
        daemon._request_process_shutdown()

    monkeypatch.setattr(application.mcp, "run", fake_run)
    monkeypatch.setattr(daemon, "create_daemon_application", lambda _: application)

    sentinel_handler = lambda *_: None
    original_sigterm = signal.signal(signal.SIGTERM, sentinel_handler)
    try:
        daemon._run_daemon(settings)
        assert signal.getsignal(signal.SIGTERM) is sentinel_handler
    finally:
        signal.signal(signal.SIGTERM, original_sigterm)

    assert captured["pid_exists_during_run"] is True
    assert not (settings.runtime_dir / "daemon.pid").exists()
    middleware = captured["kwargs"]["middleware"]
    assert len(middleware) == 1
    assert isinstance(middleware[0], Middleware)
    assert middleware[0].cls is daemon._IdleActivityMiddleware
    assert middleware[0].kwargs["runtime"] is application.daemon_runtime


@pytest.mark.anyio
async def test_http_app_with_idle_middleware_tracks_api_and_ignores_health(tmp_path, monkeypatch):
    import asyncio
    import socket
    import anyio
    import httpx2
    import uvicorn
    from sse_starlette.sse import AppStatus
    from starlette.middleware import Middleware
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary()

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (FakeStore(), OperationLog(settings.runtime_dir), {"m": Indexer()}))

    application = daemon.create_daemon_application(settings)
    runtime = application.daemon_runtime
    app = application.mcp.http_app(
        path="/mcp",
        host_origin_protection=True,
        allowed_hosts=["127.0.0.1", "localhost"],
        allowed_origins=[],
        middleware=[Middleware(daemon._IdleActivityMiddleware, runtime=runtime)],
    )

    AppStatus.disable_automatic_graceful_drain()
    AppStatus.should_exit = False
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        with anyio.fail_after(10):
            while not server.started or runtime.status["state"] != "ready":
                if task.done():
                    await task
                await anyio.sleep(0.01)

        initial = runtime.last_activity
        await asyncio.sleep(0.05)

        async with httpx2.AsyncClient() as http:
            health = await http.get(f"http://127.0.0.1:{port}/health")
            assert health.status_code == 200
            assert runtime.last_activity == initial
            assert runtime.active_requests == 0

            await asyncio.sleep(0.05)
            status = await http.get(f"http://127.0.0.1:{port}/api/status")
            assert status.status_code == 200
            assert status.json()["state"] == "ready"
            assert runtime.last_activity > initial
            assert runtime.active_requests == 0
    finally:
        server.should_exit = True
        with anyio.CancelScope(shield=True):
            await task
        listener.close()


@pytest.mark.anyio
async def test_idle_watchdog_blocks_reranker_warmup_and_bootstrap_failure_refreshes_activity(tmp_path, monkeypatch):
    import asyncio
    from knowledge_mcp import cli
    from knowledge_mcp.daemon import _DaemonRuntime

    settings = Settings.from_paths(vault_root=tmp_path / "v", project_root=tmp_path / "p")
    runtime = _DaemonRuntime(settings, idle_timeout_seconds=10.0)
    runtime.status["state"] = "ready"
    runtime.status["phase"] = "reranker_warmup"
    future_now = runtime.last_activity + 100.0
    assert runtime.is_idle(now=future_now) is False

    runtime.status["phase"] = "idle"
    assert runtime.is_idle(now=future_now) is True

    # Even when bootstrap fails after a slow attempt, last_activity is refreshed in finally
    runtime.last_activity = 0.0
    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: (_ for _ in ()).throw(RuntimeError("qdrant down")))
    await runtime.bootstrap()
    assert runtime.status["state"] == "error"
    assert runtime.dependencies_ready.is_set()
    assert runtime.last_activity > 0.0


def test_start_and_stop_daemon_process_survive_service_status_errors(settings):
    fake_service = MagicMock()
    fake_service.status.side_effect = RuntimeError("corrupt status")
    mock_proc = MagicMock(pid=6543)
    mock_proc.poll.return_value = None

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("knowledge_mcp.daemon.spawn_detached", return_value=MagicMock(process=mock_proc, broke_away=True)) as mock_spawn:
        pid = start_daemon_process(settings, port=28765, timeout=5.0)
        assert pid == 6543
        mock_spawn.assert_called_once()

    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    (settings.runtime_dir / "daemon.pid").write_text("6543", encoding="utf-8")
    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[True, False]), \
         patch("subprocess.run") as mock_run, \
         patch("os.kill") as mock_kill:
        assert stop_daemon_process(settings, port=28765, timeout=2.0) is True
        if sys.platform == "win32":
            assert mock_run.called
        else:
            assert mock_kill.called


def test_start_daemon_process_broke_away_false_writes_stderr_only_when_present(settings, capsys):
    fake_service = MagicMock()
    fake_service.status.return_value = MagicMock(installed=False)
    mock_proc = MagicMock(pid=7654)
    mock_proc.poll.return_value = None
    spawn_result = MagicMock(process=mock_proc, broke_away=False)

    with patch("sys.platform", "win32"), \
         patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("knowledge_mcp.daemon.spawn_detached", return_value=spawn_result):
        assert start_daemon_process(settings, port=28765, timeout=5.0) == 7654
    captured = capsys.readouterr()
    assert "knowledge-mcp daemon install" in captured.err
    assert captured.out == ""

    with patch("sys.platform", "win32"), \
         patch("sys.stderr", None), \
         patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("knowledge_mcp.daemon.spawn_detached", return_value=spawn_result):
        assert start_daemon_process(settings, port=28765, timeout=5.0) == 7654
    captured_none = capsys.readouterr()
    assert captured_none.out == ""
    assert captured_none.err == ""


def test_start_daemon_process_propagates_and_clears_knowledge_config_path(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()
    custom_cfg = tmp_path / "custom.yaml"
    custom_cfg.write_text("types:\n  default: note\n", encoding="utf-8")

    fake_service = MagicMock()
    fake_service.status.return_value = MagicMock(installed=False)
    captured_envs = []

    def fake_spawn(cmd, *, cwd, env, **kwargs):
        captured_envs.append(env)
        proc = MagicMock(pid=4321)
        proc.poll.return_value = None
        return MagicMock(process=proc, broke_away=True)

    with_custom = Settings.from_paths(vault_root=vault, project_root=project, config_path=custom_cfg)
    without_custom = Settings.from_paths(vault_root=vault, project_root=project)
    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", str(tmp_path / "stale.yaml"))

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True, False, False, True]), \
         patch("knowledge_mcp.daemon.spawn_detached", side_effect=fake_spawn):
        assert start_daemon_process(with_custom, port=28765, timeout=5.0) == 4321
        assert start_daemon_process(without_custom, port=28765, timeout=5.0) == 4321

    assert captured_envs[0]["KNOWLEDGE_CONFIG_PATH"] == str(custom_cfg.resolve())
    assert "KNOWLEDGE_CONFIG_PATH" not in captured_envs[1]
