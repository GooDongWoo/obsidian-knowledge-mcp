"""Incremental, per-source indexing with recoverable generation commits."""

import asyncio
from contextlib import nullcontext
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
from typing import Any, Callable

from qdrant_client import models

from .config import Settings
from .documents import Chunk, SourceDocument, chunk_document, discover_sources, parse_source
from .qdrant_store import KnowledgeStore
from .state import Manifest, ManifestEntry, OperationLog, async_index_lock, run_blocking


# Bump the implementation version whenever parsing/chunking semantics change.
PARSER_CHUNKER_SCHEMA = "documents-v2:400:60"
BACKFILL_BATCH_SIZE = 64
INDEXABLE_STATUSES = {"ready", "skipped_no_text", "skipped_large_file"}


@dataclass(slots=True)
class IndexRunSummary:
    added: int = 0
    changed: int = 0
    deleted: int = 0
    unchanged: int = 0
    skipped: int = 0
    failed: int = 0
    error_codes: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        return "partial" if self.failed else "completed"


@dataclass(slots=True)
class EmbeddingTextBackfillSummary:
    checked_points: int = 0
    missing_points: int = 0
    updated_points: int = 0
    blocked_sources: int = 0


class EmbeddingTextBackfillError(RuntimeError):
    def __init__(self, summary: EmbeddingTextBackfillSummary) -> None:
        self.summary = summary
        super().__init__("Embedding text write or verification failed. Run the dry run again to confirm progress.")


