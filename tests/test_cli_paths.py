from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace

import pytest



def test_cli_accepts_full_rebuild():
    from knowledge_mcp.cli import _parser

    assert _parser().parse_args(["rebuild", "--client", "codex"]).command == "rebuild"


def test_cli_force_full_hash_reaches_indexer(tmp_path, monkeypatch):
    from knowledge_mcp import cli
    from knowledge_mcp.config import Settings
    from knowledge_mcp.indexer import IndexRunSummary

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    calls = []

    class Indexer:
        async def sync(self, **kwargs):
            calls.append(kwargs)
            return IndexRunSummary()

    monkeypatch.setattr(cli.Settings, "from_env", lambda _: settings)
    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (None, None, {"test": Indexer()}))
    assert cli.main(["index", "--force-full-hash"]) == 0
    assert calls == [{"force_full_hash": True}]


def test_cli_embedding_text_backfill_dry_run_and_blocked_exit(tmp_path, monkeypatch, capsys):
    from knowledge_mcp import cli
    from knowledge_mcp.config import Settings
    from knowledge_mcp.indexer import EmbeddingTextBackfillSummary
    from knowledge_mcp.state import Manifest

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    Manifest(settings.runtime_dir, settings.collection_name)
    calls = []

    class Client:
        async def close(self):
            calls.append("close")

    class Indexer:
        async def backfill_embedding_text(self, *, apply):
            calls.append(apply)
            return EmbeddingTextBackfillSummary(checked_points=2, missing_points=2, blocked_sources=int(apply))

    store = SimpleNamespace(settings=settings, client=Client())
    monkeypatch.setattr(cli.Settings, "from_env", lambda _: settings)

    def unexpected_start(_):
        raise AssertionError("backfill started Qdrant")

    monkeypatch.setattr(cli, "ensure_qdrant", unexpected_start)
    monkeypatch.setattr(cli, "_dependencies",
                        lambda _, *, existing_index_only: (SimpleNamespace(stores={"test": store}), None, {"test": Indexer()}))

    args = ["backfill-embedding-text", "--client", "codex"]
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert settings.collection_name in output
    assert "'checked_points': 2" in output
    assert "'missing_points': 2" in output
    assert cli.main([*args, "--apply"]) == 1
    assert "'blocked_sources': 1" in capsys.readouterr().out
    assert calls == [False, "close", True, "close"]


def test_cli_embedding_text_backfill_missing_manifest_is_not_created(tmp_path, monkeypatch):
    from knowledge_mcp import cli
    from knowledge_mcp.config import Settings

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    monkeypatch.setattr(cli.Settings, "from_env", lambda _: settings)
    assert cli.main(["backfill-embedding-text"]) == 1
    assert not settings.runtime_dir.exists()


def test_model_collections_returns_configured_model_and_collection(tmp_path):
    from knowledge_mcp import cli
    from knowledge_mcp.cli import model_settings
    from knowledge_mcp.config import Settings

    assert not hasattr(cli, "MODEL_COLLECTIONS")
    base = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    models = model_settings(base)
    assert set(models) == {"BAAI/bge-m3"}
    assert models["BAAI/bge-m3"].collection_name == "obsidian_knowledge_v1"


def test_model_collections_respect_custom_model_and_collection(tmp_path):
    from dataclasses import replace
    from knowledge_mcp.cli import model_settings
    from knowledge_mcp.config import Settings

    base = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    custom = replace(base, dense_model="sentence-transformers/all-MiniLM-L6-v2", collection_name="custom_knowledge")
    models = model_settings(custom)
    assert set(models) == {"sentence-transformers/all-MiniLM-L6-v2"}
    assert models["sentence-transformers/all-MiniLM-L6-v2"].collection_name == "custom_knowledge"


def test_rebuild_removes_collection_before_reindexing(tmp_path, monkeypatch):
    from knowledge_mcp import cli
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.config import Settings

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    calls = []

    @contextmanager
    def locked(_):
        calls.append("lock")
        yield
        calls.append("unlock")

    class Client:
        async def collection_exists(self, name):
            return True

        async def delete_collection(self, name):
            calls.append(f"delete:{name}")

    class Indexer:
        def __init__(self, name):
            self.name = name
            self.manifest = SimpleNamespace(clear=lambda: calls.append(f"clear:{name}"))

        async def sync(self, *, assume_locked=False, force_full_hash=False):
            assert assume_locked
            assert not force_full_hash
            calls.append(f"sync:{self.name}")
            return IndexRunSummary(added=1)

    models = cli.model_settings(settings)
    stores = {model: SimpleNamespace(settings=selected, client=Client()) for model, selected in models.items()}
    indexers = {model: Indexer(model) for model in models}
    monkeypatch.setattr(cli.Settings, "from_env", lambda _: settings)
    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(cli, "index_lock", locked)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (SimpleNamespace(stores=stores), None, indexers))

    assert cli.main(["rebuild"]) == 0
    assert calls == [
        "lock",
        "delete:obsidian_knowledge_v1",
        "clear:BAAI/bge-m3",
        "sync:BAAI/bge-m3",
        "unlock",
    ]


