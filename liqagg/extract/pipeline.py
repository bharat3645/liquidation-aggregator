"""Extraction pipeline (Section 7).

Chooses the engine (Ollama if available/configured, else rule-based), runs the
optional two-pass validation, normalizes every record to the Section 7.1 schema,
attaches a relevance score, and reports the confidence-based route.
"""
from __future__ import annotations

from typing import Optional

from ..config import get_config
from ..logging_setup import get_logger
from ..models import ASSET_CATEGORIES, AUCTION_TYPES, CONDITIONS
from ..util import parse_amount_inr, parse_date
from .relevance import score_relevance
from .rules import extract_rule_based

log = get_logger("extract.pipeline")


def _num(v) -> Optional[float]:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    return parse_amount_inr(v)


def coerce_record(rec: dict) -> dict:
    loc = rec.get("location") or {}
    if isinstance(loc, dict):
        location_raw = loc.get("raw_text") or rec.get("location_raw", "") or ""
        city = loc.get("city") or rec.get("city")
        state = loc.get("state") or rec.get("state")
    else:
        location_raw, city, state = str(loc), rec.get("city"), rec.get("state")

    category = rec.get("asset_category", "other")
    if category not in ASSET_CATEGORIES:
        category = "other"
    condition = rec.get("condition", "unknown")
    if condition not in CONDITIONS:
        condition = "unknown"
    auction_type = rec.get("auction_type", "online")
    if auction_type not in AUCTION_TYPES:
        auction_type = "online"

    items = rec.get("specific_items") or []
    if isinstance(items, str):
        items = [items]
    items = [str(x) for x in items][:25]

    try:
        conf = float(rec.get("extraction_confidence", 0.0))
    except (TypeError, ValueError):
        conf = 0.0
    conf = max(0.0, min(1.0, conf))

    flags = rec.get("flags") or []
    if isinstance(flags, str):
        flags = [flags]

    contacts = []
    for c in (rec.get("contacts") or [])[:6]:
        if isinstance(c, str):
            c = {"name": c}
        if not isinstance(c, dict):
            continue
        norm_c = {k: (str(c[k]).strip()[:200] if c.get(k) else None)
                  for k in ("name", "designation", "phone", "email", "address")}
        if any(norm_c.values()):
            contacts.append(norm_c)

    return {
        "title": (rec.get("title") or "").strip()[:300] or "Auction notice",
        "asset_category": category,
        "specific_items": items,
        "quantity_description": (rec.get("quantity_description") or "")[:300],
        "condition": condition,
        "reserve_price_inr": _num(rec.get("reserve_price_inr")),
        "emd_amount_inr": _num(rec.get("emd_amount_inr")),
        "emd_deadline": parse_date(rec.get("emd_deadline")),
        "auction_date": parse_date(rec.get("auction_date")),
        "auction_type": auction_type,
        "location_raw": location_raw or "",
        "city": city,
        "state": state,
        "seller_entity": (rec.get("seller_entity") or "").strip()[:200],
        "contact_info": rec.get("contact_info"),
        "contacts": contacts,
        "extraction_confidence": conf,
        "flags": list(dict.fromkeys(str(f) for f in flags)),
    }


def route_for_confidence(conf: float, cfg=None) -> str:
    """Map extraction confidence to a listing status (Section 7.3)."""
    cfg = cfg or get_config()
    auto = float(cfg.get("extraction.auto_approve_threshold", 0.85))
    low = float(cfg.get("extraction.review_low", 0.5))
    if conf >= auto:
        return "approved"
    if conf >= low:
        return "needs_review"
    return "shelved"


def extract_listings(ocr_text: str, context: Optional[dict] = None, cfg=None) -> list[dict]:
    cfg = cfg or get_config()
    context = context or {}
    engine = cfg.get("engines.llm.engine", "auto")

    records: list[dict] = []
    used = "rules"
    if engine in ("ollama", "auto"):
        try:
            from .llm import get_llm
            client = get_llm()
            if engine == "ollama" or client.available():
                records = client.extract(ocr_text, context)
                used = "ollama"
                if records and cfg.get("engines.llm.two_pass", True):
                    try:
                        records = client.validate(ocr_text, records)
                    except Exception as e:
                        log.warning("validation pass failed, keeping pass-1: %s", e)
        except Exception as e:
            log.warning("LLM extraction failed (%s); falling back to rules", e)
            records = []

    if not records:
        records = extract_rule_based(ocr_text, context)
        used = "rules"

    out = []
    for rec in records:
        norm = coerce_record(rec)
        rel_score, rel_reason = score_relevance(norm, cfg)
        norm["relevance_score"] = rel_score
        norm["relevance_reasoning"] = rel_reason
        norm["_route"] = route_for_confidence(norm["extraction_confidence"], cfg)
        norm["_engine"] = used
        out.append(norm)
    log.info("extracted %d record(s) via %s", len(out), used)
    return out
