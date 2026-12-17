# 원격 데몬 접속 · 인증 · 경량 대시보드 · 옵트인 로깅 설계 스펙

**작성일:** 2026-12-17  
**대상 저장소:** `obsidian-knowledge-mcp`  
**배경:** 집(메인 PC + 노트북/외부 PC, Tailscale 메시 VPN)과 회사(사내 LAN 전용, Tailscale 미사용) 두 환경에서 **단일 코드베이스**로 메인 PC의 Knowledge Daemon을 원격 공유하고, 프로토콜 계층 인증(Bearer 토큰)·경량 관리 대시보드·옵트인 쿼리/스택 트레이스 로깅을 안전하게 운영한다.

---

## 1. 핵심 설계 원칙 (7대 결정)

1. **통신 토폴로지: 서브 PC → 메인 PC 데몬(`:28765`, `/mcp` · `/api/*`)**
   - Qdrant(`127.0.0.1:26333`)는 메인 PC 로컬 내부에만 유지한다(단일 Writer, `vault_id`/`state.sqlite3` 정합성 보장, 외부 노출 표면 최소화).
   - 서브 PC는 GPU·모델·Qdrant·로컬 볼트 없이 경량 MCP stdio 프록시 및 CLI 클라이언트로만 동작한다.
2. **집/회사 단일 바이너리 & Tailscale 비의존성**
   - 코드에 Tailscale SDK/CLI/네트워크 의존성을 절대 두지 않는다.
   - 집에서는 Tailscale 가상 NIC(`100.x.y.z` / MagicDNS), 회사에서는 사내 LAN IP(`192.168.x.x` 등) 또는 `0.0.0.0`에 바인딩하며, 환경 분리는 `--env-file <path>` / `KNOWLEDGE_ENV_FILE` / `.env` 프로필로만 처리한다.
3. **메인 / 서브 PC 역할 분리 (`KNOWLEDGE_NODE_ROLE=main|sub`)**
   - `main`: 로컬 데몬·Qdrant 실행 및 자동 기동.
   - `sub`: 원격 전용(Fail-Fast). `KNOWLEDGE_VAULT_ROOT` 없이 동작하며, 메인 PC가 오프라인일 때 로컬 데몬을 띄우지 않고 명확한 원격 오프라인 에러를 반환한다. `daemon start/stop/run/install/uninstall` 명령은 `sub` 모드에서 차단한다.
4. **부팅 시 NIC 바인딩 재시도 & 로컬 프로브 자동 해석**
   - 특정 NIC IP(예: Tailscale `100.64.0.10`) 바인딩 시 부팅 직후 어댑터 미준비(`EADDRNOTAVAIL` / `WSAEADDRNOTAVAIL`)에 대비해 `KNOWLEDGE_BIND_RETRY_SECONDS`(기본 60초) 동안 `KNOWLEDGE_BIND_RETRY_INTERVAL`(기본 2초) 간격으로 바인딩 가능 여부를 재시도한다. 포트 충돌(`EADDRINUSE` / `WSAEADDRINUSE`)은 즉시 실패한다.
   - `daemon_bind_host`가 `0.0.0.0`/`::`이면 로컬 헬스체크 및 로컬 클라이언트는 `127.0.0.1`로, 특정 IP이면 해당 IP로 자동 해석한다.
5. **비밀번호 1회 로그인 → 기기별 랜덤 Bearer 토큰 발급 + Fail-Closed**
   - 메인 PC에 `hashlib.scrypt`(Python 표준 라이브러리) 솔트 해시 비밀번호를 저장하고, 서브 PC는 최초 1회 `knowledge-mcp login <url> [--label <name>]`으로 로그인해 **기기별 32바이트 랜덤 Bearer 토큰**을 발급받아 `.knowledge/client-auth.json`에 저장한다.
   - 서버(`.knowledge/auth.json`)는 토큰 원문을 저장하지 않고 `id`, `label`, `SHA-256(token)`, `created_at`, `last_used_at`, `revoked_at`만 저장한다.
   - 자동화/단일키 용도로 `.env`의 `KNOWLEDGE_API_TOKEN` 직접 지정도 병행 지원한다.
   - `127.0.0.1` 이외 주소로 바인딩할 때 인증(비밀번호, 활성 토큰, 또는 `KNOWLEDGE_API_TOKEN`)이 하나도 설정되지 않았으면 기동을 거부(Fail-Closed)한다.
   - `GET /health`는 최소 정보(`{"status": ...}`)만 비인증 공개하고, `/mcp`, `/api/*`(로그인/로그아웃 제외)는 일관되게 인증을 검증한다. (`127.0.0.1` 전용 + 인증 미설정일 때만 하위 호환 무인증 허용.)
   - `POST /api/auth/login`은 클라이언트 IP별 실패 횟수 제한(5회 실패 시 60초 잠금, HTTP 429)을 적용한다.