def test_serve_rejects_standalone_flag():
    import pytest
    from knowledge_mcp.cli import _parser

    with pytest.raises(SystemExit):
        _parser().parse_args(["serve", "--standalone"])


def test_daemon_application_starts_with_partial_file_failures(tmp_path, monkeypatch):
    import asyncio
    from fastmcp import Client
    from knowledge_mcp import cli
    from knowledge_mcp.daemon import create_daemon_application
    from knowledge_mcp.indexer import IndexRunSummary
    from knowledge_mcp.config import Settings
    from knowledge_mcp.state import OperationLog
    from test_server import FakeStore

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")

    class Indexer:
        async def sync(self, **kwargs):
            return IndexRunSummary(failed=1, error_codes=["parse_failed"])

    monkeypatch.setattr(cli, "ensure_qdrant", lambda _: None)
    monkeypatch.setattr(cli, "_dependencies", lambda _: (
        FakeStore(), OperationLog(settings.runtime_dir), {"bge": Indexer()},
    ))

    app = create_daemon_application(settings)

    async def exercise_lifespan():
        async with Client(app.mcp) as client:
            async with asyncio.timeout(2):
                while app.runtime_status["state"] in {"starting", "indexing"}:
                    await asyncio.sleep(.01)
            status = (await client.call_tool("knowledge-index-status", {})).data
            assert status["state"] == "error"
            assert status["last_error"] == "parse_failed"
            assert status["last_index"]["bge"]["failed"] == 1
            assert {tool.name for tool in await client.list_tools()} == {
                "qdrant-find", "knowledge-index-status", "knowledge-index-sync"
            }

    asyncio.run(exercise_lifespan())


def test_serve_proxy_starts_daemon_and_proxies(tmp_path, monkeypatch):
    from knowledge_mcp import cli
    from knowledge_mcp.config import Settings

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    calls = []

    monkeypatch.setattr(cli.Settings, "from_env", lambda _: settings)
    monkeypatch.setattr(cli, "is_daemon_running", lambda **kwargs: False)
    monkeypatch.setattr(cli, "start_daemon_process", lambda *args, **kwargs: calls.append("start_daemon"))
    monkeypatch.setattr("anyio.run", lambda fn, *args: calls.append(("proxy", args)))

    assert cli.main(["serve"]) == 0
    assert "start_daemon" in calls
    proxy_call = next(c for c in calls if isinstance(c, tuple) and c[0] == "proxy")
    assert proxy_call[1][0] == "http://127.0.0.1:28765/mcp"


def test_daemon_default_port_is_28765():
    from knowledge_mcp import cli
    from knowledge_mcp.cli import _parser
    from knowledge_mcp.config import DEFAULT_DAEMON_PORT, DEFAULT_DAEMON_URL
    from knowledge_mcp.proxy import create_stdio_proxy
    import inspect

    assert DEFAULT_DAEMON_PORT == 28765
    assert cli.DEFAULT_DAEMON_PORT == 28765
    assert DEFAULT_DAEMON_URL == "http://127.0.0.1:28765/mcp"
    assert _parser().parse_args(["serve"]).port is None
    assert _parser().parse_args(["daemon", "start"]).port is None
    assert inspect.signature(create_stdio_proxy).parameters["daemon_url"].default == "http://127.0.0.1:28765/mcp"


def test_cli_import_keeps_ml_and_mcp_out_of_client_process():
    import subprocess
    import sys

    subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, knowledge_mcp.cli, knowledge_mcp.daemon, knowledge_mcp.service, knowledge_mcp.vault_config, "
            "knowledge_mcp.auth, knowledge_mcp.runtime_settings, knowledge_mcp.optin_logging; "
            "heavy = {'torch', 'onnxruntime', 'fastembed', 'sentence_transformers', "
            "'fastmcp', 'mcp', 'pydantic', 'starlette', 'httpx2'}; "
            "loaded = heavy & sys.modules.keys(); "
            "assert not loaded, f'Unexpected heavy imports: {sorted(loaded)}'",
        ],
        check=True,
        timeout=30,
    )


def test_readme_contains_external_project_and_vault_paths():
    readme = Path(__file__).parents[1] / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert "KNOWLEDGE_PROJECT_ROOT" in text
    assert "KNOWLEDGE_VAULT_ROOT" in text
    assert ".knowledge" in text


