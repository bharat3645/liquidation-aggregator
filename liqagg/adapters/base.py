"""Adapter model (Section 3.1).

Every source is a *config object*, not hardcoded logic. One generic crawler
runtime (crawl/fetcher.py) is driven by these configs, so onboarding source
#500 means writing ~30 lines of YAML, not a new scraper.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from ..util import short_hash

FETCH_STRATEGIES = ["static_http", "browser_render", "api", "pdf_directory", "local_dir"]
CAPTCHA_TYPES = ["none", "image_alphanumeric", "recaptcha_v2", "recaptcha_v3", "custom"]


@dataclass
class AdapterConfig:
    source_id: str
    name: str
    tier: str = "unknown"                     # national_eproc | bank_sarfaesi | ...
    source_type: str = "other"                # -> Listing.source_type
    fetch_strategy: str = "static_http"
    base_url: str = ""
    auth_required: bool = False
    captcha_type: str = "none"
    rate_limit_rpm: int = 20
    vendor_platform: Optional[str] = None
    listing_selector: str = ""                # CSS selector for listing rows
    document_link_selector: str = ""          # CSS selector for doc links within a row
    api_endpoint: str = ""
    pagination: dict = field(default_factory=dict)
    fetch: dict = field(default_factory=dict)  # strategy-specific params
    region: str = ""                          # region id (config.yaml → regions); "" = national.
                                              # Region-tagged sources crawl only in runs scoped
                                              # to that region (--region/--city).
    enabled: bool = True

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "AdapterConfig":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})

    def to_dict(self) -> dict:
        from dataclasses import asdict
        return asdict(self)


@dataclass
class RawItem:
    """One discovered listing, pre-extraction."""
    source_id: str
    url: str = ""
    external_id: Optional[str] = None
    title: str = ""
    text: str = ""                             # inline notice text already available
    raw_html: str = ""
    doc_urls: list[str] = field(default_factory=list)  # http URLs or local file paths to OCR
    metadata: dict = field(default_factory=dict)

    def ensure_external_id(self) -> str:
        if not self.external_id:
            self.external_id = short_hash(self.url, self.title, "|".join(self.doc_urls), length=20)
        return self.external_id

    def dedup_key(self) -> str:
        return self.ensure_external_id()
