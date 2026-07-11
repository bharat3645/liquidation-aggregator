"""Relevance scoring (Section 7.4).

A cheap, deterministic scorer that is *independent of extraction confidence*:
it answers "is this the kind of asset I care about?" (computational hardware,
precious metals, high-value industrial gear). This is what drives alerting.
Swap in a fine-tuned classifier later once the review queue has labelled data.
"""
from __future__ import annotations

from ..config import get_config
from ..util import normalize_text

# Base desirability by category (your stated interests weigh these).
_CATEGORY_WEIGHT = {
    "it_hardware": 0.60,
    "precious_metal": 0.68,
    "industrial_machinery": 0.55,
    "e_waste": 0.42,
    "vehicle": 0.35,
    "scrap_metal": 0.32,
    "real_estate": 0.20,
    "other": 0.15,
}


def score_relevance(rec: dict, cfg=None) -> tuple[float, str]:
    cfg = cfg or get_config()
    interests = [normalize_text(i) for i in cfg.get("extraction.interests", [])]
    category = rec.get("asset_category", "other")
    base = _CATEGORY_WEIGHT.get(category, 0.15)

    hay = normalize_text(
        " ".join([rec.get("title", ""), " ".join(rec.get("specific_items", [])),
                  rec.get("quantity_description", "")])
    )
    matched = sorted({i for i in interests if i and i in hay})
    score = min(1.0, base + 0.12 * len(matched))

    # High reserve value nudges relevance up (bigger opportunities).
    reserve = rec.get("reserve_price_inr")
    if isinstance(reserve, (int, float)) and reserve >= 1_000_000:
        score = min(1.0, score + 0.05)

    reasoning = f"category '{category}' (base {base:.2f})"
    if matched:
        reasoning += f"; matched interests: {', '.join(matched)}"
    else:
        reasoning += "; no direct interest keywords"
    return round(score, 3), reasoning
