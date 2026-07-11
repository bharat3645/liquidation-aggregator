"""HTTP API + dashboard host (Section 12).

Implemented on the Python standard library (``http.server``) so the whole system
runs with zero web-framework dependency — consistent with collapsing the
distributed design onto one machine. The route surface is small and REST-y; a
FastAPI port is trivial if you later want it (see README).

Endpoints:
  GET  /                         -> dashboard (single-file React)
  GET  /api/meta                 -> filter vocabularies + source list
  GET  /api/stats                -> counts
  GET  /api/listings             -> filtered, ranked listings
  GET  /api/listings/{id}        -> listing detail + documents
  POST /api/listings/{id}/status -> {status}
  POST /api/listings/{id}/valuation -> {market_value}
  GET  /api/search?q=            -> hybrid search
  GET  /api/sources              -> sources + latest health
  POST /api/sources/{id}/status  -> {status}  (activate/pause)
  GET  /api/review               -> pending review queue
  POST /api/review/{id}          -> {decision, patch?}
  GET  /api/duplicates           -> duplicate candidates
  GET  /api/calendar             -> deadline/auction timeline
  GET  /api/alerts               -> recent alerts
  GET  /api/document/{id}        -> raw source document (inline)
  POST /api/run                  -> trigger a crawl sweep in the background
"""
from __future__ import annotations

import json
import mimetypes
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from ..config import get_config
from ..logging_setup import get_logger
from ..models import ASSET_CATEGORIES, SOURCE_TYPES
from ..repositories import Repo
from ..util import days_until

log = get_logger("server")

DASHBOARD_FILE = Path(__file__).resolve().parent.parent.parent / "dashboard" / "index.html"


def serialize_listing(l, repo: Repo = None, include_docs: bool = False) -> dict:
    dd = days_until(l.emd_deadline)
    d = {
        "id": l.id, "source_id": l.source_id, "external_id": l.external_id,
        "source_type": l.source_type, "title": l.title, "asset_category": l.asset_category,
        "specific_items": l.specific_items, "quantity_description": l.quantity_description,
        "condition": l.condition, "reserve_price_inr": l.reserve_price_inr,
        "emd_amount_inr": l.emd_amount_inr, "emd_deadline": l.emd_deadline,
        "auction_date": l.auction_date, "auction_type": l.auction_type,
        "location_raw": l.location_raw, "city": l.city, "state": l.state,
        "seller_entity": l.seller_entity, "contact_info": l.contact_info,
        "contacts": l.contacts or [],
        "source_document_url": l.source_document_url,
        "extraction_confidence": l.extraction_confidence, "relevance_score": l.relevance_score,
        "relevance_reasoning": l.relevance_reasoning,
        "estimated_market_value_inr": l.estimated_market_value_inr,
        "estimated_margin": l.estimated_margin,
        "landed_cost_inr": l.landed_cost_inr, "resale_net_inr": l.resale_net_inr,
        "net_profit_inr": l.net_profit_inr, "net_multiple": l.net_multiple, "deal_grade": l.deal_grade,
        "flags": l.flags, "status": l.status,
        "created_at": l.created_at, "updated_at": l.updated_at,
        "ranking_score": round(l.ranking_score(), 4),
        "days_to_emd": round(dd, 1) if dd is not None else None,
    }
    if include_docs and repo is not None:
        d["documents"] = [{"id": doc.id, "url": doc.url, "ocr_status": doc.ocr_status,
                           "ocr_language": doc.ocr_language, "is_multi_lot": doc.is_multi_lot,
                           "ocr_excerpt": (doc.ocr_text or "")[:1500]}
                          for doc in repo.list_documents(l.id)]
    return d


def qget(query: dict, key: str, default=None, cast=None):
    if key not in query or not query[key]:
        return default
    val = query[key][0]
    if cast:
        try:
            return cast(val)
        except (TypeError, ValueError):
            return default
    return val


# --------------------------------------------------------------------------
# Route handlers: (repo, match, query, body) -> (status, obj)
# --------------------------------------------------------------------------
def h_meta(repo, m, q, body):
    sources = [{"id": s.id, "name": s.name, "tier": s.tier, "status": s.status}
               for s in repo.list_sources()]
    states = sorted({l.state for l in repo.list_listings(limit=1000) if l.state})
    from ..regions import configured_regions
    regions = [{"id": r.id, "name": r.name, "cities": r.cities}
               for r in configured_regions().values()]
    return 200, {"categories": ASSET_CATEGORIES, "source_types": SOURCE_TYPES,
                 "sources": sources, "states": states, "regions": regions,
                 "target_net_multiple": get_config().get("flip.target_net_multiple", 3.0),
                 "grades": ["A+", "A", "B", "C", "D", "F"]}


