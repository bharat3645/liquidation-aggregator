"""Buyer intelligence — where to resell, and to whom.

Three honest layers (no fabricated contacts):
  1. CHANNELS   — a curated map of *buyer types / resale channels* per category
                  (ITAD firms, refurbishers, recyclers, exporters, bullion dealers…),
                  with the public platforms where those buyers congregate.
  2. directory_links() — ready-made search URLs into public B2B directories
                  (IndiaMART / JustDial / TradeIndia) that *do* publish real
                  business contacts, scoped to the asset and city.
  3. the buyers CRM (DB) — specific contacts you add or scrape from those public
                  directories, rated over time.

match_buyers() combines all three for a given listing.
"""
from __future__ import annotations

from urllib.parse import quote_plus

from ..config import get_config
from ..models import Buyer
from ..util import now_iso, short_hash

# category -> resale channels (buyer types) with the public platforms they use.
CHANNELS: dict[str, list[dict]] = {
    "it_hardware": [
        {"name": "IT asset disposition (ITAD) firms", "buyer_type": "itad",
         "desc": "Buy decommissioned servers/laptops in bulk; best for large lots.",
         "platform": "https://dir.indiamart.com/impcat/it-asset-disposition.html"},
        {"name": "Server / hardware refurbishers", "buyer_type": "refurbisher",
         "desc": "Test, refurbish and resell servers, workstations, networking gear.",
         "platform": "https://dir.indiamart.com/impcat/refurbished-server.html"},
        {"name": "Wholesale computer & laptop dealers", "buyer_type": "dealer",
         "desc": "Nehru Place (Delhi), Lamington Road (Mumbai), SP Road (Bengaluru).",
         "platform": "https://www.justdial.com/Delhi/Second-Hand-Computer-Dealers"},
        {"name": "Data-centre decommission buyers", "buyer_type": "itad",
         "desc": "Specialists who buy full-rack lots incl. switches and PDUs.",
         "platform": "https://www.tradeindia.com/search.html?keyword=used%20server"},
        {"name": "Export buyers (used servers)", "buyer_type": "exporter",
         "desc": "Export refurbished servers to SEA/Africa/Middle East markets.",
         "platform": "https://www.exportersindia.com/indian-suppliers/used-server.htm"},
        {"name": "Instant-resale platforms", "buyer_type": "marketplace",
         "desc": "Cashify/OLX for laptops, monitors, peripherals in smaller quantities.",
         "platform": "https://www.cashify.in/sell-old-laptop"},
        {"name": "E-waste / board-level recyclers", "buyer_type": "recycler",
         "desc": "Floor price for anything non-working — recover gold/copper from boards.",
         "platform": "https://dir.indiamart.com/impcat/electronic-waste.html"},
    ],
    "precious_metal": [
        {"name": "Bullion dealers", "buyer_type": "bullion",
         "desc": "Buy gold/silver near spot; Zaveri Bazaar (Mumbai), Chandni Chowk (Delhi).",
         "platform": "https://www.justdial.com/Mumbai/Bullion-Dealers"},
        {"name": "Gold refineries", "buyer_type": "refiner",
         "desc": "Best rate for scrap/assorted gold; assay + refine.",
         "platform": "https://dir.indiamart.com/impcat/gold-refinery.html"},
        {"name": "Jewellers (old gold purchase)", "buyer_type": "dealer",
         "desc": "Local jewellers buy ornaments; slightly below refinery rate.",
         "platform": "https://www.justdial.com/Jewellers"},
    ],
    "industrial_machinery": [
        {"name": "Used machinery dealers", "buyer_type": "dealer",
         "desc": "CNC, lathes, DG sets, compressors — resell to MSMEs.",
         "platform": "https://dir.indiamart.com/impcat/used-machinery.html"},
        {"name": "Machinery exporters", "buyer_type": "exporter",
         "desc": "Export used plant/machinery to Bangladesh, Africa.",
         "platform": "https://www.tradeindia.com/search.html?keyword=used%20machine"},
        {"name": "Scrap dealers (non-working)", "buyer_type": "recycler",
         "desc": "Weight-based value for dead machinery.",
         "platform": "https://dir.indiamart.com/impcat/metal-scrap.html"},
    ],
    "vehicle": [
        {"name": "Used vehicle dealers", "buyer_type": "dealer",
         "desc": "Cars24/Spinny/local dealers for cars; mandi dealers for trucks.",
         "platform": "https://www.justdial.com/Second-Hand-Car-Dealers"},
        {"name": "Fleet / transporter buyers", "buyer_type": "dealer",
         "desc": "Transporters buy used trucks/tempos directly.",
         "platform": "https://www.tradeindia.com/search.html?keyword=used%20truck"},
    ],
    "scrap_metal": [
        {"name": "Registered scrap dealers", "buyer_type": "recycler",
         "desc": "Ferrous/non-ferrous by weight; local kabadi networks scale up.",
         "platform": "https://dir.indiamart.com/impcat/iron-scrap.html"},
        {"name": "Metal recyclers / smelters", "buyer_type": "recycler",
         "desc": "Bulk melt buyers; best rate for clean segregated scrap.",
         "platform": "https://www.tradeindia.com/search.html?keyword=metal%20scrap%20buyer"},
    ],
    "e_waste": [
        {"name": "Authorised e-waste recyclers (CPCB)", "buyer_type": "recycler",
         "desc": "Board-level precious-metal recovery; compliant paperwork.",
         "platform": "https://dir.indiamart.com/impcat/electronic-waste.html"},
    ],
    "real_estate": [
        {"name": "Property dealers / brokers", "buyer_type": "dealer",
         "desc": "Resell auctioned flats/plots; local broker networks.",
         "platform": "https://www.justdial.com/Property-Dealers"},
    ],
}

