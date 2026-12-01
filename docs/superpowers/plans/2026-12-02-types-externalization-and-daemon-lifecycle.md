# `document_type` 외부화 및 크로스 플랫폼 데몬 수명주기·OS 서비스 구현 계획

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** `.knowledge-types.yaml`을 gitignore 기반 사용자 설정으로 전환하고 코드 내 한국어 키워드 하드코딩을 제거하는 동시에, Windows/Linux/macOS 3대 OS에서 에이전트 단발성 셸 종료 이후에도 데몬이 생존하도록 2계층 프로세스 격리·OS 사용자 서비스(`daemon install/uninstall`)·선택적 유휴 자동 종료(`KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`)를 구현한다.

**Architecture:** 이슈 1은 기존 `.knowledge-types.yaml` 파서와 `indexer.py`의 파일 해시 기반 재색인 구조를 유지한 채 `.env`/`.env.example`과 동일한 `.gitignore` + `.knowledge-types.yaml.example` 패턴으로 정리하고 `documents.py`의 하드코딩 추론을 제거한다. 이슈 2는 표준 라이브러리 전용 모듈 `src/knowledge_mcp/service.py`에 Layer 1 공통 격리 스폰(`spawn_detached`)과 Layer 2 3대 OS 사용자 서비스 백엔드(`WindowsTaskService`, `SystemdUserService`, `LaunchdUserService`)를 구현해 `daemon.py`·`qdrant_process.py`·`cli.py`에 연동하고, `daemon.py`의 `_DaemonRuntime`에 순수 ASGI 활동 추적 미들웨어와 안전한 유휴 종료 워치독을 추가한다.

**Tech Stack:** Python 3.11+ stdlib (`subprocess`, `signal`, `plistlib`, `xml.etree.ElementTree`, `dataclasses`, `argparse`, `asyncio`), FastMCP 4.0.10 / Starlette (`Middleware`), Uvicorn, pytest + anyio + httpx2.

**Spec:** [docs/superpowers/specs/2026-12-02-types-externalization-and-daemon-lifecycle-design.md](../specs/2026-12-02-types-externalization-and-daemon-lifecycle-design.md)

## Global Constraints

- `knowledge_mcp.cli`, `knowledge_mcp.daemon`, `knowledge_mcp.daemon_client`, `knowledge_mcp.service`, `knowledge_mcp.qdrant_process` import 시 `torch`, `onnxruntime`, `fastembed`, `sentence_transformers`, `fastmcp`, `mcp`, `pydantic`, `starlette`, `httpx2`가 로드되지 않아야 한다.
- `daemon.log`에는 `_EVENT_CODES` 허용 이벤트 코드만 기록하며 경로·질의·예외 원문을 남기지 않는다.
- 기존 `/mcp`, `/api/find`, `/api/status`, `/api/sync`, `/health`, `serve`, `find`, `status`, `sync`, `daemon start|stop|status|run`, `index`, `rebuild`, `backfill-embedding-text` 인터페이스와 종료 코드(`0`–`4`)를 100% 보존한다.
- Frontmatter는 명시적 `document_type:` 키만 인식하며 `type:` 키를 동적 스키마로 읽지 않는다.
- `daemon install` 기본 모드는 `--on-demand`(OS 로그인 시 0MB, 첫 호출 시 OS 서비스 매니저가 에이전트 Job/cgroup 밖에서 기동)이며 `--on-logon` 플래그로 로그인 자동 기동을 선택할 수 있다.
- `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES` 기본값은 `0`(비활성)이며, `> 0`일 때도 `bootstrap`·`sync`·진행 중 요청이 있을 때는 절대 종료하지 않고 `/health`는 유휴 타이머를 리셋하지 않는다.
- Windows(`windows-latest`)와 Linux(`ubuntu-latest`) CI 매트릭스 및 macOS 백엔드 단위 테스트가 100% 통과해야 한다.

---

## File Map

| 파일 | 작업 | 책임 |
| :--- | :--- | :--- |
| `.gitignore` | 수정 | `.knowledge-types.yaml` 추적 제외 추가 |
| `.knowledge-types.yaml` | `git rm --cached` | 로컬 파일은 보존하고 git 인덱스에서만 제거 |
| `.knowledge-types.yaml.example` | 신규 | 실제 `types: {name: {paths: [...]}}` 스키마 기준 범용 예시 템플릿 |
| `.env.example` | 수정 | `.knowledge-types.yaml.example` 안내 주석 및 `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES=60` 주석 추가 |
| `src/knowledge_mcp/documents.py` | 수정 | `_document_type()`의 한국어 키워드 5개 하드코딩 추론 제거 |
| `src/knowledge_mcp/config.py` | 수정 | `Settings.daemon_idle_timeout_minutes: int = 0` 필드·검증·환경변수 로딩 추가 |
| `src/knowledge_mcp/service.py` | 신규 | stdlib 전용 Layer 1 `spawn_detached()` + Layer 2 3대 OS 사용자 서비스 백엔드(`WindowsTaskService`, `SystemdUserService`, `LaunchdUserService`) |
| `src/knowledge_mcp/qdrant_process.py` | 수정 | `_start_native()`가 `service.spawn_detached()`를 사용하도록 통일 |
| `src/knowledge_mcp/daemon.py` | 수정 | Layer 1/2 데몬 기동·중지 연동, `pythonw` 무콘솔 안전 로깅(`--background`), `_IdleActivityMiddleware`, 유휴 종료 워치독, 안전한 `SIGTERM` 종료·PID 정리 |
| `src/knowledge_mcp/server.py` | 수정 | `KnowledgeApplication`(`slots=True`)에 `daemon_runtime: Any = None` 필드 추가 |
| `src/knowledge_mcp/cli.py` | 수정 | `daemon install [--on-demand|--on-logon]`, `daemon uninstall`, `daemon run --background` 추가 및 `daemon status` 서비스 상태 출력 보강 |
| `tests/test_documents.py` | 수정 | 하드코딩 키워드 추론 제거 및 미매칭 `other` 폴백 검증 |
| `tests/test_service.py` | 신규 | Layer 1 breakaway/폴백 + Windows/Linux/macOS 3대 OS 서비스 단위 테스트 + stdlib 전용 import 검증 |
| `tests/test_qdrant_storage.py` | 수정 | Windows `spawn_detached` 플래그(breakaway + 폴백) 검증 추가 |
| `tests/test_config.py` | 수정 | `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES` 파싱·음수/비정수 거부 검증 추가 |
| `tests/test_daemon.py` | 수정 | Windows breakaway/폴백, OS 서비스 우선 위임/폴백, Idle Timeout 워치독·미들웨어·정상 종료 검증 추가 |
| `tests/test_cli_paths.py` | 수정 | `daemon install/uninstall/status` CLI 파싱·디스패치 및 지연 import 격리에 `knowledge_mcp.service` 포함 |
| `docs/metadata-and-configuration.md` | 수정 | `.knowledge-types.yaml` 스키마 예시(`rules:` → `types:`) 수정 및 `.knowledge-types.yaml.example` 복사 절차 안내 |
| `.agents/skills/querying-obsidian-knowledge/SKILL.md` | 수정 | `document_type` 설명 갱신 및 `daemon install` 안내 추가 |
| `README.md` | 수정 | `.knowledge-types.yaml.example`, `daemon install/uninstall`, `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES` 문서화 |
| `docs/user-guide-ko.md` | 수정 | 한국어 가이드에 크로스 플랫폼 데몬 서비스 설치(`--on-demand`/`--on-logon`) 및 유휴 자동 종료 운영법 추가 |

---

### Task 1: `document_type` 외부화 (`.knowledge-types.yaml` gitignore + `.example`) 및 코드 하드코딩 제거

**Files:**
- Modify: `.gitignore:1-16`
- Create: `.knowledge-types.yaml.example`
- Modify: `.env.example:70-74`
- Modify: `src/knowledge_mcp/documents.py:477-495`
- Modify: `tests/test_documents.py:121-144`
- Modify: `docs/metadata-and-configuration.md:93-112`
- Modify: `.agents/skills/querying-obsidian-knowledge/SKILL.md:72-74`

**Interfaces:**
- Consumes: `parse_source(path: Path, settings: Settings) -> SourceDocument` (`src/knowledge_mcp/documents.py`)
- Produces:
  - `_document_type(metadata: dict[str, Any], metadata_source: str, relative_path: str, root: Path) -> tuple[str, str]` returning only `("frontmatter"|"sidecar"|"path_rule"|"fallback")` (no `"inference"` branch)
  - `.knowledge-types.yaml.example` template using `types: {<name>: {paths: [...]}}`

- [ ] **Step 1: Write failing tests in `tests/test_documents.py`**

Replace lines 121-143 in `tests/test_documents.py` so that:
1. A configured `.knowledge-types.yaml` rule matches paths as `"path_rule"`.
2. Without `.knowledge-types.yaml` (or when no pattern matches), Korean filenames like `수상-notes.txt` or `경험-log.md` are NOT hardcoded-inferred and cleanly fall back to `("other", "fallback")`.
3. Frontmatter `type:` key is NOT dynamically treated as `document_type` (only explicit `document_type:` is used).

