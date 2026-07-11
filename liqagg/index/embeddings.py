"""Embeddings (Section 9).

Preferred backend: BGE-m3 (multilingual, local, free) via sentence-transformers
— it handles the regional-language listings without a separate translation step.
Fallback: a deterministic feature-hashing embedder (numpy only) so search works
with zero heavy dependencies. Both emit an L2-normalized vector of the configured
dimension, so the stored index is compatible either way at small scale.
"""
from __future__ import annotations

import hashlib
import re
from typing import Optional

import numpy as np

from ..config import get_config
from ..logging_setup import get_logger
from ..models import Listing

log = get_logger("index.embeddings")

_TOKEN = re.compile(r"[a-z0-9]+")


class HashingEmbedder:
    """Deterministic, dependency-free embedder via signed feature hashing."""

    def __init__(self, dim: int = 1024):
        self.dim = dim

    def _tokens(self, text: str) -> list[str]:
        text = text.lower()
        words = _TOKEN.findall(text)
        grams = []
        for w in words:
            grams.append(w)
            if len(w) > 4:
                grams.extend(w[i:i + 3] for i in range(len(w) - 2))
        return grams

    def embed(self, texts: list[str]) -> np.ndarray:
        out = np.zeros((len(texts), self.dim), dtype=np.float32)
        for i, text in enumerate(texts):
            for tok in self._tokens(text or ""):
                h = int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16)
                idx = h % self.dim
                sign = 1.0 if (h >> 20) & 1 else -1.0
                out[i, idx] += sign
            norm = np.linalg.norm(out[i])
            if norm > 0:
                out[i] /= norm
        return out


class STEmbedder:
    """sentence-transformers BGE-m3 wrapper."""

    def __init__(self, model_name: str, dim: int):
        from sentence_transformers import SentenceTransformer  # type: ignore
        self.model = SentenceTransformer(model_name)
        self.dim = dim

    def embed(self, texts: list[str]) -> np.ndarray:
        vecs = self.model.encode(texts, normalize_embeddings=True, convert_to_numpy=True)
        return vecs.astype(np.float32)


_EMBEDDER = None


def get_embedder():
    global _EMBEDDER
    if _EMBEDDER is not None:
        return _EMBEDDER
    cfg = get_config()
    engine = cfg.get("engines.embeddings.engine", "auto")
    dim = int(cfg.get("engines.embeddings.dim", 1024))
    model = cfg.get("engines.embeddings.model", "BAAI/bge-m3")
    if engine in ("bge-m3", "auto"):
        try:
            _EMBEDDER = STEmbedder(model, dim)
            log.info("using BGE-m3 embedder (%s)", model)
            return _EMBEDDER
        except Exception as e:
            if engine == "bge-m3":
                log.warning("BGE-m3 requested but unavailable (%s); using hashing embedder", e)
            else:
                log.info("sentence-transformers unavailable; using hashing embedder")
    _EMBEDDER = HashingEmbedder(dim)
    return _EMBEDDER


def listing_embed_text(listing: Listing) -> str:
    return " \n ".join(filter(None, [
        listing.title,
        " ".join(listing.specific_items),
        listing.asset_category.replace("_", " "),
        listing.quantity_description,
        listing.location_raw,
        listing.seller_entity,
    ]))


def embed_listing(listing: Listing) -> np.ndarray:
    return get_embedder().embed([listing_embed_text(listing)])[0]
