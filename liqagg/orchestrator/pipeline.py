"""Per-listing pipeline (Section 4.1).

The reference design runs schedule->fetch->OCR->extract->store->index->alert as a
durable Temporal workflow per listing. On a single machine we run the same stages
in-process, made safe by two idempotency guarantees:

  * upserts key off a deterministic id (source_id, external_id) and content hash,
    so re-scraping never duplicates;
  * ``alerts_sent`` dedup means re-processing never re-fires an alert.

Items that raise are enqueued into the ``jobs`` table for retry with backoff
(the single-machine stand-in for Temporal's automatic retries).
"""
from __future__ import annotations

from typing import Optional

from ..adapters.base import AdapterConfig, RawItem
from ..config import get_config
from ..logging_setup import get_logger
from ..models import Document, Listing, new_listing_id
from ..util import now_iso, short_hash
from ..crawl.fetcher import acquire_document
from ..ocr.engine import ocr_document
from ..extract.pipeline import extract_listings
from ..dedup.dedup import resolve_seller, hash_dedup, semantic_dedup
from ..index.embeddings import embed_listing
from ..valuation.valuation import value_and_store
from ..flip.engine import compute_flip
from ..alerting.alerts import process_listing_alert

log = get_logger("orchestrator.pipeline")

_ROUTE_TO_STATUS = {"approved": "indexed", "needs_review": "needs_review", "shelved": "shelved"}
_ALERTABLE = {"indexed", "needs_review"}


def _gather_text(repo, adapter: AdapterConfig, raw: RawItem) -> tuple[str, list[Document], bool]:
    """Acquire + OCR all documents for a raw item; return (text, docs, multi_lot_hint)."""
    parts: list[str] = []
    if raw.text:
        parts.append(raw.text)
    docs: list[Document] = []
    multi_hint = False
    for doc_url in raw.doc_urls:
        meta = acquire_document(doc_url, adapter.source_id)
        if not meta:
            continue
        doc_id = "doc_" + short_hash(meta["sha256"], length=20)
        res = ocr_document(meta["local_path"])
        multi_hint = multi_hint or res.is_multi_lot
        doc = Document(id=doc_id, listing_id=None, source_id=adapter.source_id,
                       local_path=meta["local_path"], url=doc_url, sha256=meta["sha256"],
                       ocr_text=res.text, ocr_language=res.language, ocr_status=res.status,
                       is_multi_lot=res.is_multi_lot, created_at=now_iso())
        repo.add_document(doc)
        docs.append(doc)
        if res.text:
            parts.append(res.text)
    return ("\n\n".join(parts).strip(), docs, multi_hint)


def _pick_source_url(raw: RawItem) -> str:
    for u in raw.doc_urls:
        if u.startswith("http"):
            return u
    if raw.url.startswith("http"):
        return raw.url
    return raw.doc_urls[0] if raw.doc_urls else raw.url


