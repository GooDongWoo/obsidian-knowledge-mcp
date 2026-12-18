"""Real localhost Qdrant tests; use KNOWLEDGE_TEST_QDRANT_URL for an owned server."""

import os
from dataclasses import replace
from hashlib import sha256
from uuid import uuid4

import pytest
from qdrant_client import AsyncQdrantClient, models

from knowledge_mcp.config import Settings
from knowledge_mcp.documents import Chunk, chunk_document, parse_source
from knowledge_mcp.search import SearchRequest
from test_documents import WhitespaceTokenizer


TEST_QDRANT_URL = os.environ.get("KNOWLEDGE_TEST_QDRANT_URL", Settings.DEFAULT_QDRANT_URL)
pytestmark = pytest.mark.qdrant


@pytest.fixture
def anyio_backend():
    return "asyncio"


class FakeEmbeddingProvider:
    """Same async contract as the official provider, without model downloads."""

    def __init__(self):
        self.embedded_documents = []

    def get_vector_size(self):
        return 1024

    async def embed_documents(self, documents):
        self.embedded_documents.extend(documents)
        return [[1.0] + [0.0] * 1023 for _ in documents]

    async def embed_query(self, query):
        return [1.0] + [0.0] * 1023


def chunk(path, text="Project Alpha", **changes):
    return replace(Chunk(
        source_path=path, document=text, embedding_text="Title\n" + text,
        chunk_index=0, document_type="experience", document_type_source="frontmatter",
        file_type="md", security_level="public",
        created_at="2025-03-01T10:30:00+09:00", modified_at="2026-09-14T23:59:00+09:00",
        start_line=3, end_line=5,
    ), **changes)


async def make_store(settings):
    """Inject the test client without weakening production endpoint policy."""
    from knowledge_mcp.qdrant_store import KnowledgeStore

    from unittest.mock import patch

    with patch("knowledge_mcp.qdrant_store.AsyncQdrantClient",
               lambda **kwargs: AsyncQdrantClient(url=TEST_QDRANT_URL, cloud_inference=True)):
        return KnowledgeStore(settings, FakeEmbeddingProvider())


@pytest.fixture
async def store(tmp_path):
    settings = Settings(tmp_path, tmp_path / ".knowledge", Settings.DEFAULT_QDRANT_URL,
                        "knowledge_test_" + uuid4().hex, Settings.DEFAULT_DENSE_MODEL, "test")
    instance = await make_store(settings)
    try:
        await instance.ensure_schema()
        yield instance
    finally:
        await instance.client.delete_collection(settings.collection_name)
        await instance.client.close()


@pytest.mark.anyio
async def test_server_accepts_multilingual_bm25_document():
    """Characterize server inference: no client-side tokenizer can mask failure."""
    name = "knowledge_bm25_probe_" + uuid4().hex
    client = AsyncQdrantClient(url=TEST_QDRANT_URL, cloud_inference=True)
    try:
        assert (await client.info()).version == "1.19.1"
        await client.create_collection(name, vectors_config={}, sparse_vectors_config={
            "bm25": models.SparseVectorParams(modifier=models.Modifier.IDF),
        })
        document = models.Document(text="Project Alpha Kubernetes", model="qdrant/bm25",
                                   options={"tokenizer": "multilingual", "language": "none"})
        await client.upsert(name, [models.PointStruct(id=1, vector={"bm25": document})], wait=True)
        result = await client.query_points(name, query=document, using="bm25", with_vectors=True)
        assert [point.id for point in result.points] == [1]
        assert result.points[0].vector["bm25"].indices
    finally:
        await client.delete_collection(name)
        await client.close()


