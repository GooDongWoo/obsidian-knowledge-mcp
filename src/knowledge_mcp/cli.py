"""Launcher for the shared HTTP daemon and its stdio protocol proxy."""

import argparse
import asyncio
from dataclasses import asdict, replace
import os
import sys

from .config import DEFAULT_DAEMON_HOST as _DEFAULT_DAEMON_HOST
from .config import DEFAULT_DAEMON_PORT as _DEFAULT_DAEMON_PORT
from .config import Settings, _load_env_file
from .qdrant_process import ensure_qdrant

# FastMCP reads its settings during import, before main() is entered.
_load_env_file()

from .daemon import (
    get_daemon_pid,
    is_daemon_running,
    run_daemon,
    start_daemon_process,
    stop_daemon_process,
)
from .service import get_service_manager
from .state import DATABASE_NAME, Manifest, OperationLog, index_lock


MODEL_COLLECTIONS = {
    "dragonkue/BGE-m3-ko": "obsidian_knowledge_bge_m3_ko_v1",
}

DEFAULT_DAEMON_HOST = os.environ.get("KNOWLEDGE_DAEMON_HOST", _DEFAULT_DAEMON_HOST)
DEFAULT_DAEMON_PORT = int(os.environ.get("KNOWLEDGE_DAEMON_PORT", str(_DEFAULT_DAEMON_PORT)))


def model_settings(settings: Settings) -> dict[str, Settings]:
    """Keep each model's vectors and manifest in a dedicated collection."""
    collections = MODEL_COLLECTIONS if settings.collection_name == MODEL_COLLECTIONS[Settings.DEFAULT_DENSE_MODEL] else {
        Settings.DEFAULT_DENSE_MODEL: settings.collection_name,
    }
    return {
        model: replace(settings, dense_model=model, collection_name=collection)
        for model, collection in collections.items()
    }


def _dependencies(settings: Settings, *, existing_index_only: bool = False):
    from .embeddings import LocalSentenceTransformerProvider, create_embedding_provider
    from .indexer import KnowledgeIndexer
    from .qdrant_store import KnowledgeStore
    from .retrieval import MultiModelStore
    from .reranker import LocalReranker

    log = None if existing_index_only else OperationLog(settings.runtime_dir)
    stores = {}
    indexers = {}
    for model, selected in model_settings(settings).items():
        provider = create_embedding_provider(model, settings=selected)
        tokenizer = provider.get_tokenizer()
        precision = getattr(provider, "effective_dtype", None)
        if isinstance(provider, LocalSentenceTransformerProvider) and precision not in {"float32", "bfloat16"}:
            raise RuntimeError("Embedding precision must be resolved before indexer construction")
        store = KnowledgeStore(selected, provider)
        stores[model] = store
        indexers[model] = KnowledgeIndexer(
            selected, store, tokenizer, embedding_precision=precision,
            manifest=Manifest(settings.runtime_dir, selected.collection_name, read_only=existing_index_only),
            operation_log=log,
        )
    retrieval_config = settings.vault_config.retrieval if settings.vault_config is not None else None
    return MultiModelStore(stores, LocalReranker(settings=settings), retrieval_config=retrieval_config), log, indexers


