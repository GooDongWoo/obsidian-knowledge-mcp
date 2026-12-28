"""Daemon lifecycle and Streamable HTTP application runner."""

import asyncio
import atexit
from collections import deque
from dataclasses import asdict
from contextlib import asynccontextmanager, contextmanager
import errno
from http.cookies import CookieError, SimpleCookie
import inspect
import io
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from typing import Any, Callable
import urllib.request

from .auth import AuthIdentity, AuthStore, LoginRateLimiter, SESSION_COOKIE_NAME, current_auth_identity
from .config import (
    DEFAULT_DAEMON_HOST,
    DEFAULT_DAEMON_PORT,
    Settings,
    _parse_bool_env,
    is_loopback_host,
    is_wildcard_host,
    resolve_local_connect_host,
)
from .optin_logging import OptInErrorTraceLogger, OptInQueryLogger, redact_secrets
from .runtime_settings import RuntimeSettings, RuntimeSettingsStore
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
    "daemon_bind_waiting",
    "daemon_failed",
    "daemon_idle_shutdown",
}
_LIFECYCLE_METADATA_CODES = frozenset({
    "daemon_starting",
    "daemon_bind_waiting",
    "daemon_failed",
    "daemon_idle_shutdown",
})
_STREAM_EVENT_CODES = frozenset({"runtime_stdout", "runtime_stderr"})
_SAFE_IDENT_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_MAX_STREAM_BUFFER_CHARS = 65536
_ACTIVE_LOG_HANDLER_LOCK = threading.Lock()
_ACTIVE_LOG_HANDLERS: dict[Path, logging.Handler] = {}

_BIND_RETRY_ERRNOS = frozenset({errno.EADDRNOTAVAIL, 10049})
_PUBLIC_AUTH_PATHS = frozenset({"/health", "/dashboard", "/api/auth/login", "/api/auth/logout"})
_UNAUTHORIZED_BODY = json.dumps({"code": "unauthorized", "error": "Authentication required."}).encode("utf-8")
_UNAUTHORIZED_HEADERS = [
    (b"content-type", b"application/json"),
    (b"content-length", str(len(_UNAUTHORIZED_BODY)).encode("ascii")),
    (b"www-authenticate", b"Bearer"),
]


def _sanitize_identifier(value: object, *, max_len: int = 64) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = _SAFE_IDENT_RE.sub("_", value.strip())[:max_len]
    if not cleaned or not any(ch.isalnum() for ch in cleaned):
        return None
    return cleaned


def _extract_exception_info(record: logging.LogRecord) -> tuple[str | None, int | None, BaseException | None]:
    exc: BaseException | None = None
    exc_type_name: str | None = None
    if record.exc_info and isinstance(record.exc_info, tuple) and len(record.exc_info) >= 2:
        exc_type, exc_value = record.exc_info[0], record.exc_info[1]
        if isinstance(exc_value, BaseException):
            exc = exc_value
            exc_type_name = type(exc_value).__name__
        elif isinstance(exc_type, type) and issubclass(exc_type, BaseException):
            exc_type_name = exc_type.__name__
    if exc is None and exc_type_name is None:
        if isinstance(record.msg, BaseException):
            exc = record.msg
            exc_type_name = type(exc).__name__
        else:
            extra_exc = getattr(record, "exc", None)
            if isinstance(extra_exc, BaseException):
                exc = extra_exc
                exc_type_name = type(exc).__name__
    err_no: int | None = None
    if isinstance(exc, OSError):
        raw_errno = exc.errno
        if type(raw_errno) is int:
            err_no = raw_errno
        else:
            raw_winerror = getattr(exc, "winerror", None)
            if type(raw_winerror) is int:
                err_no = raw_winerror
    return exc_type_name, err_no, exc


