#!/usr/bin/env python3
"""Liquidation & Tender Aggregator — command-line entrypoint.

Usage:
  python manage.py init                 # create DB, register sources, seed prices
  python manage.py seed-demo            # init + crawl the bundled sample sources
  python manage.py run-once [--source ID] [--region delhi | --city Noida] [--reprocess]
  python manage.py worker [--region delhi]  # run the crawl+process loop forever
  python manage.py top-deals --region delhi [--limit 10] [--pdf]
  python manage.py serve [--host H] [--port P]
  python manage.py discover             # crawl discovery seed pages for new sources
  python manage.py health               # print per-source health
  python manage.py sources              # list configured sources
  python manage.py stats                # print counts
  python manage.py reset [--yes]        # delete the database
"""
from __future__ import annotations

import argparse
import sys

from liqagg.config import get_config
from liqagg.logging_setup import setup_logging


def _repo():
    from liqagg.repositories import Repo
    return Repo()


def cmd_init(args):
    from liqagg.adapters.registry import sync_sources
    from liqagg.valuation.reference_prices import seed_reference_prices
    from liqagg.buyers.directory import seed_buyers
    repo = _repo()
    n_src = sync_sources(repo)
    n_price = seed_reference_prices(repo)
    n_buy = seed_buyers(repo)
    print(f"Initialized DB at {get_config().db_path}")
    print(f"  sources registered: {n_src}")
    print(f"  reference prices seeded: {n_price}")
    print(f"  buyer channels seeded: {n_buy}")


def cmd_seed_demo(args):
    cmd_init(args)
    from liqagg.orchestrator.worker import run_once
    from liqagg.buyers.scraper import run_buyer_scrape
    print("\nCrawling bundled sample sources…")
    summary = run_once()
    _print_run(summary)
    try:
        n = run_buyer_scrape(_repo(), "sample", "samples/buyers/sample_directory.html",
                             "it_hardware", buyer_type="dealer")
        print(f"  demo buyers scraped: {n}")
    except Exception as e:
        print(f"  (buyer sample scrape skipped: {e})")
    print("\nDone. Start the dashboard with:  python manage.py serve")


def _region_from_args(args):
    from liqagg.regions import resolve_region
    try:
        return resolve_region(getattr(args, "region", None), getattr(args, "city", None))
    except ValueError as e:
        print(f"error: {e}")
        sys.exit(2)


def cmd_run_once(args):
    from liqagg.adapters.registry import sync_sources
    from liqagg.valuation.reference_prices import seed_reference_prices
    from liqagg.orchestrator.worker import run_once
    repo = _repo()
    sync_sources(repo)
    seed_reference_prices(repo)
    region = _region_from_args(args)
    if region:
        print(f"Scoped to {region.name}: {', '.join(region.cities)} (deeper crawl + contact extraction; "
              f"out-of-region listings shelved)")
    only = [args.source] if args.source else None
    summary = run_once(only=only, reprocess=args.reprocess, region=region)
    _print_run(summary)
    if region:
        print(f"\nNext:  python manage.py top-deals --region {region.id}   (or open the dashboard and "
              f"pick the region filter)")


def cmd_worker(args):
    from liqagg.orchestrator.worker import run_worker
    region = _region_from_args(args)
    scope = f" [scoped: {region.name}]" if region else ""
    print(f"Starting worker loop{scope} (Ctrl-C to stop)…")
    run_worker(region=region)


def cmd_top_deals(args):
    from liqagg.reports import top_deals, generate_top_deals_pdf, format_contact
    repo = _repo()
    region = _region_from_args(args)
    deals = top_deals(repo, region, limit=args.limit)
    scope = region.name if region else "all regions"
    print(f"\n=== Top deals — {scope} ===")
    if not deals:
        print("  (none yet — run a crawl first, e.g.  python manage.py run-once"
              + (f" --region {region.id}" if region else "") + ")")
    for i, l in enumerate(deals, 1):
        nm = f"{l.net_multiple:.2f}x" if l.net_multiple is not None else "  n/a"
        np_ = f"₹{l.net_profit_inr:,.0f}" if l.net_profit_inr is not None else "n/a"
        rp = f"₹{l.reserve_price_inr:,.0f}" if l.reserve_price_inr else "n/a"
        dl = (l.emd_deadline or "no deadline")[:10]
        print(f"\n  #{i} [{l.deal_grade or '?'}] {l.title[:78]}")
        print(f"      net {nm} | profit {np_} | reserve {rp} | EMD by {dl} | {l.city or l.state or 'n/a'}")
        for c in (l.contacts or [])[:2]:
            print(f"      contact: {format_contact(c)}" + (f" — {c['address']}" if c.get("address") else ""))
    if args.pdf and (deals or args.force_pdf):
        out = args.out or f"top_deals_{(region.id if region else 'all')}.pdf"
        with open(out, "wb") as fh:
            fh.write(generate_top_deals_pdf(repo, region, limit=args.limit))
        print(f"\nPDF written: {out}")


