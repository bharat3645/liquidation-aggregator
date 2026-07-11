"""Generic, config-driven crawler runtime (Sections 3.1-3.2).

A single set of fetch strategies is driven by AdapterConfig objects. Strategies:
  static_http    - direct HTTP + HTML/JSON parse (cheapest, most stable)
  api            - undocumented/JSON API reuse across a vendor's states
  pdf_directory  - "directory crawler": walk links, grab every PDF, OCR later
  browser_render - Playwright for JS/SPA portals (optional; falls back to static)
  local_dir      - read a local folder of notices (used by the offline demo)
"""
from __future__ import annotations

import os
import pathlib
import re
from typing import Optional
from urllib.parse import urljoin, urlparse

from ..config import get_config
from ..logging_setup import get_logger
from ..util import content_hash, short_hash
from ..adapters.base import AdapterConfig, RawItem
from .antibot import ANTIBOT
from .rate_limit import LIMITER

log = get_logger("fetcher")

try:
    import requests as _requests
except Exception:  # pragma: no cover
    _requests = None
import urllib.request as _urllib


class HttpClient:
    def __init__(self, source_id: str, rate_limit_rpm: int = 20):
        self.source_id = source_id
        self.rpm = rate_limit_rpm

    def _throttle(self):
        LIMITER.acquire(self.source_id, self.rpm)

    def get(self, url: str, timeout: int = 30) -> tuple[int, bytes, str]:
        self._throttle()
        kw = ANTIBOT.request_kwargs()
        if _requests is not None:
            r = _requests.get(url, timeout=timeout, **kw)
            return r.status_code, r.content, r.url
        req = _urllib.Request(url, headers=kw.get("headers", {}))
        with _urllib.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (allowlisted use)
            return resp.status, resp.read(), resp.geturl()

    def get_text(self, url: str, timeout: int = 30) -> str:
        _, content, _ = self.get(url, timeout=timeout)
        return content.decode("utf-8", errors="replace")

    def post(self, url: str, json_body=None, headers: Optional[dict] = None,
             timeout: int = 30) -> tuple[int, bytes, str]:
        """JSON POST — for reverse-engineered vendor APIs (ASP.NET WebMethods
        and similar) that don't answer to GET."""
        self._throttle()
        kw = ANTIBOT.request_kwargs()
        if headers:
            kw.setdefault("headers", {}).update(headers)
        if _requests is not None:
            r = _requests.post(url, json=(json_body or {}), timeout=timeout, **kw)
            return r.status_code, r.content, r.url
        import json as _json
        hdrs = dict(kw.get("headers", {}))
        hdrs["Content-Type"] = "application/json"
        req = _urllib.Request(url, data=_json.dumps(json_body or {}).encode("utf-8"),
                              headers=hdrs, method="POST")
        with _urllib.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (allowlisted use)
            return resp.status, resp.read(), resp.geturl()


def crawl(adapter: AdapterConfig, pages_boost: int = 1) -> list[RawItem]:
    """pages_boost > 1 (region-scoped runs) makes paginated strategies go
    deeper: static_http crawls pages*boost pages. Adapters can also pin an
    explicit depth with fetch.pages_scoped."""
    strat = adapter.fetch_strategy
    client = HttpClient(adapter.source_id, adapter.rate_limit_rpm)
    try:
        if strat == "local_dir":
            return _crawl_local_dir(adapter)
        if strat == "api":
            return _crawl_api(adapter, client)
        if strat == "pdf_directory":
            return _crawl_pdf_directory(adapter, client)
        if strat == "browser_render":
            return _crawl_browser_render(adapter, client)
        return _crawl_static_http(adapter, client, pages_boost=pages_boost)
    except Exception as e:  # surface but don't crash the whole run
        log.exception("crawl failed for %s: %s", adapter.source_id, e)
        raise


def _soup(html: str):
    from bs4 import BeautifulSoup
    try:
        return BeautifulSoup(html, "lxml")
    except Exception:
        return BeautifulSoup(html, "html.parser")