def test_cli_find_parses_multiword_query_and_csv_filters(monkeypatch, capsys):
    import json
    from knowledge_mcp import cli

    captured = {}

    def unexpected_from_env(_):
        raise AssertionError("Settings.from_env should not be called when daemon is running")

    def fake_find(host, port, payload, **kwargs):
        captured["host"] = host
        captured["port"] = port
        captured["payload"] = payload
        captured["kwargs"] = kwargs
        return {
            "result": [
                {
                    "point_id": "p1",
                    "document": "Sample body",
                    "source_path": "note.md",
                    "heading_path": ["Heading"],
                    "start_line": 1,
                    "end_line": 3,
                    "score": 0.88,
                    "rerank_requested": False,
                    "rerank_applied": False,
                    "rerank_error": None,
                }
            ]
        }

    monkeypatch.setattr(cli.Settings, "from_env", unexpected_from_env)
    monkeypatch.setattr("knowledge_mcp.daemon_client.find_via_daemon", fake_find)

    code = cli.main([
        "find", "CUDA", "optimization",
        "-n", "5",
        "-t", "diary,experience",
        "-t", "award",
        "-f", "md,txt",
        "--created-from", "2025-01-01",
        "--created-to", "2025-12-31",
        "--modified-from", "2025-02-01",
        "--modified-to", "2025-11-30",
        "--include-private",
        "--no-rerank",
        "--no-auto-start",
        "--no-wait",
        "--port", "29999",
    ])
    assert code == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 29999
    assert captured["payload"] == {
        "query": "CUDA optimization",
        "limit": 5,
        "document_type": ["diary", "experience", "award"],
        "file_type": ["md", "txt"],
        "created_from": "2025-01-01",
        "created_to": "2025-12-31",
        "modified_from": "2025-02-01",
        "modified_to": "2025-11-30",
        "include_private": True,
        "rerank": False,
    }
    assert captured["kwargs"]["auto_start"] is False
    assert captured["kwargs"]["wait"] is False
    parsed_stdout = json.loads(capsys.readouterr().out)
    assert parsed_stdout["result"][0]["source_path"] == "note.md"


def test_cli_find_text_mode_and_error_exit_codes(monkeypatch, capsys):
    from knowledge_mcp import cli
    from knowledge_mcp.daemon_client import DaemonNotRunningError, DaemonNotReadyError, DaemonTimeoutError

    monkeypatch.setattr(
        "knowledge_mcp.daemon_client.find_via_daemon",
        lambda *a, **kw: {"result": []},
    )
    assert cli.main(["find", "missing", "--text"]) == 0
    assert capsys.readouterr().out.strip() == "No results found."

    for exc, expected_code in (
        (DaemonNotRunningError("not running"), 2),
        (DaemonNotReadyError("indexing"), 3),
        (DaemonTimeoutError("timed out"), 4),
    ):
        monkeypatch.setattr(
            "knowledge_mcp.daemon_client.find_via_daemon",
            lambda *a, _exc=exc, **kw: (_ for _ in ()).throw(_exc),
        )
        assert cli.main(["find", "query"]) == expected_code
        out = capsys.readouterr()
        assert out.out == ""
        assert str(exc) in out.err


