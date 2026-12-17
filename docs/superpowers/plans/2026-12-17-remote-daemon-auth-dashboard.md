# 원격 데몬 접속 · Bearer 토큰 인증 · 경량 대시보드 · 옵트인 로깅 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 집(Tailscale NIC)과 회사(사내 LAN)에서 단일 바이너리로 메인 PC의 Knowledge Daemon(`:28765`)을 안전하게 공유할 수 있도록 바인딩·Host 보호·메인/서브 PC 역할 분리·부팅 바인딩 재시도·`scrypt` 1회 로그인 기반 기기별 Bearer 토큰 인증·내장 경량 대시보드(`/dashboard`)·영속 옵트인 쿼리/스택 트레이스 로깅을 구현한다.

**Architecture:** stdlib 전용 경량 모듈 3개(`auth.py`, `runtime_settings.py`, `optin_logging.py`)를 신설해 인증/기기별 토큰/세션 쿠키/속도제한, 영속 런타임 토글(`.knowledge/runtime-settings.json`), 옵트인 로테이션 로그(`.knowledge/query.jsonl`, `.knowledge/error-trace.log`)를 분리한다. `config.py`가 `--env-file` 및 `main|sub` 역할·네트워크 설정을 단일 소스로 제공하고, `daemon.py`/`server.py`/`http_api.py`/`dashboard.py`가 바인딩 재시도·Fail-Closed 인증 미들웨어·내장 HTML 관리 대시보드·로그 훅을 결합하며, `daemon_client.py`/`proxy.py`/`cli.py`/`service.py`가 서브 PC 원격 전용(Fail-Fast) 동작과 `auth`/`login`/`logout` CLI를 완성한다.

**Tech Stack:** Python 3.11+ (stdlib: `hashlib.scrypt`, `hmac`, `secrets`, `socket`, `errno`, `contextvars`, `logging.handlers`, `urllib.request`, `getpass`), FastMCP 4, Starlette ASGI, httpx2, pytest.

**Spec:** [docs/superpowers/specs/2026-12-17-remote-daemon-auth-dashboard-design.md](../specs/2026-12-17-remote-daemon-auth-dashboard-design.md)

---

## Global Constraints

- 신규 외부 Python 패키지를 추가하지 않는다(stdlib + 기존 `pyproject.toml` 의존성만 사용).
- `knowledge_mcp.cli`, `knowledge_mcp.daemon`, `knowledge_mcp.daemon_client`, `knowledge_mcp.service`, `knowledge_mcp.qdrant_process`, `knowledge_mcp.config`, `knowledge_mcp.vault_config`, `knowledge_mcp.auth`, `knowledge_mcp.runtime_settings`, `knowledge_mcp.optin_logging` import 시 `torch`, `onnxruntime`, `fastembed`, `sentence_transformers`, `fastmcp`, `mcp`, `pydantic`, `starlette`, `httpx2`가 로드되지 않아야 한다.
- Qdrant(`127.0.0.1:26333`) 로컬 전용 제약(`qdrant_process.py`, `qdrant_store.py`)과 `state.sqlite3` / `daemon.log` 프라이버시 계약은 훼손하지 않는다.
- 코드에 Tailscale 전용 SDK·CLI·하드코딩 의존성을 절대 넣지 않는다.
- `127.0.0.1` 이외 주소로 데몬을 바인딩할 때 인증(비밀번호, 활성 토큰, 또는 `KNOWLEDGE_API_TOKEN`)이 미설정이면 기동을 거부(Fail-Closed)한다.
- 기존 로컬 단일 PC `.env`(신규 환경변수 미설정)로 실행 시 기존 동작 및 기존 테스트 전체와 100% 하위 호환을 유지한다.
- Windows(`windows-latest`)와 Linux(`ubuntu-latest`)에서 모든 테스트가 통과해야 한다.

---

## File Map

| 파일 | 작업 | 책임 |
| :--- | :--- | :--- |
| `src/knowledge_mcp/auth.py` | 신규 | `scrypt` 비밀번호 해시/검증, 기기별 Bearer 토큰 저장소(`.knowledge/auth.json`), HMAC-SHA256 세션 쿠키, IP `LoginRateLimiter`, 클라이언트 토큰 저장소(`.knowledge/client-auth.json`), `current_auth_identity` ContextVar |
| `src/knowledge_mcp/runtime_settings.py` | 신규 | `RuntimeSettings` 및 영속 저장소(`.knowledge/runtime-settings.json`) 원자적 읽기/갱신 |
| `src/knowledge_mcp/optin_logging.py` | 신규 | 비밀값 마스킹(`redact_secrets`), 옵트인 로테이션 `OptInQueryLogger`(`.knowledge/query.jsonl`) & `OptInErrorTraceLogger`(`.knowledge/error-trace.log`) + `tail()` |
| `src/knowledge_mcp/config.py` | 수정 | `--env-file`/`KNOWLEDGE_ENV_FILE`, `node_role`(`main\|sub`), `daemon_bind_host`, `daemon_port`, `remote_daemon_url`, `allowed_hosts`, `api_token`, `bind_retry_*`, 로그 기본값, `sub` 모드 선택적 `vault_root`, 로컬 접속 주소 자동 해석 헬퍼 |
| `src/knowledge_mcp/daemon.py` | 수정 | `wait_for_bind_address()` 부팅 재시도, 비-루프백 Fail-Closed 검사, `_AuthMiddleware` & `build_daemon_middleware()`, `allowed_hosts` 반영, `0.0.0.0` 로컬 프로브 변환, 옵트인 에러 트레이스 훅, 자식 환경변수 전파 |
| `src/knowledge_mcp/server.py` | 수정 | `KnowledgeApplication`에 `query_logger`, `error_logger`, `runtime_settings_store` 연결, `find()`에서 `client_label`/`token_id`/`transport` 쿼리 로그 및 예외 스택 트레이스 기록 |
| `src/knowledge_mcp/http_api.py` | 수정 | `/api/find`에서 `transport="http"` 전달 및 `/api/find`·`/api/sync` 예외 시 `error_logger` 기록 |
| `src/knowledge_mcp/dashboard.py` | 신규 | `/dashboard` 단일 HTML UI + `/api/auth/login`, `/api/auth/logout`, `/api/admin/overview`, `/api/admin/tokens`, `/api/admin/tokens/{id}`, `/api/admin/settings`, `/api/admin/logs` |
| `src/knowledge_mcp/daemon_client.py` | 수정 | URL + Bearer 토큰 전송, `DaemonAuthError`(401, exit code 5), `login_via_daemon()`, `sub` 모드 자동 기동 차단 |
| `src/knowledge_mcp/proxy.py` | 수정 | `Authorization: Bearer` 주입, `remote_mode=True` 시 로컬 데몬 재기동 금지 + 완화 헬스체크 타임아웃 + 원격 오프라인/401 안내 |
| `src/knowledge_mcp/cli.py` | 수정 | 최상위 `--env-file`, `auth set-password`/`auth tokens`/`auth revoke`/`login`/`logout` 서브커맨드, `main`/`sub` 분기 라우팅, `set-password` 시 로컬 메인 클라이언트 토큰 자동 프로비저닝 |
| `src/knowledge_mcp/service.py` | 수정 | OS 서비스 정의(Task Scheduler / systemd / launchd)에 `--env-file` 인자 보존 |
| `.gitignore` | 수정 | `!.env.*.example` 예외 추가 |
| `.env.example` | 수정 | 신규 네트워크/역할/인증/바인딩 재시도/옵트인 로그 환경변수 문서화 |
| `.env.home.example` | 신규 | 집 메인 PC(Tailscale NIC 바인딩) 프로필 템플릿 |
| `.env.company.example` | 신규 | 회사 메인 서버(사내 LAN 전용) 프로필 템플릿 |
| `.env.sub.example` | 신규 | 서브 PC(원격 전용 경량 클라이언트) 프로필 템플릿 |
| `docs/remote-access-and-security.md` | 신규 | 집(Tailscale)·회사(LAN) 운용 가이드, Windows 방화벽 규칙(`New-NetFirewallRule -RemoteAddress 100.64.0.0/10`), 부팅 바인딩 재시도, 인증/대시보드/옵트인 로그 안내 |
| `README.md`, `docs/user-guide-ko.md` | 수정 | 원격 접속·인증·대시보드 기능 및 가이드 링크 추가 |
| `tests/mcp_test_helpers.py` | 수정 | `serve_http(..., middleware=None)` 선택 인자 추가 |
| `tests/test_auth.py` | 신규 | `auth.py` 단위 테스트 |
| `tests/test_runtime_settings_and_logging.py` | 신규 | `runtime_settings.py`, `optin_logging.py` 단위 테스트 |
| `tests/test_dashboard.py` | 신규 | `/api/auth/*`, `/api/admin/*`, `/dashboard`, 인증 미들웨어 실 HTTP 와이어 테스트 |
| `tests/test_config.py`, `tests/test_inference_precision.py`, `tests/test_daemon.py`, `tests/test_http_api.py`, `tests/test_daemon_client.py`, `tests/test_proxy.py`, `tests/test_cli_paths.py`, `tests/test_service.py` | 수정 | 신규 설정·바인딩 재시도·원격 모드·인증·CLI·서비스 테스트 추가 |

