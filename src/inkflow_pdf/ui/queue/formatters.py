"""Queue item roles, size/time formatters, and preflight status badge helpers."""

from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)

from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QResizeEvent,
)

from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConvertProgress,
    ConvertReport,
    DocKind,
    ErrorCode,
    FilePreflight,
    QueueItemStatus,
    error_message_zh,
)

from inkflow_pdf.ui.contracts import QueueItemState, ThemeMode, ThemeTokens

from inkflow_pdf.ui.theme import (
    get_mono_font,
    get_theme_manager,
    get_ui_font,
    resolve_theme_tokens,
    ui_pt,
)

ROLE_ITEM_STATE: int = int(Qt.ItemDataRole.UserRole) + 1
ROLE_ITEM_ID: int = int(Qt.ItemDataRole.UserRole) + 2
ROLE_THUMBNAIL: int = int(Qt.ItemDataRole.UserRole) + 3

QUEUE_ROW_HEIGHT: int = 84
_CARD_PAD_X: int = 6
_CARD_PAD_Y: int = 4
_THUMB_W: int = 44
_THUMB_H: int = 58


def _repolish(widget: QWidget) -> None:
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)


def _current_tokens(theme: Optional[ThemeTokens | ThemeMode | str] = None) -> ThemeTokens:
    if theme is not None:
        return resolve_theme_tokens(theme)
    mgr = get_theme_manager()
    if mgr is not None:
        return mgr.tokens
    return resolve_theme_tokens(ThemeMode.LIGHT)


def format_file_size(num_bytes: int) -> str:
    """Format byte size into concise human-readable text."""
    size = max(0, int(num_bytes or 0))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024.0:.0f} KB"
    if size < 1024 * 1024 * 1024:
        return f"{size / (1024.0 * 1024.0):.2f} MB"
    return f"{size / (1024.0 * 1024.0 * 1024.0):.2f} GB"


def format_elapsed(seconds: float) -> str:
    """Format elapsed seconds compactly (e.g. ``2.4s`` or ``1m12s``)."""
    sec = max(0.0, float(seconds or 0.0))
    if sec < 60.0:
        return f"{sec:.1f}s"
    mins = int(sec // 60)
    rem = int(round(sec % 60))
    if rem == 60:
        mins += 1
        rem = 0
    return f"{mins}m{rem:02d}s"


def preflight_badge_info(item: QueueItemState) -> tuple[str, str]:
    """Return ``(badge_text, tone)`` describing preflight / semantic state."""
    status = item.status_key
    if status == "PREFLIGHTING":
        return "预检中...", "neutral"
    if status == "LOCKED":
        return "已加密", "warn"
    if status == "INVALID":
        return "异常文件", "err"

    pf = item.preflight
    if pf is not None:
        if pf.needs_password and not pf.password_accepted:
            return "已加密", "warn"
        kind = pf.doc_kind
        if kind == DocKind.NATIVE:
            return "原生文字", "ok"
        if kind == DocKind.SCANNED:
            return "扫描件·需OCR", "warn"
        if kind == DocKind.HYBRID:
            return "图文混合", "info"
        if kind == DocKind.GARBLED:
            return "编码异常", "err"
        if kind == DocKind.ENCRYPTED:
            return "已加密", "warn"
        if kind == DocKind.CORRUPTED:
            return "异常文件", "err"

    if status == "DONE":
        return "已完成", "ok"
    if status == "PARTIAL":
        return "部分完成", "warn"
    if status == "FAILED":
        return "转换失败", "err"
    if status == "CANCELLED":
        return "已取消", "neutral"
    if status == "CONVERTING":
        return "转换中", "info"
    if status == "QUEUED":
        return "排队中", "neutral"
    return "原生文字", "ok"


def format_done_summary(item: QueueItemState) -> str:
    """Build concise completion summary such as ``完成 · 2.4s · 12页 · 3表格``."""
    rep = item.report
    if rep is None:
        return "转换完成" if item.status_key == "DONE" else "部分完成"

    prefix = "完成" if item.status_key == "DONE" else "部分完成"
    parts = [prefix]
    if rep.elapsed_sec > 0:
        parts.append(format_elapsed(rep.elapsed_sec))
    pages = rep.converted_pages or rep.total_pages or item.page_count
    if pages > 0:
        if rep.total_pages > 0 and rep.converted_pages and rep.converted_pages < rep.total_pages:
            parts.append(f"{rep.converted_pages}/{rep.total_pages}页")
        else:
            parts.append(f"{pages}页")
    if rep.tables_detected > 0:
        parts.append(f"{rep.tables_detected}表格")
    elif rep.ocr_pages > 0:
        parts.append(f"OCR {rep.ocr_pages}页")
    elif rep.images_extracted > 0:
        parts.append(f"{rep.images_extracted}图")
    return " · ".join(parts)


def _tone_palette(tokens: ThemeTokens, tone: str) -> tuple[QColor, QColor, QColor]:
    """Return ``(bg, fg, border)`` QColors for a badge tone."""
    t = (tone or "neutral").lower()
    if t == "ok":
        return QColor(tokens.badge_ok_bg), QColor(tokens.badge_ok_fg), QColor(tokens.badge_ok_border)
    if t == "warn":
        return (
            QColor(tokens.badge_warn_bg),
            QColor(tokens.badge_warn_fg),
            QColor(tokens.badge_warn_border),
        )
    if t == "err":
        return (
            QColor(tokens.badge_err_bg),
            QColor(tokens.badge_err_fg),
            QColor(tokens.badge_err_border),
        )
    if t == "info":
        return (
            QColor(tokens.badge_info_bg),
            QColor(tokens.badge_info_fg),
            QColor(tokens.badge_info_border),
        )
    return QColor(tokens.bg_elevated), QColor(tokens.text_secondary), QColor(tokens.border)
