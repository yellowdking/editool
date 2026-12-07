"""Thumbnail strip model, delegate, and list view for multi-page selection."""

from __future__ import annotations

import re

from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QPoint,
    QPointF,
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
    QNativeGestureEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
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

from inkflow_pdf.ui.contracts import PreviewKind, QueueItemState, ThemeMode, ThemeTokens

from inkflow_pdf.ui.icons import get_icon, paint_icon, render_icon_pixmap

from inkflow_pdf.ui.theme import (
    get_mono_font,
    get_theme_manager,
    get_ui_font,
    resolve_theme_tokens,
    ui_pt,
)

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
        self._mono_font = get_mono_font(ui_pt(8.0), QFont.Weight.DemiBold)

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
            dpr = max(1.0, float(painter.device().devicePixelRatioF()) if painter.device() is not None else 1.0)
            phys_size = QSize(
                max(1, int(round(inner.width() * dpr))),
                max(1, int(round(inner.height() * dpr))),
            )
            scaled = pm.scaled(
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
            clip.addRoundedRect(QRectF(inner), 3.0, 3.0)
            painter.save()
            painter.setClipPath(clip)
            painter.drawPixmap(QRect(tx, ty, logical_w, logical_h), scaled)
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