---

### Task 1: `src/knowledge_mcp/auth.py` — 비밀번호(`scrypt`) · 기기별 Bearer 토큰 · 세션 쿠키 · 속도 제한 · 클라이언트 토큰 저장소

**Files:**
- Create: `src/knowledge_mcp/auth.py`
- Create: `tests/test_auth.py`

**Interfaces:**
- Consumes: `index_lock` from `knowledge_mcp.state`
- Produces:
  - `SESSION_COOKIE_NAME = "kmcp_session"`
  - `AuthIdentity(token_id: str, label: str, method: Literal["bearer", "session", "none"])` (frozen dataclass)
  - `current_auth_identity: ContextVar[AuthIdentity | None]`
  - `hash_password(password: str) -> str`
  - `verify_password(password: str, encoded: str) -> bool`
  - `generate_token() -> str` (returns `"kmcp_" + secrets.token_urlsafe(32)`)
  - `hash_token(token: str) -> str` (SHA-256 hex)
  - `AuthStore(runtime_dir: Path, *, static_token: str | None = None)`:
    - `is_configured() -> bool`
    - `has_password() -> bool`
    - `summary() -> dict[str, Any]` (`has_password`, `active_token_count`, `static_token_configured`, `configured`)
    - `set_password(password: str) -> None` (rejects `< 8` chars with `ValueError`)
    - `verify_password(password: str) -> bool`
    - `issue_token(label: str) -> tuple[dict[str, Any], str]` (returns public metadata dict + plaintext token)
    - `list_tokens() -> list[dict[str, Any]]` (excludes `token_hash`)
    - `revoke_token(token_id: str) -> bool`
    - `authenticate_bearer(token: str) -> AuthIdentity | None`
    - `create_session_cookie(*, ttl_seconds: int = 604800) -> str`
    - `verify_session_cookie(cookie_value: str) -> AuthIdentity | None`
  - `LoginRateLimiter(max_failures: int = 5, window_seconds: float = 60.0, lockout_seconds: float = 60.0, *, clock: Callable[[], float] = time.monotonic)`:
    - `check(client_ip: str) -> float` (`0.0` if allowed, positive retry-after seconds if locked)
    - `record_failure(client_ip: str) -> None`
    - `record_success(client_ip: str) -> None`
  - `ClientAuthStore(runtime_dir: Path)`:
    - `get_token(daemon_url: str, *, env_token: str | None = None) -> str | None`
    - `save_token(daemon_url: str, *, token: str, token_id: str, label: str) -> None`
    - `remove_token(daemon_url: str) -> bool`

- [ ] **Step 1: `tests/test_auth.py`에 실패 테스트 작성**

```python
import pytest

from knowledge_mcp.auth import (
    AuthStore,
    ClientAuthStore,
    LoginRateLimiter,
    hash_password,
    verify_password,
)


def test_scrypt_password_roundtrip_and_rejection():
    encoded = hash_password("correct-horse-battery")
    assert encoded.startswith("scrypt$")
    assert verify_password("correct-horse-battery", encoded) is True
    assert verify_password("wrong-password", encoded) is False
    assert verify_password("correct-horse-battery", "malformed") is False


def test_auth_store_password_tokens_revoke_and_static_token(tmp_path):
    store = AuthStore(tmp_path)
    assert store.is_configured() is False

    with pytest.raises(ValueError, match="at least 8"):
        store.set_password("short")

    store.set_password("strong-passphrase")
    assert store.is_configured() is True
    assert store.has_password() is True
    assert store.verify_password("strong-passphrase") is True
    assert store.verify_password("bad-passphrase") is False

    meta, token = store.issue_token("home-laptop")
    assert token.startswith("kmcp_")
    assert meta["label"] == "home-laptop"
    assert "token_hash" not in meta

    identity = store.authenticate_bearer(token)
    assert identity is not None
    assert identity.token_id == meta["id"]
    assert identity.label == "home-laptop"
    assert identity.method == "bearer"

    listed = store.list_tokens()
    assert len(listed) == 1
    assert listed[0]["id"] == meta["id"]
    assert "token_hash" not in listed[0]
    assert listed[0]["revoked_at"] is None

    assert store.revoke_token(meta["id"]) is True
    assert store.revoke_token("tok_missing") is False
    assert store.authenticate_bearer(token) is None

    static_store = AuthStore(tmp_path, static_token="env-secret-token")
    static_id = static_store.authenticate_bearer("env-secret-token")
    assert static_id is not None
    assert static_id.token_id == "static-env"


def test_session_cookie_sign_verify_and_expiry(tmp_path):
    store = AuthStore(tmp_path)
    store.set_password("strong-passphrase")
    cookie = store.create_session_cookie(ttl_seconds=60)
    identity = store.verify_session_cookie(cookie)
    assert identity is not None
    assert identity.method == "session"

    assert store.verify_session_cookie(cookie + "tampered") is None
    expired = store.create_session_cookie(ttl_seconds=-1)
    assert store.verify_session_cookie(expired) is None


def test_login_rate_limiter_locks_and_resets():
    now = [100.0]
    limiter = LoginRateLimiter(max_failures=3, window_seconds=60.0, lockout_seconds=30.0, clock=lambda: now[0])

    assert limiter.check("100.64.0.2") == 0.0
    limiter.record_failure("100.64.0.2")
    limiter.record_failure("100.64.0.2")
    assert limiter.check("100.64.0.2") == 0.0
    limiter.record_failure("100.64.0.2")
    assert limiter.check("100.64.0.2") == pytest.approx(30.0)
    assert limiter.check("100.64.0.3") == 0.0

    now[0] += 31.0
    assert limiter.check("100.64.0.2") == 0.0
    limiter.record_failure("100.64.0.2")
    limiter.record_success("100.64.0.2")
    assert limiter.check("100.64.0.2") == 0.0


def test_client_auth_store_precedence_and_removal(tmp_path):
    store = ClientAuthStore(tmp_path)
    assert store.get_token("http://100.64.0.10:28765") is None
    store.save_token("http://100.64.0.10:28765/", token="kmcp_abc", token_id="tok_1", label="laptop")
    assert store.get_token("http://100.64.0.10:28765") == "kmcp_abc"
    assert store.get_token("http://100.64.0.10:28765/mcp") == "kmcp_abc"
    assert store.get_token("http://100.64.0.10:28765", env_token="override") == "override"
    assert store.remove_token("http://100.64.0.10:28765") is True
    assert store.get_token("http://100.64.0.10:28765") is None
```

