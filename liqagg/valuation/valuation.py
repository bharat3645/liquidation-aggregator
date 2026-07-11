"""Valuation / arbitrage engine (Section 10) — the "find the gem" logic.

Fuzzy-matches a listing's items against the reference-price catalog, estimates
market value, and computes ``estimated_margin = (market_value - reserve)/market_value``.
The dashboard's default ranking blends relevance + margin + extraction_confidence
so a huge margin on a shaky extraction doesn't float to the top.
"""
from __future__ import annotations

import re
from typing import Optional

from ..logging_setup import get_logger
from ..models import Listing, ReferencePrice

log = get_logger("valuation")

try:
    from rapidfuzz import fuzz

    def _ratio(a: str, b: str) -> float:
        return fuzz.token_set_ratio(a, b) / 100.0
except Exception:
    from difflib import SequenceMatcher

    def _ratio(a: str, b: str) -> float:
        return SequenceMatcher(None, a, b).ratio()

MATCH_THRESHOLD = 0.55

# Reference prices reflect used-but-working resale. Condemned / e-waste lots
# recover only a fraction (board/metal recovery), and are recycler-only — so a
# "condemned 50 CPUs" lot must not be valued like 50 working desktops.
CONDITION_FACTOR = {
    "new": 1.1,
    "used_working": 1.0,
    "unknown": 1.0,
    "used_non_working": 0.25,
    "scrap": 0.08,
}


