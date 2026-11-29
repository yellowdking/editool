"""OCR subsystem for InkFlow PDF (OCR Hub PP-OCRv6 + Windows WinRT offline fallback)."""

from __future__ import annotations

from typing import Any

from .base import (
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
    "WinRTOCRBackend",
    "clear_ocr_hub_probe_cache",
    "get_default_ocr_backend",
    "parse_ocr_hub_endpoint",
    "probe_ocr_hub",
    "rebuild_ocr_page",
    "resolve_ocr_backend",
]


def __getattr__(name: str) -> Any:
    if name in ("WinRTOCRBackend", "get_default_ocr_backend"):
        from . import winrt_ocr

        return getattr(winrt_ocr, name)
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
