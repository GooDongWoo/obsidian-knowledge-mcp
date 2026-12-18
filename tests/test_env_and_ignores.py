from pathlib import Path
import os
import pytest

from knowledge_mcp.config import Settings
from knowledge_mcp.documents import discover_sources


@pytest.mark.parametrize(
    ("expected_sources", "expected_sentinel"),
    [
        (["note.pdf"], None),
        pytest.param([], "loaded", marks=pytest.mark.env_loading),
    ],
)
def test_discovery_dotenv_loading_requires_explicit_marker(
    tmp_path, monkeypatch, expected_sources, expected_sentinel
):
    # discover_sources is imported during collection, before the autouse fixture.
    vault = tmp_path / "vault"
    vault.mkdir()
    (vault / "note.pdf").write_bytes(b"%PDF-1.4\n")
    (tmp_path / ".env").write_text(
        "KNOWLEDGE_DISCOVERY_SENTINEL=loaded\nKNOWLEDGE_EXTRA_IGNORES=**/*.pdf\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KNOWLEDGE_DISCOVERY_SENTINEL", raising=False)
    monkeypatch.delenv("KNOWLEDGE_EXTRA_IGNORES", raising=False)
    settings = Settings.from_paths(vault_root=vault, project_root=tmp_path)

    discovered = discover_sources(settings)

    assert [path.name for path in discovered] == expected_sources
    assert os.environ.get("KNOWLEDGE_DISCOVERY_SENTINEL") == expected_sentinel


@pytest.mark.env_loading
def test_cli_loads_fastmcp_settings_before_import(tmp_path):
    import os
    import subprocess
    import sys

    (tmp_path / ".env").write_text(
        "FASTMCP_CHECK_FOR_UPDATES=off\nFASTMCP_TELEMETRY_MODE=off\n", encoding="utf-8"
    )
    environment = os.environ.copy()
    for name in ("FASTMCP_CHECK_FOR_UPDATES", "FASTMCP_TELEMETRY_MODE", "KNOWLEDGE_PROJECT_ROOT"):
        environment.pop(name, None)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    subprocess.run(
        [sys.executable, "-c", "import knowledge_mcp.cli, fastmcp; "
         "assert fastmcp.settings.check_for_updates == 'off'; "
         "assert fastmcp.settings.telemetry_mode == 'off'"],
        cwd=tmp_path, env=environment, check=True, timeout=30,
    )


@pytest.mark.env_loading
def test_env_file_loading_in_settings(tmp_path, monkeypatch):
    vault = tmp_path / "my_vault"
    vault.mkdir()
    project = tmp_path / "my_project"
    project.mkdir()

    env_file = project / ".env"
    env_file.write_text(
        f'KNOWLEDGE_VAULT_ROOT="{vault.as_posix()}"\n'
        f'KNOWLEDGE_PROJECT_ROOT="{project.as_posix()}"\n'
        'KNOWLEDGE_QDRANT_URL="http://127.0.0.1:6333"\n',
        encoding="utf-8",
    )

    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(project)

    settings = Settings.from_env("test-client")
    assert settings.vault_root == vault.resolve()
    assert settings.project_root == project.resolve()
    assert settings.qdrant_url == "http://127.0.0.1:6333"


def test_missing_vault_root_raises_error(tmp_path, monkeypatch):
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.chdir(empty_dir)
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.setattr("knowledge_mcp.config._load_env_file", lambda *_: None)

    with pytest.raises(ValueError, match="KNOWLEDGE_VAULT_ROOT must be configured"):
        Settings.from_env("test-client")


