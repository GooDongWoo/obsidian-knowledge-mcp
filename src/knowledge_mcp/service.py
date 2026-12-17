"""Stdlib-only detached process spawning and cross-platform OS user services."""

from __future__ import annotations

from dataclasses import dataclass
import getpass
import json
import os
from pathlib import Path
import plistlib
import shlex
import subprocess
import sys
import tempfile
from typing import Any, Literal
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from .config import DEFAULT_DAEMON_HOST, DEFAULT_DAEMON_PORT, Settings


CREATE_BREAKAWAY_FROM_JOB = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
ServiceMode = Literal["on-demand", "on-logon"]
_TASK_XML_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


@dataclass(frozen=True, slots=True)
class SpawnResult:
    """Result of spawning a detached child process."""

    process: subprocess.Popen[Any]
    broke_away: bool


@dataclass(frozen=True, slots=True)
class ServiceStatus:
    """Installation and mode status of an OS user-level daemon service."""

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
    except OSError:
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


def _current_windows_user() -> str | None:
    username = os.environ.get("USERNAME", "").strip()
    domain = os.environ.get("USERDOMAIN", "").strip()
    if username:
        return f"{domain}\\{username}" if domain else username
    try:
        user = getpass.getuser().strip()
    except Exception:
        return None
    return user or None


def _resolve_path(path: Path | str) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return os.path.abspath(path)


def _daemon_python_executable(platform: str) -> str:
    if platform == "win32":
        pythonw = Path(sys.executable).parent / "pythonw.exe"
        if pythonw.is_file():
            return str(pythonw)
    return sys.executable


def _daemon_run_args(settings: Settings, host: str, port: int) -> list[str]:
    args = [
        "-m",
        "knowledge_mcp.cli",
    ]
    if settings.env_file is not None:
        args.extend(["--env-file", _resolve_path(settings.env_file)])
    args.extend([
        "daemon",
        "run",
        "--background",
        "--host",
        host,
        "--port",
        str(port),
        "--client",
        settings.client_name,
    ])
    return args


def _decode_service_output(data: bytes | str | None, *, platform: str) -> str:
    if data is None:
        return ""
    if isinstance(data, str):
        return data
    if platform == "win32":
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            try:
                return data.decode("utf-16")
            except UnicodeDecodeError:
                return data.decode("utf-16", errors="replace")
        if b"\x00" in data[:64]:
            try:
                return data.decode("utf-16-le")
            except UnicodeDecodeError:
                return data.decode("utf-8", errors="replace")
        for codec in ("utf-8", "oem", "mbcs"):
            try:
                return data.decode(codec)
            except (UnicodeDecodeError, LookupError):
                continue
        return data.decode("utf-8", errors="replace")
    return data.decode("utf-8", errors="replace")


def _run_service_cmd(
    cmd: list[str],
    *,
    check: bool = True,
    platform: str | None = None,
) -> subprocess.CompletedProcess[str]:
    target_platform = sys.platform if platform is None else platform
    kwargs: dict[str, Any] = {"capture_output": True, "check": False}
    if target_platform == "win32" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    raw = subprocess.run(cmd, **kwargs)
    stdout = _decode_service_output(raw.stdout, platform=target_platform)
    stderr = _decode_service_output(raw.stderr, platform=target_platform)
    completed = subprocess.CompletedProcess(
        getattr(raw, "args", cmd),
        raw.returncode,
        stdout=stdout,
        stderr=stderr,
    )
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
        """Register the daemon service with the OS user service manager."""
        raise NotImplementedError

    def uninstall(self) -> bool:
        """Unregister and remove the daemon service if installed."""
        raise NotImplementedError

    def start(self) -> None:
        """Start the registered daemon service."""
        raise NotImplementedError

    def stop(self) -> None:
        """Stop the running daemon service."""
        raise NotImplementedError

    def status(self) -> ServiceStatus:
        """Query whether the daemon service is installed for this project and its mode."""
        raise NotImplementedError


