"""Windows 11/10 DWM native titlebar synchronization & minimal ``AppProxyStyle``.

Provides:
1. Safe Windows 11/10 DWM dark/light titlebar & rounded-corner styling
   (``DWMWA_USE_IMMERSIVE_DARK_MODE``, ``DWMWA_WINDOW_CORNER_PREFERENCE``,
   ``DWMWA_CAPTION_COLOR``, ``DWMWA_TEXT_COLOR``, ``DWMWA_BORDER_COLOR``).
   Strictly guarded so non-Win11, non-Windows, and ``offscreen`` headless runs
   degrade cleanly with zero errors.
2. ``AppProxyStyle(QProxyStyle)`` layered on ``Fusion``:
   - Suppresses dotted ``PE_FrameFocusRect`` and Fusion disabled-text etching
   - Paints crisp antialiased checkboxes, radio buttons, menu checkmarks,
     header/combo/spin/branch chevrons aligned with active ``ThemeTokens``.
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import sys
from typing import Optional

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QMainWindow,
    QProxyStyle,
    QStyle,
    QStyleFactory,
    QStyleOption,
    QStyleOptionHeader,
    QWidget,
)

from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import paint_icon
from inkflow_pdf.ui.theme import build_stylesheet, get_theme_manager, resolve_theme_tokens

# Windows DWM attributes (Win10 1809+ & Win11 22000+)
DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1: int = 19
DWMWA_USE_IMMERSIVE_DARK_MODE: int = 20
DWMWA_WINDOW_CORNER_PREFERENCE: int = 33
DWMWA_BORDER_COLOR: int = 34
DWMWA_CAPTION_COLOR: int = 35
DWMWA_TEXT_COLOR: int = 36

DWMWCP_ROUND: int = 2

SWP_NOSIZE: int = 0x0001
SWP_NOMOVE: int = 0x0002
SWP_NOZORDER: int = 0x0004
SWP_NOACTIVATE: int = 0x0010
SWP_FRAMECHANGED: int = 0x0020

_STYLER_ATTR = "_inkflow_win32_styler"
_PROXY_STYLE_ATTR = "_inkflow_proxy_style"
_COMBO_OVERLAY_ATTR = "_inkflow_combo_arrow_overlay"
_DWMAPI_CACHE: Optional[object] = None
_USER32_CACHE: Optional[object] = None
_LAST_APPLIED_DWM_THEME: dict[int, str] = {}
_LAST_APPLIED_DWM_STATE: dict[int, tuple[int, int, int, int]] = {}


# ---------------------------------------------------------------------------
# Win11/10 DWM Chrome Helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DwmFrameState:
    caption: str
    border: str
    text: str
    is_dark: bool

    @classmethod
    def from_tokens(cls, tokens: ThemeTokens | ThemeMode | str) -> "DwmFrameState":
        t = resolve_theme_tokens(tokens)
        return cls(
            caption=t.win32_caption,
            border=t.win32_border,
            text=t.text_primary,
            is_dark=bool(t.is_dark),
        )


def _parse_hex_rgb(hex_color: str) -> tuple[int, int, int]:
    raw = str(hex_color or "").strip()
    if raw.startswith("#"):
        raw = raw[1:]
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        raise ValueError(f"Expected 6-digit hex color, got {hex_color!r}")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def hex_to_colorref(hex_color: str) -> int:
    """Convert ``#RRGGBB`` or ``#RGB`` to Win32 BGR ``COLORREF`` (``0x00BBGGRR``)."""
    r, g, b = _parse_hex_rgb(hex_color)
    return (b << 16) | (g << 8) | r


def lerp_hex_color(c1: str, c2: str, progress: float) -> str:
    """Linearly interpolate two hex colors and return uppercase ``#RRGGBB``."""
    p = max(0.0, min(1.0, float(progress)))
    r1, g1, b1 = _parse_hex_rgb(c1)
    r2, g2, b2 = _parse_hex_rgb(c2)
    r = max(0, min(255, int(round(r1 + (r2 - r1) * p))))
    g = max(0, min(255, int(round(g1 + (g2 - g1) * p))))
    b = max(0, min(255, int(round(b1 + (b2 - b1) * p))))
    return f"#{r:02X}{g:02X}{b:02X}"