class _EventFormatter(logging.Formatter):
    def __init__(self, is_verbose: Callable[[], bool] | None = None) -> None:
        super().__init__()
        self._is_verbose = is_verbose if is_verbose is not None else (lambda: False)

    def format(self, record: logging.LogRecord) -> str:
        code = getattr(record, "event_code", "runtime_message")
        if not isinstance(code, str) or code not in _EVENT_CODES:
            code = "runtime_message"
        ts = self.formatTime(record)
        level = logging.getLevelName(record.levelno)
        is_stream = code in _STREAM_EVENT_CODES

        if self._is_verbose():
            msg = record.getMessage()
            if is_stream:
                return f"{ts} {level} {code} {redact_secrets(msg)}" if msg else f"{ts} {level} {code}"
            parts = [f"{ts} {level} {record.name}"]
            if code != "runtime_message":
                parts.append(f"[{code}]")
            if msg:
                parts.append(redact_secrets(msg))
            line = " ".join(parts)
            tb_text = ""
            if record.exc_info and isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
                tb_text = self.formatException(record.exc_info)
            else:
                _, _, exc = _extract_exception_info(record)
                if exc is not None and exc.__traceback__ is not None:
                    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
            if tb_text:
                return f"{line}\n{redact_secrets(tb_text)}"
            return line

        # Never format the message, arguments, or traceback in default mode:
        # any of them may include a query, returned document or filesystem path.
        parts = [ts, level, code]
        if not is_stream and (record.levelno >= logging.WARNING or code in _LIFECYCLE_METADATA_CODES):
            logger_name = _sanitize_identifier(record.name)
            if logger_name:
                parts.append(f"logger={logger_name}")
            module_name = _sanitize_identifier(record.module)
            func_name = _sanitize_identifier(record.funcName) if record.funcName != "<module>" else None
            if module_name and func_name:
                parts.append(f"loc={module_name}.{func_name}")
            exc_name, err_no, _ = _extract_exception_info(record)
            safe_exc = _sanitize_identifier(exc_name)
            if safe_exc:
                parts.append(f"exc={safe_exc}")
            if type(err_no) is int:
                parts.append(f"errno={err_no}")
        return " ".join(parts)


class _EventStream(io.TextIOBase):
    def __init__(
        self,
        handler: logging.Handler,
        code: str,
        console=None,
        *,
        is_verbose: Callable[[], bool] | None = None,
    ) -> None:
        self.handler = handler
        self.code = code
        self.console = console
        self._is_verbose = is_verbose if is_verbose is not None else (lambda: False)
        self._lock = threading.Lock()
        self._buffer = ""

    @property
    def encoding(self) -> str:
        return "utf-8"

    def _emit_line(self, line: str, *, include_text: bool) -> None:
        if not line.strip():
            return
        msg = line if include_text else ""
        record = logging.LogRecord("daemon", logging.INFO, "", 0, msg, (), None)
        record.event_code = self.code
        self.handler.handle(record)

    def write(self, text: str) -> int:
        if not text:
            return 0
        verbose = bool(self._is_verbose())
        lines_to_emit: list[str] = []
        if verbose:
            with self._lock:
                self._buffer += text
                normalized = self._buffer.replace("\r\n", "\n")
                if "\n" in normalized:
                    parts = normalized.split("\n")
                    self._buffer = parts.pop()
                    for part in parts:
                        lines_to_emit.append(part.rsplit("\r", 1)[-1])
                else:
                    self._buffer = normalized
                if len(self._buffer) > _MAX_STREAM_BUFFER_CHARS:
                    collapsed = self._buffer.rsplit("\r", 1)[-1]
                    while len(collapsed) > _MAX_STREAM_BUFFER_CHARS:
                        lines_to_emit.append(collapsed[:_MAX_STREAM_BUFFER_CHARS])
                        collapsed = collapsed[_MAX_STREAM_BUFFER_CHARS:]
                    self._buffer = collapsed
            for line in lines_to_emit:
                self._emit_line(line, include_text=True)
        else:
            with self._lock:
                self._buffer = ""
            self._emit_line(text, include_text=False)
        if self.console is not None:
            self.console.write(text)
        return len(text)

    def flush(self) -> None:
        remainder = ""
        verbose = bool(self._is_verbose())
        with self._lock:
            if self._buffer:
                if verbose:
                    remainder = self._buffer.replace("\r\n", "\n").rsplit("\r", 1)[-1]
                self._buffer = ""
        if remainder:
            self._emit_line(remainder, include_text=True)
        self.handler.flush()
        if self.console is not None:
            self.console.flush()


