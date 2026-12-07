"""Multi-strategy PDF table detection & cross-page merging facade (``engine.tables``)."""

from __future__ import annotations

from .cells_geometry import (
    DEFAULT_CROSS_PAGE_OVERLAP,
    MAX_WORD_TABLE_COLS,
    clamp_table_columns,
    logger,
)
from .merger import (
    column_boundary_overlap,
    detect_and_enhance_tables,
    merge_cross_page_tables,
    release_pdfplumber_caches,
)

__all__ = [
    "DEFAULT_CROSS_PAGE_OVERLAP",
    "MAX_WORD_TABLE_COLS",
    "clamp_table_columns",
    "column_boundary_overlap",
    "detect_and_enhance_tables",
    "merge_cross_page_tables",
]
