"""Configuration loading.

Loads ``config.yaml`` from the project root (override with the LIQAGG_CONFIG
env var), applies a small set of environment-variable overrides, and resolves
data paths relative to the project root. A single cached Config is exposed via
``get_config()``.
"""
from __future__ import annotations

import copy
import os
import pathlib
from functools import lru_cache
from typing import Any

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None

# Project root = parent of the liqagg package directory.
PACKAGE_DIR = pathlib.Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_DIR.parent


DEFAULTS: dict[str, Any] = {
    "app": {
        "name": "liquidation-aggregator",
        "data_dir": "./data",
        "documents_dir": "./data/documents",
        "db_path": "./data/liqagg.db",
        "timezone": "Asia/Kolkata",
        "currency": "INR",
    },
    "server": {
        "host": "127.0.0.1",
        "port": 8077,
        "auth_token": "change-me-please",
        "require_auth": False,
    },
    "engines": {
        "ocr": {
            "engine": "auto",  # auto | paddleocr | pdfplumber | none
            "languages": ["en", "hi", "mr", "ta", "te", "kn", "bn", "gu"],
            "preprocess": True,
        },
        "llm": {
            "engine": "auto",  # auto | ollama | rules
            "ollama_host": "http://127.0.0.1:11434",
            "ollama_model": "llama3.1",
            "two_pass": True,
            "timeout_s": 120,
        },
        "embeddings": {
            "engine": "auto",  # auto | bge-m3 | hashing
            "model": "BAAI/bge-m3",
            "dim": 1024,
        },
    },
    "extraction": {
        "auto_approve_threshold": 0.85,
        "review_low": 0.5,
        "interests": [
            "computational hardware",
            "server",
            "gpu",
            "precious metals",
            "gold",
            "silver",
            "industrial machinery",
            "high-value industrial assets",
        ],
    },
    "valuation": {
        "default_margin_floor": 0.15,
    },
    "flip": {
        # A deal is a "hot flip" when net resale / landed cost >= this multiple.
        "target_net_multiple": 3.0,
        # Cost + recovery assumptions per category (all editable). Fractions of the
        # relevant base. recovery_rate = resale achieved vs reference market value.
        "default_profile": {
            "buyer_premium_pct": 0.01, "transport_pct": 0.03, "refurb_pct": 0.05,
            "storage_pct": 0.01, "resale_fee_pct": 0.06, "recovery_rate": 0.85,
            "emd_annual_rate": 0.12,
        },
        "cost_profiles": {
            "it_hardware": {"buyer_premium_pct": 0.01, "transport_pct": 0.02, "refurb_pct": 0.10,
                            "storage_pct": 0.01, "resale_fee_pct": 0.08, "recovery_rate": 0.85,
                            "emd_annual_rate": 0.12},
            "precious_metal": {"buyer_premium_pct": 0.005, "transport_pct": 0.005, "refurb_pct": 0.0,
                               "storage_pct": 0.005, "resale_fee_pct": 0.02, "recovery_rate": 0.97,
                               "emd_annual_rate": 0.12},
            "industrial_machinery": {"buyer_premium_pct": 0.01, "transport_pct": 0.05, "refurb_pct": 0.08,
                                     "storage_pct": 0.02, "resale_fee_pct": 0.10, "recovery_rate": 0.80,
                                     "emd_annual_rate": 0.12},
            "vehicle": {"buyer_premium_pct": 0.01, "transport_pct": 0.03, "refurb_pct": 0.06,
                        "storage_pct": 0.02, "resale_fee_pct": 0.06, "recovery_rate": 0.88,
                        "emd_annual_rate": 0.12},
            "scrap_metal": {"buyer_premium_pct": 0.01, "transport_pct": 0.06, "refurb_pct": 0.0,
                            "storage_pct": 0.01, "resale_fee_pct": 0.03, "recovery_rate": 0.92,
                            "emd_annual_rate": 0.12},
            "e_waste": {"buyer_premium_pct": 0.01, "transport_pct": 0.05, "refurb_pct": 0.0,
                        "storage_pct": 0.01, "resale_fee_pct": 0.03, "recovery_rate": 0.90,
                        "emd_annual_rate": 0.12},
            "real_estate": {"buyer_premium_pct": 0.01, "transport_pct": 0.0, "refurb_pct": 0.03,
                            "storage_pct": 0.0, "resale_fee_pct": 0.02, "recovery_rate": 0.95,
                            "emd_annual_rate": 0.12},
        },
    },
    "buyers": {
        # Public B2B directories used to build "find buyers" search links and (optionally)
        # to scrape public business listings. Query templates use {q} and {city}.
        "directories": [
            {"name": "IndiaMART", "search_url": "https://dir.indiamart.com/search.mp?ss={q}",
             "city_url": "https://dir.indiamart.com/{city}/{q}.html"},
            {"name": "JustDial", "search_url": "https://www.justdial.com/{city}/{q}"},
            {"name": "TradeIndia", "search_url": "https://www.tradeindia.com/search.html?keyword={q}"},
        ],
    },
    "alerting": {
        "channels": ["console"],
        "discord_webhook": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
        "email": {
            "enabled": False,
            "smtp_host": "",
            "smtp_port": 587,
            "username": "",
            "password": "",
            "to": "",
        },
        "rules": {
            "relevance_min": 0.6,
            "margin_min": 0.2,
            "deadline_within_days": 30,
            "urgent_deadline_days": 3,
        },
    },
    "crawl": {
        "default_rate_limit_rpm": 20,
        "user_agents": [
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
        ],
        "proxies": [],
        "respect_robots": True,
    },
    "discovery": {
        "run_interval_hours": 24,
        "seeds": [],
        "vendor_signatures": {
            "nextenders": ["nextenders", "nicgep"],
            "tenderwizard": ["tenderwizard"],
            "antares": ["antaressystems", "eproc"],
            "auctiontiger": ["auctiontiger", "e-procurement technologies"],
        },
    },
    "health": {
        "baseline_window_days": 14,
        "degrade_ratio": 0.4,
    },
    # City-focused operation: named regions a run can be scoped to
    # (manage.py run-once --region delhi). Add your own in config.yaml.
    "regions": {
        "delhi": {
            "name": "Delhi NCR",
            "states": ["Delhi"],
            "cities": ["Delhi", "New Delhi", "Noida", "Greater Noida", "Gurugram",
                       "Gurgaon", "Ghaziabad", "Faridabad"],
        },
    },
    # What "deeper, not wider" means when a run is region-scoped.
    "region_mode": {
        "pages_multiplier": 3,        # paginated fetch strategies crawl this much deeper
        "items_cap": 24,              # extraction keeps more item rows per notice
        "shelve_out_of_region": True, # non-region listings are stored but shelved
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    def __init__(self, data: dict[str, Any], root: pathlib.Path):
        self._data = data
        self.root = root

    def get(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self._data
        for part in dotted.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return default
        return cur

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    @property
    def data(self) -> dict[str, Any]:
        return self._data

    def _resolve(self, p: str) -> pathlib.Path:
        path = pathlib.Path(p)
        if not path.is_absolute():
            path = (self.root / path).resolve()
        return path

    @property
    def data_dir(self) -> pathlib.Path:
        return self._resolve(self.get("app.data_dir", "./data"))

    @property
    def documents_dir(self) -> pathlib.Path:
        return self._resolve(self.get("app.documents_dir", "./data/documents"))

    @property
    def db_path(self) -> pathlib.Path:
        return self._resolve(self.get("app.db_path", "./data/liqagg.db"))

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.documents_dir.mkdir(parents=True, exist_ok=True)


def _apply_env_overrides(data: dict) -> dict:
    """A few high-value env overrides (secrets, ports)."""
    env = os.environ
    if env.get("LIQAGG_PORT"):
        data["server"]["port"] = int(env["LIQAGG_PORT"])
    if env.get("LIQAGG_AUTH_TOKEN"):
        data["server"]["auth_token"] = env["LIQAGG_AUTH_TOKEN"]
    if env.get("LIQAGG_REQUIRE_AUTH"):
        data["server"]["require_auth"] = env["LIQAGG_REQUIRE_AUTH"].lower() in ("1", "true", "yes")
    if env.get("LIQAGG_OLLAMA_HOST"):
        data["engines"]["llm"]["ollama_host"] = env["LIQAGG_OLLAMA_HOST"]
    if env.get("LIQAGG_OLLAMA_MODEL"):
        data["engines"]["llm"]["ollama_model"] = env["LIQAGG_OLLAMA_MODEL"]
    if env.get("LIQAGG_DISCORD_WEBHOOK"):
        data["alerting"]["discord_webhook"] = env["LIQAGG_DISCORD_WEBHOOK"]
    return data


@lru_cache(maxsize=1)
def get_config() -> Config:
    cfg_path = os.environ.get("LIQAGG_CONFIG") or str(PROJECT_ROOT / "config.yaml")
    file_data: dict = {}
    p = pathlib.Path(cfg_path)
    if p.exists() and yaml is not None:
        with p.open("r", encoding="utf-8") as fh:
            file_data = yaml.safe_load(fh) or {}
    merged = _deep_merge(copy.deepcopy(DEFAULTS), file_data)
    merged = _apply_env_overrides(merged)
    cfg = Config(merged, PROJECT_ROOT)
    return cfg


def reload_config() -> Config:
    get_config.cache_clear()
    return get_config()
