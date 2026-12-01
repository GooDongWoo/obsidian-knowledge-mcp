# `document_type` 외부화 및 크로스 플랫폼 데몬 수명주기·OS 서비스 설계

**작성일:** 2026-12-02  
**대상 저장소:** `obsidian-knowledge-mcp`  
**관련 이슈 출처:** 2026-11-30 사내 Windows 실전 점검 (일기 및 로드맵 Known Issue 1.5)

---

## 1. 배경 및 문제 정의

사내 PC(`Windows`)에서 타인·관리자와 공유 가능한 CLI 기반 RAG 운용을 점검하는 과정에서 두 가지 구조적 문제가 확인되었다.

### 문제 1: `document_type` 분류의 개인 볼트 종속성
1. 프로젝트 루트의 `.knowledge-types.yaml`이 git에 추적되어 있어 작성자 개인 볼트 규칙(`10_Daily/**`, `*브레인스토밍*`, `*수상*`, `*경험*`)이 저장소에 고정되어 있다. 타인이 저장소를 클론해 사용하면 대부분 `other`로 분류되며, 직접 수정하면 매번 git 충돌이 발생한다.
2. `src/knowledge_mcp/documents.py`의 `_document_type()`에 한국어 키워드 5개(`브레인스토밍`, `아이디어`, `수상`, `상장`, `경험`) 추론이 하드코딩되어 있어 `.knowledge-types.yaml`을 비워도 강제 개입된다.
3. `docs/metadata-and-configuration.md`의 `.knowledge-types.yaml` 예시(`rules: [...]`)가 실제 파서(`types: {...}`)와 불일치한다.

### 문제 2: Windows 에이전트 단발성 셸에서 CLI 실행 시 1쿼리 후 데몬 종료
1. AI 에이전트(Antigravity, Codex, Claude Code 등)가 단발성 셸 명령으로 `knowledge-mcp find "..."`를 호출하면 호스트가 해당 명령을 **Windows Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`)**로 감싸 실행한다.
2. `find`가 데몬 미실행을 감지해 `auto_start=True`로 `pythonw.exe` 데몬과 `qdrant.exe`를 자식 프로세스로 띄운 뒤 1회 검색 결과를 반환하고 종료(exit 0)하면, 호스트가 Job Object를 닫으며 자식 프로세스 트리(데몬 + Qdrant)를 통째로 강제 종료한다.
3. 현재 `daemon.py`는 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`만 사용하고 `qdrant_process.py`는 `CREATE_NO_WINDOW`만 사용하며, 부모 Job이 `JOB_OBJECT_LIMIT_BREAKAWAY_OK`를 차단하는 샌드박스에서는 단순 `Popen` 플래그만으로 Job 탈출이 보장되지 않는다.
4. Windows 전용 임시 해결책이 아니라 Windows / Linux / macOS 크로스 플랫폼 환경에서 일관되게 동작해야 하며, 온디맨드 기동 후 유휴 상태에서 모델 메모리(~4.6GB)를 자동 반환할 수 있는 선택적 Idle Timeout도 필요하다.

---

## 2. 확정 설계 및 글로벌 불변 제약

### 2.1 이슈 1: `document_type` 외부화 (`.env` / `.env.example` 동일 패턴)
- **단일 설정 파일 유지**: `.knowledge-types.yaml`을 `.gitignore`에 추가하고 `git rm --cached`로 추적만 해제한다(기존 로컬 파일 보존). 범용 템플릿 `.knowledge-types.yaml.example`을 실제 파서 스키마(`types: {name: {paths: [...]}}`) 기준으로 git에 커밋한다.
- **`.env.example` 안내**: `.env.example` 하단에 `.knowledge-types.yaml.example` 복사 안내 주석 1줄을 추가한다.
- **하드코딩 제거**: `documents.py`의 `_document_type()`에서 한국어 키워드 5개 추론 루프를 완전히 제거한다.
- **분류 우선순위 (동적 `type:` 미인식)**:
  1. Frontmatter / Sidecar YAML의 명시적 `document_type` 키 (`"frontmatter"` / `"sidecar"`)
  2. 프로젝트 루트 `.knowledge-types.yaml`의 `types.<name>.paths` gitwildmatch 규칙 (`"path_rule"`)
  3. 기본값 `"other"` (`"fallback"`)
