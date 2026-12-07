"""Selected-file quick bar for page-range editing, password unlock, and page preview."""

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

from inkflow_pdf.core.page_range import PageRangeError, format_page_range, parse_page_range

from inkflow_pdf.ui.contracts import QueueItemState, ThemeMode, ThemeTokens

from inkflow_pdf.ui.icons import get_icon, paint_icon

from inkflow_pdf.ui.widgets.common import IconButton, StatusBadge

from .formatters import (
    _current_tokens,
    _repolish,
)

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