- [ ] **Step 2: 테스트 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_auth.py -v`  
Expected: FAIL (`ModuleNotFoundError: No module named 'knowledge_mcp.auth'`)

- [ ] **Step 3: `src/knowledge_mcp/auth.py` 구현**
  - stdlib 전용(`base64`, `contextvars`, `dataclasses`, `datetime`, `hashlib`, `hmac`, `json`, `os`, `pathlib`, `secrets`, `threading`, `time`, `typing`, `urllib.parse`).
  - `hash_password`: `n=16384, r=8, p=1, dklen=32`, 16바이트 랜덤 솔트, `scrypt$16384$8$1$<salt_b64>$<dk_b64>`.
  - `AuthStore`: `index_lock(self.runtime_dir, lock_name="auth.lock")`로 `.knowledge/auth.json` 원자적 쓰기(`tmp` → `os.replace`, POSIX `chmod 0o600`). `authenticate_bearer`의 `last_used_at` 갱신은 60초 간격으로 스로틀링해 I/O 부하를 최소화.
  - `ClientAuthStore`: URL 정규화(`scheme://netloc`, `/mcp` 및 끝 `/` 제거) 후 `.knowledge/client-auth.json` 원자적 저장.

- [ ] **Step 4: 테스트 통과 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_auth.py -v`  
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/auth.py tests/test_auth.py
git commit -m "feat(auth): add scrypt password, per-client bearer tokens, session cookies, and rate limiter"
```

---

### Task 2: `src/knowledge_mcp/runtime_settings.py` & `src/knowledge_mcp/optin_logging.py` — 영속 런타임 설정 및 옵트인 쿼리/에러 로깅

**Files:**
- Create: `src/knowledge_mcp/runtime_settings.py`
- Create: `src/knowledge_mcp/optin_logging.py`
- Create: `tests/test_runtime_settings_and_logging.py`

**Interfaces:**
- Consumes: `index_lock` from `knowledge_mcp.state`
- Produces:
  - `RuntimeSettings(query_log_enabled: bool = False, error_trace_log_enabled: bool = False)` (frozen dataclass with `.to_dict() -> dict[str, bool]`)
  - `RuntimeSettingsStore(runtime_dir: Path, *, defaults: RuntimeSettings | None = None)`:
    - `get() -> RuntimeSettings`
    - `update(**changes: Any) -> RuntimeSettings` (rejects unknown keys or non-`bool` values with `ValueError`; persists atomically to `.knowledge/runtime-settings.json`)
  - `redact_secrets(text: str) -> str`
  - `OptInQueryLogger(runtime_dir: Path, settings_store: RuntimeSettingsStore, *, max_bytes: int = 5_242_880, backup_count: int = 3)`:
    - `log_query(*, client_label: str, token_id: str, transport: str, query: str, filters: dict[str, Any], limit: int, rerank_requested: bool, rerank_applied: bool, result_count: int, elapsed_ms: float, error_code: str | None = None) -> None`
    - `tail(limit: int = 100) -> list[dict[str, Any]]`
    - `close() -> None`
  - `OptInErrorTraceLogger(runtime_dir: Path, settings_store: RuntimeSettingsStore, *, max_bytes: int = 2_097_152, backup_count: int = 3)`:
    - `log_exception(operation: str, *, exc: BaseException | None = None, client_label: str | None = None, path: str | None = None) -> None`
    - `tail(limit: int = 100) -> list[str]`
    - `close() -> None`

- [ ] **Step 1: `tests/test_runtime_settings_and_logging.py`에 실패 테스트 작성**

```python
import json
import pytest

from knowledge_mcp.optin_logging import OptInErrorTraceLogger, OptInQueryLogger, redact_secrets
from knowledge_mcp.runtime_settings import RuntimeSettings, RuntimeSettingsStore


def test_runtime_settings_defaults_persistence_and_validation(tmp_path):
    store = RuntimeSettingsStore(
        tmp_path,
        defaults=RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=False),
    )
    assert store.get() == RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=False)

    updated = store.update(query_log_enabled=True)
    assert updated.query_log_enabled is True
    assert updated.error_trace_log_enabled is False

    reloaded = RuntimeSettingsStore(
        tmp_path,
        defaults=RuntimeSettings(query_log_enabled=False, error_trace_log_enabled=False),
    )
    assert reloaded.get() == RuntimeSettings(query_log_enabled=True, error_trace_log_enabled=False)

    with pytest.raises(ValueError, match="Unknown runtime setting"):
        store.update(unknown_flag=True)
    with pytest.raises(ValueError, match="must be a boolean"):
        store.update(query_log_enabled="yes")


def test_optin_query_logger_respects_toggle_and_redacts(tmp_path):
    store = RuntimeSettingsStore(tmp_path)
    qlog = OptInQueryLogger(tmp_path, store, max_bytes=1024 * 64, backup_count=2)
    try:
        qlog.log_query(
            client_label="laptop",
            token_id="tok_1",
            transport="http",
            query="hidden when off",
            filters={},
            limit=8,
            rerank_requested=True,
            rerank_applied=True,
            result_count=1,
            elapsed_ms=12.5,
        )
        assert not (tmp_path / "query.jsonl").exists()
        assert qlog.tail(10) == []

        store.update(query_log_enabled=True)
        qlog.log_query(
            client_label="laptop",
            token_id="tok_1",
            transport="mcp",
            query="CUDA 최적화 Bearer kmcp_secret123",
            filters={"document_type": ["experience"]},
            limit=5,
            rerank_requested=True,
            rerank_applied=True,
            result_count=3,
            elapsed_ms=42.1,
        )
        entries = qlog.tail(10)
        assert len(entries) == 1
        assert entries[0]["client_label"] == "laptop"
        assert entries[0]["transport"] == "mcp"
        assert "kmcp_secret123" not in json.dumps(entries[0])
    finally:
        qlog.close()


def test_optin_error_trace_logger_respects_toggle_and_redacts_secrets(tmp_path):
    assert "kmcp_secret" not in redact_secrets("Authorization: Bearer kmcp_secret_abc")
    assert "my-pass" not in redact_secrets('{"password": "my-pass"}')

    store = RuntimeSettingsStore(tmp_path)
    elog = OptInErrorTraceLogger(tmp_path, store, max_bytes=1024 * 64, backup_count=2)
    try:
        try:
            raise RuntimeError("boom with Bearer kmcp_topsecret99")
        except RuntimeError as exc:
            elog.log_exception("api_find", exc=exc, client_label="laptop", path="/api/find")
        assert not (tmp_path / "error-trace.log").exists()

        store.update(error_trace_log_enabled=True)
        try:
            raise RuntimeError("boom with Bearer kmcp_topsecret99")
        except RuntimeError as exc:
            elog.log_exception("api_find", exc=exc, client_label="laptop", path="/api/find")

        lines = elog.tail(50)
        joined = "\n".join(lines)
        assert "RuntimeError" in joined
        assert "api_find" in joined
        assert "kmcp_topsecret99" not in joined
    finally:
        elog.close()
```

