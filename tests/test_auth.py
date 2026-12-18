from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from knowledge_mcp.auth import (
    SESSION_COOKIE_NAME,
    AuthIdentity,
    AuthStore,
    ClientAuthStore,
    LoginRateLimiter,
    current_auth_identity,
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)


def test_import_isolation_no_heavy_dependencies() -> None:
    forbidden = (
        "torch",
        "onnxruntime",
        "fastembed",
        "sentence_transformers",
        "fastmcp",
        "mcp",
        "pydantic",
        "starlette",
        "httpx2",
    )
    script = (
        "import sys; "
        "import knowledge_mcp.auth; "
        f"loaded = [m for m in {forbidden!r} if m in sys.modules]; "
        "assert not loaded, f'Unexpected heavy imports: {loaded}'"
    )
    env = os.environ.copy()
    src_dir = str(Path(__file__).resolve().parents[1] / "src")
    env["PYTHONPATH"] = src_dir + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr or result.stdout


def test_constants_and_identity_contextvar() -> None:
    assert SESSION_COOKIE_NAME == "kmcp_session"
    assert current_auth_identity.get() is None

    identity = AuthIdentity(token_id="tok-1", label="laptop", method="bearer")
    assert identity.token_id == "tok-1"
    assert identity.label == "laptop"
    assert identity.method == "bearer"
    with pytest.raises(AttributeError):
        identity.label = "other"  # type: ignore[misc]

    token = current_auth_identity.set(identity)
    try:
        assert current_auth_identity.get() == identity
    finally:
        current_auth_identity.reset(token)
    assert current_auth_identity.get() is None


def test_hash_and_verify_password() -> None:
    encoded_1 = hash_password("correct-horse-battery")
    encoded_2 = hash_password("correct-horse-battery")

    assert encoded_1 != encoded_2
    parts = encoded_1.split("$")
    assert len(parts) == 6
    assert parts[:4] == ["scrypt", "16384", "8", "1"]

    assert verify_password("correct-horse-battery", encoded_1) is True
    assert verify_password("correct-horse-battery", encoded_2) is True
    assert verify_password("wrong-password", encoded_1) is False

    # Intentional Unicode password regression test: verify scrypt handles non-ASCII UTF-8 passwords.
    unicode_hash = hash_password("비밀번호-테스트-1234")
    assert verify_password("비밀번호-테스트-1234", unicode_hash) is True
    assert verify_password("비밀번호-테스트-1235", unicode_hash) is False


@pytest.mark.parametrize(
    "malformed",
    [
        "",
        "plain-text",
        "bcrypt$16384$8$1$aaaa$bbbb",
        "scrypt$16384$8$1$onlyfive",
        "scrypt$notint$8$1$aaaa$bbbb",
        "scrypt$0$8$1$aaaa$bbbb",
        "scrypt$15$8$1$aaaa$bbbb",
        "scrypt$16384$8$1$!!!notbase64!!!$bbbb",
        "scrypt$16384$8$1$$",
    ],
)
def test_verify_password_malformed_returns_false(malformed: str) -> None:
    assert verify_password("anything", malformed) is False


def test_generate_and_hash_token() -> None:
    t1 = generate_token()
    t2 = generate_token()

    assert t1.startswith("kmcp_")
    assert t2.startswith("kmcp_")
    assert t1 != t2
    assert len(t1) >= 40

    h1 = hash_token(t1)
    assert h1 == hash_token(t1)
    assert h1 != hash_token(t2)
    assert len(h1) == 64
    assert all(ch in "0123456789abcdef" for ch in h1)


def test_auth_store_unconfigured_defaults(tmp_path: Path) -> None:
    store = AuthStore(tmp_path)

    assert store.is_configured() is False
    assert store.has_password() is False
    assert store.list_tokens() == []
    assert store.verify_password("some-password") is False
    assert store.authenticate_bearer("kmcp_missing") is None
    assert store.verify_session_cookie("123.abc.def") is None
    assert store.revoke_token("missing-id") is False
    assert store.summary() == {
        "has_password": False,
        "active_token_count": 0,
        "static_token_configured": False,
        "configured": False,
    }
    assert not (tmp_path / "auth.json").exists()


