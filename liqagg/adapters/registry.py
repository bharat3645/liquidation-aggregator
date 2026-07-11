"""Adapter registry.

Loads every adapter config from ``liqagg/adapters/configs/*.yaml`` (files whose
names start with ``_`` are treated as disabled templates) and syncs a matching
row into the ``sources`` table. This is the registry that drives the single
generic crawler runtime.
"""
from __future__ import annotations

import pathlib
from typing import Optional

import yaml

from ..logging_setup import get_logger
from ..models import Source
from ..util import now_iso
from .base import AdapterConfig

log = get_logger("registry")

CONFIG_DIR = pathlib.Path(__file__).resolve().parent / "configs"


def load_adapters(include_templates: bool = False) -> dict[str, AdapterConfig]:
    out: dict[str, AdapterConfig] = {}
    if not CONFIG_DIR.exists():
        return out
    for fp in sorted(CONFIG_DIR.glob("*.yaml")):
        if fp.name.startswith("_") and not include_templates:
            continue
        try:
            data = yaml.safe_load(fp.read_text(encoding="utf-8")) or {}
        except Exception as e:
            log.warning("bad adapter config %s: %s", fp.name, e)
            continue
        if "source_id" not in data:
            continue
        ac = AdapterConfig.from_dict(data)
        if ac.enabled or include_templates:
            out[ac.source_id] = ac
    return out


def get_adapter(source_id: str) -> Optional[AdapterConfig]:
    return load_adapters(include_templates=True).get(source_id)


def sync_sources(repo) -> int:
    """Upsert a Source row for each configured adapter. Returns count."""
    adapters = load_adapters()
    n = 0
    for ac in adapters.values():
        existing = repo.get_source(ac.source_id)
        status = existing.status if existing else "active"
        repo.upsert_source(Source(
            id=ac.source_id, name=ac.name, tier=ac.tier or "unknown", base_url=ac.base_url,
            adapter_config=ac.to_dict(), vendor_platform=ac.vendor_platform, status=status,
            created_at=existing.created_at if existing else now_iso(),
        ))
        n += 1
    return n


def save_adapter_config(ac: AdapterConfig) -> pathlib.Path:
    """Persist a (possibly auto-generated) adapter config to YAML."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    fp = CONFIG_DIR / f"{ac.source_id}.yaml"
    fp.write_text(yaml.safe_dump(ac.to_dict(), sort_keys=False, allow_unicode=True), encoding="utf-8")
    return fp
