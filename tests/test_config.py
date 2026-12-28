from dataclasses import FrozenInstanceError, replace
from pathlib import Path
import pytest

from knowledge_mcp.config import (
    DEFAULT_COLLECTION_NAME,
    DEFAULT_DAEMON_HOST,
    DEFAULT_DAEMON_PORT,
    DEFAULT_DENSE_MODEL,
    DEFAULT_RERANKER_MODEL,
    Settings,
    is_loopback_host,
    is_wildcard_host,
    normalize_daemon_base_url,
    normalize_local_qdrant_url,
    parse_allowed_hosts,
    resolve_local_connect_host,
)
from knowledge_mcp.vault_config import VaultConfig, load_vault_config


def test_settings_resolve_vault_from_project(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir(parents=True)
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    settings = Settings.from_env("codex")
    assert settings.vault_root == tmp_path.resolve()
    assert settings.qdrant_url == Settings.DEFAULT_QDRANT_URL == "http://127.0.0.1:26333"
    assert settings.collection_name == DEFAULT_COLLECTION_NAME == "obsidian_knowledge_v1"
    assert settings.runtime_dir == project.resolve() / ".knowledge"
    assert settings.dense_model == DEFAULT_DENSE_MODEL == "BAAI/bge-m3"
    assert settings.reranker_model == DEFAULT_RERANKER_MODEL == "BAAI/bge-reranker-v2-m3"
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
    monkeypatch.setenv("KNOWLEDGE_DENSE_MODEL", "   ")
    with pytest.raises(ValueError, match="KNOWLEDGE_DENSE_MODEL"):
        Settings.from_env("codex")

    monkeypatch.delenv("KNOWLEDGE_DENSE_MODEL")
    monkeypatch.setenv("KNOWLEDGE_RERANKER_MODEL", "   ")
    with pytest.raises(ValueError, match="KNOWLEDGE_RERANKER_MODEL"):
        Settings.from_env("codex")


def test_settings_accept_custom_and_legacy_models(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path / "vault"))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))

    monkeypatch.setenv("KNOWLEDGE_DENSE_MODEL", " sentence-transformers/all-MiniLM-L6-v2 ")
    monkeypatch.setenv("KNOWLEDGE_RERANKER_MODEL", " cross-encoder/ms-marco-MiniLM-L-6-v2 ")
    monkeypatch.setenv("KNOWLEDGE_COLLECTION", "custom_minilm_v1")
    custom = Settings.from_env("codex")
    assert custom.dense_model == "sentence-transformers/all-MiniLM-L6-v2"
    assert custom.reranker_model == "cross-encoder/ms-marco-MiniLM-L-6-v2"
    assert custom.collection_name == "custom_minilm_v1"

    # Legacy Korean profile remains valid without reindexing.
    monkeypatch.setenv("KNOWLEDGE_DENSE_MODEL", "dragonkue/BGE-m3-ko")
    monkeypatch.setenv("KNOWLEDGE_RERANKER_MODEL", "dragonkue/bge-reranker-v2-m3-ko")
    monkeypatch.setenv("KNOWLEDGE_COLLECTION", "obsidian_knowledge_bge_m3_ko_v1")
    legacy = Settings.from_env("codex")
    assert legacy.dense_model == "dragonkue/BGE-m3-ko"
    assert legacy.reranker_model == "dragonkue/bge-reranker-v2-m3-ko"
    assert legacy.collection_name == "obsidian_knowledge_bge_m3_ko_v1"


def test_normalize_local_qdrant_url_allows_arbitrary_loopback_ports_and_rejects_unsafe():
    assert normalize_local_qdrant_url("http://127.0.0.1:26333") == "http://127.0.0.1:26333"
    assert normalize_local_qdrant_url("http://127.0.0.1:6333") == "http://127.0.0.1:6333"
    assert normalize_local_qdrant_url("  HTTP://LocalHost:16333/  ") == "http://localhost:16333"
    assert normalize_local_qdrant_url("http://[::1]:26333") == "http://[::1]:26333"

    for bad in (
        "",
        "   ",
        "https://127.0.0.1:26333",
        "https://remote.example:26333",
        "http://192.168.1.5:6333",
        "http://0.0.0.0:26333",
        "http://127.0.0.1",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:26333/api",
        "http://127.0.0.1:26333?foo=1",
        "http://127.0.0.1:26333#frag",
        "http://user@127.0.0.1:26333",
    ):
        with pytest.raises(ValueError):
            normalize_local_qdrant_url(bad)


