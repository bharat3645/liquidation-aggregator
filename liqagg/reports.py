"""Top-deals report: the actual best deals for a city/region.

Ranking is the flip-economics view (grade first, then net multiple, then net
profit) — not the relevance blend — because this answers "what should I bid on
in <city> this week?". Exposed three ways:

  * CLI:      python manage.py top-deals --region delhi [--limit N] [--pdf]
  * API:      GET /api/topdeals?region=delhi&limit=10
  * PDF:      one summary page + contact details per deal (reportlab)
"""
from __future__ import annotations

from io import BytesIO
from typing import Optional

from .regions import Region, filter_region
from .util import days_until

GRADE_ORDER = {"A+": 0, "A": 1, "B": 2, "C": 3, "D": 4, "F": 5}
_ACTIVE = ("new", "indexed", "needs_review", "approved")


def top_deals(repo, region: Optional[Region] = None, limit: int = 10,
              include_expired: bool = False) -> list:
    """Best active deals, best first. Duplicates/rejected/shelved excluded."""
    ls = [l for l in repo.list_listings(limit=2000) if l.status in _ACTIVE]
    ls = filter_region(ls, region)
    if not include_expired:
        def live(l):
            d = days_until(l.emd_deadline) if l.emd_deadline else None
            return d is None or d >= -0.5
        ls = [l for l in ls if live(l)]

    def key(l):
        return (GRADE_ORDER.get(l.deal_grade, 9),
                -(l.net_multiple if l.net_multiple is not None else -1e9),
                -(l.net_profit_inr if l.net_profit_inr is not None else -1e18))
    return sorted(ls, key=key)[:limit]


def _money(n) -> str:
    return f"Rs. {n:,.0f}" if n is not None else "—"


def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")) if s else ""


def format_contact(c: dict) -> str:
    bits = [c.get("name"), c.get("designation"), c.get("phone"), c.get("email")]
    return " · ".join(str(b) for b in bits if b)


def generate_top_deals_pdf(repo, region: Optional[Region] = None, limit: int = 10,
                           cfg=None) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    from .util import now_iso

    deals = top_deals(repo, region, limit)
    scope = region.name if region else "all regions"

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=14 * mm, rightMargin=14 * mm,
                            topMargin=13 * mm, bottomMargin=13 * mm, title=f"Top deals — {scope}")
    ss = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=ss["Title"], fontSize=15, spaceAfter=2)
    sub = ParagraphStyle("sub", parent=ss["Normal"], fontSize=9, textColor=colors.grey)
    body = ParagraphStyle("b", parent=ss["Normal"], fontSize=9, leading=12.5)
    cell = ParagraphStyle("c", parent=ss["Normal"], fontSize=8.5, leading=11)

    story = [Paragraph(f"Top deals — {_esc(scope)}", h),
             Paragraph(f"Ranked by flip economics (grade → net multiple → net profit) · "
                       f"generated {now_iso()[:10]} · {len(deals)} deal(s)", sub),
             Spacer(1, 8)]

    if not deals:
        story.append(Paragraph("No active deals for this scope yet. Run a scoped crawl first: "
                               "python manage.py run-once --region &lt;id&gt;", body))
    else:
        rows = [["#", "Grade", "Deal", "Reserve", "Net profit", "Net ×", "EMD by", "City"]]
        for i, l in enumerate(deals, 1):
            rows.append([
                str(i), l.deal_grade or "?",
                Paragraph(_esc((l.title or "")[:110]), cell),
                _money(l.reserve_price_inr), _money(l.net_profit_inr),
                f"{l.net_multiple:.2f}x" if l.net_multiple is not None else "—",
                (l.emd_deadline or "—")[:10], l.city or l.state or "—",
            ])
        t = Table(rows, colWidths=[7 * mm, 12 * mm, 62 * mm, 24 * mm, 26 * mm, 14 * mm, 20 * mm, 17 * mm])
        t.setStyle(TableStyle([
            ("FONTSIZE", (0, 0), (-1, -1), 8.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("LINEBELOW", (0, 0), (-1, 0), 0.6, colors.black),
            ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.lightgrey),
            ("VALIGN", (0, 0), (-1, -1), "TOP")]))
        story += [t, Spacer(1, 10)]

        sec = ParagraphStyle("sec", parent=ss["Heading2"], fontSize=11, spaceBefore=8, spaceAfter=3)
        story.append(Paragraph("Who to contact", sec))
        for i, l in enumerate(deals, 1):
            story.append(Paragraph(f"<b>{i}. [{_esc(l.deal_grade or '?')}] {_esc((l.title or '')[:100])}</b>", body))
            meta = (f"{_esc(l.asset_category)} · {_esc(l.condition)} · reserve {_money(l.reserve_price_inr)} · "
                    f"EMD {_money(l.emd_amount_inr)} due {(l.emd_deadline or 'n/a')[:10]} · "
                    f"seller: {_esc(l.seller_entity or 'n/a')}")
            story.append(Paragraph(meta, sub))
            if l.contacts:
                for c in l.contacts[:3]:
                    line = "☎ " + _esc(format_contact(c))
                    if c.get("address"):
                        line += f" — {_esc(c['address'])}"
                    story.append(Paragraph(line, body))
            else:
                story.append(Paragraph("No contact person named in the notice — see the source document.", body))
            if l.source_document_url:
                story.append(Paragraph(f'<link href="{_esc(l.source_document_url)}">'
                                       f'<font color="blue" size="8">{_esc(l.source_document_url[:100])}</font></link>', body))
            story.append(Spacer(1, 6))

    story.append(Paragraph("Estimates use configurable cost assumptions; verify reserve, taxes and "
                           "logistics before bidding. Not financial advice.", sub))
    doc.build(story)
    return buf.getvalue()
