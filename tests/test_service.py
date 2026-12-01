"""Unit tests for stdlib-only detached process spawning and cross-platform OS services."""

from __future__ import annotations

import plistlib
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock
import xml.etree.ElementTree as ET

import pytest

from knowledge_mcp import service
from knowledge_mcp.config import DEFAULT_DAEMON_PORT, Settings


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