class WindowsTaskService(DaemonService):
    """Windows per-user Task Scheduler service (no admin privileges required)."""

    backend = "windows-task-scheduler"

    def __init__(self, settings: Settings, *, host: str = DEFAULT_DAEMON_HOST, port: int = DEFAULT_DAEMON_PORT) -> None:
        super().__init__(settings, host=host, port=port)
        suffix = "" if port == DEFAULT_DAEMON_PORT else f"-{port}"
        self.task_name = f"ObsidianKnowledgeDaemon{suffix}"
        self.marker_path = self.settings.runtime_dir / f"service-{self.task_name}.json"

    def render_xml(self, mode: ServiceMode) -> str:
        """Render the Task Scheduler XML definition for the requested mode."""
        mode = _validate_mode(mode)
        exe = xml_escape(_daemon_python_executable("win32"))
        args = xml_escape(subprocess.list2cmdline(_daemon_run_args(self.settings, self.host, self.port)))
        assert self.settings.project_root is not None
        workdir = xml_escape(_resolve_path(self.settings.project_root))
        user_id = _current_windows_user()
        user_id_tag = f"      <UserId>{xml_escape(user_id)}</UserId>\n" if user_id else ""
        triggers = (
            "  <Triggers>\n"
            "    <LogonTrigger>\n"
            "      <Enabled>true</Enabled>\n"
            f"{user_id_tag}"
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
            f"{user_id_tag}"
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
        """Create or replace the per-user scheduled task via schtasks /Create."""
        mode = _validate_mode(mode)
        xml_content = self.render_xml(mode)
        fd, tmp_name = tempfile.mkstemp(prefix="knowledge-task-", suffix=".xml")
        tmp_path = Path(tmp_name)
        try:
            os.close(fd)
            tmp_path.write_text(xml_content, encoding="utf-16")
            _run_service_cmd(
                ["schtasks", "/Create", "/TN", self.task_name, "/XML", str(tmp_path), "/F"],
                platform="win32",
            )
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        self.settings.runtime_dir.mkdir(parents=True, exist_ok=True)
        assert self.settings.project_root is not None
        self.marker_path.write_text(
            json.dumps(
                {
                    "task_name": self.task_name,
                    "project_root": _resolve_path(self.settings.project_root),
                }
            ),
            encoding="utf-8",
        )
        return ServiceStatus(installed=True, mode=mode, backend=self.backend, target=self.task_name)

    def uninstall(self) -> bool:
        """Delete the scheduled task if installed for this project."""
        if not self.status().installed:
            self.marker_path.unlink(missing_ok=True)
            return False
        _run_service_cmd(["schtasks", "/Delete", "/TN", self.task_name, "/F"], platform="win32")
        self.marker_path.unlink(missing_ok=True)
        return True

    def start(self) -> None:
        """Trigger the scheduled task immediately."""
        _run_service_cmd(["schtasks", "/Run", "/TN", self.task_name], platform="win32")

    def stop(self) -> None:
        """Stop the running scheduled task if active."""
        _run_service_cmd(["schtasks", "/End", "/TN", self.task_name], check=False, platform="win32")

    def status(self) -> ServiceStatus:
        """Query Task Scheduler XML and verify it targets this project's working directory."""
        not_installed = ServiceStatus(installed=False, mode=None, backend=self.backend, target=self.task_name)
        if not self.marker_path.is_file():
            return not_installed
        try:
            marker = json.loads(self.marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return not_installed
        if not isinstance(marker, dict) or marker.get("task_name") != self.task_name:
            return not_installed
        marker_root = marker.get("project_root")
        if (
            not isinstance(marker_root, str)
            or self.settings.project_root is None
            or os.path.normcase(_resolve_path(marker_root)) != os.path.normcase(_resolve_path(self.settings.project_root))
        ):
            return not_installed
        try:
            completed = _run_service_cmd(
                ["schtasks", "/Query", "/TN", self.task_name, "/XML"],
                check=False,
                platform="win32",
            )
        except OSError:
            return not_installed
        if completed.returncode != 0 or not isinstance(completed.stdout, str) or not completed.stdout.strip():
            return not_installed
        try:
            root = ET.fromstring(completed.stdout)
        except ET.ParseError:
            return not_installed
        ns = {"t": _TASK_XML_NS}
        workdir = root.findtext("t:Actions/t:Exec/t:WorkingDirectory", namespaces=ns)
        if not workdir or self.settings.project_root is None:
            return not_installed
        if os.path.normcase(_resolve_path(workdir)) != os.path.normcase(_resolve_path(self.settings.project_root)):
            return not_installed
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
        """Render the systemd user unit file content."""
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
        """Write the user unit file and configure on-demand or on-logon activation."""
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
        """Disable and remove the systemd user unit if installed for this project."""
        if not self.status().installed:
            return False
        _run_service_cmd(["systemctl", "--user", "disable", "--now", self.unit_name], check=False, platform="linux")
        self.unit_path.unlink(missing_ok=True)
        _run_service_cmd(["systemctl", "--user", "daemon-reload"], check=False, platform="linux")
        return True

    def start(self) -> None:
        """Start the systemd user unit."""
        _run_service_cmd(["systemctl", "--user", "start", self.unit_name], platform="linux")

    def stop(self) -> None:
        """Stop the systemd user unit."""
        _run_service_cmd(["systemctl", "--user", "stop", self.unit_name], check=False, platform="linux")

    def status(self) -> ServiceStatus:
        """Inspect the unit file and systemd enablement state."""
        not_installed = ServiceStatus(installed=False, mode=None, backend=self.backend, target=str(self.unit_path))
        if not self.unit_path.is_file():
            return not_installed
        try:
            text = self.unit_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return not_installed
        if f"WorkingDirectory={self.settings.project_root}" not in text.splitlines():
            return not_installed
        try:
            completed = _run_service_cmd(
                ["systemctl", "--user", "is-enabled", self.unit_name],
                check=False,
                platform="linux",
            )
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
        """Render the launchd LaunchAgent XML property list."""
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
        """Write the LaunchAgent plist and bootstrap it into the user's GUI domain."""
        mode = _validate_mode(mode)
        self.plist_path.parent.mkdir(parents=True, exist_ok=True)
        if self.plist_path.is_file():
            _run_service_cmd(["launchctl", "bootout", self._domain, str(self.plist_path)], check=False, platform="darwin")
        self.plist_path.write_bytes(self.render_plist(mode))
        _run_service_cmd(["launchctl", "bootstrap", self._domain, str(self.plist_path)], platform="darwin")
        return ServiceStatus(installed=True, mode=mode, backend=self.backend, target=str(self.plist_path))

    def uninstall(self) -> bool:
        """Bootout and remove the LaunchAgent plist if installed for this project."""
        if not self.status().installed:
            return False
        _run_service_cmd(["launchctl", "bootout", self._domain, str(self.plist_path)], check=False, platform="darwin")
        self.plist_path.unlink(missing_ok=True)
        return True

    def start(self) -> None:
        """Start the LaunchAgent via launchctl kickstart."""
        _run_service_cmd(["launchctl", "kickstart", f"{self._domain}/{self.label}"], platform="darwin")

    def stop(self) -> None:
        """Send SIGTERM to the running LaunchAgent."""
        _run_service_cmd(["launchctl", "kill", "SIGTERM", f"{self._domain}/{self.label}"], check=False, platform="darwin")

    def status(self) -> ServiceStatus:
        """Inspect the LaunchAgent plist for project ownership and RunAtLoad mode."""
        not_installed = ServiceStatus(installed=False, mode=None, backend=self.backend, target=str(self.plist_path))
        if not self.plist_path.is_file():
            return not_installed
        try:
            parsed = plistlib.loads(self.plist_path.read_bytes())
        except Exception:
            return not_installed
        if not isinstance(parsed, dict):
            return not_installed
        if parsed.get("WorkingDirectory") != str(self.settings.project_root):
            return not_installed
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
    """Return the OS-appropriate user-level DaemonService manager."""
    target_platform = sys.platform if platform is None else platform
    if target_platform == "win32":
        return WindowsTaskService(settings, host=host, port=port)
    if target_platform == "darwin":
        return LaunchdUserService(settings, host=host, port=port, home_dir=home_dir)
    return SystemdUserService(settings, host=host, port=port, home_dir=home_dir)