@pytest.mark.anyio
async def test_schema_and_default_private_exclusion(store):
    from knowledge_mcp.search import SearchRequest

    await store.replace_generation("public.md", "g1", [chunk("public.md")], file_hash="a" * 64)
    await store.replace_generation("private.md", "g2", [chunk("private.md", security_level="private")], file_hash="b" * 64)
    results = await store.hybrid_search(SearchRequest(query="Project Alpha"))
    assert {r.source_path for r in results} == {"public.md"}
    assert results[0].document == "Project Alpha"
    assert (results[0].start_line, results[0].end_line) == (3, 5)
    included = await store.hybrid_search(SearchRequest(query="Project Alpha", include_private=True))
    assert {r.source_path for r in included} == {"public.md", "private.md"}
    info = await store.client.get_collection(store.settings.collection_name)
    assert info.config.params.vectors["dense"].size == 1024
    assert info.config.params.sparse_vectors["bm25"].modifier == models.Modifier.IDF
    assert {key: value.data_type for key, value in info.payload_schema.items()} == {
        "metadata.source_path": "keyword", "metadata.created_at": "datetime",
        "metadata.modified_at": "datetime", "metadata.document_type": "keyword",
        "metadata.file_type": "keyword", "metadata.security_level": "keyword",
        "metadata.generation": "keyword",
    }


@pytest.mark.anyio
async def test_embedding_text_round_trip(store):
    path = store.settings.vault_root / "filename.md"
    body = " ".join(f"token{i}" for i in range(430))
    path.write_text(f"---\ntitle: Alternate Title\n---\n# Search Heading\n{body}\n", encoding="utf-8")
    source = parse_source(path, store.settings)
    chunks = chunk_document(source, WhitespaceTokenizer())
    assert len(chunks) == 2
    assert len(chunks[0].embedding_text.split()) == 400
    assert chunks[0].embedding_text.startswith("Alternate Title\nSearch Heading\n")

    point_ids = await store.replace_generation(
        source.source_path, "g1", chunks, file_hash=sha256(path.read_bytes()).hexdigest(),
    )
    assert store.embedding_provider.embedded_documents == [item.embedding_text for item in chunks]
    records = await store.client.retrieve(store.settings.collection_name, point_ids, with_payload=True)
    candidates = await store.hybrid_candidates(SearchRequest(query="token0"))
    assert {record.id: (record.payload.get("embedding_text"), record.payload["document"]) for record in records} == {
        point_id: (item.embedding_text, item.document) for point_id, item in zip(point_ids, chunks)
    }
    assert {item.point_id: (item.embedding_text, item.document) for item in candidates} == {
        point_id: (item.embedding_text, item.document) for point_id, item in zip(point_ids, chunks)
    }


@pytest.mark.anyio
@pytest.mark.parametrize("stored_value", [None, "", " \t\n", 23])
async def test_invalid_embedding_text_round_trip_uses_legacy_candidate(store, stored_value):
    name = store.settings.collection_name
    point_ids = await store.replace_generation("old.md", "g1", [chunk("old.md")], file_hash="a" * 64)
    if stored_value is None:
        await store.client.delete_payload(name, ["embedding_text"], point_ids, wait=True)
    else:
        await store.client.set_payload(name, {"embedding_text": stored_value}, points=point_ids, wait=True)

    candidate, = await store.hybrid_candidates(SearchRequest(query="Project Alpha"))
    assert candidate.embedding_text is None
    assert candidate.document == "Project Alpha"


@pytest.mark.anyio
async def test_model_reads_selected_collection(tmp_path):
    from knowledge_mcp.retrieval import MultiModelStore
    from knowledge_mcp.search import SearchRequest

    name = "knowledge_bge_" + uuid4().hex
    model = Settings.DEFAULT_DENSE_MODEL
    store = await make_store(
        Settings(tmp_path, tmp_path / ".knowledge", Settings.DEFAULT_QDRANT_URL, name, model, "test"),
    )
    router = MultiModelStore({model: store})
    try:
        await store.ensure_schema()
        await store.replace_generation("bge.md", "g1", [chunk("bge.md")], file_hash="a" * 64)
        found = await router.hybrid_search(SearchRequest(query="Project Alpha", embedding_model=model, rerank=False))
        assert {item.source_path for item in found} == {"bge.md"}
    finally:
        if await store.client.collection_exists(store.settings.collection_name):
            await store.client.delete_collection(store.settings.collection_name)
        await store.client.close()