6. **내장 경량 웹 대시보드 (`/dashboard`) — 동적 GPU/리랭크 제어는 추후 확장**
   - 외부 프론트엔드 빌드 없이 FastMCP Starlette 라우트로 단일 HTML+CSS+JS 대시보드를 서빙한다.
   - 기능 범위: 시스템/인덱스 상태 요약, 수동 Sync 트리거, 발급된 기기 토큰 목록 조회 및 개별 폐기, 옵트인 로그 On/Off 실시간 토글, 최근 쿼리/에러 로그 뷰어.
   - 브라우저 로그인 시 비밀번호 확인 후 서명된 `HttpOnly; SameSite=Strict` 세션 쿠키(`kmcp_session`) 발급.
   - 동적 GPU/리랭크 제어는 이번 단계 범위에서 제외하되, `.knowledge/runtime-settings.json`과 `/api/admin/settings` 스키마를 향후 확장 가능하게 설계한다.
7. **옵트인 쿼리 로그 & 시스템 에러·스택 트레이스 로그 (기본 OFF, 영속 토글)**
   - 기존 `state.sqlite3`(페이로드 제거 + 스크럽 마이그레이션) 및 `.knowledge/daemon.log`(`event_code` 전용)의 프라이버시 계약은 그대로 유지한다.
   - 옵트인 로그는 별도 로테이션 파일로 분리한다:
     - `.knowledge/query.jsonl`: `ts`, `client_label`, `token_id`, `transport`(`mcp|http`), `query`, `filters`, `limit`, `rerank_requested`, `rerank_applied`, `result_count`, `elapsed_ms`, `error_code`
     - `.knowledge/error-trace.log`: 타임스탬프, 작업 컨텍스트, 전체 스택 트레이스(`Bearer ...`, `kmcp_...`, `Authorization`, `password` 자동 마스킹)
   - 대시보드에서 변경한 `query_log_enabled` / `error_trace_log_enabled`는 `.knowledge/runtime-settings.json`에 원자적으로 저장되어 재시작 후에도 유지된다(파일이 없을 때만 `.env` 기본값 적용).

---

## 2. 설정 스키마 (`.env` / `--env-file`)

| 환경변수 | 기본값 | 설명 |
| :--- | :--- | :--- |
| `KNOWLEDGE_ENV_FILE` | *(없음)* | 로드할 `.env` 프로필 경로 (CLI `--env-file`이 최우선). 명시 파일 미존재 시 Fail-Fast. |
| `KNOWLEDGE_NODE_ROLE` | `main` | `main` (로컬 데몬·Qdrant 실행) 또는 `sub` (원격 데몬 전용 클라이언트) |
| `KNOWLEDGE_DAEMON_BIND_HOST` | `127.0.0.1` | 메인 데몬 바인딩 IP (`KNOWLEDGE_DAEMON_HOST` 하위 호환 별칭 지원) |
| `KNOWLEDGE_DAEMON_PORT` | `28765` | 데몬 HTTP 포트 |
| `KNOWLEDGE_REMOTE_DAEMON_URL` | *(없음)* | `sub` 모드 필수. 원격 메인 데몬 베이스 URL (예: `http://100.64.0.10:28765`) |
| `KNOWLEDGE_ALLOWED_HOSTS` | *(자동)* | 쉼표 구분 허용 `Host` 헤더 목록 (예: `100.64.0.10,main-pc.ts.net` 또는 `*`) |
| `KNOWLEDGE_API_TOKEN` | *(없음)* | 선택적 정적 Bearer 토큰 (미설정 시 `.knowledge/auth.json` 비밀번호/발급 토큰 사용) |
| `KNOWLEDGE_BIND_RETRY_SECONDS` | `60` | 특정 NIC IP 부팅 시 바인딩 최대 재시도 시간(초, `>= 0`) |
| `KNOWLEDGE_BIND_RETRY_INTERVAL` | `2.0` | 바인딩 재시도 간격(초, `> 0`) |
| `KNOWLEDGE_QUERY_LOG_ENABLED` | `false` | 쿼리 로그 초기 기본값 (`runtime-settings.json` 미존재 시 적용) |
| `KNOWLEDGE_ERROR_TRACE_LOG_ENABLED` | `false` | 에러 스택 트레이스 로그 초기 기본값 (`runtime-settings.json` 미존재 시 적용) |
| `KNOWLEDGE_QUERY_LOG_MAX_BYTES` | `5242880` | `query.jsonl` 로테이션 최대 크기 (기본 5 MiB) |
| `KNOWLEDGE_QUERY_LOG_BACKUP_COUNT` | `3` | `query.jsonl` 백업 파일 수 |
| `KNOWLEDGE_ERROR_TRACE_LOG_MAX_BYTES` | `2097152` | `error-trace.log` 로테이션 최대 크기 (기본 2 MiB) |
| `KNOWLEDGE_ERROR_TRACE_LOG_BACKUP_COUNT` | `3` | `error-trace.log` 백업 파일 수 |