def h_stats(repo, m, q, body):
    from ..portfolio import compute_portfolio
    s = repo.stats()
    s["buyers"] = repo.count_buyers()
    pf = compute_portfolio(repo)
    s["watchlist"] = sum(pf["counts"].values())
    s["realized_profit"] = pf["realized_profit"]
    hot = repo.list_listings(min_net_multiple=get_config().get("flip.target_net_multiple", 3.0), limit=1000)
    s["hot_deals"] = len([l for l in hot if l.status not in ("duplicate", "rejected", "shelved")])
    return 200, s


def _region_from_query(q):
    """region=<id> or city=<name> query params -> Region (or None)."""
    from ..regions import resolve_region
    try:
        return resolve_region(qget(q, "region"), qget(q, "city"))
    except ValueError:
        return None


def h_listings(repo, m, q, body):
    region = _region_from_query(q)
    limit = qget(q, "limit", 100, int)
    listings = repo.list_listings(
        status=qget(q, "status"), source_id=qget(q, "source_id"), category=qget(q, "category"),
        state=qget(q, "state"), min_margin=qget(q, "min_margin", None, float),
        min_relevance=qget(q, "min_relevance", None, float),
        max_reserve=qget(q, "max_reserve", None, float),
        min_net_multiple=qget(q, "min_net_multiple", None, float), deal_grade=qget(q, "deal_grade"),
        order_by=qget(q, "order_by", "rank"), limit=(1000 if region else limit),
        offset=qget(q, "offset", 0, int))
    if region:
        from ..regions import filter_region
        listings = filter_region(listings, region)[:limit]
    return 200, {"listings": [serialize_listing(l) for l in listings], "count": len(listings)}


def h_topdeals(repo, m, q, body):
    from ..reports import top_deals
    region = _region_from_query(q)
    deals = top_deals(repo, region, limit=qget(q, "limit", 10, int))
    from ..flip.engine import compute_flip
    out = []
    for l in deals:
        d = serialize_listing(l)
        d["flip"] = compute_flip(l)
        out.append(d)
    return 200, {"region": ({"id": region.id, "name": region.name} if region else None),
                 "deals": out, "count": len(out)}


def h_listing_detail(repo, m, q, body):
    l = repo.get_listing(m.group(1))
    if not l:
        return 404, {"error": "not found"}
    from ..flip.engine import compute_flip
    from ..buyers.directory import match_buyers
    d = serialize_listing(l, repo=repo, include_docs=True)
    d["flip"] = compute_flip(l)
    d["buyers"] = match_buyers(repo, l)
    w = repo.get_watch_by_listing(l.id)
    d["watch"] = {"id": w.id, "stage": w.stage} if w else None
    return 200, d


def h_compare(repo, m, q, body):
    ids = (body or {}).get("ids") or []
    from ..flip.engine import compute_flip
    listings = repo.list_listings(ids=ids, limit=len(ids) or 1)
    order = {lid: i for i, lid in enumerate(ids)}
    listings.sort(key=lambda l: order.get(l.id, 999))
    out = []
    for l in listings:
        d = serialize_listing(l)
        d["flip"] = compute_flip(l)
        out.append(d)
    return 200, {"listings": out}


def h_listing_status(repo, m, q, body):
    status = (body or {}).get("status")
    if status not in ("indexed", "approved", "rejected", "needs_review", "shelved", "duplicate", "new"):
        return 400, {"error": "invalid status"}
    repo.set_listing_status(m.group(1), status)
    return 200, {"ok": True, "id": m.group(1), "status": status}


def h_listing_valuation(repo, m, q, body):
    mv = (body or {}).get("market_value")
    try:
        mv = float(mv)
    except (TypeError, ValueError):
        return 400, {"error": "numeric market_value required"}
    if not repo.get_listing(m.group(1)):
        return 404, {"error": "not found"}
    from ..valuation.valuation import set_manual_valuation
    from ..flip.engine import compute_flip
    set_manual_valuation(repo, m.group(1), mv)
    repo.update_flip(m.group(1), compute_flip(repo.get_listing(m.group(1))))
    return 200, serialize_listing(repo.get_listing(m.group(1)))