@pytest.mark.anyio
async def test_generation_replacement_failure_cleanup_and_deletion(store):
    source = "public.md"
    first = await store.replace_generation(source, "g1", [chunk(source)], file_hash="a" * 64)
    assert await store.replace_generation(source, "g1", [chunk(source)], file_hash="a" * 64) == first
    with pytest.raises(ValueError):
        await store.replace_generation(source, "g2", [chunk("wrong.md")], file_hash="b" * 64)
    original = store.embedding_provider.embed_documents

    async def failed_embedding(documents):
        raise RuntimeError("synthetic embedding failure")

    store.embedding_provider.embed_documents = failed_embedding
    with pytest.raises(RuntimeError):
        await store.replace_generation(source, "g2", [chunk(source)], file_hash="b" * 64)
    store.embedding_provider.embed_documents = original
    retained = await store.client.retrieve(store.settings.collection_name, first)
    assert len(retained) == 1
    second = await store.replace_generation(source, "g2", [chunk(source, "New Project")], file_hash="b" * 64)
    assert first != second
    assert not await store.client.retrieve(store.settings.collection_name, first)
    await store.replace_generation("orphan.md", "unfinished", [chunk("orphan.md")], file_hash="c" * 64)
    await store.cleanup_orphans({source: "g2"})
    points, _ = await store.client.scroll(store.settings.collection_name)
    assert [str(p.id) for p in points] == second
    await store.delete_source(source)
    assert (await store.client.count(store.settings.collection_name)).count == 0


@pytest.mark.anyio
async def test_generation_match_checks_exact_point_ids(store):
    point_ids = await store.replace_generation("exact.md", "g1", [chunk("exact.md")], file_hash="a" * 64)
    assert await store.generation_matches("exact.md", "g1", 1, point_ids)
    assert not await store.generation_matches("exact.md", "g1", 1, ["different-point"])


@pytest.mark.anyio
async def test_inventory_orphan_cleanup_preserves_integer_point_ids(store):
    ids = await store.replace_generation("orphan.md", "unfinished", [chunk("orphan.md")], file_hash="a" * 64)
    record = (await store.client.retrieve(store.settings.collection_name, ids, with_vectors=True))[0]
    await store.client.upsert(store.settings.collection_name, [
        models.PointStruct(id=42, payload=record.payload, vector=record.vector),
    ], wait=True)
    inventory = await store.collection_inventory()
    await store.cleanup_orphans({}, inventory=inventory)
    assert (await store.client.count(store.settings.collection_name)).count == 0


@pytest.mark.anyio
async def test_filtered_rrf_and_per_source_cap(store, monkeypatch):
    from knowledge_mcp.search import SearchRequest

    store.settings.project_root.mkdir(parents=True, exist_ok=True)
    (store.settings.project_root / ".knowledge.yaml").write_text(
        'metadata:\n  timezone: "+09:00"\n',
        encoding="utf-8",
    )
    store.settings = replace(store.settings, vault_config=None)

    for name, changes in [
        ("match.md", {}), ("private.md", {"security_level": "private"}),
        ("wrong_type.md", {"document_type": "diary"}),
        ("wrong_format.pdf", {"file_type": "pdf"}),
        ("old.md", {"modified_at": "2026-09-13T23:59:00+09:00"}),
        ("future.md", {"created_at": "2025-03-02T00:00:00+09:00"}),
    ]:
        await store.replace_generation(name, "g1", [chunk(name, chunk_index=i, **changes) for i in range(3)], file_hash="a" * 64)
    original = store.client.query_points
    observed = []

    async def capture(*args, **kwargs):
        observed.append(kwargs)
        return await original(*args, **kwargs)

    monkeypatch.setattr(store.client, "query_points", capture)
    results = await store.hybrid_search(SearchRequest(
        query="Project Alpha", document_type=["experience"], file_type=["md"],
        created_from="2025-03-01", created_to="2025-03-01",
        modified_from="2026-09-14", modified_to="2026-09-14", limit=20,
    ))
    assert len(results) == 2
    assert {r.source_path for r in results} == {"match.md"}
    assert all(r.score > 0 for r in results)
    call = observed[0]
    assert call["query"].fusion == models.Fusion.RRF
    assert [branch.limit for branch in call["prefetch"]] == [20, 20]
    assert all(branch.filter == call["query_filter"] for branch in call["prefetch"])
    assert [branch.using for branch in call["prefetch"]] == ["dense", "bm25"]
    assert call["prefetch"][1].query.options == {"tokenizer": "multilingual", "language": "none"}


