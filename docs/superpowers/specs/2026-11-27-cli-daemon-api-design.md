# CLI 직접 질의 및 데몬 경량 HTTP REST API 설계 스펙

- **작성일:** 2026-11-27
- **대상 저장소:** `obsidian-knowledge-mcp`
- **상태:** 검토 대기 (Draft for Review)

---

## 1. 배경 및 목표

현재 `obsidian-knowledge-mcp`는 단일 공유 HTTP 데몬(`127.0.0.1:28765`, FastMCP Streamable HTTP `/mcp` + `/health`)과 경량 stdio 프록시(`knowledge-mcp serve`) 구조로 동작한다. 그러나 MCP 프로토콜/세션 관리 부담이 있고, 사내 환경 등에서는 MCP 서버 등록 자체가 정책적으로 제한되는 경우가 있다.

본 설계의 목표는 다음과 같다.

1. 기존 단일 공유 HTTP 데몬이 **MCP(`/mcp`)와 경량 JSON REST API(`/api/*`)를 동시에 서빙**하도록 확장한다.
2. 단일 CLI 진입점(`knowledge-mcp`)에 데몬 연결형 명령 **`find`**, **`status`**, **`sync`**를 추가하여, **AI 에이전트(사내 MCP 미등록 환경의 셸 호출)**와 **사람(CMD/PowerShell 직접 입력)** 모두 MCP 등록 없이 즉시 지식 검색·상태 확인·동기화를 수행할 수 있게 한다.
3. CLI 호출 시 무거운 ML/MCP 패키지(`fastmcp`, `mcp`, `pydantic`, `torch` 등)를 import하지 않도록 모듈 경계를 정리해 콜드 실행 지연을 최소화한다.
4. 기존 MCP 프로토콜(`serve`, `/mcp`), 데몬 관리(`daemon start|stop|status|run`), 오프라인 인덱싱(`index`, `rebuild`, `backfill-embedding-text`), 프라이버시/보안 불변 원칙을 100% 보존한다.

---

## 2. 범위 및 비목표 (Non-Goals)

### 포함 범위
- 서버 측 JSON REST API 어댑터 (`src/knowledge_mcp/http_api.py` 신규)
- 클라이언트 측 표준 라이브러리 전용 HTTP/대기/출력 모듈 (`src/knowledge_mcp/daemon_client.py` 신규)
- 데몬 및 CLI 통합과 지연 import 경계 정리 (`src/knowledge_mcp/daemon.py`, `src/knowledge_mcp/cli.py`)
- 서버 실제 HTTP Wire 테스트 및 CLI/지연 import 테스트 (`tests/test_http_api.py`, `tests/test_daemon_client.py`, `tests/test_cli_paths.py`)
- 문서 및 에이전트 스킬 갱신 (`README.md`, `docs/user-guide-ko.md`, `.agents/skills/querying-obsidian-knowledge/SKILL.md`)

### 비목표
- 추가 CLI 별칭(entry point alias) 신설 안 함 (`knowledge-mcp` 단일 진입점 유지).
- `/mcp` 라우트 비활성화(`--no-mcp`) 또는 FastMCP로부터 Starlette 코어 분리 안 함.
- 로컬 공유 토큰 인증 계층 추가 안 함 (기존 `127.0.0.1` 바인딩 + `HostOriginGuardMiddleware` 신뢰 경계 유지).
- 대화형 REPL 모드, stdin 쿼리 입력, Obsidian Vault 측 `AGENTS.md` 수정은 범위 외.
- 기존 오프라인 `index` / `rebuild` / `backfill-embedding-text` 동작 변경 안 함.

---

## 3. 전체 아키텍처 및 모듈 경계