def _parse_count(text: str) -> Optional[int]:
    # Explicit quantity only — avoids reading model years ("2018 model") as counts.
    m = re.search(r"(\d{1,5})\s*(?:nos\.?|units?|pcs\.?|pieces?|sets?|qty|no\.)\b", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    m = re.search(r"\b(\d{1,4})\s*x\b", text, re.IGNORECASE)      # "40 x ..."
    if m:
        return int(m.group(1))
    m = re.search(r"lot of\s*(\d{1,5})", text, re.IGNORECASE)
    if m:
        return int(m.group(1))
    # Trailing count in list rows like "Laptops 19" / "CPUs 50" (skip 4-digit years).
    m = re.search(r"(\d{1,4})\s*$", text.strip())
    if m:
        v = int(m.group(1))
        if not (1900 <= v <= 2099):
            return v
    return None


def _parse_weight_kg(text: str) -> Optional[float]:
    m = re.search(r"(\d[\d,]*\.?\d*)\s*(kg|kgs|kilogram)", text, re.IGNORECASE)
    if m:
        return float(m.group(1).replace(",", ""))
    m = re.search(r"(\d[\d,]*\.?\d*)\s*(mt|tonne|tonnes|ton|tons)", text, re.IGNORECASE)
    if m:
        return float(m.group(1).replace(",", "")) * 1000.0
    return None


def _parse_weight_g(text: str) -> Optional[float]:
    m = re.search(r"(\d[\d,]*\.?\d*)\s*(g|gm|gms|gram|grams)\b", text, re.IGNORECASE)
    if m:
        return float(m.group(1).replace(",", ""))
    kg = _parse_weight_kg(text)
    return kg * 1000.0 if kg else None


def _sing(tok: str) -> str:
    if len(tok) > 4 and tok.endswith(("ches", "shes", "xes", "sses")):
        return tok[:-2]                      # switches -> switch, boxes -> box
    return tok[:-1] if len(tok) > 3 and tok.endswith("s") else tok


def _token_scores(item: str, identifier: str) -> tuple[float, float]:
    """(precision, f1) token overlap between item text and reference identifier.

    Singularizes tokens so "Laptops"/"CPUs"/"Monitors" match "laptop"/"cpu"/
    "monitor", and drops pure numbers from the item text (they are quantities,
    not identity: "Laptops 19"). Precision — the fraction of the identifier's
    tokens present in the item — recognises "gold" inside a long ornament
    description. F1 (harmonic mean with recall over the item's tokens) rescues
    terse notice rows like "Laptops 19" vs "business laptop", which precision
    alone scores at 0.5, just under the match threshold — the bug that left
    whole item lists unvalued."""
    ident_tokens = {_sing(t) for t in re.findall(r"[a-z0-9]+", identifier.lower())}
    if not ident_tokens:
        return 0.0, 0.0
    item_tokens = {_sing(t) for t in re.findall(r"[a-z0-9]+", item.lower()) if not t.isdigit()}
    inter = len(ident_tokens & item_tokens)
    if not inter or not item_tokens:
        return 0.0, 0.0
    p, r = inter / len(ident_tokens), inter / len(item_tokens)
    return p, 2 * p * r / (p + r)


def _best_match(item: str, category: str, refs: list[ReferencePrice]):
    # Match only within the listing's category — never fall back to the whole
    # catalog, which would let a stray token overlap value across categories.
    pool = [r for r in refs if r.item_category == category]
    if not pool:
        return None, 0.0
    best, best_key = None, (0.0, 0.0)
    for r in pool:
        p, f1 = _token_scores(item, r.item_identifier)
        # Primary score: max of fuzzy ratio (rapidfuzz or difflib fallback),
        # token precision, and token F1 — so long descriptions, terse rows and
        # noisy OCR all match. Secondary: F1 as tie-break, so the *closest*
        # reference wins when several hit 1.0 precision ("Printer Cartridges
        # 279" -> "printer cartridge", not the generic "printer").
        key = (max(_ratio(item.lower(), r.item_identifier.lower()), p, f1), f1)
        if key > best_key:
            best, best_key = r, key
    return (best, best_key[0]) if best_key[0] >= MATCH_THRESHOLD else (None, best_key[0])


def value_listing(listing: Listing, refs: list[ReferencePrice]) -> tuple[Optional[float], Optional[float]]:
    if not refs:
        return None, None
    items = listing.specific_items or ([listing.title] if listing.title else [])
    if not items:
        return None, None

    qty_text = listing.quantity_description or ""
    overall_count = _parse_count(qty_text)
    each_value = 0.0
    weight_values: list[float] = []   # keep separate; a lot's weight is counted ONCE
    matched = False

    for item in items:
        ref, _score = _best_match(item, listing.asset_category, refs)
        if not ref:
            continue
        ctx = f"{item} {qty_text}"
        if ref.unit == "each":
            qty = _parse_count(item) or (overall_count if len(items) == 1 else None) or 1
            each_value += ref.market_value_inr * qty
            matched = True
        elif ref.unit in ("per_kg", "per_gram"):
            w = _parse_weight_kg(ctx) if ref.unit == "per_kg" else _parse_weight_g(ctx)
            if w:
                weight_values.append(ref.market_value_inr * w)
                matched = True

    # Sum item counts, but take a single (largest) weight-based estimate so the
    # same tonnage mentioned on several lines isn't multiply counted.
    market_value = each_value + (max(weight_values) if weight_values else 0.0)
    # Discount for condition — condemned/e-waste lots recover a fraction of
    # working value. Scrap categories are exempt: their reference prices are
    # already per-kg material-recovery rates, so the haircut would double-count.
    if listing.asset_category not in ("scrap_metal", "e_waste"):
        market_value *= CONDITION_FACTOR.get(listing.condition, 1.0)
    if not matched or market_value <= 0:
        return None, None

    margin = None
    if listing.reserve_price_inr and listing.reserve_price_inr > 0:
        margin = round((market_value - listing.reserve_price_inr) / market_value, 4)
    return round(market_value, 2), margin


def value_and_store(repo, listing: Listing) -> tuple[Optional[float], Optional[float]]:
    refs = repo.all_reference_prices()
    mv, margin = value_listing(listing, refs)
    repo.update_valuation(listing.id, mv, margin)
    return mv, margin


def set_manual_valuation(repo, listing_id: str, market_value: float) -> None:
    """Manual override layer (Section 10): analyst annotates a known value."""
    l = repo.get_listing(listing_id)
    if not l:
        return
    margin = None
    if l.reserve_price_inr and market_value > 0:
        margin = round((market_value - l.reserve_price_inr) / market_value, 4)
    repo.update_valuation(listing_id, market_value, margin)
