"""Virtualized batch PDF queue list and per-file inline quick bar.

Strictly built on ``QListView`` + ``QAbstractListModel`` + custom
``QStyledItemDelegate`` (zero per-row QWidget instantiation) so 100+ PDF batches
scroll smoothly at 60fps with minimal memory overhead.

Each card (84px row slot / 76px painted card) displays:
- Lazy-loaded first-page micro-thumbnail (<= 120px via ``PreviewService``)
- Elided filename (full path in tooltip) + monospace file size & page count
- Semantic preflight capsule: 原生文字 / 扫描件·需OCR / 图文混合 / 编码异常 / 已加密 / 异常文件
- Converting state: smooth progress bar + monospace page progress & elapsed time
- Completed state: concise green summary + inline action hotzones
  (打开 Word / 定位 / 体检报告 / 强制OCR重转)
- Encrypted state: prominent ``输入密码解锁`` action pill
- Clean selection highlight with left accent bar + top-right quick utility icons

Below the list sits ``SelectedItemQuickBar`` which provides strictly per-file
``page_range`` inline editing (with real-time validation) and inline password
unlocking without ever polluting global conversion options.
"""

from __future__ import annotations

import os
from pathlib import Path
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
from inkflow_pdf.core.page_range import PageRangeError, format_page_range, parse_page_range
from inkflow_pdf.ui.contracts import QueueItemState, ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_icon, paint_icon
from inkflow_pdf.ui.theme import (
    get_mono_font,
    get_theme_manager,
    get_ui_font,
    resolve_theme_tokens,
    ui_pt,
)
from inkflow_pdf.ui.widgets.common import IconButton, StatusBadge
from inkflow_pdf.ui.widgets.drop_zone import normalize_pdf_key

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


# ---------------------------------------------------------------------------
# Virtualized Queue Model
# ---------------------------------------------------------------------------


