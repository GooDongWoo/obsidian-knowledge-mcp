"""Local embedding provider for SentenceTransformer dense models."""

import os
import threading

import numpy as np

from .config import Settings
from .embedding_protocol import EmbeddingProvider, Tokenizer
from .inference_precision import model_dtype_kwargs, require_cuda_bf16, resolve_torch_precision
from .state import run_blocking


_TORCH_RESOURCE_LOCK = threading.Lock()
_MODEL_INFERENCE_LOCK = threading.Lock()
_configured_cuda_budget = None


def _limit_cpu_threads(threads: int = 4) -> None:
    """Cap PyTorch CPU thread usage to avoid CPU spikes during inference."""
    try:
        import torch

        max_threads = min(threads, os.cpu_count() or 1)
        torch.set_num_threads(max_threads)
    except ImportError:
        pass


def configure_torch_resources(cpu_threads: int = 4, cuda_memory_fraction: float | None = None) -> None:
    """Set process inference parallelism and optional CUDA allocator budget."""
    global _configured_cuda_budget
    import torch
    with _TORCH_RESOURCE_LOCK:
        if torch.get_num_threads() != min(cpu_threads, os.cpu_count() or 1):
            _limit_cpu_threads(cpu_threads)
        if cuda_memory_fraction is not None and torch.cuda.is_available():
            budget = (torch.cuda, cuda_memory_fraction)
            if _configured_cuda_budget != budget:
                torch.cuda.set_per_process_memory_fraction(cuda_memory_fraction)
                _configured_cuda_budget = budget


class _SentenceTransformerTokenizer:
    def __init__(self, tokenizer):
        self._tokenizer = tokenizer

    def encode(self, text: str) -> list[int]:
        return self._tokenizer.encode(text, add_special_tokens=False)

    def decode(self, tokens: list[int]) -> str:
        return self._tokenizer.decode(tokens, skip_special_tokens=True)


class LocalSentenceTransformerProvider(EmbeddingProvider):
    """Lazy SentenceTransformer embedding provider (PyTorch CUDA/CPU)."""

    def __init__(self, model_name: str, *, settings: Settings | None = None):
        self.batch_size = settings.embedding_batch_size if settings else 8
        self.cpu_threads = settings.cpu_threads if settings else 4
        self.cuda_memory_fraction = settings.cuda_memory_fraction if settings else None
        self.precision_policy = settings.inference_precision if settings else "auto"
        self.effective_dtype = None
        self.device = None
        self.model_name = model_name
        self._model = None
        self._vector_size: int | None = None
        self._model_lock = threading.Lock()

    @property
    def model(self):
        with self._model_lock:
            if self._model is None:
                import torch

                configure_torch_resources(self.cpu_threads, self.cuda_memory_fraction)
                from sentence_transformers import SentenceTransformer

                device = "cuda" if torch.cuda.is_available() else "cpu"
                dtype = resolve_torch_precision(self.precision_policy, device)
                require_cuda_bf16(device, dtype)
                self._model = SentenceTransformer(
                    self.model_name, device=device, **model_dtype_kwargs(SentenceTransformer, dtype)
                )
                self.device, self.effective_dtype = device, dtype
        return self._model

    def warmup(self) -> None:
        """Preload the embedding model."""
        _ = self.model

    async def embed_documents(self, documents: list[str]) -> list[list[float]]:
        if not documents:
            return []
        vectors = await run_blocking(self._encode, documents)
        return vectors.tolist()

    async def embed_query(self, query: str) -> list[float]:
        vectors = await run_blocking(self._encode, [query])
        return vectors[0].tolist()

    def _encode(self, documents: list[str]):
        if not documents:
            return np.empty((0, self._vector_size or 0), dtype=np.float32)
        # Resolve the lazy model in the worker too: evaluating self.model.encode
        # before dispatch would construct it on the event loop on first use.
        with _MODEL_INFERENCE_LOCK:
            vectors = np.asarray(
                self.model.encode(documents, batch_size=self.batch_size, normalize_embeddings=True),
                dtype=np.float32,
            )
        if vectors.shape != (len(documents), self.get_vector_size()):
            raise ValueError("Invalid embedding shape")
        if not np.isfinite(vectors).all() or not np.any(vectors != 0, axis=1).all():
            raise ValueError("Invalid embedding: vectors must be finite and nonzero")
        return vectors

    def get_vector_name(self) -> str:
        return f"st-{self.model_name.split('/')[-1].lower()}"

    def get_vector_size(self) -> int:
        if self._vector_size is None:
            dim = self.model.get_sentence_embedding_dimension()
            if isinstance(dim, bool) or not isinstance(dim, int) or dim < 1:
                raise ValueError(f"Invalid embedding dimension for {self.model_name!r}: {dim!r}")
            self._vector_size = dim
        return self._vector_size

    def get_tokenizer(self) -> Tokenizer:
        return _SentenceTransformerTokenizer(self.model.tokenizer)


def create_embedding_provider(model_name: str, *, settings: Settings | None = None) -> EmbeddingProvider:
    if not isinstance(model_name, str) or not model_name.strip():
        raise ValueError("Dense model name must be a non-empty string")
    return LocalSentenceTransformerProvider(model_name.strip(), settings=settings)
