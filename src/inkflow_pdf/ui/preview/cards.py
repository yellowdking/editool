"""Preflight warning row cards, metric tiles, and zone toggle pill."""

from __future__ import annotations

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

from .thumbs import (
    _repolish,
)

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
        self._val_lbl.setProperty("metricVal", True)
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
        if obj_name == "ReportSkippedNonBodyTile":
            self.setStyleSheet(
                f"QFrame#{obj_name} {{"
                f" background-color: {tokens.bg_elevated};"
                f" border: 1px solid {tokens.border};"
                f" border-radius: 8px;"
                f"}}"
            )
        else:
            if self.styleSheet():
                self.setStyleSheet("")
            _repolish(self)
        _repolish(self._val_lbl)


# ---------------------------------------------------------------------------
# Pure-QPainter Zone Selection Toggle & Canvas
# ---------------------------------------------------------------------------

_ZONE_GAP: float = 0.004
_ZONE_MIN_W: float = 0.05
_ZONE_MIN_H: float = 0.015
_ZONE_SNAP_EPS: float = 0.008
_HANDLE_RADIUS: float = 3.5
_HANDLE_HIT_PAD: float = 7.0
_EDGE_HIT_PAD: float = 5.0

_HANDLE_CURSORS: dict[str, Qt.CursorShape] = {
    "tl": Qt.CursorShape.SizeFDiagCursor,
    "br": Qt.CursorShape.SizeFDiagCursor,
    "tr": Qt.CursorShape.SizeBDiagCursor,
    "bl": Qt.CursorShape.SizeBDiagCursor,
    "t": Qt.CursorShape.SizeVerCursor,
    "b": Qt.CursorShape.SizeVerCursor,
    "l": Qt.CursorShape.SizeHorCursor,
    "r": Qt.CursorShape.SizeHorCursor,
    "move": Qt.CursorShape.SizeAllCursor,
}


def _clamp(val: float, lo: float, hi: float) -> float:
    if hi < lo:
        return lo
    return max(lo, min(hi, val))


class _ZoneTogglePill(QPushButton):
    """Checkable compact pill button painting a tiny accent dot when zones are active."""

    def __init__(self, text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self._has_zones = False
        self._dot_color = QColor("#4F46E5")

    def set_has_zones(self, active: bool) -> None:
        flag = bool(active)
        if flag != self._has_zones:
            self._has_zones = flag
            self.update()

    def set_dot_color(self, color: QColor | str) -> None:
        col = QColor(color)
        if col != self._dot_color:
            self._dot_color = col
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self._has_zones and not self.isChecked():
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(self._dot_color))
            painter.drawEllipse(QPointF(self.width() - 5.5, 5.5), 2.8, 2.8)
            painter.end()
