"""Right-pane Tab B visual page preview & conversion quality inspection panel.

Two integrated sub-views switched via a top ``SegmentedControl``:
1. **页面预览 (``pages``)**:
   - Left narrow virtualized ``QListView`` thumbnail strip (``PageThumbListModel``
     + ``PageThumbDelegate``) displaying per-page checkboxes and lazy-rendered
     ``PreviewKind.PAGE_THUMB`` (<= 160px) thumbnails.
   - Quick selection toolbar: 全选 / 反选 / 清除 — every checkbox toggle
     synchronizes bidirectionally in real time with the selected item's
     ``page_range`` expression.
   - Right high-resolution single-page canvas (``PreviewKind.CANVAS`` <= 1600px)
     with previous/next navigation, direct page number entry, zoom (-/+), and
     fit-to-width scaling.
   - Encrypted PDFs prompt an immediate unlock button and render as soon as
     unlocked.
2. **质量体检 (``report``)**:
   - Conversion diagnostics cards (elapsed time, converted pages, extracted
     characters, tables detected/merged, images extracted, OCR pages & engine).
   - Clickable per-page warnings list: clicking any page warning jumps directly
     to that source PDF page in the preview canvas!
   - Prominent ``文字/排版异常？用强制 OCR 重转`` action CTA.
"""

from __future__ import annotations

import re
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
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QWheelEvent,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertReport,
    DocKind,
    ErrorCode,
    OCRMode,
    PageAnalysis,
    PageType,
    PresetId,
    QueueItemStatus,
    error_message_zh,
)
from inkflow_pdf.core.page_range import PageRangeError, format_page_range, parse_page_range
from inkflow_pdf.core.presets import PRESETS
from inkflow_pdf.ui.contracts import PreviewKind, QueueItemState, ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_icon, paint_icon, render_icon_pixmap
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import get_mono_font, get_theme_manager, get_ui_font, resolve_theme_tokens
from inkflow_pdf.ui.widgets.common import (
    Divider,
    EmptyStateWidget,
    IconButton,
    SegmentedControl,
    StatusBadge,
)
from inkflow_pdf.ui.widgets.queue_list import format_elapsed, format_file_size, preflight_badge_info

ROLE_PAGE_NUM: int = int(Qt.ItemDataRole.UserRole) + 10     # 1-based int
ROLE_PAGE_CHECKED: int = int(Qt.ItemDataRole.UserRole) + 11
ROLE_PAGE_PIXMAP: int = int(Qt.ItemDataRole.UserRole) + 12
ROLE_PAGE_WARN: int = int(Qt.ItemDataRole.UserRole) + 13

THUMB_STRIP_WIDTH: int = 114
THUMB_ROW_HEIGHT: int = 126

_PAGE_NUM_RE = re.compile(r"(?:第\s*(\d+)\s*页|[Pp]age\s*(\d+)|\b[Pp](\d+)\b)")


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


def extract_warning_page_number(text: str) -> Optional[int]:
    """Extract 1-based page number referenced inside a warning message, if any."""
    match = _PAGE_NUM_RE.search(text or "")
    if not match:
        return None
    for grp in match.groups():
        if grp and grp.isdigit():
            val = int(grp)
            return val if val >= 1 else None
    return None


# ---------------------------------------------------------------------------
# Virtualized Page Thumbnail Model & Delegate
# ---------------------------------------------------------------------------