- [ ] **Step 2: 테스트 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_runtime_settings_and_logging.py -v`  
Expected: FAIL (`ModuleNotFoundError`)

- [ ] **Step 3: `src/knowledge_mcp/runtime_settings.py` 및 `src/knowledge_mcp/optin_logging.py` 구현**
  - `RuntimeSettingsStore`: `.knowledge/runtime-settings.json` 원자적 저장(`tmp` → `os.replace`) + `threading.Lock` 보호.
  - `OptInQueryLogger` / `OptInErrorTraceLogger`: 첫 기록 시 지연 생성(OFF 상태면 파일 자체를 만들지 않음) + `RotatingFileHandler` + `redact_secrets()` 정규식(`Bearer \S+`, `kmcp_[A-Za-z0-9_-]+`, `Authorization:\s*[^\r\n]+`, `"password"\s*:\s*"[^"]*"`).

- [ ] **Step 4: 테스트 통과 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_runtime_settings_and_logging.py -v`  
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/runtime_settings.py src/knowledge_mcp/optin_logging.py tests/test_runtime_settings_and_logging.py
git commit -m "feat(logging): add persistent runtime settings store and opt-in query/error-trace rotating loggers"
```

---

### Task 3: `src/knowledge_mcp/config.py` — `--env-file`, `main|sub` 역할, 네트워크·바인딩·호스트 설정 리팩터링

**Files:**
- Modify: `src/knowledge_mcp/config.py`
- Modify: `tests/test_config.py`
- Modify: `tests/test_inference_precision.py`
- Modify: `tests/test_cli_paths.py`

**Interfaces:**
- Consumes: `VaultConfig`, `load_vault_config` from `knowledge_mcp.vault_config`
- Produces:
  - `is_loopback_host(host: str) -> bool`
  - `is_wildcard_host(host: str) -> bool`
  - `resolve_local_connect_host(bind_host: str) -> str`
  - `normalize_daemon_base_url(url: str) -> str`
  - `parse_allowed_hosts(raw: str | None) -> tuple[str, ...]`
  - `_load_env_file(project_dir: Path | None = None, *, env_file: Path | str | None = None, override: bool = False) -> Path | None`
  - `Settings` appended keyword-only/optional tail fields (preserving all 6 positional args & earlier optional fields):
    - `node_role: str = "main"` (`"main" | "sub"`)
    - `daemon_bind_host: str = DEFAULT_DAEMON_HOST`
    - `daemon_port: int = DEFAULT_DAEMON_PORT`
    - `remote_daemon_url: str | None = None`
    - `allowed_hosts: tuple[str, ...] = ()`
    - `api_token: str | None = None`
    - `bind_retry_seconds: float = 60.0`
    - `bind_retry_interval: float = 2.0`
    - `query_log_enabled: bool = False`
    - `error_trace_log_enabled: bool = False`
    - `env_file: Path | None = None`
  - `Settings` properties: `is_remote_mode -> bool`, `effective_daemon_base_url -> str`, `effective_mcp_url -> str`, `effective_allowed_hosts -> list[str]`
  - `Settings.from_env(client_name: str, *, load_vault_config: bool = True, env_file: Path | str | None = None) -> Settings`

- [ ] **Step 1: `tests/test_config.py`, `tests/test_inference_precision.py`, `tests/test_cli_paths.py`에 실패 테스트 추가/갱신**

```python
# tests/test_config.py 에 추가할 핵심 테스트
def test_sub_role_requires_remote_url_and_allows_missing_vault_root(tmp_path, monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))
    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "sub")
    monkeypatch.setenv("KNOWLEDGE_REMOTE_DAEMON_URL", "http://100.64.0.10:28765/")

    settings = Settings.from_env("codex")
    assert settings.is_remote_mode is True
    assert settings.vault_root is None
    assert settings.effective_daemon_base_url == "http://100.64.0.10:28765"
    assert settings.effective_mcp_url == "http://100.64.0.10:28765/mcp"


def test_sub_role_missing_remote_url_fails_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_REMOTE_DAEMON_URL", raising=False)
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))
    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "sub")

    with pytest.raises(ValueError, match="KNOWLEDGE_REMOTE_DAEMON_URL"):
        Settings.from_env("codex")


def test_bind_host_local_probe_and_allowed_hosts_resolution(tmp_path):
    from knowledge_mcp.config import resolve_local_connect_host
    assert resolve_local_connect_host("0.0.0.0") == "127.0.0.1"
    assert resolve_local_connect_host("100.64.0.10") == "100.64.0.10"

    base = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    tailscale = replace(base, daemon_bind_host="100.64.0.10", allowed_hosts=("main-pc.ts.net",))
    assert tailscale.effective_daemon_base_url == "http://100.64.0.10:28765"
    assert "100.64.0.10" in tailscale.effective_allowed_hosts
    assert "main-pc.ts.net" in tailscale.effective_allowed_hosts


def test_explicit_env_file_loading_and_missing_fail_fast(tmp_path, monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_NODE_ROLE", raising=False)
    monkeypatch.delenv("KNOWLEDGE_REMOTE_DAEMON_URL", raising=False)
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    env_file = tmp_path / "home-sub.env"
    env_file.write_text(
        f'KNOWLEDGE_PROJECT_ROOT="{tmp_path / "project"}"\n'
        'KNOWLEDGE_NODE_ROLE=sub\n'
        'KNOWLEDGE_REMOTE_DAEMON_URL="http://100.64.0.10:28765"\n',
        encoding="utf-8",
    )
    settings = Settings.from_env("codex", env_file=env_file)
    assert settings.env_file == env_file.resolve()
    assert settings.remote_daemon_url == "http://100.64.0.10:28765"

    with pytest.raises(ValueError, match="env file not found"):
        Settings.from_env("codex", env_file=tmp_path / "missing.env")
```
  - `tests/test_inference_precision.py`: `field_names[-1] == "vault_config"` 단언을 새 마지막 필드 `"env_file"`(또는 상대 순서 검증)로 갱신.
  - `tests/test_cli_paths.py`: 경량 import 격리 테스트에 `knowledge_mcp.auth`, `knowledge_mcp.runtime_settings`, `knowledge_mcp.optin_logging` 추가.

