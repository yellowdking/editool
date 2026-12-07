"""Interactive PDF page preview, recognition zone canvas, and preflight report facade (``ui.preview``)."""

from __future__ import annotations

from inkflow_pdf.ui.preview.thumbs import (
    PageThumbDelegate,
    PageThumbListModel,
    PageThumbListView,
    ROLE_PAGE_CHECKED,
    ROLE_PAGE_NUM,
    ROLE_PAGE_PIXMAP,
    ROLE_PAGE_WARN,
    THUMB_ROW_HEIGHT,
    THUMB_STRIP_WIDTH,
    _PAGE_NUM_RE,
    _current_tokens,
    _repolish,
    extract_warning_page_number,
)
from inkflow_pdf.ui.preview.cards import (
    _EDGE_HIT_PAD,
    _HANDLE_CURSORS,
    _HANDLE_HIT_PAD,
    _HANDLE_RADIUS,
    _MetricTile,
    _WarningRowCard,
    _ZONE_GAP,
    _ZONE_MIN_H,
    _ZONE_MIN_W,
    _ZONE_SNAP_EPS,
    _ZoneTogglePill,
    _clamp,
)
from inkflow_pdf.ui.preview.zone_canvas import (
    PdfZoneCanvas,
)
from inkflow_pdf.ui.preview.builders_mixin import (
    PreviewBuildersMixin,
)
from inkflow_pdf.ui.preview.zone_report_mixin import (
    PreviewZoneReportMixin,
)
from inkflow_pdf.ui.preview.panel import (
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