class PageThumbListModel(QAbstractListModel):
    """Virtualized model for 1..N pages of the currently selected PDF."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._page_count: int = 0
        self._checked_pages: set[int] = set()
        self._pixmaps: dict[int, QPixmap] = {}  # 0-based page_index -> QPixmap
        self._warn_pages: set[int] = set()      # 1-based pages flagged in preflight

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.isValid():
            return 0
        return self._page_count

    def data(self, index: QModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        if row < 0 or row >= self._page_count:
            return None
        page_num = row + 1
        if role == int(Qt.ItemDataRole.DisplayRole):
            return f"P{page_num}"
        if role == ROLE_PAGE_NUM:
            return page_num
        if role == ROLE_PAGE_CHECKED:
            return page_num in self._checked_pages
        if role == ROLE_PAGE_PIXMAP:
            return self._pixmaps.get(row)
        if role == ROLE_PAGE_WARN:
            return page_num in self._warn_pages
        return None

    def set_document(
        self,
        page_count: int,
        checked_pages: Sequence[int],
        *,
        warn_pages: Optional[set[int]] = None,
        clear_pixmaps: bool = True,
    ) -> None:
        self.beginResetModel()
        self._page_count = max(0, int(page_count))
        self._checked_pages = {int(p) for p in checked_pages if 1 <= int(p) <= self._page_count}
        self._warn_pages = set(warn_pages) if warn_pages else set()
        if clear_pixmaps:
            self._pixmaps.clear()
        self.endResetModel()

    def set_checked_pages(self, pages: Sequence[int]) -> None:
        new_set = {int(p) for p in pages if 1 <= int(p) <= self._page_count}
        if new_set == self._checked_pages:
            return
        self._checked_pages = new_set
        if self._page_count > 0:
            self.dataChanged.emit(
                self.index(0, 0),
                self.index(self._page_count - 1, 0),
                [ROLE_PAGE_CHECKED],
            )

    def toggle_page(self, page_num: int) -> list[int]:
        if page_num < 1 or page_num > self._page_count:
            return self.checked_pages_sorted()
        if page_num in self._checked_pages:
            self._checked_pages.remove(page_num)
        else:
            self._checked_pages.add(page_num)
        idx = self.index(page_num - 1, 0)
        self.dataChanged.emit(idx, idx, [ROLE_PAGE_CHECKED])
        return self.checked_pages_sorted()

    def select_all(self) -> list[int]:
        self.set_checked_pages(range(1, self._page_count + 1))
        return self.checked_pages_sorted()

    def clear_selection(self) -> list[int]:
        self.set_checked_pages([])
        return []

    def invert_selection(self) -> list[int]:
        inverted = [p for p in range(1, self._page_count + 1) if p not in self._checked_pages]
        self.set_checked_pages(inverted)
        return inverted

    def checked_pages_sorted(self) -> list[int]:
        return sorted(self._checked_pages)

    def set_page_pixmap(self, page_index: int, image: QImage | QPixmap) -> bool:
        if page_index < 0 or page_index >= self._page_count:
            return False
        pm = image if isinstance(image, QPixmap) else QPixmap.fromImage(image)
        if pm.isNull():
            return False
        self._pixmaps[page_index] = pm
        idx = self.index(page_index, 0)
        self.dataChanged.emit(idx, idx, [ROLE_PAGE_PIXMAP])
        return True


class PageThumbDelegate(QStyledItemDelegate):
    """Custom virtualized thumbnail tile renderer with crisp hit-tested checkbox."""

    def __init__(
        self,
        *,
        theme: ThemeTokens,
        thumb_requester: Optional[Callable[[int], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = theme
        self._thumb_requester = thumb_requester
        self._mono_font = get_mono_font(8.0, QFont.Weight.DemiBold)

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens

    def sizeHint(self, option: QStyleOptionViewItem, _index: QModelIndex) -> QSize:
        w = option.rect.width() if option.rect.width() > 0 else THUMB_STRIP_WIDTH - 12
        return QSize(w, THUMB_ROW_HEIGHT)

    @staticmethod
    def checkbox_rect(item_rect: QRect) -> QRect:
        card = item_rect.adjusted(5, 4, -5, -4)
        return QRect(card.left() + 6, card.top() + 6, 20, 20)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        page_num = index.data(ROLE_PAGE_NUM)
        if not isinstance(page_num, int):
            return
        checked = bool(index.data(ROLE_PAGE_CHECKED))
        pm = index.data(ROLE_PAGE_PIXMAP)
        has_warn = bool(index.data(ROLE_PAGE_WARN))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)

        t = self._tokens
        card = option.rect.adjusted(5, 4, -5, -4)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Tile container
        bg = QColor(t.accent_soft if selected else t.bg_surface)
        border = QColor(t.accent if selected else t.border)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border, 1.5 if selected else 1.0))
        painter.drawRoundedRect(QRectF(card).adjusted(0.5, 0.5, -0.5, -0.5), 8.0, 8.0)

        # Page miniature area
        thumb_box = QRect(card.left() + 8, card.top() + 8, card.width() - 16, card.height() - 30)
        painter.setBrush(QBrush(QColor("#FFFFFF" if not t.is_dark else t.bg_elevated)))
        painter.setPen(QPen(QColor(t.border_subtle), 1.0))
        painter.drawRoundedRect(QRectF(thumb_box), 4.0, 4.0)

        if isinstance(pm, QPixmap) and not pm.isNull():
            inner = thumb_box.adjusted(1, 1, -1, -1)
            scaled = pm.scaled(
                inner.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            tx = inner.left() + (inner.width() - scaled.width()) // 2
            ty = inner.top() + (inner.height() - scaled.height()) // 2
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(inner), 3.0, 3.0)
            painter.save()
            painter.setClipPath(clip)
            painter.drawPixmap(tx, ty, scaled)
            painter.restore()
            if not checked:
                # Subtle dim scrim for excluded pages
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(QColor(0, 0, 0, 52 if not t.is_dark else 110)))
                painter.drawRoundedRect(QRectF(inner), 3.0, 3.0)
        else:
            # Subtle loading skeleton lines + trigger lazy async render
            line_col = QColor(t.border)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(line_col))
            lx = thumb_box.left() + 8
            lw = max(12, thumb_box.width() - 16)
            for idx_line, frac in enumerate((0.65, 0.92, 0.85, 0.72)):
                ly = thumb_box.top() + 14 + idx_line * 12
                if ly + 4 < thumb_box.bottom() - 6:
                    painter.drawRoundedRect(QRectF(lx, ly, lw * frac, 4.0), 2.0, 2.0)
            if self._thumb_requester is not None:
                self._thumb_requester(page_num - 1)

        # Top-left selection checkbox
        cb_rect = self.checkbox_rect(option.rect)
        cb_f = QRectF(cb_rect).adjusted(1.5, 1.5, -1.5, -1.5)
        if checked:
            painter.setBrush(QBrush(QColor(t.accent)))
            painter.setPen(QPen(QColor(t.accent), 1.0))
            painter.drawRoundedRect(cb_f, 4.5, 4.5)
            paint_icon(painter, "check", cb_f.adjusted(2.2, 2.2, -2.2, -2.2), "#FFFFFF", stroke_width=2.2)
        else:
            painter.setBrush(QBrush(QColor(t.bg_surface)))
            painter.setPen(QPen(QColor(t.border_strong), 1.3))
            painter.drawRoundedRect(cb_f, 4.5, 4.5)

        # Optional warning dot at top-right if page flagged (scanned/garbled)
        if has_warn:
            dot_rect = QRectF(card.right() - 14, card.top() + 9, 7, 7)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(t.badge_warn_fg)))
            painter.drawEllipse(dot_rect)

        # Bottom monospace page number label
        lbl_rect = QRect(card.left() + 4, card.bottom() - 21, card.width() - 8, 17)
        painter.setFont(self._mono_font)
        painter.setPen(QColor(t.accent if selected else (t.text_primary if checked else t.text_muted)))
        painter.drawText(lbl_rect, Qt.AlignmentFlag.AlignCenter, f"P{page_num}")

        painter.restore()


class PageThumbListView(QListView):
    """Virtualized thumbnail strip handling both checkbox toggling and page activation."""

    page_toggled = Signal(int)      # 1-based page number
    page_activated = Signal(int)    # 1-based page number

    def __init__(
        self,
        model: PageThumbListModel,
        *,
        theme: ThemeTokens,
        thumb_requester: Optional[Callable[[int], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._thumb_model = model
        self._delegate = PageThumbDelegate(theme=theme, thumb_requester=thumb_requester, parent=self)
        self.setModel(model)
        self.setItemDelegate(self._delegate)
        self.setProperty("frameless", True)
        self.setUniformItemSizes(True)
        self.setFixedWidth(THUMB_STRIP_WIDTH)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._delegate.apply_theme(tokens)
        self.viewport().update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            idx = self.indexAt(pos)
            if idx.isValid():
                page_num = idx.row() + 1
                cb_rect = self._delegate.checkbox_rect(self.visualRect(idx)).adjusted(-3, -3, 3, 3)
                if cb_rect.contains(pos):
                    self.page_toggled.emit(page_num)
                    event.accept()
                    return
                self.setCurrentIndex(idx)
                self.page_activated.emit(page_num)
                event.accept()
                return
        super().mouseReleaseEvent(event)


# ---------------------------------------------------------------------------
# Quality Inspection Metric Tile & Warning Row
# ---------------------------------------------------------------------------


class _WarningRowCard(QFrame):
    """Clickable multi-line warning item with page chip, wrapped text & chevron."""

    clicked = Signal()

    def __init__(
        self,
        text: str,
        *,
        page_num: Optional[int],
        theme: ThemeTokens,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ReportWarningRowCard")
        self._page_num = page_num
        self._tokens = theme
        self.setCursor(
            Qt.CursorShape.PointingHandCursor if page_num is not None else Qt.CursorShape.ArrowCursor
        )
        self.setToolTip(f"点击跳转查看第 {page_num} 页原 PDF" if page_num is not None else text)

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 7, 9, 7)
        row.setSpacing(8)

        self._page_lbl: Optional[QLabel] = None
        if page_num is not None:
            self._page_lbl = QLabel(f"P{page_num}", self)
            self._page_lbl.setProperty("mono", True)
            self._page_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._page_lbl.setMinimumWidth(28)
            self._page_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row.addWidget(self._page_lbl, 0, Qt.AlignmentFlag.AlignTop)

        self._text_lbl = QLabel(text, self)
        self._text_lbl.setWordWrap(True)
        self._text_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self._text_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._chevron_lbl: Optional[QLabel] = None
        if page_num is not None:
            self._chevron_lbl = QLabel(self)
            self._chevron_lbl.setFixedSize(14, 14)
            self._chevron_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._chevron_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row.addWidget(self._chevron_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.apply_theme(theme)

    @property
    def page_num(self) -> Optional[int]:
        return self._page_num

    def click(self) -> None:
        if self._page_num is not None:
            self.clicked.emit()

    def mouseReleaseEvent(self, event: object) -> None:
        btn_fn = getattr(event, "button", None)
        if self._page_num is not None and callable(btn_fn) and btn_fn() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)  # type: ignore[arg-type]

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens
        self.setStyleSheet(
            f"QFrame#ReportWarningRowCard {{"
            f" background-color: {tokens.badge_warn_bg};"
            f" border: 1px solid {tokens.badge_warn_border};"
            f" border-radius: 8px;"
            f"}}"
            f"QFrame#ReportWarningRowCard:hover {{"
            f" border-color: {tokens.badge_warn_fg};"
            f"}}"
        )
        self._text_lbl.setStyleSheet(
            f"color: {tokens.badge_warn_fg}; font-size: 12px; font-weight: 500;"
        )
        if self._page_lbl is not None:
            self._page_lbl.setStyleSheet(
                f"color: {tokens.badge_warn_fg}; background-color: {tokens.bg_surface};"
                f" border: 1px solid {tokens.badge_warn_border}; border-radius: 5px;"
                f" padding: 1px 5px; font-size: 11px; font-weight: 700;"
            )
        if self._chevron_lbl is not None:
            self._chevron_lbl.setPixmap(
                render_icon_pixmap("chevron-right", 13, tokens.badge_warn_fg, stroke_width=1.8)
            )


class _MetricTile(QFrame):
    """Compact KPI tile for the quality inspection report."""

    def __init__(
        self,
        label: str,
        value: str = "—",
        *,
        theme: ThemeTokens,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ReportMetricTile")
        self._tokens = theme
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 8, 10, 8)
        lay.setSpacing(2)

        self._val_lbl = QLabel(value, self)
        self._val_lbl.setProperty("mono", True)
        lay.addWidget(self._val_lbl)

        self._name_lbl = QLabel(label, self)
        self._name_lbl.setProperty("role", "muted")
        lay.addWidget(self._name_lbl)

        self.apply_theme(theme)

    def set_value(self, value: str) -> None:
        self._val_lbl.setText(value)

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens
        obj_name = self.objectName() or "ReportMetricTile"
        self.setStyleSheet(
            f"QFrame#{obj_name} {{"
            f" background-color: {tokens.bg_elevated};"
            f" border: 1px solid {tokens.border};"
            f" border-radius: 8px;"
            f"}}"
        )
        self._val_lbl.setStyleSheet(
            f"color: {tokens.text_primary}; font-size: 14px; font-weight: 700;"
        )


# ---------------------------------------------------------------------------
# Preview & Inspection Panel (Tab B)
# ---------------------------------------------------------------------------


class PreviewPanel(QWidget):
    """Right-pane Tab B combining virtualized page-selection preview and quality report.

    Signals:
        page_selection_changed(str, str, list): ``(item_id, canonical_page_range, sorted_pages)``
        unlock_requested(str): User clicked unlock for a locked PDF.
        force_ocr_requested(str): User clicked ``文字/排版异常？用强制 OCR 重转``.
        open_output_requested(str): Open generated ``.docx``.
        reveal_output_requested(str): Reveal generated ``.docx`` in Explorer.
    """

    page_selection_changed = Signal(str, str, list)
    unlock_requested = Signal(str)
    force_ocr_requested = Signal(str)
    open_output_requested = Signal(str)
    reveal_output_requested = Signal(str)
    apply_preset_requested = Signal(object)
    enable_body_only_requested = Signal()
    toast_requested = Signal(str, str)

    def __init__(
        self,
        *,
        preview_service: Optional[PreviewService] = None,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._preview_service = preview_service
        self._owns_service = False
        if self._preview_service is None:
            self._preview_service = PreviewService(parent=self)
            self._owns_service = True

        self._preview_service.page_ready.connect(self._on_preview_ready)
        self._preview_service.page_failed.connect(self._on_preview_failed)

        self._item: Optional[QueueItemState] = None
        self._active_page: int = 1  # 1-based
        self._zoom_factor: float = 1.0
        self._fit_width: bool = True
        self._raw_canvas_pixmap: Optional[QPixmap] = None
        self._requested_thumbs: set[tuple[str, int]] = set()
        self._pending_canvas_req: Optional[tuple[str, int]] = None
        self._active_canvas_req_id: str = ""
        self._prefetch_canvas_req_id: str = ""
        self._prefetch_canvas_page: int = -1
        self._current_preset: Optional[PresetId] = None
        self._recommended_preset: Optional[PresetId] = None
        self._body_only_enabled: bool = False
        self._current_warnings: list[str] = []
        self._syncing_page_edit = False

        self._resize_debounce_timer = QTimer(self)
        self._resize_debounce_timer.setSingleShot(True)
        self._resize_debounce_timer.setInterval(50)
        self._resize_debounce_timer.timeout.connect(self._on_resize_debounced)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumWidth(330)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(10)

        # Sub-view switcher (页面预览 | 质量体检)
        self._subtab_seg = SegmentedControl(
            [("pages", "页面预览", "eye"), ("report", "质量体检", "check-circle")],
            current="pages",
            theme=self._tokens,
            parent=self,
        )
        self._subtab_seg.current_changed.connect(self._on_subtab_changed)
        root.addWidget(self._subtab_seg)

        # Stacked sub-views
        self._sub_stack = QStackedWidget(self)
        self._pages_view = self._build_pages_view()
        self._report_view = self._build_report_view()
        self._sub_stack.addWidget(self._pages_view)   # index 0: pages
        self._sub_stack.addWidget(self._report_view)  # index 1: report
        root.addWidget(self._sub_stack, 1)

        self.set_item(None)
        self.apply_theme(self._tokens)

    # ------------------------------------------------------------------
    # Sub-view Builders
    # ------------------------------------------------------------------

    def _build_pages_view(self) -> QWidget:
        host = QWidget(self)
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._pages_state_stack = QStackedWidget(host)

        # State 0: Empty / No selection
        self._empty_preview = EmptyStateWidget(
            "eye",
            "选择 PDF 查看预览与选页",
            "点击左侧队列中的任意文档，可逐页浏览并勾选转换页码",
            theme=self._tokens,
            parent=host,
        )
        self._pages_state_stack.addWidget(self._empty_preview)  # 0

        # State 1: Locked PDF prompt
        self._locked_preview = EmptyStateWidget(
            "lock",
            "文档已加密，解锁后即可预览",
            "输入打开密码解锁后，将自动渲染缩略图与高清页面",
            icon_tone="warn",
            theme=self._tokens,
            parent=host,
        )
        self._btn_locked_unlock = self._locked_preview.add_action(
            "输入密码解锁",
            self._on_unlock_clicked,
            variant="primary",
            icon_name="unlock",
        )
        self._pages_state_stack.addWidget(self._locked_preview)  # 1

        # State 2: Invalid / Error PDF
        self._invalid_preview = EmptyStateWidget(
            "x-circle",
            "无法预览此文档",
            "文件可能已损坏、为空或页数为 0",
            icon_tone="err",
            theme=self._tokens,
            parent=host,
        )
        self._pages_state_stack.addWidget(self._invalid_preview)  # 2

        # State 3: Active PDF Viewer + Thumbnail Strip
        viewer = QWidget(host)
        v_lay = QVBoxLayout(viewer)
        v_lay.setContentsMargins(0, 0, 0, 0)
        v_lay.setSpacing(8)

        # Selection toolbar
        sel_bar = QFrame(viewer)
        sel_bar.setProperty("summaryStrip", True)
        sb_lay = QHBoxLayout(sel_bar)
        sb_lay.setContentsMargins(10, 5, 8, 5)
        sb_lay.setSpacing(6)

        self._sel_count_badge = StatusBadge("已选 0/0 页", tone="info", parent=sel_bar)
        sb_lay.addWidget(self._sel_count_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        sb_lay.addStretch(1)

        self._btn_sel_all = QPushButton("全选", sel_bar)
        self._btn_sel_inv = QPushButton("反选", sel_bar)
        self._btn_sel_clr = QPushButton("清除", sel_bar)
        for btn, handler in (
            (self._btn_sel_all, self._on_select_all),
            (self._btn_sel_inv, self._on_invert_selection),
            (self._btn_sel_clr, self._on_clear_selection),
        ):
            btn.setProperty("variant", "ghost")
            btn.setProperty("compact", True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(handler)
            sb_lay.addWidget(btn)
        v_lay.addWidget(sel_bar)

        # Split area: left thumbnail QListView + right HD canvas
        split_row = QHBoxLayout()
        split_row.setContentsMargins(0, 0, 0, 0)
        split_row.setSpacing(8)

        self._thumb_model = PageThumbListModel(viewer)
        self._thumb_list = PageThumbListView(
            self._thumb_model,
            theme=self._tokens,
            thumb_requester=self._request_page_thumb,
            parent=viewer,
        )
        self._thumb_list.page_toggled.connect(self._on_page_toggled)
        self._thumb_list.page_activated.connect(self.jump_to_page)
        split_row.addWidget(self._thumb_list, 0)

        # Right canvas column
        canvas_card = QFrame(viewer)
        canvas_card.setProperty("card", True)
        c_lay = QVBoxLayout(canvas_card)
        c_lay.setContentsMargins(8, 6, 8, 8)
        c_lay.setSpacing(6)

        # Canvas toolbar (page nav + zoom controls)
        nav_row = QHBoxLayout()
        nav_row.setContentsMargins(0, 0, 0, 0)
        nav_row.setSpacing(4)

        self._btn_prev_page = IconButton("chevron-left", tooltip="上一页 (← / PgUp)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_prev_page.clicked.connect(lambda: self.jump_to_page(self._active_page - 1))
        nav_row.addWidget(self._btn_prev_page, 0, Qt.AlignmentFlag.AlignVCenter)

        self._page_num_edit = QLineEdit("1", canvas_card)
        self._page_num_edit.setObjectName("PreviewPageInput")
        self._page_num_edit.setProperty("mono", True)
        self._page_num_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._page_num_edit.setFixedSize(40, 26)
        self._page_num_edit.returnPressed.connect(self._on_page_input_commit)
        nav_row.addWidget(self._page_num_edit, 0, Qt.AlignmentFlag.AlignVCenter)

        self._page_total_lbl = QLabel("/ 1", canvas_card)
        self._page_total_lbl.setProperty("role", "muted")
        self._page_total_lbl.setProperty("mono", True)
        self._page_total_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._page_total_lbl.setFixedHeight(26)
        nav_row.addWidget(self._page_total_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_next_page = IconButton("chevron-right", tooltip="下一页 (→ / PgDn)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_next_page.clicked.connect(lambda: self.jump_to_page(self._active_page + 1))
        nav_row.addWidget(self._btn_next_page, 0, Qt.AlignmentFlag.AlignVCenter)

        nav_row.addStretch(1)

        self._btn_zoom_out = IconButton("zoom-out", tooltip="缩小 (Ctrl+-)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_zoom_out.clicked.connect(lambda: self._step_zoom(-0.2))
        nav_row.addWidget(self._btn_zoom_out, 0, Qt.AlignmentFlag.AlignVCenter)

        self._zoom_lbl = QLabel("适应", canvas_card)
        self._zoom_lbl.setProperty("role", "muted")
        self._zoom_lbl.setProperty("mono", True)
        self._zoom_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._zoom_lbl.setMinimumWidth(38)
        self._zoom_lbl.setFixedHeight(26)
        nav_row.addWidget(self._zoom_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_zoom_in = IconButton("zoom-in", tooltip="放大 (Ctrl++)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_zoom_in.clicked.connect(lambda: self._step_zoom(0.2))
        nav_row.addWidget(self._btn_zoom_in, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_fit_width = IconButton("fit-width", tooltip="适应宽度 (Ctrl+0)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_fit_width.clicked.connect(self._set_fit_width)
        nav_row.addWidget(self._btn_fit_width, 0, Qt.AlignmentFlag.AlignVCenter)

        c_lay.addLayout(nav_row)
        c_lay.addWidget(Divider(Qt.Orientation.Horizontal, canvas_card))

        # Canvas scroll area
        self._canvas_scroll = QScrollArea(canvas_card)
        self._canvas_scroll.setWidgetResizable(True)
        self._canvas_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._canvas_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._canvas_scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._thumb_list.installEventFilter(self)
        self._canvas_scroll.installEventFilter(self)
        self._canvas_scroll.viewport().installEventFilter(self)

        self._canvas_holder = QWidget(self._canvas_scroll)
        holder_lay = QVBoxLayout(self._canvas_holder)
        holder_lay.setContentsMargins(8, 8, 8, 8)
        holder_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._canvas_label = QLabel("正在渲染页面...", self._canvas_holder)
        self._canvas_label.setObjectName("PdfCanvasLabel")
        self._canvas_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._canvas_label.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        holder_lay.addWidget(self._canvas_label, 0, Qt.AlignmentFlag.AlignCenter)

        self._canvas_scroll.setWidget(self._canvas_holder)
        c_lay.addWidget(self._canvas_scroll, 1)

        split_row.addWidget(canvas_card, 1)
        v_lay.addLayout(split_row, 1)

        self._pages_state_stack.addWidget(viewer)  # 3
        lay.addWidget(self._pages_state_stack, 1)
        return host

    def _build_report_view(self) -> QWidget:
        host = QWidget(self)
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._report_state_stack = QStackedWidget(host)

        self._empty_report = EmptyStateWidget(
            "check-circle",
            "转换完成后生成质量体检报告",
            "将展示耗时、提取统计、OCR 引擎详情与逐页可跳转警告",
            theme=self._tokens,
            parent=host,
        )
        self._report_state_stack.addWidget(self._empty_report)  # 0

        # Active report scrollable body
        scroll = QScrollArea(host)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body_w = QWidget(scroll)
        body = QVBoxLayout(body_w)
        body.setContentsMargins(2, 2, 2, 6)
        body.setSpacing(10)

        # Header summary card
        self._rep_header_card = QFrame(body_w)
        self._rep_header_card.setProperty("card", True)
        rh_lay = QVBoxLayout(self._rep_header_card)
        rh_lay.setContentsMargins(12, 10, 12, 10)
        rh_lay.setSpacing(8)

        rh_top = QHBoxLayout()
        rh_top.setContentsMargins(0, 0, 0, 0)
        rh_top.setSpacing(8)
        self._rep_title_lbl = QLabel("文档质量体检", self._rep_header_card)
        self._rep_title_lbl.setProperty("role", "section")
        self._rep_title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        rh_top.addWidget(self._rep_title_lbl, 1)

        self._rep_status_badge = StatusBadge("转换完成", tone="ok", parent=self._rep_header_card)
        rh_top.addWidget(self._rep_status_badge, 0)
        rh_lay.addLayout(rh_top)

        self._rep_meta_lbl = QLabel("", self._rep_header_card)
        self._rep_meta_lbl.setProperty("role", "muted")
        self._rep_meta_lbl.setWordWrap(True)
        rh_lay.addWidget(self._rep_meta_lbl)

        # Quick open/reveal row
        self._rep_actions_row = QWidget(self._rep_header_card)
        ra_lay = QHBoxLayout(self._rep_actions_row)
        ra_lay.setContentsMargins(0, 2, 0, 0)
        ra_lay.setSpacing(8)
        self._btn_rep_open = QPushButton("打开 Word", self._rep_actions_row)
        self._btn_rep_open.setProperty("variant", "primary")
        self._btn_rep_open.setProperty("compact", True)
        self._btn_rep_open.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_rep_open.clicked.connect(self._on_open_output_clicked)
        ra_lay.addWidget(self._btn_rep_open)

        self._btn_rep_reveal = QPushButton("定位文件夹", self._rep_actions_row)
        self._btn_rep_reveal.setProperty("variant", "outline")
        self._btn_rep_reveal.setProperty("compact", True)
        self._btn_rep_reveal.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_rep_reveal.clicked.connect(self._on_reveal_output_clicked)
        ra_lay.addWidget(self._btn_rep_reveal)
        ra_lay.addStretch(1)
        rh_lay.addWidget(self._rep_actions_row)

        # Diagnostic actions row: Copy report summary (all states) + Apply recommended preset (preflight)
        self._rep_diag_row = QWidget(self._rep_header_card)
        rd_lay = QHBoxLayout(self._rep_diag_row)
        rd_lay.setContentsMargins(0, 2, 0, 0)
        rd_lay.setSpacing(6)

        self._btn_copy_report = QPushButton("复制报告摘要", self._rep_diag_row)
        self._btn_copy_report.setObjectName("ReportCopySummaryBtn")
        self._btn_copy_report.setProperty("variant", "outline")
        self._btn_copy_report.setProperty("compact", True)
        self._btn_copy_report.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_copy_report.setIconSize(QSize(13, 13))
        self._btn_copy_report.setToolTip("复制结构化质量体检摘要与逐页警告到剪贴板")
        self._btn_copy_report.clicked.connect(self.copy_report_summary)
        rd_lay.addWidget(self._btn_copy_report)

        self._btn_apply_preset = QPushButton("一键套用推荐预设", self._rep_diag_row)
        self._btn_apply_preset.setObjectName("ReportApplyPresetBtn")
        self._btn_apply_preset.setProperty("variant", "accent")
        self._btn_apply_preset.setProperty("compact", True)
        self._btn_apply_preset.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_apply_preset.setIconSize(QSize(13, 13))
        self._btn_apply_preset.clicked.connect(self._on_apply_preset_clicked)
        self._btn_apply_preset.setVisible(False)
        rd_lay.addWidget(self._btn_apply_preset)

        rd_lay.addStretch(1)
        rh_lay.addWidget(self._rep_diag_row)
        body.addWidget(self._rep_header_card)

        # Gentle book preflight recommendation banner (looks_like_book & not body_only)
        self._book_recommend_card = QFrame(body_w)
        self._book_recommend_card.setObjectName("BookRecommendBanner")
        self._book_recommend_card.setProperty("banner", True)
        self._book_recommend_card.setProperty("tone", "info")
        br_lay = QVBoxLayout(self._book_recommend_card)
        br_lay.setContentsMargins(11, 9, 11, 9)
        br_lay.setSpacing(7)

        br_top = QHBoxLayout()
        br_top.setContentsMargins(0, 0, 0, 0)
        br_top.setSpacing(7)
        self._book_rec_icon = QLabel(self._book_recommend_card)
        self._book_rec_icon.setFixedSize(16, 16)
        self._book_rec_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        br_top.addWidget(self._book_rec_icon, 0, Qt.AlignmentFlag.AlignTop)

        self._book_rec_lbl = QLabel(
            "检测到疑似扫描书籍，建议开启「专注正文」自动过滤封面、版权页、扉页与致谢页。",
            self._book_recommend_card,
        )
        self._book_rec_lbl.setWordWrap(True)
        br_top.addWidget(self._book_rec_lbl, 1)
        br_lay.addLayout(br_top)

        br_act = QHBoxLayout()
        br_act.setContentsMargins(23, 0, 0, 0)
        br_act.setSpacing(6)
        self._btn_enable_body_only = QPushButton("一键开启专注正文", self._book_recommend_card)
        self._btn_enable_body_only.setObjectName("ReportEnableBodyOnlyBtn")
        self._btn_enable_body_only.setProperty("variant", "accent")
        self._btn_enable_body_only.setProperty("compact", True)
        self._btn_enable_body_only.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_enable_body_only.setIconSize(QSize(13, 13))
        self._btn_enable_body_only.setToolTip(
            "开启转换配置中的「专注正文」，自动跳过封面、版权页、致谢与纯空白页"
        )
        self._btn_enable_body_only.clicked.connect(self._on_enable_body_only_clicked)
        br_act.addWidget(self._btn_enable_body_only, 0)
        br_act.addStretch(1)
        br_lay.addLayout(br_act)

        self._book_recommend_card.setVisible(False)
        body.addWidget(self._book_recommend_card)

        # KPI Grid (2 columns x 3 rows + optional full-width skipped non-body tile)
        kpi_grid = QGridLayout()
        kpi_grid.setContentsMargins(0, 0, 0, 0)
        kpi_grid.setHorizontalSpacing(8)
        kpi_grid.setVerticalSpacing(8)

        self._tile_elapsed = _MetricTile("转换耗时", "—", theme=self._tokens, parent=body_w)
        self._tile_pages = _MetricTile("转换页数", "—", theme=self._tokens, parent=body_w)
        self._tile_chars = _MetricTile("提取字数", "—", theme=self._tokens, parent=body_w)
        self._tile_tables = _MetricTile("识别表格", "—", theme=self._tokens, parent=body_w)
        self._tile_images = _MetricTile("提取图片", "—", theme=self._tokens, parent=body_w)
        self._tile_ocr = _MetricTile("OCR 页数 / 引擎", "—", theme=self._tokens, parent=body_w)
        self._tile_skipped_non_body = _MetricTile(
            "已过滤非正文页", "—", theme=self._tokens, parent=body_w
        )
        self._tile_skipped_non_body.setObjectName("ReportSkippedNonBodyTile")
        self._tile_skipped_non_body.apply_theme(self._tokens)
        self._tile_skipped_non_body.setVisible(False)

        self._metric_tiles: list[_MetricTile] = [
            self._tile_elapsed,
            self._tile_pages,
            self._tile_chars,
            self._tile_tables,
            self._tile_images,
            self._tile_ocr,
        ]
        for idx, tile in enumerate(self._metric_tiles):
            kpi_grid.addWidget(tile, idx // 2, idx % 2)
        kpi_grid.addWidget(self._tile_skipped_non_body, 3, 0, 1, 2)
        self._metric_tiles.append(self._tile_skipped_non_body)
        body.addLayout(kpi_grid)

        # Per-page warnings card
        self._warnings_card = QFrame(body_w)
        self._warnings_card.setProperty("card", True)
        wc_lay = QVBoxLayout(self._warnings_card)
        wc_lay.setContentsMargins(12, 10, 12, 10)
        wc_lay.setSpacing(6)

        w_head = QHBoxLayout()
        w_head.setContentsMargins(0, 0, 0, 0)
        self._warnings_title_lbl = QLabel("逐页质量提示", self._warnings_card)
        self._warnings_title_lbl.setProperty("role", "section")
        w_head.addWidget(self._warnings_title_lbl)
        w_head.addStretch(1)
        self._warnings_hint_lbl = QLabel("点击跳转原 PDF 页", self._warnings_card)
        self._warnings_hint_lbl.setProperty("role", "muted")
        w_head.addWidget(self._warnings_hint_lbl)
        wc_lay.addLayout(w_head)

        self._warnings_list_lay = QVBoxLayout()
        self._warnings_list_lay.setContentsMargins(0, 2, 0, 0)
        self._warnings_list_lay.setSpacing(6)
        wc_lay.addLayout(self._warnings_list_lay)
        self._warning_buttons: list[_WarningRowCard] = []
        body.addWidget(self._warnings_card)

        # Prominent Force-OCR Recovery CTA
        self._btn_force_ocr = QPushButton("文字/排版异常？用强制 OCR 重转", body_w)
        self._btn_force_ocr.setObjectName("ReportForceOcrBtn")
        self._btn_force_ocr.setProperty("variant", "outline")
        self._btn_force_ocr.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_force_ocr.setMinimumHeight(38)
        self._btn_force_ocr.setIconSize(QSize(15, 15))
        self._btn_force_ocr.clicked.connect(self._on_force_ocr_clicked)
        body.addWidget(self._btn_force_ocr)

        body.addStretch(1)
        scroll.setWidget(body_w)
        self._report_state_stack.addWidget(scroll)  # 1
        lay.addWidget(self._report_state_stack, 1)
        return host

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def preview_service(self) -> PreviewService:
        assert self._preview_service is not None
        return self._preview_service

    @property
    def thumb_model(self) -> PageThumbListModel:
        return self._thumb_model

    @property
    def thumb_list(self) -> PageThumbListView:
        return self._thumb_list

    @property
    def active_page(self) -> int:
        return self._active_page

    @property
    def current_subtab(self) -> str:
        return self._subtab_seg.current_key()

    @property
    def zoom_factor(self) -> float:
        return self._zoom_factor

    @property
    def is_fit_width(self) -> bool:
        return self._fit_width

    @property
    def copy_report_button(self) -> QPushButton:
        return self._btn_copy_report

    @property
    def apply_preset_button(self) -> QPushButton:
        return self._btn_apply_preset

    @property
    def enable_body_only_button(self) -> QPushButton:
        return self._btn_enable_body_only

    @property
    def book_recommend_banner(self) -> QFrame:
        return self._book_recommend_card

    @property
    def skipped_non_body_tile(self) -> _MetricTile:
        return self._tile_skipped_non_body

    @property
    def resize_debounce_timer(self) -> QTimer:
        return self._resize_debounce_timer

    def set_current_preset(self, preset_id: Optional[PresetId]) -> None:
        """Keep track of the active global preset in ConfigPanel."""
        self._current_preset = preset_id
        if self._item is not None and self._item.report is None and self._item.preflight is not None:
            self._sync_apply_preset_button()

    def set_body_only_enabled(self, enabled: bool) -> None:
        """Keep track of whether global ConfigPanel currently enables ``body_only``."""
        self._body_only_enabled = bool(enabled)
        self._sync_book_recommend_banner()

    def set_subtab(self, key: str) -> None:
        norm = "report" if key == "report" else "pages"
        self._subtab_seg.set_current_key(norm, emit=False)
        self._sub_stack.setCurrentIndex(1 if norm == "report" else 0)

    def _on_subtab_changed(self, key: str) -> None:
        self._sub_stack.setCurrentIndex(1 if key == "report" else 0)

    def set_item(
        self,
        item: Optional[QueueItemState],
        *,
        subtab: Optional[str] = None,
    ) -> None:
        """Display ``item`` in the preview & inspection panel."""
        same_file = (
            self._item is not None
            and item is not None
            and self._item.item_id == item.item_id
            and self._item.file_path == item.file_path
            and self._item.password == item.password
        )
        self._item = item

        if not same_file:
            if self._preview_service is not None:
                if self._active_canvas_req_id:
                    self._preview_service.cancel_request(self._active_canvas_req_id)
                if self._prefetch_canvas_req_id:
                    self._preview_service.cancel_request(self._prefetch_canvas_req_id)
            self._active_page = 1
            self._raw_canvas_pixmap = None
            self._requested_thumbs.clear()
            self._pending_canvas_req = None
            self._active_canvas_req_id = ""
            self._prefetch_canvas_req_id = ""
            self._prefetch_canvas_page = -1

        self._refresh_pages_view(keep_pixmaps=same_file)
        self._refresh_report_view()

        if subtab is not None:
            self.set_subtab(subtab)

    def refresh_item(self, item: QueueItemState) -> None:
        """Refresh view when ``item`` metadata, unlock status, or report updates."""
        if self._item is None or self._item.item_id != item.item_id:
            return
        self.set_item(item)

    def sync_item_selection(
        self,
        item_id: str,
        page_range: str,
        selected_pages: Sequence[int],
    ) -> None:
        """Synchronize thumbnail checkboxes when per-file ``page_range`` input changes."""
        if self._item is None or self._item.item_id != item_id:
            return
        total = self._item.page_count
        if total <= 0:
            return
        if not (page_range or "").strip() and not selected_pages:
            if self._item.is_empty_page_selection:
                pages: Sequence[int] = []
            else:
                pages = list(range(1, total + 1))
        else:
            pages = selected_pages
        self._thumb_model.set_checked_pages(pages)
        self._update_selection_badge()

    def jump_to_page(self, page_num: int) -> None:
        """Jump HD preview canvas and thumbnail strip to 1-based ``page_num``."""
        if self._item is None or self._item.page_count <= 0:
            return
        clamped = max(1, min(int(page_num), self._item.page_count))
        self._active_page = clamped
        self._syncing_page_edit = True
        try:
            self._page_num_edit.setText(str(clamped))
            self._page_total_lbl.setText(f"/ {self._item.page_count}")
        finally:
            self._syncing_page_edit = False

        idx = self._thumb_model.index(clamped - 1, 0)
        if idx.isValid():
            self._thumb_list.setCurrentIndex(idx)
            self._thumb_list.scrollTo(idx, QAbstractItemView.ScrollHint.EnsureVisible)

        self._btn_prev_page.setEnabled(clamped > 1)
        self._btn_next_page.setEnabled(clamped < self._item.page_count)
        self._request_canvas_page(clamped - 1)

    def inject_rendered_pages(
        self,
        *,
        thumb_images: Optional[dict[int, QImage]] = None,
        canvas_page_index: Optional[int] = None,
        canvas_image: Optional[QImage] = None,
    ) -> None:
        """Synchronously populate rendered thumbnails/canvas (used by deterministic capture)."""
        if thumb_images:
            for p_idx, img in thumb_images.items():
                self._thumb_model.set_page_pixmap(p_idx, img)
        if canvas_image is not None and not canvas_image.isNull():
            if canvas_page_index is None or canvas_page_index == (self._active_page - 1):
                self._raw_canvas_pixmap = QPixmap.fromImage(canvas_image)
                self._apply_canvas_pixmap()

    # ------------------------------------------------------------------
    # Pages Sub-view Logic
    # ------------------------------------------------------------------

    def _refresh_pages_view(self, *, keep_pixmaps: bool = False) -> None:
        item = self._item
        if item is None:
            self._pages_state_stack.setCurrentIndex(0)
            return
        if item.is_locked:
            self._pages_state_stack.setCurrentIndex(1)
            return
        if item.status_key == "INVALID" or item.page_count <= 0:
            msg = item.error_message or (
                "正在分析 PDF 页面结构..." if item.status_key == "PREFLIGHTING" else "文件已损坏或不包含可预览页面"
            )
            self._invalid_preview.set_content(
                title="正在预检文档..." if item.status_key == "PREFLIGHTING" else "无法预览此文档",
                subtitle=msg,
                icon_name="scan" if item.status_key == "PREFLIGHTING" else "x-circle",
                icon_tone="info" if item.status_key == "PREFLIGHTING" else "err",
            )
            self._pages_state_stack.setCurrentIndex(2)
            return

        total = item.page_count
        checked = self._resolve_checked_pages(item)
        warn_pages: set[int] = set()
        if item.preflight is not None:
            for pa in item.preflight.page_analyses:
                if pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.HYBRID_OCR):
                    warn_pages.add(pa.page_index + 1)

        self._thumb_model.set_document(
            total,
            checked,
            warn_pages=warn_pages,
            clear_pixmaps=not keep_pixmaps,
        )
        self._pages_state_stack.setCurrentIndex(3)
        self._update_selection_badge()
        self.jump_to_page(min(self._active_page, total))

    @staticmethod
    def _resolve_checked_pages(item: QueueItemState) -> list[int]:
        total = item.page_count
        if total <= 0:
            return []
        if item.is_empty_page_selection:
            return []
        if item.page_range.strip():
            try:
                return parse_page_range(item.page_range, total)
            except PageRangeError:
                pass
        if item.selected_pages:
            valid = sorted({p for p in item.selected_pages if 1 <= p <= total})
            if valid:
                return valid
        return list(range(1, total + 1))

    def _update_selection_badge(self) -> None:
        total = self._thumb_model.rowCount()
        checked = len(self._thumb_model.checked_pages_sorted())
        tone = "warn" if checked == 0 else ("neutral" if checked == total else "info")
        self._sel_count_badge.set_badge(f"已选 {checked}/{total} 页", tone)

    def _emit_selection_change(self, pages: list[int]) -> None:
        self._update_selection_badge()
        if self._item is None:
            return
        total = self._item.page_count
        if not pages:
            expr = ""
        else:
            expr = format_page_range(pages, total_pages=total, collapse_all=True)
        self.page_selection_changed.emit(self._item.item_id, expr, list(pages))

    def _on_page_toggled(self, page_num: int) -> None:
        pages = self._thumb_model.toggle_page(page_num)
        self._emit_selection_change(pages)

    def _on_select_all(self) -> None:
        pages = self._thumb_model.select_all()
        self._emit_selection_change(pages)

    def _on_invert_selection(self) -> None:
        pages = self._thumb_model.invert_selection()
        self._emit_selection_change(pages)

    def _on_clear_selection(self) -> None:
        pages = self._thumb_model.clear_selection()
        self._emit_selection_change(pages)

    def _on_page_input_commit(self) -> None:
        if self._syncing_page_edit or self._item is None:
            return
        raw = self._page_num_edit.text().strip()
        if raw.isdigit():
            self.jump_to_page(int(raw))
        else:
            self._page_num_edit.setText(str(self._active_page))

    def _step_zoom(self, delta: float) -> None:
        self._fit_width = False
        self._zoom_factor = max(0.5, min(2.5, round(self._zoom_factor + delta, 2)))
        self._zoom_lbl.setText(f"{int(round(self._zoom_factor * 100))}%")
        self._apply_canvas_pixmap()

    def _set_fit_width(self) -> None:
        self._fit_width = True
        self._zoom_factor = 1.0
        self._zoom_lbl.setText("适应")
        self._apply_canvas_pixmap()

    def _request_page_thumb(self, page_index: int) -> None:
        item = self._item
        if item is None or item.is_locked or not item.file_path or self._preview_service is None:
            return
        key = (item.file_path, page_index)
        cached = self._preview_service.get_cached_image(
            item.file_path,
            page_index,
            kind=PreviewKind.PAGE_THUMB,
            password=item.password,
        )
        if cached is not None:
            self._thumb_model.set_page_pixmap(page_index, cached)
            return
        if key in self._requested_thumbs:
            return
        if not Path(item.file_path).is_file():
            return
        self._requested_thumbs.add(key)
        self._preview_service.request_page(
            item.file_path,
            page_index,
            kind=PreviewKind.PAGE_THUMB,
            password=item.password,
        )

    def _request_canvas_page(self, page_index: int) -> None:
        item = self._item
        if item is None or item.is_locked or self._preview_service is None:
            return
        target_req = (item.file_path, page_index)
        if self._active_canvas_req_id and self._pending_canvas_req != target_req:
            self._preview_service.cancel_request(self._active_canvas_req_id)
            self._active_canvas_req_id = ""
        if self._prefetch_canvas_req_id and self._prefetch_canvas_page != page_index:
            self._preview_service.cancel_request(self._prefetch_canvas_req_id)
            self._prefetch_canvas_req_id = ""
            self._prefetch_canvas_page = -1

        self._pending_canvas_req = target_req
        cached = self._preview_service.get_cached_image(
            item.file_path,
            page_index,
            kind=PreviewKind.CANVAS,
            password=item.password,
        )
        if cached is not None:
            self._active_canvas_req_id = ""
            self._raw_canvas_pixmap = QPixmap.fromImage(cached)
            self._apply_canvas_pixmap()
            self._prefetch_adjacent_page(page_index + 1)
            return
        if not item.file_path or not Path(item.file_path).is_file():
            self._active_canvas_req_id = ""
            self._raw_canvas_pixmap = None
            self._canvas_label.setPixmap(QPixmap())
            self._canvas_label.setText(f"第 {page_index + 1} 页预览暂不可用")
            return
        self._canvas_label.setText(f"正在渲染第 {page_index + 1} 页...")
        self._active_canvas_req_id = self._preview_service.request_page(
            item.file_path,
            page_index,
            kind=PreviewKind.CANVAS,
            password=item.password,
            priority=0,
        )

    def _prefetch_adjacent_page(self, next_page_index: int) -> None:
        """Low-priority prefetch of ``next_page_index`` (page + 1) after active page settles."""
        item = self._item
        if item is None or item.is_locked or self._preview_service is None:
            return
        if next_page_index < 0 or next_page_index >= item.page_count:
            return
        if not item.file_path or not Path(item.file_path).is_file():
            return
        if (
            self._preview_service.get_cached_image(
                item.file_path,
                next_page_index,
                kind=PreviewKind.CANVAS,
                password=item.password,
            )
            is not None
        ):
            return
        if self._prefetch_canvas_req_id and self._prefetch_canvas_page == next_page_index:
            return
        if self._prefetch_canvas_req_id:
            self._preview_service.cancel_request(self._prefetch_canvas_req_id)
        self._prefetch_canvas_page = next_page_index
        self._prefetch_canvas_req_id = self._preview_service.request_page(
            item.file_path,
            next_page_index,
            kind=PreviewKind.CANVAS,
            password=item.password,
            priority=25,
        )

    def _on_preview_ready(
        self,
        _req_id: str,
        file_path: str,
        page_index: int,
        kind: object,
        qimage: object,
    ) -> None:
        if self._item is None or self._item.file_path != file_path:
            return
        if not isinstance(qimage, QImage) or qimage.isNull():
            return
        if kind == PreviewKind.PAGE_THUMB:
            self._thumb_model.set_page_pixmap(page_index, qimage)
        elif kind == PreviewKind.CANVAS:
            if page_index == self._prefetch_canvas_page:
                self._prefetch_canvas_req_id = ""
                self._prefetch_canvas_page = -1
            if page_index == (self._active_page - 1):
                self._active_canvas_req_id = ""
                self._raw_canvas_pixmap = QPixmap.fromImage(qimage)
                self._apply_canvas_pixmap()
                self._prefetch_adjacent_page(page_index + 1)

    def _on_preview_failed(
        self,
        _req_id: str,
        file_path: str,
        page_index: int,
        error_code: str,
        error_message: str,
    ) -> None:
        if self._item is None or self._item.file_path != file_path:
            return
        if error_code in ("ERR_PASSWORD_REQUIRED", "ERR_WRONG_PASSWORD"):
            self._pages_state_stack.setCurrentIndex(1)
            return
        if page_index == (self._active_page - 1):
            self._canvas_label.setPixmap(QPixmap())
            self._canvas_label.setText(error_message or "页面渲染失败")

    def _apply_canvas_pixmap(self) -> None:
        pm = self._raw_canvas_pixmap
        if pm is None or pm.isNull():
            return
        vp = self._canvas_scroll.viewport()
        avail_w = max(180, (vp.width() if vp is not None else 320) - 24)
        if self._fit_width:
            target_w = avail_w
        else:
            target_w = max(120, int(round(avail_w * self._zoom_factor)))
        scaled = pm.scaledToWidth(target_w, Qt.TransformationMode.SmoothTransformation)
        self._canvas_label.setText("")
        self._canvas_label.setPixmap(scaled)
        self._canvas_label.setFixedSize(scaled.size())

    def _on_resize_debounced(self) -> None:
        if self._raw_canvas_pixmap is not None and self._fit_width:
            self._apply_canvas_pixmap()

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        if self._raw_canvas_pixmap is not None and self._fit_width:
            self._resize_debounce_timer.start(50)

    def _is_text_input_focused(self) -> bool:
        fw = QApplication.focusWidget()
        return isinstance(fw, QLineEdit) or self._page_num_edit.hasFocus()

    def _handle_ctrl_wheel(self, event: QWheelEvent) -> bool:
        if self.current_subtab != "pages":
            return False
        if self._item is None or self._item.is_locked or self._item.page_count <= 0:
            return False
        if self._pages_state_stack.currentIndex() != 3:
            return False
        angle_y = event.angleDelta().y()
        if angle_y == 0:
            angle_y = event.pixelDelta().y()
        if angle_y == 0:
            return False
        self._step_zoom(0.1 if angle_y > 0 else -0.1)
        event.accept()
        return True

    def _handle_preview_key_event(self, event: QKeyEvent) -> bool:
        if self._is_text_input_focused():
            return False
        if self.current_subtab != "pages":
            return False
        if self._item is None or self._item.is_locked or self._item.page_count <= 0:
            return False

        mods = event.modifiers()
        key = event.key()

        if mods & Qt.KeyboardModifier.ControlModifier:
            if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
                self._step_zoom(0.2)
                event.accept()
                return True
            if key in (Qt.Key.Key_Minus, Qt.Key.Key_Underscore):
                self._step_zoom(-0.2)
                event.accept()
                return True
            if key == Qt.Key.Key_0:
                self._set_fit_width()
                event.accept()
                return True
            return False

        if not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            if key in (Qt.Key.Key_Left, Qt.Key.Key_PageUp):
                self.jump_to_page(self._active_page - 1)
                event.accept()
                return True
            if key in (Qt.Key.Key_Right, Qt.Key.Key_PageDown):
                self.jump_to_page(self._active_page + 1)
                event.accept()
                return True

        return False

    def eventFilter(self, watched: object, event: QEvent) -> bool:
        etype = event.type()
        if etype == QEvent.Type.Wheel and isinstance(event, QWheelEvent):
            if watched in (self._canvas_scroll, self._canvas_scroll.viewport()):
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    if self._handle_ctrl_wheel(event):
                        return True
        elif etype == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if watched in (self._canvas_scroll, self._canvas_scroll.viewport(), self._thumb_list):
                if self._handle_preview_key_event(event):
                    return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._handle_preview_key_event(event):
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if (event.modifiers() & Qt.KeyboardModifier.ControlModifier) and self._handle_ctrl_wheel(event):
            return
        super().wheelEvent(event)

    # ------------------------------------------------------------------
    # Quality Inspection Sub-view Logic
    # ------------------------------------------------------------------

    def _clear_warning_rows(self) -> None:
        self._warning_buttons.clear()
        while self._warnings_list_lay.count() > 0:
            child = self._warnings_list_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _refresh_report_view(self) -> None:
        item = self._item
        if item is None or (item.report is None and item.preflight is None):
            self._recommended_preset = None
            self._current_warnings = []
            self._book_recommend_card.setVisible(False)
            self._tile_skipped_non_body.setVisible(False)
            self._report_state_stack.setCurrentIndex(0)
            return

        self._report_state_stack.setCurrentIndex(1)
        self._clear_warning_rows()
        rep = item.report
        pf = item.preflight

        self._rep_title_lbl.setText(item.file_name)
        self._rep_title_lbl.setToolTip(item.file_path)

        # Compute extracted char count estimate from preflight page_analyses
        total_chars = 0
        if pf is not None and pf.page_analyses:
            total_chars = sum(max(pa.visible_chars, pa.char_count) for pa in pf.page_analyses)

        if rep is not None:
            self._recommended_preset = None
            self._btn_apply_preset.setVisible(False)
            self._book_recommend_card.setVisible(False)
            status_map = {
                "DONE": ("转换完成", "ok"),
                "PARTIAL": ("部分完成", "warn"),
                "FAILED": ("转换失败", "err"),
                "CANCELLED": ("已取消", "neutral"),
            }
            st_lbl, st_tone = status_map.get(item.status_key, ("已完成", "ok"))
            self._rep_status_badge.set_badge(st_lbl, st_tone)

            mode_zh = "可编辑流式" if rep.mode == ConvertMode.FLOWING else "精准版面"
            preset_zh = PRESETS[rep.preset].name_zh if rep.preset in PRESETS else rep.preset.value
            size_str = format_file_size(rep.output_size_bytes) if rep.output_size_bytes > 0 else "—"
            skipped_non_body = int(getattr(rep, "skipped_non_body_pages", 0) or 0)
            meta_parts = [f"模式：{mode_zh}", f"预设：{preset_zh}", f"输出：{size_str}"]
            if rep.watermarks_removed > 0:
                meta_parts.append(f"去水印 {rep.watermarks_removed} 处")
            if skipped_non_body > 0:
                meta_parts.append(f"已过滤非正文页：{skipped_non_body} 页")
            if rep.sanitized:
                meta_parts.append("安检通过")
            self._rep_meta_lbl.setText(" · ".join(meta_parts))

            has_output = bool(rep.output_path or item.output_path) and item.status_key in ("DONE", "PARTIAL")
            self._rep_actions_row.setVisible(has_output)
            self._rep_diag_row.setVisible(True)

            self._tile_elapsed.set_value(format_elapsed(rep.elapsed_sec))
            t_pages = rep.total_pages or item.page_count
            c_pages = rep.converted_pages or (t_pages if item.status_key in ("DONE", "PARTIAL") else 0)
            self._tile_pages.set_value(f"{c_pages} / {t_pages} 页" if t_pages else f"{c_pages} 页")

            rep_chars = int(getattr(rep, "extracted_chars", 0) or 0) or total_chars
            self._tile_chars.set_value(f"{rep_chars:,} 字" if rep_chars > 0 else "—")

            tbl_str = f"{rep.tables_detected} 个"
            if rep.tables_merged > 0:
                tbl_str += f" (合{rep.tables_merged})"
            self._tile_tables.set_value(tbl_str)
            self._tile_images.set_value(f"{rep.images_extracted} 张")

            if rep.ocr_pages > 0:
                self._tile_ocr.set_value(f"{rep.ocr_pages} 页 · WinRT")
            elif rep.ocr_mode == OCRMode.OFF:
                self._tile_ocr.set_value("0 页 · 已关闭")
            else:
                self._tile_ocr.set_value("0 页 · 原生")

            if skipped_non_body > 0:
                self._tile_skipped_non_body.set_value(f"{skipped_non_body} 页")
                self._tile_skipped_non_body.setVisible(True)
            else:
                self._tile_skipped_non_body.setVisible(False)

            warnings = list(rep.warnings)
            for fp in rep.failed_pages:
                warnings.append(f"第 {fp} 页转换失败，已降级或跳过")
            if item.status_key == "FAILED" and (item.error_message or rep.error_message):
                err_txt = item.error_message or rep.error_message
                if err_txt not in warnings:
                    warnings.insert(0, err_txt)
            self._current_warnings = [str(w).strip() for w in warnings if str(w).strip()]
            self._populate_warnings(self._current_warnings)
            self._btn_force_ocr.setVisible(item.status_key != "INVALID")
        else:
            # Preflight-only summary before conversion
            assert pf is not None
            self._rep_status_badge.set_badge("待转换 · 预检摘要", "info")
            self._rep_actions_row.setVisible(False)
            self._rep_diag_row.setVisible(True)
            self._tile_skipped_non_body.setVisible(False)
            self._recommended_preset = pf.recommended_preset
            preset_zh = PRESETS[pf.recommended_preset].name_zh
            self._rep_meta_lbl.setText(
                f"入队智能预检已完成 · 推荐预设「{preset_zh}」"
            )
            self._sync_apply_preset_button()
            self._sync_book_recommend_banner()
            self._tile_elapsed.set_value("待转换")
            self._tile_pages.set_value(f"{pf.page_count} 页")
            self._tile_chars.set_value(f"{total_chars:,} 字" if total_chars > 0 else "—")
            self._tile_tables.set_value("—")
            self._tile_images.set_value("—")
            need_ocr = pf.scanned_pages + pf.garbled_pages + pf.hybrid_ocr_pages
            self._tile_ocr.set_value(f"预计 {need_ocr} 页 · WinRT" if need_ocr > 0 else "无需 OCR")

            pf_warnings = list(pf.warnings)
            for pa in pf.page_analyses:
                for note in pa.notes:
                    pf_warnings.append(f"第 {pa.page_index + 1} 页：{note}")
            if item.status_key in ("INVALID", "LOCKED") and item.error_message:
                pf_warnings.insert(0, item.error_message)
            self._current_warnings = [str(w).strip() for w in pf_warnings if str(w).strip()]
            self._populate_warnings(self._current_warnings)
            self._btn_force_ocr.setVisible(not item.is_locked and item.status_key != "INVALID")

    def _sync_apply_preset_button(self) -> None:
        item = self._item
        rec = self._recommended_preset
        if (
            item is None
            or item.report is not None
            or item.is_locked
            or item.status_key == "INVALID"
            or rec is None
            or rec not in PRESETS
        ):
            self._btn_apply_preset.setVisible(False)
            return
        preset_zh = PRESETS[rec].name_zh
        self._btn_apply_preset.setText("一键套用推荐预设")
        self._btn_apply_preset.setToolTip(f"将全局转换预设切换为「{preset_zh}」")
        self._btn_apply_preset.setVisible(True)

    def _sync_book_recommend_banner(self) -> None:
        item = self._item
        if (
            item is None
            or item.report is not None
            or item.preflight is None
            or item.is_locked
            or item.status_key == "INVALID"
            or self._body_only_enabled
        ):
            self._book_recommend_card.setVisible(False)
            return
        looks_like_book = bool(getattr(item.preflight, "looks_like_book", False))
        self._book_recommend_card.setVisible(looks_like_book)

    def build_report_summary_text(self) -> str:
        """Format structured diagnostic summary covering preflight, done, and failed states."""
        item = self._item
        if item is None:
            return ""
        rep = item.report
        pf = item.preflight
        lines: list[str] = ["【EdiTool 质量体检摘要】", f"文件：{item.file_name}"]
        if item.file_path:
            lines.append(f"源路径：{item.file_path}")

        total_chars = 0
        if pf is not None and pf.page_analyses:
            total_chars = sum(max(pa.visible_chars, pa.char_count) for pa in pf.page_analyses)

        if rep is not None:
            status_zh = {
                "DONE": "转换完成",
                "PARTIAL": "部分完成",
                "FAILED": "转换失败",
                "CANCELLED": "已取消",
            }.get(item.status_key, item.status_key)
            lines.append(f"状态：{status_zh}")
            out_path = rep.output_path or item.output_path
            if out_path:
                lines.append(f"输出路径：{out_path}")
            mode_zh = "可编辑流式" if rep.mode == ConvertMode.FLOWING else "精准版面"
            preset_zh = PRESETS[rep.preset].name_zh if rep.preset in PRESETS else rep.preset.value
            lines.append(f"配置：模式={mode_zh} · 预设={preset_zh}")
            t_pages = rep.total_pages or item.page_count
            c_pages = rep.converted_pages or (t_pages if item.status_key in ("DONE", "PARTIAL") else 0)
            rep_chars = int(getattr(rep, "extracted_chars", 0) or 0) or total_chars
            skipped_non_body = int(getattr(rep, "skipped_non_body_pages", 0) or 0)
            metrics = [
                f"耗时 {format_elapsed(rep.elapsed_sec)}",
                f"页数 {c_pages}/{t_pages} 页" if t_pages else f"页数 {c_pages} 页",
                f"表格 {rep.tables_detected} 个" + (f"（合并 {rep.tables_merged}）" if rep.tables_merged > 0 else ""),
                f"图片 {rep.images_extracted} 张",
                f"OCR {rep.ocr_pages} 页",
            ]
            if rep_chars > 0:
                metrics.insert(2, f"字数 {rep_chars:,} 字")
            if skipped_non_body > 0:
                metrics.append(f"已过滤非正文页：{skipped_non_body} 页")
            if rep.output_size_bytes > 0:
                metrics.append(f"输出体积 {format_file_size(rep.output_size_bytes)}")
            lines.append("核心指标：" + " · ".join(metrics))
            if item.status_key == "FAILED":
                err_msg = item.error_message or rep.error_message or error_message_zh(rep.error_code)
                if err_msg:
                    lines.append(f"失败原因：{err_msg}")
        elif pf is not None:
            badge_txt, _ = preflight_badge_info(item)
            preset_zh = PRESETS[pf.recommended_preset].name_zh if pf.recommended_preset in PRESETS else ""
            lines.append(f"状态：待转换（预检诊断 · {badge_txt}）")
            need_ocr = pf.scanned_pages + pf.garbled_pages + pf.hybrid_ocr_pages
            pf_metrics = [
                f"总页数 {pf.page_count} 页",
                f"原生 {pf.native_pages} 页",
                f"预计需 OCR {need_ocr} 页",
            ]
            if total_chars > 0:
                pf_metrics.append(f"预计字数 {total_chars:,} 字")
            if preset_zh:
                pf_metrics.append(f"推荐预设「{preset_zh}」")
            if bool(getattr(pf, "looks_like_book", False)):
                pf_metrics.append("疑似扫描书籍（建议开启专注正文）")
            lines.append("预检指标：" + " · ".join(pf_metrics))
        else:
            lines.append(f"状态：{item.status_key}")
            if item.error_message:
                lines.append(f"提示：{item.error_message}")

        if self._current_warnings:
            lines.append(f"逐页质量提示（共 {len(self._current_warnings)} 条）：")
            for warn in self._current_warnings:
                lines.append(f"- {warn}")
        else:
            lines.append("逐页质量提示：未检出异常告警")

        return "\n".join(lines)

    def copy_report_summary(self) -> str:
        """Copy formatted diagnostic summary to OS clipboard and emit toast feedback."""
        summary = self.build_report_summary_text()
        if not summary:
            return ""
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(summary)
        self.toast_requested.emit("已复制质量体检摘要到剪贴板", "ok")
        return summary

    def _on_apply_preset_clicked(self) -> None:
        if self._recommended_preset is None or self._recommended_preset not in PRESETS:
            return
        preset_zh = PRESETS[self._recommended_preset].name_zh
        self.apply_preset_requested.emit(self._recommended_preset)
        self.toast_requested.emit(f"已套用推荐预设「{preset_zh}」", "ok")

    def _on_enable_body_only_clicked(self) -> None:
        self.enable_body_only_requested.emit()
        self.toast_requested.emit("已开启「专注正文」，将自动过滤封面/版权/致谢等非正文页", "ok")

    def _populate_warnings(self, warnings: Sequence[str]) -> None:
        t = self._tokens
        cleaned = [str(w).strip() for w in warnings if str(w).strip()]
        if not cleaned:
            ok_lbl = QLabel("未检出异常告警，文档结构与文本编码状态良好。", self._warnings_card)
            ok_lbl.setWordWrap(True)
            ok_lbl.setStyleSheet(
                f"color: {t.badge_ok_fg}; background-color: {t.badge_ok_bg};"
                f" border: 1px solid {t.badge_ok_border}; border-radius: 7px;"
                f" padding: 8px 10px; font-size: 12px;"
            )
            self._warnings_list_lay.addWidget(ok_lbl)
            self._warnings_hint_lbl.setVisible(False)
            return

        self._warnings_hint_lbl.setVisible(True)
        for text in cleaned:
            pno = extract_warning_page_number(text)
            card = _WarningRowCard(
                text,
                page_num=pno,
                theme=t,
                parent=self._warnings_card,
            )
            if pno is not None:
                card.clicked.connect(lambda p=pno: self._jump_from_warning(p))
            self._warnings_list_lay.addWidget(card)
            self._warning_buttons.append(card)

    def _jump_from_warning(self, page_num: int) -> None:
        self.set_subtab("pages")
        self.jump_to_page(page_num)

    # ------------------------------------------------------------------
    # Button Slots & Theme Updates
    # ------------------------------------------------------------------

    def _on_unlock_clicked(self) -> None:
        if self._item is not None:
            self.unlock_requested.emit(self._item.item_id)

    def _on_force_ocr_clicked(self) -> None:
        if self._item is not None:
            self.force_ocr_requested.emit(self._item.item_id)

    def _on_open_output_clicked(self) -> None:
        if self._item is None:
            return
        path = (self._item.report.output_path if self._item.report else "") or self._item.output_path
        if path:
            self.open_output_requested.emit(path)

    def _on_reveal_output_clicked(self) -> None:
        if self._item is None:
            return
        path = (self._item.report.output_path if self._item.report else "") or self._item.output_path
        if path:
            self.reveal_output_requested.emit(path)

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        t = self._tokens
        self._subtab_seg.apply_theme(t)
        self._empty_preview.apply_theme(t)
        self._locked_preview.apply_theme(t)
        self._invalid_preview.apply_theme(t)
        self._empty_report.apply_theme(t)
        self._sel_count_badge.apply_theme(t)
        self._rep_status_badge.apply_theme(t)
        self._thumb_list.apply_theme(t)

        for btn in (
            self._btn_prev_page,
            self._btn_next_page,
            self._btn_zoom_out,
            self._btn_zoom_in,
            self._btn_fit_width,
        ):
            btn.apply_theme(t)

        for tile in self._metric_tiles:
            tile.apply_theme(t)

        self._page_num_edit.setStyleSheet(
            f"QLineEdit#PreviewPageInput {{"
            f" background-color: {t.bg_input};"
            f" color: {t.text_primary};"
            f" border: 1px solid {t.border};"
            f" border-radius: 6px;"
            f" padding: 0px 4px;"
            f" min-height: 0px;"
            f" max-height: 26px;"
            f"}}"
            f"QLineEdit#PreviewPageInput:focus {{"
            f" border: 1px solid {t.accent};"
            f"}}"
        )
        self._canvas_label.setStyleSheet(
            f"QLabel#PdfCanvasLabel {{"
            f" background-color: {'#FFFFFF' if not t.is_dark else t.bg_elevated};"
            f" border: 1px solid {t.border};"
            f" border-radius: 4px;"
            f" color: {t.text_muted};"
            f"}}"
        )
        self._btn_force_ocr.setIcon(get_icon("scan", 15, t.accent, theme=t))
        self._btn_rep_open.setIcon(get_icon("external-link", 13, t.cta_fg, theme=t))
        self._btn_rep_reveal.setIcon(get_icon("folder-open", 13, t.text_primary, theme=t))
        self._btn_copy_report.setIcon(get_icon("copy", 13, t.text_primary, theme=t))
        self._btn_apply_preset.setIcon(get_icon("sparkles", 13, "#FFFFFF", theme=t))
        self._btn_enable_body_only.setIcon(get_icon("sparkles", 13, "#FFFFFF", theme=t))
        self._book_rec_icon.setPixmap(
            render_icon_pixmap("info", 15, t.badge_info_fg, stroke_width=1.75)
        )
        self._book_rec_lbl.setStyleSheet(
            f"color: {t.badge_info_fg}; font-size: 12px; font-weight: 500;"
        )
        _repolish(self._book_recommend_card)

        if self._item is not None and (self._item.report is not None or self._item.preflight is not None):
            self._refresh_report_view()

    def shutdown(self) -> None:
        self._resize_debounce_timer.stop()
        if self._owns_service and self._preview_service is not None:
            self._preview_service.shutdown(timeout=2.0)


__all__ = [
    "PageThumbDelegate",
    "PageThumbListModel",
    "PageThumbListView",
    "PreviewPanel",
    "THUMB_ROW_HEIGHT",
    "THUMB_STRIP_WIDTH",
    "extract_warning_page_number",
]