def _get_windows_build() -> int:
    if sys.platform != "win32":
        return 0
    try:
        return int(sys.getwindowsversion().build)
    except Exception:
        return 0


def is_windows_native_platform() -> bool:
    """Return True only when running on Windows with the native ``windows`` QPA."""
    if sys.platform != "win32":
        return False
    if QGuiApplication.instance() is None:
        return False
    try:
        return QGuiApplication.platformName().lower() == "windows"
    except Exception:
        return False


def _load_win32_dlls() -> tuple[Optional[object], Optional[object]]:
    global _DWMAPI_CACHE, _USER32_CACHE
    if sys.platform != "win32":
        return None, None
    if _DWMAPI_CACHE is not None and _USER32_CACHE is not None:
        return _DWMAPI_CACHE, _USER32_CACHE
    try:
        from ctypes import wintypes

        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmSetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL

        _DWMAPI_CACHE = dwmapi
        _USER32_CACHE = user32
        return dwmapi, user32
    except Exception:
        return None, None


def _is_styleable_window(widget: QWidget) -> bool:
    if not isinstance(widget, QWidget) or not widget.isWindow():
        return False
    # Never treat transient parentless child controls (QLabel/QPushButton/QFrame/etc.)
    # as top-level Win32 windows: calling winId() on them forces WA_NativeWindow
    # across the entire widget hierarchy once added to a layout.
    if not isinstance(widget, (QMainWindow, QDialog)) and isinstance(
        widget, (QLabel, QAbstractButton, QLineEdit, QComboBox, QAbstractSpinBox, QFrame)
    ):
        return False
    flags = widget.windowFlags()
    if bool(flags & Qt.WindowType.FramelessWindowHint):
        return False
    wtype = flags & Qt.WindowType.WindowType_Mask
    if wtype in (
        Qt.WindowType.Popup,
        Qt.WindowType.ToolTip,
        Qt.WindowType.SplashScreen,
        Qt.WindowType.SubWindow,
    ):
        return False
    return True


def _dwm_set_dword(dwmapi: object, hwnd: int, attr: int, value: int) -> int:
    c_val = ctypes.c_uint32(value & 0xFFFFFFFF)
    return int(
        dwmapi.DwmSetWindowAttribute(  # type: ignore[attr-defined]
            hwnd,
            attr,
            ctypes.byref(c_val),
            ctypes.sizeof(c_val),
        )
    )


def _window_defers_native_titlebar_sync(widget: QWidget) -> bool:
    defers_fn = getattr(widget, "defers_native_titlebar_sync", None)
    try:
        return bool(callable(defers_fn) and defers_fn())
    except Exception:
        return False


def _dwm_set_dark_mode(dwmapi: object, hwnd: int, dark_flag: int) -> None:
    hr = _dwm_set_dword(dwmapi, hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, dark_flag)
    if hr != 0:
        _dwm_set_dword(dwmapi, hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_BEFORE_20H1, dark_flag)


