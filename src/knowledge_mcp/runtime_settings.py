"""Durable runtime settings store for opt-in diagnostic features."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any

from .state import index_lock


_SETTINGS_FILENAME = "runtime-settings.json"
_LOCK_FILENAME = "runtime-settings.lock"
_KNOWN_KEYS = frozenset({"query_log_enabled", "error_trace_log_enabled", "daemon_log_verbose"})


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """Toggleable runtime diagnostics flags."""

    query_log_enabled: bool = False
    error_trace_log_enabled: bool = False
    daemon_log_verbose: bool = False

    def to_dict(self) -> dict[str, bool]:
        """Return a JSON-serializable dict representation."""
        return {
            "query_log_enabled": self.query_log_enabled,
            "error_trace_log_enabled": self.error_trace_log_enabled,
            "daemon_log_verbose": self.daemon_log_verbose,
        }


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        if os.name != "nt":
            os.chmod(path, 0o600)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class RuntimeSettingsStore:
    """Thread-safe and process-safe store for ``runtime-settings.json``."""

    def __init__(self, runtime_dir: Path, *, defaults: RuntimeSettings | None = None) -> None:
        self.runtime_dir = Path(runtime_dir)
        self._path = self.runtime_dir / _SETTINGS_FILENAME
        self._defaults = defaults if defaults is not None else RuntimeSettings()
        self._lock = threading.Lock()
        self._settings = self._load_initial()

    def _read_overlay(self, base: RuntimeSettings) -> RuntimeSettings:
        if not self._path.is_file():
            return base
        try:
            raw = self._path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return base
        if not isinstance(data, dict):
            return base

        values = base.to_dict()
        for key in _KNOWN_KEYS:
            value = data.get(key)
            if type(value) is bool:
                values[key] = value
        return RuntimeSettings(**values)

    def _load_initial(self) -> RuntimeSettings:
        if not self._path.is_file():
            return self._defaults
        with index_lock(self.runtime_dir, lock_name=_LOCK_FILENAME):
            return self._read_overlay(self._defaults)

    def get(self) -> RuntimeSettings:
        """Return the current in-memory runtime settings."""
        with self._lock:
            return self._settings

    def update(self, **changes: Any) -> RuntimeSettings:
        """Validate, atomically persist, and apply runtime setting changes."""
        for key, value in changes.items():
            if key not in _KNOWN_KEYS:
                raise ValueError(f"Unknown runtime setting: {key}")
            if type(value) is not bool:
                raise ValueError(f"{key} must be a boolean")

        with self._lock:
            with index_lock(self.runtime_dir, lock_name=_LOCK_FILENAME):
                base = self._read_overlay(self._settings)
                values = base.to_dict()
                values.update(changes)
                updated = RuntimeSettings(**values)
                _write_json_atomic(self._path, updated.to_dict())
                self._settings = updated
                return updated
