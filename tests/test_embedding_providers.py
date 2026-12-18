import asyncio
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from knowledge_mcp import embeddings


@pytest.fixture(autouse=True)
def cpu_torch_device(monkeypatch):
    # Each CUDA-specific test overrides this; never depend on the host GPU.
    monkeypatch.setattr("torch.cuda.is_available", lambda: False)


def test_factory_accepts_any_non_empty_model_and_rejects_blank(monkeypatch):
    captured = []

    def fake_provider(name, *, settings=None):
        captured.append((name, settings))
        return ("provider", name, settings)

    monkeypatch.setattr(embeddings, "LocalSentenceTransformerProvider", fake_provider)
    assert embeddings.create_embedding_provider("BAAI/bge-m3") == ("provider", "BAAI/bge-m3", None)
    assert embeddings.create_embedding_provider(" sentence-transformers/all-MiniLM-L6-v2 ") == (
        "provider",
        "sentence-transformers/all-MiniLM-L6-v2",
        None,
    )
    assert embeddings.create_embedding_provider("dragonkue/BGE-m3-ko") == ("provider", "dragonkue/BGE-m3-ko", None)
    for bad in ("", "   ", None, 123):
        with pytest.raises(ValueError):
            embeddings.create_embedding_provider(bad)  # type: ignore[arg-type]

    for removed in ("LocalFastEmbedProvider", "_FastEmbedTokenizer", "prepare_cuda_runtime", "select_device"):
        assert not hasattr(embeddings, removed)


@pytest.mark.parametrize("model_name,dim", [
    ("sentence-transformers/all-MiniLM-L6-v2", 384),
    ("BAAI/bge-m3", 1024),
])
def test_provider_queries_and_caches_dynamic_vector_dimension(monkeypatch, model_name, dim):
    dim_calls = []

    class FakeSentenceTransformer:
        def __init__(self, name, *, device=None, model_kwargs=None):
            assert name == model_name
            self.tokenizer = SimpleNamespace(
                encode=lambda text, **kwargs: [11, 12],
                decode=lambda ids, **kwargs: "decoded",
            )

        def get_sentence_embedding_dimension(self):
            dim_calls.append(True)
            return dim

        def encode(self, texts, *, batch_size, normalize_embeddings):
            assert batch_size == 8
            return np.full((len(texts), dim), 1 / np.sqrt(dim), dtype=np.float32)

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=FakeSentenceTransformer))
    provider = embeddings.LocalSentenceTransformerProvider(model_name)
    assert provider.get_vector_size() == dim
    assert provider.get_vector_size() == dim
    assert len(dim_calls) == 1
    assert len(asyncio.run(provider.embed_query("query"))) == dim
    docs = asyncio.run(provider.embed_documents(["doc1", "doc2"]))
    assert len(docs) == 2 and all(len(row) == dim for row in docs)
    assert len(dim_calls) == 1
    tokenizer = provider.get_tokenizer()
    assert tokenizer.encode("text") == [11, 12]
    assert tokenizer.decode([11, 12]) == "decoded"


@pytest.mark.parametrize("bad_dim", [None, 0, -3, True, "384"])
def test_provider_rejects_invalid_reported_embedding_dimension(monkeypatch, bad_dim):
    class FakeSentenceTransformer:
        def __init__(self, name, *, device=None, model_kwargs=None):
            pass

        def get_sentence_embedding_dimension(self):
            return bad_dim

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=FakeSentenceTransformer))
    provider = embeddings.LocalSentenceTransformerProvider("test-model")
    with pytest.raises(ValueError, match="dimension"):
        provider.get_vector_size()


@pytest.mark.parametrize("batch,expected", [(None, 8), (3, 3)])
@pytest.mark.anyio
async def test_embedding_batch_reaches_actual_encode(tmp_path, monkeypatch, batch, expected):
    from dataclasses import replace
    from knowledge_mcp.config import Settings
    calls = []
    class Model:
        def __init__(self, name, *, device=None, model_kwargs=None):
            pass
        def get_sentence_embedding_dimension(self):
            return 1024
        def encode(self, texts, *, batch_size, normalize_embeddings):
            calls.append((batch_size, normalize_embeddings))
            return np.full((len(texts), 1024), 1 / 32, dtype=np.float32)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=Model))
    settings = Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project")
    if batch is not None:
        settings = replace(settings, embedding_batch_size=batch)
    provider = embeddings.create_embedding_provider(settings.dense_model, settings=settings)
    assert provider._model is None
    assert len(await provider.embed_documents(["synthetic"] * 10)) == 10
    assert len(await provider.embed_query("synthetic")) == 1024
    assert calls == [(expected, True), (expected, True)]


