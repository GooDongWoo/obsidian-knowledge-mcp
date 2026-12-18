"""Unit tests for stdlib-only detached process spawning and cross-platform OS services."""

from __future__ import annotations

import json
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
    principal_user_id = root.findtext("t:Principals/t:Principal/t:UserId", namespaces=ns)
    assert principal_user_id
    assert root.findtext("t:Settings/t:ExecutionTimeLimit", namespaces=ns) == "PT0S"
    assert root.findtext("t:Settings/t:DisallowStartIfOnBatteries", namespaces=ns) == "false"
    assert root.findtext("t:Settings/t:StopIfGoingOnBatteries", namespaces=ns) == "false"
    assert root.findtext("t:Settings/t:MultipleInstancesPolicy", namespaces=ns) == "IgnoreNew"
    assert root.findtext("t:Actions/t:Exec/t:Command", namespaces=ns).endswith("pythonw.exe")
    assert root.findtext("t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns) == str(service_settings.project_root.resolve())

    on_logon_xml = mgr.render_xml("on-logon")
    root_logon = ET.fromstring(on_logon_xml)
    assert root_logon.find("t:Triggers/t:LogonTrigger", ns) is not None
    assert root_logon.findtext("t:Principals/t:Principal/t:UserId", namespaces=ns) == principal_user_id
    assert root_logon.findtext("t:Triggers/t:LogonTrigger/t:UserId", namespaces=ns) == principal_user_id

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
    assert recorded == []
    st = mgr.install("on-demand")
    assert st == service.ServiceStatus(
        installed=True, mode="on-demand", backend="windows-task-scheduler", target="ObsidianKnowledgeDaemon"
    )
    assert mgr.marker_path.is_file()
    marker = json.loads(mgr.marker_path.read_text(encoding="utf-8"))
    assert marker == {
        "task_name": "ObsidianKnowledgeDaemon",
        "project_root": str(service_settings.project_root.resolve()),
    }
    assert mgr.status().mode == "on-demand"
    mgr.start()
    mgr.stop()
    assert ["schtasks", "/Run", "/TN", "ObsidianKnowledgeDaemon"] in recorded
    assert ["schtasks", "/End", "/TN", "ObsidianKnowledgeDaemon"] in recorded
    assert mgr.uninstall() is True
    assert not mgr.marker_path.exists()
    assert mgr.status().installed is False


def test_windows_task_service_ignores_other_project_working_directory(service_settings, tmp_path, monkeypatch):
    other = Settings.from_paths(vault_root=tmp_path / "vault2", project_root=tmp_path / "other_project")
    other_xml = service.get_service_manager(other, platform="win32").render_xml("on-demand")

    recorded = []

    def fake_run(cmd, **kw):
        recorded.append(cmd)
        return SimpleNamespace(returncode=0, stdout=other_xml, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    mgr = service.get_service_manager(service_settings, platform="win32")
    mgr.marker_path.parent.mkdir(parents=True, exist_ok=True)
    mgr.marker_path.write_text(
        json.dumps({"task_name": mgr.task_name, "project_root": str(service_settings.project_root.resolve())}),
        encoding="utf-8",
    )
    assert mgr.status().installed is False
    assert ["schtasks", "/Query", "/TN", mgr.task_name, "/XML"] in recorded
    assert mgr.uninstall() is False
    assert not mgr.marker_path.exists()
    assert all(cmd[:2] != ["schtasks", "/Delete"] for cmd in recorded)


def test_windows_task_service_skips_schtasks_without_marker_and_detects_manual_delete(service_settings, monkeypatch):
    recorded = []
    task_present = {"value": True}

    mgr = service.get_service_manager(service_settings, platform="win32")
    xml_text = mgr.render_xml("on-demand")

    def fake_run(cmd, **kw):
        recorded.append(cmd)
        if cmd[:2] == ["schtasks", "/Query"]:
            if not task_present["value"]:
                return SimpleNamespace(returncode=1, stdout="", stderr="not found")
            return SimpleNamespace(returncode=0, stdout=xml_text, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # Without marker file, status() must not spawn schtasks.
    assert mgr.status().installed is False
    assert recorded == []

    # After install(), marker exists and status() verifies against live schtasks.
    mgr.install("on-demand")
    assert mgr.status().installed is True
    assert any(cmd[:2] == ["schtasks", "/Query"] for cmd in recorded)

    # If the user manually deletes the task in Task Scheduler, status() detects it and uninstall() cleans up marker.
    task_present["value"] = False
    assert mgr.status().installed is False
    assert mgr.uninstall() is False
    assert not mgr.marker_path.exists()
    assert all(cmd[:2] != ["schtasks", "/Delete"] for cmd in recorded)


def test_windows_task_service_omits_user_id_when_empty(service_settings, monkeypatch):
    monkeypatch.delenv("USERNAME", raising=False)
    monkeypatch.delenv("USERDOMAIN", raising=False)
    monkeypatch.setattr(service.getpass, "getuser", lambda: "")

    mgr = service.get_service_manager(service_settings, platform="win32")
    root = ET.fromstring(mgr.render_xml("on-logon"))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find("t:Principals/t:Principal/t:UserId", ns) is None
    assert root.find("t:Triggers/t:LogonTrigger/t:UserId", ns) is None


def test_windows_task_service_user_id_prefers_domain_and_username(service_settings, monkeypatch):
    monkeypatch.setenv("USERDOMAIN", "CORP")
    monkeypatch.setenv("USERNAME", "alice")

    mgr = service.get_service_manager(service_settings, platform="win32")
    root = ET.fromstring(mgr.render_xml("on-logon"))
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.findtext("t:Principals/t:Principal/t:UserId", namespaces=ns) == r"CORP\alice"
    assert root.findtext("t:Triggers/t:LogonTrigger/t:UserId", namespaces=ns) == r"CORP\alice"


def test_windows_task_service_resolves_workdir_symmetrically(service_settings, tmp_path, monkeypatch):
    unresolved_root = service_settings.project_root / "sub" / ".."
    unresolved_settings = Settings(
        vault_root=service_settings.vault_root,
        runtime_dir=service_settings.runtime_dir,
        qdrant_url=service_settings.qdrant_url,
        collection_name=service_settings.collection_name,
        dense_model=service_settings.dense_model,
        client_name=service_settings.client_name,
        project_root=unresolved_root,
    )
    mgr = service.get_service_manager(unresolved_settings, platform="win32")
    rendered = mgr.render_xml("on-demand")
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert ET.fromstring(rendered).findtext("t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns) == str(
        service_settings.project_root.resolve()
    )

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=rendered, stderr=""),
    )
    target_mgr = service.get_service_manager(service_settings, platform="win32")
    target_mgr.marker_path.parent.mkdir(parents=True, exist_ok=True)
    target_mgr.marker_path.write_text(
        json.dumps(
            {
                "task_name": target_mgr.task_name,
                "project_root": str(service_settings.project_root.resolve()),
            }
        ),
        encoding="utf-8",
    )
    assert target_mgr.status().installed is True

    expected_root = service_settings.project_root.resolve()
    real_resolve = Path.resolve

    def flaky_resolve(self, *args, **kwargs):
        if self == expected_root:
            raise OSError("simulated resolve error")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)
    assert service.get_service_manager(service_settings, platform="win32").status().installed is True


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


