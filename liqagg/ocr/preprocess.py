"""Scan pre-processing (Section 6.3): deskew, denoise, contrast-normalize.

On genuinely poor government scans this often lifts OCR accuracy more than the
model choice. Requires OpenCV (opencv-python); a no-op passthrough if absent.
"""
from __future__ import annotations

from ..logging_setup import get_logger

log = get_logger("ocr.preprocess")


def preprocess_image(image):
    """Take a numpy BGR/gray image, return a cleaned grayscale image.
    Returns the input unchanged if OpenCV isn't available."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return image
    try:
        img = image
        if len(img.shape) == 3:
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        else:
            gray = img
        # Denoise + adaptive threshold for contrast normalization.
        gray = cv2.fastNlMeansDenoising(gray, h=10)
        gray = cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 15)
        # Deskew via minimum-area rectangle of foreground pixels.
        coords = np.column_stack(np.where(gray < 128))
        if coords.size > 0:
            angle = cv2.minAreaRect(coords)[-1]
            angle = -(90 + angle) if angle < -45 else -angle
            if abs(angle) > 0.3:
                (h, w) = gray.shape[:2]
                M = cv2.getRotationMatrix2D((w // 2, h // 2), angle, 1.0)
                gray = cv2.warpAffine(gray, M, (w, h),
                                      flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
        return gray
    except Exception as e:
        log.debug("preprocess failed: %s", e)
        return image