@pytest.mark.anyio
async def test_schema_mismatch_requires_reindex_without_changing_collection(store):
    info = await store.client.get_collection(store.settings.collection_name)
    altered = dict(info.config.metadata)
    altered["dense_model"] = "wrong/model"
    await store.client.update_collection(store.settings.collection_name, metadata=altered)
    with pytest.raises(ValueError, match="reindex"):
        await store.ensure_schema()
    after = await store.client.get_collection(store.settings.collection_name)
    assert after.config.metadata == altered


@pytest.mark.parametrize("changes", [
    {"limit": 0}, {"limit": 21}, {"query": "  "},
    {"created_from": "2026-09-15", "created_to": "2026-09-14"},
    {"modified_from": "2026-09-15", "modified_to": "2026-09-14"},
])
def test_invalid_search_requests_rejected(changes):
    from knowledge_mcp.search import SearchRequest

    with pytest.raises(ValueError):
        SearchRequest(**{"query": "project", **changes})


@pytest.mark.anyio
async def test_empty_generation_removes_all_existing_source_points(store):
    await store.replace_generation("empty.md", "g1", [chunk("empty.md")], file_hash="a" * 64)
    assert await store.replace_generation("empty.md", "g1", [], file_hash="a" * 64) == []
    assert (await store.client.count(store.settings.collection_name)).count == 0


@pytest.mark.anyio
async def test_interrupted_upsert_keeps_completed_generation_until_cleanup(store, monkeypatch):
    previous = await store.replace_generation("public.md", "g1", [chunk("public.md")], file_hash="a" * 64)
    original = store.client.upsert

    async def interrupted_upsert(collection_name, points, **kwargs):
        # Real server accepts one new point, then the simulated connection fails.
        await original(collection_name, points[:1], **kwargs)
        raise ConnectionError("synthetic interrupted write")

    monkeypatch.setattr(store.client, "upsert", interrupted_upsert)
    with pytest.raises(ConnectionError):
        await store.replace_generation("public.md", "g2", [chunk("public.md", chunk_index=i) for i in range(2)], file_hash="b" * 64)
    assert len(await store.client.retrieve(store.settings.collection_name, previous)) == 1
    assert (await store.client.count(store.settings.collection_name)).count == 2
    await store.cleanup_orphans({"public.md": "g1"})
    points, _ = await store.client.scroll(store.settings.collection_name)
    assert [str(p.id) for p in points] == previous


@pytest.mark.anyio
@pytest.mark.parametrize("existing", [False, True])
async def test_dimension_mismatch_or_invalid_dimension_is_rejected(store, monkeypatch, existing):
    name = store.settings.collection_name
    metadata = (await store.client.get_collection(name)).config.metadata
    await store.client.delete_collection(name)
    if existing:
        await store.client.create_collection(
            name, vectors_config={"dense": models.VectorParams(size=384, distance=models.Distance.COSINE)},
            sparse_vectors_config={"bm25": models.SparseVectorParams(modifier=models.Modifier.IDF)},
            metadata=metadata,
        )
        # Existing 384-dim collection must fail schema verification when provider reports 1024.
        with pytest.raises(ValueError, match="schema mismatch"):
            await store.ensure_schema()
        info = await store.client.get_collection(name)
        assert info.config.params.vectors["dense"].size == 384
        assert not info.payload_schema
    else:
        monkeypatch.setattr(store.embedding_provider, "get_vector_size", lambda: 0)
        with pytest.raises(ValueError, match="positive integer"):
            await store.ensure_schema()
        assert not await store.client.collection_exists(name)