- [ ] **Step 2: 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_config.py tests/test_inference_precision.py tests/test_cli_paths.py -v`  
Expected: FAIL

- [ ] **Step 3: `src/knowledge_mcp/config.py` 구현**
  - `node_role` 검증(`"main"` | `"sub"`), `sub` 모드 시 `vault_root: Path | None` 허용 및 `remote_daemon_url` 필수 검증(`http`/`https` + hostname 필수).
  - `daemon_bind_host`: `KNOWLEDGE_DAEMON_BIND_HOST` 우선, 없으면 `KNOWLEDGE_DAEMON_HOST` 하위 호환, 기본 `127.0.0.1`.
  - `daemon_port`: `1..65535` 정수 검증.
  - `bind_retry_seconds >= 0`, `bind_retry_interval > 0` 검증.
  - `_parse_bool_env()`로 `KNOWLEDGE_QUERY_LOG_ENABLED`, `KNOWLEDGE_ERROR_TRACE_LOG_ENABLED` 파싱(`true/false/1/0/yes/no`, 잘못된 값 시 `ValueError`).
  - `_load_env_file`: 명시적 `env_file` 또는 `KNOWLEDGE_ENV_FILE`이 있으면 존재 확인 후 로드(`override=True` when explicit CLI `env_file` passed so it wins over stale shell defaults only when requested; wait — preserve explicit env overrides vs file defaults consistently: if `env_file` passed explicitly, fail fast if missing, load with `override=False` or track loaded file cleanly).

- [ ] **Step 4: 테스트 통과 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_config.py tests/test_inference_precision.py tests/test_cli_paths.py -v`  
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/config.py tests/test_config.py tests/test_inference_precision.py tests/test_cli_paths.py
git commit -m "feat(config): add main/sub node roles, bind host, allowed_hosts, env-file profiles, and log flags"
```

---

### Task 4: `daemon.py` · `server.py` · `http_api.py` — 바인딩 재시도, Fail-Closed 인증 미들웨어, `allowed_hosts`, 옵트인 로깅 통합

**Files:**
- Modify: `src/knowledge_mcp/daemon.py`
- Modify: `src/knowledge_mcp/server.py`
- Modify: `src/knowledge_mcp/http_api.py`
- Modify: `tests/mcp_test_helpers.py`
- Modify: `tests/test_daemon.py`
- Modify: `tests/test_http_api.py`

**Interfaces:**
- Consumes: `AuthStore`, `AuthIdentity`, `SESSION_COOKIE_NAME`, `current_auth_identity`, `LoginRateLimiter` (`auth.py`); `RuntimeSettings`, `RuntimeSettingsStore` (`runtime_settings.py`); `OptInQueryLogger`, `OptInErrorTraceLogger` (`optin_logging.py`); `is_loopback_host`, `is_wildcard_host`, `resolve_local_connect_host` (`config.py`)
- Produces:
  - `daemon.wait_for_bind_address(host: str, port: int, *, retry_seconds: float = 60.0, retry_interval: float = 2.0, sleep=time.sleep, clock=time.monotonic) -> None`
  - `daemon.ensure_bind_auth_policy(host: str, auth_store: AuthStore) -> None` (raises `RuntimeError` if `not is_loopback_host(host)` and `not auth_store.is_configured()`)
  - `daemon._AuthMiddleware` (pure ASGI middleware validating Bearer token or `kmcp_session` cookie on all routes except `/health`, `/dashboard`, `/api/auth/login`, `/api/auth/logout`; sets `current_auth_identity`)
  - `daemon.build_daemon_middleware(application) -> list[Middleware]`
  - `KnowledgeApplication.auth_store`, `runtime_settings_store`, `query_logger`, `error_logger`, `login_rate_limiter`
  - `KnowledgeApplication.find(..., transport: str = "mcp")`

- [ ] **Step 1: `tests/mcp_test_helpers.py`, `tests/test_daemon.py`, `tests/test_http_api.py`에 실패 테스트 작성**
  - `mcp_test_helpers.py`: `serve_http(mcp, requests=None, *, json_response=False, middleware=None, allowed_hosts=None)` 확장.
  - `tests/test_daemon.py`:
    - `test_wait_for_bind_address_retries_eaddrnotavail_then_succeeds` (errno `EADDRNOTAVAIL` / `10049` 2회 실패 후 3회째 성공)
    - `test_wait_for_bind_address_fails_fast_on_eaddrinuse` (`EADDRINUSE` / `10048`은 재시도 없이 즉시 예외)
    - `test_wait_for_bind_address_skips_loopback_and_wildcard`
    - `test_non_loopback_bind_refused_without_auth` (`ensure_bind_auth_policy("0.0.0.0", empty_store)` → `RuntimeError`, 토큰/비밀번호 설정 후 통과)
    - `test_is_daemon_running_maps_wildcard_to_loopback` (`is_daemon_running(host="0.0.0.0", port=28765)` → `http://127.0.0.1:28765/health` 프로브)
    - `test_run_daemon_passes_configured_allowed_hosts_and_auth_middleware`
  - `tests/test_http_api.py`:
    - `test_auth_middleware_blocks_unauthenticated_and_allows_bearer_with_query_log`:
      - 비밀번호/토큰 설정 상태에서 `/health`는 200 (`{"status": ...}`, `"pid"` 미포함)
      - `/api/status`, `/api/find`, `/mcp`는 토큰 없이 401 (`code == "unauthorized"`, `WWW-Authenticate: Bearer`)
      - 유효한 기기 토큰(`Authorization: Bearer ...`)으로 `/api/find` 성공 + 옵트인 쿼리 로그 켜면 `.knowledge/query.jsonl`에 `client_label`, `transport == "http"`, `query` 기록
      - 예외 발생 시 `error_trace_log_enabled=True`이면 `.knowledge/error-trace.log`에 스택 트레이스 기록, `state.sqlite3`와 `daemon.log`는 여전히 원문 미노출 확인

- [ ] **Step 2: 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_daemon.py tests/test_http_api.py -v`  
Expected: FAIL

- [ ] **Step 3: `daemon.py`, `server.py`, `http_api.py` 구현**
  - `daemon.py`:
    - `_EVENT_CODES`에 `"daemon_bind_waiting"` 추가.
    - `wait_for_bind_address()`: `socket.AF_INET6` vs `AF_INET` 자동 판별, `EADDRNOTAVAIL`/`10049` 재시도, `EADDRINUSE`/`10048` 즉시 재발생.
    - `is_daemon_running()` / `start_daemon_process()` / `stop_daemon_process()`: `probe_host = resolve_local_connect_host(host)` 사용.
    - `_AuthMiddleware`:
      - 비인증 허용 경로: `{"/health", "/dashboard", "/api/auth/login", "/api/auth/logout"}`
      - 인증 미설정(루프백 전용) 시 `AuthIdentity("local", "local", "none")`으로 통과.
      - 인증 설정 시 `Authorization: Bearer <token>` → `auth_store.authenticate_bearer()`, 없으면 `Cookie` 헤더의 `kmcp_session` → `auth_store.verify_session_cookie()`. 둘 다 실패 시 401 JSON 응답.
      - `current_auth_identity.set(identity)` / `finally: current_auth_identity.reset(token)`.
    - `_run_daemon()`: `ensure_bind_auth_policy(host, application.auth_store)` → `wait_for_bind_address(...)` → `allowed_hosts = settings.effective_allowed_hosts` (`"*"` 포함 시 `host_origin_protection=False`, 아니면 `True` + `allowed_hosts`).
    - `lifespan` 종료 시 `query_logger.close()` / `error_logger.close()`.
    - `_start_daemon_locked()`: `KNOWLEDGE_ENV_FILE`, `KNOWLEDGE_DAEMON_BIND_HOST`, `KNOWLEDGE_DAEMON_PORT`, `KNOWLEDGE_ALLOWED_HOSTS`, `KNOWLEDGE_API_TOKEN`, `KNOWLEDGE_BIND_RETRY_SECONDS`, `KNOWLEDGE_BIND_RETRY_INTERVAL`, `KNOWLEDGE_QUERY_LOG_ENABLED`, `KNOWLEDGE_ERROR_TRACE_LOG_ENABLED` 환경변수 전파.
  - `server.py`:
    - `KnowledgeApplication.find(..., transport: str = "mcp")`: 성공/실패 모두 `query_logger.log_query(...)` 호출(OFF면 no-op), 예외 시 `error_logger.log_exception("find", exc=exc, ...)`.
  - `http_api.py`:
    - `api_find`: `transport="http"` 전달, 예외 시 `error_logger.log_exception("api_find", ...)` 기록.
    - `api_sync`: 예외 시 `error_logger.log_exception("api_sync", ...)` 기록.

- [ ] **Step 4: 테스트 통과 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_daemon.py tests/test_http_api.py tests/test_server.py tests/test_mcp_wire.py -v`  
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/daemon.py src/knowledge_mcp/server.py src/knowledge_mcp/http_api.py tests/mcp_test_helpers.py tests/test_daemon.py tests/test_http_api.py
git commit -m "feat(daemon): add bind retry, fail-closed auth middleware, allowed_hosts, and opt-in logging hooks"
```

---

### Task 5: `src/knowledge_mcp/dashboard.py` — 내장 경량 웹 대시보드(`/dashboard`) 및 인증·관리 API

**Files:**
- Create: `src/knowledge_mcp/dashboard.py`
- Modify: `src/knowledge_mcp/daemon.py` (register dashboard routes in `create_daemon_application`)
- Create: `tests/test_dashboard.py`

**Interfaces:**
- Consumes: `AuthStore`, `LoginRateLimiter`, `SESSION_COOKIE_NAME` (`auth.py`); `RuntimeSettingsStore` (`runtime_settings.py`); `OptInQueryLogger`, `OptInErrorTraceLogger` (`optin_logging.py`)
- Produces:
  - `register_dashboard_and_auth_routes(application: Any, runtime: Any) -> None`
  - HTTP routes:
    - `GET /dashboard` → `HTMLResponse` (단일 내장 HTML+CSS+JS, 외부 CDN 없음)
    - `POST /api/auth/login` → `{"mode": "token"|"session", "password": str, "label"?: str}`
    - `POST /api/auth/logout` → clears `kmcp_session` cookie
    - `GET /api/admin/overview` → `status` + `node_role`, `bind_host`, `daemon_port`, `allowed_hosts`, `runtime_settings`, `auth`
    - `GET /api/admin/tokens` → `{"tokens": [...]}`
    - `DELETE /api/admin/tokens/{token_id}` → `{"revoked": true, "id": token_id}` (or 404)
    - `GET /api/admin/settings` & `PATCH /api/admin/settings` → `{"query_log_enabled": bool, "error_trace_log_enabled": bool}`
    - `GET /api/admin/logs?kind=query|error&tail=100` → `{"kind": ..., "entries": [...]}`

- [ ] **Step 1: `tests/test_dashboard.py`에 실패 와이어 테스트 작성**

```python
import anyio
import httpx2
import pytest

