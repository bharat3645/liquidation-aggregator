"""Generate a sample PDF auction notice for the demo (needs reportlab).

Run:  python scripts/make_sample_pdf.py
Produces samples/bank/canara_machinery_auction.pdf
"""
import pathlib

from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.pdfgen import canvas

OUT = pathlib.Path(__file__).resolve().parent.parent / "samples" / "bank" / "canara_machinery_auction.pdf"

LINES = [
    "CANARA BANK — e-Auction Sale Notice (SARFAESI Act, 2002)",
    "",
    "Canara Bank, Asset Recovery Management Branch, Coimbatore, Tamil Nadu,",
    "invites online bids for the e-auction sale of industrial machinery seized",
    "from the borrower's factory premises at SIDCO Industrial Estate, Coimbatore.",
    "",
    "Description of Assets:",
    "1 No. CNC lathe machine (used, working condition), make: LMW.",
    "1 No. DG set diesel generator 125 KVA (used).",
    "2 Nos. air compressor units.",
    "",
    "Reserve Price: Rs. 9,50,000",
    "Earnest Money Deposit (EMD): Rs. 95,000",
    "Date of e-Auction: 24-07-2026, 11:00 AM to 01:00 PM",
    "Last date for submission of EMD: 19-07-2026",
    "Inspection date: 16-07-2026 at site.",
    "",
    "Location: Coimbatore, Tamil Nadu.",
    "Seller: Canara Bank.  Condition: used, working.",
    "Authorised Officer, Canara Bank, Coimbatore. Contact: 9843012345.",
]


def main():
    OUT.parent.mkdir(parents=True, exist_ok=True)
    c = canvas.Canvas(str(OUT), pagesize=A4)
    width, height = A4
    y = height - 2 * cm
    c.setFont("Helvetica", 11)
    for line in LINES:
        c.drawString(2 * cm, y, line)
        y -= 0.7 * cm
    c.showPage()
    c.save()
    print("wrote", OUT)


if __name__ == "__main__":
    main()
