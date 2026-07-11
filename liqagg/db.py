"""SQLite storage layer.

This is the single-machine collapse of the reference stack's Postgres+pgvector,
MinIO, Redis and Kafka state (Sections 4, 9, 17) into one embedded database:

  * relational tables            -> the Section 17 data model
  * ``embedding`` BLOB column    -> pgvector-equivalent (cosine done in-process)
  * ``listings_fts`` FTS5 table  -> Postgres tsvector-equivalent full-text
  * ``jobs`` table               -> Temporal/Kafka-equivalent durable queue
  * ``processed_keys`` table     -> Redis dedup set / bloom filter equivalent

A repository layer (repositories.py) sits on top so the rest of the code never
touches SQL directly and a future Postgres backend is a drop-in swap.
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

SCHEMA = r"""
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sources (
    id                    TEXT PRIMARY KEY,
    name                  TEXT NOT NULL,
    tier                  TEXT,
    base_url              TEXT,
    adapter_config        TEXT,           -- JSON
    vendor_platform       TEXT,
    status                TEXT DEFAULT 'active',
    last_crawled_at       TEXT,
    last_success_at       TEXT,
    daily_listing_baseline REAL DEFAULT 0,
    created_at            TEXT
);

CREATE TABLE IF NOT EXISTS sellers (
    id             TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL,
    entity_type    TEXT,
    aliases        TEXT,                  -- JSON array
    norm_key       TEXT
);
CREATE INDEX IF NOT EXISTS idx_sellers_norm ON sellers(norm_key);

CREATE TABLE IF NOT EXISTS listings (
    id                        TEXT PRIMARY KEY,
    source_id                 TEXT,
    seller_id                 TEXT,
    external_id               TEXT,
    source_type               TEXT,
    title                     TEXT,
    asset_category            TEXT,
    specific_items            TEXT,        -- JSON array
    quantity_description      TEXT,
    condition                 TEXT,
    reserve_price_inr         REAL,
    emd_amount_inr            REAL,
    emd_deadline              TEXT,
    auction_date              TEXT,
    auction_type              TEXT,
    location_raw              TEXT,
    city                      TEXT,
    state                     TEXT,
    seller_entity             TEXT,
    contact_info              TEXT,
    contacts                  TEXT,        -- JSON array of {name,designation,phone,email,address}
    source_document_url       TEXT,
    extraction_confidence     REAL,
    relevance_score           REAL,
    relevance_reasoning       TEXT,
    estimated_market_value_inr REAL,
    estimated_margin          REAL,
    landed_cost_inr           REAL,        -- flip engine (Section: flip)
    resale_net_inr            REAL,
    net_profit_inr            REAL,
    net_multiple              REAL,
    deal_grade                TEXT,
    flags                     TEXT,        -- JSON array
    status                    TEXT DEFAULT 'new',
    content_hash              TEXT,
    embedding                 BLOB,        -- float32 vector (pgvector-equivalent)
    created_at                TEXT,
    updated_at                TEXT,
    FOREIGN KEY (source_id) REFERENCES sources(id)
);
CREATE INDEX IF NOT EXISTS idx_listings_source ON listings(source_id);
CREATE INDEX IF NOT EXISTS idx_listings_status ON listings(status);
CREATE INDEX IF NOT EXISTS idx_listings_hash ON listings(content_hash);
CREATE INDEX IF NOT EXISTS idx_listings_category ON listings(asset_category);
CREATE INDEX IF NOT EXISTS idx_listings_emd ON listings(emd_deadline);
CREATE INDEX IF NOT EXISTS idx_listings_netmult ON listings(net_multiple);
CREATE UNIQUE INDEX IF NOT EXISTS uq_listings_src_ext ON listings(source_id, external_id);