@pytest.mark.anyio
async def test_metadata_generation_preserves_file_hash_and_old_points_until_cleanup(store, monkeypatch):
    source = "sidecar.txt"
    source_chunk = chunk(source, file_type="txt")
    file_hash = sha256(source_chunk.document.encode("utf-8")).hexdigest()
    previous = await store.replace_generation(source, "public-sidecar-generation", [source_chunk], file_hash=file_hash)
    original_delete = store.client.delete
    before_cleanup = []

    async def inspect_before_cleanup(*args, **kwargs):
        points, _ = await store.client.scroll(store.settings.collection_name)
        before_cleanup.extend(points)
        return await original_delete(*args, **kwargs)

    monkeypatch.setattr(store.client, "delete", inspect_before_cleanup)
    updated = await store.replace_generation(
        source, "private-sidecar-generation", [replace(source_chunk, security_level="private")], file_hash=file_hash,
    )
    assert set(previous).isdisjoint(updated)
    assert len(before_cleanup) == 2
    old_point = next(p for p in before_cleanup if str(p.id) == previous[0])
    new_point = next(p for p in before_cleanup if str(p.id) == updated[0])
    assert old_point.payload["metadata"]["security_level"] == "public"
    assert old_point.payload["metadata"]["generation"] == "public-sidecar-generation"
    assert new_point.payload["metadata"]["security_level"] == "private"
    assert new_point.payload["metadata"]["generation"] == "private-sidecar-generation"
    assert old_point.payload["metadata"]["file_hash"] == new_point.payload["metadata"]["file_hash"] == file_hash
    assert old_point.payload["document"] == new_point.payload["document"] == source_chunk.document
    assert not await store.client.retrieve(store.settings.collection_name, previous)
    assert len(await store.client.retrieve(store.settings.collection_name, updated)) == 1


@pytest.mark.anyio
async def test_code_blocks_and_related_links_round_trip(store):
    store.settings.project_root.mkdir(parents=True, exist_ok=True)
    (store.settings.project_root / ".knowledge.yaml").write_text(
        "\n".join(
            [
                "markdown:",
                "  related_sections:",
                '    headings: ["Related Links"]',
                '    strip_leading_prefixes: ["🔗"]',
                '    strip_trailing_suffixes: ["(Links)"]',
                "",
            ]
        ),
        encoding="utf-8",
    )
    store.settings = replace(store.settings, vault_config=None)

    path = store.settings.vault_root / "note.md"
    path.write_text(
        "\n".join(
            [
                "---",
                "title: Code Pointer Test",
                "---",
                "# Body Section",
                "core explanation body token",
                "```python",
                "secret_code_token = 1",
                "```",
                "## 🔗 Related Links (Links)",
                "- [[other|other-doc-link]]",
                "",
            ]
        ),
        encoding="utf-8",
    )
    source = parse_source(path, store.settings)
    chunks = chunk_document(source, WhitespaceTokenizer())
    assert len(chunks) == 1
    assert chunks[0].code_blocks == ("L6-L8 (python)",)
    assert chunks[0].related_links_lines == "L9-L10"

    await store.replace_generation(
        source.source_path, "g-v2", chunks, file_hash=sha256(path.read_bytes()).hexdigest()
    )
    candidates = await store.hybrid_candidates(SearchRequest(query="core explanation body token"))
    results = await store.hybrid_search(SearchRequest(query="core explanation body token"))

    assert len(candidates) == 1
    assert len(results) == 1
    for item in (candidates[0], results[0]):
        assert item.document == "core explanation body token"
        assert "secret_code_token" not in item.document
        assert "secret_code_token" not in (item.embedding_text or "")
        assert "other-doc-link" not in item.document
        assert "other-doc-link" not in (item.embedding_text or "")
        assert item.code_blocks == ["L6-L8 (python)"]
        assert item.related_links_lines == "L9-L10"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("mode", "code_blocks_value", "related_value", "expected_blocks", "expected_related"),
    [
        ("missing", None, None, [], None),
        ("malformed_types", "L1-L2", 42, [], None),
        ("malformed_items", ["L1-L2 (python)", 99, "  "], "   ", ["L1-L2 (python)"], None),
        ("non_str_list_and_list_related", [1, None], ["L3-L4"], [], None),
    ],
)
async def test_legacy_and_malformed_code_blocks_metadata_defaults_safely(
    store, mode, code_blocks_value, related_value, expected_blocks, expected_related
):
    name = store.settings.collection_name
    point_ids = await store.replace_generation("legacy.md", "g1", [chunk("legacy.md")], file_hash="a" * 64)
    if mode == "missing":
        await store.client.delete_payload(
            name, ["metadata.code_blocks", "metadata.related_links_lines"], point_ids, wait=True
        )
    else:
        record, = await store.client.retrieve(name, point_ids, with_payload=True)
        await store.client.set_payload(
            name,
            {
                "metadata": {
                    **record.payload["metadata"],
                    "code_blocks": code_blocks_value,
                    "related_links_lines": related_value,
                }
            },
            points=point_ids,
            wait=True,
        )

    candidate, = await store.hybrid_candidates(SearchRequest(query="Project Alpha"))
    assert candidate.code_blocks == expected_blocks
    assert candidate.related_links_lines == expected_related


