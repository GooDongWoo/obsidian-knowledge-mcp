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


def test_start_daemon_process_forwards_reranker_model_and_qdrant_url(settings, monkeypatch):
    from dataclasses import replace

    mock_proc = MagicMock()
    mock_proc.pid = 9999
    mock_proc.poll.return_value = None

    # Ensure child env reflects settings rather than stale inherited env vars.
    monkeypatch.setenv("KNOWLEDGE_RERANKER_MODEL", "stale/reranker")
    monkeypatch.setenv("KNOWLEDGE_QDRANT_URL", "http://127.0.0.1:26333")
    custom = replace(
        settings,
        dense_model="sentence-transformers/all-MiniLM-L6-v2",
        reranker_model="cross-encoder/ms-marco-MiniLM-L-6-v2",
        qdrant_url="http://[::1]:16333",
    )

    with patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        assert start_daemon_process(custom, port=28765, timeout=5.0) == 9999

    child_env = mock_popen.call_args.kwargs["env"]
    assert child_env["KNOWLEDGE_DENSE_MODEL"] == "sentence-transformers/all-MiniLM-L6-v2"
    assert child_env["KNOWLEDGE_RERANKER_MODEL"] == "cross-encoder/ms-marco-MiniLM-L-6-v2"
    assert child_env["KNOWLEDGE_QDRANT_URL"] == "http://[::1]:16333"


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
         patch("knowledge_mcp.daemon.create_application") as mock_create_app, \
         patch("knowledge_mcp.daemon.verify_bind_port_available"):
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

    def _emit_sample_logs():
        for _ in range(100):
            logging.getLogger("third_party").error("sensitive-query and private/path.md")
            print("sensitive-document", file=sys.stderr)
        try:
            raise RuntimeError("sensitive-exception")
        except RuntimeError:
            logging.exception("sensitive-error")
        logging.error("ignored", extra={"event_code": "sensitive"})

    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_MAX_BYTES", "256")
    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_BACKUP_COUNT", "2")
    with daemon.daemon_logging(tmp_path):
        _emit_sample_logs()
    files = sorted(tmp_path.glob("daemon.log*"))
    assert len(files) == 3
    assert all(path.stat().st_size <= 256 for path in files)
    stored = "".join(path.read_text(encoding="utf-8") for path in files)
    assert "runtime_message" in stored
    assert "runtime_stderr" in stored
    assert "logger=third_party" in stored
    assert "exc=RuntimeError" in stored
    assert "sensitive" not in stored
    assert "private/path.md" not in stored


def test_daemon_logging_default_mode_records_safe_metadata_for_warning_and_error(tmp_path):
    import errno
    import logging
    import knowledge_mcp.daemon as daemon

    class _WinErrorOnlyOSError(OSError):
        def __init__(self, message: str, winerror: int) -> None:
            super().__init__(message)
            self.errno = None
            self.winerror = winerror

    def _emit_default_cases():
        logging.getLogger("uvicorn.access").info("GET /search?q=secret-query 200")

        logging.getLogger("uvicorn.error").error(
            OSError(10048, "Only one usage of each socket address (C:/Users/secret)")
        )
        try:
            raise OSError(errno.EACCES, "denied C:/Users/private.md")
        except OSError:
            logging.getLogger("knowledge_mcp.test_comp").exception("failed reading secret path")

        logging.getLogger("knowledge_mcp.daemon").warning(
            "secret startup payload",
            extra={"event_code": "daemon_starting"},
        )
        logging.getLogger("uvicorn.error").error(
            _WinErrorOnlyOSError("bind blocked C:/Users/secret", 10048)
        )

    root = logging.getLogger()
    previous_root_level = root.level
    with daemon.daemon_logging(tmp_path):
        _emit_default_cases()
    assert root.level == previous_root_level

    lines = (tmp_path / "daemon.log").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5

    # Normal INFO stays compact
    assert lines[0].endswith(" INFO runtime_message")
    assert "logger=" not in lines[0]
    assert "loc=" not in lines[0]

    # Uvicorn Server.startup() style: OSError passed as record.msg with exc_info=None
    assert " ERROR runtime_message logger=uvicorn.error loc=test_daemon._emit_default_cases exc=OSError errno=10048" in lines[1]

    # Standard logging.exception() with OSError(errno.EACCES, ...) (Python constructs PermissionError subclass)
    assert (
        f" ERROR runtime_message logger=knowledge_mcp.test_comp loc=test_daemon._emit_default_cases "
        f"exc=PermissionError errno={errno.EACCES}" in lines[2]
    )

    # Lifecycle event at WARNING
    assert " WARNING daemon_starting logger=knowledge_mcp.daemon loc=test_daemon._emit_default_cases" in lines[3]

    # Windows winerror fallback when errno is None
    assert " ERROR runtime_message logger=uvicorn.error loc=test_daemon._emit_default_cases exc=_WinErrorOnlyOSError errno=10048" in lines[4]

    stored = "\n".join(lines)
    for forbidden in (
        "secret-query",
        "Only one usage",
        "C:/Users/secret",
        "C:/Users/private.md",
        "failed reading secret path",
        "secret startup payload",
        "bind blocked",
        "Traceback",
    ):
        assert forbidden not in stored


