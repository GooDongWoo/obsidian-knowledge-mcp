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
    return MultiModelStore(stores, LocalReranker(settings=settings)), log, indexers


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="knowledge-mcp")
    subparsers = parser.add_subparsers(dest="command")

    # serve command
    serve_parser = subparsers.add_parser("serve", help="Run MCP stdio proxy")
    serve_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
    serve_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
    serve_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")

    # daemon command
    daemon_parser = subparsers.add_parser("daemon", help="Manage background knowledge-mcp daemon")
    daemon_sub = daemon_parser.add_subparsers(dest="daemon_action")
    for action in ("start", "stop", "status", "run"):
        action_parser = daemon_sub.add_parser(action)
        action_parser.add_argument("--client", choices=("codex", "claude-code", "antigravity"), default="codex")
        action_parser.add_argument("--host", default=DEFAULT_DAEMON_HOST, help="Daemon host")
        action_parser.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help="Daemon port")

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
    args = _parser().parse_args(argv)
    command = args.command or "serve"
    client_name = getattr(args, "client", "codex")
    settings = Settings.from_env(client_name)

    host = getattr(args, "host", DEFAULT_DAEMON_HOST)
    port = getattr(args, "port", DEFAULT_DAEMON_PORT)

    try:
        if command == "daemon":
            action = getattr(args, "daemon_action", None) or "status"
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
            elif action == "status":
                running = is_daemon_running(port=port, host=host)
                pid = get_daemon_pid(settings.runtime_dir)
                if running:
                    print(f"Daemon is running on http://{host}:{port}/mcp (PID: {pid})")
                else:
                    print("Daemon is stopped.")
                return 0 if running else 1
            elif action == "run":
                run_daemon(settings, host=host, port=port)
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
    except Exception as exc:
        print(f"knowledge-mcp: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