def test_cli_status_and_sync_commands(monkeypatch, capsys):
    import json
    from knowledge_mcp import cli

    monkeypatch.setattr(cli.Settings, "from_env", lambda _: (_ for _ in ()).throw(AssertionError("unexpected from_env")))
    monkeypatch.setattr(
        "knowledge_mcp.daemon_client.status_via_daemon",
        lambda host, port, timeout: {"state": "ready", "phase": "idle", "collection": "c1", "point_count": 10, "status": "completed"},
    )
    assert cli.main(["status"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "ready"

    assert cli.main(["status", "--text"]) == 0
    assert "state: ready" in capsys.readouterr().out

    sync_captured = {}

    def fake_sync(host, port, **kwargs):
        sync_captured.update(kwargs)
        return {"m1": {"status": "partial", "added": 0, "changed": 0, "deleted": 0, "unchanged": 1, "skipped": 0, "failed": 1, "error_codes": ["parse_failed"]}}

    monkeypatch.setattr("knowledge_mcp.daemon_client.sync_via_daemon", fake_sync)
    assert cli.main(["sync", "--rebuild", "--force-full-hash"]) == 1
    assert sync_captured["rebuild"] is True
    assert sync_captured["force_full_hash"] is True
    assert json.loads(capsys.readouterr().out)["m1"]["failed"] == 1

    completed_payload = {
        "m1": {
            "status": "completed",
            "added": 1,
            "changed": 0,
            "deleted": 0,
            "unchanged": 2,
            "skipped": 0,
            "failed": 0,
            "error_codes": [],
        }
    }
    monkeypatch.setattr("knowledge_mcp.daemon_client.sync_via_daemon", lambda *a, **kw: completed_payload)
    assert cli.main(["sync"]) == 0
    assert json.loads(capsys.readouterr().out) == completed_payload
    assert cli.main(["sync", "--text"]) == 0
    assert "status=completed" in capsys.readouterr().out


def test_cli_find_option_forwarding_and_autostart_timeout(tmp_path, monkeypatch, capsys):
    from knowledge_mcp import cli
    from knowledge_mcp.config import Settings

    captured = {}

    def fake_find(host, port, payload, **kwargs):
        captured["host"] = host
        captured["port"] = port
        captured["payload"] = payload
        captured["kwargs"] = kwargs
        return {"result": []}

    monkeypatch.setattr("knowledge_mcp.daemon_client.find_via_daemon", fake_find)
    code = cli.main([
        "find", "test",
        "--embedding-model", "dragonkue/BGE-m3-ko",
        "--host", "127.0.0.2",
        "--port", "29876",
        "--timeout", "12.5",
        "--wait-timeout", "45.0",
    ])
    assert code == 0
    capsys.readouterr()
    assert captured["host"] == "127.0.0.2"
    assert captured["port"] == 29876
    assert captured["payload"]["embedding_model"] == "dragonkue/BGE-m3-ko"
    assert captured["kwargs"]["timeout"] == 12.5
    assert captured["kwargs"]["wait_timeout"] == 45.0

    # Exercise _launch_daemon forwarding Settings.from_env(client) and translating TimeoutError -> exit 4
    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    env_clients = []
    start_calls = []

    monkeypatch.setattr(cli.Settings, "from_env", lambda client: env_clients.append(client) or settings)

    def fake_start(selected, *, port, host):
        start_calls.append((selected, port, host))
        return 4321

    monkeypatch.setattr(cli, "start_daemon_process", fake_start)
    assert captured["kwargs"]["start_daemon"]() == 4321
    assert env_clients == ["codex"]
    assert start_calls == [(settings, 29876, "127.0.0.2")]

    def fake_find_calls_start(host, port, payload, **kwargs):
        return kwargs["start_daemon"]()

    monkeypatch.setattr("knowledge_mcp.daemon_client.find_via_daemon", fake_find_calls_start)
    monkeypatch.setattr(
        cli,
        "start_daemon_process",
        lambda *a, **kw: (_ for _ in ()).throw(TimeoutError("daemon startup timed out")),
    )
    assert cli.main(["find", "query", "--client", "claude-code"]) == 4
    err = capsys.readouterr().err
    assert "timed out" in err
    assert env_clients[-1] == "claude-code"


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
    monkeypatch.setattr(cli.Settings, "from_env", lambda _, **_kwargs: settings)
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

    assert cli.main(["daemon", "status"]) == 1
    assert "Service: not installed (windows-task-scheduler)" in capsys.readouterr().out

    assert cli.main(["daemon", "uninstall"]) == 0
    assert "not installed" in capsys.readouterr().out.lower()


def test_cli_daemon_run_forwards_background_flag(tmp_path, monkeypatch):
    from knowledge_mcp import cli
    from knowledge_mcp.config import Settings

    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    recorded = []

    monkeypatch.setattr(cli.Settings, "from_env", lambda _: settings)
    monkeypatch.setattr(cli, "run_daemon", lambda s, *, host, port, background: recorded.append((s, host, port, background)))

    assert cli.main(["daemon", "run", "--background"]) == 0
    assert cli.main(["daemon", "run"]) == 0
    assert recorded == [
        (settings, cli.DEFAULT_DAEMON_HOST, cli.DEFAULT_DAEMON_PORT, True),
        (settings, cli.DEFAULT_DAEMON_HOST, cli.DEFAULT_DAEMON_PORT, False),
    ]


def test_cli_find_omits_limit_by_default_and_forwards_explicit_limit(monkeypatch, capsys):
    from knowledge_mcp import cli

    payloads = []

    def fake_find(host, port, payload, **kwargs):
        payloads.append(payload)
        return {"result": []}

    monkeypatch.setattr("knowledge_mcp.daemon_client.find_via_daemon", fake_find)

    assert cli.main(["find", "default-query"]) == 0
    capsys.readouterr()
    assert "limit" not in payloads[-1]

    assert cli.main(["find", "explicit-query", "-n", "12"]) == 0
    capsys.readouterr()
    assert payloads[-1]["limit"] == 12


def test_format_status_text_displays_config_source(monkeypatch, capsys):
    from knowledge_mcp import cli
    from knowledge_mcp.daemon_client import format_status_text

    text = format_status_text({
        "state": "ready",
        "phase": "idle",
        "collection": "c1",
        "status": "completed",
        "point_count": 5,
        "config_source": "file",
    })
    assert "config_source: file" in text

    monkeypatch.setattr(
        "knowledge_mcp.daemon_client.status_via_daemon",
        lambda host, port, timeout: {
            "state": "ready",
            "phase": "idle",
            "collection": "c1",
            "point_count": 5,
            "status": "completed",
            "config_source": "custom_file",
        },
    )
    assert cli.main(["status", "--text"]) == 0
    assert "config_source: custom_file" in capsys.readouterr().out


def test_cli_dependencies_forwards_retrieval_config_to_multimodel_store(tmp_path, monkeypatch):
    from knowledge_mcp import cli, embeddings, indexer, qdrant_store, reranker, retrieval
    from knowledge_mcp.config import Settings

    vault = tmp_path / "vault"
    vault.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".knowledge.yaml").write_text(
        "retrieval:\n  rerank_candidates: 15\n  max_chunks_per_source: 4\n",
        encoding="utf-8",
    )
    settings = Settings.from_paths(vault_root=vault, project_root=project)

    class FakeProvider:
        effective_dtype = "float32"

        def get_tokenizer(self):
            return object()

    monkeypatch.setattr(embeddings, "create_embedding_provider", lambda model, settings: FakeProvider())
    monkeypatch.setattr(qdrant_store, "KnowledgeStore", lambda selected, provider: SimpleNamespace(settings=selected))
    monkeypatch.setattr(indexer, "KnowledgeIndexer", lambda *a, **kw: object())
    monkeypatch.setattr(reranker, "LocalReranker", lambda settings=None: object())

    captured = {}

    class SpyMultiModelStore:
        def __init__(self, stores, reranker=None, *, retrieval_config=None):
            captured["retrieval_config"] = retrieval_config

    monkeypatch.setattr(retrieval, "MultiModelStore", SpyMultiModelStore)

    cli._dependencies(settings)
    assert captured["retrieval_config"] == settings.vault_config.retrieval
    assert captured["retrieval_config"].rerank_candidates == 15
    assert captured["retrieval_config"].max_chunks_per_source == 4


def test_cli_daemon_stop_status_uninstall_recover_with_invalid_yaml_and_missing_config_path(
    tmp_path, monkeypatch, capsys
):
    from knowledge_mcp import cli
    from knowledge_mcp.service import ServiceStatus
    from knowledge_mcp.vault_config import VaultConfig

    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    cfg_file = project / ".knowledge.yaml"
    cfg_file.write_text("retrieval:\n  top_k: 5\n", encoding="utf-8")
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", str(project / "missing.yaml"))

    observed_settings = []

    class FakeService:
        def uninstall(self):
            return True

        def status(self):
            return ServiceStatus(
                installed=False,
                mode=None,
                backend="windows-task-scheduler",
                target="ObsidianKnowledgeDaemon",
            )

        def install(self, mode="on-demand"):
            raise AssertionError("install should not run when config is invalid")

    def fake_stop(settings, *, port, host):
        observed_settings.append(("stop", settings))
        return True

    def fake_service_manager(settings, *, host, port):
        observed_settings.append(("service", settings))
        return FakeService()

    def unexpected_start(*args, **kwargs):
        raise AssertionError("start_daemon_process should not run when config is invalid")

    def unexpected_run(*args, **kwargs):
        raise AssertionError("run_daemon should not run when config is invalid")

    monkeypatch.setattr(cli, "stop_daemon_process", fake_stop)
    monkeypatch.setattr(cli, "get_service_manager", fake_service_manager)
    monkeypatch.setattr(cli, "is_daemon_running", lambda **kwargs: True)
    monkeypatch.setattr(cli, "get_daemon_pid", lambda _: 4321)
    monkeypatch.setattr(cli, "start_daemon_process", unexpected_start)
    monkeypatch.setattr(cli, "run_daemon", unexpected_run)

    # stop, status, and uninstall succeed even with missing KNOWLEDGE_CONFIG_PATH and invalid .knowledge.yaml
    assert cli.main(["daemon", "stop"]) == 0
    assert "Daemon stopped." in capsys.readouterr().out

    assert cli.main(["daemon", "status"]) == 0
    assert "PID: 4321" in capsys.readouterr().out

    assert cli.main(["daemon"]) == 0
    assert "PID: 4321" in capsys.readouterr().out

    assert cli.main(["daemon", "uninstall"]) == 0
    assert "Daemon service removed." in capsys.readouterr().out

    # Test again with KNOWLEDGE_CONFIG_PATH unset so malformed .knowledge.yaml itself is reached if loaded
    monkeypatch.delenv("KNOWLEDGE_CONFIG_PATH", raising=False)
    cfg_file.write_text("discovery: [unclosed\n", encoding="utf-8")

    assert cli.main(["daemon", "stop"]) == 0
    assert "Daemon stopped." in capsys.readouterr().out

    assert cli.main(["daemon", "status"]) == 0
    assert "PID: 4321" in capsys.readouterr().out

    assert cli.main(["daemon", "uninstall"]) == 0
    assert "Daemon service removed." in capsys.readouterr().out

    for _, recorded in observed_settings:
        assert recorded.config_path is None
        assert recorded.vault_config == VaultConfig.default()

    # daemon start, install, and run still fail fast on invalid config
    for failing_args in (["daemon", "start"], ["daemon", "install"], ["daemon", "run"]):
        assert cli.main(failing_args) == 1
        assert "invalid YAML" in capsys.readouterr().err

    monkeypatch.setenv("KNOWLEDGE_CONFIG_PATH", str(project / "missing.yaml"))
    for failing_args in (["daemon", "start"], ["daemon", "install"], ["daemon", "run"]):
        assert cli.main(failing_args) == 1
        assert "not found" in capsys.readouterr().err


def test_cli_auth_set_password_provisions_local_token_and_tokens_revoke(tmp_path, monkeypatch, capsys):
    import io
    import json
    import sys
    from knowledge_mcp import cli
    from knowledge_mcp.auth import AuthStore, ClientAuthStore

    vault = tmp_path / "vault"
    project = tmp_path / "project"
    vault.mkdir()
    project.mkdir()

    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "main")
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(vault))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.delenv("KNOWLEDGE_API_TOKEN", raising=False)
    monkeypatch.delenv("KNOWLEDGE_DAEMON_BIND_HOST", raising=False)
    monkeypatch.delenv("KNOWLEDGE_DAEMON_HOST", raising=False)
    monkeypatch.delenv("KNOWLEDGE_DAEMON_PORT", raising=False)

    runtime_dir = project / ".knowledge"
    secret_pw = "super-secret-pass-123"
    monkeypatch.setattr(sys, "stdin", io.StringIO(secret_pw + "\n"))

    assert cli.main(["auth", "set-password", "--password-stdin"]) == 0
    captured = capsys.readouterr()
    assert secret_pw not in captured.out
    assert secret_pw not in captured.err
    assert "kmcp_" not in captured.out
    assert "kmcp_" not in captured.err

    auth_store = AuthStore(runtime_dir)
    assert auth_store.verify_password(secret_pw) is True

    client_store = ClientAuthStore(runtime_dir)
    saved_token = client_store.get_token("http://127.0.0.1:28765")
    assert saved_token is not None and saved_token.startswith("kmcp_")
    identity = auth_store.authenticate_bearer(saved_token)
    assert identity is not None
    assert identity.label == "local-main"
    first_token_id = identity.token_id

    assert cli.main(["auth", "tokens", "--json"]) == 0
    tokens_out = json.loads(capsys.readouterr().out)
    token_items = tokens_out["tokens"] if isinstance(tokens_out, dict) else tokens_out
    assert len(token_items) == 1
    assert token_items[0]["id"] == first_token_id
    assert token_items[0]["label"] == "local-main"
    assert "token_hash" not in token_items[0]

    assert cli.main(["auth", "tokens"]) == 0
    text_out = capsys.readouterr().out
    assert first_token_id in text_out
    assert "local-main" in text_out

    # Rotating password revokes the previous local-main token and provisions a fresh one.
    second_pw = "rotated-secret-pass-456"
    monkeypatch.setattr(sys, "stdin", io.StringIO(second_pw + "\n"))
    assert cli.main(["auth", "set-password", "--password-stdin"]) == 0
    rotated_out = capsys.readouterr()
    assert second_pw not in rotated_out.out
    assert "kmcp_" not in rotated_out.out
    assert auth_store.authenticate_bearer(saved_token) is None

    new_saved_token = client_store.get_token("http://127.0.0.1:28765")
    assert new_saved_token is not None and new_saved_token != saved_token
    new_identity = auth_store.authenticate_bearer(new_saved_token)
    assert new_identity is not None and new_identity.label == "local-main"

    # Revoking active token succeeds (exit 0); revoking again or unknown id fails (exit 1).
    assert cli.main(["auth", "revoke", new_identity.token_id]) == 0
    assert new_identity.token_id in capsys.readouterr().out
    assert auth_store.authenticate_bearer(new_saved_token) is None

    assert cli.main(["auth", "revoke", new_identity.token_id]) == 1
    assert capsys.readouterr().err.strip()
    assert cli.main(["auth", "revoke", "nonexistent-id"]) == 1
    assert capsys.readouterr().err.strip()