def h_search(repo, m, q, body):
    from ..index.search import hybrid_search
    filters = {k: qget(q, k) for k in ("status", "source_id", "category", "state")}
    for k in ("min_margin", "min_relevance", "max_reserve"):
        filters[k] = qget(q, k, None, float)
    results = hybrid_search(repo, qget(q, "q", ""), limit=qget(q, "limit", 50, int), filters=filters)
    return 200, {"results": [{"score": r["score"], **serialize_listing(r["listing"])} for r in results]}


def h_sources(repo, m, q, body):
    return 200, {"sources": repo.latest_health()}


def h_source_status(repo, m, q, body):
    status = (body or {}).get("status")
    if status not in ("active", "paused", "broken", "discovered_unconfigured"):
        return 400, {"error": "invalid status"}
    repo.set_source_status(m.group(1), status)
    return 200, {"ok": True}


def h_review(repo, m, q, body):
    return 200, {"review": repo.list_review()}


def h_review_resolve(repo, m, q, body):
    review_id = m.group(1)
    rec = repo.get_review(review_id)
    if not rec:
        return 404, {"error": "review not found"}
    decision = (body or {}).get("decision", "approve")
    patch = (body or {}).get("patch") or {}
    listing = repo.get_listing(rec["listing_id"])
    if listing and patch:
        from ..util import parse_date
        for k in ("title", "asset_category", "condition", "reserve_price_inr", "emd_amount_inr",
                  "emd_deadline", "auction_date", "city", "state", "seller_entity"):
            if k in patch:
                val = patch[k]
                if k in ("emd_deadline", "auction_date") and val:
                    val = parse_date(val) or val  # normalize human dates to ISO
                setattr(listing, k, val)
        listing.content_hash = listing.compute_hash()
        repo.upsert_listing(listing)
        from ..valuation.valuation import value_and_store
        from ..flip.engine import compute_flip
        value_and_store(repo, listing)
        repo.update_flip(listing.id, compute_flip(repo.get_listing(listing.id)))
    if listing:
        repo.set_listing_status(listing.id, "indexed" if decision == "approve" else "rejected")
    repo.resolve_review(review_id, decision)
    return 200, {"ok": True, "decision": decision}


def h_duplicates(repo, m, q, body):
    out = []
    for d in repo.list_duplicates():
        a, b = repo.get_listing(d.listing_id_a), repo.get_listing(d.listing_id_b)
        out.append({"id": d.id, "score": d.similarity_score,
                    "a": serialize_listing(a) if a else None,
                    "b": serialize_listing(b) if b else None})
    return 200, {"duplicates": out}


def h_calendar(repo, m, q, body):
    events = []
    for l in repo.list_listings(limit=1000):
        if l.emd_deadline:
            events.append({"type": "emd", "date": l.emd_deadline, "listing_id": l.id,
                           "title": l.title, "margin": l.estimated_margin})
        if l.auction_date:
            events.append({"type": "auction", "date": l.auction_date, "listing_id": l.id,
                           "title": l.title, "margin": l.estimated_margin})
    events.sort(key=lambda e: e["date"])
    return 200, {"events": events}


def h_alerts(repo, m, q, body):
    return 200, {"alerts": repo.recent_alerts()}


def h_run(repo, m, q, body):
    def _bg():
        try:
            from ..orchestrator.worker import run_once
            run_once()
        except Exception as e:
            log.warning("background run failed: %s", e)
    threading.Thread(target=_bg, daemon=True).start()
    return 202, {"ok": True, "message": "crawl sweep started"}


def h_buyers(repo, m, q, body):
    from ..buyers.directory import channels_for
    cat = qget(q, "category")
    crm = [{"id": b.id, "name": b.name, "buyer_type": b.buyer_type, "category": b.category,
            "city": b.city, "state": b.state, "phone": b.phone, "email": b.email,
            "website": b.website, "source": b.source, "rating": b.rating, "notes": b.notes}
           for b in repo.list_buyers(cat)]
    # Expose under both keys ("crm" and "crm_buyers") so consumers stay consistent
    # with the listing-level match_buyers() shape.
    return 200, {"category": cat, "channels": channels_for(cat) if cat else [],
                 "crm": crm, "crm_buyers": crm}


def h_listing_buyers(repo, m, q, body):
    l = repo.get_listing(m.group(1))
    if not l:
        return 404, {"error": "not found"}
    from ..buyers.directory import match_buyers
    return 200, match_buyers(repo, l)