@pytest.mark.anyio
async def test_custom_bm25_options_recorded_and_enforced(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".knowledge.yaml").write_text(
        "retrieval:\n  bm25:\n    tokenizer: word\n    language: english\n",
        encoding="utf-8",
    )
    collection = "knowledge_bm25_" + uuid4().hex
    settings = replace(
        Settings.from_paths(vault_root=vault, project_root=project),
        collection_name=collection,
    )
    store = await make_store(settings)
    observed_queries = []
    try:
        await store.ensure_schema()
        info = await store.client.get_collection(collection)
        assert info.config.metadata["bm25_options"] == {"tokenizer": "word", "language": "english"}

        original_upsert = store.client.upsert
        upserted_points = []

        async def spy_upsert(collection_name, points, **kwargs):
            upserted_points.extend(points)
            return await original_upsert(collection_name, points, **kwargs)

        original_query_points = store.client.query_points

        async def spy_query_points(*args, **kwargs):
            observed_queries.append(kwargs)
            return await original_query_points(*args, **kwargs)

        monkeypatch.setattr(store.client, "upsert", spy_upsert)
        monkeypatch.setattr(store.client, "query_points", spy_query_points)

        await store.replace_generation("note.md", "g1", [chunk("note.md", "alpha project")], file_hash="a" * 64)
        assert upserted_points[0].vector["bm25"].options == {"tokenizer": "word", "language": "english"}

        candidates = await store.hybrid_candidates(SearchRequest(query="alpha"))
        assert len(candidates) == 1
        assert observed_queries[0]["prefetch"][1].query.options == {"tokenizer": "word", "language": "english"}

        # Different bm25 options on an existing collection must fail schema verification.
        other_project = tmp_path / "other_project"
        other_project.mkdir()
        mismatch_settings = replace(
            Settings.from_paths(vault_root=vault, project_root=other_project),
            collection_name=collection,
        )
        mismatch_store = await make_store(mismatch_settings)
        try:
            with pytest.raises(ValueError, match="schema mismatch"):
                await mismatch_store.ensure_schema()
        finally:
            await mismatch_store.client.close()
    finally:
        if await store.client.collection_exists(collection):
            await store.client.delete_collection(collection)
        await store.client.close()