from knowledge_mcp import cli, daemon
from knowledge_mcp.config import Settings
from knowledge_mcp.indexer import IndexRunSummary
from knowledge_mcp.state import OperationLog
from mcp_test_helpers import serve_http
from test_server import FakeStore


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_dashboard_auth_flow_tokens_settings_and_logs(tmp_path, monkeypatch):
    settings = Settings(
        tmp_path / "vault",
        tmp_path / "runtime",
        Settings.DEFAULT_QDRANT_URL,
        "dashboard_test",
        Settings.DEFAULT_DENSE_MODEL,
        "test",
        project_root=tmp_path,
    )

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(unchanged=1)

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(
        cli,
        "_dependencies",
        lambda selected: (FakeStore(), OperationLog(selected.runtime_dir), {selected.dense_model: Indexer()}),
    )

    application = daemon.create_daemon_application(settings)
    application.auth_store.set_password("admin-secret-pass")
    middleware = daemon.build_daemon_middleware(application)

    async with serve_http(application.mcp, middleware=middleware) as mcp_url:
        base = mcp_url.removesuffix("/mcp")
        async with httpx2.AsyncClient() as http:
            # 1) /dashboard HTML is served without auth; admin API requires auth
            page = await http.get(f"{base}/dashboard")
            assert page.status_code == 200
            assert "Obsidian Knowledge" in page.text
            assert (await http.get(f"{base}/api/admin/overview")).status_code == 401

            # 2) Token login issues per-client bearer token
            tok_resp = await http.post(
                f"{base}/api/auth/login",
                json={"password": "admin-secret-pass", "mode": "token", "label": "sub-laptop"},
            )
            assert tok_resp.status_code == 200
            tok_body = tok_resp.json()
            assert tok_body["token"].startswith("kmcp_")
            token_id = tok_body["token_id"]

            # 3) Browser session login sets HttpOnly cookie
            sess_resp = await http.post(
                f"{base}/api/auth/login",
                json={"password": "admin-secret-pass", "mode": "session"},
            )
            assert sess_resp.status_code == 200
            assert "kmcp_session=" in sess_resp.headers.get("set-cookie", "")
            assert "httponly" in sess_resp.headers.get("set-cookie", "").lower()

            # 4) Admin overview, settings PATCH (persisted), and log tail work with session cookie
            overview = await http.get(f"{base}/api/admin/overview")
            assert overview.status_code == 200
            assert overview.json()["runtime_settings"]["query_log_enabled"] is False

            patched = await http.patch(
                f"{base}/api/admin/settings",
                json={"query_log_enabled": True, "error_trace_log_enabled": True},
            )
            assert patched.status_code == 200
            assert patched.json() == {"query_log_enabled": True, "error_trace_log_enabled": True}

            # 5) Token list & revoke immediately invalidates the client's bearer token
            tokens = (await http.get(f"{base}/api/admin/tokens")).json()["tokens"]
            assert any(item["id"] == token_id and item["label"] == "sub-laptop" for item in tokens)
            revoked = await http.delete(f"{base}/api/admin/tokens/{token_id}")
            assert revoked.status_code == 200

            # Revoked bearer token rejected even in a clean client
            async with httpx2.AsyncClient() as sub_http:
                denied = await sub_http.get(
                    f"{base}/api/status",
                    headers={"Authorization": f"Bearer {tok_body['token']}"},
                )
                assert denied.status_code == 401

            # 6) Rate limit triggers HTTP 429 after repeated bad passwords
            async with httpx2.AsyncClient() as attacker:
                for _ in range(5):
                    r = await attacker.post(
                        f"{base}/api/auth/login",
                        json={"password": "wrong-password", "mode": "session"},
                    )
                    assert r.status_code == 401
                locked = await attacker.post(
                    f"{base}/api/auth/login",
                    json={"password": "admin-secret-pass", "mode": "session"},
                )
                assert locked.status_code == 429
```

- [ ] **Step 2: 테스트 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_dashboard.py -v`  
Expected: FAIL (`ModuleNotFoundError: No module named 'knowledge_mcp.dashboard'`)

- [ ] **Step 3: `src/knowledge_mcp/dashboard.py` 구현 및 `daemon.py` 연결**
  - `/api/auth/login`: `request.client.host` 기준 `LoginRateLimiter` 검사 → `auth_store.has_password()` 미설정 시 503/403 안내 → `verify_password()` 실패 시 `record_failure` + 401 → 성공 시 `record_success` + `token` 발급 또는 `HttpOnly; SameSite=Strict` 쿠키 발급.
  - `/api/admin/tokens/{token_id}`: Starlette path param 검증 + `auth_store.revoke_token(token_id)`.
  - `/api/admin/settings`: `RuntimeSettingsStore.update(...)`, 잘못된 키/타입은 400 반환.
  - `/api/admin/logs`: `kind` (`query` | `error`), `tail` (`1..500`, 기본 `100`) 검증 후 로그 반환.
  - `/dashboard`: 단일 내장 HTML 페이지 (로그인 화면, 상태 카드, 수동 Sync 버튼, 쿼리/에러 로그 토글 스위치, 발급된 기기 토큰 테이블 + Revoke 버튼, Query/Error 로그 뷰어 탭, 로그아웃 버튼). XSS 방지를 위해 모든 동적 텍스트는 `textContent`로 렌더링.

- [ ] **Step 4: 테스트 통과 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_dashboard.py -v`  
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/dashboard.py src/knowledge_mcp/daemon.py tests/test_dashboard.py
git commit -m "feat(dashboard): add built-in web dashboard, auth login/logout, and admin API endpoints"
```

---

### Task 6: `src/knowledge_mcp/daemon_client.py` & `src/knowledge_mcp/proxy.py` — Bearer 토큰 주입 및 서브 PC 원격 전용(Fail-Fast) 모드

