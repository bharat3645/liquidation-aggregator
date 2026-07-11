"""Deterministic rule-based extractor (LLM fallback).

Produces the same schema (Section 7.1) as the LLM path using regex + gazetteers.
It is intentionally conservative on ``extraction_confidence`` so uncertain
records flow to the human review queue rather than being auto-approved.
"""
from __future__ import annotations

import re
from typing import Optional

from ..util import parse_amount_inr, parse_date, truncate

CATEGORY_KEYWORDS = {
    "it_hardware": ["server", "laptop", "desktop", "computer", "cpu", "gpu", "rack",
                    "printer", "router", "switch", "hard disk", "workstation", "poweredge",
                    "monitor", "ups", "processor", "scanner", "keyboard", "mouse", "projector"],
    "precious_metal": ["gold", "silver", "platinum", "jewellery", "jewelry", "bullion", "ornament"],
    "industrial_machinery": ["machine", "lathe", "cnc", "generator", "dg set", "transformer",
                             "motor", "compressor", "boiler", "turbine", "plant", "crane", "pump"],
    "vehicle": ["car", "truck", "bus", "motorcycle", "scooter", "vehicle", "tractor",
                "tempo", "van", "bike", "lorry"],
    "real_estate": ["flat", "plot", "land", "building", "apartment", "property", "house",
                    "shop", "godown", "warehouse", "residential", "commercial premises"],
    "scrap_metal": ["ms scrap", "iron scrap", "metal scrap", "ferrous", "steel scrap",
                    "aluminium scrap", "copper scrap", "brass scrap"],
    "e_waste": ["e-waste", "e waste", "electronic waste", "e-scrap"],
}

# Small gazetteers (extend freely).
STATES = [
    "Maharashtra", "Tamil Nadu", "Karnataka", "Gujarat", "Rajasthan", "Uttar Pradesh",
    "West Bengal", "Delhi", "Punjab", "Haryana", "Kerala", "Telangana", "Andhra Pradesh",
    "Madhya Pradesh", "Bihar", "Odisha", "Assam", "Jharkhand", "Chhattisgarh", "Goa",
]
CITIES = [
    "Mumbai", "Pune", "Nagpur", "Nashik", "Chennai", "Coimbatore", "Bengaluru", "Bangalore",
    "Mysuru", "Ahmedabad", "Surat", "Vadodara", "Jaipur", "Lucknow", "Kanpur", "Kolkata",
    "New Delhi", "Delhi", "Ludhiana", "Gurugram", "Hyderabad", "Visakhapatnam", "Indore",
    "Bhopal", "Patna", "Bhubaneswar", "Guwahati", "Ranchi", "Raipur",
    "Thiruvananthapuram", "Kochi", "Kozhikode", "Thrissur", "Kayamkulam", "Alappuzha",
    # NCR ("Greater Noida" before "Noida" so the more specific name wins)
    "Greater Noida", "Noida", "Gurgaon", "Ghaziabad", "Faridabad", "Bhilai",
]
BANKS = [
    "State Bank of India", "SBI", "Punjab National Bank", "PNB", "Bank of Baroda",
    "Canara Bank", "Union Bank of India", "Indian Bank", "Central Bank of India",
    "IDBI Bank", "HDFC Bank", "ICICI Bank", "Axis Bank", "Bajaj Finance", "Bank of India",
]
PSUS = ["ONGC", "NTPC", "Coal India", "SAIL", "BHEL", "BEL", "HAL", "BEML", "MSTC"]

_PHONE = re.compile(r"(?:\+?91[\-\s]?)?[6-9]\d{9}")
_LANDLINE = re.compile(r"\b0\d{2,4}[-\s]\d{6,8}\b")
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_LOT_SPLIT = re.compile(r"(?im)^\s*(?:lot\s*(?:no\.?|#)?\s*[:\-]?\s*\d+)")
_PIN = re.compile(r"\b[1-9]\d{5}\b")

