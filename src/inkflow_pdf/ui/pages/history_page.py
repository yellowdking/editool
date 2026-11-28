"""Conversion history page backed by SQLite ``HistoryStore`` (500-record rolling cap)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QFontMetrics, QKeyEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.core.history import HistoryStore, MAX_HISTORY_RECORDS
from inkflow_pdf.core.models import (
    ConvertMode,
    HistoryRecord,
    PresetId,
    QueueItemStatus,
)
from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_icon, render_icon_pixmap
from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens
from inkflow_pdf.ui.widgets.common import (
    EmptyStateWidget,
    IconButton,
    PageHeaderBar,
    SegmentedControl,
    StatusBadge,
)

_MODE_LABELS: dict[ConvertMode, str] = {
    ConvertMode.FLOWING: "可编辑流式",
    ConvertMode.EXACT: "精准版面",
}

_PRESET_LABELS: dict[PresetId, str] = {
    PresetId.GENERAL: "通用文档",
    PresetId.ACADEMIC: "学术论文",
    PresetId.TABLE: "财务表格",
    PresetId.SCAN: "扫描件 OCR",
}

_STATUS_META: dict[QueueItemStatus, tuple[str, str]] = {
    QueueItemStatus.DONE: ("成功", "ok"),
    QueueItemStatus.PARTIAL: ("部分完成", "warn"),
    QueueItemStatus.FAILED: ("失败", "err"),
    QueueItemStatus.CANCELLED: ("已取消", "neutral"),
}


def _current_tokens(theme: Optional[ThemeTokens | ThemeMode | str] = None) -> ThemeTokens:
    if theme is not None:
        return resolve_theme_tokens(theme)
    mgr = get_theme_manager()
    if mgr is not None:
        return mgr.tokens
    return resolve_theme_tokens(ThemeMode.LIGHT)


def _format_size(size_bytes: int) -> str:
    if size_bytes <= 0:
        return ""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024.0:.1f} KB"
    return f"{size_bytes / (1024.0 * 1024.0):.2f} MB"


def _format_timestamp(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone()
        return dt.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return iso_str[:16].replace("T", " ")


class _ElidedLabel(QLabel):
    """Single-line label that gracefully elides long text on the right without clipping."""

    def __init__(self, text: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._full_text = text
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(40)
        self._update_elided()

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = text or ""
        self._update_elided()

    def full_text(self) -> str:
        return self._full_text

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        avail = max(40, self.width() - 2)
        if self.width() <= 10:
            super().setText(self._full_text)
            return
        fm = QFontMetrics(self.font())
        elided = fm.elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        super().setText(elided)


class _HistoryRowCard(QFrame):
    """Single conversion history card with metadata summary and one-click actions."""

    open_word_clicked = Signal(str)
    locate_clicked = Signal(str)
    reimport_clicked = Signal(str)
    delete_clicked = Signal(int)

    def __init__(
        self,
        record: HistoryRecord,
        tokens: ThemeTokens,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.record = record
        self._tokens = tokens
        self.setProperty("card", True)
        self.setProperty("interactive", True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        root = QHBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(12)

        # Left semantic icon tile
        self._icon_tile = QFrame(self)
        self._icon_tile.setFixedSize(38, 38)
        tile_lay = QVBoxLayout(self._icon_tile)
        tile_lay.setContentsMargins(0, 0, 0, 0)
        tile_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._icon_lbl = QLabel(self._icon_tile)
        self._icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tile_lay.addWidget(self._icon_lbl)
        root.addWidget(self._icon_tile, 0, Qt.AlignmentFlag.AlignVCenter)

        # Middle info stack
        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(5)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        display_name = record.source_name or (
            Path(record.source_path).name if record.source_path else "未命名文档.pdf"
        )
        self._name_lbl = _ElidedLabel(display_name, self)
        self._name_lbl.setProperty("role", "section")
        tooltip_parts = []
        if record.source_path:
            tooltip_parts.append(f"源文件：{record.source_path}")
        if record.output_path:
            tooltip_parts.append(f"输出文件：{record.output_path}")
        if record.error_message:
            tooltip_parts.append(f"错误信息：{record.error_message}")
        if record.warnings:
            tooltip_parts.append("提示：" + "；".join(record.warnings[:3]))
        if tooltip_parts:
            self._name_lbl.setToolTip("\n".join(tooltip_parts))
        top_row.addWidget(self._name_lbl, 1)

        status_text, status_tone = _STATUS_META.get(record.status, ("已完成", "neutral"))
        self._status_badge = StatusBadge(status_text, tone=status_tone, parent=self)
        top_row.addWidget(self._status_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._time_lbl = QLabel(_format_timestamp(record.created_at), self)
        self._time_lbl.setProperty("role", "muted")
        self._time_lbl.setProperty("mono", True)
        self._time_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)
        top_row.addWidget(self._time_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        info_col.addLayout(top_row)

        # Metadata / error line
        meta_text = self._build_meta_summary(record)
        self._meta_lbl = _ElidedLabel(meta_text, self)
        self._meta_lbl.setProperty("role", "subtitle")
        if record.status == QueueItemStatus.FAILED and record.error_message:
            self._meta_lbl.setToolTip(record.error_message)
        info_col.addWidget(self._meta_lbl)

        root.addLayout(info_col, 1)

        # Right one-click action buttons
        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(6)

        can_open_word = bool(record.output_path) and record.status in (
            QueueItemStatus.DONE,
            QueueItemStatus.PARTIAL,
        )
        self._open_btn = QPushButton("打开 Word", self)
        self._open_btn.setProperty("size", "sm")
        self._open_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_btn.setEnabled(can_open_word)
        self._open_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._open_btn.setToolTip("使用默认程序打开生成的 Word 文档")
        self._open_btn.clicked.connect(lambda: self.open_word_clicked.emit(record.output_path))
        actions.addWidget(self._open_btn)

        locate_target = record.output_path or record.source_path
        self._locate_btn = QPushButton("定位文件夹", self)
        self._locate_btn.setProperty("size", "sm")
        self._locate_btn.setProperty("variant", "ghost")
        self._locate_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._locate_btn.setEnabled(bool(locate_target))
        self._locate_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._locate_btn.setToolTip("在资源管理器中定位文件所在文件夹")
        self._locate_btn.clicked.connect(lambda: self.locate_clicked.emit(locate_target))
        actions.addWidget(self._locate_btn)

        self._reimport_btn = QPushButton("再次导入", self)
        self._reimport_btn.setProperty("size", "sm")
        self._reimport_btn.setProperty("variant", "ghost")
        self._reimport_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reimport_btn.setEnabled(bool(record.source_path))
        self._reimport_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._reimport_btn.setToolTip("将源 PDF 再次导入工作台队列")
        self._reimport_btn.clicked.connect(lambda: self.reimport_clicked.emit(record.source_path))
        actions.addWidget(self._reimport_btn)

        self._delete_btn = IconButton(
            "trash",
            tooltip="删除该条历史记录",
            icon_size=14,
            button_size=26,
            variant="ghost",
            theme=tokens,
            parent=self,
        )
        self._delete_btn.setVisible(record.id is not None)
        if record.id is not None:
            rec_id = int(record.id)
            self._delete_btn.clicked.connect(lambda: self.delete_clicked.emit(rec_id))
        actions.addWidget(self._delete_btn)

        root.addLayout(actions, 0)
        self.apply_theme(tokens)

    @staticmethod
    def _build_meta_summary(record: HistoryRecord) -> str:
        parts: list[str] = [
            _MODE_LABELS.get(record.mode, record.mode.value),
            _PRESET_LABELS.get(record.preset, record.preset.value),
        ]
        if record.total_pages > 0:
            if record.converted_pages > 0 and record.converted_pages != record.total_pages:
                parts.append(f"{record.converted_pages}/{record.total_pages} 页")
            else:
                parts.append(f"{record.total_pages} 页")
        if record.ocr_pages > 0:
            parts.append(f"OCR {record.ocr_pages} 页")
        if record.tables_detected > 0:
            parts.append(f"{record.tables_detected} 表格")
        if record.elapsed_sec > 0:
            parts.append(f"{record.elapsed_sec:.1f}s")
        size_str = _format_size(record.output_size_bytes)
        if size_str:
            parts.append(size_str)
        if record.page_range:
            parts.append(f"页码 {record.page_range}")

        base = " · ".join(parts)
        if record.status == QueueItemStatus.FAILED and record.error_message:
            return f"{base} · {record.error_message}"
        if record.status == QueueItemStatus.PARTIAL and record.warnings:
            return f"{base} · {record.warnings[0]}"
        return base

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens
        if self.record.status == QueueItemStatus.DONE:
            tile_bg = tokens.badge_ok_bg
            tile_border = tokens.badge_ok_border
            icon_name = "file-word"
            icon_col = tokens.badge_ok_fg
        elif self.record.status == QueueItemStatus.PARTIAL:
            tile_bg = tokens.badge_warn_bg
            tile_border = tokens.badge_warn_border
            icon_name = "alert-triangle"
            icon_col = tokens.badge_warn_fg
        elif self.record.status == QueueItemStatus.FAILED:
            tile_bg = tokens.badge_err_bg
            tile_border = tokens.badge_err_border
            icon_name = "x-circle"
            icon_col = tokens.badge_err_fg
        else:
            tile_bg = tokens.bg_elevated
            tile_border = tokens.border
            icon_name = "file-pdf"
            icon_col = tokens.icon_default

        self._icon_tile.setStyleSheet(
            f"background-color: {tile_bg}; border: 1px solid {tile_border}; border-radius: 9px;"
        )
        self._icon_lbl.setPixmap(render_icon_pixmap(icon_name, 18, icon_col, stroke_width=1.65))

        self._open_btn.setIcon(get_icon("external-link", 13, theme=tokens))
        self._open_btn.setIconSize(QSize(13, 13))
        self._locate_btn.setIcon(get_icon("folder-open", 13, theme=tokens))
        self._locate_btn.setIconSize(QSize(13, 13))
        self._reimport_btn.setIcon(get_icon("refresh", 13, theme=tokens))
        self._reimport_btn.setIconSize(QSize(13, 13))
        self._delete_btn.apply_theme(tokens)
        self._status_badge.apply_theme(tokens)

        if self.record.status == QueueItemStatus.FAILED:
            self._meta_lbl.setStyleSheet(f"color: {tokens.badge_err_fg}; font-size: 12px;")
        else:
            self._meta_lbl.setStyleSheet(f"color: {tokens.text_secondary}; font-size: 12px;")


class HistoryPage(QWidget):
    """Conversion history viewer with search, status pills, clear action, and row CTAs."""

    open_word_requested = Signal(str)
    locate_file_requested = Signal(str)
    reimport_requested = Signal(str)
    go_workbench_requested = Signal()

    def __init__(
        self,
        history_store: Optional[HistoryStore] = None,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._store = history_store or HistoryStore()
        self._tokens = _current_tokens(theme)
        self._current_status: Optional[str] = None
        self._current_search: str = ""
        self._records: list[HistoryRecord] = []
        self._row_cards: list[_HistoryRowCard] = []

        self._build_ui()
        self.refresh()

    @property
    def history_store(self) -> HistoryStore:
        return self._store

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Page Header
        self._header = PageHeaderBar(
            "转换历史",
            subtitle=f"本地自动保留最近 {MAX_HISTORY_RECORDS} 条记录（绝不保存密码或正文）",
            parent=self,
        )
        self._count_badge = StatusBadge("0 条", tone="neutral", parent=self._header)
        self._header.add_meta_widget(self._count_badge)

        self._clear_btn = QPushButton("清空历史", self._header)
        self._clear_btn.setProperty("variant", "danger-outline")
        self._clear_btn.setProperty("size", "sm")
        self._clear_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_btn.setIcon(get_icon("trash", 14, self._tokens.badge_err_fg, theme=self._tokens))
        self._clear_btn.setIconSize(QSize(14, 14))
        self._clear_btn.clicked.connect(self._on_clear_clicked)
        self._header.add_action_widget(self._clear_btn)
        root.addWidget(self._header)

        # Search + Status filter toolbar
        toolbar = QWidget(self)
        toolbar_lay = QHBoxLayout(toolbar)
        toolbar_lay.setContentsMargins(20, 12, 20, 10)
        toolbar_lay.setSpacing(10)

        self._search_input = QLineEdit(toolbar)
        self._search_input.setPlaceholderText("搜索文件名、源路径、输出路径或错误信息... (Ctrl+F)")
        self._search_input.setToolTip("按文件名、路径或错误信息筛选转换历史 (Ctrl+F)")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMinimumWidth(240)
        self._search_input.textChanged.connect(self._on_search_changed)
        toolbar_lay.addWidget(self._search_input, 1)

        self._status_filter = SegmentedControl(
            [
                ("all", "全部"),
                (QueueItemStatus.DONE.value, "成功"),
                (QueueItemStatus.PARTIAL.value, "部分完成"),
                (QueueItemStatus.FAILED.value, "失败"),
            ],
            current="all",
            theme=self._tokens,
            parent=toolbar,
        )
        self._status_filter.setFixedWidth(310)
        self._status_filter.current_changed.connect(self._on_status_changed)
        toolbar_lay.addWidget(self._status_filter, 0)

        self._refresh_btn = IconButton(
            "refresh",
            tooltip="刷新历史列表",
            icon_size=15,
            button_size=32,
            variant="ghost",
            theme=self._tokens,
            parent=toolbar,
        )
        self._refresh_btn.clicked.connect(self.refresh)
        toolbar_lay.addWidget(self._refresh_btn, 0)

        root.addWidget(toolbar)

        # Main stack: Empty State vs Scrollable List
        self._stack = QStackedWidget(self)

        self._empty_state = EmptyStateWidget(
            icon_name="history",
            title="暂无转换历史",
            subtitle="完成 PDF 转换后，文件摘要、耗时与输出路径会自动记录在这里，支持一键打开或重新导入。",
            theme=self._tokens,
            parent=self._stack,
        )
        self._empty_cta = self._empty_state.add_action(
            "前往工作台转换",
            self._on_empty_cta,
            variant="primary",
            icon_name="workbench",
        )
        self._stack.addWidget(self._empty_state)

        self._scroll = QScrollArea(self._stack)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._list_host = QWidget(self._scroll)
        self._list_layout = QVBoxLayout(self._list_host)
        self._list_layout.setContentsMargins(20, 4, 20, 20)
        self._list_layout.setSpacing(8)
        self._list_layout.addStretch(1)

        self._scroll.setWidget(self._list_host)
        self._stack.addWidget(self._scroll)

        root.addWidget(self._stack, 1)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def focus_search(self) -> None:
        """Focus and select the history search box (invoked via Ctrl+F)."""
        self._search_input.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self._search_input.selectAll()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if (
            event.modifiers() == Qt.KeyboardModifier.ControlModifier
            and event.key() == Qt.Key.Key_F
        ):
            self.focus_search()
            event.accept()
            return
        super().keyPressEvent(event)

    def set_history_store(self, store: HistoryStore) -> None:
        self._store = store
        self.refresh()

    def records(self) -> list[HistoryRecord]:
        return list(self._records)

    def set_filter(
        self,
        *,
        status: Optional[str] = None,
        search: Optional[str] = None,
    ) -> None:
        if search is not None:
            self._current_search = search
            self._search_input.blockSignals(True)
            self._search_input.setText(search)
            self._search_input.blockSignals(False)
        if status is not None:
            key = status if status in ("all", "done", "partial", "failed") else "all"
            self._current_status = None if key == "all" else key
            self._status_filter.set_current_key(key, emit=False)
        self.refresh()

    def clear_history(self, *, confirm: bool = False) -> int:
        if confirm:
            ans = QMessageBox.question(
                self,
                "清空转换历史",
                "确定要清空全部本地转换历史记录吗？已生成的 Word 文档不会被删除。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return 0
        removed = self._store.clear()
        self.refresh()
        return removed

    def refresh(self) -> None:
        total_all = self._store.count()
        filtered = self._store.list_records(
            search=self._current_search,
            status=self._current_status,
            limit=200,
            offset=0,
        )
        self._records = filtered
        self._clear_btn.setEnabled(total_all > 0)

        if self._current_search.strip() or self._current_status:
            self._count_badge.set_badge(f"匹配 {len(filtered)} / {total_all} 条", tone="info")
        else:
            self._count_badge.set_badge(f"共 {total_all} 条", tone="neutral")

        self._rebuild_rows(filtered, total_all=total_all)

    def apply_theme(self, tokens: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(tokens)
        self._count_badge.apply_theme(self._tokens)
        self._status_filter.apply_theme(self._tokens)
        self._refresh_btn.apply_theme(self._tokens)
        self._empty_state.apply_theme(self._tokens)
        self._clear_btn.setIcon(
            get_icon("trash", 14, self._tokens.badge_err_fg, theme=self._tokens)
        )
        for card in self._row_cards:
            card.apply_theme(self._tokens)

    # ------------------------------------------------------------------
    # Internal slots & row builder
    # ------------------------------------------------------------------

    def _on_search_changed(self, text: str) -> None:
        self._current_search = text
        self.refresh()

    def _on_status_changed(self, key: str) -> None:
        self._current_status = None if key == "all" else key
        self.refresh()

    def _on_clear_clicked(self) -> None:
        self.clear_history(confirm=True)

    def _on_delete_record(self, record_id: int) -> None:
        self._store.delete(record_id)
        self.refresh()

    def _on_empty_cta(self) -> None:
        if self._current_search.strip() or self._current_status:
            self.set_filter(status="all", search="")
        else:
            self.go_workbench_requested.emit()

    def _rebuild_rows(self, records: list[HistoryRecord], *, total_all: int) -> None:
        # Clear previous row widgets cleanly
        self._row_cards.clear()
        while self._list_layout.count() > 0:
            item = self._list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

        if not records:
            if total_all > 0 and (self._current_search.strip() or self._current_status):
                self._empty_state.set_content(
                    title="未找到匹配的转换记录",
                    subtitle="当前搜索词或状态筛选下暂无结果，可重置筛选查看全部记录。",
                    icon_name="search",
                )
                self._empty_cta.setText("重置筛选条件")
            else:
                self._empty_state.set_content(
                    title="暂无转换历史",
                    subtitle="完成 PDF 转换后，文件摘要、耗时与输出路径会自动记录在这里，支持一键打开或重新导入。",
                    icon_name="history",
                )
                self._empty_cta.setText("前往工作台转换")
            self._list_layout.addStretch(1)
            self._stack.setCurrentWidget(self._empty_state)
            return

        for rec in records:
            card = _HistoryRowCard(rec, self._tokens, parent=self._list_host)
            card.open_word_clicked.connect(self.open_word_requested.emit)
            card.locate_clicked.connect(self.locate_file_requested.emit)
            card.reimport_clicked.connect(self.reimport_requested.emit)
            card.delete_clicked.connect(self._on_delete_record)
            self._row_cards.append(card)
            self._list_layout.addWidget(card)

        self._list_layout.addStretch(1)
        self._stack.setCurrentWidget(self._scroll)


__all__ = ["HistoryPage"]