```python
def test_configured_path_rule_classifies_document_type(settings):
    source = settings.vault_root / "10_Daily" / "entry.txt"
    source.parent.mkdir(parents=True)
    source.write_text("Daily note", encoding="utf-8")
    (settings.project_root / ".knowledge-types.yaml").write_text(
        "types:\n  diary:\n    paths:\n      - '10_Daily/**'\n", encoding="utf-8"
    )

    doc = parse_source(source, settings)

    assert doc.document_type == "diary"
    assert doc.document_type_source == "path_rule"


def test_unconfigured_korean_filename_falls_back_to_other_without_hardcoded_inference(settings):
    for name in ("수상-notes.txt", "경험-retro.txt", "아이디어-memo.txt", "브레인스토밍.txt"):
        source = settings.vault_root / name
        source.write_text("Unconfigured note", encoding="utf-8")

        doc = parse_source(source, settings)

        assert doc.document_type == "other"
        assert doc.document_type_source == "fallback"


def test_frontmatter_generic_type_key_does_not_override_document_type(settings):
    source = settings.vault_root / "dashboard.md"
    source.write_text("---\ntype: project\n---\n\n# Dashboard\n\nBody text.\n", encoding="utf-8")

    doc = parse_source(source, settings)

    assert doc.document_type == "other"
    assert doc.document_type_source == "fallback"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_documents.py -k "unconfigured_korean_filename or configured_path_rule or frontmatter_generic_type" -v`  
Expected: `test_unconfigured_korean_filename_falls_back_to_other_without_hardcoded_inference` FAILS because `_document_type` currently returns `("award", "inference")`.

- [ ] **Step 3: Remove hardcoded Korean inference in `src/knowledge_mcp/documents.py`**

Update `_document_type` in `src/knowledge_mcp/documents.py:477-495`:

```python
def _document_type(
    metadata: dict[str, Any], metadata_source: str, relative_path: str, root: Path
) -> tuple[str, str]:
    explicit = metadata.get("document_type")
    if explicit:
        return str(explicit), metadata_source
    types_file = root / ".knowledge-types.yaml"
    if types_file.is_file():
        config = yaml.safe_load(types_file.read_text(encoding="utf-8")) or {}
        for name, details in (config.get("types") or {}).items():
            for pattern in (details or {}).get("paths", []):
                if pathspec.PathSpec.from_lines("gitwildmatch", [pattern]).match_file(relative_path):
                    return str(name), "path_rule"
    return "other", "fallback"
```

- [ ] **Step 4: Externalize `.knowledge-types.yaml`, add `.knowledge-types.yaml.example`, and update `.gitignore`, `.env.example`, and docs**

1. Create `.knowledge-types.yaml.example`:

```yaml
# Copy this file to .knowledge-types.yaml (git-ignored) and customize
# document_type classification rules for your own Vault structure.
# Patterns use gitignore-style gitwildmatch syntax relative to the Vault root.
# Frontmatter or sidecar YAML `document_type:` always takes precedence.
# Files that match no rule default to `other`.

types:
  diary:
    paths:
      - "Daily/**"
  project:
    paths:
      - "Projects/**"
  reference:
    paths:
      - "Resources/**"
  meeting:
    paths:
      - "**/*meeting*"
```

2. Update `.gitignore` (under `# Environment & Local Configuration`):

```gitignore
# Environment & Local Configuration
.env
.env.*
!.env.example
*.local
.knowledgeignore.local
.knowledge-types.yaml
```

3. Untrack the personal `.knowledge-types.yaml` while keeping the local file intact:

Run: `git rm --cached .knowledge-types.yaml`  
Verify: `Test-Path .knowledge-types.yaml` returns `True` and `git status -s` shows `D  .knowledge-types.yaml`.

4. Append 2 comment lines at the bottom of `.env.example`:

```dotenv
# (Optional) Customize document_type path rules by copying
# .knowledge-types.yaml.example to .knowledge-types.yaml (git-ignored).
```

5. Fix `docs/metadata-and-configuration.md:93-112` so the documented YAML matches the actual parser (`types: {name: {paths: [...]}}`) and explains copying `.knowledge-types.yaml.example`:

```markdown
## 4. 문서 유형 자동 분류 (`.knowledge-types.yaml`)

개별 파일마다 Frontmatter에 `document_type`을 일일이 적지 않아도, 특정 경로 패턴에 있는 파일에 기본 유형을 자동으로 부여할 수 있습니다.

- **설정 방법**: 프로젝트 루트의 `.knowledge-types.yaml.example`을 `.knowledge-types.yaml`(git 무시 파일)로 복사한 뒤 본인 볼트 구조에 맞게 수정합니다.
- **문법**: `gitwildmatch` 패턴을 사용하며, 위에서 아래로 첫 번째 매칭된 유형이 적용됩니다.
- **변경 반영**: `.knowledge-types.yaml` 해시는 증분 색인 시그니처에 포함되므로 파일 수정 후 데몬 재기동 없이 `knowledge-mcp sync`만 실행하면 변경된 분류가 자동 반영됩니다.

```yaml
types:
  diary:
    paths:
      - "Daily/**"
  project:
    paths:
      - "Projects/**"
  paper:
    paths:
      - "Research/Papers/**"
  meeting:
    paths:
      - "**/*meeting*"
```

- 파일 자체의 Frontmatter나 Sidecar YAML에 `document_type`이 지정되어 있으면 해당 값이 최우선 적용됩니다.
- 어떤 규칙에도 매칭되지 않은 파일은 기본값 `"other"`로 분류됩니다.
```

6. Update `.agents/skills/querying-obsidian-knowledge/SKILL.md:72-73`:

```markdown
- `document_type` (list[string] | null): Document type filter.
  - Matches explicit frontmatter/sidecar `document_type`, user-defined path rules in `.knowledge-types.yaml` (copied from `.knowledge-types.yaml.example`), or `"other"` when unmatched.
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_documents.py tests/test_indexer.py -v`  
Expected: PASS (all tests green).

- [ ] **Step 6: Commit**

```bash
git add .gitignore .knowledge-types.yaml.example .env.example src/knowledge_mcp/documents.py tests/test_documents.py docs/metadata-and-configuration.md .agents/skills/querying-obsidian-knowledge/SKILL.md
git commit -m "refactor(documents): externalize .knowledge-types.yaml and remove hardcoded Korean inference"
```

---

### Task 2: Layer 1 크로스 플랫폼 프로세스 격리 스폰 헬퍼 (`spawn_detached`) 및 `daemon.py`·`qdrant_process.py` 적용

**Files:**
- Create: `src/knowledge_mcp/service.py` (Layer 1: `SpawnResult`, `spawn_detached`)
- Modify: `src/knowledge_mcp/daemon.py:196-220`
- Modify: `src/knowledge_mcp/qdrant_process.py:75-82`
- Create: `tests/test_service.py` (Layer 1 unit tests + stdlib import isolation)
- Modify: `tests/test_daemon.py:124-160`
- Modify: `tests/test_qdrant_storage.py:56-76`

**Interfaces:**
- Consumes: Python stdlib `subprocess`, `sys`, `pathlib.Path`
- Produces:
  - `SpawnResult(process: subprocess.Popen[Any], broke_away: bool)` in `src/knowledge_mcp/service.py`
  - `spawn_detached(cmd: list[str], *, cwd: Path | str, env: dict[str, str], stdin: Any = subprocess.DEVNULL, stdout: Any = subprocess.DEVNULL, stderr: Any = subprocess.DEVNULL, close_fds: bool = True, platform: str | None = None) -> SpawnResult` in `src/knowledge_mcp/service.py`
  - `CREATE_BREAKAWAY_FROM_JOB = 0x01000000` constant in `src/knowledge_mcp/service.py`

- [ ] **Step 1: Write failing tests in `tests/test_service.py`, `tests/test_daemon.py`, and `tests/test_qdrant_storage.py`**

Create `tests/test_service.py`:

