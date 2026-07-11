"""Local LLM extraction via Ollama (Section 7.2).

Ollama is called over its HTTP API (no python package needed), with
``format=json`` to force schema-shaped output — the same idea as Instructor/
Outlines but provider-agnostic. If Ollama isn't reachable, callers fall back to
the rule-based extractor.
"""
from __future__ import annotations

import json
from typing import Optional

from ..config import get_config
from ..logging_setup import get_logger
from ..models import ASSET_CATEGORIES, CONDITIONS, LISTING_LLM_SCHEMA

log = get_logger("extract.llm")

try:
    import requests as _requests
except Exception:  # pragma: no cover
    _requests = None
import urllib.request as _urllib

_SCHEMA_STR = json.dumps(LISTING_LLM_SCHEMA, indent=2)

_EXTRACT_PROMPT = f"""You extract structured data from Indian government / bank \
liquidation & auction notices (SARFAESI bank auctions, MSTC/GeM e-auctions, \
tender disposal notices, court sale notices).

The OCR text below is ONE notice. It may describe MULTIPLE lots/assets. Output \
STRICT JSON of the form: {{"listings": [ <object>, ... ]}} with ONE object per \
distinct lot or asset group.

Each object must follow this JSON schema:
{_SCHEMA_STR}

Rules:
- asset_category must be one of {ASSET_CATEGORIES}.
- condition must be one of {CONDITIONS}.
- All prices (reserve_price_inr, emd_amount_inr) are plain INR numbers. Convert \
"lakh" (x100000) and "crore" (x10000000). Use null if not present.
- Dates (emd_deadline, auction_date) in ISO8601 (YYYY-MM-DD). Use null if absent.
- extraction_confidence in [0,1] reflects how sure you are of the extracted fields.
- Set flags from: ambiguous_price, partial_ocr, multiple_lots_combined, possible_duplicate.
- Output ONLY the JSON object. No prose.

OCR TEXT:
"""

_VALIDATE_PROMPT = """You are validating a prior extraction against the original \
OCR text. For each field, verify it is supported by the text; correct hallucinated \
prices/dates; lower extraction_confidence where uncertain. Output the SAME JSON \
shape: {"listings": [ ... ]}. Output ONLY JSON.

ORIGINAL OCR TEXT:
{text}

EXTRACTED JSON:
{extracted}
"""


class LLMClient:
    def __init__(self):
        cfg = get_config()
        self.host = cfg.get("engines.llm.ollama_host", "http://127.0.0.1:11434").rstrip("/")
        self.model = cfg.get("engines.llm.ollama_model", "llama3.1")
        self.timeout = int(cfg.get("engines.llm.timeout_s", 120))
        self._available: Optional[bool] = None

    def available(self) -> bool:
        if self._available is not None:
            return self._available
        try:
            if _requests is not None:
                r = _requests.get(f"{self.host}/api/tags", timeout=3)
                self._available = r.status_code == 200
            else:
                req = _urllib.Request(f"{self.host}/api/tags")
                with _urllib.urlopen(req, timeout=3) as resp:
                    self._available = resp.status == 200
        except Exception:
            self._available = False
        if not self._available:
            log.info("Ollama not reachable at %s; will use rule-based extractor", self.host)
        return self._available

    def _generate_json(self, prompt: str) -> dict:
        body = json.dumps({
            "model": self.model, "prompt": prompt, "stream": False,
            "format": "json", "options": {"temperature": 0},
        }).encode("utf-8")
        if _requests is not None:
            r = _requests.post(f"{self.host}/api/generate", data=body,
                               headers={"Content-Type": "application/json"}, timeout=self.timeout)
            r.raise_for_status()
            payload = r.json()
        else:
            req = _urllib.Request(f"{self.host}/api/generate", data=body,
                                  headers={"Content-Type": "application/json"})
            with _urllib.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        raw = payload.get("response", "{}")
        return json.loads(raw)

    def extract(self, ocr_text: str, context: Optional[dict] = None) -> list[dict]:
        prompt = _EXTRACT_PROMPT + ocr_text[:12000]
        data = self._generate_json(prompt)
        listings = data.get("listings") if isinstance(data, dict) else None
        if listings is None and isinstance(data, dict) and "title" in data:
            listings = [data]  # model returned a single object
        return listings or []

    def validate(self, ocr_text: str, extracted: list[dict]) -> list[dict]:
        prompt = _VALIDATE_PROMPT.format(text=ocr_text[:8000],
                                         extracted=json.dumps({"listings": extracted})[:6000])
        data = self._generate_json(prompt)
        return (data.get("listings") if isinstance(data, dict) else None) or extracted


_CLIENT: Optional[LLMClient] = None


def get_llm() -> LLMClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = LLMClient()
    return _CLIENT
