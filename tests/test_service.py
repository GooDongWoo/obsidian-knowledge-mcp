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