def test_daemon_logging_verbose_mode_records_redacted_messages_tracebacks_and_streams(tmp_path):
    import logging
    import sys
    import knowledge_mcp.daemon as daemon

    with daemon.daemon_logging(tmp_path, verbose=True):
        logging.getLogger("uvicorn.error").error(
            OSError(10048, "bind failed Authorization: Bearer kmcp_secret_123")
        )
        try:
            err_msg = (
                "boom\n"
                "Cookie: kmcp_session=v1.abc.def\n"
                '{"password": "my-pw"}\n'
                "Bearer tok_999"
            )
            raise RuntimeError(err_msg)
        except RuntimeError:
            logging.getLogger("knowledge_mcp.test_comp").exception("request failed")
        print("hello verbose stdout kmcp_stdout_secret")
        sys.stdout.write("crlf line 1\r\ncrlf line 2\r\n")
        sys.stderr.write("Loading: 10%\rLoading: 50%\rLoading: 100%\n")
        sys.stderr.write("trailing without newline")

    stored = (tmp_path / "daemon.log").read_text(encoding="utf-8")
    lines = stored.splitlines()

    assert any(
        "uvicorn.error" in line and "bind failed" in line and "Authorization: [REDACTED]" in line
        for line in lines
    )
    assert "Traceback (most recent call last):" in stored
    assert "Cookie: [REDACTED]" in stored
    assert '"password": "[REDACTED]"' in stored
    assert "Bearer [REDACTED]" in stored
    assert any("runtime_stdout hello verbose stdout [REDACTED]" in line for line in lines)
    assert any(line.endswith("runtime_stdout crlf line 1") for line in lines)
    assert any(line.endswith("runtime_stdout crlf line 2") for line in lines)
    assert any(line.endswith("runtime_stderr Loading: 100%") for line in lines)
    assert "Loading: 10%" not in stored
    assert "Loading: 50%" not in stored
    assert any(line.endswith("runtime_stderr trailing without newline") for line in lines)

    for secret in ("kmcp_secret_123", "v1.abc.def", "my-pw", "tok_999", "kmcp_stdout_secret"):
        assert secret not in stored


def test_daemon_logging_switches_verbose_live_via_runtime_settings_store(tmp_path):
    import logging
    import knowledge_mcp.daemon as daemon
    from knowledge_mcp.runtime_settings import RuntimeSettings, RuntimeSettingsStore

    assert daemon.read_daemon_log_tail(tmp_path) == []
    assert daemon.read_daemon_log_tail(tmp_path, limit=0) == []

    store = RuntimeSettingsStore(tmp_path, defaults=RuntimeSettings(daemon_log_verbose=False))
    with daemon.daemon_logging(tmp_path, runtime_settings_store=store):
        logging.getLogger("knowledge_mcp.live").warning("hidden default payload")
        store.update(daemon_log_verbose=True)
        logging.getLogger("knowledge_mcp.live").warning("visible verbose payload kmcp_live_secret")
        store.update(daemon_log_verbose=False)
        logging.getLogger("knowledge_mcp.live").warning("hidden again payload")

        tail = daemon.read_daemon_log_tail(tmp_path, limit=10)
        assert len(tail) == 3
        assert "hidden default payload" not in tail[0]
        assert "logger=knowledge_mcp.live" in tail[0]
        assert "visible verbose payload [REDACTED]" in tail[1]
        assert "kmcp_live_secret" not in tail[1]
        assert "hidden again payload" not in tail[2]
        assert "logger=knowledge_mcp.live" in tail[2]

    assert daemon.read_daemon_log_tail(tmp_path, limit=0) == []
    assert len(daemon.read_daemon_log_tail(tmp_path, limit=2)) == 2


