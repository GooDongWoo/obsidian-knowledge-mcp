"""Opt-in rotating query and error-trace loggers with secret redaction."""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import re
import threading
import traceback
from typing import Any

from .runtime_settings import RuntimeSettingsStore


_AUTH_HEADER_RE = re.compile(r"(Authorization:\s*)[^\r\n]+", re.IGNORECASE)
_COOKIE_HEADER_RE = re.compile(r"((?:Set-)?Cookie:\s*)[^\r\n]+", re.IGNORECASE)
_SESSION_COOKIE_RE = re.compile(r"(\bkmcp_session=)[^\s;\"']+", re.IGNORECASE)
_BEARER_RE = re.compile(r"\b(Bearer\s+)[^\s\"']+")
_KMCP_TOKEN_RE = re.compile(r"kmcp_(?!session=)[A-Za-z0-9_-]+")
_PASSWORD_DOUBLE_RE = re.compile(r'("password"\s*:\s*)"[^"]*"', re.IGNORECASE)
_PASSWORD_SINGLE_RE = re.compile(r"('password'\s*:\s*)'[^']*'", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    """Redact bearer tokens, ``kmcp_`` keys, Authorization/Cookie headers, session cookies, and JSON passwords."""
    if not text:
        return text
    redacted = _AUTH_HEADER_RE.sub(r"\1[REDACTED]", text)
    redacted = _COOKIE_HEADER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _SESSION_COOKIE_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _BEARER_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _KMCP_TOKEN_RE.sub("[REDACTED]", redacted)
    redacted = _PASSWORD_DOUBLE_RE.sub(r'\1"[REDACTED]"', redacted)
    redacted = _PASSWORD_SINGLE_RE.sub(r"\1'[REDACTED]'", redacted)
    return redacted


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, dict):
        result: dict[Any, Any] = {}
        for k, v in value.items():
            redacted_key = redact_secrets(k) if isinstance(k, str) else k
            if isinstance(k, str) and k.lower() == "password" and v is not None:
                result[redacted_key] = "[REDACTED]"
            else:
                result[redacted_key] = _redact_value(v)
        return result
    if isinstance(value, (list, tuple)):
        return [_redact_value(item) for item in value]
    return value


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class _OptInRotatingFile:
    """Lazy, thread-safe rotating UTF-8 file writer that avoids global logger state."""

    def __init__(self, path: Path, *, max_bytes: int, backup_count: int) -> None:
        self.path = path
        self._max_bytes = max_bytes
        self._backup_count = backup_count
        self._lock = threading.Lock()
        self._handler: RotatingFileHandler | None = None

    def _ensure_handler_locked(self) -> RotatingFileHandler:
        if self._handler is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                self.path,
                maxBytes=self._max_bytes,
                backupCount=self._backup_count,
                encoding="utf-8",
            )
            handler.setFormatter(logging.Formatter("%(message)s"))
            self._handler = handler
        return self._handler

    def _close_locked(self) -> None:
        if self._handler is not None:
            try:
                self._handler.flush()
            finally:
                self._handler.close()
                self._handler = None

    def write(self, message: str) -> None:
        record = logging.LogRecord(
            name="knowledge_mcp.optin",
            level=logging.INFO,
            pathname="",
            lineno=0,
            msg=message,
            args=(),
            exc_info=None,
        )
        with self._lock:
            handler = self._ensure_handler_locked()
            handler.emit(record)

    def flush_and_read_lines(self) -> list[str]:
        with self._lock:
            if self._handler is not None:
                self._handler.flush()
            if not self.path.is_file():
                return []
            with self.path.open("r", encoding="utf-8", errors="replace") as handle:
                return [line.rstrip("\r\n") for line in handle]

    def close(self) -> None:
        with self._lock:
            self._close_locked()


class OptInQueryLogger:
    """Opt-in rotating JSONL logger for search queries (``query.jsonl``)."""

    def __init__(
        self,
        runtime_dir: Path,
        settings_store: RuntimeSettingsStore,
        *,
        max_bytes: int = 5_242_880,
        backup_count: int = 3,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        self._settings_store = settings_store
        self._file = _OptInRotatingFile(
            self.runtime_dir / "query.jsonl",
            max_bytes=max_bytes,
            backup_count=backup_count,
        )

    def log_query(
        self,
        *,
        client_label: str,
        token_id: str,
        transport: str,
        query: str,
        filters: dict[str, Any],
        limit: int,
        rerank_requested: bool,
        rerank_applied: bool,
        result_count: int,
        elapsed_ms: float,
        error_code: str | None = None,
    ) -> None:
        """Write a single-line redacted JSONL query record when query logging is enabled."""
        if not self._settings_store.get().query_log_enabled:
            self._file.close()
            return

        payload = {
            "ts": _utc_now_iso(),
            "client_label": client_label,
            "token_id": token_id,
            "transport": transport,
            "query": redact_secrets(query),
            "filters": _redact_value(filters) if filters is not None else {},
            "limit": limit,
            "rerank_requested": rerank_requested,
            "rerank_applied": rerank_applied,
            "result_count": result_count,
            "elapsed_ms": elapsed_ms,
            "error_code": error_code,
        }
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        self._file.write(line)

    def tail(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return up to the last ``limit`` valid JSON objects from ``query.jsonl``."""
        if limit <= 0:
            return []
        lines = self._file.flush_and_read_lines()
        if not lines:
            return []
        recent: deque[dict[str, Any]] = deque(maxlen=limit)
        for line in lines:
            if not line.strip():
                continue
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                recent.append(parsed)
        return list(recent)

    def close(self) -> None:
        """Flush and close the underlying rotating file handler."""
        self._file.close()


class OptInErrorTraceLogger:
    """Opt-in rotating traceback logger (``error-trace.log``)."""

    def __init__(
        self,
        runtime_dir: Path,
        settings_store: RuntimeSettingsStore,
        *,
        max_bytes: int = 2_097_152,
        backup_count: int = 3,
    ) -> None:
        self.runtime_dir = Path(runtime_dir)
        self._settings_store = settings_store
        self._file = _OptInRotatingFile(
            self.runtime_dir / "error-trace.log",
            max_bytes=max_bytes,
            backup_count=backup_count,
        )

    def log_exception(
        self,
        operation: str,
        *,
        exc: BaseException | None = None,
        client_label: str | None = None,
        path: str | None = None,
    ) -> None:
        """Write a redacted traceback entry when error trace logging is enabled."""
        if not self._settings_store.get().error_trace_log_enabled:
            self._file.close()
            return

        ts = _utc_now_iso()
        if exc is not None:
            tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)).rstrip()
        else:
            tb_text = traceback.format_exc().rstrip()

        header = (
            f"[{ts}] operation={operation} "
            f"client_label={client_label if client_label is not None else '-'} "
            f"path={path if path is not None else '-'}"
        )
        block = f"{header}\n{tb_text}" if tb_text else header
        self._file.write(redact_secrets(block))

    def tail(self, limit: int = 100) -> list[str]:
        """Return up to the last ``limit`` lines from ``error-trace.log``."""
        if limit <= 0:
            return []
        lines = self._file.flush_and_read_lines()
        if not lines:
            return []
        return lines[-limit:]

    def close(self) -> None:
        """Flush and close the underlying rotating file handler."""
        self._file.close()