def _is_doc_link(href: str, regex: re.Pattern) -> bool:
    return bool(regex.search(href or ""))


def _strip_session(url: str) -> str:
    """Drop container session ids (";jsessionid=…") so URLs stay stable
    across crawls and dedup keys don't churn."""
    return re.sub(r";jsessionid=[^?#]*", "", url or "")


def _crawl_static_http(adapter: AdapterConfig, client: HttpClient, pages_boost: int = 1) -> list[RawItem]:
    f = adapter.fetch
    listing_url = f.get("listing_url") or adapter.base_url
    pages = int(f.get("pages", 1))
    if pages_boost > 1:
        # Deeper, not wider: scoped runs paginate further into the same source.
        pages = int(f.get("pages_scoped", pages * pages_boost))
    page_param = f.get("page_param")
    doc_regex = re.compile(f.get("pdf_regex", r"\.(pdf|PDF|doc|docx|xls|xlsx)(\?|$)"))
    # Optional row guard: keep only rows whose text matches. Lets a broad
    # selector union ("table tr") work on portals whose exact table classes
    # vary (GePNIC/Tapestry etc.) without picking up nav/footer rows.
    row_re = re.compile(f["row_text_regex"]) if f.get("row_text_regex") else None
    # Optional stable id: first capture group extracted from the row text
    # (e.g. a GePNIC auction id). Without it, session-bound URLs would give
    # the same auction a new dedup key on every sweep.
    ext_re = re.compile(f["external_id_regex"]) if f.get("external_id_regex") else None
    items: list[RawItem] = []
    for page in range(pages):
        url = listing_url
        if page_param and page > 0:
            sep = "&" if "?" in url else "?"
            url = f"{url}{sep}{page_param}={page + 1}"
        html = client.get_text(url)
        soup = _soup(html)
        rows = soup.select(adapter.listing_selector) if adapter.listing_selector else []
        if not rows:
            # No listing structure -> treat as a link directory of documents.
            for a in soup.find_all("a", href=True):
                if _is_doc_link(a["href"], doc_regex):
                    abs_url = urljoin(url, a["href"])
                    items.append(RawItem(source_id=adapter.source_id, url=abs_url,
                                         title=a.get_text(strip=True)[:200], doc_urls=[abs_url]))
            continue
        seen_rows = set()
        for row in rows:
            row_text = row.get_text(" ", strip=True)
            if row_re and not row_re.search(row_text):
                continue
            if row_text in seen_rows:      # selector unions can match nested tables twice
                continue
            seen_rows.add(row_text)
            link = row.select_one("a[href]")
            detail = urljoin(url, link["href"]) if link and link.has_attr("href") else url
            detail = _strip_session(detail)
            doc_urls = []
            sel = adapter.document_link_selector
            for a in (row.select(sel) if sel else row.find_all("a", href=True)):
                if a.has_attr("href") and _is_doc_link(a["href"], doc_regex):
                    doc_urls.append(_strip_session(urljoin(url, a["href"])))
            title = row_text[:200]
            ext_m = ext_re.search(row_text) if ext_re else None
            items.append(RawItem(source_id=adapter.source_id, url=detail, title=title,
                                 external_id=(ext_m.group(1) if ext_m else None),
                                 text=row_text, doc_urls=doc_urls))
    log.info("static_http %s -> %d items", adapter.source_id, len(items))
    return items


def _dig(obj, dotted: str):
    cur = obj
    for part in (dotted or "").split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and re.fullmatch(r"-?\d+", part):
            # Numeric segments index into lists ("0.auction" — e.g. the MSTC
            # getScrollMsg response wraps the rows array in a one-element list).
            try:
                cur = cur[int(part)]
            except IndexError:
                return None
        else:
            return None
    return cur


def _strip_tags(s: str) -> str:
    """Some vendor APIs (IBAPI…) embed HTML in JSON string fields
    ("<a id=…>PUNB80751222</a>"). Strip markup, keep the text."""
    return re.sub(r"<[^>]+>", "", s or "").strip()