```python
"""Unit tests for stdlib-only detached process spawning and cross-platform OS services."""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import MagicMock

import pytest

from knowledge_mcp import service


def test_service_import_is_stdlib_only():
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, knowledge_mcp.service; "
            "heavy = {'torch', 'onnxruntime', 'fastembed', 'sentence_transformers', "
            "'fastmcp', 'mcp', 'pydantic', 'starlette', 'httpx2'}; "
            "assert not (heavy & sys.modules.keys())",
        ],
        check=True,
        timeout=30,
    )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows creationflags and STARTUPINFO")
def test_spawn_detached_windows_attempts_breakaway_first(tmp_path, monkeypatch):
    proc = MagicMock(pid=1234)
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = service.spawn_detached(["pythonw.exe", "-V"], cwd=tmp_path, env={"A": "1"}, platform="win32")

    assert result.process is proc
    assert result.broke_away is True
    assert len(calls) == 1
    expected_flags = (
        subprocess.CREATE_NO_WINDOW
        | subprocess.CREATE_NEW_PROCESS_GROUP
        | service.CREATE_BREAKAWAY_FROM_JOB
    )
    assert calls[0][1]["creationflags"] == expected_flags
    assert calls[0][1]["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW
    assert calls[0][1]["startupinfo"].wShowWindow == subprocess.SW_HIDE


@pytest.mark.skipif(sys.platform != "win32", reason="Windows creationflags fallback")
def test_spawn_detached_windows_falls_back_when_job_denies_breakaway(tmp_path, monkeypatch):
    proc = MagicMock(pid=5678)
    flags_seen = []

    def fake_popen(cmd, **kwargs):
        flags_seen.append(kwargs["creationflags"])
        if len(flags_seen) == 1:
            raise PermissionError(13, "Access is denied")
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = service.spawn_detached(["pythonw.exe", "-V"], cwd=tmp_path, env={"A": "1"}, platform="win32")

    assert result.process is proc
    assert result.broke_away is False
    base_flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    assert flags_seen == [base_flags | service.CREATE_BREAKAWAY_FROM_JOB, base_flags]


def test_spawn_detached_posix_uses_start_new_session(tmp_path, monkeypatch):
    proc = MagicMock(pid=4321)
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return proc

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    result = service.spawn_detached(["python3", "-V"], cwd=tmp_path, env={"A": "1"}, platform="linux")

    assert result.process is proc
    assert result.broke_away is True
    assert calls[0][1]["start_new_session"] is True
    assert "creationflags" not in calls[0][1]
```

Update `test_start_daemon_process_win32_headless` in `tests/test_daemon.py:124-144`:

```python
@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only headless process flags")
def test_start_daemon_process_win32_headless(settings):
    import subprocess
    from knowledge_mcp.service import CREATE_BREAKAWAY_FROM_JOB

    mock_proc = MagicMock()
    mock_proc.pid = 9999
    mock_proc.poll.return_value = None

    with patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("sys.platform", "win32"), \
         patch("pathlib.Path.is_file", return_value=True), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        start_daemon_process(settings, port=28765, timeout=5.0)
        assert mock_popen.called
        kwargs = mock_popen.call_args.kwargs
        assert kwargs["creationflags"] == (
            subprocess.CREATE_NO_WINDOW
            | subprocess.CREATE_NEW_PROCESS_GROUP
            | CREATE_BREAKAWAY_FROM_JOB
        )
        assert kwargs["startupinfo"] is not None
        assert kwargs["startupinfo"].dwFlags & subprocess.STARTF_USESHOWWINDOW
        assert kwargs["startupinfo"].wShowWindow == subprocess.SW_HIDE
        args = mock_popen.call_args.args[0]
        assert args[0].endswith("pythonw.exe")
```

Add a Windows breakaway test to `tests/test_qdrant_storage.py`:

```python
@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows detached qdrant flags")
def test_native_qdrant_uses_detached_breakaway_flags_on_windows(settings, monkeypatch):
    import subprocess
    from knowledge_mcp import qdrant_process as native
    from knowledge_mcp.service import CREATE_BREAKAWAY_FROM_JOB

    Path(settings.qdrant_executable).touch()
    health = iter([False, True])
    monkeypatch.setattr(native, "_healthy", lambda url: next(health))
    seen_flags = []
    process = SimpleNamespace(poll=lambda: None)

    def fake_popen(*args, **kwargs):
        seen_flags.append(kwargs["creationflags"])
        if len(seen_flags) == 1:
            raise PermissionError("Access is denied")
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    ensure_qdrant(settings)
    base = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    assert seen_flags == [base | CREATE_BREAKAWAY_FROM_JOB, base]
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_service.py tests/test_daemon.py::test_start_daemon_process_win32_headless tests/test_qdrant_storage.py -v`  
Expected: FAIL with `ModuleNotFoundError: No module named 'knowledge_mcp.service'`.

- [ ] **Step 3: Implement Layer 1 in `src/knowledge_mcp/service.py` and wire into `daemon.py` and `qdrant_process.py`**

Create `src/knowledge_mcp/service.py`:

```python
"""Stdlib-only detached process spawning and cross-platform OS user services."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from typing import Any


CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)


@dataclass(frozen=True, slots=True)
class SpawnResult:
    process: subprocess.Popen[Any]
    broke_away: bool


def spawn_detached(
    cmd: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str],
    stdin: Any = subprocess.DEVNULL,
    stdout: Any = subprocess.DEVNULL,
    stderr: Any = subprocess.DEVNULL,
    close_fds: bool = True,
    platform: str | None = None,
) -> SpawnResult:
    """Spawn a detached child process across Windows, Linux, and macOS.

    On Windows, first attempts CREATE_BREAKAWAY_FROM_JOB so the child can
    outlive short-lived job objects when allowed; falls back cleanly to
    CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP if the parent job denies it.
    """
    target_platform = sys.platform if platform is None else platform
    common_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "env": env,
        "close_fds": close_fds,
    }
    if target_platform != "win32":
        proc = subprocess.Popen(cmd, start_new_session=True, **common_kwargs)
        return SpawnResult(process=proc, broke_away=True)

    base_flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE

    try:
        proc = subprocess.Popen(
            cmd,
            creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
            startupinfo=startupinfo,
            **common_kwargs,
        )
        return SpawnResult(process=proc, broke_away=True)
    except (PermissionError, OSError):
        proc = subprocess.Popen(
            cmd,
            creationflags=base_flags,
            startupinfo=startupinfo,
            **common_kwargs,
        )
        return SpawnResult(process=proc, broke_away=False)
```

Update `src/knowledge_mcp/daemon.py:196-219` (importing `spawn_detached` from `.service`):

```python
    spawn = spawn_detached(
        cmd,
        cwd=settings.project_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        env=env,
        close_fds=True,
    )
    if sys.platform == "win32" and not spawn.broke_away:
        print(
            "Note: daemon started inside caller job; run 'knowledge-mcp daemon install' "
            "for persistent background survival.",
            file=sys.stderr,
        )
    proc = spawn.process
```

Update `src/knowledge_mcp/qdrant_process.py:75-82` (importing `spawn_detached` from `.service`):

```python
    with log_path.open("ab") as log:
        spawn = spawn_detached(
            [str(Path(executable).resolve()), "--config-path", str(config)],
            cwd=storage,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            close_fds=True,
        )
    return spawn.process, log_path
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_service.py tests/test_daemon.py tests/test_qdrant_storage.py tests/test_cli_paths.py::test_cli_import_keeps_ml_and_mcp_out_of_client_process -v`  
Expected: PASS (all tests green).

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/service.py src/knowledge_mcp/daemon.py src/knowledge_mcp/qdrant_process.py tests/test_service.py tests/test_daemon.py tests/test_qdrant_storage.py
git commit -m "feat(service): add cross-platform detached spawn helper with Windows job breakaway fallback"
```

---

### Task 3: Layer 2 크로스 플랫폼 OS 사용자 서비스 매니저 (`Windows` / `Linux` / `macOS`)

**Files:**
- Modify: `src/knowledge_mcp/service.py` (append `ServiceMode`, `ServiceStatus`, `DaemonService`, `WindowsTaskService`, `SystemdUserService`, `LaunchdUserService`, `get_service_manager`)
- Modify: `tests/test_service.py` (add complete unit tests for all 3 OS backends)

**Interfaces:**
- Consumes:
  - `DEFAULT_DAEMON_HOST`, `DEFAULT_DAEMON_PORT`, `Settings` (`src/knowledge_mcp/config.py`)
  - Python stdlib (`os`, `plistlib`, `shutil`, `subprocess`, `sys`, `tempfile`, `xml.etree.ElementTree`, `pathlib.Path`)
- Produces:
  - `ServiceMode = Literal["on-demand", "on-logon"]`
  - `ServiceStatus(installed: bool, mode: ServiceMode | None, backend: str, target: str)`
  - `DaemonService` abstract/base interface with `install(mode: ServiceMode = "on-demand") -> ServiceStatus`, `uninstall() -> bool`, `start() -> None`, `stop() -> None`, `status() -> ServiceStatus`
  - `WindowsTaskService`, `SystemdUserService`, `LaunchdUserService`
  - `get_service_manager(settings: Settings, *, host: str = DEFAULT_DAEMON_HOST, port: int = DEFAULT_DAEMON_PORT, platform: str | None = None, home_dir: Path | None = None) -> DaemonService`

- [ ] **Step 1: Write failing tests in `tests/test_service.py` for Windows, Linux, and macOS service managers**

Append to `tests/test_service.py`:

```python
import plistlib
from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

from knowledge_mcp.config import DEFAULT_DAEMON_PORT, Settings


@pytest.fixture
def service_settings(tmp_path):
    return Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")


