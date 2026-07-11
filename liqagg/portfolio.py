"""Watchlist / portfolio P&L.

Turns the watchlist (watching -> bid -> won -> sold) into realized and unrealized
profit, and — crucially — feeds your *actual* sold prices back as ground truth so
the valuation model can be corrected over time.
"""
from __future__ import annotations

from .repositories import Repo


def _cost(item: dict) -> float:
    bought = item.get("bought_price_inr") or item.get("bid_amount_inr") or 0
    return float(bought) + float(item.get("extra_costs_inr") or 0)


def compute_portfolio(repo: Repo) -> dict:
    items = repo.list_watch()
    counts = {"watching": 0, "bid": 0, "won": 0, "lost": 0, "sold": 0}
    realized_profit = realized_cost = realized_revenue = 0.0
    unrealized_value = unrealized_cost = 0.0
    pipeline_potential = 0.0
    enriched = []

    for it in items:
        stage = it.get("stage") or "watching"
        counts[stage] = counts.get(stage, 0) + 1
        cost = _cost(it)
        row = dict(it)

        if stage == "sold":
            sold = float(it.get("sold_price_inr") or 0)
            profit = sold - cost
            realized_revenue += sold
            realized_cost += cost
            realized_profit += profit
            row["pnl"] = round(profit, 2)
            row["pnl_kind"] = "realized"
        elif stage == "won":
            l = repo.get_listing(it["listing_id"])
            estv = 0.0
            if l:
                estv = l.resale_net_inr or l.estimated_market_value_inr or 0.0
            unrealized_value += estv
            unrealized_cost += cost
            row["est_resale_net"] = round(estv, 2)
            row["pnl"] = round(estv - cost, 2)
            row["pnl_kind"] = "unrealized"
        elif stage in ("watching", "bid"):
            l = repo.get_listing(it["listing_id"])
            if l and l.net_profit_inr:
                pipeline_potential += max(0.0, l.net_profit_inr)
            row["pnl_kind"] = "pipeline"
        enriched.append(row)

    realized_roi = round(realized_profit / realized_cost, 3) if realized_cost > 0 else None
    return {
        "counts": counts,
        "invested_total": round(realized_cost + unrealized_cost, 2),
        "realized_profit": round(realized_profit, 2),
        "realized_revenue": round(realized_revenue, 2),
        "realized_roi": realized_roi,
        "unrealized_profit": round(unrealized_value - unrealized_cost, 2),
        "unrealized_value": round(unrealized_value, 2),
        "open_positions_cost": round(unrealized_cost, 2),
        "pipeline_potential_profit": round(pipeline_potential, 2),
        "items": enriched,
    }
