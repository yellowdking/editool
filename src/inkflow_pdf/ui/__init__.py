"""InkFlow PDF desktop UI package.

Keep package-level imports lightweight (pure stdlib contracts only) so importing
``inkflow_pdf.ui.contracts`` never forces PySide6 initialization in headless or
worker processes.
"""

from __future__ import annotations

from inkflow_pdf.ui.contracts import (
    CAPTURE_SCENES,
    ICON_NAMES,
    PREVIEW_CACHE_MAX_PAGES,
    PREVIEW_MAX_EDGE_CANVAS,
    PREVIEW_MAX_EDGE_SELECT,
    PREVIEW_MAX_EDGE_THUMB,
    PreviewKind,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    ThemeTokens,
    WorkbenchProtocol,
)

__all__ = [
    "CAPTURE_SCENES",
    "ICON_NAMES",
    "PREVIEW_CACHE_MAX_PAGES",
    "PREVIEW_MAX_EDGE_CANVAS",
    "PREVIEW_MAX_EDGE_SELECT",
    "PREVIEW_MAX_EDGE_THUMB",
    "PreviewKind",
    "QueueItemState",
    "QueueTaskSpec",
    "ThemeMode",
    "ThemeTokens",
    "WorkbenchProtocol",
]
