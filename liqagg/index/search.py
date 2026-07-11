"""Hybrid search (Section 9).

Combines vector similarity (in-process cosine over stored embeddings —
pgvector-equivalent at single-machine scale), SQLite FTS5 full-text matching,
and structured filters. Pure vector search under-performs for precise filtering;
the blend is what works in practice.
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from ..logging_setup import get_logger
from ..models import Listing
from .embeddings import get_embedder

log = get_logger("index.search")

W_VECTOR = 0.7
W_FULLTEXT = 0.3


def _cosine_all(query_vec: np.ndarray, rows: list[tuple[str, np.ndarray]]) -> dict[str, float]:
    # Guard against mixed embedding dimensions (e.g. DB populated with one backend,
    # queried with another) — only compare vectors of the query's dimension.
    rows = [r for r in rows if r[1].shape == query_vec.shape]
    if not rows:
        return {}
    ids = [r[0] for r in rows]
    mat = np.vstack([r[1] for r in rows]).astype(np.float32)
    qn = query_vec / (np.linalg.norm(query_vec) or 1.0)
    norms = np.linalg.norm(mat, axis=1)
    norms[norms == 0] = 1.0
    sims = (mat @ qn) / norms
    return {i: float(s) for i, s in zip(ids, sims)}


def hybrid_search(repo, query: str, *, limit: int = 50, filters: Optional[dict] = None) -> list[dict]:
    filters = filters or {}
    query = (query or "").strip()

    scores: dict[str, float] = {}
    if query:
        qvec = get_embedder().embed([query])[0]
        sims = _cosine_all(qvec, repo.iter_embeddings())
        for lid, s in sims.items():
            scores[lid] = scores.get(lid, 0.0) + W_VECTOR * max(0.0, s)
        for lid in repo.search_fts(query):
            scores[lid] = scores.get(lid, 0.0) + W_FULLTEXT
    else:
        # No text query: fall back to ranked structured listing.
        listings = repo.list_listings(order_by="rank", limit=limit, **_filter_kwargs(filters))
        return [{"listing": l, "score": l.ranking_score()} for l in listings]

    if not scores:
        return []

    ranked_ids = sorted(scores, key=scores.get, reverse=True)[: limit * 3]
    listings = {l.id: l for l in repo.list_listings(ids=ranked_ids, limit=len(ranked_ids))}

    results = []
    for lid in ranked_ids:
        l = listings.get(lid)
        if not l or not _passes(l, filters):
            continue
        results.append({"listing": l, "score": round(scores[lid], 4)})
        if len(results) >= limit:
            break
    return results


def _filter_kwargs(filters: dict) -> dict:
    keys = ("status", "source_id", "category", "state", "min_margin", "min_relevance", "max_reserve")
    return {k: filters[k] for k in keys if filters.get(k) is not None}


def _passes(l: Listing, filters: dict) -> bool:
    if filters.get("category") and l.asset_category != filters["category"]:
        return False
    if filters.get("state") and (l.state or "") != filters["state"]:
        return False
    if filters.get("source_id") and l.source_id != filters["source_id"]:
        return False
    if filters.get("status") and l.status != filters["status"]:
        return False
    if filters.get("min_margin") is not None:
        m = l.estimated_margin if l.estimated_margin is not None else -1.0
        if m < filters["min_margin"]:
            return False
    if filters.get("min_relevance") is not None and (l.relevance_score or 0) < filters["min_relevance"]:
        return False
    if filters.get("max_reserve") is not None:
        r = l.reserve_price_inr if l.reserve_price_inr is not None else 1e18
        if r > filters["max_reserve"]:
            return False
    return True