```text
[ AI Agent (Shell) / User (CMD, PowerShell) ]      [ MCP Clients (Codex / Claude / Antigravity) ]
                     │                                                    │ (stdio)
                     ▼                                                    ▼
       knowledge-mcp find|status|sync                        knowledge-mcp serve (proxy.py)
                     │ (stdlib urllib.request)                            │ (Streamable HTTP)
                     ▼                                                    ▼
     ┌───────────────────── Single HTTP Daemon (127.0.0.1:28765) ─────────────────────┐
     │  HostOriginGuardMiddleware (Host 421 / foreign Origin 403 — 전 라우트 적용)     │
     │  ├── POST /api/find, GET /api/status, POST /api/sync   (http_api.py)           │
     │  ├── /mcp                                              (FastMCP Streamable)    │
     │  └── GET /health                                       (liveness + state/pid)  │
     │                         ▼ (공유 도메인 코어)                                     │
     │     KnowledgeApplication (find, status) + _DaemonRuntime (sync, writer lock)   │
     └────────────────────────────────────────────────────────────────────────────────┘
```

### 모듈별 책임

| 모듈 | 역할 | 의존성 제약 |
| :--- | :--- | :--- |
| `src/knowledge_mcp/http_api.py` (신규) | `register_http_api(application, runtime)` 제공. `@application.mcp.custom_route`로 3개 REST 라우트를 등록하고, 요청 JSON 파싱·도메인 메서드 위임·안전한 HTTP 상태코드/오류 코드 변환만 담당. | `starlette.responses.JSONResponse`, `pydantic.ValidationError`, `fastmcp.exceptions.ToolError` (데몬 프로세스 내부에서만 import) |
| `src/knowledge_mcp/daemon_client.py` (신규) | `/health` 및 `/api/*` HTTP 호출, 데몬 준비 대기 루프, 자동 기동 위임, 에러/종료코드 모델, JSON 및 `--text` 출력 포매터, 콘솔 UTF-8 안전 출력 담당. | **Python 표준 라이브러리 전용** (`urllib.request`, `urllib.error`, `json`, `time`, `sys`, `dataclasses`, `typing`). ML·FastMCP·Pydantic·Starlette 의존성 0. |
| `src/knowledge_mcp/daemon.py` (수정) | 프로세스 기동/중지, `daemon.pid`, `daemon_logging`, `_DaemonRuntime` 전담. 최상단 `from .server import create_application`을 지연 래퍼 함수 `create_application(*args, **kwargs)`로 변경해 기존 테스트의 `patch("knowledge_mcp.daemon.create_application")` 호환을 유지하면서 즉시 import 사슬 차단. `create_daemon_application` 내부에서 `register_http_api(application, runtime)` 호출. | 최상단은 stdlib + `config` + `state`만 import |
| `src/knowledge_mcp/cli.py` (수정) | `find`, `status`, `sync` 서브커맨드 파싱 및 디스패치 추가. 기존 심볼(`ensure_qdrant`, `is_daemon_running`, `start_daemon_process`, `index_lock` 등)과 기존 명령 동작을 100% 보존. | `knowledge_mcp.cli` import 및 `find`/`status`/`sync` 실행 시 `fastmcp`, `mcp`, `pydantic`, `torch`, `sentence_transformers`, `onnxruntime`, `fastembed` 미로드 |

---

## 4. 서버 HTTP REST API 계약 (`http_api.py`)

모든 REST 엔드포인트는 도메인 로직을 복제하지 않고 `application.find(...)`, `application.status()`, `runtime.sync(...)`를 직접 호출한다. 따라서 `SearchRequest` 검증, 리랭킹 폴백 계약, `OperationLog` 프라이버시 메트릭, FIFO `writer` lock, `async_index_lock`을 MCP와 100% 공유한다.