def _split_csv_values(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    parsed = [part.strip() for item in values for part in item.split(",") if part.strip()]
    return parsed or None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="knowledge-mcp")
    subparsers = parser.add_subparsers(dest="command")

    # serve command
    serve_parser = subparsers.add_parser("serve", help="Run MCP stdio proxy")
    serve_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
    serve_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    serve_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")

    # find command
    find_parser = subparsers.add_parser("find", help="Search the Vault via the running daemon")
    find_parser.add_argument("query", nargs="+", help="Search query text")
    find_parser.add_argument("-n", "--limit", type=int, default=None, help="Max results (defaults to configured retrieval.default_limit)")
    find_parser.add_argument("-t", "--document-type", action="append", help="Filter by document_type (repeatable or comma-separated)")
    find_parser.add_argument("-f", "--file-type", action="append", help="Filter by file_type (md, txt, pdf; repeatable or comma-separated)")
    find_parser.add_argument("--created-from", default=None, help="Filter created date from (YYYY-MM-DD)")
    find_parser.add_argument("--created-to", default=None, help="Filter created date to (YYYY-MM-DD)")
    find_parser.add_argument("--modified-from", default=None, help="Filter modified date from (YYYY-MM-DD)")
    find_parser.add_argument("--modified-to", default=None, help="Filter modified date to (YYYY-MM-DD)")
    find_parser.add_argument("--include-private", action="store_true", help="Include security: private documents")
    find_parser.add_argument("--no-rerank", action="store_true", help="Disable cross-encoder reranking")
    find_parser.add_argument("--embedding-model", default=None, help="Explicit embedding model name")
    find_parser.add_argument("--text", action="store_true", help="Print human-readable summary instead of JSON")
    find_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    find_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
    find_parser.add_argument("--timeout", type=float, default=30.0, help="HTTP request timeout in seconds")
    find_parser.add_argument("--wait-timeout", type=float, default=120.0, help="Daemon readiness wait timeout in seconds")
    find_parser.add_argument("--no-auto-start", action="store_true", help="Fail instead of starting a stopped daemon")
    find_parser.add_argument("--no-wait", action="store_true", help="Fail immediately if daemon is starting or indexing")
    find_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")

    # status command
    status_parser = subparsers.add_parser("status", help="Inspect daemon and index status")
    status_parser.add_argument("--text", action="store_true", help="Print human-readable summary instead of JSON")
    status_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    status_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
    status_parser.add_argument("--timeout", type=float, default=5.0, help="HTTP request timeout in seconds")

    # sync command
    sync_parser = subparsers.add_parser("sync", help="Trigger incremental sync via the running daemon")
    sync_parser.add_argument("--rebuild", action="store_true", help="Delete collection and rebuild index from scratch")
    sync_parser.add_argument("--force-full-hash", action="store_true", help="Read and hash every source even when file stats match")
    sync_parser.add_argument("--text", action="store_true", help="Print human-readable summary instead of JSON")
    sync_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    sync_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")
    sync_parser.add_argument("--timeout", type=float, default=300.0, help="HTTP request timeout in seconds")
    sync_parser.add_argument("--wait-timeout", type=float, default=120.0, help="Daemon readiness wait timeout in seconds")
    sync_parser.add_argument("--no-auto-start", action="store_true", help="Fail instead of starting a stopped daemon")
    sync_parser.add_argument("--no-wait", action="store_true", help="Fail immediately if daemon is still starting")
    sync_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")

    # daemon command
    def _add_daemon_target_args(subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
        subparser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
        subparser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")

    daemon_parser = subparsers.add_parser("daemon", help="Manage background knowledge-mcp daemon")
    daemon_sub = daemon_parser.add_subparsers(dest="daemon_action")
    for action in ("start", "stop", "status", "run"):
        action_parser = daemon_sub.add_parser(action)
        _add_daemon_target_args(action_parser)
        if action == "run":
            action_parser.add_argument("--background", action="store_true", help="Disable console log mirroring")

    install_parser = daemon_sub.add_parser("install", help="Install OS user service for persistent daemon launch")
    _add_daemon_target_args(install_parser)
    mode_group = install_parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--on-demand",
        dest="service_mode",
        action="store_const",
        const="on-demand",
        help="Register OS service without auto-starting at login (default)",
    )
    mode_group.add_argument(
        "--on-logon",
        dest="service_mode",
        action="store_const",
        const="on-logon",
        help="Register OS service and auto-start on user login",
    )
    install_parser.set_defaults(service_mode="on-demand")

    uninstall_parser = daemon_sub.add_parser("uninstall", help="Remove installed OS user service")
    _add_daemon_target_args(uninstall_parser)

    # index and rebuild commands
    for command in ("index", "rebuild"):
        sub = subparsers.add_parser(command)
        sub.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
        sub.add_argument("--force-full-hash", action="store_true", help="Read and hash every source even when file stats match")

    backfill = subparsers.add_parser("backfill-embedding-text", help="Check or fill reranker input in an existing index")
    backfill.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
    backfill.add_argument("--apply", action="store_true", help="Write missing payload after validation")

    return parser


async def _backfill_embedding_text(settings: Settings, *, apply: bool) -> bool:
    from .indexer import EmbeddingTextBackfillError, EmbeddingTextBackfillSummary

    manifest_path = settings.runtime_dir / DATABASE_NAME
    print(f"Vault: {settings.vault_root}")
    print(f"Manifest: {manifest_path}")
    try:
        if not manifest_path.is_file():
            raise FileNotFoundError
        store, _, indexers = _dependencies(settings, existing_index_only=True)
    except Exception:
        print(f"{settings.collection_name}: {asdict(EmbeddingTextBackfillSummary(blocked_sources=1))}")
        print("Could not open the existing index or load its tokenizer.", file=sys.stderr)
        return False

    succeeded = True
    try:
        for model, indexer in indexers.items():
            selected = store.stores[model]
            try:
                summary = await indexer.backfill_embedding_text(apply=apply)
            except EmbeddingTextBackfillError as exc:
                summary = exc.summary
                print(str(exc), file=sys.stderr)
                succeeded = False
            print(f"{selected.settings.collection_name}: {asdict(summary)}")
            succeeded &= summary.blocked_sources == 0
    finally:
        for selected in store.stores.values():
            await selected.client.close()
    return succeeded


