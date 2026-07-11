"""City / region-scoped operation.

A *region* is a named set of cities (and optionally states) that a run can be
scoped to: ``python manage.py run-once --region delhi``. Scoping means **deeper,
not wider**:

  * only sources tagged for that region (adapter ``region:`` field) plus
    untagged national sources are crawled;
  * paginated fetch strategies go deeper (``region_mode.pages_multiplier``);
  * extraction runs in deep mode (more item rows per notice, contact/nodal
    person parsing is always attempted);
  * listings that don't belong to the region are stored but shelved with an
    ``out_of_region`` flag, so the feed stays focused.

Delhi NCR ships as the first-class example. Regions are configurable in
``config.yaml → regions``; ``--city X`` builds an ad-hoc single-city region.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from .config import get_config


@dataclass
class Region:
    id: str
    name: str
    cities: list[str] = field(default_factory=list)
    states: list[str] = field(default_factory=list)
    # For ad-hoc single-city regions: configured regions this city belongs to,
    # so sources tagged for the parent region still crawl (Noida ⊂ delhi).
    member_of: frozenset = frozenset()

    def __post_init__(self):
        self._cities_l = {c.strip().lower() for c in self.cities if c and c.strip()}
        self._states_l = {s.strip().lower() for s in self.states if s and s.strip()}
        # Word-boundary pattern over city names for free-text fallback matching
        # ("Sector 62, Noida" in location_raw when the gazetteer missed it).
        names = sorted(self._cities_l | self._states_l, key=len, reverse=True)
        self._rx = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in names) + r")\b",
                              re.IGNORECASE) if names else None

    def matches(self, city: Optional[str], state: Optional[str], *fallback_text: str) -> bool:
        if city and city.strip().lower() in self._cities_l:
            return True
        if state and state.strip().lower() in self._states_l:
            return True
        if self._rx:
            for t in fallback_text:
                if t and self._rx.search(t):
                    return True
        return False

    def matches_listing(self, l) -> bool:
        return self.matches(l.city, l.state, l.location_raw or "", l.title or "")


def configured_regions(cfg=None) -> dict[str, Region]:
    cfg = cfg or get_config()
    out: dict[str, Region] = {}
    for rid, spec in (cfg.get("regions", {}) or {}).items():
        if not isinstance(spec, dict):
            continue
        out[rid.lower()] = Region(
            id=rid.lower(), name=spec.get("name", rid),
            cities=list(spec.get("cities", []) or []),
            states=list(spec.get("states", []) or []),
        )
    return out


def resolve_region(name: Optional[str] = None, city: Optional[str] = None, cfg=None) -> Optional[Region]:
    """Resolve --region NAME or --city CITY into a Region (None if neither).

    A --city that happens to name a configured region resolves to that region;
    otherwise it becomes an ad-hoc single-city region.
    """
    if name:
        regions = configured_regions(cfg)
        key = name.strip().lower()
        if key in regions:
            return regions[key]
        # Region named by one of its cities ("--region gurgaon") also resolves.
        for r in regions.values():
            if key in {c.lower() for c in r.cities}:
                return r
        raise ValueError(f"unknown region '{name}' — configured: {', '.join(sorted(regions))}")
    if city:
        # --city means *that city*, strictly — but sources tagged for a region
        # containing it still crawl (member_of).
        regions = configured_regions(cfg)
        key = city.strip().lower()
        parents = frozenset(r.id for r in regions.values()
                            if key in {c.lower() for c in r.cities})
        slug = re.sub(r"[^a-z0-9]+", "_", key).strip("_")
        return Region(id=slug or "city", name=city.strip(), cities=[city.strip()],
                      member_of=parents)
    return None


def adapter_in_scope(adapter_region: str, region: Optional[Region]) -> bool:
    """Source-selection rule.

    Unscoped runs crawl only untagged (national) sources, so region packs don't
    add noise to a normal sweep. Scoped runs crawl that region's sources plus
    the national ones (deeper, not wider).
    """
    tag = (adapter_region or "").strip().lower()
    if region is None:
        return tag == ""
    return tag == "" or tag == region.id or tag in region.member_of


def filter_region(listings: list, region: Optional[Region]) -> list:
    if region is None:
        return list(listings)
    return [l for l in listings if region.matches_listing(l)]