### 4.1 `POST /api/find`
- **요청 Body (`application/json`, 필수):** JSON object. 허용 키는 `KnowledgeApplication.find()` / `SearchRequest`와 1:1 동일하며 알 수 없는 키는 거절한다.
  - `query` (`str`, 필수, 공백 제외 1자 이상)
  - `document_type` (`list[str] | None`, 기본 `None`)
  - `file_type` (`list[str] | None`, 기본 `None`)
  - `created_from` / `created_to` (`YYYY-MM-DD | None`, 기본 `None`)
  - `modified_from` / `modified_to` (`YYYY-MM-DD | None`, 기본 `None`)
  - `include_private` (`bool`, 기본 `False`)
  - `limit` (`int`, 기본 `8`, 범위 `1..20`)
  - `embedding_model` (`"dragonkue/BGE-m3-ko" | None`, 기본 `None`)
  - `rerank` (`bool`, 기본 `True`)
- **성공 응답 (`200 OK`):**
  ```json
  {
    "result": [
      {
        "point_id": "...",
        "document": "...",
        "source_path": "...",
        "document_type": "...",
        "file_type": "md",
        "security_level": "public",
        "created_at": "...",
        "modified_at": "...",
        "heading_path": ["..."],
        "start_line": 15,
        "end_line": 32,
        "page": null,
        "paragraph_index": null,
        "code_blocks": ["L88-L111 (python)"],
        "related_links_lines": "L185-L194",
        "score": 0.91,
        "rerank_requested": true,
        "rerank_applied": true,
        "rerank_error": null
      }
    ]
  }
  ```
  - MCP `qdrant-find`의 `structured_content`와 100% 동일한 구조다. `embedding_text`는 제외된다.

### 4.2 `GET /api/status`
- **요청 Body:** 없음.
- **성공 응답 (`200 OK`):** `await application.status()`가 반환하는 dict 그대로 JSON 직렬화. 데몬이 `starting` / `indexing` / `ready` / `error` 어느 상태에 있든 Qdrant나 SQLite를 차단하지 않고 즉시 `200`으로 응답한다.

### 4.3 `POST /api/sync`
- **요청 Body (`application/json`, 선택):** 빈 바디(`b""` 또는 공백)는 `{}`로 처리한다. JSON object일 때 허용 키는 `rebuild` (`bool`, 기본 `False`), `force_full_hash` (`bool`, 기본 `False`) 두 개뿐이며, 알 수 없는 키나 boolean이 아닌 값은 `400`으로 거절한다.
- **성공 응답 (`200 OK`):** `await runtime.sync(rebuild=..., force_full_hash=...)`가 반환하는 모델별 `IndexRunSummary` dict 그대로 JSON 직렬화.

### 4.4 오류 응답 계약 및 상태코드 매핑
모든 4xx/5xx 응답은 아래 고정 JSON 스키마를 사용한다. 내부 예외 원문, 스택트레이스, 파일 경로, 쿼리 원문은 절대 응답 본문이나 `daemon.log`에 포함하지 않는다.

```json
{
  "code": "<stable_error_code>",
  "error": "<safe human-readable message>"
}
```

| HTTP 상태 | `code` | 발생 조건 |
| :--- | :--- | :--- |
| `400` | `invalid_request` | 잘못된 JSON 구문, JSON object가 아닌 body, `/api/find`의 알 수 없는 키, `/api/sync`의 알 수 없는 키 또는 비-boolean 값 |
| `422` | `validation_error` | `SearchRequest` Pydantic 검증 실패 (`query` 누락 또는 공백뿐인 `query`, `limit` 범위 위반 `1..20`, 잘못된 날짜 형식 또는 `from > to` 역전, 미지원 `embedding_model`, 필드 타입 불일치) |
| `503` | `daemon_starting` | `runtime.status["state"] == "starting"` 상태에서 `/api/find` 호출 |
| `503` | `daemon_indexing` | `runtime.status["state"] == "indexing"` 상태에서 `/api/find` 호출 |
| `503` | `daemon_unavailable` | `store is None` (부트스트랩 실패) 또는 `runtime.stopping` 상태에서 `/api/find` 또는 `/api/sync` 호출 |
| `500` | `search_failed` | `/api/find` 중 Qdrant 연결 오류 등 런타임 예외 발생 (`OperationLog.record_query`의 `search_failed` 기록 유지) |
| `500` | `sync_failed` | `/api/sync` 중 예외 발생 (`_DaemonRuntime.sync`의 `sync_failed` 기록 유지) |

