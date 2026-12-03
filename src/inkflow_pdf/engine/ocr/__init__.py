"""OCR subsystem for InkFlow PDF (OCR Hub PP-OCRv6 + Vision/WinRT offline fallback)."""

from __future__ import annotations

import sys
import threading
from typing import Any

from .base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    NullOCRBackend,
    OCRBackend,
    OCRHubProbeResult,
    OCRLine,
    OCRPageResult,
    OCRWord,
)

__all__ = [
    "AutoFallbackOCRBackend",
    "DEFAULT_OCR_HUB_URL",
    "NullOCRBackend",
    "OCRBackend",
    "OCRHubBackend",
    "OCRHubProbeResult",
    "OCRLine",
    "OCRPageResult",
    "OCRWord",
    "OFFICIAL_OCR_HUB_URL",
    "VisionOCRBackend",
    "WinRTOCRBackend",
    "clear_ocr_hub_probe_cache",
    "get_default_ocr_backend",
    "parse_ocr_hub_endpoint",
    "probe_ocr_hub",
    "rebuild_ocr_page",
    "reset_default_ocr_backend",
    "resolve_ocr_backend",
]

_DEFAULT_BACKEND_LOCK = threading.Lock()
_DEFAULT_BACKEND_INSTANCE: OCRBackend | None = None


def get_default_ocr_backend() -> OCRBackend:
    """Return process-wide singleton offline OCR backend (Vision, WinRT, or NullOCRBackend)."""
    global _DEFAULT_BACKEND_INSTANCE
    with _DEFAULT_BACKEND_LOCK:
        if _DEFAULT_BACKEND_INSTANCE is not None:
            return _DEFAULT_BACKEND_INSTANCE

        candidate: OCRBackend | None = None
        if sys.platform == "darwin":
            from .vision_ocr import VisionOCRBackend

            candidate = VisionOCRBackend()
        elif sys.platform == "win32":
            from .winrt_ocr import WinRTOCRBackend

            candidate = WinRTOCRBackend()

        if candidate is not None:
            if candidate.is_available():
                _DEFAULT_BACKEND_INSTANCE = candidate
            else:
                reason = candidate.unavailable_reason()
                candidate.close()
                _DEFAULT_BACKEND_INSTANCE = NullOCRBackend(reason=reason)
        else:
            _DEFAULT_BACKEND_INSTANCE = NullOCRBackend(reason=DEFAULT_OCR_UNAVAILABLE_GUIDE)
        return _DEFAULT_BACKEND_INSTANCE


def reset_default_ocr_backend() -> None:
    """Close and clear the cached singleton OCR backend (useful for tests/shutdown)."""
    global _DEFAULT_BACKEND_INSTANCE
    with _DEFAULT_BACKEND_LOCK:
        if _DEFAULT_BACKEND_INSTANCE is not None:
            try:
                _DEFAULT_BACKEND_INSTANCE.close()
            except Exception:
                pass
            _DEFAULT_BACKEND_INSTANCE = None


def __getattr__(name: str) -> Any:
    if name == "WinRTOCRBackend":
        from . import winrt_ocr

        return getattr(winrt_ocr, name)
    if name == "VisionOCRBackend":
        from . import vision_ocr

        return getattr(vision_ocr, name)
    if name in (
        "AutoFallbackOCRBackend",
        "DEFAULT_OCR_HUB_URL",
        "OCRHubBackend",
        "OFFICIAL_OCR_HUB_URL",
        "clear_ocr_hub_probe_cache",
        "parse_ocr_hub_endpoint",
        "probe_ocr_hub",
        "resolve_ocr_backend",
    ):
        from . import ocr_hub

        return getattr(ocr_hub, name)
    if name == "rebuild_ocr_page":
        from . import layout_rebuilder

        return getattr(layout_rebuilder, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
