"""Table extraction (Section 6.4).

Asset lists with per-item reserve prices are tabular; plain OCR scrambles them.
Uses pdfplumber's table extraction on text PDFs, and img2table on images when
available. Returns a flat text rendering appended to the OCR output so the LLM
sees clean rows.
"""
from __future__ import annotations

from ..logging_setup import get_logger

log = get_logger("ocr.tables")


def extract_tables_from_pdf(path: str) -> str:
    """Return a text rendering of tables found in a (text-layer) PDF."""
    try:
        import pdfplumber  # type: ignore
    except Exception:
        return ""
    lines: list[str] = []
    try:
        with pdfplumber.open(path) as pdf:
            for pi, page in enumerate(pdf.pages):
                for table in page.extract_tables() or []:
                    lines.append(f"[table p{pi + 1}]")
                    for row in table:
                        cells = [("" if c is None else str(c)).strip() for c in row]
                        if any(cells):
                            lines.append(" | ".join(cells))
    except Exception as e:
        log.debug("pdf table extraction failed on %s: %s", path, e)
    return "\n".join(lines)


def extract_tables_from_image(image) -> str:
    """Return text of tables detected in an image via img2table (optional)."""
    try:
        from img2table.document import Image as I2TImage  # type: ignore
        from img2table.ocr import TesseractOCR  # type: ignore
    except Exception:
        return ""
    try:
        import tempfile
        import cv2
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
            cv2.imwrite(tf.name, image)
            doc = I2TImage(tf.name)
            tables = doc.extract_tables(ocr=TesseractOCR())
        out = []
        for t in tables:
            out.append(t.df.to_string(index=False))
        return "\n".join(out)
    except Exception as e:
        log.debug("img2table failed: %s", e)
        return ""
