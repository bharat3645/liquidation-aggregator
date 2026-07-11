"""Anti-bot / evasion layer (Section 3.3).

Pluggable hooks for user-agent rotation and proxy rotation. TLS/JA3 spoofing
(curl_cffi) and Playwright stealth are wired where those optional backends exist;
otherwise these are no-ops so the core still runs. Nothing here is enabled by
default beyond UA rotation — see the legal notes (Section 15 / README).
"""
from __future__ import annotations

import itertools
import random
from typing import Optional

from ..config import get_config

_DEFAULT_UAS = [
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/119.0 Safari/537.36",
]


class AntiBot:
    def __init__(self):
        cfg = get_config()
        uas = cfg.get("crawl.user_agents") or _DEFAULT_UAS
        self._uas = uas
        proxies = cfg.get("crawl.proxies") or []
        self._proxies = list(proxies)
        self._proxy_cycle = itertools.cycle(self._proxies) if self._proxies else None

    def user_agent(self) -> str:
        return random.choice(self._uas)

    def proxy(self) -> Optional[str]:
        if self._proxy_cycle is None:
            return None
        return next(self._proxy_cycle)

    def request_kwargs(self) -> dict:
        kw: dict = {"headers": {"User-Agent": self.user_agent(),
                                "Accept-Language": "en-IN,en;q=0.9,hi;q=0.6"}}
        p = self.proxy()
        if p:
            kw["proxies"] = {"http": p, "https": p}
        return kw


ANTIBOT = AntiBot()