def test_windows_task_service_xml_and_lifecycle(service_settings, tmp_path, monkeypatch):
    python_dir = tmp_path / "venv" / "Scripts"
    python_dir.mkdir(parents=True)
    (python_dir / "python.exe").touch()
    (python_dir / "pythonw.exe").touch()
    monkeypatch.setattr(sys, "executable", str(python_dir / "python.exe"))

    mgr = service.get_service_manager(service_settings, port=DEFAULT_DAEMON_PORT, platform="win32")
    assert isinstance(mgr, service.WindowsTaskService)
    assert mgr.task_name == "ObsidianKnowledgeDaemon"

    on_demand_xml = mgr.render_xml("on-demand")
    root = ET.fromstring(on_demand_xml)
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find("t:Triggers/t:LogonTrigger", ns) is None
    assert root.findtext("t:Settings/t:ExecutionTimeLimit", namespaces=ns) == "PT0S"
    assert root.findtext("t:Settings/t:DisallowStartIfOnBatteries", namespaces=ns) == "false"
    assert root.findtext("t:Settings/t:StopIfGoingOnBatteries", namespaces=ns) == "false"
    assert root.findtext("t:Settings/t:MultipleInstancesPolicy", namespaces=ns) == "IgnoreNew"
    assert root.findtext("t:Actions/t:Exec/t:Command", namespaces=ns).endswith("pythonw.exe")
    assert root.findtext("t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns) == str(service_settings.project_root)

    on_logon_xml = mgr.render_xml("on-logon")
    root_logon = ET.fromstring(on_logon_xml)
    assert root_logon.find("t:Triggers/t:LogonTrigger", ns) is not None

    recorded = []
    stored_xml: dict[str, str] = {}

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        if cmd[:2] == ["schtasks", "/Create"]:
            xml_idx = cmd.index("/XML") + 1
            stored_xml["xml"] = Path(cmd[xml_idx]).read_text(encoding="utf-16")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["schtasks", "/Query"]:
            if "xml" not in stored_xml:
                return SimpleNamespace(returncode=1, stdout="", stderr="not found")
            return SimpleNamespace(returncode=0, stdout=stored_xml["xml"], stderr="")
        if cmd[:2] == ["schtasks", "/Delete"]:
            stored_xml.pop("xml", None)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert mgr.status().installed is False
    st = mgr.install("on-demand")
    assert st == service.ServiceStatus(
        installed=True, mode="on-demand", backend="windows-task-scheduler", target="ObsidianKnowledgeDaemon"
    )
    assert mgr.status().mode == "on-demand"
    mgr.start()
    mgr.stop()
    assert ["schtasks", "/Run", "/TN", "ObsidianKnowledgeDaemon"] in recorded
    assert ["schtasks", "/End", "/TN", "ObsidianKnowledgeDaemon"] in recorded
    assert mgr.uninstall() is True
    assert mgr.status().installed is False


def test_windows_task_service_ignores_other_project_working_directory(service_settings, tmp_path, monkeypatch):
    other = Settings.from_paths(vault_root=tmp_path / "vault2", project_root=tmp_path / "other_project")
    other_xml = service.get_service_manager(other, platform="win32").render_xml("on-demand")

    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=other_xml, stderr=""),
    )
    mgr = service.get_service_manager(service_settings, platform="win32")
    assert mgr.status().installed is False