class KnowledgeIndexer:
    def __init__(
        self, settings: Settings, store: KnowledgeStore, tokenizer: Any, *,
        manifest: Manifest | None = None, operation_log: OperationLog | None = None,
        parser: Callable[[Path, Settings], SourceDocument] = parse_source,
        embedding_precision: str | None = None,
    ) -> None:
        self.settings = settings
        self.store = store
        self.tokenizer = tokenizer
        self.manifest = manifest if manifest is not None else Manifest(settings.runtime_dir, settings.collection_name)
        self.operation_log = operation_log
        if self.operation_log is None and not self.manifest.read_only:
            self.operation_log = OperationLog(settings.runtime_dir)
        self.parser = parser
        self.embedding_precision = embedding_precision
        self.progress = {"stage": "idle", "completed": 0, "total": 0}

    async def sync(self, *, assume_locked: bool = False, force_full_hash: bool = False) -> IndexRunSummary:
        """Serialize writers unless caller holds the index lock; store no document bodies."""
        if self.manifest.read_only:
            raise RuntimeError("Index sync requires a writable manifest")
        summary = IndexRunSummary()
        self.progress = {"stage": "waiting", "completed": 0, "total": 0}
        try:
            return await self._sync(summary, assume_locked=assume_locked, force_full_hash=force_full_hash)
        except asyncio.CancelledError:
            # Cancellation can arrive between generation swap and manifest
            # commit. Preserve recovery inputs and don't leave an old success
            # as the reported outcome of this interrupted run.
            self._failure(summary, "sync_cancelled")
            await run_blocking(self._record, summary)
            raise
        finally:
            self.progress["stage"] = "idle"

    async def _sync(self, summary: IndexRunSummary, *, assume_locked: bool, force_full_hash: bool) -> IndexRunSummary:
        async with nullcontext() if assume_locked else async_index_lock(self.settings.runtime_dir):
            stage = "schema_check_failed"
            try:
                await self.store.ensure_schema()
                stage = "discovery_failed"
                sources = await run_blocking(self._sources)
                self.progress = {"stage": "indexing", "completed": 0, "total": len(sources)}
                stage = "manifest_read_failed"
                completed = await run_blocking(self.manifest.completed_files)
                stage = "generation_check_failed"
                inventory = await self.store.collection_inventory()
            except Exception:
                self._failure(summary, stage)
                await run_blocking(self._record, summary)
                return summary

            cleanup_allowed = True
            inventory_dirty = False
            for source_path, path in sources.items():
                stage = "source_read_failed"
                try:
                    previous = completed.get(source_path)
                    source_state = await run_blocking(self._source_state, path)
                    matches = previous and inventory.matches(
                        source_path, previous.generation, previous.point_count, previous.point_ids,
                    )
                    if not force_full_hash and matches and all(
                        getattr(previous, key) == value for key, value in source_state.items()
                    ):
                        summary.unchanged += 1
                        continue
                    file_hash, generation = await run_blocking(self._fingerprint, path)
                    stage = "source_changed_during_parse"
                    if await run_blocking(self._source_state, path) != source_state:
                        self._failure(summary, stage)
                        continue
                    if matches and previous.generation == generation:
                        stage = "manifest_commit_failed"
                        await run_blocking(self.manifest.mark_complete, source_path, file_hash, generation,
                                          previous.point_count, previous.point_ids, **source_state)
                        summary.unchanged += 1
                        continue
                    stage = "parse_failed"
                    document = await run_blocking(self.parser, path, self.settings)
                    if document.status not in INDEXABLE_STATUSES:
                        self._failure(summary, "parse_failed")
                        continue
                    stage = "chunk_failed"
                    chunks = await run_blocking(self._chunks, document)
                    stage = "source_changed_during_parse"
                    if (await run_blocking(self._fingerprint, path) != (file_hash, generation)
                            or await run_blocking(self._source_state, path) != source_state):
                        self._failure(summary, stage)
                        continue
                    stage = "qdrant_replace_failed"
                    point_ids = await self.store.replace_generation(
                        source_path, generation, chunks, file_hash=file_hash,
                    )
                    inventory.replace(source_path, generation, point_ids)
                    stage = "manifest_commit_failed"
                    await run_blocking(self.manifest.mark_complete, source_path, file_hash, generation,
                                      len(point_ids), point_ids, **source_state)
                    if document.status in {"skipped_no_text", "skipped_large_file"}:
                        summary.skipped += 1
                    elif previous:
                        summary.changed += 1
                    else:
                        summary.added += 1
                except Exception:
                    self._failure(summary, stage)
                    if stage == "manifest_commit_failed":
                        cleanup_allowed = False
                    elif stage == "qdrant_replace_failed":
                        # A failed upsert/delete may have written some points.
                        # Refresh before cleanup instead of trusting the snapshot.
                        inventory_dirty = True
                finally:
                    self.progress["completed"] += 1

            self.progress["stage"] = "cleanup"
            for source_path in sorted(set(completed) - set(sources)):
                stage = "qdrant_delete_failed"
                try:
                    await self.store.delete_source(source_path)
                    inventory.remove(source_path)
                    stage = "manifest_remove_failed"
                    await run_blocking(self.manifest.remove, source_path)
                    summary.deleted += 1
                except Exception:
                    self._failure(summary, stage)
                    if stage == "qdrant_delete_failed":
                        inventory_dirty = True

            # A swap may delete the old generation and crash before committing
            # SQLite. Reindex it first; on failed recovery keep surviving points.
            if cleanup_allowed:
                stage = "orphan_cleanup_failed"
                try:
                    if inventory_dirty:
                        inventory = await self.store.collection_inventory()
                    committed = await run_blocking(self.manifest.completed_files)
                    for source_path, entry in committed.items():
                        if not inventory.matches(
                            source_path, entry.generation, entry.point_count, entry.point_ids,
                        ):
                            cleanup_allowed = False
                            break
                    if cleanup_allowed:
                        await self.store.cleanup_orphans(
                            {path: entry.generation for path, entry in committed.items()}, inventory=inventory,
                        )
                except Exception:
                    self._failure(summary, stage)
            await run_blocking(self._record, summary)
        return summary

    async def backfill_embedding_text(self, *, apply: bool = False) -> EmbeddingTextBackfillSummary:
        """Add only verified embedding payload to an existing collection."""
        summary = EmbeddingTextBackfillSummary()
        client = self.store.client
        collection = self.settings.collection_name
        async with async_index_lock(self.settings.runtime_dir):
            try:
                completed = await run_blocking(self.manifest.completed_files)
                summary.checked_points = sum(entry.point_count for entry in completed.values())
                info = await client.get_collection(collection)
                if info.config.metadata != {
                    "schema_version": 1, "vault_id": str(self.store.vault_id),
                    "dense_model": self.settings.dense_model, "bm25_model": "qdrant/bm25",
                    "bm25_options": self.settings.vault_config.retrieval.bm25_options(),
                }:
                    summary.blocked_sources = max(1, len(completed))
                    return summary
                inventory = await self.store.collection_inventory()
                sources = await run_blocking(self._sources)
                if not await run_blocking(self.settings.vault_root.is_dir):
                    summary.blocked_sources = max(1, len(completed))
                    return summary
            except Exception:
                summary.blocked_sources = 1
                return summary

            point_ids_by_source: dict[str | None, set[str | int]] = {}
            for (source_path, _), point_ids in inventory.generations.items():
                point_ids_by_source.setdefault(source_path, set()).update(point_ids)

            pending: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
            all_sources = set(sources) | set(completed) | set(point_ids_by_source)
            for source_path in sorted(all_sources, key=lambda path: (path is None, path)):
                try:
                    point_ids = sorted(point_ids_by_source.get(source_path, ()), key=str)
                    records = {}
                    for start in range(0, len(point_ids), BACKFILL_BATCH_SIZE):
                        batch = await client.retrieve(
                            collection, point_ids[start:start + BACKFILL_BATCH_SIZE],
                            with_payload=["document", "metadata", "embedding_text"],
                        )
                        for point in batch:
                            records[point.id] = point.payload or {}
                    summary.missing_points += sum("embedding_text" not in payload for payload in records.values())
                    if source_path not in sources or source_path not in completed:
                        summary.blocked_sources += 1
                        continue

                    entry = completed[source_path]
                    if (len(entry.point_ids) != entry.point_count
                            or set(entry.point_ids) != set(point_ids)
                            or set(records) != set(point_ids)
                            or not inventory.matches(source_path, entry.generation, entry.point_count, entry.point_ids)):
                        summary.blocked_sources += 1
                        continue
                    source_state, changes = await run_blocking(
                        self._prepare_embedding_text, sources[source_path], source_path, entry, records,
                    )
                    if changes:
                        pending[source_path] = source_state, changes
                except Exception:
                    summary.blocked_sources += 1

            if summary.blocked_sources or not apply:
                return summary

            for source_path, (source_state, changes) in pending.items():
                entry = completed[source_path]
                path = sources[source_path]
                items = list(changes.items())
                for start in range(0, len(items), BACKFILL_BATCH_SIZE):
                    try:
                        still_matches = (
                            await run_blocking(self._fingerprint, path) == (entry.content_hash, entry.generation)
                            and await run_blocking(self._backfill_source_state, path) == source_state
                        )
                    except Exception:
                        still_matches = False
                    if not still_matches:
                        summary.blocked_sources += 1
                        return summary

                    await self._apply_embedding_text(
                        source_path, entry, dict(items[start:start + BACKFILL_BATCH_SIZE]), summary,
                    )
            return summary

    def _prepare_embedding_text(
        self, path: Path, source_path: str, entry: ManifestEntry, payloads: dict[str, dict[str, Any]],
    ) -> tuple[dict[str, Any], dict[str, str]]:
        source_state = self._backfill_source_state(path)
        expected = (entry.content_hash, entry.generation)
        if self._fingerprint(path) != expected:
            raise ValueError("Source fingerprint differs from manifest")
        document = self.parser(path, self.settings)
        if document.status not in INDEXABLE_STATUSES or document.source_path != source_path:
            raise ValueError("Source could not be reproduced")
        chunks = self._chunks(document)
        if (self._fingerprint(path) != expected or self._backfill_source_state(path) != source_state
                or len(chunks) != entry.point_count):
            raise ValueError("Source changed while reproducing its chunks")

        changes: dict[str, str] = {}
        for index, (point_id, chunk) in enumerate(zip(entry.point_ids, chunks, strict=True)):
            payload = payloads[point_id]
            metadata = payload.get("metadata", {})
            if (
                payload.get("document") != chunk.document
                or metadata.get("source_path") != source_path
                or metadata.get("generation") != entry.generation
                or metadata.get("file_hash") != entry.content_hash
                or type(metadata.get("chunk_index")) is not int
                or metadata["chunk_index"] != index or chunk.chunk_index != index
                or metadata.get("heading_path") != list(chunk.heading_path)
                or metadata.get("code_blocks", []) != list(chunk.code_blocks)
                or metadata.get("related_links_lines") != chunk.related_links_lines
            ):
                raise ValueError("Stored point differs from the reproduced chunk")
            if "embedding_text" in payload:
                if payload["embedding_text"] != chunk.embedding_text:
                    raise ValueError("Stored embedding text differs from the reproduced input")
            else:
                changes[point_id] = chunk.embedding_text
        return source_state, changes

    async def _apply_embedding_text(
        self, source_path: str, entry: ManifestEntry, changes: dict[str, str], summary: EmbeddingTextBackfillSummary,
    ) -> None:
        client = self.store.client
        collection = self.settings.collection_name
        field = models.PayloadField(key="embedding_text")
        conditions = [
            models.FieldCondition(key=f"metadata.{key}", match=models.MatchValue(value=value))
            for key, value in {"source_path": source_path, "generation": entry.generation,
                               "file_hash": entry.content_hash}.items()
        ]
        operations = [
            models.SetPayloadOperation(set_payload=models.SetPayload(
                payload={"embedding_text": text},
                filter=models.Filter(
                    must=[*conditions, models.HasIdCondition(has_id=[point_id]), models.IsEmptyCondition(is_empty=field)],
                    must_not=[models.IsNullCondition(is_null=field)],
                ),
            ))
            for point_id, text in changes.items()
        ]
        try:
            results = await client.batch_update_points(collection, operations, wait=True)
            completed = len(results) == len(changes) and all(
                result.status == models.UpdateStatus.COMPLETED for result in results
            )
        except Exception:
            completed = False

        try:
            records = await client.retrieve(collection, list(changes), with_payload=["embedding_text"])
        except Exception:
            raise EmbeddingTextBackfillError(summary) from None
        values = {point.id: point.payload or {} for point in records}
        confirmed = sum(values.get(point_id, {}).get("embedding_text") == text for point_id, text in changes.items())
        summary.updated_points += confirmed
        summary.missing_points -= sum("embedding_text" in payload for payload in values.values())
        if not completed or confirmed != len(changes):
            raise EmbeddingTextBackfillError(summary)

    def _chunks(self, document: SourceDocument) -> list[Chunk]:
        return chunk_document(
            document,
            self.tokenizer,
            chunking_config=self.settings.vault_config.chunking,
        )

    def _sources(self) -> dict[str, Path]:
        root = self.settings.vault_root.resolve()
        return {path.relative_to(root).as_posix(): path for path in discover_sources(self.settings)}

    def _fingerprint(self, path: Path) -> tuple[str, str]:
        file_hash = sha256(path.read_bytes()).hexdigest()
        inputs = {"file_hash": file_hash, **self._metadata_inputs(path), **self._indexing_inputs()}
        generation = self._signature(inputs)
        return file_hash, generation

    def _source_state(self, path: Path) -> dict[str, Any]:
        stat = path.stat()
        return {"mtime_ns": stat.st_mtime_ns, "size": stat.st_size,
                "metadata_signature": self._signature(self._metadata_inputs(path)),
                "indexing_version": self._signature(self._indexing_inputs())}

    def _backfill_source_state(self, path: Path) -> dict[str, Any]:
        def metadata_stat(candidate: Path) -> tuple[int, int, int, int] | None:
            try:
                stat = candidate.stat()
            except FileNotFoundError:
                return None
            return stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size

        return {
            **self._source_state(path),
            "metadata_stats": tuple(metadata_stat(candidate) for candidate in self._metadata_paths(path)),
        }

    def _metadata_paths(self, path: Path) -> tuple[Path, ...]:
        return (path.with_name(path.name + self.settings.vault_config.metadata.sidecar_suffix),)

    def _metadata_inputs(self, path: Path) -> dict[str, Any]:
        (sidecar,) = self._metadata_paths(path)
        return {
            "sidecar_hash": sha256(sidecar.read_bytes()).hexdigest() if sidecar.is_file() else None,
        }

    def _indexing_inputs(self) -> dict[str, Any]:
        return {
            "parser_chunker_schema": PARSER_CHUNKER_SCHEMA,
            "vault_config_hash": self.settings.vault_config.indexing_fingerprint(),
            "dense_model": self.settings.dense_model,
            "bm25_model": "qdrant/bm25",
            "bm25_options": self.settings.vault_config.retrieval.bm25_options(),
            **({"embedding_precision": self.embedding_precision} if self.embedding_precision is not None else {}),
        }

    @staticmethod
    def _signature(inputs: dict[str, Any]) -> str:
        return sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()

    @staticmethod
    def _failure(summary: IndexRunSummary, code: str) -> None:
        summary.failed += 1
        if code not in summary.error_codes:
            summary.error_codes.append(code)

    def _record(self, summary: IndexRunSummary) -> None:
        self.operation_log.record_index(
            collection_name=self.settings.collection_name,
            generation=None, added=summary.added, changed=summary.changed, deleted=summary.deleted,
            status=summary.status, error_code=summary.error_codes[0] if summary.error_codes else None,
        )