def h_buyer_add(repo, m, q, body):
    from ..models import Buyer
    from ..util import short_hash, now_iso
    b = body or {}
    if not b.get("name"):
        return 400, {"error": "name required"}
    bid = b.get("id") or ("buy_" + short_hash("manual", b["name"], b.get("phone", ""), now_iso(), length=16))
    repo.add_buyer(Buyer(id=bid, name=b["name"], buyer_type=b.get("buyer_type", "dealer"),
                         category=b.get("category", "other"), city=b.get("city"), state=b.get("state"),
                         phone=b.get("phone"), email=b.get("email"), website=b.get("website"),
                         source=b.get("source", "manual"), rating=int(b.get("rating", 0) or 0),
                         notes=b.get("notes", "")))
    return 200, {"ok": True, "id": bid}


def h_buyer_delete(repo, m, q, body):
    repo.delete_buyer(m.group(1))
    return 200, {"ok": True}


def h_buyer_scrape(repo, m, q, body):
    from ..buyers.scraper import run_buyer_scrape
    b = body or {}
    if not b.get("url") or not b.get("category"):
        return 400, {"error": "url and category required"}
    try:
        n = run_buyer_scrape(repo, b.get("source", "directory"), b["url"], b["category"],
                             selectors=b.get("selectors"), buyer_type=b.get("buyer_type", "dealer"))
    except Exception as e:
        return 400, {"error": str(e)}
    return 200, {"ok": True, "scraped": n}


def h_watchlist(repo, m, q, body):
    return 200, {"watchlist": repo.list_watch(stage=qget(q, "stage"))}


def h_watch_upsert(repo, m, q, body):
    from ..models import WatchItem
    from ..util import short_hash, now_iso
    b = body or {}
    lid = b.get("listing_id")
    if not lid:
        return 400, {"error": "listing_id required"}
    existing = repo.get_watch(b["id"]) if b.get("id") else repo.get_watch_by_listing(lid)
    wid = existing.id if existing else ("wl_" + short_hash(lid, now_iso(), length=16))
    w = WatchItem(id=wid, listing_id=lid, stage=b.get("stage", existing.stage if existing else "watching"),
                  bid_amount_inr=b.get("bid_amount_inr", existing.bid_amount_inr if existing else None),
                  bought_price_inr=b.get("bought_price_inr", existing.bought_price_inr if existing else None),
                  extra_costs_inr=float(b.get("extra_costs_inr", existing.extra_costs_inr if existing else 0) or 0),
                  sold_price_inr=b.get("sold_price_inr", existing.sold_price_inr if existing else None),
                  sold_to_buyer_id=b.get("sold_to_buyer_id", existing.sold_to_buyer_id if existing else None),
                  notes=b.get("notes", existing.notes if existing else ""),
                  created_at=existing.created_at if existing else now_iso(), updated_at=now_iso())
    repo.upsert_watch(w)
    return 200, {"ok": True, "id": wid, "stage": w.stage}


def h_watch_delete(repo, m, q, body):
    repo.remove_watch(m.group(1))
    return 200, {"ok": True}


def h_portfolio(repo, m, q, body):
    from ..portfolio import compute_portfolio
    return 200, compute_portfolio(repo)


ROUTES = [
    ("GET", r"^/api/meta$", h_meta),
    ("GET", r"^/api/stats$", h_stats),
    ("GET", r"^/api/listings$", h_listings),
    ("GET", r"^/api/listings/([^/]+)$", h_listing_detail),
    ("POST", r"^/api/listings/([^/]+)/status$", h_listing_status),
    ("POST", r"^/api/listings/([^/]+)/valuation$", h_listing_valuation),
    ("GET", r"^/api/listings/([^/]+)/buyers$", h_listing_buyers),
    ("POST", r"^/api/compare$", h_compare),
    ("GET", r"^/api/topdeals$", h_topdeals),
    ("GET", r"^/api/search$", h_search),
    ("GET", r"^/api/sources$", h_sources),
    ("POST", r"^/api/sources/([^/]+)/status$", h_source_status),
    ("GET", r"^/api/review$", h_review),
    ("POST", r"^/api/review/([^/]+)$", h_review_resolve),
    ("GET", r"^/api/duplicates$", h_duplicates),
    ("GET", r"^/api/calendar$", h_calendar),
    ("GET", r"^/api/alerts$", h_alerts),
    ("GET", r"^/api/buyers$", h_buyers),
    ("POST", r"^/api/buyers$", h_buyer_add),
    ("POST", r"^/api/buyers/([^/]+)/delete$", h_buyer_delete),
    ("POST", r"^/api/buyers/scrape$", h_buyer_scrape),
    ("GET", r"^/api/watchlist$", h_watchlist),
    ("POST", r"^/api/watchlist$", h_watch_upsert),
    ("POST", r"^/api/watchlist/([^/]+)/delete$", h_watch_delete),
    ("GET", r"^/api/portfolio$", h_portfolio),
    ("POST", r"^/api/run$", h_run),
]
COMPILED = [(meth, re.compile(pat), fn) for meth, pat, fn in ROUTES]
DOC_RE = re.compile(r"^/api/document/([^/]+)$")
DEALSHEET_RE = re.compile(r"^/api/listings/([^/]+)/dealsheet$")