def _map_field(row, spec):
    """field_map value -> extracted value. A plain string is a dotted path;
    a string containing "{...}" is a template filled from the row, so one
    text field can combine several JSON fields with labels the rule-based
    extractor understands, e.g.
        text: "{text} | Closing date: {Closing}"
    A placeholder may carry a filter: {Property ID|striptags}.
    Missing keys render as empty strings."""
    if not spec:
        return None
    if isinstance(spec, str) and "{" in spec:
        def fill(m):
            path, _, filt = m.group(1).partition("|")
            val = str(_dig(row, path.strip()) or "")
            if filt.strip() == "striptags":
                val = _strip_tags(val)
            return val
        return re.sub(r"\{([^{}]+)\}", fill, spec)
    return _dig(row, spec)


def _crawl_api(adapter: AdapterConfig, client: HttpClient) -> list[RawItem]:
    import json
    f = adapter.fetch
    endpoint = adapter.api_endpoint or f.get("endpoint") or adapter.base_url
    if not endpoint or not endpoint.startswith("http"):
        log.warning("api %s: no endpoint configured — capture it once per "
                    "docs/PORTAL_TUNING.md, then set enabled: true", adapter.source_id)
        return []
    if (f.get("method") or "get").lower() == "post":
        # Reverse-engineered vendor APIs are often POST (ASP.NET WebMethods…):
        # set fetch.method: post, and the captured body under fetch.post_json.
        _, content, _ = client.post(endpoint, f.get("post_json"), headers=f.get("headers"))
    else:
        _, content, _ = client.get(endpoint)
    data = json.loads(content.decode("utf-8", errors="replace"))
    rows = _dig(data, f.get("items_path", "")) if f.get("items_path") else data
    if isinstance(rows, str):
        # ASP.NET WebMethods double-encode: {"d": "<json string>"} — unwrap.
        rows = json.loads(rows)
    if not isinstance(rows, list):
        rows = [rows]
    fm = f.get("field_map", {})
    items = []
    for row in rows:
        doc = _map_field(row, fm.get("doc_url"))
        items.append(RawItem(
            source_id=adapter.source_id,
            external_id=str(_map_field(row, fm.get("external_id")) or "") or None,
            url=str(_map_field(row, fm.get("url")) or endpoint),
            title=str(_map_field(row, fm.get("title")) or "")[:200],
            text=str(_map_field(row, fm.get("text")) or ""),
            doc_urls=[doc] if doc else [],
        ))
    log.info("api %s -> %d items", adapter.source_id, len(items))
    return items


def _crawl_pdf_directory(adapter: AdapterConfig, client: HttpClient) -> list[RawItem]:
    f = adapter.fetch
    base = f.get("listing_url") or adapter.base_url
    doc_regex = re.compile(f.get("pdf_regex", r"\.(pdf|PDF)(\?|$)"))
    html = client.get_text(base)
    soup = _soup(html)
    seen, items = set(), []
    for a in soup.find_all("a", href=True):
        if _is_doc_link(a["href"], doc_regex):
            abs_url = urljoin(base, a["href"])
            if abs_url in seen:
                continue
            seen.add(abs_url)
            items.append(RawItem(source_id=adapter.source_id, url=abs_url,
                                 title=a.get_text(strip=True)[:200] or os.path.basename(urlparse(abs_url).path),
                                 doc_urls=[abs_url]))
    log.info("pdf_directory %s -> %d docs", adapter.source_id, len(items))
    return items