def test_settings_preserves_custom_loopback_qdrant_port_and_package_project_root_fallback(tmp_path, monkeypatch):
    import knowledge_mcp.config as cfg

    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "project"))
    monkeypatch.setenv("KNOWLEDGE_QDRANT_URL", "http://127.0.0.1:6333")
    settings = Settings.from_env("codex")
    assert settings.qdrant_url == "http://127.0.0.1:6333"

    fallback = Settings(
        vault_root=vault,
        runtime_dir=tmp_path / "runtime",
        qdrant_url="http://localhost:16333",
        collection_name=DEFAULT_COLLECTION_NAME,
        dense_model=DEFAULT_DENSE_MODEL,
        client_name="codex",
    )
    assert fallback.project_root == Path(cfg.__file__).resolve().parents[2]
    assert "00_System" not in str(fallback.project_root)
    assert fallback.qdrant_url == "http://localhost:16333"
    assert not hasattr(cfg, "DENSE_MODELS")
    for removed_field in ("onnx_gpu_mem_limit", "onnx_arena_extend_strategy", "onnx_intra_op_num_threads"):
        assert not hasattr(fallback, removed_field)


def test_packaging_and_ignore_defaults_are_generalized():
    repo_root = Path(__file__).resolve().parents[1]
    pyproject_text = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'license = "MIT"' in pyproject_text
    assert "Local-first, privacy-preserving MCP server for hybrid semantic and BM25 search across Obsidian Vaults" in pyproject_text
    for removed_dep in ("fastembed", "onnxruntime", "nvidia-cuda-runtime-cu12", "nvidia-cufft-cu12", "nvidia-cudnn-cu12"):
        assert removed_dep not in pyproject_text

    ignore_text = (repo_root / ".knowledgeignore").read_text(encoding="utf-8")
    assert "00_System/knowledge-mcp/" not in ignore_text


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


def test_host_helpers_and_url_normalization():
    for host in ("127.0.0.1", " localhost ", "::1", "[::1]", "LOCALHOST"):
        assert is_loopback_host(host) is True
    assert is_loopback_host("0.0.0.0") is False
    assert is_loopback_host("100.64.0.1") is False

    for host in ("0.0.0.0", " :: ", "[::]"):
        assert is_wildcard_host(host) is True
    assert is_wildcard_host("127.0.0.1") is False

    assert resolve_local_connect_host("0.0.0.0") == "127.0.0.1"
    assert resolve_local_connect_host("::") == "127.0.0.1"
    assert resolve_local_connect_host("[::]") == "127.0.0.1"
    assert resolve_local_connect_host("") == "127.0.0.1"
    assert resolve_local_connect_host(" 100.64.0.10 ") == "100.64.0.10"
    assert resolve_local_connect_host("[::1]") == "[::1]"
    assert resolve_local_connect_host("::1") == "[::1]"

    assert normalize_daemon_base_url("  http://100.64.0.10:28765/mcp/  ") == "http://100.64.0.10:28765"
    assert normalize_daemon_base_url("https://host.ts.net/sub/mcp") == "https://host.ts.net/sub"
    assert normalize_daemon_base_url("HTTP://127.0.0.1:28765/") == "http://127.0.0.1:28765"
    for bad in ("", "   ", "ftp://127.0.0.1:28765", "http:///mcp", "100.64.0.10:28765", "http://host:99999"):
        with pytest.raises(ValueError):
            normalize_daemon_base_url(bad)

    assert parse_allowed_hosts(None) == ()
    assert parse_allowed_hosts(" a.ts.net, b.ts.net ; a.ts.net \n c.ts.net , ") == (
        "a.ts.net",
        "b.ts.net",
        "c.ts.net",
    )


def test_sub_role_does_not_require_vault_root_or_vault_config(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    # Even if .knowledge.yaml is broken or absent, sub mode uses VaultConfig.default() without reading it.
    (project / ".knowledge.yaml").write_text("discovery: [unclosed\n", encoding="utf-8")

    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "SUB")
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.setenv("KNOWLEDGE_REMOTE_DAEMON_URL", " https://main-pc.ts.net:28765/mcp/ ")
    monkeypatch.setenv("KNOWLEDGE_API_TOKEN", "  secret-token  ")

    settings = Settings.from_env("codex")
    assert settings.node_role == "sub"
    assert settings.is_remote_mode is True
    assert settings.vault_root is None
    assert settings.vault_config == VaultConfig.default()
    assert settings.remote_daemon_url == "https://main-pc.ts.net:28765"
    assert settings.effective_daemon_base_url == "https://main-pc.ts.net:28765"
    assert settings.effective_mcp_url == "https://main-pc.ts.net:28765/mcp"
    assert settings.api_token == "secret-token"


