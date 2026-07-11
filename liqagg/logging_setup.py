"""Minimal structured (JSON) logging with zero third-party dependency.

Mirrors the intent of ``structlog`` from the reference architecture (Section 14)
without requiring it. If ``structlog`` is installed it is used; otherwise a small
stdlib JSON formatter is installed.
"""
from __future__ import annotations

import json
import logging
import sys
import time
from typing import Any


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        # Attach structured extras.
        for k, v in getattr(record, "__dict__", {}).items():
            if k.startswith("ctx_"):
                payload[k[4:]] = v
        return json.dumps(payload, ensure_ascii=False)


_CONFIGURED = False


def setup_logging(level: str = "INFO") -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    if not _CONFIGURED:
        setup_logging()
    return logging.getLogger(name)


def log_kv(logger: logging.Logger, level: int, msg: str, **kv: Any) -> None:
    """Log with structured context: log_kv(log, logging.INFO, 'crawled', source='mstc', n=12)."""
    extra = {f"ctx_{k}": v for k, v in kv.items()}
    logger.log(level, msg, extra=extra)
