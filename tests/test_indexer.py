"""Indexer regressions against temporary sources, SQLite and localhost Qdrant."""

from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest

from knowledge_mcp.config import Settings
from knowledge_mcp.documents import chunk_document, parse_source
from knowledge_mcp.state import Manifest, index_lock
from test_qdrant_integration import make_store


@pytest.fixture
def anyio_backend():
    return "asyncio"


class WordTokenizer:
    def encode(self, text):
        return text.split()

    def decode(self, tokens):
        return " ".join(tokens)


@pytest.fixture
async def indexer(tmp_path):
    from knowledge_mcp.indexer import KnowledgeIndexer

    root = tmp_path / "vault"
    root.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (root / "sample.md").write_text("# Sample\nOriginal source body", encoding="utf-8")
    settings = Settings(root, tmp_path / "runtime", Settings.DEFAULT_QDRANT_URL,
                        "ki_" + uuid4().hex, Settings.DEFAULT_DENSE_MODEL, "test",
                        project_root=project)
    store = await make_store(settings)
    instance = KnowledgeIndexer(settings, store, WordTokenizer())
    try:
        yield instance
    finally:
        if await store.client.collection_exists(settings.collection_name):
            await store.client.delete_collection(settings.collection_name)
        await store.client.close()


async def points(indexer):
    records, _ = await indexer.store.client.scroll(indexer.settings.collection_name, limit=100)
    return records


async def legacy_point_records(indexer):
    """Read complete test points after dropping only the new payload key."""
    client = indexer.store.client
    collection = indexer.settings.collection_name
    records, offset = await client.scroll(collection, limit=256, with_vectors=True)
    assert offset is None
    await client.delete_payload(collection, keys=["embedding_text"], points=[p.id for p in records])
    records, offset = await client.scroll(collection, limit=256, with_vectors=True)
    assert offset is None
    assert all("embedding_text" not in point.payload for point in records)
    return records


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_embedding_text_backfill_preserves_index(indexer, monkeypatch):
    vault = indexer.settings.vault_root
    (vault / "sample.md").write_text(
        "---\ntitle: Frontmatter title\n---\n# Section\nOriginal source body", encoding="utf-8",
    )
    (vault / "empty.md").write_text("", encoding="utf-8")
    assert (await indexer.sync()).added == 2
    before = await legacy_point_records(indexer)
    manifest = indexer.manifest.completed_files()
    state = indexer.manifest.database_text_for_test()
    client = indexer.store.client
    collection = indexer.settings.collection_name

    async def unexpected_write(*args, **kwargs):
        pytest.fail("backfill attempted to recreate the index or regenerate embeddings")

    monkeypatch.setattr(indexer.store, "ensure_schema", unexpected_write)
    monkeypatch.setattr(indexer.store.embedding_provider, "embed_documents", unexpected_write)
    monkeypatch.setattr(client, "upsert", unexpected_write)

    dry_run = await indexer.backfill_embedding_text()
    assert (dry_run.checked_points, dry_run.missing_points, dry_run.updated_points, dry_run.blocked_sources) == (1, 1, 0, 0)
    assert (await client.scroll(collection, limit=256, with_vectors=True))[0] == before

    applied = await indexer.backfill_embedding_text(apply=True)
    assert (applied.checked_points, applied.missing_points, applied.updated_points, applied.blocked_sources) == (1, 0, 1, 0)
    after, _ = await client.scroll(collection, limit=256, with_vectors=True)
    assert after[0].payload.pop("embedding_text") == "Frontmatter title\nSection\nOriginal source body"
    assert after == before
    assert indexer.manifest.completed_files() == manifest
    assert indexer.manifest.database_text_for_test() == state

    repeated = await indexer.backfill_embedding_text(apply=True)
    assert (repeated.checked_points, repeated.missing_points, repeated.updated_points, repeated.blocked_sources) == (1, 0, 0, 0)


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("mismatch", ["changed_file", "sidecar", "point_id", "wrong_heading", "existing_value",
                                      "missing_file", "added_file", "orphan", "vault", "model", "existing_array"])
