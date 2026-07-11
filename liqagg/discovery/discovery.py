"""Discovery engine (Section 5) — find new sources automatically.

Crawls known aggregator/directory pages, diffs discovered domains against the
``sources`` table, runs a lightweight keyword/structure classifier, and
auto-creates ``discovered_unconfigured`` sources. For domains built on a known
vendor platform it auto-generates a starter adapter config (Section 5.1).
"""
from __future__ import annotations

from typing import Optional
from urllib.parse import urljoin, urlparse

from ..adapters.base import AdapterConfig
from ..adapters.registry import save_adapter_config
from ..config import get_config
from ..logging_setup import get_logger
from ..models import Source
from ..util import now_iso, short_hash

log = get_logger("discovery")

KEYWORDS = ["tender", "auction", "e-auction", "eauction", "e-procure", "eprocure",
            "disposal", "liquidation", "sarfaesi", "scrap", "sale-notice", "sale_notice"]


def _domain(url: str) -> str:
    try:
        return urlparse(url).netloc.lower()
    except Exception:
        return ""


def classify_link(url: str, anchor_text: str = "") -> bool:
    blob = (url + " " + anchor_text).lower()
    return any(k in blob for k in KEYWORDS)


def detect_vendor(url: str, html: str, cfg=None) -> Optional[str]:
    cfg = cfg or get_config()
    sigs = cfg.get("discovery.vendor_signatures", {})
    blob = (url + " " + (html or "")[:5000]).lower()
    for vendor, needles in sigs.items():
        if any(n.lower() in blob for n in needles):
            return vendor
    return None


def _adapter_for_vendor(source_id: str, name: str, base_url: str, vendor: str) -> AdapterConfig:
    """Semi-automated adapter templating for a known vendor platform (Section 5.1)."""
    if vendor in ("tenderwizard", "nextenders", "antares"):
        return AdapterConfig(
            source_id=source_id, name=name, tier="state_eproc", source_type="state_eproc",
            fetch_strategy="api", base_url=base_url, vendor_platform=vendor, enabled=False,
            api_endpoint=urljoin(base_url, "/api/tenders?category=disposal"),
            fetch={"items_path": "data", "field_map": {"external_id": "id", "title": "title",
                                                        "text": "description", "doc_url": "documentUrl"}},
        )
    return AdapterConfig(
        source_id=source_id, name=name, tier="unknown", source_type="other",
        fetch_strategy="browser_render", base_url=base_url, vendor_platform=vendor, enabled=False,
        listing_selector="table tr", fetch={"listing_url": base_url},
    )


def discover_from_links(repo, links: list[tuple[str, str]], cfg=None, page_html: str = "") -> list[dict]:
    """Given (url, anchor_text) pairs, create new discovered sources. Pure/testable."""
    cfg = cfg or get_config()
    known = {_domain(s.base_url) for s in repo.list_sources() if s.base_url}
    seen_now: set[str] = set()
    created = []
    for url, text in links:
        dom = _domain(url)
        if not dom or dom in known or dom in seen_now:
            continue
        if not classify_link(url, text):
            continue
        seen_now.add(dom)
        base = f"{urlparse(url).scheme or 'https'}://{dom}"
        sid = "disc_" + short_hash(dom, length=16)
        vendor = detect_vendor(url, page_html, cfg)
        repo.upsert_source(Source(
            id=sid, name=dom, tier="unknown", base_url=base,
            vendor_platform=vendor, status="discovered_unconfigured", created_at=now_iso(),
        ))
        record = {"source_id": sid, "domain": dom, "vendor": vendor, "adapter_generated": False}
        if vendor:
            ac = _adapter_for_vendor(sid, dom, base, vendor)
            try:
                save_adapter_config(ac)
                record["adapter_generated"] = True
            except Exception as e:
                log.warning("adapter templating failed for %s: %s", dom, e)
        created.append(record)
        log.info("discovered source %s (vendor=%s)", dom, vendor)
    return created


def run_discovery(repo, cfg=None) -> list[dict]:
    """Crawl configured seed directory pages and discover new sources."""
    cfg = cfg or get_config()
    from ..crawl.fetcher import HttpClient
    from bs4 import BeautifulSoup

    seeds = cfg.get("discovery.seeds", []) or []
    all_created = []
    for seed in seeds:
        url = seed.get("url")
        if not url:
            continue
        try:
            client = HttpClient("discovery", cfg.get("crawl.default_rate_limit_rpm", 20))
            html = client.get_text(url)
        except Exception as e:
            log.warning("discovery seed fetch failed %s: %s", url, e)
            continue
        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            soup = BeautifulSoup(html, "html.parser")
        links = [(urljoin(url, a["href"]), a.get_text(strip=True))
                 for a in soup.find_all("a", href=True)]
        all_created.extend(discover_from_links(repo, links, cfg, page_html=html))
    return all_created
