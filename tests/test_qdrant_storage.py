from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import json

import pytest

from knowledge_mcp.config import Settings
from knowledge_mcp.cli import ensure_qdrant


@pytest.fixture
def settings(tmp_path):
    return replace(Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project"),
                   qdrant_native_storage=tmp_path / "native", qdrant_executable=str(tmp_path / "qdrant.exe"))


def test_native_default_is_short_separate_and_project_specific(tmp_path):
    first = Settings.from_paths(vault_root=tmp_path / "v", project_root=tmp_path / "a")
    second = Settings.from_paths(vault_root=tmp_path / "v", project_root=tmp_path / "b")
    assert first.qdrant_storage_dir.is_absolute()
    assert first.qdrant_storage_dir.parent == Path.home() / ".knowledge-qdrant"
    assert first.qdrant_storage_dir != second.qdrant_storage_dir


def test_existing_healthy_server_needs_no_binary_or_storage(settings, monkeypatch):
    from knowledge_mcp import qdrant_process as native
    monkeypatch.setattr(native, "_healthy", lambda url: True)
    monkeypatch.setattr(native.subprocess, "Popen", lambda *a, **k: pytest.fail("must reuse server"))
    ensure_qdrant(settings)
    assert not settings.qdrant_storage_dir.exists()


def test_unknown_nonempty_storage_is_never_adopted(settings):
    from knowledge_mcp.qdrant_process import prepare_native_storage
    settings.qdrant_storage_dir.mkdir()
    old = settings.qdrant_storage_dir / "collections"
    old.mkdir()
    with pytest.raises(RuntimeError, match="snapshot"):
        prepare_native_storage(settings.qdrant_storage_dir)
    assert list(settings.qdrant_storage_dir.iterdir()) == [old]


def test_empty_storage_gets_durable_marker_and_restarts(settings):
    from knowledge_mcp.qdrant_process import prepare_native_storage, OWNER_MARKER
    prepare_native_storage(settings.qdrant_storage_dir)
    marker = settings.qdrant_storage_dir / OWNER_MARKER
    assert json.loads(marker.read_text())["format"] == 1
    (settings.qdrant_storage_dir / "collections").mkdir()
    prepare_native_storage(settings.qdrant_storage_dir)
    marker.write_text("{}")
    with pytest.raises(RuntimeError, match="ownership"):
        prepare_native_storage(settings.qdrant_storage_dir)


def test_native_launcher_absolute_paths_loopback_hidden_and_health_wait(settings, monkeypatch):
    from knowledge_mcp import qdrant_process as native
    Path(settings.qdrant_executable).touch()
    health = iter([False, False, True])
    monkeypatch.setattr(native, "_healthy", lambda url: next(health))
    calls = []
    process = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(native.subprocess, "Popen", lambda *a, **k: calls.append((a, k)) or process)
    ensure_qdrant(settings)
    args, kwargs = calls[0]
    assert args[0][0] == str(Path(settings.qdrant_executable).resolve())
    env = kwargs["env"]
    assert env["QDRANT__SERVICE__HOST"] == "127.0.0.1"
    assert env["QDRANT__SERVICE__HTTP_PORT"] == "26333"
    assert env["QDRANT__SERVICE__GRPC_PORT"] == "26334"
    assert env["QDRANT__STORAGE__STORAGE_PATH"] == str(settings.qdrant_storage_dir)
    assert Path(env["QDRANT__STORAGE__SNAPSHOTS_PATH"]).is_absolute()
    assert env["QDRANT__TELEMETRY_DISABLED"] == "true"
    assert kwargs["stdin"] == native.subprocess.DEVNULL


def test_failed_owned_child_is_reaped_and_error_is_actionable(settings, monkeypatch):
    from knowledge_mcp import qdrant_process as native
    Path(settings.qdrant_executable).touch()
    monkeypatch.setattr(native, "_healthy", lambda url: False)
    calls = []
    process = SimpleNamespace(poll=lambda: None, terminate=lambda: calls.append("terminate"),
                              wait=lambda **kw: calls.append("wait"))
    monkeypatch.setattr(native.subprocess, "Popen", lambda *a, **k: process)
    with pytest.raises(RuntimeError, match="Qdrant.*log"):
        ensure_qdrant(settings, timeout_seconds=0)
    assert calls == ["terminate", "wait"]


