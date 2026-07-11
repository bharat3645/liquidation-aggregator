"""Deduplication & entity resolution (Section 8), cheapest layer first.

  1. exact match          -> handled by the unique (source_id, external_id) index
  2. cross-source hash     -> normalized (seller + assets + date) content hash
  3. semantic dedup        -> embedding cosine + date/location proximity (flagged
                              for human confirm, never silently merged)
  4. seller entity resolution -> fuzzy-match names into a canonical sellers table
"""
from __future__ import annotations

from typing import Optional

import numpy as np

from ..logging_setup import get_logger
from ..models import Listing
from ..util import days_until, normalize_entity

log = get_logger("dedup")

try:
    from rapidfuzz import fuzz  # type: ignore

    def _ratio(a: str, b: str) -> float:
        return fuzz.token_sort_ratio(a, b) / 100.0
except Exception:  # difflib fallback
    from difflib import SequenceMatcher

    def _ratio(a: str, b: str) -> float:
        return SequenceMatcher(None, a, b).ratio()


SELLER_MATCH_THRESHOLD = 0.88
SEMANTIC_THRESHOLD = 0.86
DATE_PROXIMITY_DAYS = 21


def _entity_type_hint(name: str) -> str:
    n = name.lower()
    if "bank" in n or name.upper() in {"SBI", "PNB", "IDBI"}:
        return "bank"
    if any(k in n for k in ["nbfc", "finance", "financial"]):
        return "nbfc"
    if any(k in n for k in ["court", "tribunal"]):
        return "court"
    if any(k in n for k in ["ltd", "limited", "corporation", "nigam", "psu"]):
        return "psu"
    return "unknown"


def resolve_seller(repo, seller_entity: str) -> Optional[str]:
    """Return a canonical seller_id, creating/aliasing as needed (Section 8.4)."""
    name = (seller_entity or "").strip()
    if not name:
        return None
    key = normalize_entity(name)
    if not key:
        return None

    exact = repo.resolve_seller(name)
    if exact:
        return exact.id

    # Fuzzy match against existing canonical names, with a token-subset rule so
    # "State Bank of India" and "State Bank of India, XYZ Branch" resolve together.
    key_tokens = set(key.split())
    best_id, best_score = None, 0.0
    for s in repo.all_sellers():
        candidates = [normalize_entity(s.canonical_name)] + [normalize_entity(a) for a in s.aliases]
        local = 0.0
        for c in candidates:
            score = _ratio(key, c)
            ctoks = set(c.split())
            if len(key_tokens & ctoks) >= 2 and (key_tokens <= ctoks or ctoks <= key_tokens):
                score = max(score, 0.95)
            local = max(local, score)
        if local > best_score:
            best_id, best_score = s.id, local
    if best_id and best_score >= SELLER_MATCH_THRESHOLD:
        repo.add_seller_alias(best_id, name)
        return best_id

    created = repo.create_seller(name, _entity_type_hint(name), aliases=[name])
    return created.id


def hash_dedup(repo, listing: Listing) -> Optional[str]:
    """Cross-source mirror detection. Returns the id of an existing listing that
    this one mirrors, else None."""
    if not listing.content_hash:
        return None
    other = repo.find_listing_by_hash(listing.content_hash)
    if other and other.id != listing.id:
        repo.add_duplicate(listing.id, other.id, 1.0)
        log.info("hash duplicate: %s mirrors %s", listing.id, other.id)
        return other.id
    return None


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    na, nb = np.linalg.norm(a), np.linalg.norm(b)
    if na == 0 or nb == 0:
        return 0.0
    return float(np.dot(a, b) / (na * nb))


def semantic_dedup(repo, listing: Listing, embedding: Optional[np.ndarray]) -> list[str]:
    """Flag probable duplicates by embedding proximity + date/location closeness.
    These are surfaced for human confirmation, not auto-merged (Section 8.3)."""
    if embedding is None:
        return []
    base_ext = (listing.external_id or "").split("#")[0]
    flagged = []
    for other_id, vec in repo.iter_embeddings():
        if other_id == listing.id:
            continue
        if vec.shape != embedding.shape:
            continue
        sim = _cosine(embedding, vec)
        if sim < SEMANTIC_THRESHOLD:
            continue
        other = repo.get_listing(other_id)
        if not other:
            continue
        # Don't flag sibling sub-lots of the SAME multi-lot document as dups.
        if other.source_id == listing.source_id and (other.external_id or "").split("#")[0] == base_ext:
            continue
        if _proximate(listing, other):
            repo.add_duplicate(listing.id, other_id, round(sim, 3))
            flagged.append(other_id)
    if flagged:
        log.info("semantic duplicate candidates for %s: %s", listing.id, flagged)
    return flagged


def _proximate(a: Listing, b: Listing) -> bool:
    # Same city, or auction dates within a window.
    if a.city and b.city and a.city.lower() == b.city.lower():
        return True
    da, db = a.auction_date, b.auction_date
    if da and db:
        ta, tb = days_until(da), days_until(db)
        if ta is not None and tb is not None and abs(ta - tb) <= DATE_PROXIMITY_DAYS:
            return True
    return False