# ---- contact / nodal person extraction --------------------------------------
_HONORIFIC = r"(?:Shri|Smt\.?|Sri|Kum\.?|Mr\.?|Mrs\.?|Ms\.?|Dr\.?|Er\.?|Prof\.?)"
_NAME_RE = re.compile(_HONORIFIC + r"\s+[A-Z][A-Za-z.]*(?:\s+[A-Z][A-Za-z.]*){0,3}")
_CONTACT_HINT = re.compile(
    r"(?i)\b(?:contact(?:\s+person)?|authori[sz]ed\s+officer|nodal\s+officer|"
    r"enquir(?:y|ies)|for\s+(?:further\s+)?(?:details|information|queries))\s*[:\-]?")
_DESIG_RE = re.compile(
    r"(?i)\b(?:officer|manager|engineer|secretary|registrar|commissioner|director|"
    r"superintendent|accountant|administrator|tehsildar|in-?charge|nazir|"
    r"aao|ddo|dgm|agm|cgm|amc|sdo)\b")
_ADDR_HINT = re.compile(r"(?i)^(?:office of|o/o|address|venue|at)\b")


def _office_address(text: str) -> Optional[str]:
    """First plausible office-address line: an address marker or an Indian PIN
    code on a line that isn't itself the phone/contact row."""
    for line in text.splitlines():
        ll = line.strip().rstrip(".")
        if not (10 < len(ll) < 170):
            continue
        ll_clean = re.sub(r"(?i)^(?:address|location|venue)\s*[:\-]\s*", "", ll)
        if _PIN.search(ll) and not _PHONE.search(ll):
            return ll_clean
        if _ADDR_HINT.match(ll) and ("," in ll) and not _PHONE.search(ll):
            return ll_clean
    return None


def _contact_from_line(line: str) -> Optional[dict]:
    seg = _CONTACT_HINT.sub("", line, count=1).strip(" :-—\t")
    name_m = _NAME_RE.search(seg)
    phones = _PHONE.findall(seg) + _LANDLINE.findall(seg)
    email_m = _EMAIL.search(seg)
    if not (name_m or phones or email_m):
        return None

    designation = None
    if name_m:
        after = seg[name_m.end():]
        # "…, Senior Audit Officer (IT Cell), 98…" — first comma-chunk after the
        # name that names a role; else a short parenthetical: "Naik (AAO) 94…".
        for chunk in re.split(r"[,;·|]", after):
            chunk = chunk.strip(" .:-")
            if chunk and _DESIG_RE.search(chunk) and not _PHONE.search(chunk) and len(chunk) < 70:
                designation = chunk
                break
        if not designation:
            pm = re.match(r"\s*\(([^)]{2,50})\)", after)
            if pm:
                designation = pm.group(1).strip()

    return {
        "name": name_m.group(0).strip() if name_m else None,
        "designation": designation,
        "phone": " / ".join(dict.fromkeys(phones))[:80] or None,
        "email": email_m.group(0) if email_m else None,
        "address": None,
    }


def _contacts(text: str) -> list[dict]:
    """Resource/nodal persons named in the notice, so the user can call them.

    Returns [{name, designation, phone, email, address}, …] (missing bits are
    None — nothing is fabricated). The first office-address line found in the
    notice is attached to contacts that lack their own."""
    out, seen = [], set()
    for line in text.splitlines():
        ll = line.strip()
        if not (8 <= len(ll) <= 300):
            continue
        if not (_CONTACT_HINT.search(ll) or _NAME_RE.search(ll)):
            continue
        c = _contact_from_line(ll)
        if not c:
            continue
        key = (c["name"] or "", c["phone"] or "", c["email"] or "")
        if key in seen or not any(key):
            continue
        seen.add(key)
        out.append(c)
        if len(out) >= 4:
            break
    addr = _office_address(text)
    if addr:
        for c in out:
            if not c["address"]:
                c["address"] = addr
    return out


def _kw_re(k: str) -> str:
    # Word-boundary match that also accepts a plural suffix ("cpu"->"CPUs",
    # "laptop"->"Laptops", "switch"->"switches") without matching substrings
    # ("gpu" still does NOT match "Nagpur").
    return r"\b" + re.escape(k) + r"(?:e?s)?\b"


def _kw_hits(text: str, keywords: list[str]) -> int:
    t = text.lower()
    return sum(len(re.findall(_kw_re(k), t)) for k in keywords)


def _kw_present(text: str, keywords: list[str]) -> bool:
    t = text.lower()
    return any(re.search(_kw_re(k), t) for k in keywords)