### 4.5 보안 및 프라이버시 보장
- **Host/Origin 보호:** FastMCP `4.0.10`의 `create_streamable_http_app`은 `HostOriginGuardMiddleware`를 Starlette 앱 최상위 미들웨어(index 0)로 등록하므로 `@mcp.custom_route`로 등록된 `/api/find`, `/api/status`, `/api/sync`에도 동일하게 적용된다.
  - 허용되지 않은 `Host` 헤더 → `421 Misdirected Request`
  - 외부 브라우저 `Origin` 헤더(예: `Origin: https://evil.example`) → `403 Forbidden Origin`
  - 바인딩 주소는 기존과 동일하게 `127.0.0.1` 기본값 유지.
- **프라이버시 로깅:** `http_api.py`는 쿼리 문자열·문서 본문·경로를 로깅하지 않는다. `state.sqlite3`와 `daemon.log`의 기존 무원문 불변 원칙을 그대로 유지한다.

---

## 5. CLI 인터페이스, 데몬 대기 흐름 및 출력 계약 (`cli.py`, `daemon_client.py`)

### 5.1 서브커맨드 및 옵션 사양

#### `knowledge-mcp find <query...>`
- `query`: 위치 인자 `nargs="+"` → `" ".join(args.query)`로 결합. 따옴표 유무에 관계없이 입력 가능.
- 검색 필터:
  - `-n`, `--limit <int>`: 반환 청크 수 (기본 `8`, 서버에서 `1..20` 검증)
  - `-t`, `--document-type <value>`: 반복 지정(`action="append"`) 및 쉼표 구분 모두 지원 (예: `-t diary,experience -t award` → `["diary", "experience", "award"]`)
  - `-f`, `--file-type <value>`: 반복 지정 및 쉼표 구분 모두 지원 (`md`, `txt`, `pdf`)
  - `--created-from <YYYY-MM-DD>`, `--created-to <YYYY-MM-DD>`
  - `--modified-from <YYYY-MM-DD>`, `--modified-to <YYYY-MM-DD>`
  - `--include-private`: 비공개 문서 포함 (기본 `False`)
  - `--no-rerank`: Cross-Encoder 리랭킹 비활성화 (`rerank=False`, 기본 `True`)
  - `--embedding-model <str>`: 임베딩 모델 명시 (미지정 시 서버 기본값)
- 연결·대기·출력 옵션:
  - `--host <str>` (기본 `DEFAULT_DAEMON_HOST` / `KNOWLEDGE_DAEMON_HOST`)
  - `--port <int>` (기본 `DEFAULT_DAEMON_PORT` / `KNOWLEDGE_DAEMON_PORT`)
  - `--text`: 사람 친화적 텍스트 요약 출력 (기본은 JSON)
  - `--timeout <float>`: HTTP 요청 타임아웃 초 (기본 `30.0`, 유한한 양수 필수)
  - `--wait-timeout <float>`: 데몬 준비 완료 대기 상한 초 (기본 `120.0`, 유한한 양수 필수)
  - `--no-auto-start`: 데몬 미실행 시 자동 기동하지 않고 즉시 실패
  - `--no-wait`: 데몬이 `starting`/`indexing` 상태일 때 대기하지 않고 즉시 실패
  - `--client <codex|claude-code|antigravity>`: 데몬 자동 기동 시 `Settings.from_env(client)` 전달용 (기본 `codex`)