def test_cli_login_and_logout_persist_and_remove_client_token(tmp_path, monkeypatch, capsys):
    import io
    import sys
    from knowledge_mcp import cli
    from knowledge_mcp.auth import ClientAuthStore

    project = tmp_path / "sub_project"
    project.mkdir()
    remote_url = "http://100.64.0.10:28765"

    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "sub")
    monkeypatch.setenv("KNOWLEDGE_REMOTE_DAEMON_URL", remote_url)
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_API_TOKEN", raising=False)

    login_calls = []

    def fake_login(base_url, *, password, label, timeout=10.0):
        login_calls.append((base_url, password, label, timeout))
        return {
            "token": "kmcp_sub_secret_token",
            "token_id": "tok_sub_01",
            "label": label,
        }

    monkeypatch.setattr("knowledge_mcp.daemon_client.login_via_daemon", fake_login)
    monkeypatch.setattr(sys, "stdin", io.StringIO("remote-admin-pass\n"))

    assert cli.main(["login", "--label", "office-laptop", "--password-stdin", "--timeout", "15"]) == 0
    out = capsys.readouterr()
    assert login_calls == [(remote_url, "remote-admin-pass", "office-laptop", 15.0)]
    assert "tok_sub_01" in out.out
    assert "office-laptop" in out.out
    assert "kmcp_sub_secret_token" not in out.out
    assert "remote-admin-pass" not in out.out

    client_store = ClientAuthStore(project / ".knowledge")
    assert client_store.get_token(remote_url) == "kmcp_sub_secret_token"

    assert cli.main(["logout"]) == 0
    assert remote_url in capsys.readouterr().out
    assert client_store.get_token(remote_url) is None

    # Second logout is idempotent and exits 0.
    assert cli.main(["logout"]) == 0
    assert capsys.readouterr().out.strip()