def main(argv: list[str] | None = None) -> int:
    from . import daemon_client

    args = _parser().parse_args(argv)
    command = args.command or "serve"
    client_name = getattr(args, "client", "codex")
    host = getattr(args, "host", DEFAULT_DAEMON_HOST)
    port = getattr(args, "port", DEFAULT_DAEMON_PORT)

    try:
        if command in {"find", "status", "sync"}:
            daemon_client.configure_console_utf8()

            def _launch_daemon() -> int:
                try:
                    return start_daemon_process(Settings.from_env(client_name), port=port, host=host)
                except TimeoutError as exc:
                    raise daemon_client.DaemonTimeoutError(str(exc), code="startup_timeout") from None

            if command == "find":
                payload: dict[str, object] = {
                    "query": " ".join(args.query),
                    "include_private": args.include_private,
                    "rerank": not args.no_rerank,
                }
                if args.limit is not None:
                    payload["limit"] = args.limit
                document_type = _split_csv_values(args.document_type)
                if document_type is not None:
                    payload["document_type"] = document_type
                file_type = _split_csv_values(args.file_type)
                if file_type is not None:
                    payload["file_type"] = file_type
                for field in ("created_from", "created_to", "modified_from", "modified_to", "embedding_model"):
                    value = getattr(args, field)
                    if value is not None:
                        payload[field] = value

                result = daemon_client.find_via_daemon(
                    host,
                    port,
                    payload,
                    timeout=args.timeout,
                    wait_timeout=args.wait_timeout,
                    auto_start=not args.no_auto_start,
                    wait=not args.no_wait,
                    start_daemon=_launch_daemon,
                )
                print(daemon_client.format_find_text(result) if args.text else daemon_client.format_json(result))
                return daemon_client.EXIT_OK

            if command == "status":
                result = daemon_client.status_via_daemon(host, port, timeout=args.timeout)
                print(daemon_client.format_status_text(result) if args.text else daemon_client.format_json(result))
                return daemon_client.EXIT_OK

            result = daemon_client.sync_via_daemon(
                host,
                port,
                rebuild=args.rebuild,
                force_full_hash=args.force_full_hash,
                timeout=args.timeout,
                wait_timeout=args.wait_timeout,
                auto_start=not args.no_auto_start,
                wait=not args.no_wait,
                start_daemon=_launch_daemon,
            )
            print(daemon_client.format_sync_text(result) if args.text else daemon_client.format_json(result))
            return daemon_client.EXIT_OK if daemon_client.sync_succeeded(result) else daemon_client.EXIT_ERROR

        daemon_action = (getattr(args, "daemon_action", None) or "status") if command == "daemon" else None
        if command == "daemon" and daemon_action in {"stop", "status", "uninstall"}:
            settings = Settings.from_env(client_name, load_vault_config=False)
        else:
            settings = Settings.from_env(client_name)

        if command == "daemon":
            action = daemon_action
            if action == "start":
                if is_daemon_running(port=port, host=host):
                    pid = get_daemon_pid(settings.runtime_dir)
                    print(f"Daemon is already running on http://{host}:{port}/mcp (PID: {pid})")
                    return 0
                pid = start_daemon_process(settings, port=port, host=host)
                print(f"Daemon started on http://{host}:{port}/mcp (PID: {pid})")
                return 0
            elif action == "stop":
                stopped = stop_daemon_process(settings, port=port, host=host)
                if stopped:
                    print("Daemon stopped.")
                else:
                    print("Daemon was not running or failed to stop.")
                return 0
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
                    print(
                        f"Service: installed ({service_status.mode}, {service_status.backend}: {service_status.target})"
                    )
                else:
                    print(f"Service: not installed ({service_status.backend})")
                return 0 if running else 1
            elif action == "run":
                run_daemon(settings, host=host, port=port, background=args.background)
                return 0
            else:
                print(f"Unknown daemon action: {action}", file=sys.stderr)
                return 1

        if command == "serve":
            if not is_daemon_running(port=port, host=host):
                start_daemon_process(settings, port=port, host=host)
            import anyio
            from .proxy import run_stdio_proxy

            anyio.run(run_stdio_proxy, f"http://{host}:{port}/mcp", settings)
            return 0

        if command == "backfill-embedding-text":
            return 0 if asyncio.run(_backfill_embedding_text(settings, apply=args.apply)) else 1

        # index and rebuild
        ensure_qdrant(settings)
        store, operation_log, indexers = _dependencies(settings)

        async def sync_all(*, rebuild: bool = False) -> bool:
            if rebuild:
                # One writer lock covers collection removal and both fresh indexes.
                with index_lock(settings.runtime_dir):
                    for selected in store.stores.values():
                        if await selected.client.collection_exists(selected.settings.collection_name):
                            await selected.client.delete_collection(selected.settings.collection_name)
                    for indexer in indexers.values():
                        indexer.manifest.clear()
                    summaries = {
                        model: await indexer.sync(assume_locked=True, force_full_hash=args.force_full_hash)
                        for model, indexer in indexers.items()
                    }
            else:
                summaries = {model: await indexer.sync(force_full_hash=args.force_full_hash)
                             for model, indexer in indexers.items()}
            for model, summary in summaries.items():
                print(f"{model}: {asdict(summary)}", file=sys.stderr)
            return all(summary.status == "completed" for summary in summaries.values())

        if command in {"index", "rebuild"}:
            return 0 if asyncio.run(sync_all(rebuild=command == "rebuild")) else 1

        return 0
    except daemon_client.DaemonClientError as exc:
        print(f"knowledge-mcp: {exc}", file=sys.stderr)
        return exc.exit_code
    except Exception as exc:
        print(f"knowledge-mcp: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
