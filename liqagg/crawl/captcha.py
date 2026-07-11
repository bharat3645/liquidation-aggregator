"""CAPTCHA handling (Section 3.4).

Cascade: local solver first -> confidence check -> paid API fallback, logging
every (image, solved_value) pair to improve the local model over time.

The heavy local CNN and the paid providers are optional. Out of the box the
solver returns None (i.e. "cannot solve") so the crawler skips CAPTCHA-gated
pages rather than failing — you enable a backend when you need a specific source.
"""
from __future__ import annotations

import os
from typing import Optional, Tuple

from ..logging_setup import get_logger

log = get_logger("captcha")


class CaptchaSolver:
    def solve_image(self, image_bytes: bytes) -> Tuple[Optional[str], float]:
        """Return (solution, confidence). Local model placeholder.

        Wire a trained CNN / ONNX model here. See README for the training-data
        collection loop (every paid solve is logged for later local training).
        """
        return None, 0.0

    def solve_recaptcha(self, site_key: str, page_url: str, version: str = "v2") -> Optional[str]:
        return _paid_recaptcha(site_key, page_url, version)


def _paid_recaptcha(site_key: str, page_url: str, version: str) -> Optional[str]:
    api_key = os.environ.get("TWOCAPTCHA_API_KEY") or os.environ.get("ANTICAPTCHA_API_KEY")
    if not api_key:
        log.info("no paid captcha provider configured; skipping recaptcha page")
        return None
    # Intentionally not implemented against a live provider here; plug in the
    # 2captcha/anti-captcha client of your choice. Kept as a clear seam.
    log.warning("paid captcha provider key present but client not wired; skipping")
    return None


SOLVER = CaptchaSolver()