#### `knowledge-mcp status`
- 실행 중인 데몬의 `GET /api/status`를 조회한다. **절대 데몬을 자동 기동하지 않는다.**
- 옵션: `--host`, `--port`, `--text`, `--timeout` (기본 `5.0`).
- 기존 `knowledge-mcp daemon status`는 가벼운 `/health` 생존 및 PID 확인 용도로 변경 없이 유지한다.

#### `knowledge-mcp sync`
- 실행 중(또는 자동 기동된) 데몬에 `POST /api/sync`를 요청한다.
- 옵션:
  - `--rebuild`: 컬렉션 삭제 후 전체 재색인
  - `--force-full-hash`: stat 일치 파일도 전체 해시 재계산
  - `--host`, `--port`, `--text`, `--timeout` (기본 `300.0`), `--wait-timeout` (기본 `120.0`), `--no-auto-start`, `--no-wait`, `--client`

### 5.2 무환경변수 연결 및 자동 기동·준비 대기 흐름

1. **실행 중 데몬 우선 연결 (무환경변수 동작):**
   - `find`, `status`, `sync`는 시작 시 `Settings.from_env()`를 호출하지 않는다.
   - 이미 데몬이 `http://{host}:{port}`에서 응답 중이라면 `KNOWLEDGE_VAULT_ROOT`가 설정되지 않은 새 CMD/PowerShell 창에서도 즉시 동작한다.
   - `Settings.from_env(client_name)` 및 `start_daemon_process(...)`는 **`find`/`sync`에서 데몬이 꺼져 있고 `--no-auto-start`가 아닌 경우에만** 지연 호출한다.
2. **상태 확인 및 대기 루프 (`daemon_client.py`):**
   - `GET /health` 응답 JSON의 `status` (`starting` | `indexing` | `ready` | `error`)를 확인한다.
   - **`find` 대기 규칙:**
     - 데몬 미실행: `--no-auto-start`면 즉시 `DaemonNotRunningError`(exit `2`, `knowledge-mcp daemon start` 안내). 아니면 `stderr`에 `"Daemon is not running; starting..."` 출력 후 `start_daemon_process` 호출.
     - `status in {"starting", "indexing"}`: `--no-wait`면 즉시 `DaemonNotReadyError`(exit `3`). 아니면 `wait_timeout` 데드라인까지 `0.5s` 간격으로 `/health` 폴링하며 상태가 바뀔 때만 `stderr`에 1회 출력(`"Waiting for daemon (starting)..."`, `"Waiting for daemon (indexing)..."`).
     - `status in {"ready", "error"}`가 되면 대기 종료 후 `POST /api/find` 호출 (`error` 상태여도 기존 컬렉션이 있으면 정상 검색되고, 부트스트랩 실패면 `503 daemon_unavailable`을 수신해 exit `3` 반환).
     - **레이스 재시도:** `POST /api/find`가 직후 시작된 다른 `sync` 때문에 `503 daemon_indexing`을 반환하고, `--no-wait`가 아니며 남은 `wait_timeout`이 있으면 대기 루프로 복귀해 재시도한다.
   - **`sync` 대기 규칙:**
     - 데몬 미실행: `find`와 동일하게 `--no-auto-start`면 exit `2`, 아니면 자동 기동.
     - `status == "starting"`: `--no-wait`면 즉시 exit `3`. 아니면 `status != "starting"`이 될 때까지 `wait_timeout` 범위에서 폴링 대기.
     - `status in {"indexing", "ready", "error"}`이면 `POST /api/sync` 호출 (진행 중인 초기/수동 sync가 있어도 서버의 FIFO `writer` lock에서 안전하게 순차 실행).
     - **재전송 금지 원칙:** `POST /api/sync` 전송 후 타임아웃이 발생하면 절대 자동 재전송하지 않고 `stderr`에 `knowledge-mcp status`로 완료 여부를 확인하라는 안내를 출력한 뒤 exit `4`로 종료한다.
   - **`status` 규칙:**
     - 데몬 미실행 시 즉시 `DaemonNotRunningError`(exit `2`). 실행 중이면 `GET /api/status` 즉시 호출.

