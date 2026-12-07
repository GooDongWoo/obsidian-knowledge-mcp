from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import pytest

from knowledge_mcp.config import Settings
from knowledge_mcp.vault_config import VaultConfig, load_vault_config


def test_settings_resolve_vault_from_project(tmp_path, monkeypatch):
    project = tmp_path / "00_System" / "knowledge-mcp"
    project.mkdir(parents=True)
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.setenv("KNOWLEDGE_QDRANT_URL", "http://127.0.0.1:6333")
    settings = Settings.from_env("codex")
    assert settings.vault_root == tmp_path.resolve()
    assert settings.qdrant_url == Settings.DEFAULT_QDRANT_URL
    assert settings.collection_name == "obsidian_knowledge_bge_m3_ko_v1"
    assert settings.runtime_dir == project.resolve() / ".knowledge"
    assert settings.dense_model == "dragonkue/BGE-m3-ko"
    assert settings.client_name == "codex"
    with pytest.raises(FrozenInstanceError):
        settings.client_name = "other"


def test_settings_reject_unsafe_runtime_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))
    monkeypatch.setenv("KNOWLEDGE_QDRANT_URL", "https://remote.example")
    with pytest.raises(ValueError, match="KNOWLEDGE_QDRANT_URL"):
        Settings.from_env("codex")

    monkeypatch.delenv("KNOWLEDGE_QDRANT_URL")
    monkeypatch.setenv("KNOWLEDGE_DENSE_MODEL", "another-model")
    with pytest.raises(ValueError, match="KNOWLEDGE_DENSE_MODEL"):
        Settings.from_env("codex")


def test_settings_accept_bge_model(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))
    monkeypatch.setenv("KNOWLEDGE_DENSE_MODEL", "dragonkue/BGE-m3-ko")
    assert Settings.from_env("codex").dense_model == "dragonkue/BGE-m3-ko"


def test_settings_idle_timeout_defaults_to_zero_and_validates(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))
    assert Settings.from_env("codex").daemon_idle_timeout_minutes == 0

    monkeypatch.setenv("KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES", "60")
    assert Settings.from_env("codex").daemon_idle_timeout_minutes == 60

    monkeypatch.setenv("KNOWLEDGE_DAEMON_IDLE_TIMEOUT_MINUTES", "-5")
    with pytest.raises(ValueError, match="daemon_idle_timeout_minutes"):
        Settings.from_env("codex")


