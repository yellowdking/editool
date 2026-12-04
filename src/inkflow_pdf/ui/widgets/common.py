"""Reusable high-craft UI building blocks for InkFlow PDF (墨转 PDF).

All widgets are high-DPI safe, monochrome-first, zero-emoji, and support live
Light/Dark theme updates via ``apply_theme(tokens_or_theme)``:
- ``StatusBadge``: Semantic pill badge (ok / warn / err / info / neutral)
- ``SegmentedControl``: Modern pill segmented selector with Signal(str)
- ``CollapsibleSection``: Collapsible group card with chevron toggle
- ``CardFrame``: Clean rounded surface card container
- ``IconButton``: Crisp ``@2x`` pure-QPainter vector icon button
- ``EmptyStateWidget``: Centered empty state with circular icon well & actions
- ``BannerWidget``: Inline semantic alert / guidance banner
- ``ToastNotification``: Non-blocking floating toast overlay
- ``PageHeaderBar``: Sleek 48px flat page header bar
- ``Divider``: 1px hairline horizontal/vertical separator
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QGuiApplication,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_icon, render_icon_pixmap
from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens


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


def _normalize_tone(tone: str) -> str:
    raw = str(tone or "neutral").strip().lower()
    mapping = {
        "ok": "ok",
        "success": "ok",
        "ready": "ok",
        "done": "ok",
        "warn": "warn",
        "warning": "warn",
        "partial": "warn",
        "err": "err",
        "error": "err",
        "danger": "err",
        "failed": "err",
        "info": "info",
        "accent": "info",
        "converting": "info",
        "neutral": "neutral",
        "muted": "neutral",
    }
    return mapping.get(raw, "neutral")


def _tone_fg(tokens: ThemeTokens, tone: str) -> str:
    t = _normalize_tone(tone)
    if t == "ok":
        return tokens.badge_ok_fg
    if t == "warn":
        return tokens.badge_warn_fg
    if t == "err":
        return tokens.badge_err_fg
    if t == "info":
        return tokens.badge_info_fg
    return tokens.text_secondary


def _button_icon_color(variant: str, tokens: ThemeTokens) -> str:
    v = (variant or "").strip().lower()
    if v == "primary":
        return tokens.cta_fg
    if v in ("accent", "danger"):
        return "#FFFFFF"
    if v == "danger-outline":
        return tokens.badge_err_fg
    return tokens.icon_default


# ---------------------------------------------------------------------------
# Divider
# ---------------------------------------------------------------------------


class Divider(QFrame):
    """Minimal 1px hairline separator (horizontal or vertical)."""

    def __init__(
        self,
        orientation: Qt.Orientation = Qt.Orientation.Horizontal,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        if orientation == Qt.Orientation.Vertical:
            self.setProperty("divider", "vertical")
            self.setFixedWidth(1)
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        else:
            self.setProperty("divider", "horizontal")
            self.setFixedHeight(1)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)


# ---------------------------------------------------------------------------
# StatusBadge
# ---------------------------------------------------------------------------


class StatusBadge(QLabel):
    """Semantic capsule pill badge supporting ok / warn / err / info / neutral tones."""

    clicked = Signal()

    def __init__(
        self,
        text: str = "",
        tone: str = "neutral",
        parent: Optional[QWidget] = None,
        *,
        clickable: bool = False,
    ) -> None:
        super().__init__(text, parent)
        self._tone = _normalize_tone(tone)
        self._clickable = bool(clickable)
        self.setProperty("statusBadge", True)
        self.setProperty("tone", self._tone)
        self.setProperty("clickable", self._clickable)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.setCursor(
            Qt.CursorShape.PointingHandCursor
            if self._clickable
            else Qt.CursorShape.ArrowCursor
        )

    @property
    def tone(self) -> str:
        return self._tone

    def is_clickable(self) -> bool:
        return self._clickable

    def set_clickable(self, clickable: bool) -> None:
        flag = bool(clickable)
        if flag != self._clickable:
            self._clickable = flag
            self.setProperty("clickable", flag)
            self.setCursor(
                Qt.CursorShape.PointingHandCursor
                if flag
                else Qt.CursorShape.ArrowCursor
            )
            _repolish(self)

    def set_tone(self, tone: str) -> None:
        norm = _normalize_tone(tone)
        if norm != self._tone:
            self._tone = norm
            self.setProperty("tone", norm)
            _repolish(self)

    def set_badge(self, text: str, tone: Optional[str] = None) -> None:
        self.setText(text)
        if tone is not None:
            self.set_tone(tone)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if (
            self._clickable
            and self.isEnabled()
            and event.button() == Qt.MouseButton.LeftButton
            and self.rect().contains(event.position().toPoint())
        ):
            self.clicked.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        _ = _current_tokens(theme)
        _repolish(self)


# ---------------------------------------------------------------------------
# IconButton
# ---------------------------------------------------------------------------


class IconButton(QToolButton):
    """Minimal pure-vector ``@2x`` icon button with live theme re-tinting."""

    def __init__(
        self,
        icon_name: str,
        *,
        tooltip: str = "",
        icon_size: int = 16,
        button_size: int = 30,
        variant: str = "ghost",
        color: Optional[str] = None,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._icon_size = max(10, int(icon_size))
        self._variant = variant
        self._explicit_color = color
        self._tokens = _current_tokens(theme)

        self.setProperty("iconButton", True)
        if variant:
            self.setProperty("variant", variant)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAutoRaise(False)
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        if button_size > 0:
            self.setFixedSize(int(button_size), int(button_size))
        self.setIconSize(QSize(self._icon_size, self._icon_size))
        if tooltip:
            self.setToolTip(tooltip)

        self._refresh_icon()

    @property
    def icon_name(self) -> str:
        return self._icon_name

    def set_icon_name(self, icon_name: str, color: Optional[str] = None) -> None:
        self._icon_name = icon_name
        if color is not None:
            self._explicit_color = color
        self._refresh_icon()

    def _refresh_icon(self) -> None:
        col = self._explicit_color or _button_icon_color(self._variant, self._tokens)
        active_col = (
            self._explicit_color
            if self._explicit_color is not None
            else (
                self._tokens.icon_hover
                if self._variant in ("ghost", "outline", "")
                else col
            )
        )
        self.setIcon(
            get_icon(
                self._icon_name,
                size=self._icon_size,
                color=col,
                active_color=active_col,
                theme=self._tokens,
            )
        )

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._refresh_icon()
        _repolish(self)


# ---------------------------------------------------------------------------
# CardFrame
# ---------------------------------------------------------------------------


class CardFrame(QFrame):
    """Clean rounded card container with optional header title & subtitle."""

    def __init__(
        self,
        title: str = "",
        subtitle: str = "",
        *,
        elevated: bool = False,
        interactive: bool = False,
        margins: tuple[int, int, int, int] = (14, 12, 14, 12),
        spacing: int = 8,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("card", True)
        if elevated:
            self.setProperty("elevated", True)
        if interactive:
            self.setProperty("interactive", True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._root_layout = QVBoxLayout(self)
        self._root_layout.setContentsMargins(*margins)
        self._root_layout.setSpacing(spacing)

        self._title_label: Optional[QLabel] = None
        self._subtitle_label: Optional[QLabel] = None
        if title or subtitle:
            header_col = QVBoxLayout()
            header_col.setContentsMargins(0, 0, 0, 2)
            header_col.setSpacing(2)
            if title:
                self._title_label = QLabel(title, self)
                self._title_label.setProperty("role", "section")
                header_col.addWidget(self._title_label)
            if subtitle:
                self._subtitle_label = QLabel(subtitle, self)
                self._subtitle_label.setProperty("role", "subtitle")
                self._subtitle_label.setWordWrap(True)
                header_col.addWidget(self._subtitle_label)
            self._root_layout.addLayout(header_col)

        self._body_layout = QVBoxLayout()
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(spacing)
        self._root_layout.addLayout(self._body_layout)

    @property
    def body_layout(self) -> QVBoxLayout:
        return self._body_layout

    @property
    def title_label(self) -> Optional[QLabel]:
        return self._title_label

    def set_title(self, title: str) -> None:
        if self._title_label is not None:
            self._title_label.setText(title)

    def add_widget(self, widget: QWidget, stretch: int = 0) -> None:
        self._body_layout.addWidget(widget, stretch)

    def add_layout(self, layout: Any, stretch: int = 0) -> None:
        self._body_layout.addLayout(layout, stretch)


# ---------------------------------------------------------------------------
# SegmentedControl
# ---------------------------------------------------------------------------


class SegmentedControl(QFrame):
    """Modern pill-track segmented selector emitting ``current_changed(str)``."""

    current_changed = Signal(str)

    def __init__(
        self,
        options: Sequence[tuple[str, str] | tuple[str, str, str]] = (),
        *,
        current: Optional[str] = None,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("segmented", True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._tokens = _current_tokens(theme)

        self._layout = QHBoxLayout(self)
        self._layout.setContentsMargins(2, 2, 2, 2)
        self._layout.setSpacing(2)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}
        self._icon_names: dict[str, Optional[str]] = {}
        self._order: list[str] = []

        self._pill_rect = QRectF()
        platform = QGuiApplication.platformName().lower() if QGuiApplication.instance() is not None else ""
        self._anim_enabled: bool = platform != "offscreen"
        self._pill_anim = QVariantAnimation(self)
        self._pill_anim.setDuration(180)
        self._pill_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._pill_anim.valueChanged.connect(self._on_pill_anim_value)
        self._pill_anim.finished.connect(self._on_pill_anim_finished)

        for opt in options:
            if len(opt) >= 3:
                self.add_option(opt[0], opt[1], icon_name=opt[2])
            else:
                self.add_option(opt[0], opt[1])

        if current is not None and current in self._buttons:
            self.set_current_key(current, emit=False)
        elif self._order:
            self.set_current_key(self._order[0], emit=False)

        self._group.buttonClicked.connect(self._on_button_clicked)

    def set_animation_enabled(self, enabled: bool) -> None:
        self._anim_enabled = bool(enabled)
        if not self._anim_enabled and self._pill_anim.state() == QAbstractAnimation.State.Running:
            self._pill_anim.stop()
            self._pill_rect = self._checked_button_rect()
            self.update()

    def finish_pill_animation_immediately(self) -> None:
        """Stop any active pill animation and snap immediately to the checked button."""
        if self._pill_anim.state() == QAbstractAnimation.State.Running:
            self._pill_anim.stop()
        if self._layout is not None:
            self._layout.activate()
        self._pill_rect = self._checked_button_rect()
        self.update()

    def pill_rect(self) -> QRectF:
        return QRectF(self._pill_rect)

    def _checked_button_rect(self) -> QRectF:
        for key in self._order:
            btn = self._buttons[key]
            if btn.isChecked():
                g = btn.geometry()
                if g.isValid() and g.width() > 0 and g.height() > 0:
                    return QRectF(g)
                return QRectF()
        return QRectF()

    def _on_pill_anim_value(self, value: object) -> None:
        if isinstance(value, QRectF):
            self._pill_rect = value
            self.update()

    def _on_pill_anim_finished(self) -> None:
        target = self._checked_button_rect()
        if not target.isEmpty():
            self._pill_rect = target
            self.update()

    def _sync_or_animate_pill(self, *, animate: bool) -> None:
        if self._layout is not None:
            self._layout.activate()
        target = self._checked_button_rect()
        if target.isEmpty():
            self._pill_rect = QRectF()
            self.update()
            return
        if not animate or not self._anim_enabled or not self.isVisible() or self._pill_rect.isEmpty():
            if self._pill_anim.state() == QAbstractAnimation.State.Running:
                self._pill_anim.stop()
            self._pill_rect = target
            self.update()
            return
        if self._pill_rect == target and self._pill_anim.state() != QAbstractAnimation.State.Running:
            return
        start = QRectF(self._pill_rect)
        if self._pill_anim.state() == QAbstractAnimation.State.Running:
            self._pill_anim.stop()
        self._pill_anim.setStartValue(start)
        self._pill_anim.setEndValue(target)
        self._pill_anim.start()

    def add_option(
        self,
        key: str,
        label: str,
        *,
        icon_name: Optional[str] = None,
        tooltip: str = "",
    ) -> QPushButton:
        btn = QPushButton(label, self)
        btn.setProperty("segment", True)
        btn.setCheckable(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        if tooltip:
            btn.setToolTip(tooltip)
        if icon_name:
            btn.setIcon(get_icon(icon_name, 14, theme=self._tokens))
            btn.setIconSize(QSize(14, 14))

        self._group.addButton(btn)
        self._layout.addWidget(btn, 1)
        self._buttons[key] = btn
        self._icon_names[key] = icon_name
        self._order.append(key)

        if len(self._order) == 1:
            btn.setChecked(True)
            self._sync_or_animate_pill(animate=False)
        return btn

    def _on_button_clicked(self, clicked_btn: QPushButton) -> None:
        self._sync_or_animate_pill(animate=True)
        for key, btn in self._buttons.items():
            if btn is clicked_btn:
                self.current_changed.emit(key)
                break

    def current_key(self) -> str:
        for key in self._order:
            if self._buttons[key].isChecked():
                return key
        return self._order[0] if self._order else ""

    def set_current_key(self, key: str, *, emit: bool = False) -> bool:
        btn = self._buttons.get(key)
        if btn is None:
            return False
        changed = not btn.isChecked()
        btn.setChecked(True)
        self._sync_or_animate_pill(animate=changed)
        if emit and changed:
            self.current_changed.emit(key)
        return True

    def keys(self) -> list[str]:
        return list(self._order)

    def button(self, key: str) -> Optional[QPushButton]:
        return self._buttons.get(key)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._pill_anim.state() != QAbstractAnimation.State.Running:
            self._pill_rect = self._checked_button_rect()
            self.update()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._pill_anim.state() != QAbstractAnimation.State.Running:
            if self._layout is not None:
                self._layout.activate()
            self._pill_rect = self._checked_button_rect()
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self._pill_rect.isEmpty() or self._pill_rect.width() <= 2.0 or self._pill_rect.height() <= 2.0:
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(QPen(QColor(self._tokens.border), 1.0))
            painter.setBrush(QColor(self._tokens.bg_surface))
            painter.drawRoundedRect(self._pill_rect.adjusted(0.5, 0.5, -0.5, -0.5), 6.0, 6.0)
        finally:
            painter.end()

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        for key, icon_name in self._icon_names.items():
            if icon_name:
                self._buttons[key].setIcon(get_icon(icon_name, 14, theme=self._tokens))
        _repolish(self)
        self.update()


# ---------------------------------------------------------------------------
# CollapsibleSection
# ---------------------------------------------------------------------------


class CollapsibleSection(QFrame):
    """Collapsible rounded section card with crisp chevron disclosure button."""

    toggled = Signal(bool)

    def __init__(
        self,
        title: str,
        *,
        expanded: bool = False,
        summary: str = "",
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setProperty("collapsible", True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._tokens = _current_tokens(theme)
        self._expanded = bool(expanded)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._header_btn = QPushButton(self)
        self._header_btn.setProperty("collapsibleHeader", True)
        self._header_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._header_btn.setCheckable(True)
        self._header_btn.setChecked(self._expanded)
        self._header_btn.clicked.connect(self._on_header_clicked)

        header_lay = QHBoxLayout(self._header_btn)
        header_lay.setContentsMargins(12, 8, 12, 8)
        header_lay.setSpacing(8)

        self._chevron_lbl = QLabel(self._header_btn)
        self._chevron_lbl.setFixedSize(16, 16)
        self._chevron_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._chevron_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        header_lay.addWidget(self._chevron_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._title_lbl = QLabel(title, self._header_btn)
        self._title_lbl.setProperty("role", "section")
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        header_lay.addWidget(self._title_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._summary_lbl = QLabel(summary, self._header_btn)
        self._summary_lbl.setProperty("role", "muted")
        self._summary_lbl.setVisible(bool(summary))
        self._summary_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        header_lay.addWidget(self._summary_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._header_btn.setMinimumHeight(38)
        outer.addWidget(self._header_btn)

        self._divider = Divider(Qt.Orientation.Horizontal, self)
        self._divider.setVisible(self._expanded)
        outer.addWidget(self._divider)

        self._body = QWidget(self)
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(12, 10, 12, 12)
        self._body_layout.setSpacing(8)
        self._body.setVisible(self._expanded)
        outer.addWidget(self._body)

        self._refresh_chevron()

    @property
    def content_layout(self) -> QVBoxLayout:
        return self._body_layout

    @property
    def content_widget(self) -> QWidget:
        return self._body

    def is_expanded(self) -> bool:
        return self._expanded

    def set_title(self, title: str) -> None:
        self._title_lbl.setText(title)

    def set_summary(self, summary: str) -> None:
        self._summary_lbl.setText(summary)
        self._summary_lbl.setVisible(bool(summary))

    def set_expanded(self, expanded: bool, *, emit: bool = False) -> None:
        flag = bool(expanded)
        changed = flag != self._expanded
        self._expanded = flag
        self._header_btn.setChecked(flag)
        self._divider.setVisible(flag)
        self._body.setVisible(flag)
        self._refresh_chevron()
        if emit and changed:
            self.toggled.emit(flag)

    def _on_header_clicked(self, *_args: object) -> None:
        self.set_expanded(not self._expanded, emit=True)

    def _refresh_chevron(self) -> None:
        icon_name = "chevron-down" if self._expanded else "chevron-right"
        self._chevron_lbl.setPixmap(
            render_icon_pixmap(icon_name, 14, self._tokens.icon_default, stroke_width=1.6)
        )

    def add_widget(self, widget: QWidget, stretch: int = 0) -> None:
        self._body_layout.addWidget(widget, stretch)

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._refresh_chevron()
        _repolish(self)


# ---------------------------------------------------------------------------
# EmptyStateWidget
# ---------------------------------------------------------------------------


class EmptyStateWidget(QWidget):
    """Centered empty-state placeholder with circular vector icon well & CTAs."""

    def __init__(
        self,
        icon_name: str = "file-pdf",
        title: str = "暂无内容",
        subtitle: str = "",
        *,
        icon_tone: str = "neutral",
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._icon_tone = icon_tone
        self._tokens = _current_tokens(theme)
        self._action_meta: list[tuple[QPushButton, Optional[str], str]] = []
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(28, 28, 28, 28)
        outer.addStretch(1)

        inner = QVBoxLayout()
        inner.setContentsMargins(0, 0, 0, 0)
        inner.setSpacing(8)
        inner.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._icon_well = QFrame(self)
        self._icon_well.setObjectName("EmptyStateIconWell")
        self._icon_well.setFixedSize(48, 48)
        well_lay = QVBoxLayout(self._icon_well)
        well_lay.setContentsMargins(0, 0, 0, 0)
        well_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._icon_label = QLabel(self._icon_well)
        self._icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        well_lay.addWidget(self._icon_label)
        inner.addWidget(self._icon_well, 0, Qt.AlignmentFlag.AlignHCenter)
        inner.addSpacing(4)

        self._title_label = QLabel(title, self)
        self._title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._title_label.setProperty("role", "page-title")
        self._title_label.setWordWrap(True)
        self._title_label.setMaximumWidth(420)
        inner.addWidget(self._title_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self._subtitle_label = QLabel(subtitle, self)
        self._subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._subtitle_label.setProperty("role", "subtitle")
        self._subtitle_label.setWordWrap(True)
        self._subtitle_label.setMaximumWidth(420)
        self._subtitle_label.setVisible(bool(subtitle))
        inner.addWidget(self._subtitle_label, 0, Qt.AlignmentFlag.AlignHCenter)

        self._button_container = QWidget(self)
        self._button_row = QHBoxLayout(self._button_container)
        self._button_row.setContentsMargins(0, 8, 0, 0)
        self._button_row.setSpacing(10)
        self._button_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._button_container.setVisible(False)
        inner.addWidget(self._button_container, 0, Qt.AlignmentFlag.AlignHCenter)

        outer.addLayout(inner)
        outer.addStretch(1)
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        tone = _normalize_tone(self._icon_tone)
        col = self._tokens.icon_default if tone == "neutral" else _tone_fg(self._tokens, tone)
        self._icon_label.setPixmap(render_icon_pixmap(self._icon_name, 22, col, stroke_width=1.65))
        for btn, icon_name, variant in self._action_meta:
            if icon_name:
                btn.setIcon(
                    get_icon(icon_name, 15, _button_icon_color(variant, self._tokens), theme=self._tokens)
                )

    def set_content(
        self,
        *,
        title: Optional[str] = None,
        subtitle: Optional[str] = None,
        icon_name: Optional[str] = None,
        icon_tone: Optional[str] = None,
    ) -> None:
        if title is not None:
            self._title_label.setText(title)
        if subtitle is not None:
            self._subtitle_label.setText(subtitle)
            self._subtitle_label.setVisible(bool(subtitle))
        if icon_name is not None:
            self._icon_name = icon_name
        if icon_tone is not None:
            self._icon_tone = icon_tone
        self._refresh_icons()

    def add_action(
        self,
        text_or_button: str | QPushButton,
        callback: Optional[Callable[[], Any]] = None,
        *,
        variant: str = "primary",
        icon_name: Optional[str] = None,
    ) -> QPushButton:
        if isinstance(text_or_button, QPushButton):
            btn = text_or_button
            eff_variant = str(btn.property("variant") or "")
        else:
            btn = QPushButton(text_or_button, self._button_container)
            eff_variant = variant
            if variant:
                btn.setProperty("variant", variant)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)

        if callback is not None:
            btn.clicked.connect(lambda _checked=False, cb=callback: cb())
        if icon_name:
            btn.setIcon(
                get_icon(icon_name, 15, _button_icon_color(eff_variant, self._tokens), theme=self._tokens)
            )
            btn.setIconSize(QSize(15, 15))

        self._button_row.addWidget(btn)
        self._button_container.setVisible(True)
        self._action_meta.append((btn, icon_name, eff_variant))
        return btn

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._refresh_icons()
        _repolish(self)


# ---------------------------------------------------------------------------
# BannerWidget & ToastNotification
# ---------------------------------------------------------------------------


class BannerWidget(QFrame):
    """Inline semantic alert/guidance banner with optional action & dismiss button."""

    dismissed = Signal()
    action_clicked = Signal()

    _TONE_ICONS: dict[str, str] = {
        "info": "info",
        "ok": "check-circle",
        "warn": "alert-triangle",
        "err": "x-circle",
        "neutral": "info",
    }

    def __init__(
        self,
        message: str = "",
        *,
        tone: str = "info",
        action_text: str = "",
        dismissible: bool = False,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tone = _normalize_tone(tone)
        self._tokens = _current_tokens(theme)
        self.setProperty("banner", True)
        self.setProperty("tone", self._tone)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 8, 10, 8)
        row.setSpacing(10)

        self._icon_label = QLabel(self)
        self._icon_label.setFixedSize(16, 16)
        self._icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self._icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._message_label = QLabel(message, self)
        self._message_label.setWordWrap(True)
        row.addWidget(self._message_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self._action_btn = QPushButton(action_text, self)
        self._action_btn.setProperty("variant", "outline")
        self._action_btn.setProperty("size", "sm")
        self._action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._action_btn.setVisible(bool(action_text))
        self._action_btn.clicked.connect(self.action_clicked.emit)
        row.addWidget(self._action_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._close_btn = IconButton(
            "x",
            tooltip="关闭提示",
            icon_size=13,
            button_size=24,
            variant="ghost",
            theme=self._tokens,
            parent=self,
        )
        self._close_btn.setVisible(bool(dismissible))
        self._close_btn.clicked.connect(self._on_dismiss)
        row.addWidget(self._close_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._refresh_visuals()

    def _on_dismiss(self, *_args: object) -> None:
        self.hide()
        self.dismissed.emit()

    def _refresh_visuals(self) -> None:
        fg = _tone_fg(self._tokens, self._tone)
        icon_name = self._TONE_ICONS.get(self._tone, "info")
        self._icon_label.setPixmap(render_icon_pixmap(icon_name, 16, fg, stroke_width=1.65))
        self._message_label.setStyleSheet(f"color: {fg};")
        self._close_btn.apply_theme(self._tokens)

    def set_banner(
        self,
        message: str,
        tone: Optional[str] = None,
        *,
        action_text: Optional[str] = None,
    ) -> None:
        self._message_label.setText(message)
        if tone is not None:
            self._tone = _normalize_tone(tone)
            self.setProperty("tone", self._tone)
        if action_text is not None:
            self._action_btn.setText(action_text)
            self._action_btn.setVisible(bool(action_text))
        self._refresh_visuals()
        _repolish(self)
        self.show()

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._refresh_visuals()
        _repolish(self)


class ToastNotification(QFrame):
    """Non-blocking click-through floating toast anchored to parent bottom-right."""

    _TONE_ICONS: dict[str, str] = {
        "info": "info",
        "ok": "check-circle",
        "warn": "alert-triangle",
        "err": "x-circle",
        "neutral": "info",
    }

    def __init__(
        self,
        parent: QWidget,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("ToastBanner")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._tokens = _current_tokens(theme)
        self._tone = "info"
        self.setMaximumWidth(460)
        self.hide()

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 16, 10)
        layout.setSpacing(10)

        self._icon_label = QLabel(self)
        self._icon_label.setFixedSize(18, 18)
        self._icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._icon_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self._icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._label = QLabel("", self)
        self._label.setWordWrap(True)
        self._label.setMaximumWidth(400)
        self._label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(self._label, 1, Qt.AlignmentFlag.AlignVCenter)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(20)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 46))
        self.setGraphicsEffect(shadow)

        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)

        self._apply_visuals()

    def _tone_border(self) -> str:
        t = self._tokens
        if self._tone == "ok":
            return t.badge_ok_border
        if self._tone == "warn":
            return t.badge_warn_border
        if self._tone == "err":
            return t.badge_err_border
        if self._tone == "info":
            return t.badge_info_border
        return t.border_strong

    def _apply_visuals(self) -> None:
        t = self._tokens
        accent = _tone_fg(t, self._tone)
        border = self._tone_border()
        self.setStyleSheet(
            f"QFrame#ToastBanner {{"
            f" background-color: {t.bg_surface};"
            f" border: 1px solid {border};"
            f" border-radius: 9px;"
            f"}}"
        )
        self._label.setStyleSheet(f"color: {t.text_primary}; font-weight: 500;")
        icon_name = self._TONE_ICONS.get(self._tone, "info")
        self._icon_label.setPixmap(render_icon_pixmap(icon_name, 17, accent, stroke_width=1.7))

    def show_message(
        self,
        message: str,
        *,
        tone: str = "info",
        duration_ms: int = 3200,
    ) -> None:
        self._tone = _normalize_tone(tone)
        self._label.setText(message)
        self._apply_visuals()
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        self._timer.stop()
        if duration_ms > 0:
            self._timer.start(int(duration_ms))

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None:
            return
        margin = 18
        x = max(margin, parent.width() - self.width() - margin)
        y = max(margin, parent.height() - self.height() - margin)
        self.move(x, y)

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._apply_visuals()


# ---------------------------------------------------------------------------
# PageHeaderBar
# ---------------------------------------------------------------------------


class PageHeaderBar(QFrame):
    """Sleek 48px flat view header with 1px bottom hairline, title, meta, and actions."""

    def __init__(
        self,
        title: str,
        subtitle: str = "",
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("PageHeaderBar")
        self.setFixedHeight(48)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(20, 0, 20, 0)
        layout.setSpacing(10)

        self._title_label = QLabel(title, self)
        self._title_label.setProperty("role", "page-title")
        layout.addWidget(self._title_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._subtitle_label = QLabel(subtitle, self)
        self._subtitle_label.setProperty("role", "muted")
        self._subtitle_label.setVisible(bool(subtitle))
        layout.addWidget(self._subtitle_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._meta_layout = QHBoxLayout()
        self._meta_layout.setContentsMargins(0, 0, 0, 0)
        self._meta_layout.setSpacing(8)
        layout.addLayout(self._meta_layout)

        layout.addStretch(1)

        self._actions_layout = QHBoxLayout()
        self._actions_layout.setContentsMargins(0, 0, 0, 0)
        self._actions_layout.setSpacing(8)
        layout.addLayout(self._actions_layout)

    def set_title(self, title: str) -> None:
        self._title_label.setText(title)

    def set_subtitle(self, subtitle: str) -> None:
        self._subtitle_label.setText(subtitle)
        self._subtitle_label.setVisible(bool(subtitle))

    def add_meta_widget(self, widget: QWidget) -> None:
        self._meta_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)

    def add_action_widget(self, widget: QWidget) -> None:
        self._actions_layout.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)


__all__ = [
    "BannerWidget",
    "CardFrame",
    "CollapsibleSection",
    "Divider",
    "EmptyStateWidget",
    "IconButton",
    "PageHeaderBar",
    "SegmentedControl",
    "StatusBadge",
    "ToastNotification",
]
