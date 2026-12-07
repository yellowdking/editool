"""Interactive queue list view with hover hotzones, keyboard shortcuts, and context menus."""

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

from inkflow_pdf.ui.contracts import QueueItemState, ThemeMode, ThemeTokens

from inkflow_pdf.ui.icons import get_icon, paint_icon

from .formatters import (
    _current_tokens,
)
from .model import (
    QueueListModel,
)
from .delegate import (
    QueueItemDelegate,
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