def test_extra_ignores_from_env(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    (vault / "normal.md").write_text("public content", encoding="utf-8")
    (vault / "Private").mkdir()
    (vault / "Private" / "secret.md").write_text("private content", encoding="utf-8")
    (vault / "Personal").mkdir()
    (vault / "Personal" / "diary.md").write_text("diary content", encoding="utf-8")

    monkeypatch.setenv("KNOWLEDGE_EXTRA_IGNORES", "Private/**;Personal/**")

    settings = Settings.from_paths(vault_root=vault, project_root=project)
    discovered = [p.name for p in discover_sources(settings)]
    assert discovered == ["normal.md"]


def test_knowledgeignore_local(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    (project / ".knowledgeignore").write_text("*.tmp\n", encoding="utf-8")
    (project / ".knowledgeignore.local").write_text("hidden.md\n", encoding="utf-8")

    (vault / "visible.md").write_text("visible", encoding="utf-8")
    (vault / "draft.tmp").write_text("draft", encoding="utf-8")
    (vault / "hidden.md").write_text("hidden", encoding="utf-8")

    monkeypatch.delenv("KNOWLEDGE_EXTRA_IGNORES", raising=False)
    settings = Settings.from_paths(vault_root=vault, project_root=project)
    discovered = [p.name for p in discover_sources(settings)]
    assert discovered == ["visible.md"]


_REPO_ROOT = Path(__file__).resolve().parents[1]
_PROFILE_EXAMPLES = (".env.remote-vpn.example", ".env.remote-lan.example", ".env.sub.example")


@pytest.mark.env_loading
def test_profile_env_examples_parse_cleanly(monkeypatch):
    def _load(filename: str) -> Settings:
        for key in tuple(os.environ):
            if key.startswith(("KNOWLEDGE_", "FASTMCP_")):
                monkeypatch.delenv(key, raising=False)
        template_path = _REPO_ROOT / filename
        assert template_path.is_file(), f"Missing template: {template_path}"
        return Settings.from_env("test-client", env_file=template_path)

    base = _load(".env.example")
    assert base.node_role == "main"
    assert base.dense_model == "BAAI/bge-m3"
    assert base.reranker_model == "BAAI/bge-reranker-v2-m3"
    assert base.collection_name == "obsidian_knowledge_v1"
    assert base.qdrant_url == "http://127.0.0.1:26333"
    assert base.vault_root is not None

    remote_vpn = _load(".env.remote-vpn.example")
    assert remote_vpn.node_role == "main"
    assert remote_vpn.dense_model == "BAAI/bge-m3"
    assert remote_vpn.reranker_model == "BAAI/bge-reranker-v2-m3"
    assert remote_vpn.collection_name == "obsidian_knowledge_v1"
    assert remote_vpn.daemon_bind_host == "100.64.0.10"
    assert remote_vpn.daemon_port == 28765
    assert remote_vpn.allowed_hosts == ("100.64.0.10", "main-node.vpn.example")
    assert remote_vpn.bind_retry_seconds == 60.0
    assert remote_vpn.bind_retry_interval == 2.0
    assert remote_vpn.query_log_enabled is False
    assert remote_vpn.error_trace_log_enabled is False
    assert remote_vpn.vault_root is not None

    remote_lan = _load(".env.remote-lan.example")
    assert remote_lan.node_role == "main"
    assert remote_lan.dense_model == "BAAI/bge-m3"
    assert remote_lan.reranker_model == "BAAI/bge-reranker-v2-m3"
    assert remote_lan.collection_name == "obsidian_knowledge_v1"
    assert remote_lan.daemon_bind_host == "192.168.10.50"
    assert remote_lan.daemon_port == 28765
    assert remote_lan.allowed_hosts == ("192.168.10.50", "knowledge-server.lan.local")
    assert remote_lan.bind_retry_seconds == 30.0
    assert remote_lan.query_log_enabled is False
    assert remote_lan.error_trace_log_enabled is False
    assert remote_lan.vault_root is not None

    sub = _load(".env.sub.example")
    assert sub.node_role == "sub"
    assert sub.is_remote_mode is True
    assert sub.remote_daemon_url == "http://100.64.0.10:28765"
    assert sub.vault_root is None
    assert sub.api_token is None


def test_gitignore_tracks_env_examples_and_ignores_real_profiles():
    import subprocess

    ignored = subprocess.run(
        ["git", "check-ignore", ".env", ".env.remote-vpn", ".env.remote-lan", ".env.sub"],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ignored.returncode == 0
    assert ignored.stdout.splitlines() == [".env", ".env.remote-vpn", ".env.remote-lan", ".env.sub"]

    tracked_examples = subprocess.run(
        ["git", "check-ignore", ".env.example", *_PROFILE_EXAMPLES],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tracked_examples.returncode == 1
    assert tracked_examples.stdout.strip() == ""


def test_env_examples_contain_no_real_secret_tokens():
    for filename in (".env.example", *_PROFILE_EXAMPLES):
        template_path = _REPO_ROOT / filename
        assert template_path.is_file(), f"Missing template: {template_path}"
        content = template_path.read_text(encoding="utf-8")
        assert "kmcp_" not in content, f"Unexpected token prefix in {filename}"


def test_ordinary_tests_block_parent_knowledge_and_env_loading(tmp_path):
    from knowledge_mcp import config

    assert "KNOWLEDGE_ISOLATION_SENTINEL" not in os.environ
    (tmp_path / ".env").write_text("KNOWLEDGE_ISOLATION_SENTINEL=leaked\n", encoding="utf-8")
    config._load_env_file(tmp_path)
    assert "KNOWLEDGE_ISOLATION_SENTINEL" not in os.environ


def test_real_model_marker_is_checked_at_collection_before_env_cleanup(tmp_path):
    import shutil
    import subprocess
    import sys

    shutil.copy(_REPO_ROOT / "tests" / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_opt_in.py").write_text(
        "import pytest\n@pytest.mark.real_models\ndef test_probe():\n    assert False, 'opt-in reached'\n",
        encoding="utf-8",
    )
    environment = {k: v for k, v in os.environ.items() if not k.startswith("KNOWLEDGE_")}
    environment["PYTHONPATH"] = str(_REPO_ROOT / "src")
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "-o",
        "markers=real_models: real model opt-in",
        str(tmp_path),
    ]
    result = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and "1 skipped" in result.stdout
    environment["KNOWLEDGE_RUN_REAL_MODELS"] = "1"
    result = subprocess.run(command, cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 1 and "opt-in reached" in result.stdout