def test_daemon_logging_env_verbose_precedence_and_invalid_fallback(tmp_path, monkeypatch):
    import logging
    import knowledge_mcp.daemon as daemon

    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_VERBOSE", "true")
    with daemon.daemon_logging(tmp_path / "env_on"):
        logging.getLogger("knowledge_mcp.env").warning("env verbose msg")
    with daemon.daemon_logging(tmp_path / "explicit_off", verbose=False):
        logging.getLogger("knowledge_mcp.env").warning("explicit off msg")

    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_VERBOSE", "not-a-bool")
    with daemon.daemon_logging(tmp_path / "env_invalid"):
        logging.getLogger("knowledge_mcp.env").warning("invalid fallback msg")

    assert "env verbose msg" in (tmp_path / "env_on" / "daemon.log").read_text(encoding="utf-8")
    assert "explicit off msg" not in (tmp_path / "explicit_off" / "daemon.log").read_text(encoding="utf-8")
    assert "invalid fallback msg" not in (tmp_path / "env_invalid" / "daemon.log").read_text(encoding="utf-8")


def test_read_daemon_log_tail_reads_under_handler_lock_and_handles_file_not_found(tmp_path, monkeypatch):
    import logging
    import knowledge_mcp.daemon as daemon

    orig_open = Path.open
    lock_depth = 0
    open_depths: list[int] = []
    flush_depths: list[int] = []
    log_path = (tmp_path / "daemon.log").resolve()

    def tracked_open(self, *args, **kwargs):
        if Path(self).resolve() == log_path and (not args or "r" in str(args[0])):
            open_depths.append(lock_depth)
        return orig_open(self, *args, **kwargs)

    with daemon.daemon_logging(tmp_path, verbose=True):
        logging.getLogger("knowledge_mcp.lock").warning("locked read line")
        handler = daemon._ACTIVE_LOG_HANDLERS[tmp_path.resolve()]
        orig_acquire = handler.acquire
        orig_release = handler.release
        orig_flush = handler.flush

        def tracked_acquire():
            nonlocal lock_depth
            orig_acquire()
            lock_depth += 1

        def tracked_release():
            nonlocal lock_depth
            lock_depth -= 1
            orig_release()

        def tracked_flush():
            flush_depths.append(lock_depth)
            orig_flush()

        monkeypatch.setattr(handler, "acquire", tracked_acquire)
        monkeypatch.setattr(handler, "release", tracked_release)
        monkeypatch.setattr(handler, "flush", tracked_flush)
        monkeypatch.setattr(Path, "open", tracked_open)

        tail = daemon.read_daemon_log_tail(tmp_path, limit=10)
        assert len(tail) == 1
        assert "locked read line" in tail[0]
        assert flush_depths and flush_depths[0] >= 1
        assert open_depths == [1]
        assert lock_depth == 0

        # Simulate rollover/removal right between existence check and open()
        def missing_on_open(self, *args, **kwargs):
            if Path(self).resolve() == log_path and (not args or "r" in str(args[0])):
                open_depths.append(lock_depth)
                raise FileNotFoundError(log_path)
            return orig_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", missing_on_open)
        assert daemon.read_daemon_log_tail(tmp_path, limit=10) == []
        assert open_depths == [1, 1]
        assert lock_depth == 0


def test_daemon_failure_log_has_no_exception_payload(settings):
    with patch("knowledge_mcp.daemon.create_daemon_application", side_effect=RuntimeError("sensitive-vault-path")):
        with pytest.raises(RuntimeError, match="sensitive-vault-path"):
            run_daemon(settings)
    stored = (settings.runtime_dir / "daemon.log").read_text(encoding="utf-8")
    assert "daemon_failed" in stored
    assert "logger=knowledge_mcp.daemon" in stored
    assert "loc=daemon.run_daemon" in stored
    assert "exc=RuntimeError" in stored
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
    def fake_daemon_logging(runtime_dir, *, console=False, **kwargs):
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
    monkeypatch.setattr(daemon, "verify_bind_port_available", lambda host, port: None)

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
    assert len(middleware) == 2
    assert isinstance(middleware[0], Middleware)
    assert middleware[0].cls is daemon._AuthMiddleware
    assert middleware[0].kwargs["auth_store"] is application.auth_store
    assert middleware[0].kwargs["require_auth"] is False
    assert isinstance(middleware[1], Middleware)
    assert middleware[1].cls is daemon._IdleActivityMiddleware
    assert middleware[1].kwargs["runtime"] is application.daemon_runtime