class QueueListModel(QAbstractListModel):
    """Lightweight virtualized list model storing ``QueueItemState`` view-models."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._items: list[QueueItemState] = []
        self._id_to_row: dict[str, int] = {}
        self._path_keys: set[str] = set()
        self._thumbs: dict[str, QPixmap] = {}

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        if row < 0 or row >= len(self._items):
            return None
        item = self._items[row]
        if role == int(Qt.ItemDataRole.DisplayRole):
            return item.file_name
        if role == int(Qt.ItemDataRole.ToolTipRole):
            lines = [item.file_path]
            meta = []
            if item.file_size > 0:
                meta.append(format_file_size(item.file_size))
            if item.page_count > 0:
                meta.append(f"{item.page_count} 页")
            badge_text, _ = preflight_badge_info(item)
            meta.append(badge_text)
            lines.append(" · ".join(meta))
            if item.is_empty_page_selection:
                lines.append("页码范围：未选择（请至少勾选 1 页）")
            elif item.page_range:
                lines.append(f"页码范围：{item.page_range}")
            if item.error_message:
                lines.append(f"提示：{item.error_message}")
            return "\n".join(lines)
        if role == ROLE_ITEM_STATE:
            return item
        if role == ROLE_ITEM_ID:
            return item.item_id
        if role == ROLE_THUMBNAIL:
            return self._thumbs.get(item.item_id)
        return None

    def _rebuild_indices(self) -> None:
        self._id_to_row = {it.item_id: idx for idx, it in enumerate(self._items)}
        self._path_keys = {normalize_pdf_key(it.file_path) for it in self._items if it.file_path}

    def has_path(self, file_path: str) -> bool:
        key = normalize_pdf_key(file_path)
        return bool(key and key in self._path_keys)

    def add_items(self, items: Sequence[QueueItemState]) -> list[QueueItemState]:
        to_add: list[QueueItemState] = []
        for it in items:
            key = normalize_pdf_key(it.file_path)
            if key and key in self._path_keys:
                continue
            if it.item_id in self._id_to_row:
                continue
            if key:
                self._path_keys.add(key)
            to_add.append(it)

        if not to_add:
            return []

        start = len(self._items)
        end = start + len(to_add) - 1
        self.beginInsertRows(QModelIndex(), start, end)
        for offset, it in enumerate(to_add):
            self._items.append(it)
            self._id_to_row[it.item_id] = start + offset
        self.endInsertRows()
        return to_add

    def remove_item(self, item_id: str) -> Optional[QueueItemState]:
        row = self._id_to_row.get(item_id)
        if row is None or row < 0 or row >= len(self._items):
            return None
        self.beginRemoveRows(QModelIndex(), row, row)
        removed = self._items.pop(row)
        self._thumbs.pop(item_id, None)
        self._rebuild_indices()
        self.endRemoveRows()
        return removed

    def move_item(self, item_id: str, delta: int) -> bool:
        """Move ``item_id`` up (``delta < 0``) or down (``delta > 0``) in queue order."""
        row = self._id_to_row.get(item_id)
        if row is None or len(self._items) <= 1 or delta == 0:
            return False
        target = max(0, min(len(self._items) - 1, row + int(delta)))
        if target == row:
            return False
        dest = target if target < row else target + 1
        self.beginMoveRows(QModelIndex(), row, row, QModelIndex(), dest)
        moved = self._items.pop(row)
        self._items.insert(target, moved)
        self._rebuild_indices()
        self.endMoveRows()
        return True

    def clear_completed(self) -> list[QueueItemState]:
        kept: list[QueueItemState] = []
        removed: list[QueueItemState] = []
        for it in self._items:
            if it.status_key in ("DONE", "PARTIAL"):
                removed.append(it)
            else:
                kept.append(it)
        if not removed:
            return []
        self.beginResetModel()
        self._items = kept
        for it in removed:
            self._thumbs.pop(it.item_id, None)
        self._rebuild_indices()
        self.endResetModel()
        return removed

    def clear_failed(self) -> list[QueueItemState]:
        """Remove all FAILED / INVALID / CANCELLED items from the queue."""
        kept: list[QueueItemState] = []
        removed: list[QueueItemState] = []
        for it in self._items:
            if it.status_key in ("FAILED", "INVALID", "CANCELLED"):
                removed.append(it)
            else:
                kept.append(it)
        if not removed:
            return []
        self.beginResetModel()
        self._items = kept
        for it in removed:
            self._thumbs.pop(it.item_id, None)
        self._rebuild_indices()
        self.endResetModel()
        return removed

    def clear_all(self) -> list[QueueItemState]:
        if not self._items:
            return []
        old = list(self._items)
        self.beginResetModel()
        self._items.clear()
        self._id_to_row.clear()
        self._path_keys.clear()
        self._thumbs.clear()
        self.endResetModel()
        return old

    def item_at(self, row: int) -> Optional[QueueItemState]:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def item_by_id(self, item_id: str) -> Optional[QueueItemState]:
        row = self._id_to_row.get(item_id)
        return self._items[row] if row is not None and 0 <= row < len(self._items) else None

    def row_of(self, item_id: str) -> int:
        return self._id_to_row.get(item_id, -1)

    def items(self) -> list[QueueItemState]:
        return list(self._items)

    def thumbnail_for(self, item_id: str) -> Optional[QPixmap]:
        return self._thumbs.get(item_id)

    def set_thumbnail(self, item_id: str, image: QImage | QPixmap) -> bool:
        row = self._id_to_row.get(item_id)
        if row is None:
            return False
        pm = image if isinstance(image, QPixmap) else QPixmap.fromImage(image)
        if pm.isNull():
            return False
        self._thumbs[item_id] = pm
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [ROLE_THUMBNAIL])
        return True

    def clear_thumbnail(self, item_id: str) -> None:
        self._thumbs.pop(item_id, None)
        row = self._id_to_row.get(item_id)
        if row is not None:
            idx = self.index(row, 0)
            self.dataChanged.emit(idx, idx, [ROLE_THUMBNAIL])

    def notify_item_changed(self, item_id: str) -> bool:
        row = self._id_to_row.get(item_id)
        if row is None:
            return False
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx, [ROLE_ITEM_STATE, int(Qt.ItemDataRole.ToolTipRole)])
        return True

    def update_preflight(self, item_id: str, preflight: FilePreflight) -> Optional[QueueItemState]:
        item = self.item_by_id(item_id)
        if item is None:
            return None
        item.preflight = preflight
        if preflight.file_name:
            item.file_name = preflight.file_name
        if preflight.file_size > 0:
            item.file_size = int(preflight.file_size)
        if preflight.page_count >= 0:
            item.page_count = int(preflight.page_count)
        item.error_code = preflight.error_code
        item.error_message = preflight.error_message or (
            "" if preflight.error_code == ErrorCode.OK else error_message_zh(preflight.error_code)
        )

        if preflight.error_code == ErrorCode.ERR_WRONG_PASSWORD:
            item.password = ""

        if preflight.needs_password and not preflight.password_accepted:
            item.status = QueueItemStatus.LOCKED
        elif preflight.doc_kind == DocKind.CORRUPTED or (
            preflight.error_code
            not in (ErrorCode.OK, ErrorCode.ERR_PASSWORD_REQUIRED, ErrorCode.ERR_WRONG_PASSWORD)
        ):
            item.status = QueueItemStatus.INVALID
        elif preflight.error_code in (ErrorCode.ERR_PASSWORD_REQUIRED, ErrorCode.ERR_WRONG_PASSWORD):
            item.status = QueueItemStatus.LOCKED
        else:
            if item.status_key in ("PREFLIGHTING", "LOCKED", "INVALID", "READY"):
                item.status = QueueItemStatus.READY
            if (
                item.page_count > 0
                and not item.selected_pages
                and not item.page_range
                and not item.explicit_empty_pages
            ):
                item.selected_pages = list(range(1, item.page_count + 1))

        self.notify_item_changed(item_id)
        return item

    def update_progress(self, item_id: str, progress: ConvertProgress) -> Optional[QueueItemState]:
        item = self.item_by_id(item_id)
        if item is None:
            return None
        item.status = QueueItemStatus.CONVERTING
        item.progress_current = max(0, int(progress.current_page))
        total = int(progress.total_pages) or item.page_count
        item.progress_total = max(0, total)
        item.progress_stage = str(progress.stage or progress.message or "")
        item.elapsed_sec = max(0.0, float(progress.elapsed_sec))
        self.notify_item_changed(item_id)
        return item

    def update_done(self, item_id: str, report: ConvertReport) -> Optional[QueueItemState]:
        item = self.item_by_id(item_id)
        if item is None:
            return None
        item.report = report
        item.status = report.status
        item.output_path = report.output_path or item.output_path
        item.error_code = report.error_code
        item.error_message = report.error_message or (
            "" if report.error_code == ErrorCode.OK else error_message_zh(report.error_code)
        )
        if report.total_pages > 0:
            item.page_count = max(item.page_count, int(report.total_pages))
            item.progress_total = int(report.total_pages)
        if report.converted_pages > 0:
            item.progress_current = int(report.converted_pages)
        elif item.status_key in ("DONE", "PARTIAL"):
            item.progress_current = item.progress_total
        item.elapsed_sec = max(0.0, float(report.elapsed_sec))
        self.notify_item_changed(item_id)
        return item


# ---------------------------------------------------------------------------
# Virtualized Card Delegate
# ---------------------------------------------------------------------------


class QueueItemDelegate(QStyledItemDelegate):
    """High-craft custom card renderer with pixel-exact inline action hotzones."""

    def __init__(
        self,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        thumb_requester: Optional[Callable[[QueueItemState], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._thumb_requester = thumb_requester
        self._hovered_row: int = -1
        self._hovered_action: str = ""
        self._preview_active: bool = False
        self._ui_font = get_ui_font(ui_pt(9.5))
        self._title_font = get_ui_font(ui_pt(9.5), QFont.Weight.DemiBold)
        self._badge_font = get_ui_font(ui_pt(8.2), QFont.Weight.DemiBold)
        self._btn_font = get_ui_font(ui_pt(8.2), QFont.Weight.Medium)
        self._meta_font = get_mono_font(ui_pt(8.5))
        self._summary_font = get_ui_font(ui_pt(8.5), QFont.Weight.Medium)

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)

    def set_hover_state(self, row: int, action: str) -> bool:
        changed = (row != self._hovered_row) or (action != self._hovered_action)
        self._hovered_row = row
        self._hovered_action = action
        return changed

    def set_preview_active(self, active: bool) -> bool:
        flag = bool(active)
        changed = flag != self._preview_active
        self._preview_active = flag
        return changed

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        w = option.rect.width() if option.rect.width() > 0 else 560
        return QSize(w, QUEUE_ROW_HEIGHT)

    # ------------------------------------------------------------------
    # Shared Deterministic Layout & Hit-Testing Geometry
    # ------------------------------------------------------------------

    def _card_rect(self, item_rect: QRect) -> QRect:
        return item_rect.adjusted(_CARD_PAD_X, _CARD_PAD_Y, -_CARD_PAD_X, -_CARD_PAD_Y)

    def compute_hotzones(self, item_rect: QRect, item: QueueItemState) -> dict[str, QRect]:
        """Compute exact hit-test rectangles for all inline buttons on one row."""
        card = self._card_rect(item_rect)
        zones: dict[str, QRect] = {}
        status = item.status_key

        # Top-right compact icon buttons (22x22)
        icon_size = 22
        top_y = card.top() + 8
        rx = card.right() - 10

        # Remove button (always present unless actively converting)
        if status != "CONVERTING":
            rx -= icon_size
            zones["remove"] = QRect(rx, top_y, icon_size, icon_size)
            rx -= 4

        # Second top-right utility icon: retry (for failed/cancelled) or preview (for ready/done)
        if status in ("FAILED", "CANCELLED"):
            rx -= icon_size
            zones["retry"] = QRect(rx, top_y, icon_size, icon_size)
        elif status not in ("INVALID", "PREFLIGHTING"):
            rx -= icon_size
            zones["preview"] = QRect(rx, top_y, icon_size, icon_size)

        # Row 3 bottom action pills
        row3_y = card.bottom() - 25
        pill_h = 20
        fm_btn = QFontMetrics(self._btn_font)
        content_left = card.left() + 12 + _THUMB_W + 12

        if status in ("DONE", "PARTIAL"):
            specs = [
                ("force_ocr", "强制OCR重转"),
                ("report", "体检报告"),
                ("reveal", "定位"),
                ("open_word", "打开 Word"),
            ]
            bx = card.right() - 10
            for key, label in specs:
                bw = fm_btn.horizontalAdvance(label) + 16
                bx -= bw
                if bx < content_left + 90:
                    break
                zones[key] = QRect(bx, row3_y, bw, pill_h)
                bx -= 5
        elif status == "LOCKED":
            label = "输入密码解锁"
            bw = fm_btn.horizontalAdvance(label) + 30
            zones["unlock"] = QRect(content_left, row3_y, bw, pill_h)
        elif status in ("FAILED", "CANCELLED"):
            lbl_retry = "重试转换"
            bw_retry = fm_btn.horizontalAdvance(lbl_retry) + 18
            zones["retry_pill"] = QRect(content_left, row3_y, bw_retry, pill_h)
            if item.error_code != ErrorCode.ERR_INVALID_PDF and item.error_code != ErrorCode.ERR_EMPTY_FILE:
                lbl_ocr = "强制OCR重转"
                bw_ocr = fm_btn.horizontalAdvance(lbl_ocr) + 18
                zones["force_ocr"] = QRect(content_left + bw_retry + 6, row3_y, bw_ocr, pill_h)
        elif status == "READY":
            label = "选页预览"
            bw = fm_btn.horizontalAdvance(label) + 16
            bx = card.right() - 10 - bw
            if bx > content_left + 120:
                zones["preview_pill"] = QRect(bx, row3_y, bw, pill_h)

        return zones

    def hit_test_action(self, item_rect: QRect, item: QueueItemState, pos: QPoint) -> str:
        for action, rect in self.compute_hotzones(item_rect, item).items():
            if rect.contains(pos):
                return action
        return ""

    # ------------------------------------------------------------------
    # Painting
    # ------------------------------------------------------------------

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        item = index.data(ROLE_ITEM_STATE)
        if not isinstance(item, QueueItemState):
            return

        t = self._tokens
        row = index.row()
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = row == self._hovered_row
        hovered_action = self._hovered_action if is_hovered else ""

        card = self._card_rect(option.rect)
        hotzones = self.compute_hotzones(option.rect, item)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 1. Card surface & border
        if is_selected:
            bg = QColor(t.accent_soft if not t.is_dark else t.bg_selected)
            border = QColor(t.accent_border)
        elif is_hovered:
            bg = QColor(t.bg_hover)
            border = QColor(t.border_strong)
        else:
            bg = QColor(t.bg_surface)
            border = QColor(t.border)

        card_f = QRectF(card).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(card_f, 10.0, 10.0)

        # Left accent indicator on selected card
        if is_selected:
            accent_bar = QRectF(card.left() + 1.5, card.top() + 10.0, 3.0, card.height() - 20.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(t.accent)))
            painter.drawRoundedRect(accent_bar, 1.5, 1.5)

        # 2. First-page micro-thumbnail (44x58)
        thumb_rect = QRect(
            card.left() + 12,
            card.top() + (card.height() - _THUMB_H) // 2,
            _THUMB_W,
            _THUMB_H,
        )
        thumb_pm = index.data(ROLE_THUMBNAIL)
        self._paint_thumbnail(painter, thumb_rect, item, thumb_pm)

        # Trigger lazy load for valid unlocked items missing a thumbnail
        if (
            (thumb_pm is None or (isinstance(thumb_pm, QPixmap) and thumb_pm.isNull()))
            and self._thumb_requester is not None
            and item.status_key not in ("LOCKED", "INVALID")
            and item.file_path
        ):
            self._thumb_requester(item)

        # 3. Top-right utility icon buttons
        right_edge_row1 = card.right() - 10
        for util_key, icon_name in (("remove", "x"), ("retry", "refresh"), ("preview", "eye")):
            rect = hotzones.get(util_key)
            if rect is None:
                continue
            right_edge_row1 = min(right_edge_row1, rect.left() - 6)
            btn_hovered = hovered_action == util_key
            if btn_hovered:
                fill_col = QColor(t.badge_err_bg if util_key == "remove" else t.bg_elevated)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(fill_col))
                painter.drawRoundedRect(QRectF(rect), 5.0, 5.0)
            if util_key == "remove" and btn_hovered:
                ic_col = t.badge_err_fg
            elif btn_hovered:
                ic_col = t.text_primary
            elif is_hovered or is_selected:
                ic_col = t.icon_default
            else:
                ic_col = t.icon_muted
            paint_icon(painter, icon_name, QRectF(rect).adjusted(4, 4, -4, -4), ic_col, stroke_width=1.6)

        content_left = thumb_rect.right() + 12

        # 4. Row 1: Elided filename + semantic preflight capsule badge
        badge_text, badge_tone = preflight_badge_info(item)
        fm_badge = QFontMetrics(self._badge_font)
        badge_w = fm_badge.horizontalAdvance(badge_text) + 16
        badge_h = 20

        fm_title = QFontMetrics(self._title_font)
        avail_for_title = max(60, right_edge_row1 - content_left - badge_w - 8)
        elided_name = fm_title.elidedText(item.file_name, Qt.TextElideMode.ElideRight, avail_for_title)
        title_actual_w = min(avail_for_title, fm_title.horizontalAdvance(elided_name))

        row1_rect = QRect(content_left, card.top() + 8, avail_for_title, 22)
        painter.setFont(self._title_font)
        painter.setPen(QColor(t.text_primary))
        painter.drawText(row1_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_name)

        badge_x = min(content_left + title_actual_w + 8, right_edge_row1 - badge_w)
        badge_rect = QRect(badge_x, card.top() + 9, badge_w, badge_h)
        self._paint_pill(painter, badge_rect, badge_text, badge_tone, self._badge_font)

        # 5. Row 2: Monospace file size / page count / page range / error hint
        row2_y = card.top() + 31
        row2_w = max(80, card.right() - 12 - content_left)
        meta_parts: list[str] = []
        if item.file_size > 0:
            meta_parts.append(format_file_size(item.file_size))
        if item.page_count > 0:
            meta_parts.append(f"{item.page_count} 页")
        if item.is_empty_page_selection:
            meta_parts.append("已选 0 页")
        elif item.page_range:
            meta_parts.append(f"页码 {item.page_range}")
        if item.zones is not None and getattr(item.zones, "enabled", False):
            meta_parts.append("区域")

        status = item.status_key
        extra_text = ""
        extra_color = QColor(t.text_muted)
        if status == "LOCKED":
            extra_text = item.error_message or "请输入打开密码"
            extra_color = QColor(t.badge_warn_fg)
        elif status in ("INVALID", "FAILED"):
            extra_text = item.error_message or error_message_zh(item.error_code)
            extra_color = QColor(t.badge_err_fg)
        elif status == "QUEUED":
            extra_text = "排队中"
            extra_color = QColor(t.text_secondary)
        elif status == "CANCELLED":
            extra_text = "已取消"
            extra_color = QColor(t.text_muted)

        painter.setFont(self._meta_font)
        fm_meta = QFontMetrics(self._meta_font)
        base_meta = " · ".join(meta_parts)
        cur_x = content_left
        if base_meta:
            painter.setPen(QColor(t.text_secondary))
            base_w = min(row2_w, fm_meta.horizontalAdvance(base_meta))
            painter.drawText(
                QRect(cur_x, row2_y, base_w + 2, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                base_meta,
            )
            cur_x += base_w + 8

        if extra_text and cur_x < card.right() - 24:
            rem_w = card.right() - 12 - cur_x
            painter.setFont(self._summary_font)
            fm_extra = QFontMetrics(self._summary_font)
            prefix_sep = "· " if base_meta else ""
            elided_extra = fm_extra.elidedText(prefix_sep + extra_text, Qt.TextElideMode.ElideRight, rem_w)
            painter.setPen(extra_color)
            painter.drawText(
                QRect(cur_x, row2_y, rem_w, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided_extra,
            )

        # 6. Row 3: State-specific progress bar, summary + hotzone pills, or unlock CTA
        row3_y = card.bottom() - 25
        if status == "CONVERTING":
            self._paint_converting_row(painter, content_left, card.right() - 12, row3_y, item)
        elif status in ("DONE", "PARTIAL"):
            self._paint_completed_row(painter, content_left, row3_y, item, hotzones, hovered_action)
        elif status == "LOCKED":
            unlock_rect = hotzones.get("unlock")
            if unlock_rect is not None:
                self._paint_action_pill(
                    painter,
                    unlock_rect,
                    "输入密码解锁",
                    tone="warn",
                    icon_name="lock",
                    hovered=(hovered_action == "unlock"),
                )
        elif status in ("FAILED", "CANCELLED"):
            if "retry_pill" in hotzones:
                self._paint_action_pill(
                    painter,
                    hotzones["retry_pill"],
                    "重试转换",
                    tone="neutral",
                    hovered=(hovered_action == "retry_pill"),
                )
            if "force_ocr" in hotzones:
                self._paint_action_pill(
                    painter,
                    hotzones["force_ocr"],
                    "强制OCR重转",
                    tone="info",
                    hovered=(hovered_action == "force_ocr"),
                )
        else:
            # READY / QUEUED / PREFLIGHTING / INVALID subtle guidance
            preview_rect = hotzones.get("preview_pill")
            hint_right = (preview_rect.left() - 8) if preview_rect is not None else (card.right() - 12)
            hint = self._ready_hint_text(item)
            if hint and hint_right > content_left + 40:
                painter.setFont(self._summary_font)
                fm_h = QFontMetrics(self._summary_font)
                elided_hint = fm_h.elidedText(hint, Qt.TextElideMode.ElideRight, hint_right - content_left)
                hint_col = QColor(t.badge_warn_fg if item.is_empty_page_selection else t.text_muted)
                painter.setPen(hint_col)
                painter.drawText(
                    QRect(content_left, row3_y, hint_right - content_left, 20),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    elided_hint,
                )
            if preview_rect is not None:
                pill_lbl = "退出预览" if (is_selected and self._preview_active) else "选页预览"
                self._paint_action_pill(
                    painter,
                    preview_rect,
                    pill_lbl,
                    tone="neutral",
                    hovered=(hovered_action == "preview_pill"),
                )

        painter.restore()

    def _ready_hint_text(self, item: QueueItemState) -> str:
        status = item.status_key
        if status == "PREFLIGHTING":
            return "预检中"
        if status == "INVALID":
            return "文件异常"
        if status == "QUEUED":
            return "排队中"
        if item.is_empty_page_selection:
            return "请至少勾选 1 页"
        return "就绪"

    def _paint_thumbnail(
        self,
        painter: QPainter,
        rect: QRect,
        item: QueueItemState,
        thumb_pm: Any,
    ) -> None:
        t = self._tokens
        rf = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
        status = item.status_key

        if status == "LOCKED":
            bg, fg, bd = _tone_palette(t, "warn")
            painter.setBrush(QBrush(bg))
            painter.setPen(QPen(bd, 1.0))
            painter.drawRoundedRect(rf, 5.0, 5.0)
            paint_icon(painter, "lock", QRectF(rect).adjusted(11, 18, -11, -18), fg, stroke_width=1.7)
            return

        if status == "INVALID":
            bg, fg, bd = _tone_palette(t, "err")
            painter.setBrush(QBrush(bg))
            painter.setPen(QPen(bd, 1.0))
            painter.drawRoundedRect(rf, 5.0, 5.0)
            paint_icon(painter, "x-circle", QRectF(rect).adjusted(11, 18, -11, -18), fg, stroke_width=1.7)
            return

        painter.setBrush(QBrush(QColor(t.bg_elevated)))
        painter.setPen(QPen(QColor(t.border), 1.0))
        painter.drawRoundedRect(rf, 5.0, 5.0)

        if isinstance(thumb_pm, QPixmap) and not thumb_pm.isNull():
            inner = rect.adjusted(2, 2, -2, -2)
            dpr = max(
                1.0,
                float(painter.device().devicePixelRatioF()) if painter.device() is not None else 1.0,
            )
            phys_size = QSize(
                max(1, int(round(inner.width() * dpr))),
                max(1, int(round(inner.height() * dpr))),
            )
            scaled = thumb_pm.scaled(
                phys_size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            scaled.setDevicePixelRatio(dpr)
            logical_w = int(round(scaled.width() / dpr))
            logical_h = int(round(scaled.height() / dpr))
            tx = inner.left() + (inner.width() - logical_w) // 2
            ty = inner.top() + (inner.height() - logical_h) // 2
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(inner), 3.5, 3.5)
            painter.save()
            painter.setClipPath(clip)
            painter.drawPixmap(QRect(tx, ty, logical_w, logical_h), scaled)
            painter.restore()
        else:
            paint_icon(
                painter,
                "file-pdf",
                QRectF(rect).adjusted(11, 18, -11, -18),
                t.icon_muted,
                stroke_width=1.5,
            )

    def _paint_pill(
        self,
        painter: QPainter,
        rect: QRect,
        text: str,
        tone: str,
        font: QFont,
    ) -> None:
        bg, fg, bd = _tone_palette(self._tokens, tone)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 9.5, 9.5)
        painter.setFont(font)
        painter.setPen(fg)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_action_pill(
        self,
        painter: QPainter,
        rect: QRect,
        text: str,
        *,
        tone: str = "neutral",
        icon_name: str = "",
        hovered: bool = False,
    ) -> None:
        t = self._tokens
        if tone == "neutral":
            bg = QColor(t.bg_hover if hovered else t.bg_elevated)
            fg = QColor(t.text_primary if hovered else t.text_secondary)
            bd = QColor(t.border_strong if hovered else t.border)
        else:
            bg, fg, bd = _tone_palette(t, tone)
            if hovered:
                bd = QColor(fg)

        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 6.0, 6.0)

        painter.setFont(self._btn_font)
        painter.setPen(fg)
        if icon_name:
            ic_rect = QRectF(rect.left() + 7, rect.top() + 4, 12, 12)
            paint_icon(painter, icon_name, ic_rect, fg, stroke_width=1.6)
            text_rect = QRect(rect.left() + 21, rect.top(), rect.width() - 25, rect.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
        else:
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_converting_row(
        self,
        painter: QPainter,
        left_x: int,
        right_x: int,
        y: int,
        item: QueueItemState,
    ) -> None:
        t = self._tokens
        total = item.progress_total or item.page_count
        cur = item.progress_current
        if total > 0:
            prog_text = f"第 {cur}/{total} 页 · {format_elapsed(item.elapsed_sec)}"
        else:
            prog_text = f"处理中 · {format_elapsed(item.elapsed_sec)}"

        painter.setFont(self._meta_font)
        fm = QFontMetrics(self._meta_font)
        text_w = fm.horizontalAdvance(prog_text) + 6

        bar_right = right_x - text_w - 10
        bar_w = max(80, bar_right - left_x)
        bar_h = 6
        bar_y = y + 7

        # Track
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(t.progress_track)))
        painter.drawRoundedRect(QRectF(left_x, bar_y, bar_w, bar_h), 3.0, 3.0)

        # Fill
        ratio = item.progress_ratio
        fill_w = max(6.0, bar_w * ratio) if ratio > 0 else min(28.0, bar_w * 0.12)
        painter.setBrush(QBrush(QColor(t.progress_fill)))
        painter.drawRoundedRect(QRectF(left_x, bar_y, min(bar_w, fill_w), bar_h), 3.0, 3.0)

        # Right-aligned mono page & elapsed text
        painter.setPen(QColor(t.accent))
        painter.drawText(
            QRect(right_x - text_w, y, text_w, 20),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            prog_text,
        )

    def _paint_completed_row(
        self,
        painter: QPainter,
        left_x: int,
        y: int,
        item: QueueItemState,
        hotzones: dict[str, QRect],
        hovered_action: str,
    ) -> None:
        t = self._tokens
        action_specs = (
            ("open_word", "打开 Word", "ok"),
            ("reveal", "定位", "neutral"),
            ("report", "体检报告", "info"),
            ("force_ocr", "强制OCR重转", "neutral"),
        )
        leftmost_btn = 10_000
        for key, label, tone in action_specs:
            rect = hotzones.get(key)
            if rect is not None:
                leftmost_btn = min(leftmost_btn, rect.left())
                self._paint_action_pill(
                    painter,
                    rect,
                    label,
                    tone=tone,
                    hovered=(hovered_action == key),
                )

        summary_right = leftmost_btn - 8 if leftmost_btn < 10_000 else left_x + 260
        avail = max(40, summary_right - left_x)
        summary = format_done_summary(item)
        painter.setFont(self._summary_font)
        fm = QFontMetrics(self._summary_font)
        elided = fm.elidedText(summary, Qt.TextElideMode.ElideRight, avail)
        fg = QColor(t.badge_ok_fg if item.status_key == "DONE" else t.badge_warn_fg)
        painter.setPen(fg)
        painter.drawText(
            QRect(left_x, y, avail, 20),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided,
        )


# ---------------------------------------------------------------------------
# Virtualized Queue List View
# ---------------------------------------------------------------------------


class QueueListView(QListView):
    """Virtualized ``QListView`` hosting ``QueueListModel`` & ``QueueItemDelegate``.

    Signals:
        item_selected(str): Active ``item_id`` (or ``""`` when selection cleared).
        action_triggered(str, str): ``(item_id, action_key)`` when an inline card
            hotzone button is clicked (``open_word``, ``reveal``, ``report``,
            ``force_ocr``, ``unlock``, ``retry``, ``remove``, ``preview``).
    """

    item_selected = Signal(str)
    action_triggered = Signal(str, str)

    def __init__(
        self,
        model: Optional[QueueListModel] = None,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        thumb_requester: Optional[Callable[[QueueItemState], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._batch_running: bool = False
        self._queue_model = model if model is not None else QueueListModel(self)
        self._delegate = QueueItemDelegate(
            theme=self._tokens,
            thumb_requester=thumb_requester,
            parent=self,
        )

        self.setModel(self._queue_model)
        self.setItemDelegate(self._delegate)
        self.setProperty("frameless", True)
        self.setUniformItemSizes(True)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setMouseTracking(True)
        self.viewport().setMouseTracking(True)
        self.setSpacing(0)

        sel_model = self.selectionModel()
        if sel_model is not None:
            sel_model.currentChanged.connect(self._on_current_changed)

    @property
    def queue_model(self) -> QueueListModel:
        return self._queue_model

    @property
    def card_delegate(self) -> QueueItemDelegate:
        return self._delegate

    def selected_item_id(self) -> str:
        idx = self.currentIndex()
        if not idx.isValid():
            return ""
        item = self._queue_model.item_at(idx.row())
        return item.item_id if item is not None else ""

    def select_item_id(self, item_id: str) -> bool:
        row = self._queue_model.row_of(item_id)
        if row < 0:
            return False
        idx = self._queue_model.index(row, 0)
        self.setCurrentIndex(idx)
        self.scrollTo(idx, QAbstractItemView.ScrollHint.EnsureVisible)
        return True

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._delegate.apply_theme(self._tokens)
        self.viewport().update()

    def set_batch_running(self, running: bool) -> None:
        self._batch_running = bool(running)

    def set_preview_active(self, active: bool) -> None:
        if self._delegate.set_preview_active(active):
            self.viewport().update()

    @staticmethod
    def _build_menu_stylesheet(t: ThemeTokens) -> str:
        return (
            f"QMenu {{"
            f" background-color: {t.bg_surface};"
            f" color: {t.text_primary};"
            f" border: 1px solid {t.border_strong};"
            f" border-radius: 9px;"
            f" padding: 5px;"
            f" font-family: {t.font_ui};"
            f" font-size: 12px;"
            f"}}"
            f"QMenu::item {{"
            f" padding: 6px 22px 6px 10px;"
            f" border-radius: 6px;"
            f" color: {t.text_primary};"
            f"}}"
            f"QMenu::item:selected {{"
            f" background-color: {t.bg_hover};"
            f" color: {t.text_primary};"
            f"}}"
            f"QMenu::item:disabled {{"
            f" color: {t.text_muted};"
            f" background-color: transparent;"
            f"}}"
            f"QMenu::separator {{"
            f" height: 1px;"
            f" background-color: {t.border_subtle};"
            f" margin: 4px 8px;"
            f"}}"
        )

    def build_context_menu(
        self,
        item: QueueItemState,
        *,
        batch_running: Optional[bool] = None,
    ) -> QMenu:
        """Construct a dual-theme styled right-click ``QMenu`` for ``item``."""
        t = self._tokens
        eff_running = self._batch_running if batch_running is None else bool(batch_running)
        status = item.status_key
        out_path = (item.report.output_path if item.report else "") or item.output_path
        has_done_output = status in ("DONE", "PARTIAL") and bool(out_path)
        has_any_path = bool(out_path or item.file_path)
        row = self._queue_model.row_of(item.item_id)
        total = self._queue_model.rowCount()
        can_reorder = (not eff_running) and (not item.is_active)

        menu = QMenu(self)
        menu.setObjectName("QueueItemContextMenu")
        menu.setStyleSheet(self._build_menu_stylesheet(t))

        def _add_act(
            label: str,
            action_key: str,
            icon_name: str,
            *,
            enabled: bool = True,
            danger: bool = False,
        ) -> QAction:
            ic_col = (
                t.badge_err_fg
                if (danger and enabled)
                else (t.icon_default if enabled else t.icon_muted)
            )
            act = QAction(get_icon(icon_name, 14, ic_col, theme=t), label, menu)
            act.setData(action_key)
            act.setEnabled(bool(enabled))
            act.triggered.connect(
                lambda _checked=False, iid=item.item_id, k=action_key: self.action_triggered.emit(
                    iid, k
                )
            )
            menu.addAction(act)
            return act

        _add_act("打开生成的 Word", "open_word", "file-word", enabled=has_done_output)
        _add_act("打开源 PDF", "open_source", "file-pdf", enabled=bool(item.file_path))
        _add_act("定位所在文件夹", "reveal", "folder-open", enabled=has_any_path)
        _add_act("复制文件路径", "copy_path", "copy", enabled=has_any_path)
        menu.addSeparator()

        _add_act("页面预览与选页", "preview", "eye", enabled=(status != "INVALID"))
        _add_act(
            "识别区域",
            "edit_zones",
            "crop",
            enabled=(not item.is_locked and status != "INVALID"),
        )
        _add_act(
            "查看质量体检",
            "report",
            "check-circle",
            enabled=(item.report is not None or item.preflight is not None),
        )
        _add_act(
            "强制 OCR 重转",
            "force_ocr",
            "scan",
            enabled=(
                not item.is_locked
                and status not in ("INVALID", "CONVERTING", "PREFLIGHTING")
                and not eff_running
            ),
        )
        menu.addSeparator()

        _add_act("上移一项", "move_up", "chevron-up", enabled=(can_reorder and row > 0))
        _add_act(
            "下移一项",
            "move_down",
            "chevron-down",
            enabled=(can_reorder and 0 <= row < total - 1),
        )
        menu.addSeparator()

        _add_act(
            "从列表移除",
            "remove",
            "trash",
            enabled=(status != "CONVERTING"),
            danger=True,
        )
        return menu

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        idx = self.indexAt(event.pos())
        if not idx.isValid():
            idx = self.currentIndex()
        if not idx.isValid():
            return
        item = self._queue_model.item_at(idx.row())
        if item is None:
            return
        self.setCurrentIndex(idx)
        menu = self.build_context_menu(item)
        menu.exec(event.globalPos())
        event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        # Strict input focus guard: never hijack keys intended for QLineEdit
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            super().keyPressEvent(event)
            return

        item_id = self.selected_item_id()
        item = self._queue_model.item_by_id(item_id) if item_id else None
        if item is not None:
            mods = event.modifiers()
            key = event.key()

            # Alt+Up / Alt+Down: fine-grained queue reordering
            if (mods & Qt.KeyboardModifier.AltModifier) and key in (
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
            ):
                if not self._batch_running and not item.is_active:
                    self.action_triggered.emit(
                        item.item_id,
                        "move_up" if key == Qt.Key.Key_Up else "move_down",
                    )
                event.accept()
                return

            no_ctrl_alt = not (
                mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
            )
            if no_ctrl_alt and key in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
                if item.status_key != "CONVERTING":
                    self.action_triggered.emit(item.item_id, "remove")
                event.accept()
                return

            if no_ctrl_alt and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                if item.status_key in ("DONE", "PARTIAL"):
                    self.action_triggered.emit(item.item_id, "open_word")
                elif item.is_locked:
                    self.action_triggered.emit(item.item_id, "unlock")
                elif item.status_key != "INVALID":
                    self.action_triggered.emit(item.item_id, "preview")
                event.accept()
                return

        super().keyPressEvent(event)

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if current.isValid():
            item = self._queue_model.item_at(current.row())
            self.item_selected.emit(item.item_id if item is not None else "")
        else:
            self.item_selected.emit("")

    def _hit_action_at(self, pos: QPoint) -> tuple[int, Optional[QueueItemState], str]:
        idx = self.indexAt(pos)
        if not idx.isValid():
            return -1, None, ""
        item = self._queue_model.item_at(idx.row())
        if item is None:
            return -1, None, ""
        rect = self.visualRect(idx)
        action = self._delegate.hit_test_action(rect, item, pos)
        return idx.row(), item, action

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        row, _item, action = self._hit_action_at(pos)
        if self._delegate.set_hover_state(row, action):
            self.viewport().update()
        self.viewport().setCursor(
            Qt.CursorShape.PointingHandCursor if action else Qt.CursorShape.ArrowCursor
        )
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        if self._delegate.set_hover_state(-1, ""):
            self.viewport().update()
        self.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            row, item, action = self._hit_action_at(pos)
            if item is not None and action:
                # Normalize alias pill keys to canonical action names
                canonical = {
                    "retry_pill": "retry",
                    "preview_pill": "preview",
                }.get(action, action)
                if canonical != "remove":
                    idx = self._queue_model.index(row, 0)
                    self.setCurrentIndex(idx)
                self.action_triggered.emit(item.item_id, canonical)
                event.accept()
                return
        super().mouseReleaseEvent(event)


# ---------------------------------------------------------------------------
# Selected Item Per-File Quick Bar (Scoped page_range & inline password)
# ---------------------------------------------------------------------------


class SelectedItemQuickBar(QFrame):
    """Compact per-file quick bar anchored below the virtualized queue list.

    Enforces strict single-file scoping for ``page_range`` and in-memory
    ``password`` unlocking.
    """

    page_range_changed = Signal(str, str, list)  # (item_id, page_range, selected_pages_1based)
    unlock_submitted = Signal(str, str)          # (item_id, password)
    preview_requested = Signal(str)              # (item_id,)
    exit_preview_requested = Signal()

    def __init__(
        self,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SelectedItemQuickBar")
        self.setProperty("card", True)
        self._tokens = _current_tokens(theme)
        self._current_item: Optional[QueueItemState] = None
        self._raw_name_text: str = "未选择文件"
        self._syncing = False
        self._range_valid = True
        self._range_focused = False
        self._preview_active = False

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._row_layout = QHBoxLayout(self)
        self._row_layout.setContentsMargins(12, 8, 12, 8)
        self._row_layout.setSpacing(8)

        self._file_icon = QLabel(self)
        self._file_icon.setFixedSize(16, 16)
        self._file_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._row_layout.addWidget(self._file_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        self._name_label = QLabel(self._raw_name_text, self)
        self._name_label.setProperty("role", "section")
        self._name_label.setMinimumWidth(48)
        self._name_label.setMaximumWidth(160)
        self._name_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self._row_layout.addWidget(self._name_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._range_label = QLabel("页码:", self)
        self._range_label.setProperty("role", "muted")
        self._range_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._row_layout.addWidget(self._range_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._range_box = QFrame(self)
        self._range_box.setObjectName("RangeInputBox")
        self._range_box.setMinimumWidth(84)
        self._range_box.setMaximumWidth(188)
        self._range_box.setFixedHeight(28)
        self._range_box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        rb_lay = QHBoxLayout(self._range_box)
        rb_lay.setContentsMargins(8, 0, 3, 0)
        rb_lay.setSpacing(2)

        self._range_edit = QLineEdit(self._range_box)
        self._range_edit.setObjectName("PerFilePageRangeEdit")
        self._range_edit.setProperty("mono", True)
        self._range_edit.setPlaceholderText("如 1-5, 8")
        self._range_edit.setClearButtonEnabled(False)
        self._range_edit.setFrame(False)
        self._range_edit.setMinimumWidth(0)
        self._range_edit.setFixedHeight(24)
        self._range_edit.installEventFilter(self)
        self._range_edit.textChanged.connect(self._on_range_text_changed)
        self._range_edit.editingFinished.connect(self._on_range_editing_finished)
        rb_lay.addWidget(self._range_edit, 1, Qt.AlignmentFlag.AlignVCenter)

        self._btn_clear_range = IconButton(
            "x",
            tooltip="清除页码范围",
            icon_size=11,
            button_size=20,
            variant="ghost",
            theme=self._tokens,
            parent=self._range_box,
        )
        self._btn_clear_range.setObjectName("ClearRangeBtn")
        self._btn_clear_range.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_clear_range.clicked.connect(self._range_edit.clear)
        self._btn_clear_range.setVisible(False)
        rb_lay.addWidget(self._btn_clear_range, 0, Qt.AlignmentFlag.AlignVCenter)

        self._row_layout.addWidget(self._range_box, 1, Qt.AlignmentFlag.AlignVCenter)

        self._range_badge = StatusBadge("全部", tone="neutral", parent=self)
        self._range_badge.setObjectName("QuickBarRangeBadge")
        self._range_badge.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._range_badge.clicked.connect(self._on_range_badge_clicked)
        self._row_layout.addWidget(self._range_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        # Inline password unlock widgets (visible ONLY when selected item is LOCKED)
        self._pw_edit = QLineEdit(self)
        self._pw_edit.setObjectName("InlinePasswordEdit")
        self._pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._pw_edit.setPlaceholderText("输入打开密码")
        self._pw_edit.setMinimumWidth(84)
        self._pw_edit.setMaximumWidth(160)
        self._pw_edit.returnPressed.connect(self._on_unlock_clicked)
        self._pw_edit.setVisible(False)
        self._row_layout.addWidget(self._pw_edit, 1)

        self._btn_unlock = QPushButton("解锁", self)
        self._btn_unlock.setObjectName("InlineUnlockBtn")
        self._btn_unlock.setProperty("variant", "accent")
        self._btn_unlock.setProperty("compact", True)
        self._btn_unlock.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_unlock.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_unlock.clicked.connect(self._on_unlock_clicked)
        self._btn_unlock.setVisible(False)
        self._row_layout.addWidget(self._btn_unlock, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_preview = QPushButton("选页预览", self)
        self._btn_preview.setObjectName("QuickBarPreviewBtn")
        self._btn_preview.setProperty("variant", "outline")
        self._btn_preview.setProperty("compact", True)
        self._btn_preview.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_preview.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_preview.setIconSize(QSize(13, 13))
        self._btn_preview.clicked.connect(self._on_preview_clicked)
        self._row_layout.addWidget(self._btn_preview, 0, Qt.AlignmentFlag.AlignVCenter)

        self.set_item(None)
        self.apply_theme(self._tokens)

    @property
    def page_range_edit(self) -> QLineEdit:
        return self._range_edit

    @property
    def password_edit(self) -> QLineEdit:
        return self._pw_edit

    @property
    def is_range_valid(self) -> bool:
        return self._range_valid

    def current_item_id(self) -> str:
        return self._current_item.item_id if self._current_item is not None else ""

    def set_item(self, item: Optional[QueueItemState]) -> None:
        self._current_item = item
        self._syncing = True
        try:
            self._pw_edit.clear()
            if item is None:
                self._raw_name_text = "未选择文件"
                self._name_label.setToolTip("")
                self._range_edit.clear()
                self._range_edit.setEnabled(False)
                self._range_box.setVisible(True)
                self._range_badge.setVisible(True)
                self._range_badge.set_clickable(False)
                self._range_badge.setToolTip("")
                self._range_badge.set_badge("—", "neutral")
                self._pw_edit.setVisible(False)
                self._btn_unlock.setVisible(False)
                self._range_valid = True
                self._apply_range_border(True)
                self._refresh_preview_button()
                self._update_responsive_layout()
                return

            self._raw_name_text = item.file_name or "未命名.pdf"
            self._name_label.setToolTip(item.file_path)

            locked = item.is_locked
            invalid = item.status_key == "INVALID"
            if item.error_code == ErrorCode.ERR_WRONG_PASSWORD:
                self._pw_edit.setPlaceholderText("密码错误，请重试")
            else:
                self._pw_edit.setPlaceholderText("输入打开密码")
            self._pw_edit.setVisible(locked)
            self._btn_unlock.setVisible(locked)

            self._range_box.setVisible(not locked)
            self._range_badge.setVisible(not locked)
            self._range_edit.setEnabled(not locked and not invalid and item.page_count > 0)
            self._refresh_preview_button()

            self._range_edit.setText(item.page_range)
            self._sync_clear_action()
            self._update_range_badge(
                item.page_range,
                item.page_count,
                item.selected_pages,
                explicit_empty=item.is_empty_page_selection,
            )
            self._apply_range_border(self._range_valid)
            self._update_responsive_layout()
        finally:
            self._syncing = False
        self._refresh_icon()

    def _update_responsive_layout(self) -> None:
        """Adapt prefix label, placeholder, and filename elision to narrow widths."""
        w = self.width() if self.width() > 0 else 520
        locked = bool(self._current_item is not None and self._current_item.is_locked)
        compact = w < 540

        if compact:
            self._row_layout.setContentsMargins(10, 7, 10, 7)
            self._row_layout.setSpacing(6)
            pad_x, spacing = 20, 6
        else:
            self._row_layout.setContentsMargins(12, 8, 12, 8)
            self._row_layout.setSpacing(8)
            pad_x, spacing = 24, 8
        self._range_edit.setPlaceholderText("如 1-5, 8")

        show_range_lbl = (not locked) and (not compact)
        self._range_label.setVisible(show_range_lbl)

        for wdg in (self._name_label, self._range_label, self._range_badge, self._btn_preview, self._btn_unlock):
            wdg.ensurePolished()

        used = pad_x + self._file_icon.width()
        other_count = 1
        if show_range_lbl:
            used += self._range_label.sizeHint().width()
            other_count += 1
        if locked:
            used += self._pw_edit.minimumWidth() + self._btn_unlock.sizeHint().width()
            other_count += 2
        else:
            used += self._range_box.minimumWidth() + self._range_badge.sizeHint().width()
            other_count += 2
        used += self._btn_preview.sizeHint().width()
        other_count += 1
        used += other_count * spacing

        max_cap = 116 if compact else 164
        avail_name_w = max(48, min(max_cap, w - used - 6))
        fm = QFontMetrics(self._name_label.font())
        elided = fm.elidedText(
            self._raw_name_text,
            Qt.TextElideMode.ElideRight,
            max(40, avail_name_w - 4),
        )
        self._name_label.setMinimumWidth(min(48, avail_name_w))
        self._name_label.setMaximumWidth(avail_name_w)
        self._name_label.setText(elided)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_responsive_layout()

    def sync_page_range_from_preview(
        self,
        item_id: str,
        page_range: str,
        selected_pages: Sequence[int],
    ) -> None:
        """Update inline text box when checkboxes change in PreviewPanel."""
        if self._current_item is None or self._current_item.item_id != item_id:
            return
        self._syncing = True
        try:
            self._range_edit.setText(page_range)
            self._sync_clear_action()
            self._update_range_badge(
                page_range,
                self._current_item.page_count,
                selected_pages,
                explicit_empty=(not (page_range or "").strip() and len(selected_pages) == 0),
            )
            self._update_responsive_layout()
        finally:
            self._syncing = False

    def _update_range_badge(
        self,
        expr: str,
        total_pages: int,
        selected_pages: Optional[Sequence[int]] = None,
        *,
        explicit_empty: bool = False,
    ) -> None:
        cleaned = (expr or "").strip()
        can_interact = bool(
            total_pages > 0
            and self._current_item is not None
            and not self._current_item.is_locked
            and self._current_item.status_key != "INVALID"
        )
        if total_pages <= 0 or not can_interact:
            self._range_valid = True
            self._apply_range_border(True)
            self._range_badge.set_clickable(False)
            self._range_badge.setToolTip("")
            self._range_badge.set_badge("待预检", "neutral")
            self._range_edit.setToolTip("")
            return

        self._range_badge.set_clickable(True)
        if not cleaned:
            self._range_valid = True
            self._apply_range_border(True)
            if explicit_empty:
                self._range_badge.set_badge(f"0/{total_pages} 页", "warn")
                self._range_badge.setToolTip("恢复全部页")
                self._range_edit.setToolTip("未选择页面，请至少勾选 1 页")
            else:
                self._range_badge.set_badge(f"全部 {total_pages} 页", "info")
                self._range_badge.setToolTip("退出预览" if self._preview_active else "选页预览")
                self._range_edit.setToolTip(f"当前转换全部 {total_pages} 页")
            return

        try:
            pages = parse_page_range(cleaned, total_pages)
            self._range_valid = True
            self._apply_range_border(True)
            self._range_badge.set_badge(f"已选 {len(pages)}/{total_pages} 页", "info")
            self._range_badge.setToolTip("恢复全部页")
            self._range_edit.setToolTip(f"有效页码：{format_page_range(pages, total_pages=total_pages)}")
        except PageRangeError as exc:
            self._range_valid = False
            self._apply_range_border(False)
            self._range_badge.set_badge("格式有误", "err")
            self._range_badge.setToolTip("恢复全部页")
            self._range_edit.setToolTip(str(exc))
        self._update_responsive_layout()

    def eventFilter(self, watched: object, event: QEvent) -> bool:
        if watched is self._range_edit:
            etype = event.type()
            if etype == QEvent.Type.FocusIn:
                self._range_focused = True
                self._apply_range_border(self._range_valid)
            elif etype == QEvent.Type.FocusOut:
                self._range_focused = False
                self._apply_range_border(self._range_valid)
        return super().eventFilter(watched, event)

    def _sync_clear_action(self) -> None:
        has_text = bool(self._range_edit.text().strip())
        self._btn_clear_range.setVisible(has_text and self._range_edit.isEnabled())

    def _apply_range_border(self, valid: bool) -> None:
        enabled = self._range_edit.isEnabled()
        self._range_box.setProperty("invalid", not valid)
        self._range_box.setProperty("focused", bool(self._range_focused and enabled))
        self._range_box.setProperty("disabled", not enabled)
        _repolish(self._range_box)
        _repolish(self._range_edit)
        _repolish(self._btn_clear_range)

    def _on_range_text_changed(self, text: str) -> None:
        self._sync_clear_action()
        if self._syncing or self._current_item is None:
            return
        item = self._current_item
        total = item.page_count
        cleaned = text.strip()
        if total <= 0:
            return
        if not cleaned:
            all_pages = list(range(1, total + 1))
            self._update_range_badge("", total, all_pages)
            self.page_range_changed.emit(item.item_id, "", all_pages)
            return
        try:
            pages = parse_page_range(cleaned, total)
            self._update_range_badge(cleaned, total, pages)
            canonical = format_page_range(pages, total_pages=total, collapse_all=True)
            self.page_range_changed.emit(item.item_id, canonical, pages)
        except PageRangeError:
            self._update_range_badge(cleaned, total, None)

    def _on_range_editing_finished(self) -> None:
        if self._syncing or self._current_item is None or not self._range_valid:
            return
        total = self._current_item.page_count
        cleaned = self._range_edit.text().strip()
        if total > 0 and cleaned:
            try:
                pages = parse_page_range(cleaned, total)
                canonical = format_page_range(pages, total_pages=total, collapse_all=True)
                if canonical != cleaned:
                    self._syncing = True
                    try:
                        self._range_edit.setText(canonical)
                        self._update_range_badge(canonical, total, pages)
                    finally:
                        self._syncing = False
            except PageRangeError:
                pass

    def is_preview_active(self) -> bool:
        return self._preview_active

    def set_preview_active(self, active: bool) -> None:
        flag = bool(active)
        if flag == self._preview_active:
            return
        self._preview_active = flag
        self._refresh_preview_button()
        if (
            self._current_item is not None
            and self._current_item.page_count > 0
            and not self._range_edit.text().strip()
            and not self._current_item.is_empty_page_selection
        ):
            self._range_badge.setToolTip("退出预览" if flag else "选页预览")
        self._update_responsive_layout()

    def _refresh_preview_button(self) -> None:
        if self._preview_active:
            self._btn_preview.setText("退出预览")
            self._btn_preview.setToolTip("退出预览 (Esc)")
            self._btn_preview.setEnabled(True)
            self._btn_preview.setIcon(
                get_icon("chevron-left", 13, self._tokens.text_primary, theme=self._tokens)
            )
        else:
            can_preview = (
                self._current_item is not None
                and self._current_item.status_key != "INVALID"
            )
            self._btn_preview.setText("选页预览")
            self._btn_preview.setToolTip("")
            self._btn_preview.setEnabled(can_preview)
            self._btn_preview.setIcon(
                get_icon("eye", 13, self._tokens.text_primary, theme=self._tokens)
            )
        _repolish(self._btn_preview)

    def _on_range_badge_clicked(self) -> None:
        item = self._current_item
        if (
            item is None
            or item.is_locked
            or item.status_key == "INVALID"
            or item.page_count <= 0
        ):
            return
        total = item.page_count
        has_partial_or_invalid = (
            bool(self._range_edit.text().strip())
            or item.is_empty_page_selection
            or not self._range_valid
            or (0 < len(item.selected_pages) < total)
        )
        if has_partial_or_invalid:
            all_pages = list(range(1, total + 1))
            self._syncing = True
            try:
                self._range_edit.clear()
                self._sync_clear_action()
                self._update_range_badge("", total, all_pages, explicit_empty=False)
                self._update_responsive_layout()
            finally:
                self._syncing = False
            self.page_range_changed.emit(item.item_id, "", all_pages)
            return

        if self._preview_active:
            self.exit_preview_requested.emit()
        else:
            self.preview_requested.emit(item.item_id)

    def _on_unlock_clicked(self) -> None:
        if self._current_item is None:
            return
        pw = self._pw_edit.text()
        self.unlock_submitted.emit(self._current_item.item_id, pw)

    def _on_preview_clicked(self) -> None:
        if self._preview_active:
            self.exit_preview_requested.emit()
            return
        if self._current_item is not None:
            self.preview_requested.emit(self._current_item.item_id)

    def _refresh_icon(self) -> None:
        t = self._tokens
        if self._current_item is not None and self._current_item.is_locked:
            ic_name = "lock"
            col = t.badge_warn_fg
        else:
            ic_name = "file-pdf"
            col = t.accent
        from inkflow_pdf.ui.icons import render_icon_pixmap

        self._file_icon.setPixmap(render_icon_pixmap(ic_name, 15, col, stroke_width=1.6))

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._refresh_icon()
        self._range_badge.apply_theme(self._tokens)
        self._refresh_preview_button()
        self._btn_clear_range.apply_theme(self._tokens)
        self._apply_range_border(self._range_valid)
        _repolish(self)
        self._update_responsive_layout()


__all__ = [
    "QUEUE_ROW_HEIGHT",
    "QueueItemDelegate",
    "QueueListModel",
    "QueueListView",
    "ROLE_ITEM_ID",
    "ROLE_ITEM_STATE",
    "ROLE_THUMBNAIL",
    "SelectedItemQuickBar",
    "format_done_summary",
    "format_elapsed",
    "format_file_size",
    "preflight_badge_info",
]