@contextmanager
def daemon_logging(
    runtime_dir: Path,
    *,
    console: bool = False,
    verbose: bool | None = None,
    runtime_settings_store: RuntimeSettingsStore | None = None,
):
    """Bound logs in the child process, including writes from third parties."""
    runtime_dir = Path(runtime_dir)
    runtime_dir.mkdir(parents=True, exist_ok=True)
    resolved_runtime_dir = runtime_dir.resolve()
    if runtime_settings_store is not None:
        is_verbose: Callable[[], bool] = lambda: bool(runtime_settings_store.get().daemon_log_verbose)
    elif verbose is not None:
        fixed_verbose = bool(verbose)
        is_verbose = lambda: fixed_verbose
    else:
        try:
            env_verbose = _parse_bool_env("KNOWLEDGE_DAEMON_LOG_VERBOSE", False)
        except ValueError:
            env_verbose = False
        is_verbose = lambda: env_verbose

    handler = RotatingFileHandler(
        runtime_dir / "daemon.log", encoding="utf-8",
        maxBytes=positive_env_int("KNOWLEDGE_DAEMON_LOG_MAX_BYTES", 1048576),
        backupCount=positive_env_int("KNOWLEDGE_DAEMON_LOG_BACKUP_COUNT", 3),
    )
    handler.setFormatter(_EventFormatter(is_verbose=is_verbose))
    root = logging.getLogger()
    previous_root_level = root.level
    loggers = [root] + [logger for logger in logging.root.manager.loggerDict.values()
                        if isinstance(logger, logging.Logger)]
    previous = [(logger, logger.handlers[:], logger.propagate) for logger in loggers]
    stdout, stderr = sys.stdout, sys.stderr
    for logger in loggers:
        logger.handlers = []
        logger.propagate = True
    if previous_root_level > logging.INFO:
        root.setLevel(logging.INFO)
    root.addHandler(handler)
    if console:
        root.addHandler(logging.StreamHandler(stderr))
    stdout_stream = _EventStream(handler, "runtime_stdout", stdout if console else None, is_verbose=is_verbose)
    stderr_stream = _EventStream(handler, "runtime_stderr", stderr if console else None, is_verbose=is_verbose)
    sys.stdout = stdout_stream
    sys.stderr = stderr_stream
    with _ACTIVE_LOG_HANDLER_LOCK:
        previous_handler = _ACTIVE_LOG_HANDLERS.get(resolved_runtime_dir)
        _ACTIVE_LOG_HANDLERS[resolved_runtime_dir] = handler
    try:
        yield
    finally:
        sys.stdout, sys.stderr = stdout, stderr
        root.setLevel(previous_root_level)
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
        try:
            try:
                stdout_stream.flush()
            finally:
                stderr_stream.flush()
        finally:
            with _ACTIVE_LOG_HANDLER_LOCK:
                if _ACTIVE_LOG_HANDLERS.get(resolved_runtime_dir) is handler:
                    if previous_handler is None:
                        _ACTIVE_LOG_HANDLERS.pop(resolved_runtime_dir, None)
                    else:
                        _ACTIVE_LOG_HANDLERS[resolved_runtime_dir] = previous_handler
            handler.close()


def _read_tail_lines(log_path: Path, limit: int) -> list[str]:
    try:
        with log_path.open("r", encoding="utf-8", errors="replace") as handle:
            return [line.rstrip("\r\n") for line in deque(handle, maxlen=limit)]
    except FileNotFoundError:
        return []


def read_daemon_log_tail(runtime_dir: Path, limit: int = 100) -> list[str]:
    """Return up to the last ``limit`` lines from ``daemon.log``."""
    if limit <= 0:
        return []
    resolved = Path(runtime_dir).resolve()
    log_path = resolved / "daemon.log"
    with _ACTIVE_LOG_HANDLER_LOCK:
        handler = _ACTIVE_LOG_HANDLERS.get(resolved)
    if handler is not None:
        handler.acquire()
        try:
            handler.flush()
            return _read_tail_lines(log_path, limit)
        finally:
            handler.release()
    return _read_tail_lines(log_path, limit)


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
    connect_host = resolve_local_connect_host(host)
    url = f"http://{connect_host}:{port}/health"
    try:
        opener = urllib.request.urlopen if urllib.request.urlopen is not _STDLIB_URLOPEN else _LOCAL_OPENER.open
        with opener(url, timeout=1.0) as response:
            return response.status == 200
    except Exception:
        return False