def test_systemd_user_service_uninstall_ignores_other_project(service_settings, tmp_path, monkeypatch):
    home = tmp_path / "home"
    other = Settings.from_paths(vault_root=tmp_path / "vault2", project_root=tmp_path / "other_project")
    recorded = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: recorded.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    other_mgr = service.get_service_manager(other, port=29999, platform="linux", home_dir=home)
    other_mgr.install("on-demand")
    recorded.clear()

    mgr = service.get_service_manager(service_settings, port=29999, platform="linux", home_dir=home)
    assert mgr.status().installed is False
    assert mgr.uninstall() is False
    assert other_mgr.unit_path.is_file()
    assert all(cmd[:3] != ["systemctl", "--user", "disable"] for cmd in recorded)


def test_launchd_user_service_uninstall_ignores_other_project(service_settings, tmp_path, monkeypatch):
    home = tmp_path / "mac_home"
    monkeypatch.setattr(service, "_current_uid", lambda: 501)
    other = Settings.from_paths(vault_root=tmp_path / "vault2", project_root=tmp_path / "other_project")
    recorded = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: recorded.append(cmd) or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    other_mgr = service.get_service_manager(other, platform="darwin", home_dir=home)
    other_mgr.install("on-demand")
    recorded.clear()

    mgr = service.get_service_manager(service_settings, platform="darwin", home_dir=home)
    assert mgr.status().installed is False
    assert mgr.uninstall() is False
    assert other_mgr.plist_path.is_file()
    assert all(cmd[:2] != ["launchctl", "bootout"] for cmd in recorded)