@pytest.mark.anyio
async def test_http_app_with_idle_middleware_tracks_api_and_ignores_health(tmp_path, monkeypatch):
    import asyncio
    import logging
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
    saved_loggers = [
        (lg, lg.level, lg.propagate, lg.handlers[:])
        for lg in (logging.getLogger(name) for name in ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"))
    ]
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
        for lg, level, propagate, handlers in saved_loggers:
            lg.setLevel(level)
            lg.propagate = propagate
            lg.handlers = handlers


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


@pytest.mark.parametrize("err_code", [__import__("errno").EADDRNOTAVAIL, 10049])
def test_wait_for_bind_address_retries_eaddrnotavail_and_succeeds(tmp_path, err_code):
    import knowledge_mcp.daemon as daemon

    attempts = 0
    slept: list[float] = []
    now = 0.0

    def fake_clock() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        slept.append(seconds)
        now += seconds

    class FakeSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def bind(self, addr):
            nonlocal attempts
            attempts += 1
            assert addr == ("100.64.0.10", 28765)
            if attempts < 3:
                raise OSError(err_code, "Cannot assign requested address")

    with daemon.daemon_logging(tmp_path), patch("knowledge_mcp.daemon.socket.socket", return_value=FakeSocket()):
        daemon.wait_for_bind_address(
            "100.64.0.10",
            28765,
            retry_seconds=5.0,
            retry_interval=2.0,
            sleep=fake_sleep,
            clock=fake_clock,
        )

    assert attempts == 3
    assert slept == [2.0, 2.0]
    log_text = (tmp_path / "daemon.log").read_text(encoding="utf-8")
    assert "daemon_bind_waiting" in log_text


def test_wait_for_bind_address_times_out_cleanly():
    import errno
    import knowledge_mcp.daemon as daemon

    slept: list[float] = []
    now = 0.0

    def fake_clock() -> float:
        return now

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        slept.append(seconds)
        now += seconds

    class AlwaysUnavailableSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def bind(self, addr):
            raise OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")

    with patch("knowledge_mcp.daemon.socket.socket", return_value=AlwaysUnavailableSocket()):
        with pytest.raises(TimeoutError, match="Bind address 100.64.0.10:28765 did not become available within 5.0s"):
            daemon.wait_for_bind_address(
                "100.64.0.10",
                28765,
                retry_seconds=5.0,
                retry_interval=2.0,
                sleep=fake_sleep,
                clock=fake_clock,
            )

    assert slept == [2.0, 2.0, 1.0]


@pytest.mark.parametrize("err_code", [__import__("errno").EADDRINUSE, 10048, __import__("errno").EACCES])
def test_wait_for_bind_address_fails_fast_on_eaddrinuse_and_other_errors(err_code):
    import knowledge_mcp.daemon as daemon

    slept: list[float] = []

    class FailingSocket:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def bind(self, addr):
            raise OSError(err_code, "Address already in use")

    with patch("knowledge_mcp.daemon.socket.socket", return_value=FailingSocket()):
        with pytest.raises(OSError) as exc_info:
            daemon.wait_for_bind_address(
                "100.64.0.10",
                28765,
                retry_seconds=10.0,
                retry_interval=2.0,
                sleep=slept.append,
                clock=lambda: 0.0,
            )
    assert exc_info.value.errno == err_code
    assert slept == []


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0", "::", "[::]"])
def test_wait_for_bind_address_skips_loopback_and_wildcard(host):
    import knowledge_mcp.daemon as daemon

    with patch("knowledge_mcp.daemon.socket.socket") as mock_socket:
        daemon.wait_for_bind_address(host, 28765, retry_seconds=5.0, retry_interval=1.0)
    mock_socket.assert_not_called()


def test_ensure_bind_auth_policy_enforces_fail_closed_on_non_loopback(tmp_path):
    import knowledge_mcp.daemon as daemon
    from knowledge_mcp.auth import AuthStore

    unconfigured = AuthStore(tmp_path / "none")
    daemon.ensure_bind_auth_policy("127.0.0.1", unconfigured)
    daemon.ensure_bind_auth_policy("localhost", unconfigured)
    daemon.ensure_bind_auth_policy("::1", unconfigured)

    for remote_host in ("0.0.0.0", "100.64.0.10", "::"):
        with pytest.raises(
            RuntimeError,
            match="Refusing to bind to non-loopback address without authentication configured",
        ):
            daemon.ensure_bind_auth_policy(remote_host, unconfigured)

    with_static = AuthStore(tmp_path / "static", static_token="kmcp_static_secret")
    daemon.ensure_bind_auth_policy("100.64.0.10", with_static)
    daemon.ensure_bind_auth_policy("0.0.0.0", with_static)

    with_password = AuthStore(tmp_path / "pw")
    with_password.set_password("strongpass123")
    daemon.ensure_bind_auth_policy("100.64.0.10", with_password)

    with_token = AuthStore(tmp_path / "tok")
    with_token.issue_token("laptop")
    daemon.ensure_bind_auth_policy("100.64.0.10", with_token)


@pytest.mark.parametrize("host,expected", [
    ("0.0.0.0", "http://127.0.0.1:28765/health"),
    ("::", "http://127.0.0.1:28765/health"),
    ("[::]", "http://127.0.0.1:28765/health"),
    ("100.64.0.10", "http://100.64.0.10:28765/health"),
])
def test_is_daemon_running_translates_wildcard_host_to_loopback(host, expected):
    class DummyResponse:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    with patch("urllib.request.urlopen", return_value=DummyResponse()) as mock_open:
        assert is_daemon_running(port=28765, host=host) is True
        assert mock_open.call_args.args[0] == expected


def test_run_daemon_wires_allowed_hosts_wildcard_and_middleware(tmp_path, monkeypatch):
    from dataclasses import replace
    import knowledge_mcp.daemon as daemon
    from starlette.middleware import Middleware

    base_settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")

    # 1. Fail-closed on non-loopback without auth configured
    with pytest.raises(RuntimeError, match="Refusing to bind to non-loopback address"):
        daemon._run_daemon(base_settings, host="100.64.0.10", port=28765)

    # 2. Explicit allowed_hosts + CLI --host + auth configured
    remote_settings = replace(
        base_settings,
        daemon_bind_host="100.64.0.10",
        allowed_hosts=("main-pc.ts.net",),
        api_token="kmcp_test_token",
        bind_retry_seconds=12.0,
        bind_retry_interval=1.5,
    )
    app = daemon.create_daemon_application(remote_settings)
    captured: dict[str, object] = {}
    wait_calls: list[tuple] = []

    monkeypatch.setattr(app.mcp, "run", lambda **kw: captured.update(kw))
    monkeypatch.setattr(daemon, "create_daemon_application", lambda _: app)
    monkeypatch.setattr(
        daemon,
        "wait_for_bind_address",
        lambda host, port, **kw: wait_calls.append((host, port, kw)),
    )

    daemon._run_daemon(remote_settings, host="100.64.0.99", port=29000)

    assert wait_calls == [("100.64.0.99", 29000, {"retry_seconds": 12.0, "retry_interval": 1.5})]
    assert captured["host_origin_protection"] is True
    assert captured["allowed_hosts"] == [
        "127.0.0.1",
        "localhost",
        "[::1]",
        "100.64.0.10",
        "main-pc.ts.net",
        "100.64.0.99",
    ]
    mw = captured["middleware"]
    assert len(mw) == 2
    assert isinstance(mw[0], Middleware) and mw[0].cls is daemon._AuthMiddleware
    assert mw[0].kwargs["require_auth"] is True
    assert isinstance(mw[1], Middleware) and mw[1].cls is daemon._IdleActivityMiddleware

    # 3. Wildcard allowed_hosts=["*"] disables host_origin_protection and omits allowed_hosts
    wildcard_settings = replace(
        base_settings,
        allowed_hosts=("*",),
        api_token="kmcp_test_token",
    )
    app2 = daemon.create_daemon_application(wildcard_settings)
    captured2: dict[str, object] = {}
    monkeypatch.setattr(app2.mcp, "run", lambda **kw: captured2.update(kw))
    monkeypatch.setattr(daemon, "create_daemon_application", lambda _: app2)
    monkeypatch.setattr(daemon, "verify_bind_port_available", lambda host, port: None)

    daemon._run_daemon(wildcard_settings, host="0.0.0.0", port=28765)

    assert captured2["host_origin_protection"] is False
    assert "allowed_hosts" not in captured2
    assert len(captured2["middleware"]) == 2
    assert captured2["middleware"][0].kwargs["require_auth"] is True


def test_start_daemon_process_propagates_remote_and_logging_env_vars(tmp_path, monkeypatch):
    from dataclasses import replace

    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()
    env_file = tmp_path / "custom.env"
    env_file.write_text("KNOWLEDGE_DAEMON_PORT=29123\n", encoding="utf-8")

    fake_service = MagicMock()
    fake_service.status.return_value = MagicMock(installed=False)
    captured_envs: list[dict[str, str]] = []

    def fake_spawn(cmd, *, cwd, env, **kwargs):
        captured_envs.append(env)
        proc = MagicMock(pid=4321)
        proc.poll.return_value = None
        return MagicMock(process=proc, broke_away=True)

    full_settings = replace(
        Settings.from_paths(vault_root=vault, project_root=project),
        daemon_bind_host="100.64.0.10",
        daemon_port=29123,
        allowed_hosts=("100.64.0.10", "main-pc.ts.net"),
        api_token="kmcp_env_secret",
        bind_retry_seconds=45.0,
        bind_retry_interval=3.0,
        query_log_enabled=True,
        error_trace_log_enabled=True,
        daemon_log_verbose=True,
        env_file=env_file,
    )
    plain_settings = Settings.from_paths(vault_root=vault, project_root=project)
    monkeypatch.setenv("KNOWLEDGE_ALLOWED_HOSTS", "stale.example")
    monkeypatch.setenv("KNOWLEDGE_API_TOKEN", "stale_token")
    monkeypatch.setenv("KNOWLEDGE_ENV_FILE", str(tmp_path / "stale.env"))

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True, False, False, True]), \
         patch("knowledge_mcp.daemon.spawn_detached", side_effect=fake_spawn):
        assert start_daemon_process(full_settings, port=29123, host="100.64.0.10", timeout=5.0) == 4321
        assert start_daemon_process(plain_settings, port=28765, host="127.0.0.1", timeout=5.0) == 4321

    env0 = captured_envs[0]
    assert env0["KNOWLEDGE_DAEMON_BIND_HOST"] == "100.64.0.10"
    assert env0["KNOWLEDGE_DAEMON_PORT"] == "29123"
    assert env0["KNOWLEDGE_ALLOWED_HOSTS"] == "100.64.0.10,main-pc.ts.net"
    assert env0["KNOWLEDGE_API_TOKEN"] == "kmcp_env_secret"
    assert env0["KNOWLEDGE_BIND_RETRY_SECONDS"] == "45.0"
    assert env0["KNOWLEDGE_BIND_RETRY_INTERVAL"] == "3.0"
    assert env0["KNOWLEDGE_QUERY_LOG_ENABLED"] == "true"
    assert env0["KNOWLEDGE_ERROR_TRACE_LOG_ENABLED"] == "true"
    assert env0["KNOWLEDGE_DAEMON_LOG_VERBOSE"] == "true"
    assert env0["KNOWLEDGE_ENV_FILE"] == str(env_file)

    env1 = captured_envs[1]
    assert env1["KNOWLEDGE_DAEMON_BIND_HOST"] == "127.0.0.1"
    assert env1["KNOWLEDGE_DAEMON_PORT"] == "28765"
    assert "KNOWLEDGE_ALLOWED_HOSTS" not in env1
    assert "KNOWLEDGE_API_TOKEN" not in env1
    assert "KNOWLEDGE_ENV_FILE" not in env1
    assert env1["KNOWLEDGE_QUERY_LOG_ENABLED"] == "false"
    assert env1["KNOWLEDGE_ERROR_TRACE_LOG_ENABLED"] == "false"
    assert env1["KNOWLEDGE_DAEMON_LOG_VERBOSE"] == "false"


