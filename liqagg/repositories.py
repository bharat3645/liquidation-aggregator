"""Repository layer — the only place that touches SQL.

Keeps the rest of the codebase storage-agnostic (Section 17 abstraction) so a
future Postgres+pgvector backend is a drop-in replacement.
"""
from __future__ import annotations

import json
import uuid
from typing import Any, Optional

import numpy as np

from .db import Database, get_db
from .models import (
    Buyer, Document, DuplicateCandidate, Job, Listing, ReferencePrice, Seller, Source, WatchItem,
)
from .util import normalize_entity, now_iso, short_hash


def _dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False)


def _loads(v: Any, default):
    if v in (None, ""):
        return default
    try:
        return json.loads(v)
    except Exception:
        return default


def _uid(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


class Repo:
    """One object exposing all persistence operations."""

    def __init__(self, db: Optional[Database] = None):
        self.db = db or get_db()

    # ----------------------------------------------------------------- sources
    def upsert_source(self, s: Source) -> None:
        self.db.execute(
            """INSERT INTO sources (id,name,tier,base_url,adapter_config,vendor_platform,
                    status,last_crawled_at,last_success_at,daily_listing_baseline,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
                    name=excluded.name, tier=excluded.tier, base_url=excluded.base_url,
                    adapter_config=excluded.adapter_config, vendor_platform=excluded.vendor_platform,
                    status=excluded.status""",
            (s.id, s.name, s.tier, s.base_url, _dumps(s.adapter_config), s.vendor_platform,
             s.status, s.last_crawled_at, s.last_success_at, s.daily_listing_baseline, s.created_at),
        )

    def get_source(self, sid: str) -> Optional[Source]:
        r = self.db.one("SELECT * FROM sources WHERE id=?", (sid,))
        return self._row_source(r) if r else None

    def list_sources(self, status: Optional[str] = None) -> list[Source]:
        if status:
            rows = self.db.query("SELECT * FROM sources WHERE status=? ORDER BY name", (status,))
        else:
            rows = self.db.query("SELECT * FROM sources ORDER BY name")
        return [self._row_source(r) for r in rows]

    def mark_source_crawled(self, sid: str, success: bool) -> None:
        ts = now_iso()
        if success:
            self.db.execute("UPDATE sources SET last_crawled_at=?, last_success_at=? WHERE id=?", (ts, ts, sid))
        else:
            self.db.execute("UPDATE sources SET last_crawled_at=? WHERE id=?", (ts, sid))

    def set_source_baseline(self, sid: str, baseline: float) -> None:
        self.db.execute("UPDATE sources SET daily_listing_baseline=? WHERE id=?", (baseline, sid))

    def set_source_status(self, sid: str, status: str) -> None:
        self.db.execute("UPDATE sources SET status=? WHERE id=?", (status, sid))

    @staticmethod
    def _row_source(r) -> Source:
        return Source(
            id=r["id"], name=r["name"], tier=r["tier"] or "unknown", base_url=r["base_url"] or "",
            adapter_config=_loads(r["adapter_config"], {}), vendor_platform=r["vendor_platform"],
            status=r["status"] or "active", last_crawled_at=r["last_crawled_at"],
            last_success_at=r["last_success_at"], daily_listing_baseline=r["daily_listing_baseline"] or 0.0,
            created_at=r["created_at"] or now_iso(),
        )

    # ----------------------------------------------------------------- sellers
    def resolve_seller(self, name: str, entity_type: str = "unknown") -> Optional[Seller]:
        key = normalize_entity(name)
        if not key:
            return None
        r = self.db.one("SELECT * FROM sellers WHERE norm_key=?", (key,))
        if r:
            return Seller(id=r["id"], canonical_name=r["canonical_name"],
                          entity_type=r["entity_type"] or "unknown", aliases=_loads(r["aliases"], []))
        return None

    def create_seller(self, canonical_name: str, entity_type: str = "unknown",
                      aliases: Optional[list[str]] = None) -> Seller:
        key = normalize_entity(canonical_name)
        sid = _uid("sel")
        self.db.execute(
            "INSERT INTO sellers (id,canonical_name,entity_type,aliases,norm_key) VALUES (?,?,?,?,?)",
            (sid, canonical_name, entity_type, _dumps(aliases or []), key),
        )
        return Seller(id=sid, canonical_name=canonical_name, entity_type=entity_type, aliases=aliases or [])

    def add_seller_alias(self, seller_id: str, alias: str) -> None:
        r = self.db.one("SELECT aliases FROM sellers WHERE id=?", (seller_id,))
        if not r:
            return
        aliases = set(_loads(r["aliases"], []))
        aliases.add(alias)
        self.db.execute("UPDATE sellers SET aliases=? WHERE id=?", (_dumps(sorted(aliases)), seller_id))

    def all_sellers(self) -> list[Seller]:
        rows = self.db.query("SELECT * FROM sellers")
        return [Seller(id=r["id"], canonical_name=r["canonical_name"],
                       entity_type=r["entity_type"] or "unknown", aliases=_loads(r["aliases"], []))
                for r in rows]

    # ---------------------------------------------------------------- listings
    def upsert_listing(self, l: Listing) -> None:
        emb = None
        with self.db.tx() as conn:
            conn.execute(
                """INSERT INTO listings (id,source_id,seller_id,external_id,source_type,title,
                        asset_category,specific_items,quantity_description,condition,reserve_price_inr,
                        emd_amount_inr,emd_deadline,auction_date,auction_type,location_raw,city,state,
                        seller_entity,contact_info,contacts,source_document_url,extraction_confidence,relevance_score,
                        relevance_reasoning,estimated_market_value_inr,estimated_margin,flags,status,
                        content_hash,embedding,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                        seller_id=excluded.seller_id, source_type=excluded.source_type, title=excluded.title,
                        asset_category=excluded.asset_category, specific_items=excluded.specific_items,
                        quantity_description=excluded.quantity_description, condition=excluded.condition,
                        reserve_price_inr=excluded.reserve_price_inr, emd_amount_inr=excluded.emd_amount_inr,
                        emd_deadline=excluded.emd_deadline, auction_date=excluded.auction_date,
                        auction_type=excluded.auction_type, location_raw=excluded.location_raw,
                        city=excluded.city, state=excluded.state, seller_entity=excluded.seller_entity,
                        contact_info=excluded.contact_info, contacts=excluded.contacts,
                        source_document_url=excluded.source_document_url,
                        extraction_confidence=excluded.extraction_confidence, relevance_score=excluded.relevance_score,
                        relevance_reasoning=excluded.relevance_reasoning,
                        estimated_market_value_inr=excluded.estimated_market_value_inr,
                        estimated_margin=excluded.estimated_margin, flags=excluded.flags,
                        status=excluded.status, content_hash=excluded.content_hash, updated_at=excluded.updated_at""",
                (l.id, l.source_id, l.seller_id, l.external_id, l.source_type, l.title, l.asset_category,
                 _dumps(l.specific_items), l.quantity_description, l.condition, l.reserve_price_inr,
                 l.emd_amount_inr, l.emd_deadline, l.auction_date, l.auction_type, l.location_raw, l.city,
                 l.state, l.seller_entity, l.contact_info, _dumps(l.contacts), l.source_document_url,
                 l.extraction_confidence,
                 l.relevance_score, l.relevance_reasoning, l.estimated_market_value_inr, l.estimated_margin,
                 _dumps(l.flags), l.status, l.content_hash, emb, l.created_at, l.updated_at),
            )
        self._reindex_fts(l)

    def set_embedding(self, listing_id: str, vec: np.ndarray) -> None:
        self.db.execute("UPDATE listings SET embedding=? WHERE id=?",
                        (np.asarray(vec, dtype=np.float32).tobytes(), listing_id))

    def update_valuation(self, listing_id: str, market_value: Optional[float], margin: Optional[float]) -> None:
        self.db.execute(
            "UPDATE listings SET estimated_market_value_inr=?, estimated_margin=?, updated_at=? WHERE id=?",
            (market_value, margin, now_iso(), listing_id),
        )

    def update_flip(self, listing_id: str, flip: Optional[dict]) -> None:
        if not flip:
            self.db.execute(
                "UPDATE listings SET landed_cost_inr=NULL, resale_net_inr=NULL, net_profit_inr=NULL, "
                "net_multiple=NULL, deal_grade=NULL WHERE id=?", (listing_id,))
            return
        self.db.execute(
            "UPDATE listings SET landed_cost_inr=?, resale_net_inr=?, net_profit_inr=?, "
            "net_multiple=?, deal_grade=?, updated_at=? WHERE id=?",
            (flip["landed_cost_inr"], flip["resale_net_inr"], flip["net_profit_inr"],
             flip["net_multiple"], flip["deal_grade"], now_iso(), listing_id))

    def set_listing_status(self, listing_id: str, status: str) -> None:
        self.db.execute("UPDATE listings SET status=?, updated_at=? WHERE id=?", (status, now_iso(), listing_id))

    def get_listing(self, listing_id: str) -> Optional[Listing]:
        r = self.db.one("SELECT * FROM listings WHERE id=?", (listing_id,))
        return self._row_listing(r) if r else None

    def find_listing_by_hash(self, content_hash: str) -> Optional[Listing]:
        r = self.db.one("SELECT * FROM listings WHERE content_hash=? LIMIT 1", (content_hash,))
        return self._row_listing(r) if r else None

    def list_listings(self, *, status: Optional[str] = None, source_id: Optional[str] = None,
                      category: Optional[str] = None, state: Optional[str] = None,
                      min_margin: Optional[float] = None, min_relevance: Optional[float] = None,
                      max_reserve: Optional[float] = None, min_net_multiple: Optional[float] = None,
                      deal_grade: Optional[str] = None, ids: Optional[list[str]] = None,
                      order_by: str = "rank", limit: int = 200, offset: int = 0) -> list[Listing]:
        clauses, params = [], []
        if status:
            clauses.append("status=?"); params.append(status)
        if source_id:
            clauses.append("source_id=?"); params.append(source_id)
        if category:
            clauses.append("asset_category=?"); params.append(category)
        if state:
            clauses.append("state=?"); params.append(state)
        if min_margin is not None:
            clauses.append("COALESCE(estimated_margin,-1) >= ?"); params.append(min_margin)
        if min_relevance is not None:
            clauses.append("COALESCE(relevance_score,0) >= ?"); params.append(min_relevance)
        if max_reserve is not None:
            clauses.append("COALESCE(reserve_price_inr,1e18) <= ?"); params.append(max_reserve)
        if min_net_multiple is not None:
            clauses.append("COALESCE(net_multiple,-1) >= ?"); params.append(min_net_multiple)
        if deal_grade:
            clauses.append("deal_grade=?"); params.append(deal_grade)
        if ids is not None:
            if not ids:
                return []
            clauses.append(f"id IN ({','.join('?' for _ in ids)})"); params.extend(ids)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        order = {
            "rank": ("(0.5*COALESCE(relevance_score,0)+0.35*MAX(COALESCE(estimated_margin,0),0)"
                     "+0.15*COALESCE(extraction_confidence,0)) DESC"),
            "recent": "updated_at DESC",
            "margin": "COALESCE(estimated_margin,-1) DESC",
            "net_profit": "COALESCE(net_profit_inr,-1e18) DESC",
            "net_multiple": "COALESCE(net_multiple,-1) DESC",
            "deadline": "COALESCE(emd_deadline,'9999') ASC",
        }.get(order_by, "updated_at DESC")
        rows = self.db.query(
            f"SELECT * FROM listings{where} ORDER BY {order} LIMIT ? OFFSET ?",
            (*params, limit, offset),
        )
        return [self._row_listing(r) for r in rows]

    def iter_embeddings(self) -> list[tuple[str, np.ndarray]]:
        rows = self.db.query("SELECT id, embedding FROM listings WHERE embedding IS NOT NULL")
        out = []
        for r in rows:
            out.append((r["id"], np.frombuffer(r["embedding"], dtype=np.float32)))
        return out

    def count_listings_for_source_since(self, source_id: str, since_iso: str) -> int:
        r = self.db.one("SELECT COUNT(*) c FROM listings WHERE source_id=? AND created_at>=?",
                        (source_id, since_iso))
        return int(r["c"]) if r else 0

    def stats(self) -> dict:
        total = self.db.one("SELECT COUNT(*) c FROM listings")["c"]
        review = self.db.one("SELECT COUNT(*) c FROM review_queue WHERE status='pending'")["c"]
        srcs = self.db.one("SELECT COUNT(*) c FROM sources")["c"]
        alerts = self.db.one("SELECT COUNT(*) c FROM alerts_sent")["c"]
        return {"listings": total, "pending_review": review, "sources": srcs, "alerts_sent": alerts}

    def _reindex_fts(self, l: Listing) -> None:
        with self.db.tx() as conn:
            conn.execute("DELETE FROM listings_fts WHERE listing_id=?", (l.id,))
            conn.execute(
                "INSERT INTO listings_fts (listing_id,title,items,location,seller) VALUES (?,?,?,?,?)",
                (l.id, l.title or "", " ".join(l.specific_items), l.location_raw or "", l.seller_entity or ""),
            )

    def search_fts(self, query: str, limit: int = 100) -> list[str]:
        # FTS5 MATCH; sanitise the query into OR-ed terms to avoid syntax errors.
        terms = [t for t in ''.join(c if c.isalnum() else ' ' for c in query).split() if len(t) > 1]
        if not terms:
            return []
        match = " OR ".join(terms)
        rows = self.db.query(
            "SELECT listing_id FROM listings_fts WHERE listings_fts MATCH ? LIMIT ?", (match, limit))
        return [r["listing_id"] for r in rows]

    @staticmethod
    def _row_listing(r) -> Listing:
        return Listing(
            id=r["id"], source_id=r["source_id"], seller_id=r["seller_id"], external_id=r["external_id"],
            source_type=r["source_type"] or "other", title=r["title"] or "",
            asset_category=r["asset_category"] or "other", specific_items=_loads(r["specific_items"], []),
            quantity_description=r["quantity_description"] or "", condition=r["condition"] or "unknown",
            reserve_price_inr=r["reserve_price_inr"], emd_amount_inr=r["emd_amount_inr"],
            emd_deadline=r["emd_deadline"], auction_date=r["auction_date"],
            auction_type=r["auction_type"] or "online", location_raw=r["location_raw"] or "",
            city=r["city"], state=r["state"], seller_entity=r["seller_entity"] or "",
            contact_info=r["contact_info"], contacts=_loads(r["contacts"], []),
            source_document_url=r["source_document_url"] or "",
            extraction_confidence=r["extraction_confidence"] or 0.0, relevance_score=r["relevance_score"] or 0.0,
            relevance_reasoning=r["relevance_reasoning"] or "",
            estimated_market_value_inr=r["estimated_market_value_inr"], estimated_margin=r["estimated_margin"],
            landed_cost_inr=r["landed_cost_inr"], resale_net_inr=r["resale_net_inr"],
            net_profit_inr=r["net_profit_inr"], net_multiple=r["net_multiple"], deal_grade=r["deal_grade"],
            flags=_loads(r["flags"], []), status=r["status"] or "new", content_hash=r["content_hash"] or "",
            created_at=r["created_at"] or now_iso(), updated_at=r["updated_at"] or now_iso(),
        )

    # --------------------------------------------------------------- documents
    def add_document(self, d: Document) -> None:
        self.db.execute(
            """INSERT INTO documents (id,listing_id,source_id,local_path,url,sha256,ocr_text,
                    ocr_language,ocr_status,is_multi_lot,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET ocr_text=excluded.ocr_text,
                    ocr_language=excluded.ocr_language, ocr_status=excluded.ocr_status,
                    is_multi_lot=excluded.is_multi_lot, listing_id=excluded.listing_id""",
            (d.id, d.listing_id, d.source_id, d.local_path, d.url, d.sha256, d.ocr_text,
             d.ocr_language, d.ocr_status, int(d.is_multi_lot), d.created_at),
        )

    def get_document(self, doc_id: str) -> Optional[Document]:
        r = self.db.one("SELECT * FROM documents WHERE id=?", (doc_id,))
        if not r:
            return None
        return Document(id=r["id"], listing_id=r["listing_id"], source_id=r["source_id"],
                        local_path=r["local_path"] or "", url=r["url"] or "", sha256=r["sha256"] or "",
                        ocr_text=r["ocr_text"] or "", ocr_language=r["ocr_language"] or "en",
                        ocr_status=r["ocr_status"] or "pending", is_multi_lot=bool(r["is_multi_lot"]),
                        created_at=r["created_at"] or now_iso())

    def document_by_sha(self, sha256: str) -> Optional[str]:
        r = self.db.one("SELECT id FROM documents WHERE sha256=? LIMIT 1", (sha256,))
        return r["id"] if r else None

    def list_documents(self, listing_id: str) -> list[Document]:
        # Union of the direct link and the many-to-many links (multi-lot docs).
        rows = self.db.query(
            "SELECT id FROM documents WHERE listing_id=? "
            "UNION SELECT document_id AS id FROM document_links WHERE listing_id=?",
            (listing_id, listing_id))
        return [d for d in (self.get_document(r["id"]) for r in rows) if d]

    def link_document(self, doc_id: str, listing_id: str) -> None:
        # Record the link in the join table (supports one doc -> many lot listings)
        # and set the primary listing_id on first link for convenience.
        self.db.execute("INSERT OR IGNORE INTO document_links (document_id, listing_id) VALUES (?,?)",
                        (doc_id, listing_id))
        self.db.execute("UPDATE documents SET listing_id=COALESCE(listing_id, ?) WHERE id=?",
                        (listing_id, doc_id))

    # ------------------------------------------------------------- duplicates
    def add_duplicate(self, a: str, b: str, score: float) -> None:
        self.db.execute(
            "INSERT INTO duplicate_candidates (id,listing_id_a,listing_id_b,similarity_score,resolution_status,created_at)"
            " VALUES (?,?,?,?,?,?)", (_uid("dup"), a, b, score, "unresolved", now_iso()))

    def list_duplicates(self, status: str = "unresolved") -> list[DuplicateCandidate]:
        rows = self.db.query("SELECT * FROM duplicate_candidates WHERE resolution_status=?", (status,))
        return [DuplicateCandidate(id=r["id"], listing_id_a=r["listing_id_a"], listing_id_b=r["listing_id_b"],
                                   similarity_score=r["similarity_score"], resolution_status=r["resolution_status"],
                                   created_at=r["created_at"]) for r in rows]

    # ------------------------------------------------------------------ alerts
    def alert_already_sent(self, listing_id: str, channel: str) -> bool:
        r = self.db.one("SELECT 1 FROM alerts_sent WHERE listing_id=? AND channel=? LIMIT 1",
                        (listing_id, channel))
        return r is not None

    def record_alert(self, listing_id: str, channel: str, rule: str) -> None:
        self.db.execute("INSERT INTO alerts_sent (id,listing_id,channel,rule,sent_at) VALUES (?,?,?,?,?)",
                        (_uid("alt"), listing_id, channel, rule, now_iso()))

    def recent_alerts(self, limit: int = 50) -> list[dict]:
        rows = self.db.query("SELECT * FROM alerts_sent ORDER BY sent_at DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # -------------------------------------------------------- reference prices
    def upsert_reference_price(self, rp: ReferencePrice) -> None:
        self.db.execute(
            """INSERT INTO reference_prices (id,item_category,item_identifier,market_value_inr,unit,source,updated_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET market_value_inr=excluded.market_value_inr,
                    unit=excluded.unit, source=excluded.source, updated_at=excluded.updated_at""",
            (rp.id, rp.item_category, rp.item_identifier, rp.market_value_inr, rp.unit, rp.source, rp.updated_at))

    def all_reference_prices(self) -> list[ReferencePrice]:
        rows = self.db.query("SELECT * FROM reference_prices")
        return [ReferencePrice(id=r["id"], item_category=r["item_category"], item_identifier=r["item_identifier"],
                               market_value_inr=r["market_value_inr"], unit=r["unit"] or "each",
                               source=r["source"] or "manual", updated_at=r["updated_at"]) for r in rows]

    # ------------------------------------------------------------ review queue
    def enqueue_review(self, listing_id: str, reason: str) -> None:
        existing = self.db.one("SELECT 1 FROM review_queue WHERE listing_id=? AND status='pending'", (listing_id,))
        if existing:
            return
        self.db.execute(
            "INSERT INTO review_queue (id,listing_id,reason,status,created_at) VALUES (?,?,?,?,?)",
            (_uid("rev"), listing_id, reason, "pending", now_iso()))

    def list_review(self, status: str = "pending") -> list[dict]:
        rows = self.db.query(
            "SELECT rq.*, l.title, l.relevance_score, l.extraction_confidence, l.estimated_margin "
            "FROM review_queue rq LEFT JOIN listings l ON l.id=rq.listing_id "
            "WHERE rq.status=? ORDER BY rq.created_at DESC", (status,))
        return [dict(r) for r in rows]

    def get_review(self, review_id: str) -> Optional[dict]:
        r = self.db.one("SELECT * FROM review_queue WHERE id=?", (review_id,))
        return dict(r) if r else None

    def resolve_review(self, review_id: str, decision: str, reviewer: str = "user") -> None:
        self.db.execute("UPDATE review_queue SET status=?, reviewed_by=?, reviewed_at=? WHERE id=?",
                        (decision, reviewer, now_iso(), review_id))

    # ------------------------------------------------------------ source health
    def log_health(self, source_id: str, listing_count: int, error_count: int, status: str) -> None:
        self.db.execute(
            "INSERT INTO source_health_log (id,source_id,checked_at,listing_count,error_count,status)"
            " VALUES (?,?,?,?,?,?)", (_uid("hl"), source_id, now_iso(), listing_count, error_count, status))

    def latest_health(self) -> list[dict]:
        rows = self.db.query(
            """SELECT s.id, s.name, s.tier, s.status AS source_status, s.last_success_at,
                      s.daily_listing_baseline,
                      (SELECT status FROM source_health_log h WHERE h.source_id=s.id
                       ORDER BY checked_at DESC LIMIT 1) AS health_status,
                      (SELECT listing_count FROM source_health_log h WHERE h.source_id=s.id
                       ORDER BY checked_at DESC LIMIT 1) AS last_count
               FROM sources s ORDER BY s.name""")
        return [dict(r) for r in rows]

    # -------------------------------------------------------------------- jobs
    def enqueue_job(self, j: Job) -> str:
        self.db.execute(
            """INSERT INTO jobs (id,workflow,stage,status,source_id,listing_id,attempts,max_attempts,
                    run_after,last_error,payload,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (j.id, j.workflow, j.stage, j.status, j.source_id, j.listing_id, j.attempts, j.max_attempts,
             j.run_after, j.last_error, _dumps(j.payload), j.created_at, j.updated_at))
        return j.id

    def claim_job(self) -> Optional[Job]:
        with self.db.tx() as conn:
            r = conn.execute(
                "SELECT * FROM jobs WHERE status='pending' AND run_after<=? ORDER BY run_after LIMIT 1",
                (now_iso(),)).fetchone()
            if not r:
                return None
            conn.execute("UPDATE jobs SET status='running', updated_at=? WHERE id=?", (now_iso(), r["id"]))
        return self._row_job(r)

    def complete_job(self, job_id: str, stage: str = "done") -> None:
        self.db.execute("UPDATE jobs SET status='done', stage=?, updated_at=? WHERE id=?",
                        (stage, now_iso(), job_id))

    def fail_job(self, job_id: str, error: str, backoff_run_after: str, dead: bool = False) -> None:
        status = "dead" if dead else "pending"
        self.db.execute(
            "UPDATE jobs SET status=?, attempts=attempts+1, last_error=?, run_after=?, updated_at=? WHERE id=?",
            (status, error[:1000], backoff_run_after, now_iso(), job_id))

    def pending_job_count(self) -> int:
        r = self.db.one("SELECT COUNT(*) c FROM jobs WHERE status IN ('pending','running')")
        return int(r["c"]) if r else 0

    @staticmethod
    def _row_job(r) -> Job:
        return Job(id=r["id"], workflow=r["workflow"], stage=r["stage"], status=r["status"],
                   source_id=r["source_id"], listing_id=r["listing_id"], attempts=r["attempts"],
                   max_attempts=r["max_attempts"], run_after=r["run_after"], last_error=r["last_error"] or "",
                   payload=_loads(r["payload"], {}), created_at=r["created_at"], updated_at=r["updated_at"])

    # -------------------------------------------------------- processed keys
    def seen_key(self, source_id: str, key: str) -> bool:
        return self.db.one("SELECT 1 FROM processed_keys WHERE source_id=? AND key=?",
                           (source_id, key)) is not None

    def mark_key(self, source_id: str, key: str) -> None:
        try:
            self.db.execute("INSERT OR IGNORE INTO processed_keys (source_id,key,created_at) VALUES (?,?,?)",
                            (source_id, key, now_iso()))
        except Exception:
            pass

    # ---------------------------------------------------------- saved searches
    def add_saved_search(self, name: str, query: str, filters: dict, notify: bool = False) -> str:
        sid = _uid("ss")
        self.db.execute("INSERT INTO saved_searches (id,name,query,filters,notify,created_at) VALUES (?,?,?,?,?,?)",
                        (sid, name, query, _dumps(filters), int(notify), now_iso()))
        return sid

    def list_saved_searches(self) -> list[dict]:
        rows = self.db.query("SELECT * FROM saved_searches ORDER BY created_at DESC")
        out = []
        for r in rows:
            d = dict(r); d["filters"] = _loads(r["filters"], {}); d["notify"] = bool(r["notify"])
            out.append(d)
        return out

    # ------------------------------------------------------------------ buyers
    def add_buyer(self, b: Buyer) -> None:
        self.db.execute(
            """INSERT INTO buyers (id,name,buyer_type,category,city,state,phone,email,website,source,rating,notes,created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET name=excluded.name, buyer_type=excluded.buyer_type,
                    category=excluded.category, city=excluded.city, state=excluded.state,
                    phone=excluded.phone, email=excluded.email, website=excluded.website,
                    source=excluded.source, rating=excluded.rating, notes=excluded.notes""",
            (b.id, b.name, b.buyer_type, b.category, b.city, b.state, b.phone, b.email, b.website,
             b.source, b.rating, b.notes, b.created_at))

    def get_buyer(self, bid: str) -> Optional[Buyer]:
        r = self.db.one("SELECT * FROM buyers WHERE id=?", (bid,))
        return self._row_buyer(r) if r else None

    def list_buyers(self, category: Optional[str] = None) -> list[Buyer]:
        if category:
            rows = self.db.query("SELECT * FROM buyers WHERE category=? ORDER BY rating DESC, name", (category,))
        else:
            rows = self.db.query("SELECT * FROM buyers ORDER BY category, rating DESC, name")
        return [self._row_buyer(r) for r in rows]

    def delete_buyer(self, bid: str) -> None:
        self.db.execute("DELETE FROM buyers WHERE id=?", (bid,))

    def count_buyers(self) -> int:
        r = self.db.one("SELECT COUNT(*) c FROM buyers")
        return int(r["c"]) if r else 0

    @staticmethod
    def _row_buyer(r) -> Buyer:
        return Buyer(id=r["id"], name=r["name"], buyer_type=r["buyer_type"] or "dealer",
                     category=r["category"] or "other", city=r["city"], state=r["state"],
                     phone=r["phone"], email=r["email"], website=r["website"],
                     source=r["source"] or "curated", rating=r["rating"] or 0, notes=r["notes"] or "",
                     created_at=r["created_at"] or now_iso())

    # --------------------------------------------------------------- watchlist
    def upsert_watch(self, w: WatchItem) -> None:
        self.db.execute(
            """INSERT INTO watchlist (id,listing_id,stage,bid_amount_inr,bought_price_inr,extra_costs_inr,
                    sold_price_inr,sold_to_buyer_id,notes,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET stage=excluded.stage, bid_amount_inr=excluded.bid_amount_inr,
                    bought_price_inr=excluded.bought_price_inr, extra_costs_inr=excluded.extra_costs_inr,
                    sold_price_inr=excluded.sold_price_inr, sold_to_buyer_id=excluded.sold_to_buyer_id,
                    notes=excluded.notes, updated_at=excluded.updated_at""",
            (w.id, w.listing_id, w.stage, w.bid_amount_inr, w.bought_price_inr, w.extra_costs_inr,
             w.sold_price_inr, w.sold_to_buyer_id, w.notes, w.created_at, w.updated_at))

    def get_watch(self, wid: str) -> Optional[WatchItem]:
        r = self.db.one("SELECT * FROM watchlist WHERE id=?", (wid,))
        return self._row_watch(r) if r else None

    def get_watch_by_listing(self, listing_id: str) -> Optional[WatchItem]:
        r = self.db.one("SELECT * FROM watchlist WHERE listing_id=? ORDER BY created_at DESC LIMIT 1", (listing_id,))
        return self._row_watch(r) if r else None

    def list_watch(self, stage: Optional[str] = None) -> list[dict]:
        base = ("SELECT w.*, l.title, l.asset_category, l.reserve_price_inr, l.estimated_market_value_inr, "
                "l.net_multiple, l.deal_grade FROM watchlist w LEFT JOIN listings l ON l.id=w.listing_id ")
        if stage:
            rows = self.db.query(base + "WHERE w.stage=? ORDER BY w.updated_at DESC", (stage,))
        else:
            rows = self.db.query(base + "ORDER BY w.updated_at DESC")
        return [dict(r) for r in rows]

    def remove_watch(self, wid: str) -> None:
        self.db.execute("DELETE FROM watchlist WHERE id=?", (wid,))

    @staticmethod
    def _row_watch(r) -> WatchItem:
        return WatchItem(id=r["id"], listing_id=r["listing_id"], stage=r["stage"] or "watching",
                         bid_amount_inr=r["bid_amount_inr"], bought_price_inr=r["bought_price_inr"],
                         extra_costs_inr=r["extra_costs_inr"] or 0.0, sold_price_inr=r["sold_price_inr"],
                         sold_to_buyer_id=r["sold_to_buyer_id"], notes=r["notes"] or "",
                         created_at=r["created_at"] or now_iso(), updated_at=r["updated_at"] or now_iso())