def _host_supports_cp949_win32_codec() -> bool:
    # Intentional CP949 encoding check for Korean Windows console output regression test below.
    sample = "성공".encode("cp949")
    for codec in ("oem", "mbcs"):
        try:
            if sample.decode(codec) == "성공":
                return True
        except (LookupError, UnicodeDecodeError):
            continue
    return False


def test_run_service_cmd_decodes_cp949_and_utf16le_bytes_on_win32(monkeypatch):
    # Intentional CP949 console decoding regression test (Korean Windows schtasks output).
    cp949_msg = "성공: 예약된 작업이 만들어졌습니다.".encode("cp949")
    xml_text = '<?xml version="1.0" encoding="UTF-16"?><Task><Actions><Exec><WorkingDirectory>C:\\work</WorkingDirectory></Exec></Actions></Task>'
    utf16_bom_bytes = xml_text.encode("utf-16")
    utf16_le_nobom_bytes = xml_text.encode("utf-16-le")
    has_cp949_host = _host_supports_cp949_win32_codec()

    seen_kwargs = []

    def make_fake_run(stdout, stderr=b"", returncode=0):
        def fake_run(cmd, **kwargs):
            seen_kwargs.append(kwargs)
            return subprocess.CompletedProcess(cmd, returncode, stdout=stdout, stderr=stderr)
        return fake_run

    monkeypatch.setattr(subprocess, "run", make_fake_run(cp949_msg))
    completed = service._run_service_cmd(["schtasks", "/Create"], platform="win32")
    assert "text" not in seen_kwargs[-1]
    assert isinstance(completed.stdout, str) and completed.stdout
    if has_cp949_host:
        assert completed.stdout == "성공: 예약된 작업이 만들어졌습니다."

    # Non-zero exit with non-UTF-8 stderr raises RuntimeError, never UnicodeDecodeError
    monkeypatch.setattr(subprocess, "run", make_fake_run(b"", stderr=cp949_msg, returncode=1))
    with pytest.raises(RuntimeError) as exc_info:
        service._run_service_cmd(["schtasks", "/Create"], platform="win32")
    if has_cp949_host:
        assert "성공: 예약된 작업이 만들어졌습니다." in str(exc_info.value)

    # UTF-16 with BOM
    monkeypatch.setattr(subprocess, "run", make_fake_run(utf16_bom_bytes))
    completed_bom = service._run_service_cmd(["schtasks", "/Query"], platform="win32")
    assert "<WorkingDirectory>C:\\work</WorkingDirectory>" in completed_bom.stdout

    # UTF-16LE without BOM
    monkeypatch.setattr(subprocess, "run", make_fake_run(utf16_le_nobom_bytes))
    completed_nobom = service._run_service_cmd(["schtasks", "/Query"], platform="win32")
    assert "<WorkingDirectory>C:\\work</WorkingDirectory>" in completed_nobom.stdout

    # POSIX decodes utf-8 with replacement, and None becomes ""
    assert service._decode_service_output(None, platform="linux") == ""
    assert service._decode_service_output(b"ok-\xff", platform="linux") == "ok-\ufffd"