@pytest.mark.anyio
async def test_daemon_runtime_logs_bootstrap_and_sync_exceptions_when_optin_enabled(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import replace
    from fastmcp import Client
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    # Bootstrap failure trace
    boot_settings = replace(
        Settings.from_paths(vault_root=tmp_path / "v1", project_root=tmp_path / "p1"),
        error_trace_log_enabled=True,
    )
    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: (_ for _ in ()).throw(RuntimeError("boot-boom-kmcp_tok1")))
    boot_app = daemon.create_daemon_application(boot_settings)
    async with Client(boot_app.mcp):
        async with asyncio.timeout(3):
            while boot_app.runtime_status["state"] != "error":
                await asyncio.sleep(0.01)

    boot_trace = (boot_settings.runtime_dir / "error-trace.log").read_text(encoding="utf-8")
    assert "operation=bootstrap" in boot_trace
    assert "boot-boom-[REDACTED]" in boot_trace
    assert "kmcp_tok1" not in boot_trace

    # Sync failure trace
    sync_settings = replace(
        Settings.from_paths(vault_root=tmp_path / "v2", project_root=tmp_path / "p2"),
        error_trace_log_enabled=True,
    )
    sync_calls = 0

    class FailOnSecondSync:
        async def sync(self, **kwargs):
            nonlocal sync_calls
            sync_calls += 1
            if sync_calls == 1:
                return IndexRunSummary(unchanged=1)
            raise RuntimeError("sync-boom-kmcp_tok2")

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda s: (FakeStore(), OperationLog(s.runtime_dir), {s.dense_model: FailOnSecondSync()}),
    )
    sync_app = daemon.create_daemon_application(sync_settings)
    async with Client(sync_app.mcp) as client:
        async with asyncio.timeout(3):
            while sync_app.runtime_status["state"] != "ready":
                await asyncio.sleep(0.01)
        res = await client.call_tool("knowledge-index-sync", {}, raise_on_error=False)
        assert res.is_error

    sync_trace = (sync_settings.runtime_dir / "error-trace.log").read_text(encoding="utf-8")
    assert "operation=sync" in sync_trace
    assert "sync-boom-[REDACTED]" in sync_trace
    assert "kmcp_tok2" not in sync_trace