def test_cli_sub_mode_blocks_local_commands_and_routes_remote(tmp_path, monkeypatch, capsys):
    from knowledge_mcp import cli
    from knowledge_mcp.auth import ClientAuthStore

    project = tmp_path / "sub_project"
    project.mkdir()
    remote_url = "http://100.64.0.10:28765"

    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "sub")
    monkeypatch.setenv("KNOWLEDGE_REMOTE_DAEMON_URL", remote_url)
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(project))
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_API_TOKEN", raising=False)

    ClientAuthStore(project / ".knowledge").save_token(
        remote_url,
        token="kmcp_saved_sub_token",
        token_id="tok_saved",
        label="sub-box",
    )

    # Local-only commands fail fast in sub mode.
    for blocked in (
        ["daemon", "start"],
        ["daemon", "stop"],
        ["daemon", "status"],
        ["daemon", "install"],
        ["index"],
        ["rebuild"],
        ["backfill-embedding-text"],
    ):
        assert cli.main(blocked) == 1
        assert "Only available in main mode (KNOWLEDGE_NODE_ROLE=main)." in capsys.readouterr().err

    for blocked_auth in (["auth", "tokens"], ["auth", "revoke", "abc"]):
        assert cli.main(blocked_auth) == 1
        assert "Auth management commands are only available in main mode (KNOWLEDGE_NODE_ROLE=main)." in capsys.readouterr().err

    # find, status, sync route to remote_daemon_url with saved token and remote_mode=True.
    captured_find = {}
    captured_status = {}
    captured_sync = {}

    def fake_find(host, port, payload, **kwargs):
        captured_find.update(host=host, port=port, payload=payload, kwargs=kwargs)
        return {"result": []}

    def fake_status(host, port, **kwargs):
        captured_status.update(host=host, port=port, kwargs=kwargs)
        return {"state": "ready", "phase": "idle", "collection": "c1", "point_count": 3, "status": "completed"}

    def fake_sync(host, port, **kwargs):
        captured_sync.update(host=host, port=port, kwargs=kwargs)
        return {"m1": {"status": "completed", "added": 0, "changed": 0, "deleted": 0, "unchanged": 1, "skipped": 0, "failed": 0, "error_codes": []}}

    monkeypatch.setattr("knowledge_mcp.daemon_client.find_via_daemon", fake_find)
    monkeypatch.setattr("knowledge_mcp.daemon_client.status_via_daemon", fake_status)
    monkeypatch.setattr("knowledge_mcp.daemon_client.sync_via_daemon", fake_sync)

    assert cli.main(["find", "remote-search"]) == 0
    capsys.readouterr()
    assert captured_find["kwargs"]["base_url"] == remote_url
    assert captured_find["kwargs"]["token"] == "kmcp_saved_sub_token"
    assert captured_find["kwargs"]["remote_mode"] is True
    assert captured_find["kwargs"]["auto_start"] is False
    assert captured_find["kwargs"]["start_daemon"] is None

    assert cli.main(["status"]) == 0
    capsys.readouterr()
    assert captured_status["kwargs"]["base_url"] == remote_url
    assert captured_status["kwargs"]["token"] == "kmcp_saved_sub_token"
    assert captured_status["kwargs"]["remote_mode"] is True

    assert cli.main(["sync"]) == 0
    capsys.readouterr()
    assert captured_sync["kwargs"]["base_url"] == remote_url
    assert captured_sync["kwargs"]["token"] == "kmcp_saved_sub_token"
    assert captured_sync["kwargs"]["remote_mode"] is True
    assert captured_sync["kwargs"]["auto_start"] is False
    assert captured_sync["kwargs"]["start_daemon"] is None

    # serve in sub mode never checks or starts a local daemon, and passes remote_mode=True + token.
    def unexpected_local(*args, **kwargs):
        raise AssertionError("sub mode must never touch local daemon lifecycle")

    proxy_calls = []

    async def fake_run_stdio_proxy(daemon_url, settings, timeout=None, *, token=None, remote_mode=False):
        proxy_calls.append((daemon_url, settings, token, remote_mode))

    monkeypatch.setattr(cli, "is_daemon_running", unexpected_local)
    monkeypatch.setattr(cli, "start_daemon_process", unexpected_local)
    monkeypatch.setattr("knowledge_mcp.proxy.run_stdio_proxy", fake_run_stdio_proxy)

    assert cli.main(["serve"]) == 0
    assert len(proxy_calls) == 1
    assert proxy_calls[0][0] == f"{remote_url}/mcp"
    assert proxy_calls[0][2] == "kmcp_saved_sub_token"
    assert proxy_calls[0][3] is True


