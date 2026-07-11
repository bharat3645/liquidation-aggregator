"""Domain models (stdlib dataclasses — no pydantic dependency).

The central record is ``Listing``, which is a 1:1 realisation of the full
extraction schema in Section 7.1 of the architecture, plus the valuation and
bookkeeping fields from the Section 17 data model.
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import Any, Optional

from .util import content_hash, now_iso, short_hash

# ---------------------------------------------------------------------------
# Controlled vocabularies (Section 7.1)
# ---------------------------------------------------------------------------
SOURCE_TYPES = [
    "national_eproc", "bank_sarfaesi", "drt", "state_eproc",
    "municipal", "psu_disposal", "court",
]
ASSET_CATEGORIES = [
    "it_hardware", "precious_metal", "industrial_machinery", "vehicle",
    "real_estate", "scrap_metal", "e_waste", "other",
]
CONDITIONS = ["new", "used_working", "used_non_working", "scrap", "unknown"]
AUCTION_TYPES = ["online", "offline", "hybrid"]
LISTING_STATUSES = [
    "new", "indexed", "needs_review", "approved", "rejected", "shelved", "duplicate",
]

# The JSON schema handed to the LLM (Instructor/Outlines-style enforcement, 7.2).
LISTING_LLM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "asset_category": {"type": "string", "enum": ASSET_CATEGORIES},
        "specific_items": {"type": "array", "items": {"type": "string"}},
        "quantity_description": {"type": "string"},
        "condition": {"type": "string", "enum": CONDITIONS},
        "reserve_price_inr": {"type": ["number", "null"]},
        "emd_amount_inr": {"type": ["number", "null"]},
        "emd_deadline": {"type": ["string", "null"]},
        "auction_date": {"type": ["string", "null"]},
        "auction_type": {"type": "string", "enum": AUCTION_TYPES},
        "location": {
            "type": "object",
            "properties": {
                "raw_text": {"type": "string"},
                "city": {"type": ["string", "null"]},
                "state": {"type": ["string", "null"]},
            },
        },
        "seller_entity": {"type": "string"},
        "contact_info": {"type": ["string", "null"]},
        "contacts": {  # resource/nodal persons named in the notice
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": ["string", "null"]},
                    "designation": {"type": ["string", "null"]},
                    "phone": {"type": ["string", "null"]},
                    "email": {"type": ["string", "null"]},
                    "address": {"type": ["string", "null"]},
                },
            },
        },
        "extraction_confidence": {"type": "number"},
        "relevance_score": {"type": "number"},
        "relevance_reasoning": {"type": "string"},
        "flags": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["title", "asset_category", "specific_items", "extraction_confidence"],
}


@dataclass
class Source:
    id: str
    name: str
    tier: str = "unknown"                 # national_eproc, bank_sarfaesi, ...
    base_url: str = ""
    adapter_config: dict = field(default_factory=dict)
    vendor_platform: Optional[str] = None
    status: str = "active"                # active | paused | discovered_unconfigured | broken
    last_crawled_at: Optional[str] = None
    last_success_at: Optional[str] = None
    daily_listing_baseline: float = 0.0
    created_at: str = field(default_factory=now_iso)


@dataclass
class Seller:
    id: str
    canonical_name: str
    entity_type: str = "unknown"          # bank | psu | nbfc | court | govt | company
    aliases: list[str] = field(default_factory=list)


@dataclass
class Listing:
    # Identity / provenance
    id: str
    source_id: str
    external_id: Optional[str] = None
    source_type: str = "other"
    seller_id: Optional[str] = None

    # Section 7.1 extracted fields
    title: str = ""
    asset_category: str = "other"
    specific_items: list[str] = field(default_factory=list)
    quantity_description: str = ""
    condition: str = "unknown"
    reserve_price_inr: Optional[float] = None
    emd_amount_inr: Optional[float] = None
    emd_deadline: Optional[str] = None
    auction_date: Optional[str] = None
    auction_type: str = "online"
    location_raw: str = ""
    city: Optional[str] = None
    state: Optional[str] = None
    seller_entity: str = ""
    contact_info: Optional[str] = None
    contacts: list[dict] = field(default_factory=list)   # [{name,designation,phone,email,address}]
    source_document_url: str = ""
    extraction_confidence: float = 0.0
    relevance_score: float = 0.0
    relevance_reasoning: str = ""
    flags: list[str] = field(default_factory=list)

    # Valuation (Section 10)
    estimated_market_value_inr: Optional[float] = None
    estimated_margin: Optional[float] = None

    # Flip economics (net of all costs)
    landed_cost_inr: Optional[float] = None
    resale_net_inr: Optional[float] = None
    net_profit_inr: Optional[float] = None
    net_multiple: Optional[float] = None
    deal_grade: Optional[str] = None

    # Bookkeeping
    status: str = "new"
    content_hash: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

    def compute_hash(self) -> str:
        """Stable cross-source content hash (Section 8.2).

        Keys off structured fields that survive re-wording across mirror sites
        (seller + auction date + reserve + category + place) rather than the free
        text, so the same auction listed on a bank site and on MSTC collides.
        """
        from .util import normalize_entity
        return content_hash(
            normalize_entity(self.seller_entity or ""),
            (self.auction_date or "")[:10],
            "" if self.reserve_price_inr is None else round(float(self.reserve_price_inr)),
            self.asset_category,
            (self.city or self.state or "").lower().strip(),
        )

    def ranking_score(self, w_rel=0.5, w_margin=0.35, w_conf=0.15) -> float:
        """Confidence-weighted default sort (Section 10)."""
        margin = self.estimated_margin if self.estimated_margin is not None else 0.0
        margin = max(0.0, min(margin, 1.0))
        return (
            w_rel * (self.relevance_score or 0.0)
            + w_margin * margin
            + w_conf * (self.extraction_confidence or 0.0)
        )


@dataclass
class Document:
    id: str
    listing_id: Optional[str]
    source_id: str
    local_path: str = ""                  # local doc store (MinIO-equivalent)
    url: str = ""
    sha256: str = ""
    ocr_text: str = ""
    ocr_language: str = "en"
    ocr_status: str = "pending"           # pending | done | failed | skipped
    is_multi_lot: bool = False
    created_at: str = field(default_factory=now_iso)


@dataclass
class DuplicateCandidate:
    id: str
    listing_id_a: str
    listing_id_b: str
    similarity_score: float
    resolution_status: str = "unresolved"  # unresolved | confirmed | rejected
    created_at: str = field(default_factory=now_iso)


@dataclass
class ReferencePrice:
    id: str
    item_category: str
    item_identifier: str
    market_value_inr: float
    unit: str = "each"
    source: str = "manual"
    updated_at: str = field(default_factory=now_iso)


@dataclass
class Buyer:
    id: str
    name: str
    buyer_type: str = "dealer"            # refurbisher | itad | recycler | dealer | exporter | bullion
    category: str = "other"              # asset_category this buyer wants
    city: Optional[str] = None
    state: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    source: str = "curated"              # curated | indiamart | justdial | manual
    rating: int = 0
    notes: str = ""
    created_at: str = field(default_factory=now_iso)


@dataclass
class WatchItem:
    id: str
    listing_id: str
    stage: str = "watching"              # watching | bid | won | lost | sold
    bid_amount_inr: Optional[float] = None
    bought_price_inr: Optional[float] = None
    extra_costs_inr: float = 0.0
    sold_price_inr: Optional[float] = None
    sold_to_buyer_id: Optional[str] = None
    notes: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass
class Job:
    id: str
    workflow: str                         # crawl_source | process_document
    stage: str                            # fetch | ocr | extract | persist | index | value | alert | done
    status: str = "pending"               # pending | running | done | failed | dead
    source_id: Optional[str] = None
    listing_id: Optional[str] = None
    attempts: int = 0
    max_attempts: int = 5
    run_after: str = field(default_factory=now_iso)
    last_error: str = ""
    payload: dict = field(default_factory=dict)
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


def new_listing_id(source_id: str, external_id: str, seed: str = "") -> str:
    return "lst_" + short_hash(source_id, external_id, seed, length=20)


def asdict(obj: Any) -> dict:
    return dataclasses.asdict(obj)