@pytest.mark.anyio
async def test_auth_middleware_require_auth_stays_fail_closed_after_revoking_last_token(tmp_path, monkeypatch):
    from dataclasses import replace
    import anyio
    import httpx2
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from mcp_test_helpers import serve_http
    from test_server import FakeStore

    settings = replace(
        Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project"),
        daemon_bind_host="100.64.0.10",
    )

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda s: (FakeStore(), OperationLog(s.runtime_dir), {s.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    meta, token = application.auth_store.issue_token("only-laptop")
    assert application.auth_store.is_configured() is True

    middleware = daemon.build_daemon_middleware(application)
    assert middleware[0].kwargs["require_auth"] is True

    async with serve_http(application.mcp, middleware=middleware) as mcp_url:
        base = mcp_url.removesuffix("/mcp")
        async with httpx2.AsyncClient() as http:
            with anyio.fail_after(3):
                while (await http.get(f"{base}/health")).json()["status"] != "ready":
                    await anyio.sleep(0.01)

            ok = await http.get(f"{base}/api/status", headers={"Authorization": f"Bearer {token}"})
            assert ok.status_code == 200

            # Revoke the last active token so auth_store.is_configured() becomes False at runtime
            assert application.auth_store.revoke_token(meta["id"]) is True
            assert application.auth_store.is_configured() is False

            # Must remain fail-closed (401) for unauthenticated and revoked callers
            unauth_api = await http.get(f"{base}/api/status")
            assert unauth_api.status_code == 401
            revoked_api = await http.get(f"{base}/api/status", headers={"Authorization": f"Bearer {token}"})
            assert revoked_api.status_code == 401
            unauth_mcp = await http.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
            assert unauth_mcp.status_code == 401

            # Deleting auth.json completely at runtime must also stay fail-closed (401)
            (settings.runtime_dir / "auth.json").unlink()
            assert application.auth_store.is_configured() is False
            deleted_api = await http.get(f"{base}/api/status")
            assert deleted_api.status_code == 401


@pytest.mark.anyio
async def test_lifespan_closes_optin_loggers_even_when_qdrant_client_close_raises(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import replace
    from fastmcp import Client
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    settings = replace(
        Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project"),
        query_log_enabled=True,
        error_trace_log_enabled=True,
    )

    class ExplodingCloseClient:
        async def close(self):
            raise RuntimeError("qdrant close failure")

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    store = FakeStore()
    store.client = ExplodingCloseClient()
    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda s: (store, OperationLog(s.runtime_dir), {s.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    closed: list[str] = []
    orig_query_close = application.query_logger.close
    orig_error_close = application.error_logger.close

    def track_query_close():
        closed.append("query")
        orig_query_close()

    def track_error_close():
        closed.append("error")
        orig_error_close()

    monkeypatch.setattr(application.query_logger, "close", track_query_close)
    monkeypatch.setattr(application.error_logger, "close", track_error_close)

    with pytest.raises(RuntimeError, match="qdrant close failure"):
        async with Client(application.mcp) as client:
            async with asyncio.timeout(3):
                while application.runtime_status["state"] != "ready":
                    await asyncio.sleep(0.01)
            await client.call_tool("qdrant-find", {"query": "open-file-handle"})
            application.error_logger.log_exception("test", exc=RuntimeError("open-error-handle"))
            assert application.query_logger._file._handler is not None
            assert application.error_logger._file._handler is not None

    assert closed == ["query", "error"]
    assert application.query_logger._file._handler is None
    assert application.error_logger._file._handler is None


def test_verify_bind_port_available_fails_fast_on_occupied_loopback_port():
    import socket
    import knowledge_mcp.daemon as daemon

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = occupied.getsockname()[1]
        with pytest.raises(OSError):
            daemon.verify_bind_port_available("127.0.0.1", busy_port)


def test_run_daemon_fails_fast_on_port_conflict_before_mcp_run_and_logs_errno(settings):
    import socket

    mcp_mock = MagicMock()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        busy_port = occupied.getsockname()[1]
        with patch("knowledge_mcp.daemon.create_application", return_value=MagicMock(mcp=mcp_mock)):
            with pytest.raises(OSError):
                run_daemon(settings, host="127.0.0.1", port=busy_port)

    mcp_mock.run.assert_not_called()
    stored = (settings.runtime_dir / "daemon.log").read_text(encoding="utf-8")
    assert "daemon_failed" in stored
    assert "exc=OSError" in stored
    assert "errno=" in stored


def test_run_daemon_honors_persisted_runtime_settings_verbose_from_boot(settings):
    from knowledge_mcp.runtime_settings import RuntimeSettingsStore

    RuntimeSettingsStore(settings.runtime_dir).update(daemon_log_verbose=True)
    with patch("knowledge_mcp.daemon.create_daemon_application", side_effect=RuntimeError("boot-detail-visible")):
        with pytest.raises(RuntimeError, match="boot-detail-visible"):
            run_daemon(settings)

    stored = (settings.runtime_dir / "daemon.log").read_text(encoding="utf-8")
    assert "daemon_failed" in stored
    assert "boot-detail-visible" in stored
    assert "Traceback (most recent call last):" in stored


def test_run_daemon_routes_uvicorn_logging_to_root(settings, monkeypatch):
    import knowledge_mcp.daemon as daemon

    application = daemon.create_daemon_application(settings)
    captured: dict[str, object] = {}
    monkeypatch.setattr(application.mcp, "run", lambda **kw: captured.update(kw))
    monkeypatch.setattr(daemon, "create_daemon_application", lambda _: application)
    monkeypatch.setattr(daemon, "verify_bind_port_available", lambda host, port: None)

    run_daemon(settings)

    assert captured["uvicorn_config"] == {"log_config": None}


def test_run_daemon_shares_runtime_settings_store_between_logging_and_application(settings, monkeypatch):
    import logging
    import knowledge_mcp.daemon as daemon

    real_create = daemon.create_daemon_application
    holder: dict[str, object] = {}
    before_lines: list[str] = []
    after_lines: list[str] = []

    def wrapped_create(s, **kwargs):
        app = real_create(s, **kwargs)
        holder["app"] = app

        def fake_run(**run_kw):
            logging.getLogger("knowledge_mcp.share").warning("hidden before toggle")
            before_lines.extend(daemon.read_daemon_log_tail(s.runtime_dir, limit=20))
            app.runtime_settings_store.update(daemon_log_verbose=True)
            logging.getLogger("knowledge_mcp.share").warning("visible after toggle")
            after_lines.extend(daemon.read_daemon_log_tail(s.runtime_dir, limit=20))

        monkeypatch.setattr(app.mcp, "run", fake_run)
        return app

    monkeypatch.setattr(daemon, "create_daemon_application", wrapped_create)
    monkeypatch.setattr(daemon, "verify_bind_port_available", lambda host, port: None)

    run_daemon(settings)

    assert holder.get("app") is not None
    assert not any("hidden before toggle" in line for line in before_lines)
    assert any("logger=knowledge_mcp.share" in line for line in before_lines)
    assert any("visible after toggle" in line for line in after_lines)


def test_daemon_logging_lowers_warning_root_level_for_uvicorn_info_and_restores(tmp_path):
    import logging
    import knowledge_mcp.daemon as daemon
    from knowledge_mcp.runtime_settings import RuntimeSettings, RuntimeSettingsStore

    root = logging.getLogger()
    saved_level = root.level
    try:
        root.setLevel(logging.WARNING)
        verbose_dir = tmp_path / "verbose"
        with daemon.daemon_logging(verbose_dir, verbose=True):
            assert root.level == logging.INFO
            logging.getLogger("uvicorn.error").info("Application startup complete.")
        assert root.level == logging.WARNING

        verbose_log = (verbose_dir / "daemon.log").read_text(encoding="utf-8")
        assert "INFO uvicorn.error Application startup complete." in verbose_log

        live_dir = tmp_path / "live"
        store = RuntimeSettingsStore(live_dir, defaults=RuntimeSettings(daemon_log_verbose=False))
        with daemon.daemon_logging(live_dir, runtime_settings_store=store):
            assert root.level == logging.INFO
            logging.getLogger("uvicorn.error").info("Started server process [1234]")
            store.update(daemon_log_verbose=True)
            logging.getLogger("uvicorn.error").info("Application startup complete.")
        assert root.level == logging.WARNING

        live_lines = (live_dir / "daemon.log").read_text(encoding="utf-8").splitlines()
        assert len(live_lines) == 2
        assert live_lines[0].endswith(" INFO runtime_message")
        assert "Started server process" not in live_lines[0]
        assert "INFO uvicorn.error Application startup complete." in live_lines[1]

        root.setLevel(logging.DEBUG)
        with daemon.daemon_logging(tmp_path / "debug"):
            assert root.level == logging.DEBUG
        assert root.level == logging.DEBUG
    finally:
        root.setLevel(saved_level)
