"""Daemon lifecycle and Streamable HTTP application runner."""

import asyncio
import atexit
import math
from dataclasses import asdict
from contextlib import asynccontextmanager, contextmanager
import io
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any
import urllib.request

from .config import DEFAULT_DAEMON_HOST, DEFAULT_DAEMON_PORT, Settings
from .service import get_service_manager, spawn_detached
from .state import async_index_lock, finish_thread, index_lock, positive_env_int, run_blocking


def create_application(*args, **kwargs):
    from .server import create_application as _create_application

    return _create_application(*args, **kwargs)


_EVENT_CODES = {
    "runtime_message",
    "runtime_stdout",
    "runtime_stderr",
    "daemon_starting",
    "daemon_failed",
    "daemon_idle_shutdown",
}


class _EventFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        code = getattr(record, "event_code", "runtime_message")
        if not isinstance(code, str) or code not in _EVENT_CODES:
            code = "runtime_message"
        # Never format the message, arguments, logger name or traceback: any
        # of them may include a query, returned document or filesystem path.
        return f"{self.formatTime(record)} {logging.getLevelName(record.levelno)} {code}"


class _EventStream(io.TextIOBase):
    def __init__(self, handler: logging.Handler, code: str, console=None) -> None:
        self.handler = handler
        self.code = code
        self.console = console

    @property
    def encoding(self) -> str:
        return "utf-8"

    def write(self, text: str) -> int:
        if text.strip():
            record = logging.LogRecord("daemon", logging.INFO, "", 0, "", (), None)
            record.event_code = self.code
            self.handler.handle(record)
        if self.console is not None:
            self.console.write(text)
        return len(text)

    def flush(self) -> None:
        self.handler.flush()
        if self.console is not None:
            self.console.flush()


@contextmanager
def daemon_logging(runtime_dir: Path, *, console: bool = False):
    """Bound logs in the child process, including writes from third parties."""
    runtime_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        runtime_dir / "daemon.log", encoding="utf-8",
        maxBytes=positive_env_int("KNOWLEDGE_DAEMON_LOG_MAX_BYTES", 1048576),
        backupCount=positive_env_int("KNOWLEDGE_DAEMON_LOG_BACKUP_COUNT", 3),
    )
    handler.setFormatter(_EventFormatter())
    root = logging.getLogger()
    loggers = [root] + [logger for logger in logging.root.manager.loggerDict.values()
                        if isinstance(logger, logging.Logger)]
    previous = [(logger, logger.handlers[:], logger.propagate) for logger in loggers]
    stdout, stderr = sys.stdout, sys.stderr
    for logger in loggers:
        logger.handlers = []
        logger.propagate = True
    root.addHandler(handler)
    if console:
        root.addHandler(logging.StreamHandler(stderr))
    sys.stdout = _EventStream(handler, "runtime_stdout", stdout if console else None)
    sys.stderr = _EventStream(handler, "runtime_stderr", stderr if console else None)
    try:
        yield
    finally:
        sys.stdout, sys.stderr = stdout, stderr
        for logger, handlers, propagate in previous:
            logger.handlers = handlers
            logger.propagate = propagate
        # Libraries may configure new loggers while running. Detach handlers
        # bound to our temporary streams before returning to an embedding caller.
        previous_loggers = {logger for logger, _, _ in previous}
        for logger in logging.root.manager.loggerDict.values():
            if isinstance(logger, logging.Logger) and logger not in previous_loggers:
                logger.handlers = [item for item in logger.handlers
                                   if not isinstance(getattr(item, "stream", None), _EventStream)]
        handler.close()