def _crawl_browser_render(adapter: AdapterConfig, client: HttpClient) -> list[RawItem]:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except Exception:
        log.warning("playwright not installed; falling back to static_http for %s", adapter.source_id)
        return _crawl_static_http(adapter, client)
    f = adapter.fetch
    url = f.get("listing_url") or adapter.base_url
    html = ""
    with sync_playwright() as p:  # pragma: no cover (requires browser)
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(user_agent=ANTIBOT.user_agent())
        page.goto(url, wait_until="networkidle", timeout=60000)
        if f.get("wait_selector"):
            page.wait_for_selector(f["wait_selector"], timeout=30000)
        html = page.content()
        browser.close()
    # Reuse the static parser on the rendered HTML.
    soup = _soup(html)
    rows = soup.select(adapter.listing_selector) if adapter.listing_selector else []
    items = []
    doc_regex = re.compile(f.get("pdf_regex", r"\.(pdf|PDF)(\?|$)"))
    for row in rows:
        link = row.select_one("a[href]")
        detail = urljoin(url, link["href"]) if link and link.has_attr("href") else url
        docs = [urljoin(url, a["href"]) for a in row.find_all("a", href=True) if _is_doc_link(a["href"], doc_regex)]
        items.append(RawItem(source_id=adapter.source_id, url=detail,
                             title=row.get_text(" ", strip=True)[:200],
                             text=row.get_text(" ", strip=True), doc_urls=docs))
    log.info("browser_render %s -> %d items", adapter.source_id, len(items))
    return items


def _crawl_local_dir(adapter: AdapterConfig) -> list[RawItem]:
    """Offline demo strategy: read notices from a local folder."""
    cfg = get_config()
    raw_path = adapter.fetch.get("local_path", "")
    path = pathlib.Path(raw_path)
    if not path.is_absolute():
        path = (cfg.root / raw_path).resolve()
    items: list[RawItem] = []
    if not path.exists():
        log.warning("local_dir path missing for %s: %s", adapter.source_id, path)
        return items
    for fp in sorted(path.iterdir()):
        if fp.is_dir():
            continue
        ext = fp.suffix.lower()
        ext_id = fp.stem
        if ext == ".pdf":
            items.append(RawItem(source_id=adapter.source_id, url=fp.as_uri(), external_id=ext_id,
                                 title=fp.stem.replace("_", " "), doc_urls=[str(fp)]))
        elif ext in (".html", ".htm"):
            html = fp.read_text(encoding="utf-8", errors="replace")
            soup = _soup(html)
            title = (soup.title.get_text(strip=True) if soup.title else fp.stem)
            # Preserve line breaks: the rule-based extractor keys off lines.
            items.append(RawItem(source_id=adapter.source_id, url=fp.as_uri(), external_id=ext_id,
                                 title=title[:200], text=soup.get_text("\n", strip=True), raw_html=html))
        elif ext in (".txt", ".md"):
            text = fp.read_text(encoding="utf-8", errors="replace")
            title = text.strip().splitlines()[0][:200] if text.strip() else fp.stem
            items.append(RawItem(source_id=adapter.source_id, url=fp.as_uri(), external_id=ext_id,
                                 title=title, text=text))
    log.info("local_dir %s -> %d items", adapter.source_id, len(items))
    return items


# --------------------------------------------------------------------------
# Document acquisition: copy/download a doc into the local store (MinIO-equiv).
# --------------------------------------------------------------------------
def acquire_document(url_or_path: str, source_id: str) -> Optional[dict]:
    """Fetch a document to the local store. Returns {local_path, sha256, bytes}."""
    cfg = get_config()
    store = cfg.documents_dir
    store.mkdir(parents=True, exist_ok=True)
    data: bytes
    if url_or_path.startswith("http://") or url_or_path.startswith("https://"):
        client = HttpClient(source_id, cfg.get("crawl.default_rate_limit_rpm", 20))
        status, data, _ = client.get(url_or_path)
        if status >= 400:
            log.warning("doc fetch %s -> HTTP %s", url_or_path, status)
            return None
        ext = os.path.splitext(urlparse(url_or_path).path)[1] or ".bin"
    else:
        p = pathlib.Path(url_or_path)
        if url_or_path.startswith("file://"):
            p = pathlib.Path(urlparse(url_or_path).path)
        if not p.exists():
            log.warning("local doc missing: %s", url_or_path)
            return None
        data = p.read_bytes()
        ext = p.suffix or ".bin"
    sha = _sha_bytes(data)
    dest = store / f"{source_id}_{sha[:16]}{ext}"
    if not dest.exists():
        dest.write_bytes(data)
    return {"local_path": str(dest), "sha256": sha, "bytes": data}


def _sha_bytes(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()
