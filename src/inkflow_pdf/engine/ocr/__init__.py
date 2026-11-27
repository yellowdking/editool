"""Offline OCR subsystem for InkFlow PDF (Windows WinRT OCR single-track)."""

from __future__ import annotations

from typing import Any

from .base import (
    NullOCRBackend,
    OCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
)

__all__ = [
    "NullOCRBackend",
    "OCRBackend",
    "OCRLine",
    "OCRPageResult",
    "OCRWord",
    "WinRTOCRBackend",
    "get_default_ocr_backend",
    "rebuild_ocr_page",
]


def __getattr__(name: str) -> Any:
    if name in ("WinRTOCRBackend", "get_default_ocr_backend"):
        from . import winrt_ocr

        return getattr(winrt_ocr, name)
    if name == "rebuild_ocr_page":
        from . import layout_rebuilder

        return getattr(layout_rebuilder, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