def test_sub_role_requires_remote_daemon_url_and_main_requires_vault_root(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "sub")
    with pytest.raises(ValueError, match="KNOWLEDGE_REMOTE_DAEMON_URL"):
        Settings.from_env("codex")

    with pytest.raises(ValueError, match="vault_root is required when node_role is 'main'"):
        Settings(
            vault_root=None,
            runtime_dir=tmp_path / "runtime",
            qdrant_url=Settings.DEFAULT_QDRANT_URL,
            collection_name="col",
            dense_model=Settings.DEFAULT_DENSE_MODEL,
            client_name="codex",
        )


def test_bind_host_precedence_and_effective_allowed_hosts(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.setenv("KNOWLEDGE_DAEMON_HOST", "100.64.0.1")

    fallback_settings = Settings.from_env("codex")
    assert fallback_settings.daemon_bind_host == "100.64.0.1"
    assert fallback_settings.daemon_port == DEFAULT_DAEMON_PORT
    assert fallback_settings.effective_daemon_base_url == f"http://100.64.0.1:{DEFAULT_DAEMON_PORT}"
    assert fallback_settings.effective_mcp_url == f"http://100.64.0.1:{DEFAULT_DAEMON_PORT}/mcp"
    assert fallback_settings.effective_allowed_hosts == ["127.0.0.1", "localhost", "[::1]", "100.64.0.1"]

    monkeypatch.setenv("KNOWLEDGE_DAEMON_BIND_HOST", "0.0.0.0")
    monkeypatch.setenv("KNOWLEDGE_DAEMON_PORT", "29000")
    monkeypatch.setenv("KNOWLEDGE_ALLOWED_HOSTS", "my-pc.ts.net;100.64.0.5,my-pc.ts.net")

    wildcard_settings = Settings.from_env("codex")
    assert wildcard_settings.daemon_bind_host == "0.0.0.0"
    assert wildcard_settings.daemon_port == 29000
    assert wildcard_settings.effective_daemon_base_url == f"http://{DEFAULT_DAEMON_HOST}:29000"
    assert wildcard_settings.effective_allowed_hosts == [
        "127.0.0.1",
        "localhost",
        "[::1]",
        "my-pc.ts.net",
        "100.64.0.5",
    ]

    monkeypatch.setenv("KNOWLEDGE_ALLOWED_HOSTS", "my-pc.ts.net, *")
    assert Settings.from_env("codex").effective_allowed_hosts == ["*"]


def test_validation_rejects_invalid_network_retry_and_bool_flags(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))

    base = Settings.from_env("codex")
    assert base.query_log_enabled is False
    assert base.error_trace_log_enabled is False
    assert base.bind_retry_seconds == 60.0
    assert base.bind_retry_interval == 2.0
    assert base.env_file is None

    for raw_true in ("true", "1", "YES", "On"):
        monkeypatch.setenv("KNOWLEDGE_QUERY_LOG_ENABLED", raw_true)
        assert Settings.from_env("codex").query_log_enabled is True
    for raw_false in ("false", "0", "no", "OFF"):
        monkeypatch.setenv("KNOWLEDGE_ERROR_TRACE_LOG_ENABLED", raw_false)
        assert Settings.from_env("codex").error_trace_log_enabled is False

    monkeypatch.setenv("KNOWLEDGE_QUERY_LOG_ENABLED", "maybe")
    with pytest.raises(ValueError, match="KNOWLEDGE_QUERY_LOG_ENABLED"):
        Settings.from_env("codex")
    monkeypatch.delenv("KNOWLEDGE_QUERY_LOG_ENABLED")

    monkeypatch.setenv("KNOWLEDGE_ERROR_TRACE_LOG_ENABLED", "2")
    with pytest.raises(ValueError, match="KNOWLEDGE_ERROR_TRACE_LOG_ENABLED"):
        Settings.from_env("codex")
    monkeypatch.delenv("KNOWLEDGE_ERROR_TRACE_LOG_ENABLED")

    for bad_port in ("0", "65536", "not-a-port"):
        monkeypatch.setenv("KNOWLEDGE_DAEMON_PORT", bad_port)
        with pytest.raises(ValueError):
            Settings.from_env("codex")
    monkeypatch.delenv("KNOWLEDGE_DAEMON_PORT")
    with pytest.raises(ValueError, match="daemon_port"):
        replace(base, daemon_port=True)  # type: ignore[arg-type]

    for bad_retry in ("-1", "nan", "inf", "abc"):
        monkeypatch.setenv("KNOWLEDGE_BIND_RETRY_SECONDS", bad_retry)
        with pytest.raises(ValueError):
            Settings.from_env("codex")
    monkeypatch.delenv("KNOWLEDGE_BIND_RETRY_SECONDS")
    with pytest.raises(ValueError, match="bind_retry_seconds"):
        replace(base, bind_retry_seconds=False)  # type: ignore[arg-type]

    for bad_interval in ("0", "-0.5", "nan", "inf", "xyz"):
        monkeypatch.setenv("KNOWLEDGE_BIND_RETRY_INTERVAL", bad_interval)
        with pytest.raises(ValueError):
            Settings.from_env("codex")
    monkeypatch.delenv("KNOWLEDGE_BIND_RETRY_INTERVAL")
    with pytest.raises(ValueError, match="bind_retry_interval"):
        replace(base, bind_retry_interval=True)  # type: ignore[arg-type]

    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "worker")
    with pytest.raises(ValueError, match="node_role"):
        Settings.from_env("codex")