- **기존 증분 색인 해시 유지**: `indexer.py`의 `_metadata_inputs()`가 `.knowledge-types.yaml`의 SHA-256 해시를 그대로 `classification_hash`에 포함하므로, 파일 수정 후 데몬 재기동 없이 `knowledge-mcp sync`만으로 자동 재색인이 동작한다.
- **문서·스킬 정합성**: `docs/metadata-and-configuration.md`의 잘못된 `rules:` 예시를 실제 `types:` 스키마로 수정하고, `.agents/skills/querying-obsidian-knowledge/SKILL.md`의 `document_type` 설명을 사용자 설정 기반으로 갱신한다.

### 2.2 이슈 2: 2계층 크로스 플랫폼 데몬 수명주기 및 OS 사용자 서비스

#### Layer 1 — 무설치 기본 스폰 격리 (모든 OS)
- `src/knowledge_mcp/service.py`에 표준 라이브러리 전용 `spawn_detached(...) -> SpawnResult` 공통 헬퍼를 두고 `daemon.py`와 `qdrant_process.py`가 모두 사용한다.
- **Windows (`win32`)**:
  - `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB`으로 `subprocess.Popen`을 먼저 시도한다.
  - 부모 Job Object가 breakaway를 거부(`PermissionError` / `OSError`)하면 `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`으로 즉시 안전 폴백하고 `SpawnResult.broke_away = False`를 반환한다.
  - `daemon.py`에서 `broke_away is False`로 폴백한 경우, `sys.stderr`에 1줄 안내(`Note: daemon started inside caller job; run 'knowledge-mcp daemon install' for persistent background survival.`)를 출력한다(`stdout` JSON 계약 보존).
- **Linux / macOS (POSIX)**: `start_new_session=True`를 유지한다(`broke_away = True`).

#### Layer 2 — 크로스 플랫폼 OS 사용자 서비스 매니저 (관리자/root 권한 불필요)
- `src/knowledge_mcp/service.py`에 표준 라이브러리만 사용하는 3대 OS 백엔드를 구현한다.
- **CLI 명령어**:
  - `knowledge-mcp daemon install [--on-demand | --on-logon]` (기본 `--on-demand`)
  - `knowledge-mcp daemon uninstall`
  - `knowledge-mcp daemon status` (데몬 실행 상태 + OS 서비스 설치 여부·모드·백엔드 표시)
- **OS별 백엔드 명세**:

| OS | 백엔드 | 서비스 식별자 / 경로 | `--on-demand` | `--on-logon` | 핵심 안전 설정 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Windows** | Task Scheduler (`schtasks`) | `ObsidianKnowledgeDaemon` (비기본 포트는 `-<port>`) | `<Triggers />` + `schtasks /Run` | `<LogonTrigger>` 포함 | UTF-16LE XML, `ExecutionTimeLimit=PT0S`(72시간 강제종료 방지), `DisallowStartIfOnBatteries=false`, `StopIfGoingOnBatteries=false`, `MultipleInstancesPolicy=IgnoreNew`, `pythonw.exe`, `WorkingDirectory=project_root` |
| **Linux** | `systemd --user` | `~/.config/systemd/user/obsidian-knowledge-daemon.service` (비기본 포트는 `-<port>.service`) | unit 생성 + `daemon-reload` + `disable`, 기동 시 `systemctl --user start` | `systemctl --user enable` | `Type=simple`, `Restart=no`, `WorkingDirectory=project_root`, `Environment=KNOWLEDGE_DAEMON_BACKGROUND=1` |
| **macOS** | `launchd` LaunchAgent | `~/Library/LaunchAgents/com.obsidian-knowledge.daemon.plist` (비기본 포트는 `.p<port>.plist`) | `RunAtLoad=False` + `launchctl bootstrap`, 기동 시 `launchctl kickstart` | `RunAtLoad=True` + `launchctl bootstrap` | `KeepAlive=False`, `WorkingDirectory=project_root`, `EnvironmentVariables={"KNOWLEDGE_DAEMON_BACKGROUND": "1"}` |

