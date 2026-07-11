"""Reference pricing catalog (Section 10).

A seed catalog of resale/market prices for common categories. In production you
would refresh these from IT-asset-disposition marketplaces, commodity spot feeds,
and precious-metal APIs; here they seed the DB so the valuation engine works out
of the box. Units: 'each', 'per_kg', 'per_gram'.
"""
from __future__ import annotations

from ..models import ReferencePrice
from ..util import now_iso, short_hash

# (category, identifier, market_value_inr, unit)
SEED_PRICES: list[tuple[str, str, float, str]] = [
    # IT hardware (used resale, INR each)
    ("it_hardware", "dell poweredge r740 server", 48000, "each"),
    ("it_hardware", "dell poweredge r640 server", 40000, "each"),
    ("it_hardware", "hp proliant dl380 server", 42000, "each"),
    ("it_hardware", "server rack 42u", 12000, "each"),
    ("it_hardware", "rackmount server", 35000, "each"),
    ("it_hardware", "business laptop", 15000, "each"),
    ("it_hardware", "desktop computer", 6000, "each"),
    ("it_hardware", "lcd monitor", 2000, "each"),
    ("it_hardware", "cisco switch 48 port", 9000, "each"),
    ("it_hardware", "network router", 4000, "each"),
    ("it_hardware", "nvidia gpu", 30000, "each"),
    ("it_hardware", "ups system", 5000, "each"),
    # Common items in government IT-disposal / e-waste notices (used-working
    # resale each; the valuation engine applies the condition discount for
    # condemned/scrap lots).
    ("it_hardware", "desktop cpu", 2500, "each"),
    ("it_hardware", "printer", 1500, "each"),
    ("it_hardware", "laser printer", 2500, "each"),
    ("it_hardware", "scanner", 800, "each"),
    ("it_hardware", "keyboard", 150, "each"),
    ("it_hardware", "mouse", 80, "each"),
    ("it_hardware", "printer cartridge", 40, "each"),
    ("it_hardware", "projector", 4000, "each"),
    # Precious metals (INR per gram)
    ("precious_metal", "gold", 7100, "per_gram"),
    ("precious_metal", "silver", 88, "per_gram"),
    ("precious_metal", "platinum", 3000, "per_gram"),
    # Industrial machinery (INR each)
    ("industrial_machinery", "cnc lathe machine", 800000, "each"),
    ("industrial_machinery", "dg set diesel generator", 350000, "each"),
    ("industrial_machinery", "transformer", 150000, "each"),
    ("industrial_machinery", "electric motor", 15000, "each"),
    ("industrial_machinery", "air compressor", 45000, "each"),
    # Vehicles (INR each)
    ("vehicle", "used car sedan", 250000, "each"),
    ("vehicle", "used truck", 800000, "each"),
    ("vehicle", "motorcycle", 40000, "each"),
    ("vehicle", "tractor", 350000, "each"),
    # Scrap (INR per kg)
    ("scrap_metal", "ms scrap", 30, "per_kg"),
    ("scrap_metal", "iron scrap", 28, "per_kg"),
    ("scrap_metal", "steel scrap", 35, "per_kg"),
    ("scrap_metal", "aluminium scrap", 150, "per_kg"),
    ("scrap_metal", "copper scrap", 620, "per_kg"),
    ("scrap_metal", "brass scrap", 400, "per_kg"),
    # E-waste (INR per kg)
    ("e_waste", "mixed e-waste", 80, "per_kg"),
    ("e_waste", "circuit board scrap", 350, "per_kg"),
]


def seed_reference_prices(repo) -> int:
    n = 0
    for category, identifier, value, unit in SEED_PRICES:
        rp = ReferencePrice(
            id="rp_" + short_hash(category, identifier, length=16),
            item_category=category, item_identifier=identifier,
            market_value_inr=float(value), unit=unit, source="seed", updated_at=now_iso(),
        )
        repo.upsert_reference_price(rp)
        n += 1
    return n