### 5.3 출력 포맷, 인코딩 및 종료 코드

- **Windows 콘솔 UTF-8 안전 출력:** CLI 출력 전 `sys.stdout` 및 `sys.stderr`에 `reconfigure(encoding="utf-8", errors="replace")`가 가능하면 적용해 CP949 콘솔에서도 한글 출력 오류를 방지한다.
- **스트림 분리:** 데이터 출력만 `stdout`으로 보내고, 데몬 기동/대기 진행 메시지 및 오류 메시지는 항상 `stderr`로 출력해 JSON 파이핑과 에이전트 파싱을 오염시키지 않는다.
- **기본 출력 (JSON):** `json.dumps(payload, ensure_ascii=False, indent=2)`
  - `find`: `{"result": [...]}` (`/api/find` 응답 및 MCP `structured_content`와 동일)
  - `status`: `/api/status` 응답 dict 그대로
  - `sync`: `/api/sync` 응답 dict 그대로
- **`--text` 출력:**
  - `find`:
    - 결과 0건: `No results found.`
    - 결과 1건 이상: 헤더(`Found N result(s) [rerank: applied|fallback(<code?>)|off]`) + 항목별 블록:
      - `[i] score=<score:.4f> | <source_path>:<Lstart-Lend 또는 page P> | <heading_path " > " 조인>`
      - `code_blocks`가 있으면 `    code_blocks: L88-L111 (python), ...`
      - `related_links_lines`가 있으면 `    related_links: L185-L194`
      - 본문 텍스트 (`document`)
  - `status`: `state`, `phase`, `collection`, `point_count`, `status`, 모델별 `status`/`point_count`/`embedding_effective_dtype`/`embedding_device`, `reranker` 상태, `progress`, `last_error` 요약.
  - `sync`: 모델별 `status`, `added`, `changed`, `deleted`, `unchanged`, `skipped`, `failed`, `error_codes` 요약.
- **종료 코드 (Exit Codes):**

| 코드 | 의미 |
| :---: | :--- |
| `0` | 정상 완료 (`sync`는 모든 모델의 `failed == 0`이고 `status == "completed"`일 때) |
| `1` | 일반 오류, 입력/요청 검증 오류(`400`/`422`), 런타임 검색·동기화 실패(`500`), 또는 `sync` 부분 실패(`failed > 0` 또는 `status != "completed"` — 결과는 `stdout`에 정상 출력) |
| `2` | 데몬 미실행 (`status` 또는 `--no-auto-start`) |
| `3` | 데몬 준비 미완료 (`--no-wait` 상태에서 `starting`/`indexing`, 또는 부트스트랩 실패 `503 daemon_unavailable`) |
| `4` | 준비 대기 타임아웃(`--wait-timeout`) 또는 HTTP 요청 타임아웃(`--timeout`) |

---

## 6. 문서 및 에이전트 스킬 반영

1. **`README.md`:**
   - ASCII 아키텍처 다이어그램에 `CLI (knowledge-mcp find/status/sync) → /api/*` 경로 추가.
   - CLI 직접 질의·상태·동기화 사용 예시(JSON 기본 출력 및 `--text`, 종료 코드) 및 데몬 REST 엔드포인트(`/api/find`, `/api/status`, `/api/sync`) 안내 추가.
2. **`docs/user-guide-ko.md`:**
   - 섹션 1 아키텍처 개요와 섹션 3(CLI 명령어 및 데몬 관리)에 `find`, `status`, `sync` PowerShell/CMD 사용 예시, 무환경변수 실행·자동 기동/대기 정책, MCP 미등록 환경 단독 운영 안내 추가.