def wait_for_bind_address(
    host: str,
    port: int,
    *,
    retry_seconds: float = 60.0,
    retry_interval: float = 2.0,
    sleep: Any = time.sleep,
    clock: Any = time.monotonic,
) -> None:
    """Wait until a non-loopback, non-wildcard NIC IP is assigned and bindable."""
    if is_loopback_host(host) or is_wildcard_host(host):
        return

    clean_host = (host or "").strip()
    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
    family = socket.AF_INET6 if ":" in clean_host else socket.AF_INET
    deadline = clock() + retry_seconds

    while True:
        try:
            with socket.socket(family, socket.SOCK_STREAM) as sock:
                sock.bind((clean_host, port))
            return
        except OSError as exc:
            if exc.errno not in _BIND_RETRY_ERRNOS and getattr(exc, "winerror", None) not in _BIND_RETRY_ERRNOS:
                raise
            remaining = deadline - clock()
            if remaining <= 0:
                raise TimeoutError(
                    f"Bind address {host}:{port} did not become available within {retry_seconds}s"
                ) from exc
            logging.getLogger(__name__).warning("", extra={"event_code": "daemon_bind_waiting"})
            sleep(min(retry_interval, remaining))


def verify_bind_port_available(host: str, port: int) -> None:
    """Fail fast before lifespan/bootstrap when the target bind port is occupied."""
    clean_host = (host or "").strip()
    if clean_host.startswith("[") and clean_host.endswith("]"):
        clean_host = clean_host[1:-1]
    infos = socket.getaddrinfo(
        clean_host or "127.0.0.1",
        port,
        type=socket.SOCK_STREAM,
        flags=socket.AI_PASSIVE,
    )
    seen: set[tuple[int, Any]] = set()
    for af, socktype, proto, _, sockaddr in infos:
        key = (af, sockaddr)
        if key in seen:
            continue
        seen.add(key)
        with socket.socket(af, socktype, proto) as sock:
            if sys.platform == "win32":
                exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
                if exclusive is not None:
                    sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            else:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(sockaddr)


def ensure_bind_auth_policy(host: str, auth_store: AuthStore) -> None:
    """Refuse to expose a non-loopback listener when authentication is unconfigured."""
    if not is_loopback_host(host) and not auth_store.is_configured():
        raise RuntimeError(
            "Refusing to bind to non-loopback address without authentication configured. "
            "Run 'knowledge-mcp auth set-password' or set KNOWLEDGE_API_TOKEN."
        )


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
    env["KNOWLEDGE_RERANKER_MODEL"] = settings.reranker_model
    env["KNOWLEDGE_QDRANT_URL"] = settings.qdrant_url
    env["KNOWLEDGE_INFERENCE_PRECISION"] = settings.inference_precision
    env["KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES"] = str(settings.daemon_idle_timeout_minutes)
    env["KNOWLEDGE_DAEMON_BACKGROUND"] = "1"
    env["KNOWLEDGE_DAEMON_BIND_HOST"] = host
    env["KNOWLEDGE_DAEMON_PORT"] = str(port)
    if settings.allowed_hosts:
        env["KNOWLEDGE_ALLOWED_HOSTS"] = ",".join(settings.allowed_hosts)
    else:
        env.pop("KNOWLEDGE_ALLOWED_HOSTS", None)
    if settings.api_token is not None:
        env["KNOWLEDGE_API_TOKEN"] = settings.api_token
    else:
        env.pop("KNOWLEDGE_API_TOKEN", None)
    env["KNOWLEDGE_BIND_RETRY_SECONDS"] = str(settings.bind_retry_seconds)
    env["KNOWLEDGE_BIND_RETRY_INTERVAL"] = str(settings.bind_retry_interval)
    env["KNOWLEDGE_QUERY_LOG_ENABLED"] = "true" if settings.query_log_enabled else "false"
    env["KNOWLEDGE_ERROR_TRACE_LOG_ENABLED"] = "true" if settings.error_trace_log_enabled else "false"
    env["KNOWLEDGE_DAEMON_LOG_VERBOSE"] = "true" if settings.daemon_log_verbose else "false"
    if settings.env_file is not None:
        env["KNOWLEDGE_ENV_FILE"] = str(settings.env_file)
    else:
        env.pop("KNOWLEDGE_ENV_FILE", None)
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
    runtime_settings_store = RuntimeSettingsStore(
        settings.runtime_dir,
        defaults=RuntimeSettings(
            query_log_enabled=settings.query_log_enabled,
            error_trace_log_enabled=settings.error_trace_log_enabled,
            daemon_log_verbose=settings.daemon_log_verbose,
        ),
    )
    with daemon_logging(
        settings.runtime_dir,
        console=use_console,
        runtime_settings_store=runtime_settings_store,
    ):
        try:
            logging.getLogger(__name__).warning("", extra={"event_code": "daemon_starting"})
            _run_daemon(settings, host, port, runtime_settings_store=runtime_settings_store)
        except BaseException:
            logging.getLogger(__name__).error("", extra={"event_code": "daemon_failed"}, exc_info=True)
            raise


