"""OCR engine (Section 6.1).

PaddleOCR is the preferred backend (best on skewed, low-DPI, table-heavy Indian
government scans). It is optional: if a PDF has a usable text layer we use that
directly, and if PaddleOCR isn't installed we degrade to text-layer extraction
so the pipeline always runs.

  ocr_document(path) -> OcrResult(text, language, status, method, is_multi_lot)
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ..config import get_config
from ..logging_setup import get_logger
from .preprocess import preprocess_image
from .tables import extract_tables_from_pdf, extract_tables_from_image
from .textlayer import detect_language, extract_text_layer, unlock_pdf

log = get_logger("ocr.engine")

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp"}

# language code -> PaddleOCR model name
_PADDLE_LANG = {
    "en": "en", "hi": "devanagari", "mr": "devanagari", "ta": "ta",
    "te": "te", "kn": "ka", "bn": "bn", "gu": "gu",
}

_PADDLE_CACHE: dict[str, object] = {}


@dataclass
class OcrResult:
    text: str = ""
    language: str = "en"
    status: str = "pending"        # done | partial | failed | skipped
    method: str = "none"           # text_layer | paddleocr | none
    is_multi_lot: bool = False


def _multilot_hint(text: str) -> bool:
    t = (text or "").lower()
    signals = t.count("reserve price") + t.count("lot no") + t.count("sl.no") + t.count("sr no")
    return signals >= 3


def _get_paddle(lang_code: str):
    model = _PADDLE_LANG.get(lang_code, "en")
    if model in _PADDLE_CACHE:
        return _PADDLE_CACHE[model]
    from paddleocr import PaddleOCR  # type: ignore
    ocr = PaddleOCR(use_angle_cls=True, lang=model, show_log=False)
    _PADDLE_CACHE[model] = ocr
    return ocr


def _rasterize_pdf(path: str, dpi: int = 200):
    """Yield numpy images for each PDF page (PyMuPDF preferred, then pdf2image)."""
    try:
        import fitz  # PyMuPDF
        import numpy as np
        doc = fitz.open(path)
        for page in doc:
            pix = page.get_pixmap(dpi=dpi)
            img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
            if pix.n == 4:
                img = img[:, :, :3]
            yield img
        return
    except Exception:
        pass
    try:
        from pdf2image import convert_from_path  # type: ignore
        import numpy as np
        for im in convert_from_path(path, dpi=dpi):
            yield np.array(im)[:, :, ::-1]  # RGB->BGR
    except Exception as e:
        log.warning("cannot rasterize %s (install PyMuPDF or pdf2image): %s", path, e)


def _paddle_ocr_image(image, lang_code: str, preprocess: bool) -> str:
    try:
        img = preprocess_image(image) if preprocess else image
        ocr = _get_paddle(lang_code)
        result = ocr.ocr(img, cls=True)
        lines = []
        for block in (result or []):
            for line in (block or []):
                try:
                    lines.append(line[1][0])
                except Exception:
                    continue
        return "\n".join(lines)
    except Exception as e:
        log.warning("paddle OCR failed: %s", e)
        return ""


def _ocr_pdf_paddle(path: str, languages, preprocess: bool) -> str:
    lang = (languages or ["en"])[0]
    out = []
    for image in _rasterize_pdf(path):
        out.append(_paddle_ocr_image(image, lang, preprocess))
        tbl = extract_tables_from_image(image)
        if tbl:
            out.append(tbl)
    return "\n".join(p for p in out if p)


def ocr_document(path: str, engine: Optional[str] = None,
                 languages: Optional[list[str]] = None, preprocess: Optional[bool] = None) -> OcrResult:
    cfg = get_config()
    engine = engine or cfg.get("engines.ocr.engine", "auto")
    languages = languages or cfg.get("engines.ocr.languages", ["en"])
    preprocess = cfg.get("engines.ocr.preprocess", True) if preprocess is None else preprocess

    ext = Path(path).suffix.lower()

    if ext == ".pdf":
        upath = unlock_pdf(path)
        text = extract_text_layer(upath)
        tbl = extract_tables_from_pdf(upath)
        combined = (text + (("\n" + tbl) if tbl else "")).strip()
        has_text_layer = len(text.strip()) >= 40

        if has_text_layer or engine in ("pdfplumber", "none"):
            lang = detect_language(text)
            status = "done" if combined else "skipped"
            return OcrResult(combined, lang, status, "text_layer", _multilot_hint(combined))

        if engine in ("paddleocr", "auto"):
            paddle_text = _ocr_pdf_paddle(upath, languages, preprocess)
            if paddle_text.strip():
                full = (paddle_text + (("\n" + tbl) if tbl else "")).strip()
                return OcrResult(full, detect_language(paddle_text), "done", "paddleocr", _multilot_hint(full))

        lang = detect_language(combined)
        return OcrResult(combined, lang, "partial" if combined else "failed",
                         "text_layer", _multilot_hint(combined))

    if ext in IMAGE_EXTS:
        if engine in ("paddleocr", "auto"):
            try:
                import cv2
                image = cv2.imread(path)
            except Exception:
                image = None
            if image is not None:
                txt = _paddle_ocr_image(image, (languages or ["en"])[0], preprocess)
                if txt.strip():
                    return OcrResult(txt, detect_language(txt), "done", "paddleocr", _multilot_hint(txt))
        log.info("no OCR backend for image %s (install paddleocr); skipping", path)
        return OcrResult("", "en", "skipped", "none", False)

    # Plain text-ish files.
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        text = ""
    return OcrResult(text, detect_language(text), "done" if text.strip() else "skipped",
                     "text_layer", _multilot_hint(text))