def cmd_serve(args):
    from liqagg.server.app import serve
    serve(host=args.host, port=args.port)


def cmd_discover(args):
    from liqagg.discovery.discovery import run_discovery
    created = run_discovery(_repo())
    print(f"Discovered {len(created)} new source(s):")
    for c in created:
        print(f"  {c['domain']}  vendor={c['vendor']}  adapter_generated={c['adapter_generated']}")
    if not created:
        print("  (none — seeds may be unreachable or already known)")


def cmd_health(args):
    from liqagg.health.health import update_baselines, check_health
    repo = _repo()
    update_baselines(repo)
    for h in check_health(repo):
        print(f"  {h['status']:12} {h['name']:40} 24h={h['last24']} baseline={h['baseline']}")


def cmd_sources(args):
    for s in _repo().list_sources():
        region = (s.adapter_config or {}).get("region") or ""
        rtag = f" ⌂{region}" if region else ""
        print(f"  [{s.status:22}] {s.id:26} {s.tier:16} {s.name}{rtag}")


def cmd_stats(args):
    import json
    print(json.dumps(_repo().stats(), indent=2))


def cmd_reset(args):
    cfg = get_config()
    if not args.yes:
        resp = input(f"Delete database at {cfg.db_path}? [y/N] ")
        if resp.lower() != "y":
            print("aborted")
            return
    for suffix in ("", "-wal", "-shm"):
        p = cfg.db_path.with_name(cfg.db_path.name + suffix) if suffix else cfg.db_path
        if p.exists():
            p.unlink()
    print("database removed")


def _print_run(summary: dict):
    print("\n=== crawl summary ===")
    for s in summary.get("sources", []):
        extra = f"  ERROR: {s['error']}" if s.get("error") else ""
        print(f"  {s['source_id']:26} found={s['found']:4} new={s['new']:4} errors={s['errors']}{extra}")
    print(f"  new listings: {summary.get('new_listings', 0)}   retry-jobs drained: {summary.get('jobs_drained', 0)}")
    degraded = [h for h in summary.get("health", []) if h["status"] in ("degraded", "stale")]
    if degraded:
        print("  ⚠ source health:", ", ".join(f"{h['name']}={h['status']}" for h in degraded))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="manage.py", description="Liquidation & Tender Aggregator")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="create DB, register sources, seed prices").set_defaults(fn=cmd_init)
    sub.add_parser("seed-demo", help="init + crawl bundled samples").set_defaults(fn=cmd_seed_demo)

    r = sub.add_parser("run-once", help="one crawl+process sweep")
    r.add_argument("--source", help="only this source id")
    r.add_argument("--region", help="scope to a configured region (e.g. delhi)")
    r.add_argument("--city", help="scope to a single city (ad-hoc region)")
    r.add_argument("--reprocess", action="store_true", help="ignore processed-keys cache")
    r.set_defaults(fn=cmd_run_once)

    w = sub.add_parser("worker", help="run the crawl loop forever")
    w.add_argument("--region", help="scope every sweep to a region")
    w.add_argument("--city", help="scope every sweep to a single city")
    w.set_defaults(fn=cmd_worker)

    td = sub.add_parser("top-deals", help="ranked best deals for a city/region")
    td.add_argument("--region", help="configured region id (e.g. delhi)")
    td.add_argument("--city", help="single city")
    td.add_argument("--limit", type=int, default=10)
    td.add_argument("--pdf", action="store_true", help="also write a PDF report")
    td.add_argument("--force-pdf", action="store_true", help="write the PDF even with no deals")
    td.add_argument("--out", help="PDF output path")
    td.set_defaults(fn=cmd_top_deals)

    s = sub.add_parser("serve", help="run dashboard + API")
    s.add_argument("--host", default=None)
    s.add_argument("--port", type=int, default=None)
    s.set_defaults(fn=cmd_serve)

    sub.add_parser("discover", help="crawl discovery seeds").set_defaults(fn=cmd_discover)
    sub.add_parser("health", help="print source health").set_defaults(fn=cmd_health)
    sub.add_parser("sources", help="list sources").set_defaults(fn=cmd_sources)
    sub.add_parser("stats", help="print stats").set_defaults(fn=cmd_stats)

    rs = sub.add_parser("reset", help="delete the database")
    rs.add_argument("--yes", action="store_true")
    rs.set_defaults(fn=cmd_reset)
    return p


def main():
    setup_logging()
    args = build_parser().parse_args()
    try:
        args.fn(args)
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)


if __name__ == "__main__":
    main()