def test_auth_store_static_token_behavior(tmp_path: Path) -> None:
    store = AuthStore(tmp_path, static_token="env-secret-token")

    assert store.is_configured() is True
    assert store.has_password() is False
    assert store.summary() == {
        "has_password": False,
        "active_token_count": 0,
        "static_token_configured": True,
        "configured": True,
    }
    assert store.authenticate_bearer("env-secret-token") == AuthIdentity(
        token_id="static-env",
        label="static-env",
        method="bearer",
    )
    assert store.authenticate_bearer("wrong-token") is None
    assert store.authenticate_bearer("") is None

    empty_static = AuthStore(tmp_path, static_token="")
    assert empty_static.is_configured() is False
    assert empty_static.authenticate_bearer("") is None


def test_auth_store_set_password_and_session_rotation(tmp_path: Path) -> None:
    store = AuthStore(tmp_path)

    with pytest.raises(ValueError, match="Password must be at least 8 characters"):
        store.set_password("short7")

    store.set_password("initial-strong-pass")
    assert store.has_password() is True
    assert store.is_configured() is True
    assert store.verify_password("initial-strong-pass") is True
    assert store.verify_password("wrong-pass") is False

    cookie_v1 = store.create_session_cookie()
    assert store.verify_session_cookie(cookie_v1) == AuthIdentity(
        token_id="dashboard-session",
        label="dashboard",
        method="session",
    )

    # Rotating password rotates session_secret and invalidates prior cookies
    store.set_password("rotated-strong-pass")
    assert store.verify_password("initial-strong-pass") is False
    assert store.verify_password("rotated-strong-pass") is True
    assert store.verify_session_cookie(cookie_v1) is None

    cookie_v2 = store.create_session_cookie()
    assert store.verify_session_cookie(cookie_v2) == AuthIdentity(
        token_id="dashboard-session",
        label="dashboard",
        method="session",
    )

    auth_file = tmp_path / "auth.json"
    assert auth_file.is_file()
    raw = json.loads(auth_file.read_text(encoding="utf-8"))
    assert raw["password_hash"].startswith("scrypt$")
    assert "initial-strong-pass" not in auth_file.read_text(encoding="utf-8")
    assert "rotated-strong-pass" not in auth_file.read_text(encoding="utf-8")
    if os.name != "nt":
        assert (auth_file.stat().st_mode & 0o777) == 0o600


def test_auth_store_token_lifecycle_and_no_secret_leak(tmp_path: Path) -> None:
    store = AuthStore(tmp_path)

    for bad_label in ("", "   ", "x" * 65):
        with pytest.raises(ValueError):
            store.issue_token(bad_label)

    meta, plaintext = store.issue_token("  macbook-pro  ")
    assert plaintext.startswith("kmcp_")
    assert set(meta.keys()) == {"id", "label", "created_at", "last_used_at", "revoked_at"}
    assert meta["label"] == "macbook-pro"
    assert meta["last_used_at"] is None
    assert meta["revoked_at"] is None

    disk_text = (tmp_path / "auth.json").read_text(encoding="utf-8")
    assert plaintext not in disk_text
    assert hash_token(plaintext) in disk_text

    listed = store.list_tokens()
    assert len(listed) == 1
    assert listed[0] == meta
    assert "token_hash" not in listed[0]

    assert store.is_configured() is True
    assert store.summary()["active_token_count"] == 1

    identity = store.authenticate_bearer(plaintext)
    assert identity == AuthIdentity(token_id=meta["id"], label="macbook-pro", method="bearer")

    after_auth = store.list_tokens()
    assert after_auth[0]["last_used_at"] is not None

    assert store.revoke_token(meta["id"]) is True
    assert store.revoke_token(meta["id"]) is False
    assert store.revoke_token("non-existent") is False
    assert store.authenticate_bearer(plaintext) is None
    assert store.summary()["active_token_count"] == 0
    assert store.is_configured() is False
    assert store.list_tokens()[0]["revoked_at"] is not None