def get_daemon_pid(runtime_dir: Path) -> int | None:
    """Read the daemon PID from daemon.pid if it exists."""
    pid_path = runtime_dir / "daemon.pid"
    if pid_path.is_file():
        try:
            return int(pid_path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            return None
    return None


_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_STDLIB_URLOPEN = urllib.request.urlopen


def is_daemon_running(port: int = DEFAULT_DAEMON_PORT, host: str = DEFAULT_DAEMON_HOST) -> bool:
    """Check HTTP liveness, independently of model/index readiness."""
    url = f"http://{host}:{port}/health"
    try:
        opener = urllib.request.urlopen if urllib.request.urlopen is not _STDLIB_URLOPEN else _LOCAL_OPENER.open
        with opener(url, timeout=1.0) as response:
            return response.status == 200
    except Exception:
        return False


def start_daemon_process(
    settings: Settings | None = None,
    port: int = DEFAULT_DAEMON_PORT,
    host: str = DEFAULT_DAEMON_HOST,
    timeout: float | None = None,
) -> int:
    """Start the daemon in a background process and wait for its listener."""
    if is_daemon_running(port=port, host=host):
        pid = get_daemon_pid(settings.runtime_dir) if settings else None
        return pid or 0

    if settings is None:
        settings = Settings.from_env("codex")
    if timeout is None:
        try:
            timeout = float(os.environ.get("KNOWLEDGE_DAEMON_START_TIMEOUT", "900"))
        except ValueError:
            timeout = 900.0
        if not math.isfinite(timeout) or timeout <= 0:
            timeout = 900.0

    # Each stdio client owns a separate proxy. Serialize startup across those
    # processes, then recheck liveness before allocating another model copy.
    with index_lock(settings.runtime_dir, lock_name="daemon-start.lock"):
        if is_daemon_running(port=port, host=host):
            return get_daemon_pid(settings.runtime_dir) or 0
        return _start_daemon_locked(settings, port, host, timeout)


def _start_daemon_locked(settings: Settings, port: int, host: str, timeout: float) -> int:
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    log_path = settings.runtime_dir / "daemon.log"

    service = get_service_manager(settings, host=host, port=port)
    try:
        service_installed = service.status().installed
    except Exception:
        service_installed = False
    if service_installed:
        try:
            service.start()
        except Exception:
            pass
        else:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if is_daemon_running(port=port, host=host):
                    return get_daemon_pid(settings.runtime_dir) or 0
                time.sleep(0.5)
            raise TimeoutError(
                f"Daemon service did not become healthy within {timeout} seconds on http://{host}:{port}/mcp"
            )

    python_exe = sys.executable
    if sys.platform == "win32":
        pythonw = Path(sys.executable).parent / "pythonw.exe"
        if pythonw.is_file():
            python_exe = str(pythonw)

    cmd = [
        python_exe,
        "-m",
        "knowledge_mcp.cli",
        "daemon",
        "run",
        "--background",
        "--host",
        host,
        "--port",
        str(port),
        "--client",
        settings.client_name,
    ]

    env = os.environ.copy()
    env["KNOWLEDGE_VAULT_ROOT"] = str(settings.vault_root)
    env["KNOWLEDGE_PROJECT_ROOT"] = str(settings.project_root)
    env["KNOWLEDGE_COLLECTION"] = settings.collection_name
    env["KNOWLEDGE_DENSE_MODEL"] = settings.dense_model
    env["KNOWLEDGE_INFERENCE_PRECISION"] = settings.inference_precision
    env["KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES"] = str(settings.daemon_idle_timeout_minutes)
    env["KNOWLEDGE_DAEMON_BACKGROUND"] = "1"
    if settings.config_path is not None:
        env["KNOWLEDGE_CONFIG_PATH"] = str(settings.config_path)
    else:
        env.pop("KNOWLEDGE_CONFIG_PATH", None)

    # The child installs rotating safe streams. An inherited raw file handle
    # would bypass both privacy filtering and rotation for its entire lifetime.
    spawn = spawn_detached(
        cmd,
        cwd=settings.project_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        env=env,
        close_fds=True,
    )
    if sys.platform == "win32" and not spawn.broke_away and sys.stderr is not None:
        print(
            "Note: daemon started inside caller job; run 'knowledge-mcp daemon install' "
            "for persistent background survival.",
            file=sys.stderr,
        )
    proc = spawn.process

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_daemon_running(port=port, host=host):
            return proc.pid
        if proc.poll() is not None:
            raise RuntimeError(
                f"Daemon process exited prematurely with code {proc.returncode}. Check log at {log_path}"
            )
        time.sleep(0.5)

    # Keep the startup lock until the child is gone. A child whose listener
    # never opens must not race the next client's startup. Windows venv
    # launchers have a child interpreter, so terminate the owned process tree.
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        proc.terminate()
    proc.wait(timeout=5)
    raise TimeoutError(f"Daemon did not become healthy within {timeout} seconds on http://{host}:{port}/mcp")


def stop_daemon_process(
    settings: Settings | None = None,
    port: int = DEFAULT_DAEMON_PORT,
    host: str = DEFAULT_DAEMON_HOST,
    timeout: float = 5.0,
) -> bool:
    """Stop the background daemon process if running."""
    if settings is None:
        settings = Settings.from_env("codex")

    service = get_service_manager(settings, host=host, port=port)
    try:
        service_installed = service.status().installed
    except Exception:
        service_installed = False
    if service_installed:
        try:
            service.stop()
        except Exception:
            pass

    pid = get_daemon_pid(settings.runtime_dir)
    if pid is not None:
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/F", "/PID", str(pid)],
                    check=False,
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
            else:
                os.kill(pid, signal.SIGTERM)
        except OSError:
            pass

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_daemon_running(port=port, host=host):
            pid_path = settings.runtime_dir / "daemon.pid"
            if pid_path.is_file():
                try:
                    pid_path.unlink()
                except OSError:
                    pass
            return True
        time.sleep(0.2)

    return not is_daemon_running(port=port, host=host)


def run_daemon(
    settings: Settings,
    host: str = DEFAULT_DAEMON_HOST,
    port: int = DEFAULT_DAEMON_PORT,
    *,
    background: bool = False,
) -> None:
    use_console = (
        not background
        and os.environ.get("KNOWLEDGE_DAEMON_BACKGROUND") != "1"
        and sys.stderr is not None
    )
    with daemon_logging(settings.runtime_dir, console=use_console):
        try:
            logging.getLogger(__name__).warning("", extra={"event_code": "daemon_starting"})
            _run_daemon(settings, host, port)
        except BaseException:
            logging.getLogger(__name__).error("", extra={"event_code": "daemon_failed"})
            raise


def _run_daemon(settings: Settings, host: str = DEFAULT_DAEMON_HOST, port: int = DEFAULT_DAEMON_PORT) -> None:
    """Open HTTP first; the lifespan owns initialization and shared models."""

    pid_path = settings.runtime_dir / "daemon.pid"
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()), encoding="utf-8")

    def cleanup_pid() -> None:
        if get_daemon_pid(settings.runtime_dir) == os.getpid():
            try:
                pid_path.unlink()
            except OSError:
                pass

    atexit.register(cleanup_pid)

    try:
        application = create_daemon_application(settings)
        mcp = application.mcp

        from starlette.middleware import Middleware
        import threading

        run_kwargs: dict[str, Any] = {
            "transport": "http",
            "host": host,
            "port": port,
            "path": "/mcp",
            "host_origin_protection": True,
            "allowed_hosts": [host, "127.0.0.1", "localhost", "[::1]"],
        }
        runtime = getattr(application, "daemon_runtime", None)
        if isinstance(runtime, _DaemonRuntime):
            run_kwargs["middleware"] = [Middleware(_IdleActivityMiddleware, runtime=runtime)]

        previous_sigterm = None
        in_main_thread = threading.current_thread() is threading.main_thread()
        if in_main_thread:
            # Uvicorn re-raises SIGTERM after shutdown; ignore it on the main
            # thread so cleanup_pid() runs and idle shutdown exits with code 0.
            previous_sigterm = signal.signal(signal.SIGTERM, lambda *_: None)
        try:
            mcp.run(**run_kwargs)
        finally:
            if in_main_thread and previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)
    finally:
        cleanup_pid()


