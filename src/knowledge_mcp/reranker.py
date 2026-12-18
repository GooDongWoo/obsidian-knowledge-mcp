"""Lazy local cross-encoder reranker (PyTorch CUDA/CPU)."""

import asyncio
import math
import threading

from .config import DEFAULT_RERANKER_MODEL, Settings
from .embeddings import _MODEL_INFERENCE_LOCK, configure_torch_resources
from .inference_precision import model_dtype_kwargs, require_cuda_bf16, resolve_torch_precision
from .search import SearchResult, usable_embedding_text
from .state import run_blocking


class RerankError(RuntimeError):
    """Stable optional-ranking failure; exception payloads stay private."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class LocalReranker:
    model_name = DEFAULT_RERANKER_MODEL

    def __init__(self, *, settings: Settings | None = None, model_name: str | None = None):
        selected_model = model_name if model_name is not None else (
            settings.reranker_model if settings is not None else DEFAULT_RERANKER_MODEL
        )
        if not isinstance(selected_model, str) or not selected_model.strip():
            raise ValueError("reranker_model must be a non-empty string")
        self.model_name = selected_model.strip()
        self.batch_size = settings.reranker_batch_size if settings else 8
        self.cpu_threads = settings.cpu_threads if settings else 4
        self.cuda_memory_fraction = settings.cuda_memory_fraction if settings else None
        self.precision_policy = settings.inference_precision if settings else "auto"
        self.effective_dtype: str | None = None
        self._model = None
        self._lock = asyncio.Lock()
        self._model_lock = threading.Lock()
        self.device: str | None = None
        self._initialization_error: str | None = None
        self._device_fallback: str | None = None
        self._last_fallback: str | None = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def status(self) -> dict:
        return {"model": self.model_name, "loaded": self.loaded,
                "device": self.device, "last_fallback": self._last_fallback,
                "precision_policy": self.precision_policy, "effective_dtype": self.effective_dtype}

    def warmup(self) -> None:
        """Preload the cross-encoder model."""
        with self._model_lock:
            if self._initialization_error:
                raise RerankError(self._initialization_error)
            if self._model is None:
                try:
                    self._initialize()
                except Exception:
                    self._initialization_error = "reranker_init_failed"
                    self._last_fallback = self._initialization_error
                    raise RerankError(self._initialization_error) from None

    def _initialize(self) -> None:
        configure_torch_resources(self.cpu_threads, self.cuda_memory_fraction)
        import torch
        from sentence_transformers import CrossEncoder

        if torch.cuda.is_available():
            try:
                dtype = resolve_torch_precision(self.precision_policy, "cuda")
                require_cuda_bf16("cuda", dtype)
                model = CrossEncoder(self.model_name, device="cuda", **model_dtype_kwargs(CrossEncoder, dtype))
            except Exception:
                self._device_fallback = "reranker_cuda_init_failed"
            else:
                self.device = "cuda"
                self.effective_dtype = dtype
                self._model = model
                return
        else:
            self._device_fallback = "reranker_cuda_unavailable"
        dtype = resolve_torch_precision(self.precision_policy, "cpu")
        model = CrossEncoder(self.model_name, device="cpu", **model_dtype_kwargs(CrossEncoder, dtype))
        self.device = "cpu"
        self.effective_dtype = dtype
        self._model = model
        self._last_fallback = self._device_fallback

    async def rerank(self, query: str, candidates: list[SearchResult]) -> list[SearchResult]:
        if not candidates:
            return []
        async with self._lock:
            try:
                scores = await run_blocking(self._score, query, candidates)
            except RerankError:
                raise
            except Exception:
                self._last_fallback = "reranker_inference_failed"
                raise RerankError(self._last_fallback) from None
            try:
                if len(scores) != len(candidates):
                    raise ValueError
                scores = [float(score) for score in scores]
                if any(not math.isfinite(score) for score in scores):
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                self._last_fallback = "reranker_invalid_scores"
                raise RerankError(self._last_fallback) from None
            ranked = [candidate.model_copy(update={"score": score}) for candidate, score in zip(candidates, scores)]
            self._last_fallback = self._device_fallback
            return sorted(ranked, key=lambda candidate: candidate.score, reverse=True)

    def _score(self, query: str, candidates: list[SearchResult]):
        with _MODEL_INFERENCE_LOCK:
            self.warmup()
            documents = [usable_embedding_text(getattr(candidate, "embedding_text", None)) for candidate in candidates]
            if None in documents:
                documents = [candidate.document for candidate in candidates]
            scores = self._model.predict(
                [(query, document) for document in documents],
                batch_size=self.batch_size,
                convert_to_tensor=True,
            )
            try:
                return scores.detach().float().cpu().numpy()
            except Exception:
                self._last_fallback = "reranker_invalid_scores"
                raise RerankError(self._last_fallback) from None
