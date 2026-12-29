"""Screen capture (mss) and OCR (RapidOCR with Tesseract fallback)."""

try:
    import mss as _mss
except ImportError:
    _mss = None

try:
    import numpy as np
except ImportError:
    np = None

import config

_RAPIDOCR = None


def grab_screen(monitor=None):
    """Capture a monitor as an RGB numpy image."""
    if _mss is None or np is None:
        raise RuntimeError(
            "Screenshot needs the 'mss' and 'numpy' packages."
        )
    idx = config.SCREENSHOT_MONITOR if monitor is None else int(monitor)
    with _mss.mss() as sct:
        mons = sct.monitors
        if not (0 <= idx < len(mons)):
            idx = 1 if len(mons) > 1 else 0
        shot = sct.grab(mons[idx])
    return np.frombuffer(shot.rgb, dtype=np.uint8).reshape(
        shot.height, shot.width, 3
    )


def ocr_image(arr):
    """Extract text from an RGB numpy image array."""
    global _RAPIDOCR
    try:
        from rapidocr_onnxruntime import RapidOCR

        if _RAPIDOCR is None:
            _RAPIDOCR = RapidOCR()
        result, _ = _RAPIDOCR(arr)
        return "\n".join(str(line[1]) for line in result) if result else ""
    except ImportError:
        pass
    try:
        import pytesseract
        from PIL import Image

        return pytesseract.image_to_string(Image.fromarray(arr))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            "OCR needs 'rapidocr-onnxruntime' or Tesseract + pytesseract. "
            f"({exc})"
        )