def test_settings_read_native_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_VAULT_ROOT", str(tmp_path / "v"))
    monkeypatch.setenv("KNOWLEDGE_PROJECT_ROOT", str(tmp_path / "p"))
    monkeypatch.setenv("KNOWLEDGE_QDRANT_NATIVE_STORAGE", str(tmp_path / "native"))
    monkeypatch.setenv("KNOWLEDGE_QDRANT_EXECUTABLE", str(tmp_path / "qdrant.exe"))
    config = Settings.from_env("test")
    assert config.qdrant_storage_dir == tmp_path / "native"
    assert config.qdrant_executable == str(tmp_path / "qdrant.exe")


def test_native_finds_executable_on_path(settings, monkeypatch):
    from knowledge_mcp import qdrant_process as native
    executable = Path(settings.qdrant_executable)
    executable.touch()
    health = iter([False, False, True])
    monkeypatch.setattr(native, "_healthy", lambda url: next(health))
    monkeypatch.setattr(native.shutil, "which", lambda name: str(executable))
    calls = []
    monkeypatch.setattr(native.subprocess, "Popen", lambda *a, **k: calls.append(a) or SimpleNamespace(poll=lambda: None))
    ensure_qdrant(replace(settings, qdrant_executable=None))
    assert calls[0][0][0] == str(executable)


def test_missing_binary_does_not_create_native_storage(settings, monkeypatch):
    from knowledge_mcp import qdrant_process as native
    monkeypatch.setattr(native, "_healthy", lambda url: False)
    with pytest.raises(RuntimeError, match="Set KNOWLEDGE_QDRANT_EXECUTABLE to the absolute Qdrant executable path, or put qdrant on PATH") as exc_info:
        ensure_qdrant(settings)
    assert "1.19.1" not in str(exc_info.value)
    assert not settings.qdrant_storage_dir.exists()


@pytest.mark.parametrize("url,expected_host,expected_port,expected_grpc_port", [
    ("http://127.0.0.1:6333", "127.0.0.1", "6333", "6334"),
    ("http://[::1]:16333", "::1", "16333", "16334"),
    ("http://127.0.0.1:65535", "127.0.0.1", "65535", "65534"),
])
def test_native_launcher_accepts_custom_loopback_hosts_and_ports(
    settings, monkeypatch, url, expected_host, expected_port, expected_grpc_port
):
    from knowledge_mcp import qdrant_process as native
    Path(settings.qdrant_executable).touch()
    health = iter([False, False, True])
    monkeypatch.setattr(native, "_healthy", lambda _url: next(health))
    calls = []
    process = SimpleNamespace(poll=lambda: None)
    monkeypatch.setattr(native.subprocess, "Popen", lambda *a, **k: calls.append((a, k)) or process)
    custom_settings = replace(settings, qdrant_url=url)
    ensure_qdrant(custom_settings)
    env = calls[0][1]["env"]
    assert env["QDRANT__SERVICE__HOST"] == expected_host
    assert env["QDRANT__SERVICE__HTTP_PORT"] == expected_port
    assert env["QDRANT__SERVICE__GRPC_PORT"] == expected_grpc_port