---

## 3. HTTP 엔드포인트 및 인증 매트릭스

| 경로 | 메서드 | 인증 | 용도 |
| :--- | :--- | :--- | :--- |
| `/health` | `GET` | 불필요 | 최소 생존 상태 (`{"status": "starting\|indexing\|ready\|error"}`) |
| `/dashboard` | `GET` | 불필요(UI 셸) | 내장 단일 HTML 대시보드 (실제 데이터는 `/api/admin/*` 호출 시 인증 필요) |
| `/api/auth/login` | `POST` | 비밀번호 + IP 속도제한 | `mode="token"` → 기기별 Bearer 토큰 발급, `mode="session"` → `HttpOnly` 쿠키 발급 |
| `/api/auth/logout` | `POST` | 불필요 | `kmcp_session` 쿠키 만료 |
| `/mcp` | `*` | Bearer(또는 미설정 loopback) | Streamable HTTP MCP 프로토콜 |
| `/api/find` | `POST` | Bearer 또는 세션 쿠키 | 하이브리드 검색 |
| `/api/status` | `GET` | Bearer 또는 세션 쿠키 | 데몬·인덱스 상태 |
| `/api/sync` | `POST` | Bearer 또는 세션 쿠키 | 증분/전체 색인 트리거 |
| `/api/admin/overview` | `GET` | Bearer 또는 세션 쿠키 | 상태 + 바인딩/노드 정보 + 런타임 설정 + 인증 요약 |
| `/api/admin/tokens` | `GET` | Bearer 또는 세션 쿠키 | 발급된 기기 토큰 목록 (`token_hash` 제외) |
| `/api/admin/tokens/{id}` | `DELETE` | Bearer 또는 세션 쿠키 | 특정 기기 토큰 즉시 폐기 |
| `/api/admin/settings` | `GET`, `PATCH` | Bearer 또는 세션 쿠키 | 런타임 설정 조회 및 영속 변경 (`query_log_enabled`, `error_trace_log_enabled`) |
| `/api/admin/logs` | `GET` | Bearer 또는 세션 쿠키 | `?kind=query\|error&tail=100` 최근 로그 조회 |

---

## 4. 전역 제약 및 호환성

- **경량 import 격리**: `config`, `vault_config`, `auth`, `runtime_settings`, `optin_logging`, `cli`, `daemon`, `daemon_client`, `service`, `qdrant_process`는 import 시 `torch`, `onnxruntime`, `fastembed`, `sentence_transformers`, `fastmcp`, `mcp`, `pydantic`, `starlette`, `httpx2`를 로드하지 않는다.
- **신규 외부 의존성 없음**: 비밀번호 해싱(`hashlib.scrypt`), 토큰 생성(`secrets`), 쿠키 서명(`hmac`), 원자적 JSON 저장, 로테이션 로그 모두 Python 3.11+ 표준 라이브러리만 사용한다.
- **로컬 단일 PC 하위 호환**: 기존 `.env`(신규 키 없음)로 실행 시 `node_role=main`, `daemon_bind_host=127.0.0.1`, 로그 OFF로 기존과 100% 동일하게 동작한다.
- **`0.0.0.0` 방화벽 가이드**: `docs/remote-access-and-security.md`에 집(Tailscale `100.64.0.0/10`) 및 회사(사내 LAN 서브넷)용 Windows `New-NetFirewallRule` 규칙과 기존 전체 허용 규칙 점검 절차를 문서화한다.