def apply_win32_window_theme(
    widget: QWidget,
    theme: ThemeTokens | ThemeMode | str = ThemeMode.LIGHT,
    *,
    force: bool = False,
) -> bool:
    """Apply Windows 11/10 DWM dark/light titlebar & rounded corner attributes safely."""
    if not is_windows_native_platform():
        return False
    if not _is_styleable_window(widget):
        return False
    if not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created) and not widget.isVisible():
        return False

    dwmapi, user32 = _load_win32_dlls()
    if dwmapi is None or user32 is None:
        return False

    try:
        hwnd = int(widget.winId())
    except Exception:
        return False
    if not hwnd or not bool(user32.IsWindow(hwnd)):  # type: ignore[attr-defined]
        return False

    tokens = resolve_theme_tokens(theme)
    if not force and _LAST_APPLIED_DWM_THEME.get(hwnd) == tokens.name:
        return True
    build = _get_windows_build()
    dark_flag = 1 if tokens.is_dark else 0

    try:
        _dwm_set_dark_mode(dwmapi, hwnd, dark_flag)

        if build >= 22000:
            cap_ref = hex_to_colorref(tokens.win32_caption)
            txt_ref = hex_to_colorref(tokens.text_primary)
            bdr_ref = hex_to_colorref(tokens.win32_border)
            _dwm_set_dword(dwmapi, hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
            _dwm_set_dword(dwmapi, hwnd, DWMWA_CAPTION_COLOR, cap_ref)
            _dwm_set_dword(dwmapi, hwnd, DWMWA_TEXT_COLOR, txt_ref)
            _dwm_set_dword(dwmapi, hwnd, DWMWA_BORDER_COLOR, bdr_ref)
            _LAST_APPLIED_DWM_STATE[hwnd] = (dark_flag, cap_ref, txt_ref, bdr_ref)
        else:
            if build >= 17763 and widget.isVisible():
                user32.SetWindowPos(  # type: ignore[attr-defined]
                    hwnd,
                    0,
                    0,
                    0,
                    0,
                    0,
                    SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                )
            _LAST_APPLIED_DWM_STATE[hwnd] = (dark_flag, 0, 0, 0)
        _LAST_APPLIED_DWM_THEME[hwnd] = tokens.name
        return True
    except Exception:
        return False


def _compute_interpolated_state(
    start: DwmFrameState,
    end: DwmFrameState,
    progress: float,
) -> tuple[float, DwmFrameState]:
    p = max(0.0, min(1.0, float(progress)))
    state = DwmFrameState(
        caption=lerp_hex_color(start.caption, end.caption, p),
        border=lerp_hex_color(start.border, end.border, p),
        text=lerp_hex_color(start.text, end.text, p),
        is_dark=end.is_dark if p >= 0.5 else start.is_dark,
    )
    return p, state


def interpolate_win32_window_theme(
    widget: QWidget,
    start: DwmFrameState,
    end: DwmFrameState,
    progress: float,
) -> DwmFrameState:
    """Interpolate Win11 DWM frame colors per animation frame, guarding Win10 flip."""
    p, state = _compute_interpolated_state(start, end, progress)
    if not is_windows_native_platform():
        return state
    if not _is_styleable_window(widget):
        return state
    if not widget.testAttribute(Qt.WidgetAttribute.WA_WState_Created) and not widget.isVisible():
        return state

    dwmapi, user32 = _load_win32_dlls()
    if dwmapi is None or user32 is None:
        return state

    try:
        hwnd = int(widget.winId())
    except Exception:
        return state
    if not hwnd or not bool(user32.IsWindow(hwnd)):  # type: ignore[attr-defined]
        return state

    build = _get_windows_build()
    prev = _LAST_APPLIED_DWM_STATE.get(hwnd)

    try:
        if build >= 22000:
            dark_flag = 1 if state.is_dark else 0
            cap_ref = hex_to_colorref(state.caption)
            txt_ref = hex_to_colorref(state.text)
            bdr_ref = hex_to_colorref(state.border)
            state_tuple = (dark_flag, cap_ref, txt_ref, bdr_ref)

            if prev is None or prev[0] != dark_flag:
                _dwm_set_dark_mode(dwmapi, hwnd, dark_flag)
            if prev != state_tuple:
                if prev is None:
                    _dwm_set_dword(dwmapi, hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, DWMWCP_ROUND)
                if prev is None or prev[1] != cap_ref:
                    _dwm_set_dword(dwmapi, hwnd, DWMWA_CAPTION_COLOR, cap_ref)
                if prev is None or prev[2] != txt_ref:
                    _dwm_set_dword(dwmapi, hwnd, DWMWA_TEXT_COLOR, txt_ref)
                if prev is None or prev[3] != bdr_ref:
                    _dwm_set_dword(dwmapi, hwnd, DWMWA_BORDER_COLOR, bdr_ref)
                _LAST_APPLIED_DWM_STATE[hwnd] = state_tuple
            if p < 1.0:
                _LAST_APPLIED_DWM_THEME.pop(hwnd, None)
        elif build >= 17763:
            target_dark = 1 if end.is_dark else 0
            if p >= 0.45 and (prev is None or prev[0] != target_dark):
                _dwm_set_dark_mode(dwmapi, hwnd, target_dark)
                if widget.isVisible():
                    user32.SetWindowPos(  # type: ignore[attr-defined]
                        hwnd,
                        0,
                        0,
                        0,
                        0,
                        0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
                    )
                _LAST_APPLIED_DWM_STATE[hwnd] = (target_dark, 0, 0, 0)
            if p < 1.0:
                _LAST_APPLIED_DWM_THEME.pop(hwnd, None)
    except Exception:
        pass
    return state


def interpolate_native_titlebar_theme(
    widget: Optional[QWidget],
    start: DwmFrameState,
    end: DwmFrameState,
    progress: float,
) -> DwmFrameState:
    """Interpolate native titlebar appearance across Windows DWM and macOS."""
    p, state = _compute_interpolated_state(start, end, progress)
    if sys.platform == "darwin":
        if p >= 0.45 and QGuiApplication.instance() is not None:
            try:
                if QGuiApplication.platformName().lower() != "offscreen":
                    QGuiApplication.styleHints().setColorScheme(
                        Qt.ColorScheme.Dark if end.is_dark else Qt.ColorScheme.Light
                    )
            except Exception:
                pass
        return state
    if widget is not None:
        return interpolate_win32_window_theme(widget, start, end, p)
    return state


def apply_native_titlebar_theme(
    widget: Optional[QWidget] = None,
    theme: ThemeTokens | ThemeMode | str = ThemeMode.LIGHT,
) -> bool:
    """Apply native titlebar dark/light chrome on Windows DWM or macOS Cocoa."""
    if sys.platform == "darwin":
        if QGuiApplication.instance() is None:
            return False
        try:
            if QGuiApplication.platformName().lower() == "offscreen":
                return False
            tokens = resolve_theme_tokens(theme)
            QGuiApplication.styleHints().setColorScheme(
                Qt.ColorScheme.Dark if tokens.is_dark else Qt.ColorScheme.Light
            )
            return True
        except Exception:
            return False
    if widget is not None:
        return apply_win32_window_theme(widget, theme)
    return False


class Win32WindowStyler(QObject):
    """Application event filter syncing native Win11 DWM / macOS titlebars across windows."""

    def __init__(
        self,
        app: QApplication,
        theme: ThemeTokens | ThemeMode | str = ThemeMode.LIGHT,
    ) -> None:
        super().__init__(app)
        self._app = app
        self._tokens = resolve_theme_tokens(theme)
        app.installEventFilter(self)

    @property
    def tokens(self) -> ThemeTokens:
        return self._tokens

    def set_theme(self, theme: ThemeTokens | ThemeMode | str) -> int:
        self._tokens = resolve_theme_tokens(theme)
        return self.apply_to_all_windows()

    def apply_to_all_windows(self) -> int:
        if sys.platform == "darwin":
            if any(_window_defers_native_titlebar_sync(w) for w in self._app.topLevelWidgets()):
                return 0
            return 1 if apply_native_titlebar_theme(None, self._tokens) else 0
        if not is_windows_native_platform():
            return 0
        count = 0
        for widget in self._app.topLevelWidgets():
            if _window_defers_native_titlebar_sync(widget):
                continue
            if apply_win32_window_theme(widget, self._tokens):
                count += 1
        return count

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        try:
            etype = event.type()
            if etype in (QEvent.Type.Show, QEvent.Type.Polish) and isinstance(watched, QDialog):
                if not watched.styleSheet() and not self._app.styleSheet():
                    mgr = get_theme_manager()
                    qss = mgr.stylesheet if mgr is not None else build_stylesheet(self._tokens)
                    watched.setStyleSheet(qss)
            if etype in (QEvent.Type.Show, QEvent.Type.WinIdChange):
                if isinstance(watched, QWidget) and _is_styleable_window(watched):
                    apply_win32_window_theme(watched, self._tokens)
        except RuntimeError:
            return False
        return False


def install_win32_window_styler(
    app: QApplication,
    theme: ThemeTokens | ThemeMode | str = ThemeMode.LIGHT,
) -> Win32WindowStyler:
    """Install or update the singleton ``Win32WindowStyler`` on ``app``."""
    existing = getattr(app, _STYLER_ATTR, None)
    if isinstance(existing, Win32WindowStyler):
        existing.set_theme(theme)
        return existing
    styler = Win32WindowStyler(app, theme=theme)
    setattr(app, _STYLER_ATTR, styler)
    styler.apply_to_all_windows()
    return styler


def sync_win32_theme(theme: ThemeTokens | ThemeMode | str) -> int:
    """Sync native DWM / macOS titlebars across all top-level windows."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return 0
    styler = getattr(app, _STYLER_ATTR, None)
    if isinstance(styler, Win32WindowStyler):
        return styler.set_theme(theme)
    if sys.platform == "darwin":
        if any(_window_defers_native_titlebar_sync(w) for w in app.topLevelWidgets()):
            return 0
        return 1 if apply_native_titlebar_theme(None, theme) else 0
    if not is_windows_native_platform():
        return 0
    tokens = resolve_theme_tokens(theme)
    return sum(
        1
        for w in app.topLevelWidgets()
        if not _window_defers_native_titlebar_sync(w) and apply_win32_window_theme(w, tokens)
    )


# ---------------------------------------------------------------------------
# Minimal Deterministic AppProxyStyle
# ---------------------------------------------------------------------------


class _ComboArrowOverlay(QWidget):
    """Zero-input transparent overlay painting a crisp vector chevron inside QComboBox.

    Because styling ``QComboBox::drop-down { border: none; background: transparent; }``
    eliminates Fusion's square dark corner bevels while suppressing Qt6's
    ``PE_IndicatorArrowDown`` delegation, this lightweight child widget paints
    the antialiased vector chevron strictly inside the right 26px drop-down zone
    without ever touching the 1px rounded border.
    """

    def __init__(self, combo: QComboBox, proxy: "AppProxyStyle") -> None:
        super().__init__(combo)
        self.setObjectName("_InkFlowComboArrowOverlay")
        self._combo = combo
        self._proxy = proxy
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._sync_geometry()
        combo.installEventFilter(self)
        self.show()

    def _sync_geometry(self) -> None:
        w = max(0, self._combo.width())
        h = max(0, self._combo.height())
        if w <= 4 or h <= 4:
            return
        zone_w = min(24, max(12, w - 4))
        self.setGeometry(w - zone_w - 2, 2, zone_w, max(4, h - 4))

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._combo:
            et = event.type()
            if et in (QEvent.Type.Resize, QEvent.Type.Show):
                self._sync_geometry()
                self.raise_()
                self.update()
            elif et in (
                QEvent.Type.Enter,
                QEvent.Type.Leave,
                QEvent.Type.EnabledChange,
                QEvent.Type.StyleChange,
                QEvent.Type.PaletteChange,
            ):
                self.update()
        return False

    def paintEvent(self, _event: QEvent) -> None:
        r = self.rect()
        if r.width() <= 4 or r.height() <= 4:
            return
        t = self._proxy.tokens
        if not self._combo.isEnabled():
            col = QColor(t.text_muted)
        elif self._combo.underMouse():
            col = QColor(t.text_primary)
        else:
            col = QColor(t.text_secondary)

        side = min(11.5, float(min(r.width(), r.height())))
        target = QRectF(
            r.center().x() - side * 0.5 + 0.5,
            r.center().y() - side * 0.5 + 0.5,
            side,
            side,
        )
        painter = QPainter(self)
        try:
            paint_icon(painter, "chevron-down", target, col, stroke_width=1.6)
        finally:
            painter.end()


class AppProxyStyle(QProxyStyle):
    """Minimal Fusion-based proxy style removing focus dots and native roughness."""

    def __init__(
        self,
        theme: ThemeTokens | ThemeMode | str = ThemeMode.LIGHT,
        base_style: str = "Fusion",
    ) -> None:
        base = QStyleFactory.create(base_style)
        super().__init__(base if base is not None else base_style)
        self._tokens: ThemeTokens = resolve_theme_tokens(theme)

    @property
    def tokens(self) -> ThemeTokens:
        return self._tokens

    def theme(self) -> str:
        return self._tokens.name

    def set_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = resolve_theme_tokens(theme)
        app = QApplication.instance()
        if isinstance(app, QApplication):
            for top in app.topLevelWidgets():
                for overlay in top.findChildren(_ComboArrowOverlay):
                    overlay.update()

    def polish(self, arg: object) -> None:  # type: ignore[override]
        super().polish(arg)  # type: ignore[arg-type]
        if isinstance(arg, QComboBox):
            existing = getattr(arg, _COMBO_OVERLAY_ATTR, None)
            if not isinstance(existing, _ComboArrowOverlay):
                overlay = _ComboArrowOverlay(arg, self)
                setattr(arg, _COMBO_OVERLAY_ATTR, overlay)

    def _arrow_color(self, option: QStyleOption, widget: Optional[QWidget]) -> QColor:
        t = self._tokens
        if not bool(option.state & QStyle.StateFlag.State_Enabled):
            return QColor(t.text_muted)
        if widget is not None:
            try:
                variant = str(widget.property("variant") or "")
            except RuntimeError:
                variant = ""
            if variant == "primary":
                return QColor(t.cta_fg)
            if variant in ("danger", "accent"):
                return QColor("#FFFFFF")
        hovered = bool(
            option.state
            & (QStyle.StateFlag.State_MouseOver | QStyle.StateFlag.State_Sunken)
        )
        return QColor(t.text_primary if hovered else t.text_secondary)

    def _draw_checkbox(
        self,
        option: QStyleOption,
        painter: QPainter,
        *,
        is_item_view: bool = False,
    ) -> None:
        t = self._tokens
        r = option.rect
        side = min(16.0, float(min(r.width(), r.height())))
        if side < 8.0:
            side = 14.0
        box = QRectF(
            r.x() + (r.width() - side) * 0.5,
            r.y() + (r.height() - side) * 0.5,
            side,
            side,
        ).adjusted(0.5, 0.5, -0.5, -0.5)

        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        checked = bool(option.state & QStyle.StateFlag.State_On)
        indeterminate = bool(option.state & QStyle.StateFlag.State_NoChange)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if checked or indeterminate:
            if not enabled:
                fill = QColor(t.btn_disabled_bg)
                border = QColor(t.btn_disabled_border)
                glyph = QColor(t.btn_disabled_fg)
            else:
                fill = QColor(t.accent_hover if hovered else t.accent)
                border = fill
                glyph = QColor("#FFFFFF")

            painter.setPen(QPen(border, 1.0))
            painter.setBrush(QBrush(fill))
            painter.drawRoundedRect(box, 4.0, 4.0)

            pen = QPen(
                glyph,
                1.8,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)

            if indeterminate:
                ym = box.center().y()
                painter.drawLine(
                    QPointF(box.left() + box.width() * 0.25, ym),
                    QPointF(box.right() - box.width() * 0.25, ym),
                )
            else:
                ck = QPainterPath()
                ck.moveTo(box.left() + box.width() * 0.22, box.top() + box.height() * 0.53)
                ck.lineTo(box.left() + box.width() * 0.43, box.top() + box.height() * 0.74)
                ck.lineTo(box.left() + box.width() * 0.79, box.top() + box.height() * 0.28)
                painter.drawPath(ck)
        else:
            if not enabled:
                fill = QColor(t.btn_disabled_bg)
                border = QColor(t.btn_disabled_border)
            else:
                fill = QColor(t.bg_surface if is_item_view else t.bg_input)
                border = QColor(t.accent if hovered else t.border_strong)
            painter.setPen(QPen(border, 1.25))
            painter.setBrush(QBrush(fill))
            painter.drawRoundedRect(box, 4.0, 4.0)

        painter.restore()

    def _draw_radio(self, option: QStyleOption, painter: QPainter) -> None:
        t = self._tokens
        r = option.rect
        side = min(16.0, float(min(r.width(), r.height())))
        if side < 8.0:
            side = 14.0
        circle = QRectF(
            r.x() + (r.width() - side) * 0.5,
            r.y() + (r.height() - side) * 0.5,
            side,
            side,
        ).adjusted(0.6, 0.6, -0.6, -0.6)

        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        checked = bool(option.state & QStyle.StateFlag.State_On)
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        if checked:
            if not enabled:
                fill = QColor(t.btn_disabled_bg)
                border = QColor(t.btn_disabled_border)
                dot = QColor(t.btn_disabled_fg)
            else:
                fill = QColor(t.accent_hover if hovered else t.accent)
                border = fill
                dot = QColor("#FFFFFF")
            painter.setPen(QPen(border, 1.0))
            painter.setBrush(QBrush(fill))
            painter.drawEllipse(circle)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(dot))
            painter.drawEllipse(circle.center(), circle.width() * 0.21, circle.width() * 0.21)
        else:
            if not enabled:
                fill = QColor(t.btn_disabled_bg)
                border = QColor(t.btn_disabled_border)
            else:
                fill = QColor(t.bg_input)
                border = QColor(t.accent if hovered else t.border_strong)
            painter.setPen(QPen(border, 1.25))
            painter.setBrush(QBrush(fill))
            painter.drawEllipse(circle)

        painter.restore()

    def _draw_chevron(
        self,
        icon_name: str,
        rect: QRectF,
        painter: QPainter,
        color: QColor,
        max_side: float = 12.0,
        min_side: float = 8.0,
        stroke_width: float = 1.6,
    ) -> None:
        side = max(min_side, min(max_side, max(rect.width(), rect.height())))
        target = QRectF(
            rect.center().x() - side * 0.5,
            rect.center().y() - side * 0.5,
            side,
            side,
        )
        paint_icon(painter, icon_name, target, color, stroke_width=stroke_width)

    def drawPrimitive(
        self,
        element: QStyle.PrimitiveElement,
        option: QStyleOption,
        painter: QPainter,
        widget: Optional[QWidget] = None,
    ) -> None:
        pe = QStyle.PrimitiveElement
        if element == pe.PE_FrameFocusRect:
            return

        if element == pe.PE_IndicatorCheckBox:
            self._draw_checkbox(option, painter, is_item_view=False)
            return

        if element == pe.PE_IndicatorItemViewItemCheck:
            self._draw_checkbox(option, painter, is_item_view=True)
            return

        if element == pe.PE_IndicatorRadioButton:
            self._draw_radio(option, painter)
            return

        if element in (
            pe.PE_IndicatorArrowDown,
            pe.PE_IndicatorArrowUp,
            pe.PE_IndicatorArrowLeft,
            pe.PE_IndicatorArrowRight,
        ):
            name_map = {
                pe.PE_IndicatorArrowDown: "chevron-down",
                pe.PE_IndicatorArrowUp: "chevron-up",
                pe.PE_IndicatorArrowLeft: "chevron-left",
                pe.PE_IndicatorArrowRight: "chevron-right",
            }
            self._draw_chevron(
                name_map[element],
                QRectF(option.rect),
                painter,
                self._arrow_color(option, widget),
                max_side=11.5,
                stroke_width=1.6,
            )
            return

        if element in (pe.PE_IndicatorSpinUp, pe.PE_IndicatorSpinDown):
            if isinstance(widget, QAbstractSpinBox):
                t = self._tokens
                enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
                hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
                if not enabled:
                    fill_col = QColor(t.bg_elevated)
                elif hovered:
                    fill_col = QColor(t.bg_hover)
                else:
                    fill_col = QColor(t.bg_input)
                wr = widget.rect()
                left_x = float(max(2, option.rect.left() - 7))
                right_x = float(wr.width() - 1.0)
                mid_y = float(wr.height()) * 0.5
                if element == pe.PE_IndicatorSpinUp:
                    cover = QRectF(left_x, 1.0, max(12.0, right_x - left_x), max(4.0, mid_y - 1.0))
                else:
                    cover = QRectF(left_x, mid_y, max(12.0, right_x - left_x), max(4.0, wr.height() - mid_y - 1.0))
                clip_path = QPainterPath()
                clip_path.addRoundedRect(
                    QRectF(1.0, 1.0, max(2.0, float(wr.width()) - 2.0), max(2.0, float(wr.height()) - 2.0)),
                    6.0,
                    6.0,
                )
                painter.save()
                painter.setClipPath(clip_path)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(fill_col))
                painter.drawRect(cover)
                painter.setPen(QPen(QColor(t.border_subtle), 1.0))
                painter.drawLine(QPointF(left_x, cover.top() + 0.5), QPointF(left_x, cover.bottom() - 0.5))
                if element == pe.PE_IndicatorSpinDown:
                    painter.drawLine(QPointF(left_x, mid_y), QPointF(right_x - 1.0, mid_y))
                painter.restore()
                chev_rect = cover
            else:
                chev_rect = QRectF(option.rect)
            icon_name = "chevron-up" if element == pe.PE_IndicatorSpinUp else "chevron-down"
            self._draw_chevron(
                icon_name,
                chev_rect,
                painter,
                self._arrow_color(option, widget),
                max_side=9.0,
                min_side=8.0,
                stroke_width=1.55,
            )
            return

        if element == pe.PE_IndicatorMenuCheckMark:
            t = self._tokens
            enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
            col = QColor(t.accent if enabled else t.text_muted)
            self._draw_chevron("check", QRectF(option.rect), painter, col, max_side=13.0, stroke_width=1.8)
            return

        if element == pe.PE_IndicatorHeaderArrow:
            t = self._tokens
            col = QColor(t.accent)
            icon_name = "chevron-down"
            if isinstance(option, QStyleOptionHeader):
                if option.sortIndicator == QStyleOptionHeader.SortIndicator.SortDown:
                    icon_name = "chevron-up"
                elif option.sortIndicator == QStyleOptionHeader.SortIndicator.SortUp:
                    icon_name = "chevron-down"
            self._draw_chevron(icon_name, QRectF(option.rect), painter, col, max_side=10.5, stroke_width=1.7)
            return

        if element == pe.PE_IndicatorBranch:
            if bool(option.state & QStyle.StateFlag.State_Children):
                t = self._tokens
                hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
                col = QColor(t.text_primary if hovered else t.text_secondary)
                opened = bool(option.state & QStyle.StateFlag.State_Open)
                icon_name = "chevron-down" if opened else "chevron-right"
                self._draw_chevron(icon_name, QRectF(option.rect), painter, col, max_side=12.0, stroke_width=1.6)
            return

        super().drawPrimitive(element, option, painter, widget)

    def pixelMetric(
        self,
        metric: QStyle.PixelMetric,
        option: Optional[QStyleOption] = None,
        widget: Optional[QWidget] = None,
    ) -> int:
        pm = QStyle.PixelMetric
        if metric in (
            pm.PM_IndicatorWidth,
            pm.PM_IndicatorHeight,
            pm.PM_ExclusiveIndicatorWidth,
            pm.PM_ExclusiveIndicatorHeight,
        ):
            return 16
        if metric == pm.PM_MenuButtonIndicator:
            return 14
        if metric in (pm.PM_FocusFrameHMargin, pm.PM_FocusFrameVMargin):
            return 0
        return super().pixelMetric(metric, option, widget)

    def styleHint(
        self,
        hint: QStyle.StyleHint,
        option: Optional[QStyleOption] = None,
        widget: Optional[QWidget] = None,
        returnData=None,
    ) -> int:
        sh = QStyle.StyleHint
        if hint == sh.SH_EtchDisabledText:
            return 0
        if hint == sh.SH_ItemView_ShowDecorationSelected:
            return 1
        if hint == sh.SH_DrawMenuBarSeparator:
            return 0
        return super().styleHint(hint, option, widget, returnData)


def install_app_style(
    app: QApplication,
    theme: ThemeTokens | ThemeMode | str = ThemeMode.LIGHT,
) -> AppProxyStyle:
    """Install or update ``AppProxyStyle`` on ``app``."""
    existing = getattr(app, _PROXY_STYLE_ATTR, None)
    if isinstance(existing, AppProxyStyle):
        existing.set_theme(theme)
        return existing
    proxy = AppProxyStyle(theme=theme, base_style="Fusion")
    app.setStyle(proxy)
    setattr(app, _PROXY_STYLE_ATTR, proxy)
    return proxy


def sync_app_style_theme(theme: ThemeTokens | ThemeMode | str) -> None:
    """Update the active ``AppProxyStyle`` theme if installed on ``QApplication``."""
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        return
    proxy = getattr(app, _PROXY_STYLE_ATTR, None)
    if isinstance(proxy, AppProxyStyle):
        proxy.set_theme(theme)