-- Buyer CRM: curated channels + your own contacts + scraped public B2B listings.
CREATE TABLE IF NOT EXISTS buyers (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    buyer_type   TEXT,                     -- refurbisher | itad | recycler | dealer | exporter | bullion | ...
    category     TEXT,                     -- asset_category this buyer wants
    city         TEXT,
    state        TEXT,
    phone        TEXT,
    email        TEXT,
    website      TEXT,
    source       TEXT,                     -- curated | indiamart | justdial | manual | ...
    rating       INTEGER DEFAULT 0,        -- your 0-5 rating
    notes        TEXT,
    created_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_buyers_category ON buyers(category);

-- Watchlist / portfolio: what you're tracking, bid on, won, and sold.
CREATE TABLE IF NOT EXISTS watchlist (
    id                TEXT PRIMARY KEY,
    listing_id        TEXT,
    stage             TEXT DEFAULT 'watching',   -- watching | bid | won | lost | sold
    bid_amount_inr    REAL,
    bought_price_inr  REAL,
    extra_costs_inr   REAL DEFAULT 0,
    sold_price_inr    REAL,
    sold_to_buyer_id  TEXT,
    notes             TEXT,
    created_at        TEXT,
    updated_at        TEXT
);
CREATE INDEX IF NOT EXISTS idx_watch_listing ON watchlist(listing_id);
CREATE INDEX IF NOT EXISTS idx_watch_stage ON watchlist(stage);

CREATE TABLE IF NOT EXISTS documents (
    id            TEXT PRIMARY KEY,
    listing_id    TEXT,
    source_id     TEXT,
    local_path    TEXT,
    url           TEXT,
    sha256        TEXT,
    ocr_text      TEXT,
    ocr_language  TEXT,
    ocr_status    TEXT DEFAULT 'pending',
    is_multi_lot  INTEGER DEFAULT 0,
    created_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_documents_listing ON documents(listing_id);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);

-- Many-to-many: one multi-lot document expands to several listings.
CREATE TABLE IF NOT EXISTS document_links (
    document_id TEXT,
    listing_id  TEXT,
    PRIMARY KEY (document_id, listing_id)
);
CREATE INDEX IF NOT EXISTS idx_doclinks_listing ON document_links(listing_id);

CREATE TABLE IF NOT EXISTS duplicate_candidates (
    id                TEXT PRIMARY KEY,
    listing_id_a      TEXT,
    listing_id_b      TEXT,
    similarity_score  REAL,
    resolution_status TEXT DEFAULT 'unresolved',
    created_at        TEXT
);

CREATE TABLE IF NOT EXISTS alerts_sent (
    id          TEXT PRIMARY KEY,
    listing_id  TEXT,
    channel     TEXT,
    rule        TEXT,
    sent_at     TEXT
);
CREATE INDEX IF NOT EXISTS idx_alerts_listing ON alerts_sent(listing_id);

CREATE TABLE IF NOT EXISTS reference_prices (
    id              TEXT PRIMARY KEY,
    item_category   TEXT,
    item_identifier TEXT,
    market_value_inr REAL,
    unit            TEXT,
    source          TEXT,
    updated_at      TEXT
);
CREATE INDEX IF NOT EXISTS idx_refprice_cat ON reference_prices(item_category);

CREATE TABLE IF NOT EXISTS review_queue (
    id          TEXT PRIMARY KEY,
    listing_id  TEXT,
    reason      TEXT,
    status      TEXT DEFAULT 'pending',
    reviewed_by TEXT,
    reviewed_at TEXT,
    created_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_review_status ON review_queue(status);

CREATE TABLE IF NOT EXISTS source_health_log (
    id            TEXT PRIMARY KEY,
    source_id     TEXT,
    checked_at    TEXT,
    listing_count INTEGER,
    error_count   INTEGER,
    status        TEXT
);
CREATE INDEX IF NOT EXISTS idx_health_source ON source_health_log(source_id);

CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    workflow     TEXT,
    stage        TEXT,
    status       TEXT DEFAULT 'pending',
    source_id    TEXT,
    listing_id   TEXT,
    attempts     INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 5,
    run_after    TEXT,
    last_error   TEXT,
    payload      TEXT,                    -- JSON
    created_at   TEXT,
    updated_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_jobs_claim ON jobs(status, run_after);

CREATE TABLE IF NOT EXISTS processed_keys (
    source_id  TEXT,
    key        TEXT,
    created_at TEXT,
    PRIMARY KEY (source_id, key)
);

CREATE TABLE IF NOT EXISTS saved_searches (
    id         TEXT PRIMARY KEY,
    name       TEXT,
    query      TEXT,
    filters    TEXT,                      -- JSON
    notify     INTEGER DEFAULT 0,
    created_at TEXT
);

-- Full-text index (Postgres tsvector-equivalent) kept in sync by repositories.
CREATE VIRTUAL TABLE IF NOT EXISTS listings_fts USING fts5(
    listing_id UNINDEXED,
    title,
    items,
    location,
    seller,
    tokenize = 'unicode61'
);
"""


class Database:
    """Thin thread-safe wrapper around a single SQLite file."""

    def __init__(self, path: str | Path):
        self.path = str(path)
        self._local = threading.local()

    def _conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 30000")
            self._local.conn = conn
        return conn

    def init_schema(self) -> None:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._conn()
        conn.executescript(SCHEMA)
        self._migrate(conn)
        conn.commit()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """Additive migrations for databases created by earlier versions
        (CREATE TABLE IF NOT EXISTS won't add new columns to old tables)."""
        cols = {r[1] for r in conn.execute("PRAGMA table_info(listings)")}
        if "contacts" not in cols:
            conn.execute("ALTER TABLE listings ADD COLUMN contacts TEXT")

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        conn = self._conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    def execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        conn = self._conn()
        cur = conn.execute(sql, tuple(params))
        conn.commit()
        return cur

    def executemany(self, sql: str, seq: Iterable[Iterable[Any]]) -> None:
        conn = self._conn()
        conn.executemany(sql, [tuple(x) for x in seq])
        conn.commit()

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self._conn().execute(sql, tuple(params)).fetchall()

    def one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        return self._conn().execute(sql, tuple(params)).fetchone()

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None


_DB: Optional[Database] = None


def get_db() -> Database:
    global _DB
    if _DB is None:
        from .config import get_config
        cfg = get_config()
        cfg.ensure_dirs()
        _DB = Database(cfg.db_path)
        _DB.init_schema()
    return _DB


def set_db(db: Database) -> None:
    global _DB
    _DB = db
