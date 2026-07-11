"""Source health monitoring (Sections 3 principle #3, and 14).

Government portals redesign without notice and the value proposition dies quietly
if you don't notice. Health is a first-class subsystem: rolling per-source
baselines, degradation/staleness detection, and a health log the dashboard reads.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ..config import get_config
from ..logging_setup import get_logger

log = get_logger("health")


def _iso_days_ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()


def update_baselines(repo, cfg=None) -> int:
    """Recompute each source's rolling daily-listing baseline."""
    cfg = cfg or get_config()
    window = float(cfg.get("health.baseline_window_days", 14))
    since = _iso_days_ago(window)
    n = 0
    for s in repo.list_sources():
        count = repo.count_listings_for_source_since(s.id, since)
        baseline = count / window if window else 0.0
        repo.set_source_baseline(s.id, round(baseline, 3))
        n += 1
    return n


def _staleness_days(last_success_at: str | None) -> float | None:
    if not last_success_at:
        return None
    try:
        dt = datetime.fromisoformat(last_success_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
    except Exception:
        return None


def check_health(repo, cfg=None) -> list[dict]:
    """Check each source, log status, return per-source health snapshots."""
    cfg = cfg or get_config()
    degrade_ratio = float(cfg.get("health.degrade_ratio", 0.4))
    since_24h = _iso_days_ago(1)
    out = []
    for s in repo.list_sources():
        if s.status == "discovered_unconfigured":
            continue
        last24 = repo.count_listings_for_source_since(s.id, since_24h)
        baseline = s.daily_listing_baseline or 0.0
        stale = _staleness_days(s.last_success_at)

        if baseline <= 0:
            status = "no_baseline"
        elif last24 < baseline * degrade_ratio:
            status = "degraded"
        else:
            status = "healthy"
        if stale is not None and stale > 3 and status != "degraded":
            status = "stale"

        repo.log_health(s.id, last24, 0, status)
        snapshot = {"source_id": s.id, "name": s.name, "status": status,
                    "last24": last24, "baseline": round(baseline, 2),
                    "stale_days": round(stale, 1) if stale is not None else None}
        out.append(snapshot)
        if status in ("degraded", "stale"):
            log.warning("source health %s: %s (24h=%s baseline=%.2f)", s.name, status, last24, baseline)
    return out


def record_crawl_result(repo, source_id: str, listing_count: int, error_count: int) -> None:
    """Log the outcome of a single crawl for the health timeline."""
    status = "healthy" if error_count == 0 and listing_count > 0 else (
        "error" if error_count else "empty")
    repo.log_health(source_id, listing_count, error_count, status)