class Handler(BaseHTTPRequestHandler):
    server_version = "liqagg/0.1"

    def log_message(self, fmt, *args):  # route through structured logger, quietly
        return

    # ---- helpers ----
    def _cfg(self):
        return get_config()

    def _authed(self, query) -> bool:
        cfg = self._cfg()
        if not cfg.get("server.require_auth", False):
            return True
        token = cfg.get("server.auth_token", "")
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ") and auth[7:] == token:
            return True
        return query.get("token", [None])[0] == token

    def _send_json(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(data)

    def _send_bytes(self, status, data: bytes, ctype: str):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")
        self.end_headers()

    def do_GET(self):
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if path in ("/", "/index.html"):
            return self._serve_dashboard()
        if not self._authed(query):
            return self._send_json(401, {"error": "unauthorized"})
        dm = DOC_RE.match(path)
        if dm:
            return self._serve_document(dm.group(1))
        ds = DEALSHEET_RE.match(path)
        if ds:
            return self._serve_dealsheet(ds.group(1))
        return self._route("GET", path, query, {})

    def do_POST(self):
        parsed = urlparse(self.path)
        path, query = parsed.path, parse_qs(parsed.query)
        if not self._authed(query):
            return self._send_json(401, {"error": "unauthorized"})
        body = self._read_body()
        return self._route("POST", path, query, body)

    def _route(self, method, path, query, body):
        repo = Repo()
        for meth, rx, fn in COMPILED:
            if meth != method:
                continue
            m = rx.match(path)
            if m:
                try:
                    status, obj = fn(repo, m, query, body)
                except Exception as e:
                    log.exception("handler error on %s %s", method, path)
                    return self._send_json(500, {"error": str(e)})
                return self._send_json(status, obj)
        return self._send_json(404, {"error": "no route", "path": path})

    def _serve_dashboard(self):
        if DASHBOARD_FILE.exists():
            self._send_bytes(200, DASHBOARD_FILE.read_bytes(), "text/html; charset=utf-8")
        else:
            self._send_bytes(200, b"<h1>Dashboard not built</h1>", "text/html; charset=utf-8")

    def _serve_document(self, doc_id):
        repo = Repo()
        doc = repo.get_document(doc_id)
        if not doc or not doc.local_path or not Path(doc.local_path).exists():
            return self._send_json(404, {"error": "document not found"})
        ctype = mimetypes.guess_type(doc.local_path)[0] or "application/octet-stream"
        self._send_bytes(200, Path(doc.local_path).read_bytes(), ctype)

    def _serve_dealsheet(self, listing_id):
        from ..dealsheet import generate_dealsheet
        try:
            pdf = generate_dealsheet(Repo(), listing_id)
        except Exception as e:
            log.exception("dealsheet failed")
            return self._send_json(500, {"error": str(e)})
        if not pdf:
            return self._send_json(404, {"error": "listing not found"})
        self.send_response(200)
        self.send_header("Content-Type", "application/pdf")
        self.send_header("Content-Disposition", f'inline; filename="dealsheet_{listing_id}.pdf"')
        self.send_header("Content-Length", str(len(pdf)))
        self.end_headers()
        self.wfile.write(pdf)


def serve(host: str = None, port: int = None) -> None:
    cfg = get_config()
    host = host or cfg.get("server.host", "127.0.0.1")
    port = int(port or cfg.get("server.port", 8077))
    # Ensure DB/dirs exist before first request.
    Repo()
    httpd = ThreadingHTTPServer((host, port), Handler)
    log.info("dashboard + API on http://%s:%d", host, port)
    print(f"\n  Liquidation Aggregator running →  http://{host}:{port}\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        log.info("server stopped")
        httpd.shutdown()