@pytest.mark.env_loading
def test_cli_env_file_flag_selects_profile(tmp_path, monkeypatch, capsys):
    from knowledge_mcp import cli

    sub_project = tmp_path / "sub_profile_project"
    sub_project.mkdir()
    profile = tmp_path / ".env.sub"
    profile.write_text(
        "\n".join([
            "KNOWLEDGE_NODE_ROLE=sub",
            "KNOWLEDGE_REMOTE_DAEMON_URL=http://100.64.0.99:29900",
            f"KNOWLEDGE_PROJECT_ROOT={sub_project}",
            "KNOWLEDGE_API_TOKEN=profile-token-xyz",
        ]) + "\n",
        encoding="utf-8",
    )

    # Seed stale env values that --env-file must override (and register profile keys for monkeypatch cleanup).
    monkeypatch.setenv("KNOWLEDGE_NODE_ROLE", "main")
    monkeypatch.setenv("KNOWLEDGE_REMOTE_DAEMON_URL", "http://127.0.0.1:11111")
    monkeypatch.setenv("KNOWLEDGE_API_TOKEN", "stale-token")
    monkeypatch.delenv("KNOWLEDGE_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_VAULT_ROOT", raising=False)
    monkeypatch.delenv("KNOWLEDGE_DAEMON_BIND_HOST", raising=False)
    monkeypatch.delenv("KNOWLEDGE_DAEMON_PORT", raising=False)

    captured = {}

    def fake_status(host, port, **kwargs):
        captured.update(host=host, port=port, kwargs=kwargs)
        return {"state": "ready", "phase": "idle", "collection": "c1", "point_count": 1, "status": "completed"}

    monkeypatch.setattr("knowledge_mcp.daemon_client.status_via_daemon", fake_status)

    assert cli.main(["--env-file", str(profile), "status"]) == 0
    capsys.readouterr()
    assert captured["kwargs"]["base_url"] == "http://100.64.0.99:29900"
    assert captured["kwargs"]["token"] == "profile-token-xyz"
    assert captured["kwargs"]["remote_mode"] is True

    # Also verify --env-file updates daemon bind host and port for main profiles when --host/--port omitted.
    main_vault = tmp_path / "main_vault"
    main_project = tmp_path / "main_project"
    main_vault.mkdir()
    main_project.mkdir()
    main_profile = tmp_path / ".env.main"
    main_profile.write_text(
        "\n".join([
            "KNOWLEDGE_NODE_ROLE=main",
            f"KNOWLEDGE_VAULT_ROOT={main_vault}",
            f"KNOWLEDGE_PROJECT_ROOT={main_project}",
            "KNOWLEDGE_DAEMON_BIND_HOST=100.64.0.5",
            "KNOWLEDGE_DAEMON_PORT=29123",
        ]) + "\n",
        encoding="utf-8",
    )
    run_recorded = []
    monkeypatch.setattr(cli, "run_daemon", lambda s, *, host, port, background: run_recorded.append((s, host, port, background)))

    assert cli.main(["--env-file", str(main_profile), "daemon", "run"]) == 0
    assert len(run_recorded) == 1
    assert run_recorded[0][1] == "100.64.0.5"
    assert run_recorded[0][2] == 29123
    assert run_recorded[0][0].env_file == main_profile.resolve()