def test_windows_task_service_render_xml_uses_resolve_path_fallback(service_settings, monkeypatch):
    mgr = service.get_service_manager(service_settings, platform="win32")
    expected = str(service_settings.project_root.resolve())
    real_resolve = Path.resolve

    def flaky_resolve(self, *args, **kwargs):
        if self == service_settings.project_root:
            raise OSError("simulated resolve error")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", flaky_resolve)
    rendered = mgr.render_xml("on-demand")
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert ET.fromstring(rendered).findtext("t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns) == expected


def test_systemd_user_service_status_handles_corrupt_or_unreadable_unit(service_settings, tmp_path, monkeypatch):
    home = tmp_path / "home"
    mgr = service.get_service_manager(service_settings, platform="linux", home_dir=home)
    mgr.unit_path.parent.mkdir(parents=True, exist_ok=True)
    mgr.unit_path.write_bytes(b"\xff\xfe\x00\x80invalid-utf8")

    assert mgr.status().installed is False

    def raise_os_error(self, *args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", raise_os_error)
    assert mgr.status().installed is False


def test_launchd_user_service_status_rejects_non_dict_plist(service_settings, tmp_path):
    home = tmp_path / "mac_home"
    mgr = service.get_service_manager(service_settings, platform="darwin", home_dir=home)
    mgr.plist_path.parent.mkdir(parents=True, exist_ok=True)
    mgr.plist_path.write_bytes(plistlib.dumps(["bad"], fmt=plistlib.FMT_XML))

    status = mgr.status()
    assert status.installed is False
    assert status.mode is None


def test_launchd_user_service_install_boots_out_before_overwriting_existing_plist(service_settings, tmp_path, monkeypatch):
    home = tmp_path / "mac_home"
    monkeypatch.setattr(service, "_current_uid", lambda: 501)
    mgr = service.get_service_manager(service_settings, platform="darwin", home_dir=home)
    mgr.plist_path.parent.mkdir(parents=True, exist_ok=True)
    old_bytes = mgr.render_plist("on-demand")
    mgr.plist_path.write_bytes(old_bytes)

    events = []

    def fake_run(cmd, **kw):
        events.append((cmd[:2], mgr.plist_path.read_bytes() == old_bytes))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    mgr.install("on-logon")

    assert events == [
        (["launchctl", "bootout"], True),
        (["launchctl", "bootstrap"], False),
    ]
    assert plistlib.loads(mgr.plist_path.read_bytes())["RunAtLoad"] is True


def test_service_renders_env_file_arg_across_windows_systemd_launchd(service_settings, tmp_path):
    from dataclasses import replace

    env_profile = tmp_path / "profiles" / ".env.home"
    env_profile.parent.mkdir(parents=True)
    env_profile.write_text("KNOWLEDGE_NODE_ROLE=main\n", encoding="utf-8")
    resolved_env = str(env_profile.resolve())

    with_env = replace(service_settings, env_file=env_profile)
    without_env = replace(service_settings, env_file=None)
    home = tmp_path / "home"
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}

    # Windows Task Scheduler XML
    win_with = service.get_service_manager(with_env, platform="win32").render_xml("on-demand")
    win_args_with = ET.fromstring(win_with).findtext("t:Actions/t:Exec/t:Arguments", namespaces=ns)
    assert f"--env-file {resolved_env}" in win_args_with or f'--env-file "{resolved_env}"' in win_args_with
    assert win_args_with.index("--env-file") < win_args_with.index("daemon run")

    win_without = service.get_service_manager(without_env, platform="win32").render_xml("on-demand")
    win_args_without = ET.fromstring(win_without).findtext("t:Actions/t:Exec/t:Arguments", namespaces=ns)
    assert "--env-file" not in win_args_without

    # Linux systemd --user unit
    sysd_with = service.get_service_manager(with_env, platform="linux", home_dir=home).render_unit()
    exec_line_with = next(line for line in sysd_with.splitlines() if line.startswith("ExecStart="))
    assert "--env-file" in exec_line_with
    assert resolved_env in exec_line_with
    assert exec_line_with.index("--env-file") < exec_line_with.index("daemon run")

    sysd_without = service.get_service_manager(without_env, platform="linux", home_dir=home).render_unit()
    exec_line_without = next(line for line in sysd_without.splitlines() if line.startswith("ExecStart="))
    assert "--env-file" not in exec_line_without

    # macOS launchd LaunchAgent plist
    plist_with = plistlib.loads(
        service.get_service_manager(with_env, platform="darwin", home_dir=home).render_plist("on-demand")
    )
    prog_with = plist_with["ProgramArguments"]
    assert prog_with[1:7] == ["-m", "knowledge_mcp.cli", "--env-file", resolved_env, "daemon", "run"]

    plist_without = plistlib.loads(
        service.get_service_manager(without_env, platform="darwin", home_dir=home).render_plist("on-demand")
    )
    assert "--env-file" not in plist_without["ProgramArguments"]


