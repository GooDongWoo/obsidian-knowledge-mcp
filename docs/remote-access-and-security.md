# 원격 데몬 공유 · 인증 · 방화벽 및 보안 운영 가이드

이 문서는 `obsidian-knowledge-mcp`를 단일 PC(`127.0.0.1`)를 넘어 **여러 PC(예: 데스크톱 Main PC + 노트북 Sub PC)** 또는 **사내 폐쇄망 서버**에서 안전하게 공유하기 위한 운영·보안 매뉴얼입니다.

---

## 1. 단일 바이너리 아키텍처: 집(Tailscale) vs 사내(폐쇄망 LAN)

`obsidian-knowledge-mcp` 코드베이스에는 **Tailscale SDK나 Tailscale 전용 분기가 전혀 없습니다.** Tailscale은 운영체제에 가상 네트워크 인터페이스(NIC)와 CGNAT IP(`100.64.0.0/10`)를 제공할 뿐이며, 집 환경과 사내 폐쇄망 환경 모두 **동일한 `knowledge-mcp` 바이너리와 `.env.*` 프로파일**만 바꿔 실행합니다.

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ Main PC (KNOWLEDGE_NODE_ROLE=main)                                      │
│  ├─ Obsidian Vault (.md/.txt/.pdf) + 로컬 Qdrant (127.0.0.1:26333)      │
│  ├─ BGE-m3-ko 임베딩 & bge-reranker-v2-m3-ko 리랭커 (GPU/CPU)           │
│  └─ HTTP Daemon (TCP 28765)                                             │
│      ├─ HostOriginGuardMiddleware (Host 421 / 외부 Origin 403)          │
│      ├─ _AuthMiddleware (Bearer 토큰 / HttpOnly 세션 쿠키 Fail-Closed)  │
│      └─ /mcp, /api/*, /dashboard, /health                               │
└──────────────────────────────────▲──────────────────────────────────────┘
                                   │
          ┌────────────────────────┴────────────────────────┐
          │                                                 │
[집 환경: Tailscale 가상 NIC]                     [사내 환경: 폐쇄망 LAN]
 • BIND_HOST = 100.64.0.10                        • BIND_HOST = 192.168.10.50
 • WireGuard 종단간 암호화                        • 사내 인트라넷/방화벽 격리
 • 공유기 포트포워딩 불필요                       • Tailscale 미설치 (외부망 차단)
          ▲                                                 ▲
          └────────────────────────┬────────────────────────┘
                                   │
┌──────────────────────────────────┴──────────────────────────────────────┐
│ Sub PC (KNOWLEDGE_NODE_ROLE=sub)                                        │
│  ├─ Vault / Qdrant / GPU / ML 모델 불필요                               │
│  ├─ `knowledge-mcp login` 으로 발급받은 디바이스 Bearer 토큰 저장       │
│  └─ `find`, `status`, `sync`, `serve` → Main PC로 즉시 프록시 (Fail-Fast)│
└─────────────────────────────────────────────────────────────────────────┘
```

| 항목 | 집 환경 (`.env.home`) | 사내 환경 (`.env.company`) | 경량 Sub PC (`.env.sub`) |
| :--- | :--- | :--- | :--- |
| **`KNOWLEDGE_NODE_ROLE`** | `main` | `main` | `sub` |
| **네트워크 경로** | Tailscale 가상 NIC (`100.64.0.0/10`) | 사내 LAN 대역 (예: `192.168.10.0/24`) | Main PC URL로 HTTP/MCP 요청 |
| **공유기 포트포워딩** | 불필요 | 불필요 | 해당 없음 |
| **Tailscale 코드 의존성** | 없음 (OS 가상 NIC로만 취급) | 없음 | 없음 |
| **필수 로컬 리소스** | Vault, Qdrant, Python/GPU | Vault, Qdrant, Python/GPU(또는 CPU) | `knowledge-mcp` CLI만 필요 (Vault/Qdrant/GPU 불필요) |
| **부팅 시 NIC 바인드 재시도** | `60`초 권장 (Tailscale 서비스 기동 대기) | `30`초 권장 | 해당 없음 |

---

## 2. 환경 프로파일(`.env.*`) 사용법 및 자동 시작(`--on-logon`)

저장소 루트에는 복사해서 바로 쓸 수 있는 템플릿이 제공됩니다. 실제 비밀번호·토큰·개인 경로를 담는 `.env.home`, `.env.company`, `.env.sub` 파일은 `.gitignore`에 의해 Git 추적에서 자동 제외됩니다.

- `.env.home.example` → `.env.home` (집 Main PC용)
- `.env.company.example` → `.env.company` (사내 Main 서버용)
- `.env.sub.example` → `.env.sub` (Sub PC / 노트북용)

### 2.1 프로파일 지정 방법 (2가지)

1. **`--env-file` CLI 옵션(권장)**:
   ```powershell
   .\.venv\Scripts\knowledge-mcp.exe --env-file .env.home daemon start
   .\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub find "프로젝트 회고" --text
   ```
2. **`KNOWLEDGE_ENV_FILE` 환경변수**:
   ```powershell
   $env:KNOWLEDGE_ENV_FILE = "C:\Path\To\obsidian-knowledge-mcp\.env.home"
   .\.venv\Scripts\knowledge-mcp.exe daemon status
   ```

### 2.2 OS 사용자 서비스 등록 시 `--env-file` 보존

`--env-file`을 지정하여 `daemon install`을 실행하면, **Windows 작업 스케줄러**(`ObsidianKnowledgeDaemon`), **Linux `systemd --user`**, **macOS `launchd`**에 절대 경로로 해석된 `--env-file` 인자가 함께 등록됩니다. 백그라운드 자식 프로세스에도 `KNOWLEDGE_ENV_FILE`이 상속됩니다.

```powershell
# 집 Main PC 부팅/로그인 시 .env.home 프로파일로 자동 시작 등록
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.home daemon install --on-logon

# 등록 상태 확인 및 해제
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.home daemon status
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.home daemon uninstall
```

---

## 3. 부팅 시 NIC 바인드 재시도 (`KNOWLEDGE_BIND_RETRY_SECONDS`)

Tailscale 가상 NIC나 사내 DHCP/LAN 인터페이스는 OS 로그인 직후 몇 초~수십 초 늦게 IP가 할당될 수 있습니다.

- `KNOWLEDGE_DAEMON_BIND_HOST`가 루프백(`127.0.0.1`, `localhost`, `::1`)이나 와일드카드(`0.0.0.0`, `::`)가 아닌 **특정 NIC IP**일 때, 데몬은 리스너 기동 전 `wait_for_bind_address()`로 바인드 가능 여부를 확인합니다.
- **`EADDRNOTAVAIL` / Windows `WSAEADDRNOTAVAIL` (`10049`)**: NIC IP가 아직 준비되지 않은 상태이므로 `KNOWLEDGE_BIND_RETRY_INTERVAL`(기본 `2.0`초) 간격으로 최대 `KNOWLEDGE_BIND_RETRY_SECONDS`(기본 `60`초)까지 재시도합니다. 대기 중 `daemon.log`에는 이벤트 코드 `daemon_bind_waiting`이 기록됩니다.
- **`EADDRINUSE` (포트 충돌)**: 이미 다른 프로세스가 포트 `28765`를 점유 중이면 재시도하지 않고 **즉시 실패(Fail-Fast)** 합니다.

---

## 4. Windows 방화벽 설정 가이드 (`0.0.0.0` 바인드 및 광범위 허용 규칙 점검)

특정 NIC IP(`100.64.0.10` 또는 `192.168.10.50`)에 직접 바인드하는 것이 1차 방어선이지만, **`0.0.0.0`에 바인드하거나** Windows가 Python 실행 시 자동으로 만든 광범위 허용 규칙이 남아 있는 경우를 대비해 반드시 방화벽 규칙을 점검해야 합니다.

> [!WARNING]
> **Windows `python.exe` / `pythonw.exe` 자동 허용 규칙 주의**
> Windows Defender 방화벽 팝업에서 "액세스 허용"을 누르면 **모든 포트·모든 원격 IP**를 여는 `python.exe` 인바운드 규칙이 자동 생성될 수 있습니다. 데몬을 비루프백으로 열기 전에 기존 규칙을 반드시 확인하고, 불필요하게 광범위한 `Allow` 규칙은 비활성화/삭제하세요.

### 4.1 기존 포트 28765 및 Python 인바운드 규칙 점검

관리자 권한 PowerShell에서 실행합니다:

```powershell
# 1) TCP 28765 포트를 대상으로 하는 기존 방화벽 규칙 조회
Get-NetFirewallPortFilter | Where-Object { $_.LocalPort -eq '28765' } | Get-NetFirewallRule |
  Format-Table Name, DisplayName, Enabled, Direction, Action, Profile

# 2) python.exe / pythonw.exe 에 대한 자동 생성 인바운드 허용 규칙 조회
Get-NetFirewallApplicationFilter | Where-Object { $_.Program -like '*python*' } | Get-NetFirewallRule |
  Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Allow' } |
  Format-Table Name, DisplayName, Enabled, Profile
```

### 4.2 집 환경: Tailscale CGNAT(`100.64.0.0/10`)만 허용

공유기 포트포워딩은 열지 않으며, Tailscale 대역에서만 TCP `28765` 인바운드를 허용합니다:

```powershell
New-NetFirewallRule `
  -DisplayName "Obsidian Knowledge MCP (Tailscale Only)" `
  -Direction Inbound `
  -Action Allow `
  -Protocol TCP `
  -LocalPort 28765 `
  -RemoteAddress 100.64.0.0/10 `
  -Profile Any
```

### 4.3 사내 환경: 사내 LAN 서브넷만 허용

사내 서버가 속한 내부 서브넷(예: `192.168.10.0/24`)과 `Private,Domain` 프로필에서만 접근을 허용합니다 (`Public` 프로필 차단):

```powershell
New-NetFirewallRule `
  -DisplayName "Obsidian Knowledge MCP (Company LAN Only)" `
  -Direction Inbound `
  -Action Allow `
  -Protocol TCP `
  -LocalPort 28765 `
  -RemoteAddress 192.168.10.0/24 `
  -Profile Private,Domain
```

---

## 5. 인증 및 웹 대시보드(`/dashboard`) 수명주기

### 5.1 Fail-Closed 인증 정책

- 데몬이 `127.0.0.1`/`localhost`/`::1`이 아닌 주소에 바인드할 때는 **비밀번호(`auth set-password`) 또는 `KNOWLEDGE_API_TOKEN`이 설정되어 있지 않으면 기동 자체를 거부**합니다.
- `/health`, `/dashboard`(HTML 로그인 UI), `/api/auth/login`, `/api/auth/logout`을 제외한 모든 경로(`/mcp`, `/api/find`, `/api/status`, `/api/sync`, `/api/admin/*`)는 유효한 **Bearer 토큰**(`kmcp_...`) 또는 **서명된 세션 쿠키**를 요구하며, 미인증 요청에는 HTTP `401 Unauthorized`(`www-authenticate: Bearer`)를 반환합니다.
- `/api/auth/login`에는 IP 기반 레이트 리미터(연속 실패 시 `429 rate_limited` + `Retry-After`)가 적용됩니다.

### 5.2 Main PC 초기 설정 및 토큰 관리

```powershell
# 1) 관리자 비밀번호 설정 (scrypt 해시 저장 + local-main Bearer 토큰 자동 발급)
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.home auth set-password

# 2) 백그라운드 데몬 시작 (비루프백 바인드 + 인증 활성화)
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.home daemon start

# 3) 발급된 디바이스 토큰 목록 조회 및 개별 폐기
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.home auth tokens
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.home auth revoke <token_id>
```

### 5.3 Sub PC 로그인 및 MCP/CLI 사용

`KNOWLEDGE_NODE_ROLE=sub` 환경에서는 로컬 Vault, Qdrant, GPU, 임베딩 모델이 전혀 필요하지 않습니다. `daemon`, `index`, `rebuild`, `backfill-embedding-text`, `auth` 같은 Main 전용 명령은 `sub` 모드에서 차단됩니다.

```powershell
# 1) Sub PC에서 최초 1회 로그인 (디바이스별 고유 Bearer 토큰 발급 후 .knowledge/auth-client.json 저장)
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub login --label home-laptop
# 또는 URL을 직접 지정:
# .\.venv\Scripts\knowledge-mcp.exe login http://100.64.0.10:28765 --label home-laptop

# 2) 원격 데몬 검색 / 상태 확인 / 동기화
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub find "테스트" --text
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub status --text
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub sync

# 3) 로그아웃 (로컬에 저장된 해당 URL의 자격증명 삭제)
.\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub logout
```

MCP 클라이언트(Codex, Claude Code 등)를 Sub PC에서 연결할 때는 `serve` 명령에 `.env.sub`를 연결합니다:

```toml
[mcp_servers.obsidian_knowledge]
command = "C:\\Path\\To\\obsidian-knowledge-mcp\\.venv\\Scripts\\knowledge-mcp.exe"
args = ["--env-file", "C:\\Path\\To\\obsidian-knowledge-mcp\\.env.sub", "serve", "--client", "codex"]
startup_timeout_sec = 60
```

> [!TIP]
> 비대화형(headless/CI) 클라이언트에서는 `login` 대신 `.env`의 `KNOWLEDGE_API_TOKEN`을 사용할 수 있지만, 일반 대화형 PC에서는 평문 토큰을 `.env`에 두지 않고 `knowledge-mcp login`으로 디바이스별 토큰을 발급·관리하는 것을 권장합니다.

### 5.4 내장 웹 대시보드 (`http://<main-ip>:28765/dashboard`)

Main PC 데몬은 별도 프론트엔드 빌드나 Node.js 없이 경량 내장 웹 대시보드를 제공합니다.

- **세션 로그인**: `auth set-password`로 설정한 비밀번호로 로그인하면 `HttpOnly`, `SameSite=Strict` 서명 쿠키가 발급됩니다.
- **인덱스 및 데몬 상태 모니터링**: 현재 상태(`starting` / `indexing` / `ready` / `error`), `node_role`, `bind_host`, `allowed_hosts`, 모델 정밀도·포인트 수 확인 및 수동 `Sync Now` 트리거가 가능합니다.
- **디바이스 토큰 관리**: 발급된 각 클라이언트(`label`, `created_at`, `last_used_at`)를 확인하고 분실·교체된 기기의 토큰만 개별 폐기(`Revoke`)할 수 있습니다.
- **Opt-In 로그 토글 및 실시간 로그 뷰어**: Query Log / Error Trace Log 활성화 상태를 대시보드에서 켜고 끌 수 있으며(`.knowledge/runtime-settings.json`에 영구 저장되어 데몬 재시작 후에도 유지), 최근 로그를 브라우저에서 바로 열람할 수 있습니다.

---

## 6. Opt-In 로깅 프라이버시 모델

기본값(`false`)에서는 **어떠한 검색어 원문이나 예외 트레이스백도 디스크에 남지 않습니다.** 디버깅이나 운영 관측이 필요할 때만 `.env` 또는 `/dashboard`에서 명시적으로 켤 수 있습니다.

| 저장소 / 파일 | 기본 상태 | 기록 내용 | 상한 및 회전 |
| :--- | :--- | :--- | :--- |
| **`.knowledge/state.sqlite3`** | 항상 활성 | 질의 시각, 지연 시간, 결과 수, 리랭크 여부, 안정 오류 코드 (원문·경로·본문 절대 미기록) | 30일 / 10,000행 |
| **`.knowledge/daemon.log`** | 항상 활성 | 시각, 심각도, 고정 `event_code` (원문·스택 트레이스·경로 폐기) | 1 MiB × 3 백업 |
| **`.knowledge/query.jsonl`** | **Opt-In (`false`)** | 타임스탬프, `client_label`, `token_id`, `transport`, 검색어·필터, 결과 수, 지연 시간 | `KNOWLEDGE_QUERY_LOG_MAX_BYTES` (5 MiB) × 3 백업 |
| **`.knowledge/error-trace.log`** | **Opt-In (`false`)** | 타임스탬프, `operation`, `client_label`, `path`, 예외 트레이스백 | `KNOWLEDGE_ERROR_TRACE_LOG_MAX_BYTES` (2 MiB) × 3 백업 |

- **자동 비밀 마스킹**: Opt-In 로그가 켜져 있더라도 `Authorization:` 헤더, `Bearer ...`, `kmcp_...` 토큰, JSON `"password"` 필드는 디스크 기록 전 `[REDACTED]`로 자동 치환됩니다.
- **핵심 불변량 유지**: Opt-In 로그를 켜더라도 `state.sqlite3`와 `daemon.log`에는 여전히 검색어 원문이나 트레이스백이 절대 기록되지 않습니다.

---

## 7. 3분 교차 PC 스모크 테스트 체크리스트

Main PC와 Sub PC 연결을 마친 뒤 아래 순서로 3분 안에 전체 동작을 검증하세요:

1. **Main PC — 비밀번호 및 데몬 기동 확인**
   ```powershell
   .\.venv\Scripts\knowledge-mcp.exe --env-file .env.home auth set-password
   .\.venv\Scripts\knowledge-mcp.exe --env-file .env.home daemon start
   .\.venv\Scripts\knowledge-mcp.exe --env-file .env.home status --text
   ```
   - `ready` 상태와 Qdrant 포인트 수가 정상 출력되는지 확인합니다.
2. **Main PC — 방화벽 및 `/health` 확인**
   - `http://<main-ip>:28765/health` 접속 시 HTTP 200 JSON 응답이 오는지 확인합니다.
   - 미인증 상태로 `http://<main-ip>:28765/api/status` 요청 시 HTTP `401`이 반환되는지 확인합니다.
3. **Sub PC — 원격 로그인 및 검색 확인**
   ```powershell
   .\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub login --label smoke-test
   .\.venv\Scripts\knowledge-mcp.exe --env-file .env.sub find "테스트" --text
   ```
   - 검색 결과가 정상 반환되면 성공입니다.
4. **브라우저 — 대시보드 검증**
   - `http://<main-ip>:28765/dashboard`에서 비밀번호로 로그인 후, Tokens 목록에 `smoke-test` 토큰이 표시되는지 확인하고 필요 시 `Revoke` 후 Sub PC에서 `401` 차단을 확인합니다.
5. **Opt-In 로그 토글 확인 (선택)**
   - 대시보드에서 Query Log를 잠깐 켠 뒤 Sub PC에서 1회 검색하고 로그 뷰어에 `smoke-test`가 표시되는지 확인한 뒤 다시 끕니다.
