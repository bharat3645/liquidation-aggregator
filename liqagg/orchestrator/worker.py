"""Worker & scheduler (Sections 4.1, 4.3).

Single-machine stand-in for the Temporal worker fleet + Kafka consumer groups:
  * run_once  — one full sweep: sync sources -> crawl each -> drain retry jobs ->
                refresh health baselines.
  * drain_jobs — process the durable retry queue with exponential backoff.
  * run_worker — loop run_once on an interval and run discovery periodically.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Optional

from ..adapters.base import AdapterConfig, RawItem
from ..adapters.registry import get_adapter, load_adapters, sync_sources
from ..config import get_config
from ..logging_setup import get_logger
from ..repositories import Repo
from .pipeline import crawl_source, process_raw_item

log = get_logger("orchestrator.worker")


def _backoff_iso(attempts: int) -> str:
    minutes = min(2 ** attempts, 60)
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).replace(microsecond=0).isoformat()


def _raw_from_payload(payload: dict) -> Optional[RawItem]:
    raw_d = payload.get("raw") or {}
    fields = {k: raw_d.get(k) for k in
              ("source_id", "url", "external_id", "title", "text", "raw_html", "doc_urls", "metadata")
              if k in raw_d}
    if "source_id" not in fields:
        return None
    return RawItem(**fields)


def drain_jobs(repo: Repo, cfg=None, max_jobs: int = 200) -> int:
    cfg = cfg or get_config()
    processed = 0
    while processed < max_jobs:
        job = repo.claim_job()
        if not job:
            break
        processed += 1
        try:
            adapter = get_adapter(job.payload.get("adapter_source_id", job.source_id or ""))
            raw = _raw_from_payload(job.payload)
            if adapter is None or raw is None:
                repo.complete_job(job.id, stage="skipped")
                continue
            process_raw_item(repo, adapter, raw, cfg)
            repo.complete_job(job.id)
        except Exception as e:
            dead = (job.attempts + 1) >= job.max_attempts
            repo.fail_job(job.id, str(e), _backoff_iso(job.attempts + 1), dead=dead)
            log.warning("job %s failed (attempt %d)%s: %s", job.id, job.attempts + 1,
                        " [dead]" if dead else "", e)
    return processed


def _active_adapters(repo: Repo, only: Optional[list[str]] = None, region=None) -> list[AdapterConfig]:
    from ..regions import adapter_in_scope
    adapters = load_adapters()
    result = []
    for sid, ac in adapters.items():
        if only and sid not in only:
            continue
        if not adapter_in_scope(ac.region, region):
            continue
        src = repo.get_source(sid)
        if src and src.status not in ("active",):
            continue
        result.append(ac)
    return result


def run_once(cfg=None, only: Optional[list[str]] = None, reprocess: bool = False,
             repo: Optional[Repo] = None, region=None) -> dict:
    cfg = cfg or get_config()
    repo = repo or Repo()
    sync_sources(repo)
    if isinstance(region, str):
        from ..regions import resolve_region
        region = resolve_region(region, cfg=cfg)
    if region is not None:
        log.info("region-scoped run: %s (%s)", region.name, ", ".join(region.cities))

    summaries = []
    for ac in _active_adapters(repo, only, region):
        summaries.append(crawl_source(repo, ac, cfg, reprocess=reprocess, region=region))

    drained = drain_jobs(repo, cfg)

    from ..health.health import update_baselines, check_health
    update_baselines(repo, cfg)
    health = check_health(repo, cfg)

    total_new = sum(s.get("new", 0) for s in summaries)
    log.info("run_once complete: sources=%d new=%d jobs=%d", len(summaries), total_new, drained)
    return {"sources": summaries, "new_listings": total_new, "jobs_drained": drained, "health": health}


def run_worker(cfg=None, region=None) -> None:
    """Long-running loop: crawl on an interval, discover periodically."""
    cfg = cfg or get_config()
    crawl_interval = float(cfg.get("worker.crawl_interval_minutes", 60))
    discovery_hours = float(cfg.get("discovery.run_interval_hours", 24))
    repo = Repo()
    log.info("worker started: crawl every %.0f min, discovery every %.0f h", crawl_interval, discovery_hours)
    last_discovery = 0.0
    try:
        while True:
            run_once(cfg, repo=repo, region=region)
            now = time.time()
            if now - last_discovery >= discovery_hours * 3600:
                try:
                    from ..discovery.discovery import run_discovery
                    created = run_discovery(repo, cfg)
                    log.info("discovery found %d new source(s)", len(created))
                except Exception as e:
                    log.warning("discovery run failed: %s", e)
                last_discovery = now
            time.sleep(crawl_interval * 60)
    except KeyboardInterrupt:
        log.info("worker stopped")
