"""Small shared utilities: stable hashing/IDs, date parsing, text normalization."""
from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

try:
    from dateutil import parser as _dateparser  # type: ignore
except Exception:  # pragma: no cover
    _dateparser = None


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def content_hash(*parts: Any) -> str:
    """Stable SHA-256 over the given parts (order matters). Used for idempotency."""
    h = hashlib.sha256()
    for p in parts:
        h.update(b"\x1f")
        h.update(str(p).encode("utf-8", errors="ignore"))
    return h.hexdigest()


def short_hash(*parts: Any, length: int = 16) -> str:
    return content_hash(*parts)[:length]


def normalize_text(s: Optional[str]) -> str:
    if not s:
        return ""
    s = unicodedata.normalize("NFKC", s)
    s = s.lower()
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def normalize_entity(name: Optional[str]) -> str:
    """Aggressive normalization for seller/entity resolution keys."""
    s = normalize_text(name)
    s = re.sub(r"[^a-z0-9 ]", "", s)
    # Drop common corporate/branch noise words.
    stop = {"ltd", "limited", "pvt", "private", "branch", "the", "of", "co", "corporation", "corp"}
    tokens = [t for t in s.split() if t not in stop]
    return " ".join(tokens).strip()


_NUM_RE = re.compile(r"[-+]?\d[\d,]*(?:\.\d+)?")


def parse_amount_inr(text: Any) -> Optional[float]:
    """Parse an INR amount from noisy text.

    Handles lakh/crore multipliers and rupee symbols. Returns rupees as float.
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).lower().replace("₹", " ").replace("rs.", " ").replace("rs", " ")
    s = s.replace("inr", " ")
    m = _NUM_RE.search(s)
    if not m:
        return None
    try:
        val = float(m.group(0).replace(",", ""))
    except ValueError:
        return None
    # Only apply a lakh/crore multiplier when the unit word sits immediately
    # after the number ("68 lakh"), not when a grouped figure is merely followed
    # somewhere later by its words ("68,00,000 (Rupees Sixty Eight Lakh only)").
    tail = s[m.end(): m.end() + 8]
    if "crore" in tail or re.match(r"\s*cr\b", tail):
        val *= 1e7
    elif "lakh" in tail or "lac" in tail:
        val *= 1e5
    return val


def parse_date(text: Any) -> Optional[str]:
    """Best-effort parse to ISO8601 date/time string, or None."""
    if not text:
        return None
    if isinstance(text, datetime):
        return text.replace(microsecond=0).isoformat()
    s = str(text).strip()
    # ISO fast path first: re-parsing "2026-07-09" with dayfirst=True would
    # corrupt it to 2026-09-07, so handle ISO strings explicitly.
    try:
        return datetime.fromisoformat(s.replace("Z", "")).replace(microsecond=0).isoformat()
    except Exception:
        pass
    if _dateparser is not None:
        # Don't apply dayfirst to yyyy-mm-dd-looking strings.
        dayfirst = not re.match(r"^\d{4}-\d{1,2}-\d{1,2}", s)
        try:
            dt = _dateparser.parse(s, dayfirst=dayfirst, fuzzy=True)
            return dt.replace(microsecond=0).isoformat()
        except Exception:
            pass
    # Fallback: a few common Indian formats.
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y-%m-%d", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(s[:20].strip(), fmt).isoformat()
        except ValueError:
            continue
    return None


def days_until(iso_dt: Optional[str]) -> Optional[float]:
    if not iso_dt:
        return None
    try:
        dt = datetime.fromisoformat(iso_dt)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = dt - datetime.now(timezone.utc)
    return delta.total_seconds() / 86400.0


def first_nonempty(*vals: Any) -> Any:
    for v in vals:
        if v:
            return v
    return None


def truncate(s: Optional[str], n: int = 280) -> str:
    if not s:
        return ""
    s = str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def any_keyword(text: str, keywords: Iterable[str]) -> bool:
    t = normalize_text(text)
    return any(normalize_text(k) in t for k in keywords)