def _classify_category(text: str) -> str:
    scores = {cat: _kw_hits(text, kws) for cat, kws in CATEGORY_KEYWORDS.items()}
    best = max(scores, key=lambda c: scores[c]) if any(scores.values()) else "other"
    if scores.get(best, 0) == 0:
        return "other"
    # A disposal/e-waste notice whose *items* are computers is it_hardware-as-scrap,
    # not bulk e-waste-by-weight. Let the concrete asset type win over the
    # process words ("e-waste", "scrap") when itemised assets are clearly present.
    if best in ("e_waste", "scrap_metal"):
        asset_cats = ["it_hardware", "precious_metal", "industrial_machinery", "vehicle"]
        alt = max(asset_cats, key=lambda c: scores[c])
        if scores[alt] >= 2:
            best = alt
    return best


def _condition(text: str) -> str:
    t = text.lower()
    if any(k in t for k in ["scrap", "condemned", "unserviceable", "beyond repair"]):
        return "scrap"
    if any(k in t for k in ["brand new", "unused", "new condition"]):
        return "new"
    if any(k in t for k in ["used", "second hand", "old", "surplus", "pre-owned"]):
        return "used_working"
    return "unknown"


def _amount_near(text: str, keywords: list[str], window: int = 80) -> Optional[float]:
    t = text
    for kw in keywords:
        for m in re.finditer(re.escape(kw), t, flags=re.IGNORECASE):
            seg = t[m.end(): m.end() + window]
            amt = parse_amount_inr(seg)
            if amt:
                return amt
    return None


def _date_near(text: str, keywords: list[str], window: int = 60) -> Optional[str]:
    for kw in keywords:
        for m in re.finditer(re.escape(kw), text, flags=re.IGNORECASE):
            seg = text[m.end(): m.end() + window]
            dm = re.search(r"\d{1,2}[\-/.]\d{1,2}[\-/.]\d{2,4}|\d{1,2}\s+\w+\s+\d{4}", seg)
            if dm:
                d = parse_date(dm.group(0))
                if d:
                    return d
    return None


def _find_location(text: str) -> tuple[str, Optional[str], Optional[str]]:
    # Case-insensitive: portals shout ("DELHI", "CHANDINI CHOWK") — return the
    # canonical casing from the reference lists so grouping stays stable.
    city = next((c for c in CITIES if re.search(r"\b" + re.escape(c) + r"\b", text, re.IGNORECASE)), None)
    state = next((s for s in STATES if re.search(r"\b" + re.escape(s) + r"\b", text, re.IGNORECASE)), None)
    raw = ", ".join(x for x in [city, state] if x)
    return raw, city, state


def _find_seller(text: str) -> str:
    for name in BANKS + PSUS:
        if re.search(r"\b" + re.escape(name) + r"\b", text):
            return name
    m = re.search(r"([A-Z][A-Za-z&.\s]{3,60}(?:Bank|Limited|Ltd\.?|Corporation|Authority|Nigam))", text)
    return m.group(1).strip() if m else ""


def _specific_items(text: str, category: str, max_items: int = 12) -> list[str]:
    items, seen = [], set()
    kws = CATEGORY_KEYWORDS.get(category, [])

    def add(frag: str) -> None:
        frag = frag.strip(" \t.;,–—-")
        if 3 < len(frag) < 120 and _kw_present(frag, kws):
            key = frag.lower()
            if key not in seen:
                seen.add(key)
                items.append(truncate(frag, 120))

    for line in text.splitlines():
        if len(items) >= max_items:
            break
        ll = line.strip()
        if len(ll) < 120:
            add(ll)
        elif _kw_present(ll, kws) and (ll.count(",") + ll.count(";")) >= 2:
            # Long single-line enumerations ("Items: Desktop CPUs, Printers,
            # UPS; IBM server …") — split into fragments so each asset can be
            # matched and valued individually.
            for frag in re.split(r"[;,]", ll):
                if ":" in frag:
                    frag = frag.rsplit(":", 1)[-1]
                add(frag)
    return items


