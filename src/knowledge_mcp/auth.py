"""Authentication, per-client bearer tokens, session cookies, and login rate limiting."""

from __future__ import annotations

import base64
import binascii
from collections import deque
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
import threading
import time
from typing import Any, Callable, Literal
from urllib.parse import urlsplit, urlunsplit

from .state import index_lock


SESSION_COOKIE_NAME = "kmcp_session"

_SCRYPT_N = 16384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_SALT_BYTES = 16
_SCRYPT_MAXMEM = 32 * 1024 * 1024
_LAST_USED_THROTTLE_SECONDS = 60.0
_MAX_LABEL_LENGTH = 64


@dataclass(frozen=True, slots=True)
class AuthIdentity:
    """Authenticated caller identity attached to the active request context."""

    token_id: str
    label: str
    method: Literal["bearer", "session", "none"]


current_auth_identity: ContextVar[AuthIdentity | None] = ContextVar(
    "current_auth_identity",
    default=None,
)


def hash_password(password: str) -> str:
    """Hash a password with scrypt using a fresh 16-byte random salt."""
    salt = secrets.token_bytes(_SCRYPT_SALT_BYTES)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
        maxmem=_SCRYPT_MAXMEM,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(derived).decode("ascii")
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt_b64}${dk_b64}"


def verify_password(password: str, encoded: str) -> bool:
    """Verify a plaintext password against a stored ``scrypt$...`` hash."""
    if not isinstance(password, str) or not isinstance(encoded, str):
        return False
    parts = encoded.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n = int(parts[1])
        r = int(parts[2])
        p = int(parts[3])
        if n <= 1 or r <= 0 or p <= 0:
            return False
        salt = base64.b64decode(parts[4], validate=True)
        expected_dk = base64.b64decode(parts[5], validate=True)
        if not salt or not expected_dk:
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n,
            r=r,
            p=p,
            dklen=len(expected_dk),
            maxmem=_SCRYPT_MAXMEM,
        )
    except (ValueError, TypeError, OverflowError, binascii.Error):
        return False
    return hmac.compare_digest(derived, expected_dk)


def generate_token() -> str:
    """Generate a high-entropy bearer token prefixed with ``kmcp_``."""
    return "kmcp_" + secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Return the lowercase SHA-256 hex digest of a bearer token."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _parse_utc(value: str | None) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return data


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


def _public_token_view(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry["id"],
        "label": entry["label"],
        "created_at": entry["created_at"],
        "last_used_at": entry.get("last_used_at"),
        "revoked_at": entry.get("revoked_at"),
    }


def _normalize_daemon_url(daemon_url: str) -> str:
    if not isinstance(daemon_url, str):
        raise ValueError("daemon_url must be a string")
    raw = daemon_url.strip()
    if not raw:
        raise ValueError("daemon_url must not be empty")
    parsed = urlsplit(raw)
    if parsed.scheme and parsed.netloc:
        path = parsed.path.rstrip("/")
        if path.endswith("/mcp"):
            path = path[:-4].rstrip("/")
        return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, "", ""))
    cleaned = raw.rstrip("/")
    if cleaned.endswith("/mcp"):
        cleaned = cleaned[:-4].rstrip("/")
    return cleaned


