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
    """Result of spawning a detached child process."""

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