def test_auth_store_static_token_takes_precedence_over_issued_tokens(tmp_path: Path) -> None:
    store = AuthStore(tmp_path, static_token="kmcp_shared_static")
    _, issued = store.issue_token("device")

    assert store.authenticate_bearer("kmcp_shared_static") == AuthIdentity(
        token_id="static-env",
        label="static-env",
        method="bearer",
    )
    assert store.authenticate_bearer(issued).label == "device"


def test_auth_store_last_used_at_throttled_to_60s(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = AuthStore(tmp_path)
    meta, plaintext = store.issue_token("throttled-client")

    auth_file = tmp_path / "auth.json"
    t0 = datetime(2026, 12, 17, 10, 0, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(seconds=30)
    t2 = t0 + timedelta(seconds=61)

    current_dt = t0

    class _FakeDateTime(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return current_dt if tz is not None else current_dt.replace(tzinfo=None)

    import knowledge_mcp.auth as auth_mod

    monkeypatch.setattr(auth_mod, "datetime", _FakeDateTime)

    assert store.authenticate_bearer(plaintext) == AuthIdentity(meta["id"], "throttled-client", "bearer")
    first_ts = store.list_tokens()[0]["last_used_at"]
    assert first_ts == t0.isoformat(timespec="seconds")

    # Within 60s: should NOT rewrite file or change timestamp
    current_dt = t1
    calls: list[Path] = []
    orig_replace = os.replace

    def spy_replace(src, dst):
        calls.append(Path(dst))
        return orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    assert store.authenticate_bearer(plaintext) == AuthIdentity(meta["id"], "throttled-client", "bearer")
    assert calls == []
    assert store.list_tokens()[0]["last_used_at"] == first_ts

    # Past 60s: SHOULD update timestamp
    current_dt = t2
    assert store.authenticate_bearer(plaintext) == AuthIdentity(meta["id"], "throttled-client", "bearer")
    assert calls == [auth_file]
    assert store.list_tokens()[0]["last_used_at"] == t2.isoformat(timespec="seconds")


def test_session_cookie_validation_and_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = AuthStore(tmp_path)
    store.set_password("strong-pass-123")

    now = 1_700_000_000.0
    monkeypatch.setattr("knowledge_mcp.auth.time.time", lambda: now)

    cookie = store.create_session_cookie(ttl_seconds=60)
    parts = cookie.split(".")
    assert len(parts) == 3
    assert parts[0] == "1700000060"
    assert store.verify_session_cookie(cookie) == AuthIdentity(
        token_id="dashboard-session",
        label="dashboard",
        method="session",
    )

    # Tampering checks
    exp_s, nonce, sig = parts
    assert store.verify_session_cookie(f"{int(exp_s) + 1}.{nonce}.{sig}") is None
    assert store.verify_session_cookie(f"{exp_s}.tampered.{sig}") is None
    flipped = ("0" if sig[0] != "0" else "1") + sig[1:]
    assert store.verify_session_cookie(f"{exp_s}.{nonce}.{flipped}") is None
    for bad in ("", "abc", "a.b", "notanint.nonce.sig", "1.2.3.4", ".nonce.sig"):
        assert store.verify_session_cookie(bad) is None

    # Expiry check
    now = 1_700_000_060.0
    assert store.verify_session_cookie(cookie) is not None
    now = 1_700_000_061.0
    assert store.verify_session_cookie(cookie) is None


def test_login_rate_limiter() -> None:
    now = 100.0
    limiter = LoginRateLimiter(max_failures=3, window_seconds=60.0, lockout_seconds=30.0, clock=lambda: now)

    assert limiter.check("10.0.0.1") == 0.0
    limiter.record_failure("10.0.0.1")
    assert limiter.check("10.0.0.1") == 0.0
    limiter.record_failure("10.0.0.1")
    assert limiter.check("10.0.0.1") == 0.0

    # 3rd failure locks out for 30s
    limiter.record_failure("10.0.0.1")
    retry_after = limiter.check("10.0.0.1")
    assert retry_after == pytest.approx(30.0)
    # Other IP unaffected
    assert limiter.check("10.0.0.2") == 0.0

    now = 115.0
    assert limiter.check("10.0.0.1") == pytest.approx(15.0)

    now = 130.0
    assert limiter.check("10.0.0.1") == 0.0

    # Window sliding: old failures outside window expire
    limiter.record_failure("10.0.0.3")
    limiter.record_failure("10.0.0.3")
    now = 200.0  # > 60s later
    limiter.record_failure("10.0.0.3")
    assert limiter.check("10.0.0.3") == 0.0

    # Success clears failures and lockout
    limiter.record_failure("10.0.0.4")
    limiter.record_failure("10.0.0.4")
    limiter.record_failure("10.0.0.4")
    assert limiter.check("10.0.0.4") > 0.0
    limiter.record_success("10.0.0.4")
    assert limiter.check("10.0.0.4") == 0.0


def test_client_auth_store_normalization_precedence_and_removal(tmp_path: Path) -> None:
    store = ClientAuthStore(tmp_path)

    assert store.get_token("http://100.64.0.10:28765") is None
    assert store.get_token("http://100.64.0.10:28765", env_token="kmcp_from_env") == "kmcp_from_env"
    assert store.remove_token("http://100.64.0.10:28765") is False

    store.save_token(
        "http://100.64.0.10:28765/mcp/",
        token="kmcp_saved_1",
        token_id="tok-1",
        label="work-laptop",
    )

    for equivalent_url in (
        "http://100.64.0.10:28765",
        "http://100.64.0.10:28765/",
        "http://100.64.0.10:28765/mcp",
        "http://100.64.0.10:28765/mcp/",
    ):
        assert store.get_token(equivalent_url) == "kmcp_saved_1"
        assert store.get_token(equivalent_url, env_token="") == "kmcp_saved_1"
        assert store.get_token(equivalent_url, env_token="kmcp_override") == "kmcp_override"

    client_file = tmp_path / "client-auth.json"
    raw = json.loads(client_file.read_text(encoding="utf-8"))
    assert list(raw["servers"].keys()) == ["http://100.64.0.10:28765"]
    if os.name != "nt":
        assert (client_file.stat().st_mode & 0o777) == 0o600

    assert store.remove_token("http://100.64.0.10:28765/mcp") is True
    assert store.remove_token("http://100.64.0.10:28765") is False
    assert store.get_token("http://100.64.0.10:28765") is None

    with pytest.raises(ValueError):
        store.save_token("http://100.64.0.10:28765", token="", token_id="t", label="l")
    with pytest.raises(ValueError):
        store.save_token("   ", token="kmcp_abc", token_id="t", label="l")

    # Distinct servers remain isolated and overwriting updates cleanly
    store.save_token("http://host-a:28765", token="kmcp_a1", token_id="a1", label="a")
    store.save_token("http://host-b:28765", token="kmcp_b1", token_id="b1", label="b")
    store.save_token("http://host-a:28765/mcp", token="kmcp_a2", token_id="a2", label="a")
    assert store.get_token("http://host-a:28765/") == "kmcp_a2"
    assert store.get_token("http://host-b:28765") == "kmcp_b1"


def test_posix_chmod_0600_called_on_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import types
    import knowledge_mcp.auth as auth_mod

    chmod_calls: list[tuple[Path, int]] = []
    fake_os = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if not k.startswith("__")})
    fake_os.name = "posix"
    fake_os.chmod = lambda p, mode: chmod_calls.append((Path(p), mode))
    monkeypatch.setattr(auth_mod, "os", fake_os)

    store = AuthStore(tmp_path)
    store.issue_token("posix-check")

    assert any(path == tmp_path / "auth.json" and mode == 0o600 for path, mode in chmod_calls)


def test_session_cookie_without_password_ensures_secret(tmp_path: Path) -> None:
    store = AuthStore(tmp_path)
    cookie = store.create_session_cookie(ttl_seconds=60)
    assert store.has_password() is False
    assert store.is_configured() is False
    assert store.verify_session_cookie(cookie) == AuthIdentity(
        token_id="dashboard-session",
        label="dashboard",
        method="session",
    )
