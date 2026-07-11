"""Flip / arbitrage economics — the core edge.

Turns a raw "reserve vs market value" gap into a *net* number you can trust: the
true landed cost of winning the lot (reserve + buyer's premium + transport +
refurb + storage + EMD financing) versus the net resale proceeds after recovery
haircut and marketplace/brokerage fees. Every assumption is a config knob
(``flip.cost_profiles`` per category) so you can tune it to your real experience.

    compute_flip(listing, cfg) -> dict | None
"""
from __future__ import annotations

from typing import Optional

from ..config import get_config
from ..util import days_until


def _profile(cfg, category: str) -> dict:
    base = dict(cfg.get("flip.default_profile", {}))
    prof = (cfg.get("flip.cost_profiles", {}) or {}).get(category)
    if prof:
        base.update(prof)
    return base


def grade(net_multiple: Optional[float], target: float) -> str:
    """Letter grade for a flip. `target` (e.g. 3.0) is the A+ bar."""
    if net_multiple is None:
        return "?"
    # Bands scale with the target so a lower target still yields a full spread;
    # C/D never dip below break-even, so a losing flip is never graded above F.
    if net_multiple >= target:
        return "A+"
    if net_multiple >= target * 0.75:
        return "A"
    if net_multiple >= target * 0.55:
        return "B"
    if net_multiple >= max(1.2, target * 0.4):
        return "C"
    if net_multiple >= 1.03:
        return "D"
    return "F"


def compute_flip(listing, cfg=None) -> Optional[dict]:
    cfg = cfg or get_config()
    market_value = listing.estimated_market_value_inr
    reserve = listing.reserve_price_inr
    if not market_value or not reserve or reserve <= 0:
        return None

    p = _profile(cfg, listing.asset_category)
    recovery = float(p.get("recovery_rate", 0.85))
    target = float(cfg.get("flip.target_net_multiple", 3.0))

    gross_resale = market_value * recovery
    resale_fee = gross_resale * float(p.get("resale_fee_pct", 0.06))
    resale_net = gross_resale - resale_fee

    premium = reserve * float(p.get("buyer_premium_pct", 0.01))
    transport = reserve * float(p.get("transport_pct", 0.03))
    refurb = gross_resale * float(p.get("refurb_pct", 0.05))
    storage = reserve * float(p.get("storage_pct", 0.01))

    emd = listing.emd_amount_inr or 0.0
    hold_days = days_until(listing.auction_date)
    hold_days = 30.0 if hold_days is None or hold_days < 0 else hold_days
    emd_financing = emd * float(p.get("emd_annual_rate", 0.12)) * (hold_days / 365.0)

    landed_cost = reserve + premium + transport + refurb + storage + emd_financing
    net_profit = resale_net - landed_cost
    net_multiple = round(resale_net / landed_cost, 3) if landed_cost > 0 else None
    net_margin = round(net_profit / resale_net, 3) if resale_net > 0 else None

    return {
        "market_value_inr": round(market_value, 2),
        "recovery_rate": recovery,
        "gross_resale_inr": round(gross_resale, 2),
        "resale_net_inr": round(resale_net, 2),
        "landed_cost_inr": round(landed_cost, 2),
        "net_profit_inr": round(net_profit, 2),
        "net_multiple": net_multiple,
        "net_margin": net_margin,
        "deal_grade": grade(net_multiple, target),
        "meets_target": bool(net_multiple is not None and net_multiple >= target),
        "target_net_multiple": target,
        "breakdown": {
            "reserve_price": round(reserve, 2),
            "buyer_premium": round(premium, 2),
            "transport": round(transport, 2),
            "refurbishment": round(refurb, 2),
            "storage": round(storage, 2),
            "emd_financing": round(emd_financing, 2),
            "resale_fee": round(resale_fee, 2),
        },
        "assumptions": p,
    }
