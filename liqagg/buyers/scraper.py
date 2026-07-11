"""Buyer-directory scraper.

Config-driven scraper that pulls *public* business listings (name, phone, city,
website) from a B2B directory results page into your buyers CRM. Same posture as
the source adapters: selector-driven, rate-limited, and legally the same as the
source scraping (see README §Legal). Ships with an offline demo sample so the
flow is verifiable without hitting a live site.

Real contacts only come from real directory pages you point this at — the bundled
sample uses obviously-synthetic placeholder businesses.
"""
from __future__ import annotations

import pathlib
from typing import Optional

from ..config import get_config
from ..logging_setup import get_logger
from ..models import Buyer
from ..util import now_iso, short_hash

log = get_logger("buyers.scraper")

DEFAULT_SELECTORS = {"row": "div.biz", "name": ".bname", "phone": ".phone",
                     "city": ".city", "website": "a.web"}


def _soup(html: str):
    from bs4 import BeautifulSoup
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def scrape_directory(source_name: str, url_or_path: str, category: str,
                     selectors: Optional[dict] = None, buyer_type: str = "dealer") -> list[Buyer]:
    selectors = {**DEFAULT_SELECTORS, **(selectors or {})}
    cfg = get_config()

    if url_or_path.startswith("http"):
        from ..crawl.fetcher import HttpClient
        html = HttpClient("buyers_" + source_name, cfg.get("crawl.default_rate_limit_rpm", 20)).get_text(url_or_path)
    else:
        p = pathlib.Path(url_or_path)
        if not p.is_absolute():
            # Relative paths must stay inside the project (block ../ traversal).
            p = (cfg.root / url_or_path).resolve()
            if not str(p).startswith(str(cfg.root.resolve())):
                log.warning("blocked path traversal in buyer scrape: %s", url_or_path)
                return []
        if not p.exists():
            log.warning("buyer directory file missing: %s", p)
            return []
        html = p.read_text(encoding="utf-8", errors="replace")

    soup = _soup(html)
    out: list[Buyer] = []
    for row in soup.select(selectors["row"]):
        def pick(sel):
            el = row.select_one(sel)
            return el.get_text(" ", strip=True) if el else None
        name = pick(selectors["name"])
        if not name:
            continue
        phone = pick(selectors["phone"])
        city = pick(selectors["city"])
        web_el = row.select_one(selectors["website"])
        website = web_el.get("href") if web_el and web_el.has_attr("href") else None
        out.append(Buyer(
            id="buy_" + short_hash(source_name, name, phone or "", length=16),
            name=name, buyer_type=buyer_type, category=category, city=city,
            phone=phone, website=website, source=source_name, created_at=now_iso()))
    log.info("scraped %d buyer(s) from %s", len(out), source_name)
    return out


def run_buyer_scrape(repo, source_name: str, url_or_path: str, category: str,
                     selectors: Optional[dict] = None, buyer_type: str = "dealer") -> int:
    buyers = scrape_directory(source_name, url_or_path, category, selectors, buyer_type)
    for b in buyers:
        repo.add_buyer(b)
    return len(buyers)
