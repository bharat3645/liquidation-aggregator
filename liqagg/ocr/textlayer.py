"""PDF text-layer extraction, unlocking, and language detection.

The text-layer path is the always-available fallback OCR: many government/bank
PDFs carry a real text layer, and extracting it is faster and more accurate than
rasterise+OCR. Only genuinely scanned pages fall through to PaddleOCR.
"""
from __future__ import annotations

from ..logging_setup import get_logger

log = get_logger("ocr.textlayer")

# Unicode block -> language, for routing to the right OCR model / for tagging.
_SCRIPT_RANGES = [
    ("hi", 0x0900, 0x097F),   # Devanagari (Hindi/Marathi)
    ("ta", 0x0B80, 0x0BFF),   # Tamil
    ("te", 0x0C00, 0x0C7F),   # Telugu
    ("kn", 0x0C80, 0x0CFF),   # Kannada
    ("bn", 0x0980, 0x09FF),   # Bengali
    ("gu", 0x0A80, 0x0AFF),   # Gujarati
]


def detect_language(text: str) -> str:
    """Best-effort language/script detection. Uses langdetect if installed,
    else a fast Unicode-block heuristic."""
    if not text or not text.strip():
        return "en"
    try:
        from langdetect import detect  # type: ignore
        code = detect(text)
        return {"mr": "hi"}.get(code, code)
    except Exception:
        pass
    counts = {lang: 0 for lang, _, _ in _SCRIPT_RANGES}
    for ch in text[:2000]:
        cp = ord(ch)
        for lang, lo, hi in _SCRIPT_RANGES:
            if lo <= cp <= hi:
                counts[lang] += 1
                break
    best = max(counts, key=counts.get)
    return best if counts[best] > 5 else "en"


def unlock_pdf(path: str) -> str:
    """Strip copy-protection flags from a public PDF (Section 6.5). Returns a
    path to an unlocked copy if pikepdf is available and needed, else the input."""
    try:
        import pikepdf  # type: ignore
    except Exception:
        return path
    out = path + ".unlocked.pdf"
    import os
    if os.path.exists(out):
        return out
    try:
        with pikepdf.open(path) as pdf:
            # Only rewrite when there's actually a restriction/encryption to strip.
            if not pdf.is_encrypted:
                return path
            pdf.save(out)
        return out
    except Exception as e:
        log.info("pdf unlock skipped for %s: %s", path, e)
        return path


def extract_text_layer(path: str) -> str:
    """Extract embedded text from a PDF. Tries pdfplumber, then pypdf."""
    text = ""
    try:
        import pdfplumber  # type: ignore
        with pdfplumber.open(path) as pdf:
            parts = []
            for page in pdf.pages:
                parts.append(page.extract_text() or "")
            text = "\n".join(parts)
    except Exception as e:
        log.debug("pdfplumber failed on %s: %s", path, e)
    if len(text.strip()) < 20:
        try:
            from pypdf import PdfReader  # type: ignore
            reader = PdfReader(path)
            text = "\n".join((pg.extract_text() or "") for pg in reader.pages)
        except Exception as e:
            log.debug("pypdf failed on %s: %s", path, e)
    return text
