"""Global, thread-safe token-bucket rate limiter (Section 3.5).

The reference architecture keeps rate limits in Redis so they are global across
the whole worker fleet. On a single machine we keep them in-process but still
*global across all worker threads* keyed per source, which is the property that
actually matters: scaling worker threads must not multiply a source's hit rate.
"""
from __future__ import annotations

import threading
import time
from typing import Dict


class _Bucket:
    __slots__ = ("capacity", "tokens", "refill_per_sec", "updated", "lock")

    def __init__(self, rpm: int):
        rpm = max(1, int(rpm))
        self.capacity = float(rpm)
        self.tokens = float(rpm)
        self.refill_per_sec = rpm / 60.0
        self.updated = time.monotonic()
        self.lock = threading.Lock()

    def acquire(self, max_wait: float = 30.0) -> bool:
        deadline = time.monotonic() + max_wait
        while True:
            with self.lock:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.refill_per_sec)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return True
                needed = (1.0 - self.tokens) / self.refill_per_sec
            if time.monotonic() + needed > deadline:
                time.sleep(max(0.0, deadline - time.monotonic()))
                return False
            time.sleep(min(needed, 1.0))


class RateLimiter:
    def __init__(self):
        self._buckets: Dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def acquire(self, source_id: str, rpm: int, max_wait: float = 30.0) -> bool:
        with self._lock:
            b = self._buckets.get(source_id)
            if b is None or int(b.capacity) != int(rpm):
                b = _Bucket(rpm)
                self._buckets[source_id] = b
        return b.acquire(max_wait=max_wait)


# Process-global limiter shared by every crawler thread.
LIMITER = RateLimiter()