async def test_embedding_text_backfill_blocks_stale_generation(indexer, mismatch):
    from qdrant_client import models

    vault = indexer.settings.vault_root
    (vault / "a-valid.md").write_text("Another source body", encoding="utf-8")
    assert (await indexer.sync()).added == 2
    before = await legacy_point_records(indexer)
    client = indexer.store.client
    collection = indexer.settings.collection_name
    source = vault / "sample.md"
    sample = next(point for point in before if point.payload["metadata"]["source_path"] == "sample.md")

    if mismatch == "changed_file":
        source.write_text("# Sample\nChanged source body", encoding="utf-8")
    elif mismatch == "sidecar":
        source.with_name("sample.md.meta.yaml").write_text("title: New metadata\n", encoding="utf-8")
    elif mismatch == "point_id":
        await client.upsert(collection, [models.PointStruct(
            id=str(uuid4()), payload=sample.payload, vector=sample.vector,
        )], wait=True)
        await client.delete(collection, models.PointIdsList(points=[sample.id]), wait=True)
    elif mismatch == "wrong_heading":
        await client.set_payload(collection, {"metadata": {
            **sample.payload["metadata"], "heading_path": ["Altered heading"],
        }}, points=[sample.id], wait=True)
    elif mismatch == "existing_value":
        await client.set_payload(collection, {"embedding_text": "Different text"}, points=[sample.id], wait=True)
    elif mismatch == "existing_array":
        await client.set_payload(collection, {"embedding_text": []}, points=[sample.id], wait=True)
    elif mismatch == "missing_file":
        source.unlink()
    elif mismatch == "added_file":
        (vault / "new.md").write_text("Unindexed source", encoding="utf-8")
    elif mismatch == "orphan":
        await client.upsert(collection, [models.PointStruct(
            id=str(uuid4()), payload={"metadata": {}}, vector=sample.vector,
        )], wait=True)
    else:
        key = "vault_id" if mismatch == "vault" else "dense_model"
        await client.update_collection(collection, metadata={key: "foreign-identity"})

    expected, _ = await client.scroll(collection, limit=256, with_vectors=True)
    summary = await indexer.backfill_embedding_text(apply=True)
    assert summary.blocked_sources > 0
    assert summary.updated_points == 0
    assert (await client.scroll(collection, limit=256, with_vectors=True))[0] == expected


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_embedding_text_backfill_does_not_create_collection(indexer):
    client = indexer.store.client
    collection = indexer.settings.collection_name
    assert not await client.collection_exists(collection)
    summary = await indexer.backfill_embedding_text()
    assert summary.blocked_sources > 0
    assert not await client.collection_exists(collection)


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_embedding_text_backfill_resumes_after_interruption(indexer, monkeypatch):
    import asyncio

    source = indexer.settings.vault_root / "sample.md"
    source.write_text(
        "\n".join(f"# Section {i}\nChunk body {i}" for i in range(65)), encoding="utf-8",
    )
    assert (await indexer.sync()).added == 1
    assert len(await legacy_point_records(indexer)) == 65
    client = indexer.store.client
    batch_update = client.batch_update_points

    async def fail_after_first_batch(collection_name, update_operations, *, wait):
        assert len(update_operations) == 64
        await batch_update(collection_name, update_operations, wait=wait)
        raise asyncio.CancelledError

    monkeypatch.setattr(client, "batch_update_points", fail_after_first_batch)
    with pytest.raises(asyncio.CancelledError):
        await indexer.backfill_embedding_text(apply=True)

    monkeypatch.setattr(client, "batch_update_points", batch_update)
    pending = await indexer.backfill_embedding_text()
    assert (pending.checked_points, pending.missing_points, pending.updated_points, pending.blocked_sources) == (65, 1, 0, 0)
    recovered = await indexer.backfill_embedding_text(apply=True)
    assert (recovered.checked_points, recovered.missing_points, recovered.updated_points, recovered.blocked_sources) == (65, 0, 1, 0)


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_embedding_text_backfill_blocks_file_changed_between_batches(indexer, monkeypatch):
    source = indexer.settings.vault_root / "sample.md"
    source.write_text("\n".join(f"# Section {i}\nChunk body {i}" for i in range(65)), encoding="utf-8")
    assert (await indexer.sync()).added == 1
    assert len(await legacy_point_records(indexer)) == 65
    client = indexer.store.client
    batch_update = client.batch_update_points

    async def change_source_after_batch(*args, **kwargs):
        result = await batch_update(*args, **kwargs)
        source.write_text("# Changed\nThis edit occurred during apply", encoding="utf-8")
        return result

    monkeypatch.setattr(client, "batch_update_points", change_source_after_batch)
    summary = await indexer.backfill_embedding_text(apply=True)
    assert (summary.checked_points, summary.missing_points, summary.updated_points, summary.blocked_sources) == (65, 1, 64, 1)


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_embedding_text_backfill_blocks_sidecar_rewritten_during_parse(indexer, monkeypatch):
    import os

    source = indexer.settings.vault_root / "example.txt"
    source.write_text("Example body", encoding="utf-8")
    sidecar = source.with_name("example.txt.meta.yaml")
    sidecar.write_text("title: Original\n", encoding="utf-8")
    assert (await indexer.sync()).added == 2
    before = await legacy_point_records(indexer)
    parser = indexer.parser

    def parse_with_transient_title(path, settings):
        if path != source:
            return parser(path, settings)
        old_stat = sidecar.stat()
        sidecar.write_text("title: Replaced\n", encoding="utf-8")
        document = parser(path, settings)
        sidecar.write_text("title: Original\n", encoding="utf-8")
        os.utime(sidecar, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns + 1_000_000_000))
        return document

    monkeypatch.setattr(indexer, "parser", parse_with_transient_title)
    result = await indexer.backfill_embedding_text(apply=True)
    assert (result.missing_points, result.updated_points, result.blocked_sources) == (2, 0, 1)
    records, _ = await indexer.store.client.scroll(indexer.settings.collection_name, limit=256, with_vectors=True)
    assert records == before


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("replacement", ["foreign input", None, ""])
async def test_embedding_text_backfill_keeps_concurrent_payload_value(indexer, monkeypatch, replacement):
    from qdrant_client import models
    from knowledge_mcp.indexer import EmbeddingTextBackfillError

    assert (await indexer.sync()).added == 1
    point, = await legacy_point_records(indexer)
    client = indexer.store.client
    batch_update = client.batch_update_points

    async def add_competing_value(collection_name, update_operations, *, wait):
        await client.upsert(collection_name, [models.PointStruct(
            id=point.id, payload={**point.payload, "embedding_text": replacement}, vector=point.vector,
        )], wait=True)
        return await batch_update(collection_name, update_operations, wait=wait)

    monkeypatch.setattr(client, "batch_update_points", add_competing_value)
    with pytest.raises(EmbeddingTextBackfillError):
        await indexer.backfill_embedding_text(apply=True)
    current, = await points(indexer)
    assert current.payload["embedding_text"] == replacement


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_embedding_text_backfill_failed_status_reports_verified_progress(indexer, monkeypatch):
    from qdrant_client import models
    from knowledge_mcp.indexer import EmbeddingTextBackfillError

    assert (await indexer.sync()).added == 1
    await legacy_point_records(indexer)
    client = indexer.store.client
    batch_update = client.batch_update_points

    async def acknowledge_without_confirming(*args, **kwargs):
        result = await batch_update(*args, **kwargs)
        assert len(result) == 1
        return [models.UpdateResult(status=models.UpdateStatus.ACKNOWLEDGED)]

    monkeypatch.setattr(client, "batch_update_points", acknowledge_without_confirming)
    with pytest.raises(EmbeddingTextBackfillError) as failure:
        await indexer.backfill_embedding_text(apply=True)
    summary = failure.value.summary
    assert (summary.checked_points, summary.missing_points, summary.updated_points, summary.blocked_sources) == (1, 0, 1, 0)


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_cancelled_generation_swap_records_partial_and_recovers(indexer, monkeypatch):
    import asyncio

    assert (await indexer.sync()).added == 1
    source = indexer.settings.vault_root / "sample.md"
    source.write_text("# Changed\nRecover interrupted generation", encoding="utf-8")
    original = indexer.store.replace_generation
    swapped = asyncio.Event()

    async def interrupt_after_swap(*args, **kwargs):
        result = await original(*args, **kwargs)
        swapped.set()
        await asyncio.Event().wait()
        return result

    monkeypatch.setattr(indexer.store, "replace_generation", interrupt_after_swap)
    task = asyncio.create_task(indexer.sync())
    await asyncio.wait_for(swapped.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    status = indexer.operation_log.index_status(indexer.settings.collection_name)
    assert status["status"] == "partial"
    assert status["error_code"] == "sync_cancelled"
    # The old manifest survives and the next ordinary sync reconciles it with
    # Qdrant's completed swap; no rebuild or automatic replay is needed.
    monkeypatch.setattr(indexer.store, "replace_generation", original)
    recovered = await indexer.sync()
    assert recovered.changed == 1 and recovered.failed == 0
    assert (await indexer.sync()).unchanged == 1



def test_default_manifest_uses_store_collection(tmp_path):
    from knowledge_mcp.indexer import KnowledgeIndexer

    root = tmp_path / "vault"
    root.mkdir()
    settings = Settings(root, tmp_path / "runtime", Settings.DEFAULT_QDRANT_URL,
                        "custom_collection", Settings.DEFAULT_DENSE_MODEL, "test",
                        project_root=tmp_path)
    indexer = KnowledgeIndexer(settings, object(), WordTokenizer())
    selected = Manifest(settings.runtime_dir, settings.collection_name)
    selected.mark_complete("prior.md", "old-hash", "old-generation", 1)

    assert "prior.md" in indexer.manifest.completed_files()


@pytest.mark.anyio
async def test_sync_accepts_outer_index_lock(tmp_path, monkeypatch):
    import knowledge_mcp.indexer as module

    class EmptyStore:
        async def ensure_schema(self):
            pass

        async def collection_inventory(self):
            from knowledge_mcp.qdrant_store import CollectionInventory
            return CollectionInventory()

        async def cleanup_orphans(self, _committed, **kwargs):
            pass

    root = tmp_path / "vault"
    root.mkdir()
    settings = Settings(root, tmp_path / "runtime", Settings.DEFAULT_QDRANT_URL,
                        "custom_collection", Settings.DEFAULT_DENSE_MODEL, "test",
                        project_root=tmp_path)
    indexer = module.KnowledgeIndexer(settings, EmptyStore(), WordTokenizer())

    def unexpected_lock(_runtime_dir):
        raise AssertionError("sync acquired a second index lock")

    monkeypatch.setattr(module, "async_index_lock", unexpected_lock)
    with index_lock(settings.runtime_dir):
        result = await indexer.sync(assume_locked=True)

    assert (result.added, result.failed) == (0, 0)


@pytest.mark.anyio
async def test_waiting_writer_cancellation_does_not_leak_file_lock(tmp_path):
    import asyncio
    from knowledge_mcp.state import async_index_lock

    entered = asyncio.Event()

    async def writer():
        async with async_index_lock(tmp_path):
            entered.set()

    with index_lock(tmp_path):
        task = asyncio.create_task(writer())
        await asyncio.sleep(.15)
        assert not entered.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    await asyncio.wait_for(writer(), 1)
    assert entered.is_set()


@pytest.mark.anyio
async def test_repeated_cancellation_drains_thread_before_releasing_writer(tmp_path):
    import asyncio
    import threading
    from knowledge_mcp.state import async_index_lock, run_blocking

    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    entered = asyncio.Event()

    def commit():
        started.set()
        release.wait(5)
        finished.set()

    async def writer():
        async with async_index_lock(tmp_path):
            await run_blocking(commit)

    async def next_writer():
        async with async_index_lock(tmp_path):
            entered.set()

    task = asyncio.create_task(writer())
    second = None
    try:
        assert await asyncio.to_thread(started.wait, 2)
        task.cancel()
        await asyncio.sleep(.02)
        task.cancel()
        second = asyncio.create_task(next_writer())
        await asyncio.sleep(.15)
        assert not entered.is_set(), "writer lock released while thread is still committing"
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set()
        await asyncio.wait_for(second, 1)
    finally:
        release.set()
        await asyncio.gather(task, *([second] if second else []), return_exceptions=True)


def fail(*args, **kwargs):
    raise ValueError("SENSITIVE_DOCUMENT_BODY")


async def async_fail(*args, **kwargs):
    fail()


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_unchanged_file_is_not_reembedded(indexer, monkeypatch):
    first = await indexer.sync()
    before = await points(indexer)
    monkeypatch.setattr(indexer.store.embedding_provider, "embed_documents", async_fail)
    second = await indexer.sync()
    assert (first.added, first.failed) == (1, 0)
    assert (second.unchanged, second.added, second.changed, second.failed) == (1, 0, 0, 0)
    assert await points(indexer) == before
    assert indexer.operation_log.index_status()["status"] == "completed"


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_modified_deleted_and_excluded_sources(indexer):
    await indexer.sync()
    root = indexer.settings.vault_root
    old = (await points(indexer))[0].id
    (root / "sample.md").write_text("Updated source body", encoding="utf-8")
    result = await indexer.sync()
    current = await points(indexer)
    assert (result.changed, result.failed) == (1, 0)
    assert current[0].id != old
    assert current[0].payload["document"] == "Updated source body"
    (root / "sample.md").unlink()
    result = await indexer.sync()
    assert result.deleted == 1
    assert await points(indexer) == []
    (root / "sample.md").write_text("Back again", encoding="utf-8")
    await indexer.sync()
    (indexer.settings.project_root / ".knowledgeignore").write_text("sample.md\n", encoding="utf-8")
    result = await indexer.sync()
    assert result.deleted == 1
    assert await points(indexer) == []
    assert indexer.manifest.completed_files() == {}


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["parse", "embed", "upload"])
async def test_failed_update_preserves_previous_and_isolates_other_files(indexer, monkeypatch, stage):
    initial = await indexer.sync()
    assert initial.added == 1 and initial.failed == 0, initial
    previous = (await points(indexer))[0]
    root = indexer.settings.vault_root
    (root / "sample.md").write_text("SENSITIVE_DOCUMENT_BODY changed", encoding="utf-8")
    (root / "working.md").write_text("Healthy source", encoding="utf-8")
    if stage == "parse":
        def parser(path, settings):
            return fail() if path.name == "sample.md" else parse_source(path, settings)
        monkeypatch.setattr(indexer, "parser", parser)
    elif stage == "embed":
        original_embed = indexer.store.embedding_provider.embed_documents
        async def embed(texts):
            return fail() if "SENSITIVE_DOCUMENT_BODY" in texts[0] else await original_embed(texts)
        monkeypatch.setattr(indexer.store.embedding_provider, "embed_documents", embed)
    else:
        original_upsert = indexer.store.client.upsert
        async def upsert(name, records, **kwargs):
            if records[0].payload["metadata"]["source_path"] == "sample.md":
                await original_upsert(name, records[:1], **kwargs)
                fail()
            return await original_upsert(name, records, **kwargs)
        monkeypatch.setattr(indexer.store.client, "upsert", upsert)
    result = await indexer.sync()
    retained = await points(indexer)
    assert (result.added, result.changed, result.failed) == (1, 0, 1)
    assert len(retained) == 2
    assert previous in retained
    assert "SENSITIVE_DOCUMENT_BODY" not in indexer.operation_log.database_text_for_test()
    assert "SENSITIVE_DOCUMENT_BODY" not in repr(result)
    assert indexer.operation_log.index_status()["status"] == "partial"


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("sidecar", [False, True])
async def test_metadata_changes_reindex_without_source_hash_change(indexer, sidecar):
    root = indexer.settings.vault_root
    (root / "sample.md").unlink()
    source = root / "sample.txt"
    source.write_text("Same source", encoding="utf-8")
    await indexer.sync()
    before = (await points(indexer))[0]
    if sidecar:
        (root / "sample.txt.meta.yaml").write_text("security: private\n", encoding="utf-8")
    else:
        (indexer.settings.project_root / ".knowledge.yaml").write_text(
            "types:\n  rules:\n    experience:\n      paths: ['*.txt']\n", encoding="utf-8",
        )
        indexer.settings = replace(indexer.settings, vault_config=None)
    result = await indexer.sync()
    after = (await points(indexer))[0]
    assert (result.changed, result.failed) == (1, 0)
    assert before.id != after.id
    assert before.payload["metadata"]["file_hash"] == after.payload["metadata"]["file_hash"]
    assert after.payload["metadata"]["file_hash"] == sha256(b"Same source").hexdigest()
    assert after.payload["metadata"]["security_level" if sidecar else "document_type"] == ("private" if sidecar else "experience")


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("configuration", ["schema", "dense", "bm25"])
async def test_generation_changes_with_indexing_configuration(indexer, monkeypatch, configuration):
    import knowledge_mcp.indexer as module

    source = indexer.settings.vault_root / "sample.md"
    before_hash, before_generation = indexer._fingerprint(source)
    if configuration == "schema":
        monkeypatch.setattr(module, "PARSER_CHUNKER_SCHEMA", "documents-v3:400:60")
    elif configuration == "dense":
        indexer.settings = replace(indexer.settings, dense_model="test/model-v2")
    else:
        (indexer.settings.project_root / ".knowledge.yaml").write_text(
            "retrieval:\n  bm25:\n    tokenizer: word\n    language: english\n",
            encoding="utf-8",
        )
        indexer.settings = replace(indexer.settings, vault_config=None)
    after_hash, after_generation = indexer._fingerprint(source)
    assert before_generation != after_generation
    assert before_hash == after_hash


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_recovers_crash_after_old_deletion_before_manifest_commit(indexer):
    await indexer.sync()
    # The manifest still records G1 and original source bytes. An interrupted G2
    # upload removed G1, then the user reverted the source bytes back to G1.
    # Hash-only planning wrongly skips this file and cleanup deletes surviving G2.
    source = indexer.settings.vault_root / "sample.md"
    chunks = chunk_document(parse_source(source, indexer.settings), indexer.tokenizer)
    await indexer.store.replace_generation("sample.md", "uncommitted-g2", chunks, file_hash="other-hash")
    result = await indexer.sync()
    retained = await points(indexer)
    assert (result.changed, result.failed) == (1, 0)
    assert len(retained) == 1
    assert retained[0].payload["metadata"]["generation"] != "uncommitted-g2"
    assert (await indexer.sync()).unchanged == 1


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_failed_crash_recovery_defers_orphan_cleanup(indexer, monkeypatch):
    await indexer.sync()
    source = indexer.settings.vault_root / "sample.md"
    chunks = chunk_document(parse_source(source, indexer.settings), indexer.tokenizer)
    await indexer.store.replace_generation("sample.md", "uncommitted-g2", chunks, file_hash="other-hash")
    before = await points(indexer)
    monkeypatch.setattr(indexer, "parser", fail)
    result = await indexer.sync()
    assert result.failed == 1
    assert await points(indexer) == before


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_manifest_commit_failure_does_not_cleanup_uploaded_generation(indexer, monkeypatch):
    await indexer.sync()
    (indexer.settings.vault_root / "sample.md").write_text("Updated source", encoding="utf-8")
    original = indexer.manifest.mark_complete
    monkeypatch.setattr(indexer.manifest, "mark_complete", fail)
    result = await indexer.sync()
    assert result.failed == 1
    assert (await points(indexer))[0].payload["document"] == "Updated source"
    monkeypatch.setattr(indexer.manifest, "mark_complete", original)
    assert (await indexer.sync()).changed == 1
    assert (await indexer.sync()).unchanged == 1


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_no_text_pdf_is_skipped_but_corrupt_update_keeps_previous(indexer):
    from pypdf import PdfWriter

    root = indexer.settings.vault_root
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    with (root / "scan.pdf").open("wb") as output:
        writer.write(output)
    result = await indexer.sync()
    assert (result.added, result.skipped, result.failed) == (1, 1, 0)
    (root / "sample.md").write_text("---\nsecurity: unknown\n---\nNew text", encoding="utf-8")
    before = await points(indexer)
    result = await indexer.sync()
    assert result.failed == 1
    assert await points(indexer) == before


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_empty_source_deletes_previous_points_and_stays_unchanged(indexer):
    await indexer.sync()
    (indexer.settings.vault_root / "sample.md").write_text("", encoding="utf-8")
    result = await indexer.sync()
    assert result.changed == 1
    assert await points(indexer) == []
    assert (await indexer.sync()).unchanged == 1


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_delete_failure_retains_manifest_for_retry(indexer, monkeypatch):
    await indexer.sync()
    (indexer.settings.vault_root / "sample.md").unlink()
    original = indexer.store.delete_source
    monkeypatch.setattr(indexer.store, "delete_source", async_fail)
    result = await indexer.sync()
    assert (result.deleted, result.failed) == (0, 1)
    assert len(await points(indexer)) == 1
    monkeypatch.setattr(indexer.store, "delete_source", original)
    assert (await indexer.sync()).deleted == 1


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_source_change_during_parse_is_retried_without_overwriting_old_generation(indexer, monkeypatch):
    await indexer.sync()
    before = await points(indexer)
    source = indexer.settings.vault_root / "sample.md"
    source.write_text("New source", encoding="utf-8")
    def changing_parser(path, settings):
        document = parse_source(path, settings)
        path.write_text("Changed during parse", encoding="utf-8")
        return document
    monkeypatch.setattr(indexer, "parser", changing_parser)
    result = await indexer.sync()
    assert result.failed == 1
    assert await points(indexer) == before


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_unchanged_sync_reads_no_source_bodies_and_only_inventory_pages(indexer, monkeypatch):
    from pathlib import Path

    for number in range(4):
        (indexer.settings.vault_root / f"extra-{number}.md").write_text("Another source", encoding="utf-8")
    assert (await indexer.sync()).added == 5
    reads, requests = [], {"count": 0, "scroll": 0}
    original_read = Path.read_bytes
    original_scroll = indexer.store.client.scroll
    original_count = indexer.store.client.count

    def read(path):
        if path.suffix == ".md":
            reads.append(path)
        return original_read(path)

    async def scroll(*args, **kwargs):
        requests["scroll"] += 1
        # Force multiple actual server pages without building 257 sources.
        kwargs["limit"] = 2
        return await original_scroll(*args, **kwargs)

    async def count(*args, **kwargs):
        requests["count"] += 1
        return await original_count(*args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", read)
    monkeypatch.setattr(indexer.store.client, "scroll", scroll)
    monkeypatch.setattr(indexer.store.client, "count", count)
    result = await indexer.sync()
    assert result.unchanged == 5 and result.failed == 0
    assert reads == []
    assert requests == {"count": 0, "scroll": 3}


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_force_full_hash_detects_same_stat_content_change(indexer):
    import os

    await indexer.sync()
    source = indexer.settings.vault_root / "sample.md"
    before = source.stat()
    source.write_bytes(source.read_bytes().replace(b"Original", b"Modified"))
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert (await indexer.sync()).unchanged == 1
    result = await indexer.sync(force_full_hash=True)
    assert result.changed == 1 and result.failed == 0
    assert "Modified" in (await points(indexer))[0].payload["document"]


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_legacy_manifest_hashes_once_then_caches_stat(indexer, monkeypatch):
    import sqlite3

    await indexer.sync()
    with sqlite3.connect(indexer.settings.runtime_dir / "state.sqlite3") as connection:
        connection.execute("UPDATE collection_files SET mtime_ns = NULL, size = NULL")
    calls = []
    fingerprint = indexer._fingerprint

    def measured(path):
        calls.append(path)
        return fingerprint(path)

    monkeypatch.setattr(indexer, "_fingerprint", measured)
    assert (await indexer.sync()).unchanged == 1
    assert len(calls) == 1
    assert (await indexer.sync()).unchanged == 1
    assert len(calls) == 1


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("corruption", ["missing", "extra", "missing_and_extra"])
async def test_same_generation_missing_and_extra_ids_are_repaired(indexer, corruption):
    from qdrant_client import models

    await indexer.sync()
    record = (await points(indexer))[0]
    vectors = (await indexer.store.client.retrieve(indexer.settings.collection_name, [record.id], with_vectors=True))[0].vector
    extra_id = str(uuid4())
    if "extra" in corruption:
        await indexer.store.client.upsert(indexer.settings.collection_name, [
            models.PointStruct(id=extra_id, payload=record.payload, vector=vectors),
        ], wait=True)
    if "missing" in corruption:
        await indexer.store.client.delete(indexer.settings.collection_name, models.PointIdsList(points=[record.id]), wait=True)
    result = await indexer.sync()
    assert result.changed == 1 and result.failed == 0
    assert {point.id for point in await points(indexer)} == {record.id}
    assert (await indexer.sync()).unchanged == 1


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("change_after_hash", [1, 2])
async def test_stat_change_after_fingerprint_cannot_commit_stale_cache(indexer, monkeypatch, change_after_hash):
    import os

    await indexer.sync()
    before = await points(indexer)
    source = indexer.settings.vault_root / "sample.md"
    source.write_text("Updated source body", encoding="utf-8")
    fingerprint = indexer._fingerprint
    calls = 0

    def changing_fingerprint(path):
        nonlocal calls
        calls += 1
        result = fingerprint(path)
        if calls == change_after_hash:
            stat = path.stat()
            path.write_text("Another source body", encoding="utf-8")
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
        return result

    monkeypatch.setattr(indexer, "_fingerprint", changing_fingerprint)
    result = await indexer.sync()
    assert result.error_codes == ["source_changed_during_parse"]
    assert await points(indexer) == before
    monkeypatch.setattr(indexer, "_fingerprint", fingerprint)
    assert (await indexer.sync()).changed == 1


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_parser_version_change_invalidates_stat_cache(indexer, monkeypatch):
    import knowledge_mcp.indexer as module

    await indexer.sync()
    before = indexer.manifest.completed_files()["sample.md"]
    monkeypatch.setattr(module, "PARSER_CHUNKER_SCHEMA", "documents-v3:400:60")
    result = await indexer.sync()
    after = indexer.manifest.completed_files()["sample.md"]
    assert result.changed == 1 and result.failed == 0
    assert after.content_hash == before.content_hash
    assert after.indexing_version != before.indexing_version


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_schema_v2_reindexes_v1_generation_and_cleans_old_points(indexer, monkeypatch):
    import knowledge_mcp.indexer as module

    (indexer.settings.project_root / ".knowledge.yaml").write_text(
        "\n".join(
            [
                "markdown:",
                "  related_sections:",
                "    headings: ['Related Links']",
                "    strip_leading_prefixes: ['🔗']",
                "    strip_trailing_suffixes: ['(Links)']",
                "",
            ]
        ),
        encoding="utf-8",
    )
    indexer.settings = replace(indexer.settings, vault_config=None)
    source = indexer.settings.vault_root / "sample.md"
    source.write_text(
        "\n".join(
            [
                "# Sample",
                "Original source body",
                "```python",
                "secret_code = 123",
                "```",
                "## 🔗 Related Links (Links)",
                "- [[other|linked-target]]",
                "",
            ]
        ),
        encoding="utf-8",
    )
    with monkeypatch.context() as scoped:
        scoped.setattr(module, "PARSER_CHUNKER_SCHEMA", "documents-v1:400:60")
        initial = await indexer.sync()
        assert initial.added == 1 and initial.failed == 0
    v1_ids = {point.id for point in await points(indexer)}
    assert module.PARSER_CHUNKER_SCHEMA == "documents-v2:400:60"

    result = await indexer.sync()
    current = await points(indexer)
    assert (result.changed, result.failed) == (1, 0)
    assert len(current) == 1
    assert current[0].id not in v1_ids
    assert current[0].payload["document"] == "Original source body"
    assert current[0].payload["metadata"]["code_blocks"] == ["L3-L5 (python)"]
    assert current[0].payload["metadata"]["related_links_lines"] == "L6-L7"
    assert "secret_code" not in current[0].payload["document"]
    assert "linked-target" not in current[0].payload["document"]


@pytest.mark.qdrant
@pytest.mark.anyio
@pytest.mark.parametrize("field", ["code_blocks", "related_links_lines", "missing_code_blocks"])
async def test_embedding_text_backfill_blocks_code_blocks_or_related_links_mismatch(indexer, field):
    (indexer.settings.project_root / ".knowledge.yaml").write_text(
        "\n".join(
            [
                "markdown:",
                "  related_sections:",
                "    headings: ['Related Links']",
                "    strip_leading_prefixes: ['🔗']",
                "    strip_trailing_suffixes: ['(Links)']",
                "",
            ]
        ),
        encoding="utf-8",
    )
    indexer.settings = replace(indexer.settings, vault_config=None)
    source = indexer.settings.vault_root / "sample.md"
    source.write_text(
        "\n".join(
            [
                "# Sample",
                "Original source body",
                "```python",
                "code_line = 1",
                "```",
                "## 🔗 Related Links (Links)",
                "- [[other|link-target]]",
                "",
            ]
        ),
        encoding="utf-8",
    )
    assert (await indexer.sync()).added == 1
    point, = await legacy_point_records(indexer)
    client = indexer.store.client
    collection = indexer.settings.collection_name
    if field == "missing_code_blocks":
        await client.delete_payload(collection, keys=["metadata.code_blocks"], points=[point.id], wait=True)
    else:
        altered = {**point.payload["metadata"]}
        if field == "code_blocks":
            altered["code_blocks"] = ["L99-L100 (python)"]
        else:
            altered["related_links_lines"] = "L99-L100"
        await client.set_payload(collection, {"metadata": altered}, points=[point.id], wait=True)

    summary = await indexer.backfill_embedding_text(apply=True)
    assert summary.blocked_sources > 0
    assert summary.updated_points == 0


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_vault_config_indexing_sections_trigger_incremental_reindex(indexer):
    source = indexer.settings.vault_root / "sample.md"
    source.write_text("# Sample\nOriginal source body\n## Links\n- [[other]]\n", encoding="utf-8")
    assert (await indexer.sync()).added == 1
    assert len(await points(indexer)) == 2
    before_entry = indexer.manifest.completed_files()["sample.md"]
    before_hash = indexer._indexing_inputs()["vault_config_hash"]

    (indexer.settings.project_root / ".knowledge.yaml").write_text(
        "\n".join(
            [
                "types:",
                "  rules:",
                "    project:",
                "      paths: ['sample.md']",
                "markdown:",
                "  related_sections:",
                "    headings: ['Links']",
                "metadata:",
                "  security:",
                "    default: private",
                "chunking:",
                "  embedding_prefix:",
                "    include_title: false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    indexer.settings = replace(indexer.settings, vault_config=None)
    assert indexer._indexing_inputs()["vault_config_hash"] != before_hash

    result = await indexer.sync()
    assert (result.changed, result.failed) == (1, 0)
    after_entry = indexer.manifest.completed_files()["sample.md"]
    assert after_entry.content_hash == before_entry.content_hash
    assert after_entry.indexing_version != before_entry.indexing_version
    current = await points(indexer)
    assert len(current) == 1
    assert current[0].payload["metadata"]["document_type"] == "project"
    assert current[0].payload["metadata"]["security_level"] == "private"
    assert current[0].payload["embedding_text"] == "Sample\nOriginal source body"


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_retrieval_only_tuning_does_not_trigger_reindex(indexer, monkeypatch):
    assert (await indexer.sync()).added == 1
    before_entry = indexer.manifest.completed_files()["sample.md"]
    before_inputs = indexer._indexing_inputs()

    (indexer.settings.project_root / ".knowledge.yaml").write_text(
        "\n".join(
            [
                "retrieval:",
                "  prefetch_limit: 50",
                "  rerank_candidates: 80",
                "  max_chunks_per_source: 5",
                "  default_limit: 12",
                "  max_limit: 30",
                "",
            ]
        ),
        encoding="utf-8",
    )
    indexer.settings = replace(indexer.settings, vault_config=None)
    assert indexer._indexing_inputs() == before_inputs

    replace_calls = []
    original_replace = indexer.store.replace_generation

    async def spy_replace(*args, **kwargs):
        replace_calls.append(args)
        return await original_replace(*args, **kwargs)

    monkeypatch.setattr(indexer.store, "replace_generation", spy_replace)
    result = await indexer.sync()
    assert (result.unchanged, result.changed, result.failed) == (1, 0, 0)
    assert replace_calls == []
    assert indexer.manifest.completed_files()["sample.md"].indexing_version == before_entry.indexing_version


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_retrieval_bm25_change_reindexes_and_blocks_backfill(indexer):
    assert (await indexer.sync()).added == 1
    before_entry = indexer.manifest.completed_files()["sample.md"]
    assert indexer._indexing_inputs()["bm25_options"] == {"tokenizer": "multilingual", "language": "none"}

    (indexer.settings.project_root / ".knowledge.yaml").write_text(
        "retrieval:\n  bm25:\n    tokenizer: word\n    language: english\n",
        encoding="utf-8",
    )
    reloaded = replace(indexer.settings, vault_config=None)
    indexer.settings = reloaded
    indexer.store.settings = reloaded
    assert indexer._indexing_inputs()["bm25_options"] == {"tokenizer": "word", "language": "english"}

    blocked = await indexer.backfill_embedding_text()
    assert blocked.blocked_sources > 0

    # Mutating BM25 options on an existing collection fails schema validation as intended.
    mismatch = await indexer.sync()
    assert (mismatch.changed, mismatch.failed) == (0, 1)
    assert mismatch.error_codes == ["schema_check_failed"]

    # Rebuilding or syncing into a new collection applies the new BM25 options and generation.
    await indexer.store.client.delete_collection(indexer.settings.collection_name)
    indexer.manifest.clear()
    rebuilt = await indexer.sync()
    assert (rebuilt.added, rebuilt.failed) == (1, 0)
    info = await indexer.store.client.get_collection(indexer.settings.collection_name)
    assert info.config.metadata["bm25_options"] == {"tokenizer": "word", "language": "english"}
    after_entry = indexer.manifest.completed_files()["sample.md"]
    assert after_entry.indexing_version != before_entry.indexing_version
    assert after_entry.generation != before_entry.generation


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_custom_chunking_config_governs_chunk_count_during_sync(indexer):
    source = indexer.settings.vault_root / "sample.md"
    source.write_text("# Sample\n" + " ".join(f"w{i}" for i in range(25)), encoding="utf-8")
    assert (await indexer.sync()).added == 1
    assert len(await points(indexer)) == 1

    (indexer.settings.project_root / ".knowledge.yaml").write_text(
        "\n".join(
            [
                "chunking:",
                "  max_tokens: 10",
                "  overlap_tokens: 2",
                "  embedding_prefix:",
                "    enabled: false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    indexer.settings = replace(indexer.settings, vault_config=None)
    expected = chunk_document(
        parse_source(source, indexer.settings),
        indexer.tokenizer,
        chunking_config=indexer.settings.vault_config.chunking,
    )
    result = await indexer.sync()
    assert (result.changed, result.failed) == (1, 0)
    assert len(await points(indexer)) == len(expected) == 3


@pytest.mark.qdrant
@pytest.mark.anyio
async def test_custom_sidecar_suffix_triggers_incremental_reindex(indexer):
    (indexer.settings.vault_root / "sample.md").unlink()
    source = indexer.settings.vault_root / "sample.txt"
    source.write_text("Same body", encoding="utf-8")

    (indexer.settings.project_root / ".knowledge.yaml").write_text(
        "metadata:\n  sidecar_suffix: '.sidecar.yaml'\n",
        encoding="utf-8",
    )
    indexer.settings = replace(indexer.settings, vault_config=None)
    sidecar = source.with_name("sample.txt.sidecar.yaml")
    sidecar.write_text("title: Initial Sidecar\n", encoding="utf-8")

    assert (await indexer.sync()).added == 1
    before = (await points(indexer))[0]
    assert before.payload["metadata"]["security_level"] == "public"
    assert before.payload["embedding_text"] == "Initial Sidecar\nSame body"

    source.with_name("sample.txt.meta.yaml").write_text("security: private\n", encoding="utf-8")
    assert (await indexer.sync()).unchanged == 1

    sidecar.write_text("title: Updated Sidecar\nsecurity: private\n", encoding="utf-8")
    result = await indexer.sync()
    assert (result.changed, result.failed) == (1, 0)
    after = (await points(indexer))[0]
    assert after.id != before.id
    assert after.payload["metadata"]["security_level"] == "private"
    assert after.payload["embedding_text"] == "Updated Sidecar\nSame body"