def split_lots(text: str) -> list[str]:
    """Split a multi-lot notice into per-lot segments (Section 7.5)."""
    idxs = [m.start() for m in _LOT_SPLIT.finditer(text)]
    if len(idxs) < 2:
        return [text]
    segs = []
    for i, start in enumerate(idxs):
        end = idxs[i + 1] if i + 1 < len(idxs) else len(text)
        seg = text[start:end].strip()
        if len(seg) > 20:
            segs.append(seg)
    return segs or [text]


def _extract_one(segment: str, header: str, context: dict) -> dict:
    text = (header + "\n" + segment) if header and header not in segment else segment
    category = _classify_category(text)
    raw_loc, city, state = _find_location(text)
    reserve = _amount_near(text, ["reserve price", "reserve", "upset price"])
    emd = _amount_near(text, ["emd", "earnest money", "e.m.d"])
    # "submission"/"last date" first: notices often carry several dates
    # ("Publishing Date", "EMD Submission End Date", …) and the first date
    # near a bare "EMD" mention can be the wrong one.
    emd_deadline = _date_near(text, ["submission", "last date", "closing date", "emd", "up to"])
    auction_date = _date_near(text, ["auction date", "date of auction", "sale date", "e-auction on", "auction on"])
    phone = _PHONE.search(text)
    email = _EMAIL.search(text)
    contact = ", ".join(x.group(0) for x in [phone, email] if x) or None
    contacts = _contacts(text)
    # Deep mode (region-scoped runs): keep more item rows per notice.
    max_items = 24 if context.get("deep") else 12
    items = _specific_items(text, category, max_items=max_items)

    title = context.get("title") or ""
    if not title:
        for line in text.splitlines():
            if len(line.strip()) > 12:
                title = truncate(line.strip(), 160)
                break

    # Confidence: conservative, grows with structured fields recovered.
    found = sum(x is not None and x != "" for x in [reserve, emd, emd_deadline, auction_date, raw_loc])
    confidence = round(min(0.8, 0.35 + 0.09 * found + (0.05 if items else 0)), 2)

    return {
        "title": truncate(title or "Auction notice", 200),
        "asset_category": category,
        "specific_items": items,
        "quantity_description": _quantity(text),
        "condition": _condition(text),
        "reserve_price_inr": reserve,
        "emd_amount_inr": emd,
        "emd_deadline": emd_deadline,
        "auction_date": auction_date,
        "auction_type": "online" if "e-auction" in text.lower() or "online" in text.lower() else "offline",
        "location": {"raw_text": raw_loc, "city": city, "state": state},
        "seller_entity": _find_seller(text) or context.get("seller_hint", ""),
        "contact_info": contact,
        "contacts": contacts,
        "extraction_confidence": confidence,
        "flags": _flags(reserve, text),
    }


def _quantity(text: str) -> str:
    m = re.search(r"(\d+)\s*(nos\.?|units?|pieces?|pcs\.?|qty|quantity|kg|kgs|tonnes?|mt)\b", text, re.IGNORECASE)
    return m.group(0) if m else ""


def _flags(reserve, text: str) -> list[str]:
    flags = []
    if reserve is None:
        flags.append("ambiguous_price")
    if len(text.strip()) < 60:
        flags.append("partial_ocr")
    return flags


def extract_rule_based(ocr_text: str, context: Optional[dict] = None) -> list[dict]:
    context = context or {}
    if not ocr_text or not ocr_text.strip():
        return []
    idxs = [m.start() for m in _LOT_SPLIT.finditer(ocr_text)]
    if len(idxs) < 2:
        return [_extract_one(ocr_text, "", context)]

    # Multi-lot: the preamble (bank/location intro) is shared context for every
    # lot, and each lot segment carries its own price/title.
    preamble = ocr_text[: idxs[0]][:400]
    out = []
    for i, start in enumerate(idxs):
        end = idxs[i + 1] if i + 1 < len(idxs) else len(ocr_text)
        seg = ocr_text[start:end].strip()
        if len(seg) < 20:
            continue
        lot_ctx = {k: v for k, v in context.items() if k != "title"}  # derive per-lot title
        rec = _extract_one(seg, preamble, lot_ctx)
        rec.setdefault("flags", []).append("multiple_lots_combined")
        out.append(rec)
    return out or [_extract_one(ocr_text, "", context)]