**Files:**
- Modify: `src/knowledge_mcp/daemon_client.py`
- Modify: `src/knowledge_mcp/proxy.py`
- Modify: `tests/test_daemon_client.py`
- Modify: `tests/test_proxy.py`

**Interfaces:**
- Consumes: `normalize_daemon_base_url` (`config.py`)
- Produces:
  - `daemon_client.EXIT_AUTH_ERROR = 5`
  - `daemon_client.DaemonAuthError(DaemonClientError)` (`exit_code = 5`)
  - `daemon_client.find_via_daemon(..., token: str | None = None, base_url: str | None = None, remote_mode: bool = False)`
  - `daemon_client.status_via_daemon(..., token: str | None = None, base_url: str | None = None, remote_mode: bool = False)`
  - `daemon_client.sync_via_daemon(..., token: str | None = None, base_url: str | None = None, remote_mode: bool = False)`
  - `daemon_client.login_via_daemon(base_url: str, *, password: str, label: str, timeout: float = 10.0) -> dict[str, Any]`
  - `proxy.create_stdio_proxy(daemon_url: str = DEFAULT_DAEMON_URL, settings: Any = None, timeout: float | None = None, *, token: str | None = None, remote_mode: bool = False)`
  - `proxy.run_stdio_proxy(..., token: str | None = None, remote_mode: bool = False)`

- [ ] **Step 1: `tests/test_daemon_client.py` 및 `tests/test_proxy.py`에 실패 테스트 추가**
  - `tests/test_daemon_client.py`:
    - `test_http_json_sends_bearer_token_and_raises_auth_error_on_401` (`401` → `DaemonAuthError`, `exit_code == 5`)
    - `test_remote_mode_never_auto_starts_and_reports_remote_offline` (`remote_mode=True`에서 `start_daemon`이 주어져도 호출되지 않으며 원격 오프라인 에러 반환)
    - `test_login_via_daemon_posts_password_and_label`
  - `tests/test_proxy.py`:
    - `test_remote_mode_proxy_does_not_restart_local_daemon_when_unreachable` (메인 PC 오프라인 시 `start_daemon_process` 호출 0회 + 원격 오프라인 메시지 반환)
    - `test_proxy_forwards_bearer_token_to_authenticated_backend` (인증이 켜진 백엔드 `/mcp`에 Bearer 토큰 전달해 `qdrant-find`/`knowledge-index-status` 성공, 토큰 누락/오류 시 명확한 인증 실패 메시지 반환)

- [ ] **Step 2: 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_daemon_client.py tests/test_proxy.py -v`  
Expected: FAIL

- [ ] **Step 3: `daemon_client.py` 및 `proxy.py` 구현**
  - `daemon_client.py`:
    - `base_url` 지정 시 `http://host:port` 대신 해당 `base_url` 사용 (`https://`도 지원).
    - `token`이 있으면 `Authorization: Bearer {token}` 헤더 추가.
    - HTTP 401 → `DaemonAuthError("Authentication failed (401). Run 'knowledge-mcp login <url>' or check KNOWLEDGE_API_TOKEN.", code="unauthorized")`.
    - `remote_mode=True`이면 `auto_start=False` 강제, 오프라인 메시지에 `"Remote daemon at {url} is unreachable. Check Main PC power/daemon and Tailscale/LAN connectivity."` 출력.
    - `login_via_daemon()` 구현 (`POST {base_url}/api/auth/login`, HTTP 429/401/연결실패 깔끔하게 처리).
  - `proxy.py`:
    - `is_daemon_running(port, host, *, base_url=None, timeout=None)`: `remote_mode`에서는 기본 타임아웃 `1.5s`, `_LOCAL_OPENER` (`ProxyHandler({})`) 사용하여 사내 시스템 프록시 간섭 방지.
    - `http_client_factory`: `token`이 있으면 `headers["Authorization"] = f"Bearer {token}"` 주입.
    - `_DaemonGuard`: `remote_mode=True`일 때 `restart()` no-op 및 `REMOTE_OFFLINE_MESSAGE` 반환; 401 감지 시 `AUTH_FAILED_MESSAGE` 반환(로컬 재기동 시도 안 함).

- [ ] **Step 4: 테스트 통과 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_daemon_client.py tests/test_proxy.py -v`  
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/daemon_client.py src/knowledge_mcp/proxy.py tests/test_daemon_client.py tests/test_proxy.py
git commit -m "feat(client): add bearer token auth and remote-only fail-fast mode to daemon_client and stdio proxy"
```

---

### Task 7: `src/knowledge_mcp/cli.py` & `src/knowledge_mcp/service.py` — `--env-file`, `auth`/`login`/`logout` CLI, `main|sub` 라우팅, OS 서비스 통합

**Files:**
- Modify: `src/knowledge_mcp/cli.py`
- Modify: `src/knowledge_mcp/service.py`
- Modify: `tests/test_cli_paths.py`
- Modify: `tests/test_service.py`

**Interfaces:**
- Consumes: `AuthStore`, `ClientAuthStore` (`auth.py`); `Settings`, `_load_env_file`, `resolve_local_connect_host` (`config.py`); `login_via_daemon` (`daemon_client.py`); `run_stdio_proxy` (`proxy.py`)
- Produces:
  - CLI global flag: `knowledge-mcp --env-file <path> <subcommand> ...`
  - CLI subcommands:
    - `knowledge-mcp auth set-password [--password-stdin]` (sets `scrypt` password in `.knowledge/auth.json` AND auto-provisions a `"local-main"` token in `.knowledge/client-auth.json` for `settings.effective_daemon_base_url` so local CLI/MCP works immediately without extra login!)
    - `knowledge-mcp auth tokens [--json]`
    - `knowledge-mcp auth revoke <token_id>`
    - `knowledge-mcp login [url] [--label <name>] [--password-stdin] [--timeout <sec>]`
    - `knowledge-mcp logout [url]`
  - `get_service_manager(settings, *, host=..., port=..., env_file=...)` preserves `--env-file` in Windows Task Scheduler XML / systemd unit / launchd plist

- [ ] **Step 1: `tests/test_cli_paths.py` 및 `tests/test_service.py`에 실패 테스트 추가**
  - `tests/test_cli_paths.py`:
    - `test_cli_auth_set_password_tokens_and_revoke`: `--password-stdin`으로 비밀번호 설정 → 로컬 `"local-main"` 토큰 자동 발급/저장 확인 → `auth tokens --json` 출력 확인 → `auth revoke <id>` 성공 확인.
    - `test_cli_login_and_logout_saves_and_removes_client_token`: `login` 호출 시 `login_via_daemon` 호출 + `ClientAuthStore` 저장, `logout` 시 삭제.
    - `test_cli_sub_mode_blocks_daemon_commands_and_routes_find_serve_to_remote`: `KNOWLEDGE_NODE_ROLE=sub`일 때 `daemon start`가 exit code 1과 명확한 에러를 반환하고, `find`/`status`/`serve`가 `remote_daemon_url` + 저장된 토큰 + `remote_mode=True`로 호출되는지 검증.
    - `test_cli_env_file_flag_selects_profile`: `knowledge-mcp --env-file <profile> status`가 해당 프로필의 원격 URL을 읽는지 검증.
  - `tests/test_service.py`:
    - `test_service_renders_env_file_arg_across_windows_systemd_launchd`: `settings.env_file`이 지정된 경우 `WindowsTaskService.render_xml()`, `SystemdUserService.render_unit()`, `LaunchdUserService.render_plist()` 모두 `--env-file <resolved_path>`를 포함하는지 검증.