class _IdleActivityMiddleware:
    """Pure ASGI middleware tracking real requests while ignoring /health pings."""

    def __init__(self, app: Any, *, runtime: "_DaemonRuntime") -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("path") == "/health":
            await self.app(scope, receive, send)
            return
        self.runtime.active_requests += 1
        self.runtime.record_activity()
        try:
            await self.app(scope, receive, send)
        finally:
            self.runtime.active_requests = max(0, self.runtime.active_requests - 1)
            self.runtime.record_activity()


def _request_process_shutdown() -> None:
    signal.raise_signal(signal.SIGTERM)


class _DaemonRuntime:
    """One lifespan, one model set, and one FIFO lock for all sync requests."""

    def __init__(
        self,
        settings: Settings,
        *,
        idle_timeout_seconds: float | None = None,
        idle_poll_interval: float | None = None,
        on_idle_shutdown: Any = None,
    ) -> None:
        self.settings = settings
        self.writer = asyncio.Lock()
        self.dependencies_ready = asyncio.Event()
        self.sync_tasks: set[asyncio.Task] = set()
        self.stopping = False
        self.active_requests = 0
        self.last_activity = time.monotonic()
        self.idle_timeout_seconds = (
            float(settings.daemon_idle_timeout_minutes * 60)
            if idle_timeout_seconds is None
            else float(idle_timeout_seconds)
        )
        self.idle_poll_interval = (
            min(30.0, max(0.5, self.idle_timeout_seconds / 4.0))
            if idle_poll_interval is None and self.idle_timeout_seconds > 0
            else (idle_poll_interval or 30.0)
        )
        self._on_idle_shutdown = _request_process_shutdown if on_idle_shutdown is None else on_idle_shutdown
        self.status = {"state": "starting", "phase": "bootstrap", "last_completed": None,
                       "last_error": None, "last_index": {}}

    def record_activity(self) -> None:
        self.last_activity = time.monotonic()

    def is_idle(self, now: float | None = None) -> bool:
        if self.idle_timeout_seconds <= 0 or self.stopping:
            return False
        if self.active_requests > 0 or self.sync_tasks:
            return False
        if self.status["state"] in {"starting", "indexing"} or self.status.get("phase") == "reranker_warmup":
            return False
        current = time.monotonic() if now is None else now
        return (current - self.last_activity) >= self.idle_timeout_seconds

    async def _idle_watchdog(self) -> None:
        while not self.stopping:
            await asyncio.sleep(self.idle_poll_interval)
            if self.is_idle():
                logging.getLogger(__name__).warning("", extra={"event_code": "daemon_idle_shutdown"})
                self._on_idle_shutdown()
                return

    async def bootstrap(self) -> None:
        from .cli import _dependencies, ensure_qdrant

        try:
            await run_blocking(ensure_qdrant, self.settings)
            # Retain constructed clients even if shutdown occurs during model
            # loading, so lifespan cleanup can close them on this event loop.
            loading = asyncio.create_task(asyncio.to_thread(_dependencies, self.settings))
            try:
                dependencies = await asyncio.shield(loading)
            except asyncio.CancelledError:
                dependencies = await finish_thread(loading)
                self.application.store, self.application.operation_log, self.application.indexers = dependencies
                raise
            self.application.store, self.application.operation_log, self.application.indexers = dependencies
            self.status["last_index"] = await run_blocking(self.application.operation_log.index_status)
            self.application.index_snapshot = await self.application.read_index_status()
            self.dependencies_ready.set()
            await self.sync()
            reranker = getattr(self.application.store, "reranker", None)
            if hasattr(reranker, "warmup"):
                self.status["phase"] = "reranker_warmup"
                try:
                    await run_blocking(reranker.warmup)
                except Exception:
                    self.status["warmup_error"] = "reranker_warmup_failed"
                finally:
                    self.status["phase"] = "idle"
                self.application.index_snapshot = await self.application.read_index_status()
        except asyncio.CancelledError:
            self.status.update(state="error", phase="stopped")
            self.status["last_error"] = self.status["last_error"] or "startup_cancelled"
            raise
        except Exception:
            self.status.update(state="error", phase="idle", last_error="bootstrap_failed")
            logging.getLogger(__name__).error("", extra={"event_code": "daemon_failed"})
        finally:
            self.record_activity()
            self.dependencies_ready.set()

    async def sync(self, *, rebuild: bool = False, force_full_hash: bool = False) -> dict[str, Any]:
        from fastmcp.exceptions import ToolError

        task = asyncio.current_task()
        self.sync_tasks.add(task)
        try:
            await self.dependencies_ready.wait()
            if self.stopping or self.application.store is None:
                raise ToolError("Initialization failed or server is stopping; inspect knowledge-index-status.")
            async with self.writer:
                self.status.update(state="indexing", phase="sync")
                try:
                    async with async_index_lock(self.settings.runtime_dir):
                        if rebuild:
                            for selected in self.application.store.stores.values():
                                if await selected.client.collection_exists(selected.settings.collection_name):
                                    await selected.client.delete_collection(selected.settings.collection_name)
                            for indexer in self.application.indexers.values():
                                await run_blocking(indexer.manifest.clear)
                        summaries = {model: await indexer.sync(assume_locked=True, force_full_hash=force_full_hash)
                                     for model, indexer in self.application.indexers.items()}
                    result = {model: {**asdict(summary), "status": summary.status} for model, summary in summaries.items()}
                    self.application.index_snapshot = await self.application.read_index_status()
                    error = next((code for summary in summaries.values() for code in summary.error_codes), None)
                    failed = any(summary.failed for summary in summaries.values())
                    self.status.update(state="error" if failed else "ready", phase="idle",
                                       last_error=error, last_index=result)
                    if not failed:
                        self.status["last_completed"] = result
                    return result
                except asyncio.CancelledError:
                    self.status.update(state="error", phase="idle", last_error="sync_cancelled")
                    await self.record_failure("sync_cancelled")
                    raise
                except Exception:
                    self.status.update(state="error", phase="idle", last_error="sync_failed")
                    await self.record_failure("sync_failed")
                    raise ToolError("Index sync failed; inspect knowledge-index-status.") from None
        finally:
            self.sync_tasks.discard(task)
            self.record_activity()

    async def record_failure(self, code: str) -> None:
        self.application.index_snapshot.update(status="partial", error_code=code)
        try:
            await run_blocking(self.application.operation_log.record_index,
                              generation=None, added=0, changed=0, deleted=0,
                              status="partial", error_code=code)
        except Exception:
            # A broken state DB must not mask cancellation or the primary error.
            logging.getLogger(__name__).error("", extra={"event_code": "daemon_failed"})

    @asynccontextmanager
    async def lifespan(self, mcp):
        bootstrap = asyncio.create_task(self.bootstrap(), name="knowledge-bootstrap")
        watchdog = (
            asyncio.create_task(self._idle_watchdog(), name="knowledge-idle-watchdog")
            if self.idle_timeout_seconds > 0
            else None
        )
        try:
            yield
        finally:
            self.stopping = True
            tasks = self.sync_tasks | {bootstrap}
            if watchdog is not None:
                tasks.add(watchdog)
            for task in tasks:
                if not task.done():
                    task.cancel()
            # Shield only cleanup, never across yield/another task's cancel scope.
            import anyio
            with anyio.CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)
                store = self.application.store
                stores = getattr(store, "stores", {"default": store})
                for selected in stores.values():
                    client = getattr(selected, "client", None)
                    if client is not None:
                        await client.close()


def create_daemon_application(
    settings: Settings,
    *,
    idle_timeout_seconds: float | None = None,
    idle_poll_interval: float | None = None,
    on_idle_shutdown: Any = None,
):
    """Register tools/health without touching Qdrant, models or the state DB."""
    from .http_api import register_http_api

    runtime = _DaemonRuntime(
        settings,
        idle_timeout_seconds=idle_timeout_seconds,
        idle_poll_interval=idle_poll_interval,
        on_idle_shutdown=on_idle_shutdown,
    )
    application = create_application(settings, lifespan=runtime.lifespan)
    runtime.application = application
    application.runtime_status = runtime.status
    application.daemon_runtime = runtime

    @application.mcp.tool(name="knowledge-index-sync", description="Trigger synchronization of the local Vault index.")
    async def knowledge_index_sync(rebuild: bool = False, force_full_hash: bool = False) -> dict[str, Any]:
        return await runtime.sync(rebuild=rebuild, force_full_hash=force_full_hash)

    @application.mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        from starlette.responses import JSONResponse

        return JSONResponse({"status": runtime.status["state"], "pid": os.getpid()})

    register_http_api(application, runtime)
    return application