class AuthStore:
    """Durable store for dashboard password hash, session secret, and bearer tokens."""

    def __init__(self, runtime_dir: Path, *, static_token: str | None = None) -> None:
        self.runtime_dir = Path(runtime_dir)
        self.static_token = static_token if static_token else None
        self._path = self.runtime_dir / "auth.json"

    def _load_unlocked(self) -> dict[str, Any]:
        data = _read_json_dict(self._path)
        if not data:
            return {"version": 1, "tokens": []}
        data.setdefault("version", 1)
        tokens = data.get("tokens")
        if not isinstance(tokens, list):
            data["tokens"] = []
        return data

    def _load(self) -> dict[str, Any]:
        if not self._path.exists():
            return {"version": 1, "tokens": []}
        with index_lock(self.runtime_dir, lock_name="auth.lock"):
            return self._load_unlocked()

    def has_password(self) -> bool:
        data = self._load()
        return bool(data.get("password_hash"))

    def is_configured(self) -> bool:
        if self.static_token:
            return True
        data = self._load()
        if data.get("password_hash"):
            return True
        return any(t.get("revoked_at") is None for t in data.get("tokens", []))

    def summary(self) -> dict[str, Any]:
        data = self._load()
        has_pw = bool(data.get("password_hash"))
        active_count = sum(1 for t in data.get("tokens", []) if t.get("revoked_at") is None)
        static_configured = bool(self.static_token)
        return {
            "has_password": has_pw,
            "active_token_count": active_count,
            "static_token_configured": static_configured,
            "configured": static_configured or has_pw or active_count > 0,
        }

    def set_password(self, password: str) -> None:
        if not isinstance(password, str) or len(password) < 8:
            raise ValueError("Password must be at least 8 characters")
        pw_hash = hash_password(password)
        with index_lock(self.runtime_dir, lock_name="auth.lock"):
            data = self._load_unlocked()
            data["password_hash"] = pw_hash
            # Always rotate session_secret so older browser sessions become invalid.
            data["session_secret"] = secrets.token_hex(32)
            _write_json_atomic(self._path, data)

    def verify_password(self, password: str) -> bool:
        data = self._load()
        encoded = data.get("password_hash")
        if not isinstance(encoded, str) or not encoded:
            return False
        return verify_password(password, encoded)

    def issue_token(self, label: str) -> tuple[dict[str, Any], str]:
        if not isinstance(label, str):
            raise ValueError("Token label must be a string")
        clean_label = label.strip()
        if not clean_label or len(clean_label) > _MAX_LABEL_LENGTH:
            raise ValueError(f"Token label must be between 1 and {_MAX_LABEL_LENGTH} characters")

        plaintext = generate_token()
        token_hash = hash_token(plaintext)
        created_at = _format_utc(_utc_now())

        with index_lock(self.runtime_dir, lock_name="auth.lock"):
            data = self._load_unlocked()
            existing_ids = {t.get("id") for t in data["tokens"]}
            token_id = secrets.token_hex(8)
            while token_id in existing_ids:
                token_id = secrets.token_hex(8)
            entry: dict[str, Any] = {
                "id": token_id,
                "label": clean_label,
                "token_hash": token_hash,
                "created_at": created_at,
                "last_used_at": None,
                "revoked_at": None,
            }
            data["tokens"].append(entry)
            _write_json_atomic(self._path, data)
        return _public_token_view(entry), plaintext

    def list_tokens(self) -> list[dict[str, Any]]:
        data = self._load()
        return [_public_token_view(entry) for entry in data.get("tokens", [])]

    def revoke_token(self, token_id: str) -> bool:
        if not isinstance(token_id, str) or not token_id or not self._path.exists():
            return False
        with index_lock(self.runtime_dir, lock_name="auth.lock"):
            data = self._load_unlocked()
            for entry in data.get("tokens", []):
                if entry.get("id") == token_id:
                    if entry.get("revoked_at") is not None:
                        return False
                    entry["revoked_at"] = _format_utc(_utc_now())
                    _write_json_atomic(self._path, data)
                    return True
            return False

    def authenticate_bearer(self, token: str) -> AuthIdentity | None:
        if not isinstance(token, str) or not token:
            return None
        if self.static_token and hmac.compare_digest(token, self.static_token):
            return AuthIdentity(token_id="static-env", label="static-env", method="bearer")
        if not self._path.exists():
            return None

        candidate_hash = hash_token(token)
        data = self._load()
        matched: dict[str, Any] | None = None
        for entry in data.get("tokens", []):
            if entry.get("revoked_at") is not None:
                continue
            stored_hash = entry.get("token_hash")
            if isinstance(stored_hash, str) and hmac.compare_digest(candidate_hash, stored_hash):
                matched = entry

        if matched is None:
            return None

        now_dt = _utc_now()
        last_dt = _parse_utc(matched.get("last_used_at"))
        should_update = last_dt is None or (now_dt - last_dt).total_seconds() >= _LAST_USED_THROTTLE_SECONDS

        if should_update:
            with index_lock(self.runtime_dir, lock_name="auth.lock"):
                fresh_data = self._load_unlocked()
                fresh_entry = next(
                    (e for e in fresh_data.get("tokens", []) if e.get("id") == matched["id"]),
                    None,
                )
                if fresh_entry is None or fresh_entry.get("revoked_at") is not None:
                    return None
                fresh_last = _parse_utc(fresh_entry.get("last_used_at"))
                if fresh_last is None or (now_dt - fresh_last).total_seconds() >= _LAST_USED_THROTTLE_SECONDS:
                    fresh_entry["last_used_at"] = _format_utc(now_dt)
                    _write_json_atomic(self._path, fresh_data)
                matched = fresh_entry

        return AuthIdentity(
            token_id=matched["id"],
            label=matched["label"],
            method="bearer",
        )

    def create_session_cookie(self, *, ttl_seconds: int = 604800) -> str:
        with index_lock(self.runtime_dir, lock_name="auth.lock"):
            data = self._load_unlocked()
            secret = data.get("session_secret")
            if not isinstance(secret, str) or not secret:
                secret = secrets.token_hex(32)
                data["session_secret"] = secret
                _write_json_atomic(self._path, data)

        exp_unix = int(time.time()) + int(ttl_seconds)
        nonce = secrets.token_hex(16)
        payload = f"{exp_unix}.{nonce}"
        sig_hex = hmac.new(
            secret.encode("utf-8"),
            payload.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{payload}.{sig_hex}"

    def verify_session_cookie(self, cookie_value: str) -> AuthIdentity | None:
        if not isinstance(cookie_value, str) or not cookie_value:
            return None
        parts = cookie_value.split(".")
        if len(parts) != 3:
            return None
        exp_str, nonce, sig_hex = parts
        if not exp_str or not nonce or not sig_hex:
            return None
        try:
            exp_unix = int(exp_str)
        except ValueError:
            return None

        data = self._load()
        secret = data.get("session_secret")
        if not isinstance(secret, str) or not secret:
            return None

        expected_sig = hmac.new(
            secret.encode("utf-8"),
            f"{exp_str}.{nonce}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig_hex, expected_sig):
            return None
        if int(time.time()) > exp_unix:
            return None
        return AuthIdentity(
            token_id="dashboard-session",
            label="dashboard",
            method="session",
        )


@dataclass(slots=True)
class _RateState:
    failures: deque[float]
    locked_until: float | None = None


class LoginRateLimiter:
    """In-memory sliding-window per-IP login failure limiter."""

    def __init__(
        self,
        max_failures: int = 5,
        window_seconds: float = 60.0,
        lockout_seconds: float = 60.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_failures < 1:
            raise ValueError("max_failures must be at least 1")
        if window_seconds <= 0 or lockout_seconds <= 0:
            raise ValueError("window_seconds and lockout_seconds must be positive")
        self.max_failures = max_failures
        self.window_seconds = float(window_seconds)
        self.lockout_seconds = float(lockout_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[str, _RateState] = {}

    def _prune(self, state: _RateState, now: float) -> None:
        cutoff = now - self.window_seconds
        while state.failures and state.failures[0] <= cutoff:
            state.failures.popleft()

    def check(self, client_ip: str) -> float:
        now = self._clock()
        with self._lock:
            state = self._states.get(client_ip)
            if state is None:
                return 0.0
            if state.locked_until is not None:
                remaining = state.locked_until - now
                if remaining > 0.0:
                    return remaining
                state.locked_until = None
                state.failures.clear()
                self._states.pop(client_ip, None)
            return 0.0

    def record_failure(self, client_ip: str) -> None:
        now = self._clock()
        with self._lock:
            state = self._states.get(client_ip)
            if state is None:
                state = _RateState(failures=deque())
                self._states[client_ip] = state
            elif state.locked_until is not None:
                if now < state.locked_until:
                    return
                state.locked_until = None
                state.failures.clear()

            self._prune(state, now)
            state.failures.append(now)
            if len(state.failures) >= self.max_failures:
                state.locked_until = now + self.lockout_seconds
                state.failures.clear()

    def record_success(self, client_ip: str) -> None:
        with self._lock:
            self._states.pop(client_ip, None)


class ClientAuthStore:
    """Client-side bearer token cache keyed by normalized daemon URL."""

    def __init__(self, runtime_dir: Path) -> None:
        self.runtime_dir = Path(runtime_dir)
        self._path = self.runtime_dir / "client-auth.json"

    def _load_unlocked(self) -> dict[str, Any]:
        data = _read_json_dict(self._path)
        if not data:
            return {"version": 1, "servers": {}}
        data.setdefault("version", 1)
        if not isinstance(data.get("servers"), dict):
            data["servers"] = {}
        return data

    def get_token(self, daemon_url: str, *, env_token: str | None = None) -> str | None:
        if env_token:
            return env_token
        key = _normalize_daemon_url(daemon_url)
        if not self._path.exists():
            return None
        with index_lock(self.runtime_dir, lock_name="client-auth.lock"):
            data = self._load_unlocked()
        entry = data["servers"].get(key)
        if isinstance(entry, dict):
            token = entry.get("token")
            if isinstance(token, str) and token:
                return token
        return None

    def save_token(
        self,
        daemon_url: str,
        *,
        token: str,
        token_id: str,
        label: str,
    ) -> None:
        if not isinstance(token, str) or not token:
            raise ValueError("token must not be empty")
        key = _normalize_daemon_url(daemon_url)
        with index_lock(self.runtime_dir, lock_name="client-auth.lock"):
            data = self._load_unlocked()
            data["servers"][key] = {
                "token": token,
                "token_id": token_id,
                "label": label,
                "saved_at": _format_utc(_utc_now()),
            }
            _write_json_atomic(self._path, data)

    def remove_token(self, daemon_url: str) -> bool:
        key = _normalize_daemon_url(daemon_url)
        if not self._path.exists():
            return False
        with index_lock(self.runtime_dir, lock_name="client-auth.lock"):
            data = self._load_unlocked()
            servers = data["servers"]
            if key not in servers:
                return False
            del servers[key]
            _write_json_atomic(self._path, data)
            return True
