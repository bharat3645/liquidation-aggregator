"""Alerting engine (Section 11).

Configurable trigger rules (relevance AND margin AND deadline window), multiple
channels (console, Discord, Telegram, email), deadline-aware urgency, and alert
dedup via the ``alerts_sent`` table so re-processing never re-fires an alert.
"""
from __future__ import annotations

import json
import smtplib
from email.mime.text import MIMEText
from typing import Optional

from ..config import get_config
from ..logging_setup import get_logger
from ..models import Listing
from ..util import days_until

log = get_logger("alerting")

try:
    import requests as _requests
except Exception:  # pragma: no cover
    _requests = None


def evaluate(listing: Listing, cfg=None) -> dict:
    cfg = cfg or get_config()
    r = cfg.get("alerting.rules", {})
    rel_min = float(r.get("relevance_min", 0.6))
    margin_min = float(r.get("margin_min", 0.2))
    within_days = float(r.get("deadline_within_days", 30))
    urgent_days = float(r.get("urgent_deadline_days", 3))

    target_mult = float(cfg.get("flip.target_net_multiple", 3.0))

    reasons = []
    ok_rel = (listing.relevance_score or 0) >= rel_min
    ok_margin = listing.estimated_margin is not None and listing.estimated_margin >= margin_min
    ok_flip = listing.net_multiple is not None and listing.net_multiple >= target_mult
    d = days_until(listing.emd_deadline) if listing.emd_deadline else None
    ok_deadline = (d is None) or (d >= -0.5 and d <= within_days)

    if not ok_rel:
        reasons.append(f"relevance {listing.relevance_score:.2f}<{rel_min}")
    if not (ok_margin or ok_flip):
        reasons.append("neither margin nor net-multiple target met")
    if not ok_deadline:
        reasons.append("deadline outside window")

    # Deal quality drives urgency: a target-hitting net multiple is always urgent.
    urgency = "urgent" if (ok_flip or (d is not None and d <= urgent_days)) else "normal"
    passed = ok_rel and (ok_margin or ok_flip) and ok_deadline
    rule = f"rel>={rel_min}&(margin>={margin_min} OR net_mult>={target_mult})&deadline<={within_days}d"
    return {"alert": passed, "rule": rule, "urgency": urgency, "reason": "; ".join(reasons)}


def format_alert(listing: Listing, urgency: str = "normal") -> str:
    d = days_until(listing.emd_deadline) if listing.emd_deadline else None
    dl = f"{listing.emd_deadline} ({d:.0f}d)" if d is not None else "n/a"
    mv = f"₹{listing.estimated_market_value_inr:,.0f}" if listing.estimated_market_value_inr else "n/a"
    rp = f"₹{listing.reserve_price_inr:,.0f}" if listing.reserve_price_inr else "n/a"
    margin = f"{listing.estimated_margin*100:.0f}%" if listing.estimated_margin is not None else "n/a"
    net_profit = f"₹{listing.net_profit_inr:,.0f}" if listing.net_profit_inr is not None else "n/a"
    net_mult = f"{listing.net_multiple:.2f}x" if listing.net_multiple is not None else "n/a"
    grade = listing.deal_grade or "?"
    tag = "🔴 URGENT" if urgency == "urgent" else "🟢"
    contact_line = ""
    if listing.contacts:
        c0 = listing.contacts[0]
        who = ", ".join(str(x) for x in
                        [c0.get("name"), c0.get("designation"), c0.get("phone"), c0.get("email")] if x)
        if who:
            contact_line = f"Contact: {who}\n"
    return (
        f"{tag} [{grade}] {listing.title}\n"
        f"Category: {listing.asset_category} | Condition: {listing.condition}\n"
        f"Reserve: {rp} | Est. market: {mv} | Gross margin: {margin}\n"
        f"NET flip: profit {net_profit} | net multiple {net_mult} (after all costs)\n"
        f"Relevance: {listing.relevance_score:.2f} | Confidence: {listing.extraction_confidence:.2f}\n"
        f"Location: {listing.location_raw or 'n/a'} | Seller: {listing.seller_entity or 'n/a'}\n"
        f"{contact_line}"
        f"EMD deadline: {dl}\n"
        f"Source: {listing.source_document_url or 'n/a'}"
    )


# ------------------------------------------------------------------ channels
def _send_console(msg: str, urgency: str) -> bool:
    print("\n" + "=" * 60 + f"\n[ALERT:{urgency}]\n{msg}\n" + "=" * 60)
    return True


def _send_discord(msg: str, cfg) -> bool:
    url = cfg.get("alerting.discord_webhook", "")
    if not url or _requests is None:
        return False
    try:
        r = _requests.post(url, json={"content": msg[:1900]}, timeout=10)
        return r.status_code < 300
    except Exception as e:
        log.warning("discord alert failed: %s", e)
        return False


def _send_telegram(msg: str, cfg) -> bool:
    token = cfg.get("alerting.telegram_bot_token", "")
    chat = cfg.get("alerting.telegram_chat_id", "")
    if not token or not chat or _requests is None:
        return False
    try:
        r = _requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                           json={"chat_id": chat, "text": msg[:4000]}, timeout=10)
        return r.status_code < 300
    except Exception as e:
        log.warning("telegram alert failed: %s", e)
        return False


def _send_email(msg: str, cfg) -> bool:
    e = cfg.get("alerting.email", {})
    if not e or not e.get("enabled"):
        return False
    try:
        mime = MIMEText(msg)
        mime["Subject"] = "Liquidation alert"
        mime["From"] = e.get("username", "")
        mime["To"] = e.get("to", "")
        with smtplib.SMTP(e["smtp_host"], int(e.get("smtp_port", 587)), timeout=15) as s:
            s.starttls()
            s.login(e["username"], e["password"])
            s.sendmail(e["username"], [e["to"]], mime.as_string())
        return True
    except Exception as ex:
        log.warning("email alert failed: %s", ex)
        return False


def _dispatch(channel: str, msg: str, urgency: str, cfg) -> bool:
    if channel == "console":
        return _send_console(msg, urgency)
    if channel == "discord":
        return _send_discord(msg, cfg)
    if channel == "telegram":
        return _send_telegram(msg, cfg)
    if channel == "email":
        return _send_email(msg, cfg)
    return False


def process_listing_alert(repo, listing: Listing, cfg=None) -> list[str]:
    """Evaluate rules and dispatch to configured channels (deduped). Returns sent channels."""
    cfg = cfg or get_config()
    verdict = evaluate(listing, cfg)
    if not verdict["alert"]:
        return []
    channels = cfg.get("alerting.channels", ["console"])
    urgency = verdict["urgency"]
    msg = format_alert(listing, urgency)
    sent = []
    for ch in channels:
        if repo.alert_already_sent(listing.id, ch):
            continue
        if _dispatch(ch, msg, urgency, cfg):
            repo.record_alert(listing.id, ch, verdict["rule"])
            sent.append(ch)
    if sent:
        log.info("alerted %s via %s (%s)", listing.id, sent, urgency)
    return sent