# Search terms to feed public B2B directories, per category.
BUYER_SEARCH_TERMS: dict[str, list[str]] = {
    "it_hardware": ["used server buyer", "computer scrap dealer", "IT asset disposition"],
    "precious_metal": ["bullion dealer", "gold refinery", "gold buyer"],
    "industrial_machinery": ["used machinery dealer", "second hand machinery buyer"],
    "vehicle": ["used car dealer", "second hand truck dealer"],
    "scrap_metal": ["scrap dealer", "metal scrap buyer"],
    "e_waste": ["e-waste recycler", "electronic scrap buyer"],
    "real_estate": ["property dealer", "real estate broker"],
    "other": ["surplus goods buyer", "liquidation buyer"],
}


def channels_for(category: str) -> list[dict]:
    return CHANNELS.get(category, CHANNELS.get("other", []))


def directory_links(category: str, city: str = "", cfg=None) -> list[dict]:
    """Build ready-to-open search URLs into public B2B directories."""
    cfg = cfg or get_config()
    dirs = cfg.get("buyers.directories", []) or []
    terms = BUYER_SEARCH_TERMS.get(category, BUYER_SEARCH_TERMS["other"])[:2]
    city_slug = (city or "").strip().lower().replace(" ", "-")
    out = []
    for d in dirs:
        for term in terms:
            url = None
            if city_slug and d.get("city_url"):
                url = d["city_url"].format(city=city_slug, q=quote_plus(term))
            elif d.get("search_url"):
                url = d["search_url"].format(q=quote_plus(term), city=city_slug or "india")
            if url:
                out.append({"directory": d["name"], "term": term, "url": url})
    return out


def match_buyers(repo, listing, cfg=None) -> dict:
    """Combine curated channels, directory search links, and CRM contacts for a listing."""
    cfg = cfg or get_config()
    cat = listing.asset_category
    crm = [b for b in repo.list_buyers(cat)]
    # Prefer CRM buyers in the same city/state first.
    city = (listing.city or "").lower()
    crm.sort(key=lambda b: (0 if (b.city or "").lower() == city and city else 1, -(b.rating or 0)))
    return {
        "category": cat,
        "channels": channels_for(cat),
        "directory_links": directory_links(cat, listing.city or "", cfg),
        "crm_buyers": [_buyer_dict(b) for b in crm],
    }


def _buyer_dict(b: Buyer) -> dict:
    return {"id": b.id, "name": b.name, "buyer_type": b.buyer_type, "category": b.category,
            "city": b.city, "state": b.state, "phone": b.phone, "email": b.email,
            "website": b.website, "source": b.source, "rating": b.rating, "notes": b.notes}


# Real, public resale platforms to seed the CRM with (no private/fabricated contacts).
SEED_PLATFORMS = [
    ("IndiaMART (B2B directory)", "marketplace", "it_hardware", "https://dir.indiamart.com"),
    ("Cashify (instant resale)", "marketplace", "it_hardware", "https://www.cashify.in"),
    ("OLX (classifieds)", "marketplace", "it_hardware", "https://www.olx.in"),
    ("JustDial (local business search)", "marketplace", "it_hardware", "https://www.justdial.com"),
    ("ExportersIndia", "exporter", "it_hardware", "https://www.exportersindia.com"),
]


def seed_buyers(repo) -> int:
    n = 0
    for name, btype, cat, website in SEED_PLATFORMS:
        b = Buyer(id="buy_" + short_hash(name, length=16), name=name, buyer_type=btype,
                  category=cat, website=website, source="curated", notes="Public platform — search here for specific buyers.",
                  created_at=now_iso())
        repo.add_buyer(b)
        n += 1
    return n