@pytest.mark.parametrize("cuda,policy,device,dtype", [
    (True, "auto", "cuda", "bfloat16"),
    (False, "auto", "cpu", "float32"),
    (True, "float32", "cuda", "float32"),
    (False, "float32", "cpu", "float32"),
])
@pytest.mark.parametrize("first_access", ["query", "documents", "tokenizer"])
def test_torch_embedding_policy_applies_to_every_lazy_entry(
    tmp_path, monkeypatch, cuda, policy, device, dtype, first_access
):
    from contextlib import nullcontext
    from dataclasses import replace
    import torch
    from knowledge_mcp.config import Settings

    constructors, encodes, probes = [], [], []
    tokenizer = SimpleNamespace(
        encode=lambda text, **kwargs: [11] if kwargs == {"add_special_tokens": False} else [],
        decode=lambda tokens, **kwargs: "decoded" if kwargs == {"skip_special_tokens": True} else "",
    )
    class Model:
        def __init__(self, name, *, device, model_kwargs):
            constructors.append((name, device, model_kwargs))
            self.tokenizer = tokenizer
        def get_sentence_embedding_dimension(self):
            return 1024
        def encode(self, texts, *, batch_size, normalize_embeddings):
            encodes.append((texts, batch_size, normalize_embeddings))
            values = np.zeros((len(texts), 1024), dtype=np.float64)
            values[:, 0] = [1.0 if text == "first" else -1.0 for text in texts]
            return values

    monkeypatch.setattr(torch.cuda, "is_available", lambda: cuda)
    monkeypatch.setattr(torch.cuda, "device", lambda selected: nullcontext())
    def supported(including_emulation=True):
        probes.append(including_emulation)
        return True
    monkeypatch.setattr(torch.cuda, "is_bf16_supported", supported)
    monkeypatch.setattr(embeddings, "configure_torch_resources", lambda *_: None)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=Model))
    settings = replace(Settings.from_paths(vault_root=tmp_path / "vault", project_root=tmp_path / "project"),
                       inference_precision=policy)
    provider = embeddings.LocalSentenceTransformerProvider(settings.dense_model, settings=settings)
    assert (provider.precision_policy, provider.device, provider.effective_dtype) == (policy, None, None)
    if first_access == "query":
        assert asyncio.run(provider.embed_query("first"))[0] == 1.0
    elif first_access == "documents":
        assert [row[0] for row in asyncio.run(provider.embed_documents(["first", "second"]))] == [1.0, -1.0]
    else:
        adapter = provider.get_tokenizer()
        assert adapter.encode("text") == [11]
        assert adapter.decode([11]) == "decoded"
    vectors = asyncio.run(provider.embed_documents(["first", "second"]))
    assert provider._encode(["first"]).dtype == np.float32
    assert all(type(value) is float for row in vectors for value in row)
    assert (provider.device, provider.effective_dtype) == (device, dtype)
    assert constructors == [(settings.dense_model, device, {"torch_dtype": dtype})]
    assert probes == ([False] if cuda and policy == "auto" else [])
    assert all(batch == 8 and normalize is True for _, batch, normalize in encodes)


def test_embedding_unsupported_bf16_fails_before_model_construction(monkeypatch):
    from contextlib import nullcontext
    import torch
    constructors = []
    class Model:
        def __init__(self, name, *, device=None, model_kwargs=None):
            constructors.append(name)
    monkeypatch.setattr(torch.cuda, "is_available", lambda: True)
    monkeypatch.setattr(torch.cuda, "device", lambda _: nullcontext())
    monkeypatch.setattr(torch.cuda, "is_bf16_supported", lambda including_emulation=True: False)
    monkeypatch.setattr(embeddings, "configure_torch_resources", lambda *_: None)
    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=Model))
    provider = embeddings.LocalSentenceTransformerProvider("test-model")
    with pytest.raises(RuntimeError, match="bfloat16 support"):
        provider.warmup()
    assert constructors == []
    assert provider._model is None
    assert provider.device is None and provider.effective_dtype is None


def test_empty_embedding_documents_do_not_load_model(monkeypatch):
    def forbidden(*_):
        pytest.fail("empty documents loaded model")
    monkeypatch.setattr(embeddings, "configure_torch_resources", forbidden)
    provider = embeddings.LocalSentenceTransformerProvider("test-model")
    assert asyncio.run(provider.embed_documents([])) == []
    assert provider._model is None


@pytest.mark.parametrize("bad_vectors", [
    np.zeros((1, 1024)),
    np.full((1, 1024), np.nan),
    np.full((1, 1024), np.inf),
    np.ones((1, 1023)),
    np.ones((2, 1024)),
    np.ones(1024),
])
@pytest.mark.parametrize("method,argument", [("embed_query", "query"), ("embed_documents", ["doc"])])
def test_embedding_rejects_invalid_vectors(bad_vectors, method, argument):
    provider = embeddings.LocalSentenceTransformerProvider("test-model")
    provider._model = SimpleNamespace(
        encode=lambda *args, **kwargs: bad_vectors,
        get_sentence_embedding_dimension=lambda: 1024,
    )
    with pytest.raises(ValueError, match="embedding"):
        asyncio.run(getattr(provider, method)(argument))


def test_embedding_float32_numpy_boundary_after_small_bf16_tensor():
    import torch
    provider = embeddings.LocalSentenceTransformerProvider("test-model")
    tensor = torch.zeros((1, 1024), dtype=torch.bfloat16)
    tensor[0, 0] = 1
    # SentenceTransformer.encode converts bf16 tensors to float32 before NumPy.
    provider._model = SimpleNamespace(
        encode=lambda *args, **kwargs: tensor.float().numpy(),
        get_sentence_embedding_dimension=lambda: 1024,
    )
    vectors = provider._encode(["doc"])
    assert vectors.dtype == np.float32
    assert vectors.tolist() == [[1.0] + [0.0] * 1023]