@pytest.mark.anyio
async def test_custom_retrieval_tuning_applies_prefetch_rerank_cap_and_source_limit(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".knowledge.yaml").write_text(
        "\n".join(
            [
                "retrieval:",
                "  prefetch_limit: 5",
                "  rerank_candidates: 3",
                "  max_chunks_per_source: 3",
                "",
            ]
        ),
        encoding="utf-8",
    )
    collection = "knowledge_tuning_" + uuid4().hex
    settings = replace(
        Settings.from_paths(vault_root=vault, project_root=project),
        collection_name=collection,
    )
    store = await make_store(settings)
    try:
        await store.ensure_schema()
        await store.replace_generation(
            "doc_a.md",
            "g1",
            [chunk("doc_a.md", f"Project Alpha chunk {i}", chunk_index=i) for i in range(4)],
            file_hash="a" * 64,
        )
        await store.replace_generation(
            "doc_b.md",
            "g1",
            [chunk("doc_b.md", f"Project Alpha other {i}", chunk_index=i) for i in range(2)],
            file_hash="b" * 64,
        )

        observed = []
        original_query_points = store.client.query_points

        async def spy_query_points(*args, **kwargs):
            observed.append(kwargs)
            return await original_query_points(*args, **kwargs)

        monkeypatch.setattr(store.client, "query_points", spy_query_points)
        candidates = await store.hybrid_candidates(SearchRequest(query="Project Alpha", limit=10))
        assert [branch.limit for branch in observed[0]["prefetch"]] == [5, 5]
        assert observed[0]["limit"] == 3
        assert len(candidates) == 3

        (project / ".knowledge.yaml").write_text(
            "\n".join(
                [
                    "retrieval:",
                    "  prefetch_limit: 10",
                    "  rerank_candidates: 7",
                    "  max_chunks_per_source: 3",
                    "",
                ]
            ),
            encoding="utf-8",
        )
        store.settings = replace(store.settings, vault_config=None)
        results = await store.hybrid_search(SearchRequest(query="Project Alpha", limit=10))
        assert [branch.limit for branch in observed[1]["prefetch"]] == [10, 10]
        assert observed[1]["limit"] == 7
        assert sum(1 for item in results if item.source_path == "doc_a.md") == 3
        assert sum(1 for item in results if item.source_path == "doc_b.md") == 2

        # Re-load with max_chunks_per_source: 1 on the same collection.
        (project / ".knowledge.yaml").write_text(
            "retrieval:\n  prefetch_limit: 10\n  rerank_candidates: 7\n  max_chunks_per_source: 1\n",
            encoding="utf-8",
        )
        store.settings = replace(store.settings, vault_config=None)
        capped = await store.hybrid_search(SearchRequest(query="Project Alpha", limit=10))
        assert sum(1 for item in capped if item.source_path == "doc_a.md") == 1
        assert sum(1 for item in capped if item.source_path == "doc_b.md") == 1
    finally:
        if await store.client.collection_exists(collection):
            await store.client.delete_collection(collection)
        await store.client.close()


@pytest.mark.anyio
async def test_search_filter_and_qdrant_boundaries_follow_configured_timezone(tmp_path):
    from datetime import date, timedelta, timezone
    from knowledge_mcp.search import search_filter

    req = SearchRequest(
        query="q",
        created_from=date(2025, 3, 1),
        created_to=date(2025, 3, 1),
    )
    utc_filter = search_filter(req, tzinfo=timezone.utc)
    assert utc_filter.must[1].range.gte.utcoffset() == timedelta(0)
    assert utc_filter.must[1].range.lte.utcoffset() == timedelta(0)

    seoul = timezone(timedelta(hours=9))
    seoul_filter = search_filter(req, tzinfo=seoul)
    assert seoul_filter.must[1].range.gte.utcoffset() == timedelta(hours=9)
    assert seoul_filter.must[1].range.lte.utcoffset() == timedelta(hours=9)

    vault = tmp_path / "vault"
    vault.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    (project / ".knowledge.yaml").write_text("metadata:\n  timezone: 'UTC'\n", encoding="utf-8")
    collection = "knowledge_tz_" + uuid4().hex
    settings = replace(
        Settings.from_paths(vault_root=vault, project_root=project),
        collection_name=collection,
    )
    store = await make_store(settings)
    try:
        await store.ensure_schema()
        # 2025-03-01T20:00:00+00:00 is March 1 in UTC, but March 2 05:00 in +09:00.
        await store.replace_generation(
            "boundary.md",
            "g1",
            [chunk("boundary.md", created_at="2025-03-01T20:00:00+00:00")],
            file_hash="a" * 64,
        )
        march1_utc = await store.hybrid_search(
            SearchRequest(query="Project Alpha", created_from="2025-03-01", created_to="2025-03-01")
        )
        assert [item.source_path for item in march1_utc] == ["boundary.md"]

        (project / ".knowledge.yaml").write_text("metadata:\n  timezone: '+09:00'\n", encoding="utf-8")
        store.settings = replace(store.settings, vault_config=None)
        march1_seoul = await store.hybrid_search(
            SearchRequest(query="Project Alpha", created_from="2025-03-01", created_to="2025-03-01")
        )
        assert march1_seoul == []
        march2_seoul = await store.hybrid_search(
            SearchRequest(query="Project Alpha", created_from="2025-03-02", created_to="2025-03-02")
        )
        assert [item.source_path for item in march2_seoul] == ["boundary.md"]
    finally:
        if await store.client.collection_exists(collection):
            await store.client.delete_collection(collection)
        await store.client.close()