def test_settings_daemon_log_verbose_env_parsing_and_validation(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.delenv("KNOWLEDGE_DAEMON_LOG_VERBOSE", raising=False)

    default_settings = Settings.from_env("codex")
    assert default_settings.daemon_log_verbose is False

    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_VERBOSE", "true")
    assert Settings.from_env("codex").daemon_log_verbose is True

    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_VERBOSE", "0")
    assert Settings.from_env("codex").daemon_log_verbose is False

    monkeypatch.setenv("KNOWLEDGE_DAEMON_LOG_VERBOSE", "maybe")
    with pytest.raises(ValueError, match="KNOWLEDGE_DAEMON_LOG_VERBOSE"):
        Settings.from_env("codex")

    with pytest.raises(ValueError, match="daemon_log_verbose must be a bool"):
        replace(default_settings, daemon_log_verbose="true")  # type: ignore[arg-type]


@pytest.mark.env_loading
def test_explicit_env_file_overrides_existing_env_and_fails_when_missing(tmp_path, monkeypatch):
    import os
    from knowledge_mcp.config import _load_env_file

    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    default_env = tmp_path / ".env"
    default_env.write_text(
        f"KNOWLEDGE_VAULT_ROOT={vault}\n"
        f"KNOWLEDGE_PROJECT_ROOT={project}\n"
        "KNOWLEDGE_NODE_ROLE=main\n"
        "KNOWLEDGE_DAEMON_PORT=28765\n",
        encoding="utf-8",
    )
    sub_env = tmp_path / ".env.sub"
    sub_env.write_text(
        "KNOWLEDGE_NODE_ROLE=sub\n"
        "KNOWLEDGE_REMOTE_DAEMON_URL=http://100.64.0.20:29999/mcp\n"
        "KNOWLEDGE_API_TOKEN=profile-token\n"
        "KNOWLEDGE_QUERY_LOG_ENABLED=yes\n",
        encoding="utf-8",
    )
    project_profile = project / "profiles" / "sub.env"
    project_profile.parent.mkdir(parents=True)
    project_profile.write_text("KNOWLEDGE_PROFILE_MARKER=from-project\n", encoding="utf-8")

    tracked_keys = (
        "KNOWLEDGE_VAULT_ROOT",
        "KNOWLEDGE_PROJECT_ROOT",
        "KNOWLEDGE_NODE_ROLE",
        "KNOWLEDGE_DAEMON_PORT",
        "KNOWLEDGE_REMOTE_DAEMON_URL",
        "KNOWLEDGE_API_TOKEN",
        "KNOWLEDGE_QUERY_LOG_ENABLED",
        "KNOWLEDGE_ENV_FILE",
        "KNOWLEDGE_PROFILE_MARKER",
    )
    for key in tracked_keys:
        monkeypatch.delenv(key, raising=False)

    monkeypatch.chdir(tmp_path)
    try:
        # First load default .env
        main_settings = Settings.from_env("codex")
        assert main_settings.node_role == "main"
        assert main_settings.env_file == default_env.resolve()

        # Explicit env_file must override variables already populated from .env
        sub_settings = Settings.from_env("codex", env_file=Path(".env.sub"))
        assert sub_settings.node_role == "sub"
        assert sub_settings.remote_daemon_url == "http://100.64.0.20:29999"
        assert sub_settings.api_token == "profile-token"
        assert sub_settings.query_log_enabled is True
        assert sub_settings.env_file == sub_env.resolve()

        # Relative env_file falls back to project_dir when absent from cwd
        loaded_from_project = _load_env_file(project, env_file="profiles/sub.env", override=True)
        assert loaded_from_project == project_profile.resolve()
        assert os.environ.get("KNOWLEDGE_PROFILE_MARKER") == "from-project"

        # Missing explicit env_file fails fast
        with pytest.raises(ValueError, match="Explicit env file not found"):
            Settings.from_env("codex", env_file=tmp_path / "missing.env")

        # KNOWLEDGE_ENV_FILE missing fails fast
        monkeypatch.setenv("KNOWLEDGE_ENV_FILE", "does-not-exist.env")
        with pytest.raises(ValueError, match="Explicit env file not found"):
            Settings.from_env("codex")
    finally:
        for key in tracked_keys:
            os.environ.pop(key, None)


@pytest.mark.env_loading
def test_resolve_default_project_root_handles_source_checkout_and_wheel_installs(tmp_path, monkeypatch):
    import os
    import knowledge_mcp.cli as cli_mod
    import knowledge_mcp.config as cfg

    # Source checkout preserves repository root
    repo_root = Path(cfg.__file__).resolve().parents[2]
    assert cfg.resolve_default_project_root() == repo_root

    # Installed wheel (site-packages without pyproject.toml) falls back to user home dir
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    fake_wheel_file = tmp_path / "venv" / "lib" / "site-packages" / "knowledge_mcp" / "config.py"
    fake_wheel_file.parent.mkdir(parents=True)
    fake_wheel_file.write_text("", encoding="utf-8")

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    expected_user_root = (fake_home / cfg.DEFAULT_USER_RUNTIME_DIRNAME).resolve()
    assert cfg.resolve_default_project_root(fake_wheel_file) == expected_user_root

    # Settings.from_env, Settings(), _load_env_file, and cli._resolve_client_runtime all honor wheel fallback
    vault = tmp_path / "vault"
    vault.mkdir()
    expected_user_root.mkdir(parents=True, exist_ok=True)
    user_env = expected_user_root / ".env"
    user_env.write_text(f"KNOWLEDGE_VAULT_ROOT={vault}\n", encoding="utf-8")

    monkeypatch.setattr(cfg, "resolve_default_project_root", lambda module_file=None: expected_user_root)
    monkeypatch.setattr(cli_mod, "resolve_default_project_root", lambda module_file=None: expected_user_root)
    monkeypatch.delenv("KNOWLEDGE_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_ENV_FILE", raising=False)
    monkeypatch.chdir(tmp_path)

    try:
        loaded = Settings.from_env("codex")
        assert loaded.project_root == expected_user_root
        assert loaded.runtime_dir == expected_user_root / ".knowledge"
        assert loaded.env_file == user_env.resolve()

        direct = Settings(
            vault_root=vault,
            runtime_dir=expected_user_root / ".knowledge",
            qdrant_url=Settings.DEFAULT_QDRANT_URL,
            collection_name=DEFAULT_COLLECTION_NAME,
            dense_model=DEFAULT_DENSE_MODEL,
            client_name="codex",
        )
        assert direct.project_root == expected_user_root

        cli_runtime = cli_mod._resolve_client_runtime()
        assert cli_runtime.runtime_dir == expected_user_root / ".knowledge"

        # Explicit KNOWLEDGE_PROJECT_ROOT still overrides the wheel default
        explicit_project = tmp_path / "custom-project"
        explicit_project.mkdir()
        monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(explicit_project))
        overridden = Settings.from_env("codex")
        assert overridden.project_root == explicit_project.resolve()
        assert overridden.runtime_dir == explicit_project.resolve() / ".knowledge"
    finally:
        os.environ.pop("KNOWLEDGE_VAULT_ROOT", None)
        os.environ.pop("KNOWLEDGE_PROJECT_ROOT", None)


def test_release_manifest_and_mcp_ownership_marker_stay_in_sync():
    import json
    import tomllib

    repo_root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    server = json.loads((repo_root / "server.json").read_text(encoding="utf-8"))
    readme = (repo_root / "README.md").read_text(encoding="utf-8")

    pkg_name = pyproject["project"]["name"]
    pkg_version = pyproject["project"]["version"]
    assert server["version"] == pkg_version
    assert len(server["description"]) <= 100
    assert f"mcp-name: {server['name']}" in readme

    pypi_packages = [p for p in server["packages"] if p["registryType"] == "pypi"]
    assert len(pypi_packages) == 1
    assert pypi_packages[0]["identifier"] == pkg_name
    assert pypi_packages[0]["version"] == pkg_version



