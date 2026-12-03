"""Cross-encoder reranking stage for hybrid retrieval (PIX-4701).

Optional final stage that re-scores the fused candidate set against the
query with a local cross-encoder (fastembed's rerank API, default
``BAAI/bge-reranker-base``). Like the embedder providers, reranking is
local-only: model weights are fetched once by fastembed and inference
runs in-process, so enabling it does not break the no-egress guarantee.

Off by default. ``FORESIGHT_RERANK_ENABLED`` turns the stage on;
``FORESIGHT_RERANK_PROVIDER`` selects the implementation (currently
``fastembed``). When the flag is off — or on but the dependency is
missing — the stage is a strict no-op: retrieval results and ordering
are identical to an un-reranked run.
"""

from __future__ import annotations

import importlib.util
import logging
import math
import os
import threading
from typing import Protocol

logger = logging.getLogger("foresight_reranker")

DEFAULT_RERANKER_MODEL = "BAAI/bge-reranker-base"
DEFAULT_RERANKER_PROVIDER = "fastembed"
VALID_RERANK_PROVIDERS: frozenset[str] = frozenset({DEFAULT_RERANKER_PROVIDER})

# A raw cross-encoder score is unbounded; folding it directly into the
# fused ranking score would let one signal dominate. Bounded multiplier
# band instead: sigmoid(score) in (0, 1) shifted into (0.5, 1.5), so a
# highly relevant document gets up to a 1.5x boost and an irrelevant one
# at least a 0.5x penalty — enough to reorder, never to erase.
MULTIPLIER_FLOOR = 0.5
MULTIPLIER_CEIL = MULTIPLIER_FLOOR + 1.0


class Reranker(Protocol):
    """Protocol for reranking providers."""

    provider_name: str
    model: str

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        """Return one relevance score per document, in document order."""
        ...


def rerank_enabled() -> bool:
    """True when ``FORESIGHT_RERANK_ENABLED`` opts the stage in.

    Read at call time so tests and deployments can toggle it without a
    process restart. Off by default.
    """
    return os.environ.get("FORESIGHT_RERANK_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def _fastembed_rerank_available() -> bool:
    return importlib.util.find_spec("fastembed") is not None


class FastEmbedReranker:
    """Local ONNX cross-encoder reranker via the optional fastembed package."""

    provider_name = DEFAULT_RERANKER_PROVIDER

    def __init__(self, model: str = DEFAULT_RERANKER_MODEL) -> None:
        # fastembed exposes the cross-encoder as TextCrossEncoder (the name
        # `CrossEncoder` never existed in the >=0.9 API this extra pins).
        text_cross_encoder_cls = importlib.import_module("fastembed.rerank.cross_encoder").TextCrossEncoder

        self.model = model
        self._encoder = text_cross_encoder_cls(model_name=model)

    def rerank(self, query: str, documents: list[str]) -> list[float]:
        if not documents:
            return []
        # fastembed yields one score per document, in document order, so
        # callers can zip the scores straight back onto their documents.
        return [float(score) for score in self._encoder.rerank(query, documents)]


_RERANKER_CACHE: dict[str, Reranker] = {}
_RERANKER_CACHE_LOCK = threading.Lock()


def get_reranker(provider: str | None = None) -> Reranker | None:
    """Return a cached reranker, or ``None`` when disabled/unavailable.

    Never raises: an enabled-but-unavailable reranker degrades to a
    logged no-op so retrieval keeps working unchanged.
    """
    if not rerank_enabled():
        return None
    name = (provider or os.environ.get("FORESIGHT_RERANK_PROVIDER", "") or DEFAULT_RERANKER_PROVIDER).strip().lower()
    if name not in VALID_RERANK_PROVIDERS:
        logger.warning(
            "unknown rerank provider %r; valid: %s — reranking disabled", name, sorted(VALID_RERANK_PROVIDERS)
        )
        return None
    if not _fastembed_rerank_available():
        logger.warning(
            "FORESIGHT_RERANK_ENABLED set but the optional %s dependency is not installed — reranking disabled", name
        )
        return None
    with _RERANKER_CACHE_LOCK:
        cached = _RERANKER_CACHE.get(name)
        if cached is None:
            try:
                cached = FastEmbedReranker()
            except Exception as exc:  # model download/load failures must not break search
                logger.warning("reranker init failed for %s: %s — reranking disabled", name, exc)
                return None
            _RERANKER_CACHE[name] = cached
        return cached


def rerank_active() -> bool:
    """True only when the stage is enabled AND a reranker is available."""
    return rerank_enabled() and get_reranker() is not None


def rerank_scores(query: str, documents: list[str]) -> list[float] | None:
    """Score ``documents`` against ``query`` with the active reranker.

    Returns one sigmoid-normalized relevance probability in ``[0, 1]`` per
    document — cross-encoder logits are unbounded and often negative, so
    callers that threshold (the consolidation gates) compare against a
    probability scale, not raw logits. Returns ``None`` when the stage is
    disabled, unavailable, or scoring fails — callers treat ``None`` as
    "no gate" and keep everything, so a missing reranker never silently
    drops content. Never raises.
    """
    reranker = get_reranker()
    if reranker is None or not documents:
        return None
    try:
        return [_sigmoid(float(score)) for score in reranker.rerank(query, documents)]
    except Exception as exc:
        logger.warning("rerank gate scoring failed: %s — gate skipped", exc)
        return None


def gate_min_score() -> float:
    """Minimum normalized relevance for a gated candidate to survive.

    ``FORESIGHT_RERANK_GATE_MIN_SCORE`` (default ``0.0``) is shared by the
    consolidation gates in ``observations`` and ``reflection_engine``. The
    threshold compares against the sigmoid-normalized scores returned by
    ``rerank_scores``, so valid values live on the ``[0, 1]`` probability
    scale — ``0.0`` keeps everything scoring above a coin flip, ``0.5``
    requires clear relevance. A non-numeric value falls back to the
    default.
    """
    raw = os.environ.get("FORESIGHT_RERANK_GATE_MIN_SCORE", "").strip()
    if not raw:
        return 0.0
    try:
        return float(raw)
    except ValueError:
        logger.warning("invalid FORESIGHT_RERANK_GATE_MIN_SCORE=%r — using 0.0", raw)
        return 0.0


def score_to_multiplier(score: float) -> float:
    """Map a raw relevance score to a bounded post-fusion multiplier in (0.5, 1.5)."""
    return MULTIPLIER_FLOOR + _sigmoid(score)


def _sigmoid(x: float) -> float:
    if x >= 0:
        return 1.0 / (1.0 + math.exp(-x))
    exp_x = math.exp(x)
    return exp_x / (1.0 + exp_x)