def process_raw_item(repo, adapter: AdapterConfig, raw: RawItem, cfg=None, region=None) -> list[Listing]:
    cfg = cfg or get_config()
    raw.ensure_external_id()

    text, docs, multi_hint = _gather_text(repo, adapter, raw)
    if not text:
        log.info("no text for item %s/%s; skipping", adapter.source_id, raw.external_id)
        return []

    context = {"title": raw.title, "source_type": adapter.source_type, "url": raw.url,
               "deep": region is not None}
    records = extract_listings(text, context, cfg)
    if multi_hint and len(records) == 1:
        records[0].setdefault("flags", []).append("multiple_lots_combined")

    out: list[Listing] = []
    multi = len(records) > 1
    for idx, rec in enumerate(records):
        ext_id = raw.external_id if not multi else f"{raw.external_id}#{idx}"
        lid = new_listing_id(adapter.source_id, ext_id)
        route = rec.get("_route", "needs_review")
        status = _ROUTE_TO_STATUS.get(route, "needs_review")

        listing = Listing(
            id=lid, source_id=adapter.source_id, external_id=ext_id,
            source_type=adapter.source_type, title=rec["title"], asset_category=rec["asset_category"],
            specific_items=rec["specific_items"], quantity_description=rec["quantity_description"],
            condition=rec["condition"], reserve_price_inr=rec["reserve_price_inr"],
            emd_amount_inr=rec["emd_amount_inr"], emd_deadline=rec["emd_deadline"],
            auction_date=rec["auction_date"], auction_type=rec["auction_type"],
            location_raw=rec["location_raw"], city=rec["city"], state=rec["state"],
            seller_entity=rec["seller_entity"], contact_info=rec["contact_info"],
            contacts=rec.get("contacts", []),
            source_document_url=_pick_source_url(raw), extraction_confidence=rec["extraction_confidence"],
            relevance_score=rec["relevance_score"], relevance_reasoning=rec["relevance_reasoning"],
            flags=rec["flags"], status=status, created_at=now_iso(), updated_at=now_iso(),
        )
        listing.content_hash = listing.compute_hash()

        # Entity resolution (Section 8.4)
        listing.seller_id = resolve_seller(repo, listing.seller_entity)

        # Cross-source hash dedup (Section 8.2)
        mirror = hash_dedup(repo, listing)
        if mirror:
            listing.status = "duplicate"
            if "possible_duplicate" not in listing.flags:
                listing.flags.append("possible_duplicate")

        # Region scoping: keep the feed focused — store out-of-region listings
        # but shelve them (no review queue entry, no alert).
        if (region is not None and listing.status != "duplicate"
                and cfg.get("region_mode.shelve_out_of_region", True)
                and not region.matches_listing(listing)):
            listing.status = "shelved"
            if "out_of_region" not in listing.flags:
                listing.flags.append("out_of_region")

        repo.upsert_listing(listing)
        for d in docs:
            repo.link_document(d.id, lid)

        # Index (embedding) — pgvector-equivalent
        try:
            vec = embed_listing(listing)
            repo.set_embedding(lid, vec)
        except Exception as e:
            log.warning("embedding failed for %s: %s", lid, e)
            vec = None

        # Semantic dedup after we have an embedding (Section 8.3)
        if listing.status != "duplicate" and vec is not None:
            flagged = semantic_dedup(repo, listing, vec)
            if flagged and "possible_duplicate" not in listing.flags:
                listing.flags.append("possible_duplicate")
                repo.upsert_listing(listing)

        # Valuation (Section 10)
        value_and_store(repo, listing)
        listing = repo.get_listing(lid) or listing

        # Flip economics: net profit after all costs
        repo.update_flip(lid, compute_flip(listing, cfg))
        listing = repo.get_listing(lid) or listing

        # Human-review routing (Section 7.3)
        if listing.status == "needs_review":
            repo.enqueue_review(lid, f"extraction_confidence={listing.extraction_confidence:.2f}")

        # Alerting (Section 11)
        if listing.status in _ALERTABLE:
            process_listing_alert(repo, listing, cfg)

        out.append(listing)

    repo.mark_key(adapter.source_id, raw.dedup_key())
    return out


def crawl_source(repo, adapter: AdapterConfig, cfg=None, reprocess: bool = False, region=None) -> dict:
    """Crawl one source end-to-end. Returns a summary dict."""
    cfg = cfg or get_config()
    from ..crawl.fetcher import crawl as fetch_crawl
    from ..health.health import record_crawl_result

    # Region-scoped runs go deeper on paginated strategies.
    pages_boost = int(cfg.get("region_mode.pages_multiplier", 3)) if region is not None else 1

    found = new = errors = 0
    try:
        items = fetch_crawl(adapter, pages_boost=pages_boost)
    except Exception as e:
        log.exception("fetch failed for %s", adapter.source_id)
        repo.mark_source_crawled(adapter.source_id, success=False)
        record_crawl_result(repo, adapter.source_id, 0, 1)
        return {"source_id": adapter.source_id, "found": 0, "new": 0, "errors": 1, "error": str(e)}

    found = len(items)
    for raw in items:
        raw.ensure_external_id()
        if not reprocess and repo.seen_key(adapter.source_id, raw.dedup_key()):
            continue
        try:
            produced = process_raw_item(repo, adapter, raw, cfg, region=region)
            new += len(produced)
        except Exception as e:
            errors += 1
            log.exception("item processing failed; enqueuing retry: %s", e)
            _enqueue_retry(repo, adapter, raw, str(e))

    repo.mark_source_crawled(adapter.source_id, success=(errors == 0))
    record_crawl_result(repo, adapter.source_id, new, errors)
    log.info("crawled %s: found=%d new=%d errors=%d", adapter.source_id, found, new, errors)
    return {"source_id": adapter.source_id, "found": found, "new": new, "errors": errors}


def _enqueue_retry(repo, adapter: AdapterConfig, raw: RawItem, error: str) -> None:
    from ..models import Job
    import dataclasses
    payload = {"adapter_source_id": adapter.source_id, "raw": dataclasses.asdict(raw)}
    job = Job(id="job_" + short_hash(adapter.source_id, raw.dedup_key(), now_iso(), length=20),
              workflow="process_item", stage="extract", status="pending",
              source_id=adapter.source_id, last_error=error, payload=payload)
    repo.enqueue_job(job)
