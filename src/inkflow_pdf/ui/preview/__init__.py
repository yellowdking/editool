"""Interactive PDF page preview, recognition zone canvas, and preflight report facade (``ui.preview``)."""

from __future__ import annotations

from .thumbs import (
    PageThumbDelegate,
    PageThumbListModel,
    PageThumbListView,
    ROLE_PAGE_CHECKED,
    ROLE_PAGE_NUM,
    ROLE_PAGE_PIXMAP,
    ROLE_PAGE_WARN,
    THUMB_ROW_HEIGHT,
    THUMB_STRIP_WIDTH,
    extract_warning_page_number,
)
from .zone_canvas import (
    PdfZoneCanvas,
)
from .builders_mixin import (
    PreviewBuildersMixin,
)
from .zone_report_mixin import (
    PreviewZoneReportMixin,
)
from .panel import (
    PreviewPanel,
)

__all__ = [
    "PageThumbDelegate",
    "PageThumbListModel",
    "PageThumbListView",
    "PdfZoneCanvas",
    "PreviewPanel",
    "THUMB_ROW_HEIGHT",
    "THUMB_STRIP_WIDTH",
    "extract_warning_page_number",
]