3. **`.agents/skills/querying-obsidian-knowledge/SKILL.md`:**
   - 섹션 1 호출 프로토콜에 **CLI 실행 모드 (MCP 미등록/제한 환경)**를 정식 1급 경로로 추가:
     - MCP 도구가 등록된 환경에서는 기존처럼 MCP 우선 호출 (네이티브 바인딩 또는 Antigravity `call_mcp_tool`).
     - MCP 서버가 등록되지 않았거나 사내 정책상 제한된 환경에서는 `knowledge-mcp find`, `knowledge-mcp status`, `knowledge-mcp sync`를 셸로 실행.
     - CLI 기본 출력이 MCP와 동일한 JSON 스키마(`{"result": [...]}`)이므로 파라미터 제약(`limit <= 20`, `include_private` 기본 `false`), 출처 원문 교차 검증(`source_path`, `start_line`~`end_line`, `code_blocks`, `related_links_lines`), 단순 grep 조기 우회 금지 규칙을 그대로 공유.

---

## 7. 검증 및 테스트 계획

### 7.1 신규 테스트
1. **`tests/test_http_api.py` (실제 HTTP Wire 테스트, `serve_http` 사용):**
   - `POST /api/find`: 기본 검색, 전 필터 파라미터 전달, `code_blocks`/`related_links_lines` 직렬화, `embedding_text` 미노출, MCP `qdrant-find`와의 결과 동치성.
   - `GET /api/status`: `starting` / `indexing` / `ready` / `error` 전 상태에서 즉시 `200` 응답.
   - `POST /api/sync`: 빈 body 기본값, `rebuild=true`/`force_full_hash=true` 전달, 동시 요청 FIFO 직렬화.
   - 오류 매핑: 잘못된 JSON(`400`), 알 수 없는 키(`400`), `SearchRequest` 검증 실패(`422`), `starting`/`indexing`/`bootstrap` 실패(`503`), 스토어 예외(`500` + 예외 원문 비노출).
   - 보안: `/api/find`, `/api/status`, `/api/sync` 모두 `Origin: https://evil.example` → `403`, 허용되지 않은 `Host: evil.example` → `421`.
   - 프라이버시: `/api/find` 호출 후 `state.sqlite3`와 `daemon.log`에 쿼리 원문·경로·문서 본문·예외 텍스트 미존재 확인.
2. **`tests/test_daemon_client.py` (클라이언트 단위 + 실제 HTTP 통합 테스트):**
   - 인자 파싱 및 필터 정규화(다중 단어 쿼리, 쉼표+반복 `-t`/`-f`, `--no-rerank`, `--include-private`, `--text`, `--no-auto-start`, `--no-wait`).
   - 실행 중 데몬에 `KNOWLEDGE_VAULT_ROOT` 미설정 상태로 `find`/`status`/`sync` 호출 성공.
   - 자동 기동 + `starting`→`indexing`→`ready` 폴링 대기(`stderr` 진행 안내, `stdout` 순수 JSON 유지), `--no-auto-start`(exit `2`), `--no-wait`(exit `3`), 대기/요청 타임아웃(exit `4`).
   - `find` 중 `503 daemon_indexing` 레이스 발생 시 대기 후 재시도 성공.
   - `sync` 타임아웃 시 재전송 없음 및 exit `4`, 부분 실패(`failed > 0`) 시 결과 출력 + exit `1`.
   - JSON 출력 및 `--text` 출력 포매팅(정상 결과, 0건, 리랭크 폴백, 한글 출력).
3. **`tests/test_cli_paths.py` 확장:**
   - 서브프로세스에서 `knowledge_mcp.cli` 및 `knowledge_mcp.daemon_client` import 시 `fastmcp`, `mcp`, `pydantic`, `torch`, `sentence_transformers`, `onnxruntime`, `fastembed`가 `sys.modules`에 없음을 검증.

### 7.2 전체 회귀 검증
- `.venv\Scripts\python.exe -m pytest` 전체 테스트 스위트 실행 및 무결성 통과 확인.
