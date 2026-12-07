"""Scanned/native book front-matter filter and cross-page continuation refiner (``engine.book``)."""

from __future__ import annotations

from .patterns import (
    BookPageRole,
)
from .pre_ocr import (
    classify_pre_ocr_role,
    should_skip_page_before_ocr,
)
from .refiner import (
    filter_and_refine_ocr_pages,
)

__all__ = [
    "BookPageRole",
    "classify_pre_ocr_role",
    "filter_and_refine_ocr_pages",
    "should_skip_page_before_ocr",
]
