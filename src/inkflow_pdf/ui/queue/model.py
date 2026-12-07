"""Qt list model managing batch PDF queue items, thumbnails, and status updates."""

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

from inkflow_pdf.ui.widgets.drop_zone import normalize_pdf_key

from .formatters import (
    ROLE_ITEM_ID,
    ROLE_ITEM_STATE,
    ROLE_THUMBNAIL,
    format_file_size,
    preflight_badge_info,
)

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
