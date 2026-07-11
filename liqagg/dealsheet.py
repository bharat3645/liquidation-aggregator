"""One-page deal-sheet PDF per opportunity.

Everything you need to decide and act fast: the net-flip economics with a full
cost breakdown, deadlines, and where to resell (channels + directory links +
your CRM buyers). Rendered with reportlab (already a dependency).
"""
from __future__ import annotations

from io import BytesIO
from typing import Optional

from .util import days_until


def _money(n) -> str:
    return f"Rs. {n:,.0f}" if n is not None else "—"


def generate_dealsheet(repo, listing_id: str, cfg=None) -> Optional[bytes]:
    l = repo.get_listing(listing_id)
    if not l:
        return None
    from .flip.engine import compute_flip
    from .buyers.directory import match_buyers

    flip = compute_flip(l, cfg)
    buyers = match_buyers(repo, l, cfg)

    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm,
                            topMargin=14 * mm, bottomMargin=14 * mm, title="Deal sheet")
    ss = getSampleStyleSheet()
    h = ParagraphStyle("h", parent=ss["Title"], fontSize=15, spaceAfter=2)
    sub = ParagraphStyle("sub", parent=ss["Normal"], fontSize=9, textColor=colors.grey)
    sec = ParagraphStyle("sec", parent=ss["Heading2"], fontSize=11, spaceBefore=10, spaceAfter=4)
    body = ParagraphStyle("b", parent=ss["Normal"], fontSize=9.5, leading=13)

    grade = (flip or {}).get("deal_grade", "?")
    story = [Paragraph(f"Deal sheet — [{grade}] {l.title}", h),
             Paragraph(f"{l.asset_category} · {l.condition} · {l.location_raw or 'location n/a'} · "
                       f"seller: {l.seller_entity or 'n/a'}", sub), Spacer(1, 6)]

    # Economics
    if flip:
        econ = [["Reserve (buy)", _money(l.reserve_price_inr), "Landed cost", _money(flip["landed_cost_inr"])],
                ["Est. market value", _money(l.estimated_market_value_inr), "Net resale", _money(flip["resale_net_inr"])],
                ["Gross margin", f"{(l.estimated_margin or 0)*100:.0f}%", "NET PROFIT", _money(flip["net_profit_inr"])],
                ["Recovery rate", f"{flip['recovery_rate']*100:.0f}%", "Net multiple", f"{flip['net_multiple']}x"]]
        t = Table(econ, colWidths=[38 * mm, 40 * mm, 38 * mm, 40 * mm])
        t.setStyle(TableStyle([
            ("FONTSIZE", (0, 0), (-1, -1), 9.5), ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("TEXTCOLOR", (0, 0), (0, -1), colors.grey), ("TEXTCOLOR", (2, 0), (2, -1), colors.grey),
            ("FONTNAME", (3, 2), (3, 2), "Helvetica-Bold"), ("FONTNAME", (1, 3), (1, 3), "Helvetica-Bold"),
            ("LINEBELOW", (0, 0), (-1, -1), 0.3, colors.lightgrey)]))
        story += [t, Spacer(1, 4)]

        bd = flip["breakdown"]
        story.append(Paragraph("Cost breakdown (landed)", sec))
        rows = [["Reserve price", _money(bd["reserve_price"])],
                ["+ Buyer premium", _money(bd["buyer_premium"])],
                ["+ Transport", _money(bd["transport"])],
                ["+ Refurbishment", _money(bd["refurbishment"])],
                ["+ Storage", _money(bd["storage"])],
                ["+ EMD financing", _money(bd["emd_financing"])],
                ["= Landed cost", _money(flip["landed_cost_inr"])],
                ["Gross resale", _money(flip["gross_resale_inr"])],
                ["– Resale/brokerage fee", _money(bd["resale_fee"])],
                ["= Net resale", _money(flip["resale_net_inr"])]]
        bt = Table(rows, colWidths=[60 * mm, 40 * mm])
        bt.setStyle(TableStyle([("FONTSIZE", (0, 0), (-1, -1), 9), ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                                ("FONTNAME", (0, 6), (-1, 6), "Helvetica-Bold"),
                                ("FONTNAME", (0, 9), (-1, 9), "Helvetica-Bold")]))
        story += [bt]
    else:
        story.append(Paragraph("Flip economics unavailable (missing reserve or market value).", body))

    # Timing
    d = days_until(l.emd_deadline) if l.emd_deadline else None
    story.append(Paragraph("Timing", sec))
    story.append(Paragraph(
        f"EMD deadline: <b>{(l.emd_deadline or 'n/a')[:10]}</b>"
        f"{f' ({d:.0f} days)' if d is not None else ''} &nbsp;·&nbsp; "
        f"Auction: {(l.auction_date or 'n/a')[:10]} ({l.auction_type}) &nbsp;·&nbsp; "
        f"EMD amount: {_money(l.emd_amount_inr)}", body))

    # Contact / nodal persons named in the notice — call them directly.
    if l.contacts:
        from .reports import _esc, format_contact
        story.append(Paragraph("Contact (from the notice)", sec))
        for c in l.contacts[:4]:
            line = f"• {_esc(format_contact(c))}"
            if c.get("address"):
                line += f'<br/><font size="8" color="grey">&nbsp;&nbsp;{_esc(c["address"])}</font>'
            story.append(Paragraph(line, body))
    elif l.contact_info:
        story.append(Paragraph("Contact (from the notice)", sec))
        story.append(Paragraph(f"• {l.contact_info}", body))

    # Resale channels + buyers
    story.append(Paragraph("Where to resell", sec))
    for c in buyers["channels"][:5]:
        story.append(Paragraph(f"• <b>{c['name']}</b> — {c['desc']}", body))
    if buyers["directory_links"]:
        story.append(Spacer(1, 3))
        story.append(Paragraph("Find buyers now: " + " &nbsp;|&nbsp; ".join(
            f'<link href="{dl["url"]}"><font color="blue">{dl["directory"]}: {dl["term"]}</font></link>'
            for dl in buyers["directory_links"][:4]), body))
    crm = buyers["crm_buyers"][:5]
    if crm:
        story.append(Spacer(1, 3))
        story.append(Paragraph("Your buyers: " + "; ".join(
            f"{b['name']}" + (f" ({b['phone']})" if b['phone'] else "") + (f" — {b['city']}" if b['city'] else "")
            for b in crm), body))

    story += [Spacer(1, 8),
              Paragraph("Estimates use configurable cost assumptions; verify reserve, taxes and logistics "
                        "before bidding. Not financial advice.", sub)]
    doc.build(story)
    return buf.getvalue()