@pytest.mark.anyio
@pytest.mark.parametrize("vector_size", [384, 1024])
async def test_qdrant_store_supports_dynamic_vector_dimensions_and_custom_loopback_url(tmp_path, monkeypatch, vector_size):
    from qdrant_client import models as qmodels
    from knowledge_mcp import qdrant_store
    from knowledge_mcp.documents import Chunk

    assert not hasattr(qdrant_store, "DENSE_SIZE")

    created = {}
    upserted = []

    class FakeClient:
        def __init__(self, *, url, cloud_inference):
            self.url = url
            self.cloud_inference = cloud_inference
            self.exists = False

        async def collection_exists(self, name):
            return self.exists

        async def create_collection(self, name, *, vectors_config, sparse_vectors_config, metadata):
            created["name"] = name
            created["size"] = vectors_config["dense"].size
            created["metadata"] = metadata
            self.exists = True

        async def get_collection(self, name):
            return SimpleNamespace(
                config=SimpleNamespace(
                    params=SimpleNamespace(
                        vectors={"dense": qmodels.VectorParams(size=created["size"], distance=qmodels.Distance.COSINE)},
                        sparse_vectors={"bm25": qmodels.SparseVectorParams(modifier=qmodels.Modifier.IDF)},
                    ),
                    metadata=created["metadata"],
                ),
                payload_schema={
                    f"metadata.{field}": SimpleNamespace(data_type=dtype)
                    for field, dtype in qdrant_store.PAYLOAD_INDEXES.items()
                },
            )

        async def upsert(self, collection, points, wait=True):
            upserted.extend(points)

        async def delete(self, *args, **kwargs):
            pass

    class FakeProvider:
        def get_vector_size(self):
            return vector_size

        async def embed_documents(self, docs):
            return [[0.5] * vector_size for _ in docs]

    monkeypatch.setattr(qdrant_store, "AsyncQdrantClient", FakeClient)
    vault = tmp_path / "vault"
    vault.mkdir()
    settings = replace(
        Settings.from_paths(vault_root=vault, project_root=tmp_path / "project"),
        qdrant_url="http://localhost:16333",
        dense_model=f"custom/model-{vector_size}",
    )
    store = qdrant_store.KnowledgeStore(settings, FakeProvider())
    assert store.client.url == "http://localhost:16333"
    await store.ensure_schema()
    assert created["size"] == vector_size

    chunk = Chunk(
        source_path="note.md",
        document="body",
        embedding_text="title\nbody",
        chunk_index=0,
        document_type="other",
        document_type_source="fallback",
        file_type="md",
        security_level="public",
        created_at="2025-01-01T00:00:00+00:00",
        modified_at="2025-01-01T00:00:00+00:00",
    )
    point_ids = await store.replace_generation("note.md", "g1", [chunk], file_hash="h1")
    assert len(point_ids) == 1
    assert len(upserted[0].vector["dense"]) == vector_size

    # Mismatched vector length from provider is rejected.
    async def wrong_dim_embed(docs):
        return [[0.5] * (vector_size + 1) for _ in docs]

    store.embedding_provider.embed_documents = wrong_dim_embed
    with pytest.raises(ValueError, match="dimension mismatch"):
        await store.replace_generation("note.md", "g2", [chunk], file_hash="h2")

    # KnowledgeStore validates qdrant_url even if a settings-like object bypasses Settings.__post_init__.
    bad_settings = SimpleNamespace(qdrant_url="https://remote.example:26333", vault_root=vault)
    with pytest.raises(ValueError, match="KNOWLEDGE_QDRANT_URL"):
        qdrant_store.KnowledgeStore(bad_settings, FakeProvider())  # type: ignore[arg-type]


def test_native_storage_rejects_relative_override(settings):
    with pytest.raises(ValueError, match="absolute"):
        replace(settings, qdrant_native_storage=Path("relative"))


@pytest.mark.skipif(__import__("sys").platform != "win32", reason="Windows detached qdrant flags")
def test_native_qdrant_uses_detached_breakaway_flags_on_windows(settings, monkeypatch):
    import subprocess
    from knowledge_mcp import qdrant_process as native
    from knowledge_mcp.service import CREATE_BREAKAWAY_FROM_JOB

    Path(settings.qdrant_executable).touch()
    health = iter([False, False, True])
    monkeypatch.setattr(native, "_healthy", lambda url: next(health))
    seen_flags = []
    process = SimpleNamespace(poll=lambda: None)

    def fake_popen(*args, **kwargs):
        seen_flags.append(kwargs["creationflags"])
        if len(seen_flags) == 1:
            raise PermissionError("Access is denied")
        return process

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    ensure_qdrant(settings)
    base = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    assert seen_flags == [base | CREATE_BREAKAWAY_FROM_JOB, base]