def test_settings_vault_config_defaults_and_project_file(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    from_paths_default = Settings.from_paths(vault_root=vault, project_root=project)
    assert from_paths_default.config_path is None
    assert from_paths_default.vault_config == VaultConfig.default()
    assert from_paths_default.vault_config.config_source == "defaults"

    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", "")
    from_env_default = Settings.from_env("codex")
    assert from_env_default.config_path is None
    assert from_env_default.vault_config == VaultConfig.default()

    (project / ".knowledge.yaml").write_text(
        "types:\n  default: wiki\nchunking:\n  max_tokens: 512\n",
        encoding="utf-8",
    )
    from_paths_file = Settings.from_paths(vault_root=vault, project_root=project)
    from_env_file = Settings.from_env("codex")
    for cfg_settings in (from_paths_file, from_env_file):
        assert cfg_settings.config_path is None
        assert cfg_settings.vault_config.config_source == "file"
        assert cfg_settings.vault_config.types.default == "wiki"
        assert cfg_settings.vault_config.chunking.max_tokens == 512


def test_settings_knowledge_config_path_override_and_fail_fast(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    configs_dir = project / "configs"
    vault.mkdir()
    configs_dir.mkdir(parents=True)

    (project / ".knowledge.yaml").write_text("types:\n  default: local\n", encoding="utf-8")
    rel_custom = configs_dir / "custom.yaml"
    rel_custom.write_text("types:\n  default: relative_custom\n", encoding="utf-8")
    abs_custom = tmp_path / "outside-custom.yaml"
    abs_custom.write_text("types:\n  default: absolute_custom\n", encoding="utf-8")

    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", "configs/custom.yaml")

    rel_settings = Settings.from_env("codex")
    assert rel_settings.config_path == rel_custom.resolve()
    assert rel_settings.vault_config.config_source == "custom_file"
    assert rel_settings.vault_config.types.default == "relative_custom"

    rel_from_paths = Settings.from_paths(
        vault_root=vault, project_root=project, config_path=Path("configs/custom.yaml")
    )
    assert rel_from_paths.config_path == rel_custom.resolve()
    assert rel_from_paths.vault_config.config_source == "custom_file"

    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", str(abs_custom))
    abs_settings = Settings.from_env("codex")
    assert abs_settings.config_path == abs_custom.resolve()
    assert abs_settings.vault_config.config_source == "custom_file"
    assert abs_settings.vault_config.types.default == "absolute_custom"

    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", "configs/missing.yaml")
    with pytest.raises(ValueError, match="not found"):
        Settings.from_env("codex")

    with pytest.raises(ValueError, match="not found"):
        Settings.from_paths(
            vault_root=vault, project_root=project, config_path=Path("configs/missing.yaml")
        )


def test_settings_fail_fast_on_invalid_yaml_and_preserve_or_reload_on_replace(tmp_path):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    cfg_file = project / ".knowledge.yaml"
    cfg_file.write_text("types:\n  default: initial\n", encoding="utf-8")
    settings = Settings.from_paths(vault_root=vault, project_root=project)
    assert settings.vault_config.types.default == "initial"

    with pytest.raises(ValueError, match="vault_config must be a VaultConfig instance"):
        replace(settings, vault_config="invalid")  # type: ignore[arg-type]

    # Mutate disk file after initial load: replace(dense_model=...) must keep immutable loaded config.
    cfg_file.write_text("types:\n  default: updated\n", encoding="utf-8")
    model_clone = replace(settings, dense_model="dragonkue/BGE-m3-ko", collection_name="c2")
    assert model_clone.vault_config is settings.vault_config
    assert model_clone.vault_config.types.default == "initial"

    # Explicit vault_config=None reloads from disk.
    reloaded = replace(settings, vault_config=None)
    assert reloaded.vault_config.types.default == "updated"

    # Unknown key typo fails fast.
    cfg_file.write_text("retrieval:\n  top_k: 5\n", encoding="utf-8")
    with pytest.raises(ValueError, match="top_k"):
        Settings.from_paths(vault_root=vault, project_root=project)

    # Syntax error fails fast.
    cfg_file.write_text("discovery: [unclosed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid YAML"):
        Settings.from_paths(vault_root=vault, project_root=project)


def test_repo_knowledge_yaml_example_replaces_legacy_template_and_parses_cleanly():
    repo_root = Path(__file__).resolve().parents[1]
    example_path = repo_root / ".knowledge.yaml.example"
    legacy_example_path = repo_root / ".knowledge-types.yaml.example"

    assert example_path.is_file()
    assert not legacy_example_path.exists()

    parsed = load_vault_config(repo_root, config_path=example_path)
    default_cfg = VaultConfig.default()
    assert parsed.config_source == "custom_file"
    assert replace(parsed, config_source="defaults") == default_cfg
    assert parsed.indexing_fingerprint() == default_cfg.indexing_fingerprint()


def test_settings_from_env_can_skip_vault_config_for_recovery(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    cfg_file = project / ".knowledge.yaml"
    cfg_file.write_text("discovery: [unclosed\n", encoding="utf-8")
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", str(project / "missing.yaml"))

    with pytest.raises(ValueError, match="not found"):
        Settings.from_env("codex")

    recovered = Settings.from_env("codex", load_vault_config=False)
    assert recovered.config_path is None
    assert recovered.vault_config == VaultConfig.default()
    assert recovered.vault_config.config_source == "defaults"
    assert recovered.project_root == project.resolve()
    assert recovered.runtime_dir == project.resolve() / ".knowledge"

    monkeypatch.delenv("KNOWLEDGE_CONFIG_PATH", raising=False)
    cfg_file.write_text("retrieval:\n  top_k: 5\n", encoding="utf-8")

    with pytest.raises(ValueError, match="top_k"):
        Settings.from_env("codex")

    recovered_unknown = Settings.from_env("codex", load_vault_config=False)
    assert recovered_unknown.config_path is None
    assert recovered_unknown.vault_config == VaultConfig.default()