- [ ] **Step 2: 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_cli_paths.py tests/test_service.py -v`  
Expected: FAIL

- [ ] **Step 3: `cli.py` 및 `service.py` 구현**
  - `cli.py`:
    - `_parser()`에 최상위 `--env-file` 추가. `main()` 초반에 `--env-file`이 있으면 `_load_env_file(env_file=args.env_file, override=True)` 실행 후 설정 로드.
    - `--host` / `--port` 기본값을 `None`으로 두고, 미지정 시 `settings.daemon_bind_host` / `settings.daemon_port`를 사용하도록 리팩터링(모듈 import 시점 고정값 제거!).
    - `sub` 모드일 때 `daemon` 서브커맨드와 `index`/`rebuild`/`backfill-embedding-text`는 `"Only available in main mode (KNOWLEDGE_NODE_ROLE=main)."` 에러로 즉시 차단.
    - `serve` / `find` / `status` / `sync`: `ClientAuthStore(settings.runtime_dir).get_token(base_url, env_token=settings.api_token)`으로 토큰 자동 조회 후 전달.
    - `auth set-password`: `socket.gethostname()` 기반 `"local-main"` 토큰 자동 발급·저장(이미 `"local-main"`이 있으면 교체 또는 유지).
    - `login`: `url` 생략 시 `settings.remote_daemon_url` 사용, `--label` 생략 시 `socket.gethostname()` 사용.
  - `service.py`:
    - `_daemon_run_args(settings, host, port)`에서 `settings.env_file`이 있으면 `["-m", "knowledge_mcp.cli", "--env-file", str(settings.env_file), "daemon", "run", ...]` 생성.

- [ ] **Step 4: 테스트 통과 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_cli_paths.py tests/test_service.py -v`  
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/cli.py src/knowledge_mcp/service.py tests/test_cli_paths.py tests/test_service.py
git commit -m "feat(cli): add --env-file profiles, auth/login commands, main/sub routing, and service env-file support"
```

---

### Task 8: 집/회사/서브 설정 템플릿, `.gitignore`, 방화벽·운영 문서화 및 전체 회귀 검증

**Files:**
- Modify: `.gitignore`
- Modify: `.env.example`
- Create: `.env.home.example`
- Create: `.env.company.example`
- Create: `.env.sub.example`
- Create: `docs/remote-access-and-security.md`
- Modify: `README.md`
- Modify: `docs/user-guide-ko.md`
- Modify: `tests/test_env_and_ignores.py`

**Interfaces:**
- Consumes: Task 1~7에서 확정된 모든 환경변수명, CLI 명령, 대시보드 경로
- Produces: 즉시 복사 가능한 집/회사/서브 PC `.env.*.example` 템플릿 3종과 운영·방화벽 가이드 문서

- [ ] **Step 1: `tests/test_env_and_ignores.py`에 템플릿/gitignore 검증 테스트 추가**
  - `.env.home.example`, `.env.company.example`, `.env.sub.example` 파일 존재 및 파싱 가능 확인
  - `.gitignore`에 `!.env.*.example` 포함 확인
  - 모든 템플릿에 실제 개인 비밀번호/토큰/개인 Tailscale IP가 하드코딩되지 않았는지 확인

- [ ] **Step 2: 실패 확인**

Run: `./.venv/Scripts/python.exe -m pytest tests/test_env_and_ignores.py -v`  
Expected: FAIL

- [ ] **Step 3: 템플릿, `.gitignore`, 문서 작성**
  - `.gitignore`: `!.env.*.example` 추가.
  - `.env.example`: 신규 환경변수(`KNOWLEDGE_NODE_ROLE`, `KNOWLEDGE_DAEMON_BIND_HOST`, `KNOWLEDGE_DAEMON_PORT`, `KNOWLEDGE_REMOTE_DAEMON_URL`, `KNOWLEDGE_ALLOWED_HOSTS`, `KNOWLEDGE_API_TOKEN`, `KNOWLEDGE_BIND_RETRY_*`, `KNOWLEDGE_QUERY_LOG_*`, `KNOWLEDGE_ERROR_TRACE_LOG_*`) 주석 추가.
  - `.env.home.example`: 집 메인 PC(Tailscale NIC 바인딩 + MagicDNS `allowed_hosts` + 부팅 재시도 60초) 예시.
  - `.env.company.example`: 회사 메인 서버(사내 LAN IP 또는 `0.0.0.0` 바인딩, Tailscale 없음) 예시.
  - `.env.sub.example`: 서브 PC(로컬 볼트/Qdrant 불필요, `KNOWLEDGE_NODE_ROLE=sub`, `KNOWLEDGE_REMOTE_DAEMON_URL`) 예시.
  - `docs/remote-access-and-security.md`:
    - 집(Tailscale) vs 회사(사내 LAN) 단일 바이너리 아키텍처
    - `0.0.0.0` 바인딩 시 Windows 방화벽 규칙(`Get-NetFirewallPortFilter` 점검 + `New-NetFirewallRule -RemoteAddress 100.64.0.0/10` 및 사내 서브넷 예시 + `python.exe` 자동 전체허용 규칙 주의사항)
    - 부팅 시 NIC 바인딩 재시도 동작
    - 최초 설정 워크플로(`auth set-password` → `daemon start` → 서브 PC `login` → `/dashboard` 기기 토큰 폐기 및 로그 토글)
  - `README.md` 및 `docs/user-guide-ko.md`에 원격 접속·보안·대시보드 안내 및 링크 추가.

- [ ] **Step 4: 전체 테스트 스위트 회귀 검증**

Run: `./.venv/Scripts/python.exe -m pytest -v`  
Expected: ALL PASS (기존 테스트 + 신규 테스트 100% 통과, 0 failures)

- [ ] **Step 5: Commit**

```bash
git add .gitignore .env.example .env.home.example .env.company.example .env.sub.example docs/remote-access-and-security.md README.md docs/user-guide-ko.md tests/test_env_and_ignores.py
git commit -m "docs: add home/company/sub env templates, firewall guide, and remote security documentation"
```

---

## Self-Review Checklist (Spec Coverage & Consistency)

- **Spec §1-1 (서브→메인 데몬 경유, Qdrant 내부 유지):** Task 3, 4, 6, 7 커버. `qdrant_process.py`/`qdrant_store.py` 로컬 제약 유지.
- **Spec §1-2 (집/회사 단일 바이너리, Tailscale 비의존, `--env-file`):** Task 3, 7, 8 커버.
- **Spec §1-3 (`main|sub` 역할, `sub` 원격 전용 Fail-Fast, `vault_root` 선택적):** Task 3, 6, 7 커버.
- **Spec §1-4 (부팅 NIC 바인딩 재시도 `EADDRNOTAVAIL`/`10049` vs `EADDRINUSE` 즉시 실패, `0.0.0.0`→`127.0.0.1` 프로브):** Task 3, 4 커버.
- **Spec §1-5 (`scrypt` 1회 로그인 → 기기별 랜덤 Bearer 토큰 + `.env` 정적 토큰 병행 + Fail-Closed + IP 속도 제한 + `/health` 최소 공개):** Task 1, 4, 5, 6, 7 커버.
- **Spec §1-6 (내장 단일 HTML 대시보드 `/dashboard`, 상태/Sync/토큰 폐기/로그 토글/로그 뷰어):** Task 5 커버.
- **Spec §1-7 (옵트인 로테이션 `query.jsonl` + `error-trace.log` 비밀 마스킹 + `.knowledge/runtime-settings.json` 영속 저장 + `state.sqlite3`/`daemon.log` 프라이버시 유지):** Task 2, 4, 5 커버.
- **Global Constraints (무외부의존, 경량 import 격리, 하위 호환, Windows/Linux 호환):** 모든 Task에서 stdlib 전용 분리 및 `test_cli_paths.py` 격리 테스트 포함.