def test_systemd_user_service_unit_and_lifecycle(service_settings, tmp_path, monkeypatch):
    home = tmp_path / "home"
    mgr = service.get_service_manager(service_settings, port=29999, platform="linux", home_dir=home)
    assert isinstance(mgr, service.SystemdUserService)
    assert mgr.unit_name == "obsidian-knowledge-daemon-29999.service"

    recorded = []
    enabled = {"value": False}

    def fake_run(cmd, **kwargs):
        recorded.append(cmd)
        if cmd[:3] == ["systemctl", "--user", "enable"]:
            enabled["value"] = True
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["systemctl", "--user", "disable"]:
            enabled["value"] = False
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["systemctl", "--user", "is-enabled"]:
            return SimpleNamespace(returncode=0 if enabled["value"] else 1, stdout="enabled\n" if enabled["value"] else "disabled\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert mgr.status().installed is False
    st = mgr.install("on-demand")
    assert st.installed is True
    assert st.mode == "on-demand"
    assert st.backend == "systemd-user"
    unit_text = mgr.unit_path.read_text(encoding="utf-8")
    assert "Restart=no" in unit_text
    assert f"WorkingDirectory={service_settings.project_root}" in unit_text
    assert "--port 29999" in unit_text

    st_logon = mgr.install("on-logon")
    assert st_logon.mode == "on-logon"
    assert mgr.status().mode == "on-logon"

    mgr.start()
    mgr.stop()
    assert ["systemctl", "--user", "start", mgr.unit_name] in recorded
    assert ["systemctl", "--user", "stop", mgr.unit_name] in recorded
    assert mgr.uninstall() is True
    assert not mgr.unit_path.exists()
    assert mgr.status().installed is False


def test_launchd_user_service_plist_and_lifecycle(service_settings, tmp_path, monkeypatch):
    home = tmp_path / "mac_home"
    monkeypatch.setattr(service, "_current_uid", lambda: 501)
    mgr = service.get_service_manager(service_settings, platform="darwin", home_dir=home)
    assert isinstance(mgr, service.LaunchdUserService)
    assert mgr.label == "com.obsidian-knowledge.daemon"

    recorded = []
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, **kw: recorded.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    assert mgr.status().installed is False
    st = mgr.install("on-demand")
    assert st.installed is True
    assert st.mode == "on-demand"
    assert st.backend == "launchd"
    parsed = plistlib.loads(mgr.plist_path.read_bytes())
    assert parsed["Label"] == "com.obsidian-knowledge.daemon"
    assert parsed["RunAtLoad"] is False
    assert parsed["KeepAlive"] is False
    assert parsed["WorkingDirectory"] == str(service_settings.project_root)

    st_logon = mgr.install("on-logon")
    assert st_logon.mode == "on-logon"
    assert plistlib.loads(mgr.plist_path.read_bytes())["RunAtLoad"] is True
    assert mgr.status().mode == "on-logon"

    mgr.start()
    mgr.stop()
    assert ["launchctl", "kickstart", "gui/501/com.obsidian-knowledge.daemon"] in recorded
    assert ["launchctl", "kill", "SIGTERM", "gui/501/com.obsidian-knowledge.daemon"] in recorded
    assert mgr.uninstall() is True
    assert not mgr.plist_path.exists()
    assert mgr.status().installed is False
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_service.py -v`  
Expected: FAIL with `AttributeError: module 'knowledge_mcp.service' has no attribute 'get_service_manager'`.

- [ ] **Step 3: Implement Layer 2 OS user service managers in `src/knowledge_mcp/service.py`**

Extend `src/knowledge_mcp/service.py` with the 3 OS backends and factory:

```python
"""Stdlib-only detached process spawning and cross-platform OS user services."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
import tempfile
from typing import Any, Literal
from xml.sax.saxutils import escape as xml_escape
import xml.etree.ElementTree as ET

from .config import DEFAULT_DAEMON_HOST, DEFAULT_DAEMON_PORT, Settings


CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
ServiceMode = Literal["on-demand", "on-logon"]
_TASK_XML_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


@dataclass(frozen=True, slots=True)
class SpawnResult:
    process: subprocess.Popen[Any]
    broke_away: bool


@dataclass(frozen=True, slots=True)
class ServiceStatus:
    installed: bool
    mode: ServiceMode | None
    backend: str
    target: str


def spawn_detached(
    cmd: list[str],
    *,
    cwd: Path | str,
    env: dict[str, str],
    stdin: Any = subprocess.DEVNULL,
    stdout: Any = subprocess.DEVNULL,
    stderr: Any = subprocess.DEVNULL,
    close_fds: bool = True,
    platform: str | None = None,
) -> SpawnResult:
    """Spawn a detached child process across Windows, Linux, and macOS."""
    target_platform = sys.platform if platform is None else platform
    common_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": stdin,
        "stdout": stdout,
        "stderr": stderr,
        "env": env,
        "close_fds": close_fds,
    }
    if target_platform != "win32":
        proc = subprocess.Popen(cmd, start_new_session=True, **common_kwargs)
        return SpawnResult(process=proc, broke_away=True)

    base_flags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = subprocess.SW_HIDE

    try:
        proc = subprocess.Popen(
            cmd,
            creationflags=base_flags | CREATE_BREAKAWAY_FROM_JOB,
            startupinfo=startupinfo,
            **common_kwargs,
        )
        return SpawnResult(process=proc, broke_away=True)
    except (PermissionError, OSError):
        proc = subprocess.Popen(
            cmd,
            creationflags=base_flags,
            startupinfo=startupinfo,
            **common_kwargs,
        )
        return SpawnResult(process=proc, broke_away=False)


def _current_uid() -> int:
    getuid = getattr(os, "getuid", None)
    return int(getuid()) if callable(getuid) else 0


def _daemon_python_executable(platform: str) -> str:
    if platform == "win32":
        pythonw = Path(sys.executable).parent / "pythonw.exe"
        if pythonw.is_file():
            return str(pythonw)
    return sys.executable


def _daemon_run_args(settings: Settings, host: str, port: int) -> list[str]:
    return [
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


def _run_service_cmd(cmd: list[str], *, check: bool = True, platform: str | None = None) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, Any] = {"capture_output": True, "text": True, "check": False}
    if (sys.platform if platform is None else platform) == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    completed = subprocess.run(cmd, **kwargs)
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip() or f"exit code {completed.returncode}"
        raise RuntimeError(f"Service command failed ({' '.join(cmd[:2])}): {detail}")
    return completed


def _validate_mode(mode: str) -> ServiceMode:
    if mode not in ("on-demand", "on-logon"):
        raise ValueError("Service mode must be 'on-demand' or 'on-logon'")
    return mode  # type: ignore[return-value]


class DaemonService:
    """Base interface for OS user-level daemon service managers."""

    backend: str = "unknown"

    def __init__(self, settings: Settings, *, host: str = DEFAULT_DAEMON_HOST, port: int = DEFAULT_DAEMON_PORT) -> None:
        self.settings = settings
        self.host = host
        self.port = port

    def install(self, mode: ServiceMode = "on-demand") -> ServiceStatus:
        raise NotImplementedError

    def uninstall(self) -> bool:
        raise NotImplementedError

    def start(self) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        raise NotImplementedError

    def status(self) -> ServiceStatus:
        raise NotImplementedError


class WindowsTaskService(DaemonService):
    """Windows per-user Task Scheduler service (no admin privileges required)."""

    backend = "windows-task-scheduler"

    def __init__(self, settings: Settings, *, host: str = DEFAULT_DAEMON_HOST, port: int = DEFAULT_DAEMON_PORT) -> None:
        super().__init__(settings, host=host, port=port)
        suffix = "" if port == DEFAULT_DAEMON_PORT else f"-{port}"
        self.task_name = f"ObsidianKnowledgeDaemon{suffix}"

    def render_xml(self, mode: ServiceMode) -> str:
        mode = _validate_mode(mode)
        exe = xml_escape(_daemon_python_executable("win32"))
        args = xml_escape(subprocess.list2cmdline(_daemon_run_args(self.settings, self.host, self.port)))
        workdir = xml_escape(str(self.settings.project_root))
        triggers = (
            "  <Triggers>\n"
            "    <LogonTrigger>\n"
            "      <Enabled>true</Enabled>\n"
            "    </LogonTrigger>\n"
            "  </Triggers>"
            if mode == "on-logon"
            else "  <Triggers />"
        )
        return (
            '<?xml version="1.0" encoding="UTF-16"?>\n'
            f'<Task version="1.2" xmlns="{_TASK_XML_NS}">\n'
            "  <RegistrationInfo>\n"
            "    <Description>Obsidian Knowledge MCP shared background daemon</Description>\n"
            "  </RegistrationInfo>\n"
            f"{triggers}\n"
            "  <Principals>\n"
            '    <Principal id="Author">\n'
            "      <LogonType>InteractiveToken</LogonType>\n"
            "      <RunLevel>LeastPrivilege</RunLevel>\n"
            "    </Principal>\n"
            "  </Principals>\n"
            "  <Settings>\n"
            "    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n"
            "    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n"
            "    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n"
            "    <AllowHardTerminate>true</AllowHardTerminate>\n"
            "    <StartWhenAvailable>false</StartWhenAvailable>\n"
            "    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n"
            "    <AllowStartOnDemand>true</AllowStartOnDemand>\n"
            "    <Enabled>true</Enabled>\n"
            "    <Hidden>true</Hidden>\n"
            "    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n"
            "    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n"
            "    <Priority>7</Priority>\n"
            "  </Settings>\n"
            '  <Actions Context="Author">\n'
            "    <Exec>\n"
            f"      <Command>{exe}</Command>\n"
            f"      <Arguments>{args}</Arguments>\n"
            f"      <WorkingDirectory>{workdir}</WorkingDirectory>\n"
            "    </Exec>\n"
            "  </Actions>\n"
            "</Task>\n"
        )

    def install(self, mode: ServiceMode = "on-demand") -> ServiceStatus:
        mode = _validate_mode(mode)
        xml_content = self.render_xml(mode)
        fd, tmp_name = tempfile.mkstemp(prefix="knowledge-task-", suffix=".xml")
        tmp_path = Path(tmp_name)
        try:
            os.close(fd)
            tmp_path.write_text(xml_content, encoding="utf-16")
            _run_service_cmd(["schtasks", "/Create", "/TN", self.task_name, "/XML", str(tmp_path), "/F"], platform="win32")
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return ServiceStatus(installed=True, mode=mode, backend=self.backend, target=self.task_name)

    def uninstall(self) -> bool:
        if not self.status().installed:
            return False
        _run_service_cmd(["schtasks", "/Delete", "/TN", self.task_name, "/F"], platform="win32")
        return True

    def start(self) -> None:
        _run_service_cmd(["schtasks", "/Run", "/TN", self.task_name], platform="win32")

    def stop(self) -> None:
        _run_service_cmd(["schtasks", "/End", "/TN", self.task_name], check=False, platform="win32")

    def status(self) -> ServiceStatus:
        try:
            completed = _run_service_cmd(["schtasks", "/Query", "/TN", self.task_name, "/XML"], check=False, platform="win32")
        except OSError:
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=self.task_name)
        if completed.returncode != 0 or not isinstance(completed.stdout, str) or not completed.stdout.strip():
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=self.task_name)
        try:
            root = ET.fromstring(completed.stdout)
        except ET.ParseError:
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=self.task_name)
        ns = {"t": _TASK_XML_NS}
        workdir = root.findtext("t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns)
        if not workdir:
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=self.task_name)
        if os.path.normcase(os.path.abspath(workdir)) != os.path.normcase(str(self.settings.project_root.resolve())):
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=self.task_name)
        has_logon = root.find("t:Triggers/t:LogonTrigger", ns) is not None
        return ServiceStatus(
            installed=True,
            mode="on-logon" if has_logon else "on-demand",
            backend=self.backend,
            target=self.task_name,
        )


class SystemdUserService(DaemonService):
    """Linux systemd --user unit service (no root privileges required)."""

    backend = "systemd-user"

    def __init__(
        self,
        settings: Settings,
        *,
        host: str = DEFAULT_DAEMON_HOST,
        port: int = DEFAULT_DAEMON_PORT,
        home_dir: Path | None = None,
    ) -> None:
        super().__init__(settings, host=host, port=port)
        suffix = "" if port == DEFAULT_DAEMON_PORT else f"-{port}"
        self.unit_name = f"obsidian-knowledge-daemon{suffix}.service"
        base_home = Path.home() if home_dir is None else home_dir
        self.unit_path = base_home / ".config" / "systemd" / "user" / self.unit_name

    def render_unit(self) -> str:
        cmd = [sys.executable, *_daemon_run_args(self.settings, self.host, self.port)]
        exec_start = " ".join(shlex.quote(part) for part in cmd)
        return (
            "[Unit]\n"
            "Description=Obsidian Knowledge MCP shared background daemon\n"
            "After=network.target\n\n"
            "[Service]\n"
            "Type=simple\n"
            f"WorkingDirectory={self.settings.project_root}\n"
            f"ExecStart={exec_start}\n"
            "Environment=KNOWLEDGE_DAEMON_BACKGROUND=1\n"
            "Restart=no\n\n"
            "[Install]\n"
            "WantedBy=default.target\n"
        )

    def install(self, mode: ServiceMode = "on-demand") -> ServiceStatus:
        mode = _validate_mode(mode)
        self.unit_path.parent.mkdir(parents=True, exist_ok=True)
        self.unit_path.write_text(self.render_unit(), encoding="utf-8")
        _run_service_cmd(["systemctl", "--user", "daemon-reload"], platform="linux")
        if mode == "on-logon":
            _run_service_cmd(["systemctl", "--user", "enable", self.unit_name], platform="linux")
        else:
            _run_service_cmd(["systemctl", "--user", "disable", self.unit_name], check=False, platform="linux")
        return ServiceStatus(installed=True, mode=mode, backend=self.backend, target=str(self.unit_path))

    def uninstall(self) -> bool:
        if not self.unit_path.is_file():
            return False
        _run_service_cmd(["systemctl", "--user", "disable", "--now", self.unit_name], check=False, platform="linux")
        self.unit_path.unlink(missing_ok=True)
        _run_service_cmd(["systemctl", "--user", "daemon-reload"], check=False, platform="linux")
        return True

    def start(self) -> None:
        _run_service_cmd(["systemctl", "--user", "start", self.unit_name], platform="linux")

    def stop(self) -> None:
        _run_service_cmd(["systemctl", "--user", "stop", self.unit_name], check=False, platform="linux")

    def status(self) -> ServiceStatus:
        if not self.unit_path.is_file():
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=str(self.unit_path))
        text = self.unit_path.read_text(encoding="utf-8")
        if f"WorkingDirectory={self.settings.project_root}" not in text:
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=str(self.unit_path))
        try:
            completed = _run_service_cmd(["systemctl", "--user", "is-enabled", self.unit_name], check=False, platform="linux")
            is_enabled = completed.returncode == 0
        except OSError:
            is_enabled = False
        return ServiceStatus(
            installed=True,
            mode="on-logon" if is_enabled else "on-demand",
            backend=self.backend,
            target=str(self.unit_path),
        )


class LaunchdUserService(DaemonService):
    """macOS per-user launchd LaunchAgent (no admin privileges required)."""

    backend = "launchd"

    def __init__(
        self,
        settings: Settings,
        *,
        host: str = DEFAULT_DAEMON_HOST,
        port: int = DEFAULT_DAEMON_PORT,
        home_dir: Path | None = None,
    ) -> None:
        super().__init__(settings, host=host, port=port)
        suffix = "" if port == DEFAULT_DAEMON_PORT else f".p{port}"
        self.label = f"com.obsidian-knowledge.daemon{suffix}"
        base_home = Path.home() if home_dir is None else home_dir
        self.plist_path = base_home / "Library" / "LaunchAgents" / f"{self.label}.plist"

    @property
    def _domain(self) -> str:
        return f"gui/{_current_uid()}"

    def render_plist(self, mode: ServiceMode) -> bytes:
        mode = _validate_mode(mode)
        payload = {
            "Label": self.label,
            "ProgramArguments": [sys.executable, *_daemon_run_args(self.settings, self.host, self.port)],
            "WorkingDirectory": str(self.settings.project_root),
            "EnvironmentVariables": {"KNOWLEDGE_DAEMON_BACKGROUND": "1"},
            "RunAtLoad": mode == "on-logon",
            "KeepAlive": False,
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": "/dev/null",
        }
        return plistlib.dumps(payload, fmt=plistlib.FMT_XML)

    def install(self, mode: ServiceMode = "on-demand") -> ServiceStatus:
        mode = _validate_mode(mode)
        self.plist_path.parent.mkdir(parents=True, exist_ok=True)
        self.plist_path.write_bytes(self.render_plist(mode))
        _run_service_cmd(["launchctl", "bootout", self._domain, str(self.plist_path)], check=False, platform="darwin")
        _run_service_cmd(["launchctl", "bootstrap", self._domain, str(self.plist_path)], platform="darwin")
        return ServiceStatus(installed=True, mode=mode, backend=self.backend, target=str(self.plist_path))

    def uninstall(self) -> bool:
        if not self.plist_path.is_file():
            return False
        _run_service_cmd(["launchctl", "bootout", self._domain, str(self.plist_path)], check=False, platform="darwin")
        self.plist_path.unlink(missing_ok=True)
        return True

    def start(self) -> None:
        _run_service_cmd(["launchctl", "kickstart", f"{self._domain}/{self.label}"], platform="darwin")

    def stop(self) -> None:
        _run_service_cmd(["launchctl", "kill", "SIGTERM", f"{self._domain}/{self.label}"], check=False, platform="darwin")

    def status(self) -> ServiceStatus:
        if not self.plist_path.is_file():
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=str(self.plist_path))
        try:
            parsed = plistlib.loads(self.plist_path.read_bytes())
        except Exception:
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=str(self.plist_path))
        if parsed.get("WorkingDirectory") != str(self.settings.project_root):
            return ServiceStatus(installed=False, mode=None, backend=self.backend, target=str(self.plist_path))
        return ServiceStatus(
            installed=True,
            mode="on-logon" if parsed.get("RunAtLoad") else "on-demand",
            backend=self.backend,
            target=str(self.plist_path),
        )


def get_service_manager(
    settings: Settings,
    *,
    host: str = DEFAULT_DAEMON_HOST,
    port: int = DEFAULT_DAEMON_PORT,
    platform: str | None = None,
    home_dir: Path | None = None,
) -> DaemonService:
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        return WindowsTaskService(settings, host=host, port=port)
    if target_platform == "darwin":
        return LaunchdUserService(settings, host=host, port=port, home_dir=home_dir)
    return SystemdUserService(settings, host=host, port=port, home_dir=home_dir)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_service.py -v`  
Expected: PASS (all Windows, Linux, macOS service tests and stdlib-only check green).

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/service.py tests/test_service.py
git commit -m "feat(service): add cross-platform OS user service managers (Windows/Linux/macOS)"
```

---

### Task 4: 데몬 기동·중지 OS 서비스 위임 연동 및 `daemon install|uninstall|status` CLI 확장

**Files:**
- Modify: `src/knowledge_mcp/daemon.py:163-282`
- Modify: `src/knowledge_mcp/cli.py:131-140,257-288`
- Modify: `tests/test_daemon.py` (add service-delegated start, fallback on service start failure, and service-aware stop tests)
- Modify: `tests/test_cli_paths.py` (add `daemon install`, `daemon uninstall`, `daemon status` service display, and `knowledge_mcp.service` import isolation check)

**Interfaces:**
- Consumes: `get_service_manager`, `spawn_detached`, `ServiceStatus`, `ServiceMode` (`src/knowledge_mcp/service.py`)
- Produces:
  - `start_daemon_process(...)` delegating to installed OS service first with automatic fallback to Layer 1 `spawn_detached`
  - `stop_daemon_process(...)` stopping installed OS service (best-effort) before PID cleanup
  - CLI commands: `knowledge-mcp daemon install [--on-demand|--on-logon]`, `knowledge-mcp daemon uninstall`, enhanced `knowledge-mcp daemon status`

- [ ] **Step 1: Write failing tests in `tests/test_daemon.py` and `tests/test_cli_paths.py`**

Append to `tests/test_daemon.py`:

```python
def test_start_daemon_process_delegates_to_installed_os_service(settings):
    from knowledge_mcp.service import ServiceStatus

    fake_service = MagicMock()
    fake_service.status.return_value = ServiceStatus(
        installed=True, mode="on-demand", backend="windows-task-scheduler", target="ObsidianKnowledgeDaemon"
    )

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, False, True]), \
         patch("knowledge_mcp.daemon.get_daemon_pid", return_value=7777), \
         patch("subprocess.Popen") as mock_popen:
        pid = start_daemon_process(settings, port=28765, timeout=5.0)
        assert pid == 7777
        fake_service.start.assert_called_once()
        mock_popen.assert_not_called()


def test_start_daemon_process_falls_back_to_popen_when_service_start_fails(settings):
    from knowledge_mcp.service import ServiceStatus

    fake_service = MagicMock()
    fake_service.status.return_value = ServiceStatus(
        installed=True, mode="on-demand", backend="windows-task-scheduler", target="ObsidianKnowledgeDaemon"
    )
    fake_service.start.side_effect = RuntimeError("schtasks blocked")
    mock_proc = MagicMock(pid=8888)
    mock_proc.poll.return_value = None

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", side_effect=[False, False, True]), \
         patch("subprocess.Popen", return_value=mock_proc) as mock_popen:
        pid = start_daemon_process(settings, port=28765, timeout=5.0)
        assert pid == 8888
        fake_service.start.assert_called_once()
        assert mock_popen.called


def test_stop_daemon_process_stops_installed_os_service_first(settings):
    from knowledge_mcp.service import ServiceStatus

    fake_service = MagicMock()
    fake_service.status.return_value = ServiceStatus(
        installed=True, mode="on-demand", backend="systemd-user", target="unit"
    )

    with patch("knowledge_mcp.daemon.get_service_manager", return_value=fake_service), \
         patch("knowledge_mcp.daemon.is_daemon_running", return_value=False):
        assert stop_daemon_process(settings, port=28765, timeout=1.0) is True
        fake_service.stop.assert_called_once()
```

Update `test_cli_import_keeps_ml_and_mcp_out_of_client_process` in `tests/test_cli_paths.py:231-247` to include `knowledge_mcp.service`, and append CLI tests to `tests/test_cli_paths.py`:

```python
def test_cli_daemon_install_uninstall_and_status_with_service(tmp_path, monkeypatch, capsys):
    from knowledge_mcp import cli
    from knowledge_mcp.config import Settings
    from knowledge_mcp.service import ServiceStatus

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    calls = []

    class FakeService:
        def __init__(self):
            self.installed_mode = None

        def install(self, mode="on-demand"):
            calls.append(("install", mode))
            self.installed_mode = mode
            return ServiceStatus(installed=True, mode=mode, backend="windows-task-scheduler", target="ObsidianKnowledgeDaemon")

        def uninstall(self):
            calls.append(("uninstall",))
            was_installed = self.installed_mode is not None
            self.installed_mode = None
            return was_installed

        def status(self):
            return ServiceStatus(
                installed=self.installed_mode is not None,
                mode=self.installed_mode,
                backend="windows-task-scheduler",
                target="ObsidianKnowledgeDaemon",
            )

    fake_service = FakeService()
    monkeypatch.setattr(cli.Settings, "from_env", lambda _: settings)
    monkeypatch.setattr(cli, "get_service_manager", lambda *a, **kw: fake_service)
    monkeypatch.setattr(cli, "is_daemon_running", lambda **kw: False)
    monkeypatch.setattr(cli, "get_daemon_pid", lambda _: None)

    assert cli.main(["daemon", "install"]) == 0
    assert calls[-1] == ("install", "on-demand")
    assert "on-demand" in capsys.readouterr().out

    assert cli.main(["daemon", "install", "--on-logon"]) == 0
    assert calls[-1] == ("install", "on-logon")
    assert "on-logon" in capsys.readouterr().out

    assert cli.main(["daemon", "status"]) == 1
    out = capsys.readouterr().out
    assert "Daemon is stopped." in out
    assert "installed (on-logon" in out

    assert cli.main(["daemon", "uninstall"]) == 0
    assert calls[-1] == ("uninstall",)
    assert "removed" in capsys.readouterr().out.lower()
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_daemon.py -k "os_service or service_start_fails" tests/test_cli_paths.py::test_cli_daemon_install_uninstall_and_status_with_service -v`  
Expected: FAIL (`daemon.get_service_manager` / `daemon install` subcommand missing).

- [ ] **Step 3: Wire OS service manager into `src/knowledge_mcp/daemon.py` and `src/knowledge_mcp/cli.py`**

In `src/knowledge_mcp/daemon.py`:
1. Import `get_service_manager, spawn_detached` from `.service`.
2. Update `_start_daemon_locked` to try the installed OS service first:

```python
def _start_daemon_locked(settings: Settings, port: int, host: str, timeout: float) -> int:
    settings.runtime_dir.mkdir(parents=True, exist_ok=True)
    log_path = settings.runtime_dir / "daemon.log"

    service = get_service_manager(settings, host=host, port=port)
    if service.status().installed:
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
    env["KNOWLEDGE_INFERENCE_PRECISION"] = settings.inference_precision
    env["KNOWLEDGE_DAEMON_BACKGROUND"] = "1"

    spawn = spawn_detached(
        cmd,
        cwd=settings.project_root,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        env=env,
        close_fds=True,
    )
    if sys.platform == "win32" and not spawn.broke_away:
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

    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            check=True, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    else:
        proc.terminate()
    proc.wait(timeout=5)
    raise TimeoutError(f"Daemon did not become healthy within {timeout} seconds on http://{host}:{port}/mcp")
```

Also update `run_daemon` in `src/knowledge_mcp/daemon.py:284-292` so `pythonw.exe` (where `sys.stderr is None`) and `--background` never attempt console stream logging:

```python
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
    with daemon_logging(settings.runtime_dir, console=use_console):
        try:
            logging.getLogger(__name__).warning("", extra={"event_code": "daemon_starting"})
            _run_daemon(settings, host, port)
        except BaseException:
            logging.getLogger(__name__).error("", extra={"event_code": "daemon_failed"})
            raise
```

3. Update `stop_daemon_process` to call `service.stop()` best-effort when installed:

```python
    service = get_service_manager(settings, host=host, port=port)
    if service.status().installed:
        try:
            service.stop()
        except Exception:
            pass
```

In `src/knowledge_mcp/cli.py`:
1. Import `get_service_manager` from `.service`.
2. In `_parser()`, add `--background` to `daemon run` and add `install` and `uninstall` under `daemon_sub`:

```python
    for action in ("start", "stop", "status", "run"):
        action_parser = daemon_sub.add_parser(action)
        action_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
        action_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
        action_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
        if action == "run":
            action_parser.add_argument("--background", action="store_true", help="Disable console log mirroring")

    install_parser = daemon_sub.add_parser("install", help="Install OS user service for persistent daemon launch")
    install_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
    install_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    install_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
    mode_group = install_parser.add_mutually_exclusive_group()
    mode_group.add_argument("--on-demand", dest="service_mode", action="store_const", const="on-demand",
                            help="Register OS service without auto-starting at login (default)")
    mode_group.add_argument("--on-logon", dest="service_mode", action="store_const", const="on-logon",
                            help="Register OS service and auto-start on user login")
    install_parser.set_defaults(service_mode="on-demand")

    uninstall_parser = daemon_sub.add_parser("uninstall", help="Remove installed OS user service")
    uninstall_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
    uninstall_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    uninstall_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
```

3. In `main()` under `if command == "daemon":` (also forwarding `background=args.background` in `action == "run"`):

```python
            elif action == "install":
                service_status = get_service_manager(settings, host=host, port=port).install(args.service_mode)
                print(
                    f"Daemon service installed ({service_status.mode}, {service_status.backend}: {service_status.target})"
                )
                return 0
            elif action == "uninstall":
                removed = get_service_manager(settings, host=host, port=port).uninstall()
                if removed:
                    print("Daemon service removed.")
                else:
                    print("Daemon service was not installed.")
                return 0
            elif action == "status":
                running = is_daemon_running(port=port, host=host)
                pid = get_daemon_pid(settings.runtime_dir)
                if running:
                    print(f"Daemon is running on http://{host}:{port}/mcp (PID: {pid})")
                else:
                    print("Daemon is stopped.")
                service_status = get_service_manager(settings, host=host, port=port).status()
                if service_status.installed:
                    print(f"Service: installed ({service_status.mode}, {service_status.backend}: {service_status.target})")
                else:
                    print(f"Service: not installed ({service_status.backend})")
                return 0 if running else 1
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_service.py tests/test_daemon.py tests/test_cli_paths.py -v`  
Expected: PASS (all tests green, including zero heavy imports check).

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/daemon.py src/knowledge_mcp/cli.py tests/test_daemon.py tests/test_cli_paths.py
git commit -m "feat(cli,daemon): wire cross-platform OS service into daemon install/uninstall/status and startup"
```

---

### Task 5: 선택적 유휴 자동 종료 (`KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`) 구현

**Files:**
- Modify: `src/knowledge_mcp/config.py:70-104,149-170`
- Modify: `src/knowledge_mcp/server.py:18-27`
- Modify: `.env.example:58-60`
- Modify: `src/knowledge_mcp/daemon.py:30-42,188-196,294-335,424-467`
- Modify: `tests/test_config.py`
- Modify: `tests/test_daemon.py`

**Interfaces:**
- Consumes: `Settings.daemon_idle_timeout_minutes: int` (`src/knowledge_mcp/config.py`), `starlette.middleware.Middleware` (lazy import inside `_run_daemon`)
- Produces:
  - `Settings.daemon_idle_timeout_minutes: int = 0` (validated `>= 0` integer; loaded from `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`, default `0`)
  - `_EVENT_CODES` extended with `"daemon_idle_shutdown"`
  - `_IdleActivityMiddleware` (pure ASGI middleware tracking `runtime.active_requests` and `runtime.last_activity` for every path except `/health`)
  - `_DaemonRuntime.record_activity()`, `_DaemonRuntime.is_idle(now: float) -> bool`, and lifespan idle watchdog triggering graceful `SIGTERM` shutdown with clean PID removal and exit code `0`

- [ ] **Step 1: Write failing tests in `tests/test_config.py` and `tests/test_daemon.py`**

Append to `tests/test_config.py`:

```python
def test_settings_idle_timeout_defaults_to_zero_and_validates(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))
    assert Settings.from_env("codex").daemon_idle_timeout_minutes == 0

    monkeypatch.setenv("KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES", "60")
    assert Settings.from_env("codex").daemon_idle_timeout_minutes == 60

    monkeypatch.setenv("KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES", "-5")
    with pytest.raises(ValueError, match="daemon_idle_timeout_minutes"):
        Settings.from_env("codex")
```

Append to `tests/test_daemon.py`:

```python
@pytest.mark.anyio
async def test_idle_watchdog_fires_only_when_ready_and_inactive(tmp_path, monkeypatch):
    import asyncio
    from dataclasses import replace
    from fastmcp import Client
    from knowledge_mcp import cli, daemon
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    settings = replace(
        Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project"),
        daemon_idle_timeout_minutes=1,
    )
    shutdown_called = asyncio.Event()

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary()

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (FakeStore(), OperationLog(settings.runtime_dir), {"m": Indexer()}))

    application = daemon.create_daemon_application(
        settings,
        idle_timeout_seconds=0.05,
        idle_poll_interval=0.01,
        on_idle_shutdown=shutdown_called.set,
    )
    runtime = application.daemon_runtime

    async with Client(application.mcp):
        async with asyncio.timeout(2):
            while application.runtime_status["state"] != "ready":
                await asyncio.sleep(0.01)
        # Active request blocks idle shutdown
        runtime.active_requests = 1
        await asyncio.sleep(0.1)
        assert not shutdown_called.is_set()
        # Releasing active request allows idle shutdown after elapsed timeout
        runtime.active_requests = 0
        runtime.record_activity()
        await asyncio.wait_for(shutdown_called.wait(), timeout=2.0)


@pytest.mark.anyio
async def test_idle_activity_middleware_tracks_api_but_ignores_health(tmp_path):
    from knowledge_mcp.daemon import _IdleActivityMiddleware, _DaemonRuntime

    runtime = _DaemonRuntime(Settings.from_paths(vault_root=tmp_path / "v", project_root=tmp_path / "p"))
    initial = runtime.last_activity
    seen_active = []

    async def inner(scope, receive, send):
        seen_active.append((scope["path"], runtime.active_requests))

    mw = _IdleActivityMiddleware(inner, runtime=runtime)

    await mw({"type": "http", "path": "/health"}, None, None)
    assert seen_active[-1] == ("/health", 0)
    assert runtime.last_activity == initial

    await mw({"type": "http", "path": "/api/find"}, None, None)
    assert seen_active[-1] == ("/api/find", 1)
    assert runtime.active_requests == 0
    assert runtime.last_activity >= initial
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_config.py::test_settings_idle_timeout_defaults_to_zero_and_validates tests/test_daemon.py -k "idle_watchdog or idle_activity_middleware" -v`  
Expected: FAIL (`daemon_idle_timeout_minutes` / `_IdleActivityMiddleware` not defined).

- [ ] **Step 3: Implement `daemon_idle_timeout_minutes` in `config.py` and idle watchdog + middleware + safe `SIGTERM` handling in `daemon.py`**

1. In `src/knowledge_mcp/config.py`:
   - Add `daemon_idle_timeout_minutes: int = 0` field to `Settings`.
   - Validate in `__post_init__`:
     ```python
     if type(self.daemon_idle_timeout_minutes) is not int or self.daemon_idle_timeout_minutes < 0:
         raise ValueError("daemon_idle_timeout_minutes must be a non-negative integer")
     ```
   - Load in `from_env`:
     ```python
     daemon_idle_timeout_minutes=int(os.environ.get("KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES", "0")),
     ```

2. In `src/knowledge_mcp/server.py:18-27`, add `daemon_runtime: Any = None` to `KnowledgeApplication` (required because the dataclass uses `slots=True`):

```python
@dataclass(slots=True)
class KnowledgeApplication:
    settings: Settings
    store: Any
    operation_log: OperationLog | None
    mcp: FastMCP
    runtime_status: dict[str, Any] | None = None
    indexers: dict[str, Any] = field(default_factory=dict)
    index_snapshot: dict[str, Any] = field(default_factory=dict)
    daemon_runtime: Any = None
```

3. In `.env.example` (below `KNOWLEDGE_DAEMON_START_TIMEOUT=900`):
   ```dotenv
   # Optional idle auto-shutdown in minutes (0 = disabled, daemon stays resident).
   # Active searches, syncs, and bootstrap prevent shutdown; /health pings do not reset the timer.
   # KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES=60
   ```

4. In `src/knowledge_mcp/daemon.py`:
   - Add `"daemon_idle_shutdown"` to `_EVENT_CODES`.
   - In `_start_daemon_locked`, propagate `env["KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES"] = str(settings.daemon_idle_timeout_minutes)`.
   - Add `_IdleActivityMiddleware` and `_request_process_shutdown`:

```python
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
```

   - Update `_DaemonRuntime`:

```python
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
        if self.status["state"] in {"starting", "indexing"}:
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
```

   - In `_DaemonRuntime.bootstrap()`: call `self.record_activity()` once initial sync/warmup completes so cold-start time doesn't count as idle time.
   - In `_DaemonRuntime.lifespan()`: start `watchdog = asyncio.create_task(self._idle_watchdog(), name="knowledge-idle-watchdog")` when `self.idle_timeout_seconds > 0`, and cancel/await it in `finally` alongside `bootstrap` and `sync_tasks`.
   - In `create_daemon_application(settings, *, idle_timeout_seconds=None, idle_poll_interval=None, on_idle_shutdown=None)`: pass those optional kwargs to `_DaemonRuntime(...)` and attach `application.daemon_runtime = runtime`.
   - In `_run_daemon()`: install a clean `SIGTERM` handler (when in main thread) before `mcp.run(...)` and restore it in `finally`, and pass `middleware=[Middleware(_IdleActivityMiddleware, runtime=application.daemon_runtime)]` when `getattr(application, "daemon_runtime", None) is not None`:

```python
    from starlette.middleware import Middleware
    import threading

    run_kwargs: dict[str, Any] = {
        "transport": "http",
        "host": host,
        "port": port,
        "path": "/mcp",
        "host_origin_protection": True,
        "allowed_hosts": [host, "127.0.0.1", "localhost", "[::1]"],
    }
    runtime = getattr(application, "daemon_runtime", None)
    if isinstance(runtime, _DaemonRuntime):
        run_kwargs["middleware"] = [Middleware(_IdleActivityMiddleware, runtime=runtime)]

    previous_sigterm = None
    in_main_thread = threading.current_thread() is threading.main_thread()
    if in_main_thread:
        previous_sigterm = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        mcp.run(**run_kwargs)
    finally:
        if in_main_thread and previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)
        cleanup_pid()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_config.py tests/test_daemon.py tests/test_http_api.py -v`  
Expected: PASS (all tests green).

- [ ] **Step 5: Commit**

```bash
git add src/knowledge_mcp/config.py src/knowledge_mcp/server.py src/knowledge_mcp/daemon.py .env.example tests/test_config.py tests/test_daemon.py
git commit -m "feat(daemon): add optional KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES graceful idle shutdown"
```

---

### Task 6: 운영 문서 갱신, 전체 회귀 검증 및 Windows 실전 검증

**Files:**
- Modify: `README.md` (document `.knowledge-types.yaml.example`, `daemon install/uninstall`, and `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`)
- Modify: `docs/user-guide-ko.md` (document cross-platform `daemon install --on-demand|--on-logon`, `daemon uninstall`, and idle timeout)
- Modify: `.agents/skills/querying-obsidian-knowledge/SKILL.md` (mention `knowledge-mcp daemon install` for persistent CLI survival in agent shells)

**Interfaces:**
- Consumes: Final CLI commands (`daemon install`, `daemon uninstall`, `daemon status`), `.knowledge-types.yaml.example`, `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES`
- Produces: Synchronized user/agent documentation and verified test pass evidence

- [ ] **Step 1: Update `README.md`, `docs/user-guide-ko.md`, and `.agents/skills/querying-obsidian-knowledge/SKILL.md`**

1. In `README.md` (daemon management section):
   - Add `knowledge-mcp daemon install [--on-demand|--on-logon]` and `knowledge-mcp daemon uninstall` explaining Windows Task Scheduler / Linux `systemd --user` / macOS `launchd` without admin/root privileges.
   - Add `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES` (default `0`, disabled) and `.knowledge-types.yaml.example` setup note.
2. In `docs/user-guide-ko.md` (section 3.2 `백그라운드 데몬 제어`):
   - Add OS 사용자 서비스 등록(`daemon install`, 기본 `--on-demand`, 선택 `--on-logon`) 및 제거(`daemon uninstall`) 명령과 Windows 에이전트 단발성 셸 Job Object 종료 회피 효과 설명.
   - Add `KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES` 안내.
3. In `.agents/skills/querying-obsidian-knowledge/SKILL.md` (section 1 CLI Direct Mode):
   - Add 1-line note that if the daemon exits after single-shot agent shell commands on Windows, installing the per-user OS service (`knowledge-mcp daemon install`) launches the daemon outside the caller job/cgroup.

- [ ] **Step 2: Run CI fast test suite and full offline regression suite**

Run CI fast subset (exact command from `.github/workflows/ci.yml`):
```bash
pytest -q tests/test_config.py tests/test_state.py tests/test_daemon.py tests/test_documents.py tests/test_env_and_ignores.py tests/test_cli_paths.py tests/test_service.py
```

Run full regression suite (excluding Docker/live Qdrant integration test):
```bash
pytest --ignore=tests/test_qdrant_integration.py -q
```
Expected: All tests pass with 0 failures.

- [ ] **Step 3: Live Windows verification**

1. Verify local `.knowledge-types.yaml` is intact and git-ignored:
   ```powershell
   Test-Path .knowledge-types.yaml
   git status -s
   ```
2. Verify CLI service install/status/uninstall round-trip on Windows (using a test port `--port 29876` so production daemon on `28765` is undisturbed):
   ```powershell
   .venv\Scripts\knowledge-mcp.exe daemon install --port 29876
   .venv\Scripts\knowledge-mcp.exe daemon status --port 29876
   .venv\Scripts\knowledge-mcp.exe daemon uninstall --port 29876
   ```
   Expected: Task `ObsidianKnowledgeDaemon-29876` created (`on-demand`), reported by `daemon status`, and cleanly removed by `daemon uninstall`.

- [ ] **Step 4: Commit docs**

```bash
git add README.md docs/user-guide-ko.md .agents/skills/querying-obsidian-knowledge/SKILL.md
git commit -m "docs: document .knowledge-types.yaml.example, OS daemon service commands, and idle timeout"
```

---

## Verification & Rollback Checklist

- [ ] Local `.knowledge-types.yaml` preserved untouched on disk while untracked from git (`git ls-files .knowledge-types.yaml` returns empty).
- [ ] `pytest --ignore=tests/test_qdrant_integration.py -q` passes 100% with 0 failures.
- [ ] `test_cli_import_keeps_ml_and_mcp_out_of_client_process` and `test_service_import_is_stdlib_only` pass.
- [ ] Windows Task Scheduler install/status/uninstall verified live on non-production port `29876`.
- [ ] (Optional, upon user approval) Update Obsidian project notes (`01_현재_프로젝트_스펙.md`, `02_작업_로그_및_히스토리.md`, `03_로드맵_및_TODO.md`) and run `knowledge-index-sync`.