- **자동 연동 흐름**:
  - `start_daemon_process()` (락 내부 `_start_daemon_locked()`):
    1. OS 서비스가 설치되어 있으면 `service.start()`로 기동을 위임(에이전트 셸 Job/cgroup 밖에서 독립 기동)하고 `/health`를 폴링 대기한다.
    2. OS 서비스가 미설치이거나 `service.start()` 호출이 실패하면 Layer 1 `spawn_detached()`로 자동 폴백한다.
  - `stop_daemon_process()`:
    - OS 서비스가 설치되어 있으면 `service.stop()`을 먼저 시도(best-effort)하고, 기존 PID 종료 및 `/health` 종료 대기 + `daemon.pid` 정리를 수행한다.

#### 유휴 자동 종료 (`KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`)
- `Settings.daemon_idle_timeout_minutes: int = 0` (`>= 0` 정수 검증, `0`은 비활성).
- `.env.example`에 `# KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES=60` 주석 예시를 제공한다.
- **활동 추적**: 순수 ASGI 미들웨어 `_IdleActivityMiddleware`가 `/health`를 제외한 모든 HTTP 요청(`/mcp`, `/api/*`)의 진입·종료 시 `runtime.active_requests`를 증감하고 `runtime.last_activity`를 갱신한다.
- **안전한 유휴 판단**: `_DaemonRuntime.lifespan()` 백그라운드 워치독이 `timeout > 0`일 때 주기적으로 점검하며, 아래 조건을 **모두** 만족할 때만 종료를 트리거한다:
  - `not self.stopping`
  - `self.active_requests == 0`
  - `not self.sync_tasks`
  - `self.status["state"] not in {"starting", "indexing"}`
  - `time.monotonic() - self.last_activity >= idle_timeout_seconds`
- **정상 종료(Graceful Shutdown) 및 PID 정리 보장**:
  - 이벤트 코드 `"daemon_idle_shutdown"`만 기록한다(민감 정보 무출력).
  - `_run_daemon()`에서 `mcp.run(...)` 진입 전 `SIGTERM`에 무해한 핸들러를 설치하고 `finally`에서 복원한다. 워치독이 `signal.raise_signal(signal.SIGTERM)`을 호출하면 Uvicorn `capture_signals()`가 `should_exit = True`로 정상 종료·`lifespan` 클린업(Qdrant 클라이언트 종료)을 수행한 뒤 `SIGTERM`을 재발생시켜도 프로세스가 비정상 종료되지 않고 `finally: cleanup_pid()` 및 종료 코드 `0`으로 빠져나온다.
  - OS 서비스가 `Restart=no` / `KeepAlive=False`로 설정되어 있으므로 유휴 종료 후 자동 재기동 루프가 발생하지 않으며, 다음 `find`/`sync` 호출 시 온디맨드로 다시 기동된다.

---

## 3. 글로벌 제약 조건

1. **표준 라이브러리 전용 클라이언트/서비스 계층**: `knowledge_mcp.cli`, `knowledge_mcp.daemon`, `knowledge_mcp.daemon_client`, `knowledge_mcp.service`, `knowledge_mcp.qdrant_process` import 시 `torch`, `onnxruntime`, `fastembed`, `sentence_transformers`, `fastmcp`, `mcp`, `pydantic`, `starlette`, `httpx2`가 로드되지 않아야 한다.
2. **프라이버시 유지**: `daemon.log`에는 허용된 `_EVENT_CODES`만 출력하며 경로·질의·예외 원문을 기록하지 않는다.
3. **기존 계약 100% 보존**: 기존 `/mcp`, `/api/*`, `/health`, `serve`, `find`, `status`, `sync`, `daemon start|stop|status|run`, `index`, `rebuild`, `backfill-embedding-text` 인터페이스 및 종료 코드(`0`–`4`)를 깨뜨리지 않는다.
4. **크로스 플랫폼 CI 호환**: Windows(`windows-latest`)와 Linux(`ubuntu-latest`) CI 매트릭스에서 모든 신규·기존 단위 테스트가 100% 통과해야 하며, macOS `launchd` 백엔드 역시 플랫폼 비의존 단위 테스트로 검증한다.