def _run_daemon(
    settings: Settings,
    host: str = DEFAULT_DAEMON_HOST,
    port: int = DEFAULT_DAEMON_PORT,
    *,
    runtime_settings_store: RuntimeSettingsStore | None = None,
) -> None:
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
        create_kwargs: dict[str, Any] = {}
        if runtime_settings_store is not None:
            params = inspect.signature(create_daemon_application).parameters
            param = params.get("runtime_settings_store")
            accepts_store = (
                param is not None
                and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
            ) or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
            if accepts_store:
                create_kwargs["runtime_settings_store"] = runtime_settings_store
        application = create_daemon_application(settings, **create_kwargs)
        ensure_bind_auth_policy(host, application.auth_store)
        wait_for_bind_address(
            host,
            port,
            retry_seconds=settings.bind_retry_seconds,
            retry_interval=settings.bind_retry_interval,
        )
        if is_loopback_host(host) or is_wildcard_host(host):
            verify_bind_port_available(host, port)
        mcp = application.mcp

        import threading

        allowed = list(settings.effective_allowed_hosts)
        run_kwargs: dict[str, Any] = {
            "transport": "http",
            "host": host,
            "port": port,
            "path": "/mcp",
            "uvicorn_config": {"log_config": None},
        }
        if "*" in allowed:
            run_kwargs["host_origin_protection"] = False
        else:
            clean_host = (host or "").strip()
            if clean_host and not is_wildcard_host(clean_host) and clean_host not in allowed:
                allowed.append(clean_host)
            run_kwargs["host_origin_protection"] = True
            run_kwargs["allowed_hosts"] = allowed
        run_kwargs["middleware"] = build_daemon_middleware(
            application,
            require_auth=not is_loopback_host(host),
        )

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


class _AuthMiddleware:
    """Pure ASGI authentication middleware supporting Bearer tokens and /api/* session cookies."""

    def __init__(self, app: Any, *, auth_store: AuthStore | None, require_auth: bool = False) -> None:
        self.app = app
        self.auth_store = auth_store
        self.require_auth = bool(require_auth)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path in _PUBLIC_AUTH_PATHS:
            token = current_auth_identity.set(None)
            try:
                await self.app(scope, receive, send)
            finally:
                current_auth_identity.reset(token)
            return

        if not self.require_auth and (
            self.auth_store is None or not await run_blocking(self.auth_store.is_configured)
        ):
            identity: AuthIdentity | None = AuthIdentity(
                token_id="local",
                label="local",
                method="none",
            )
        else:
            if self.auth_store is None:
                identity = None
            else:
                identity = await self._authenticate_request(scope, path)
            if identity is None:
                await send({
                    "type": "http.response.start",
                    "status": 401,
                    "headers": _UNAUTHORIZED_HEADERS,
                })
                await send({
                    "type": "http.response.body",
                    "body": _UNAUTHORIZED_BODY,
                    "more_body": False,
                })
                return

        token = current_auth_identity.set(identity)
        try:
            await self.app(scope, receive, send)
        finally:
            current_auth_identity.reset(token)

    async def _authenticate_request(self, scope: dict[str, Any], path: str) -> AuthIdentity | None:
        auth_header: str | None = None
        cookie_headers: list[str] = []
        for raw_name, raw_value in scope.get("headers", ()):
            name = raw_name.lower()
            if name == b"authorization" and auth_header is None:
                auth_header = raw_value.decode("latin-1")
            elif name == b"cookie":
                cookie_headers.append(raw_value.decode("latin-1"))

        if auth_header:
            parts = auth_header.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                bearer = parts[1].strip()
                if bearer:
                    identity = await run_blocking(self.auth_store.authenticate_bearer, bearer)
                    if identity is not None:
                        return identity

        if path.startswith("/api/") and cookie_headers:
            cookie: SimpleCookie = SimpleCookie()
            try:
                cookie.load("; ".join(cookie_headers))
            except CookieError:
                return None
            morsel = cookie.get(SESSION_COOKIE_NAME)
            if morsel is not None and morsel.value:
                return await run_blocking(self.auth_store.verify_session_cookie, morsel.value)

        return None


def build_daemon_middleware(application: Any, *, require_auth: bool | None = None) -> list[Any]:
    """Build Starlette ASGI middleware stack for the daemon without top-level Starlette import."""
    from starlette.middleware import Middleware

    if require_auth is None:
        settings = getattr(application, "settings", None)
        bind_host = getattr(settings, "daemon_bind_host", None)
        require_auth = bool(bind_host) and not is_loopback_host(bind_host)

    middlewares: list[Any] = []
    auth_store = getattr(application, "auth_store", None)
    if auth_store is not None or require_auth:
        middlewares.append(
            Middleware(_AuthMiddleware, auth_store=auth_store, require_auth=bool(require_auth))
        )
    runtime = getattr(application, "daemon_runtime", None)
    if isinstance(runtime, _DaemonRuntime):
        middlewares.append(Middleware(_IdleActivityMiddleware, runtime=runtime))
    return middlewares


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
        except Exception as exc:
            self.status.update(state="error", phase="idle", last_error="bootstrap_failed")
            logging.getLogger(__name__).error("", extra={"event_code": "daemon_failed"}, exc_info=True)
            error_logger = getattr(getattr(self, "application", None), "error_logger", None)
            if error_logger is not None:
                try:
                    await run_blocking(error_logger.log_exception, "bootstrap", exc=exc)
                except Exception:
                    pass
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
                except Exception as exc:
                    self.status.update(state="error", phase="idle", last_error="sync_failed")
                    error_logger = getattr(getattr(self, "application", None), "error_logger", None)
                    if error_logger is not None:
                        identity = current_auth_identity.get()
                        label = identity.label if identity is not None else "local"
                        try:
                            await run_blocking(
                                error_logger.log_exception,
                                "sync",
                                exc=exc,
                                client_label=label,
                            )
                        except Exception:
                            pass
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
            logging.getLogger(__name__).error("", extra={"event_code": "daemon_failed"}, exc_info=True)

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
                try:
                    await asyncio.gather(*tasks, return_exceptions=True)
                    store = self.application.store
                    stores = getattr(store, "stores", {"default": store})
                    for selected in stores.values():
                        client = getattr(selected, "client", None)
                        if client is not None:
                            await client.close()
                finally:
                    for attr in ("query_logger", "error_logger"):
                        optin_logger = getattr(self.application, attr, None)
                        if optin_logger is not None:
                            try:
                                optin_logger.close()
                            except Exception:
                                pass


def create_daemon_application(
    settings: Settings,
    *,
    idle_timeout_seconds: float | None = None,
    idle_poll_interval: float | None = None,
    on_idle_shutdown: Any = None,
    runtime_settings_store: RuntimeSettingsStore | None = None,
):
    """Register tools/health without touching Qdrant, models or the state DB."""
    from .dashboard import register_dashboard_and_auth_routes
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
    application.auth_store = AuthStore(settings.runtime_dir, static_token=settings.api_token)
    application.login_rate_limiter = LoginRateLimiter()
    application.runtime_settings_store = (
        runtime_settings_store
        if runtime_settings_store is not None
        else RuntimeSettingsStore(
            settings.runtime_dir,
            defaults=RuntimeSettings(
                query_log_enabled=settings.query_log_enabled,
                error_trace_log_enabled=settings.error_trace_log_enabled,
                daemon_log_verbose=settings.daemon_log_verbose,
            ),
        )
    )
    application.query_logger = OptInQueryLogger(
        settings.runtime_dir,
        application.runtime_settings_store,
        max_bytes=positive_env_int("KNOWLEDGE_QUERY_LOG_MAX_BYTES", 5_242_880),
        backup_count=positive_env_int("KNOWLEDGE_QUERY_LOG_BACKUP_COUNT", 3),
    )
    application.error_logger = OptInErrorTraceLogger(
        settings.runtime_dir,
        application.runtime_settings_store,
        max_bytes=positive_env_int("KNOWLEDGE_ERROR_TRACE_LOG_MAX_BYTES", 2_097_152),
        backup_count=positive_env_int("KNOWLEDGE_ERROR_TRACE_LOG_BACKUP_COUNT", 3),
    )

    @application.mcp.tool(name="knowledge-index-sync", description="Trigger synchronization of the local Vault index.")
    async def knowledge_index_sync(rebuild: bool = False, force_full_hash: bool = False) -> dict[str, Any]:
        return await runtime.sync(rebuild=rebuild, force_full_hash=force_full_hash)

    @application.mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        from starlette.responses import JSONResponse

        return JSONResponse({"status": runtime.status["state"]})

    register_http_api(application, runtime)
    register_dashboard_and_auth_routes(application, runtime)
    return application
