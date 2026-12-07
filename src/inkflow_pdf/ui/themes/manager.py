"""Application palette synchronizer and singleton ThemeManager."""

from __future__ import annotations

import weakref

from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal

from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QPalette

from PySide6.QtWidgets import QApplication, QWidget

from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens

from .tokens import (
    get_ui_font,
    resolve_theme_tokens,
)
from .stylesheet import (
    build_stylesheet,
)

def _apply_app_palette(app: QApplication, tokens: ThemeTokens) -> None:
    """Sync application QPalette so global popups, menus, and tooltips match active tokens."""
    palette = QPalette()
    window = QColor(tokens.bg_canvas)
    surface = QColor(tokens.bg_surface)
    elevated = QColor(tokens.bg_elevated)
    input_bg = QColor(tokens.bg_input)
    text_primary = QColor(tokens.text_primary)
    text_muted = QColor(tokens.text_muted)
    disabled_fg = QColor(tokens.btn_disabled_fg)
    disabled_bg = QColor(tokens.btn_disabled_bg)
    accent = QColor(tokens.accent)
    highlight_fg = QColor("#FFFFFF")

    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive):
        palette.setColor(group, QPalette.ColorRole.Window, window)
        palette.setColor(group, QPalette.ColorRole.WindowText, text_primary)
        palette.setColor(group, QPalette.ColorRole.Base, input_bg)
        palette.setColor(group, QPalette.ColorRole.AlternateBase, elevated)
        palette.setColor(group, QPalette.ColorRole.ToolTipBase, surface)
        palette.setColor(group, QPalette.ColorRole.ToolTipText, text_primary)
        palette.setColor(group, QPalette.ColorRole.PlaceholderText, text_muted)
        palette.setColor(group, QPalette.ColorRole.Text, text_primary)
        palette.setColor(group, QPalette.ColorRole.Button, surface)
        palette.setColor(group, QPalette.ColorRole.ButtonText, text_primary)
        palette.setColor(group, QPalette.ColorRole.BrightText, QColor(tokens.cta_fg))
        palette.setColor(group, QPalette.ColorRole.Highlight, accent)
        palette.setColor(group, QPalette.ColorRole.HighlightedText, highlight_fg)

    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Window, window)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.WindowText, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base, disabled_bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.AlternateBase, elevated)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Button, disabled_bg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, disabled_fg)
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Highlight, QColor(tokens.bg_selected))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.HighlightedText, disabled_fg)

    app.setPalette(palette)


_ACTIVE_THEME_MANAGER: Optional["ThemeManager"] = None


def _apply_stylesheet_to_managed_window(window: QWidget, stylesheet: str) -> None:
    apply_fn = getattr(window, "apply_managed_stylesheet", None)
    if callable(apply_fn):
        apply_fn(stylesheet)
    else:
        window.setStyleSheet(stylesheet)


class ThemeManager(QObject):
    """Central theme controller managing Light / Dark / System mode switching.

    Emits ``theme_about_to_change(ThemeTokens)`` before applying a visual theme
    transition and ``theme_changed(ThemeTokens)`` whenever the active palette
    updates, automatically re-applying QSS, ``AppProxyStyle``, and Windows 11
    DWM titlebar chrome.
    """

    theme_about_to_change = Signal(object)
    theme_changed = Signal(object)

    def __init__(
        self,
        mode: ThemeMode | str = ThemeMode.SYSTEM,
        app: Optional[QApplication] = None,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._app: Optional[QApplication] = app
        self._mode: ThemeMode = ThemeMode.from_value(mode)
        self._tokens: ThemeTokens = resolve_theme_tokens(self._mode)
        self._stylesheet: str = build_stylesheet(self._tokens)
        self._managed_windows: list[weakref.ReferenceType[QWidget]] = []

        global _ACTIVE_THEME_MANAGER
        _ACTIVE_THEME_MANAGER = self

    @property
    def mode(self) -> ThemeMode:
        return self._mode

    @property
    def tokens(self) -> ThemeTokens:
        return self._tokens

    @property
    def resolved_theme(self) -> str:
        return self._tokens.name

    @property
    def is_dark(self) -> bool:
        return self._tokens.is_dark

    @property
    def stylesheet(self) -> str:
        return self._stylesheet

    def _target_app(self, app: Optional[QApplication] = None) -> Optional[QApplication]:
        if app is not None:
            return app
        if self._app is not None:
            return self._app
        inst = QApplication.instance()
        return inst if isinstance(inst, QApplication) else None

    def _live_windows(self) -> list[QWidget]:
        kept: list[weakref.ReferenceType[QWidget]] = []
        live: list[QWidget] = []
        for ref in self._managed_windows:
            win = ref()
            if win is None:
                continue
            try:
                _ = win.objectName()
            except RuntimeError:
                continue
            kept.append(ref)
            live.append(win)
        self._managed_windows = kept
        return live

    def register_window(self, window: QWidget) -> None:
        """Register a top-level window for scoped QSS updates instead of app-wide QSS."""
        live = self._live_windows()
        if not any(w is window for w in live):
            self._managed_windows.append(weakref.ref(window))

        target = self._target_app()
        if target is not None:
            if target.styleSheet():
                target.setStyleSheet("")
            _apply_app_palette(target, self._tokens)
        _apply_stylesheet_to_managed_window(window, self._stylesheet)

    def unregister_window(self, window: QWidget) -> None:
        """Unregister a previously registered top-level window."""
        self._managed_windows = [
            ref
            for ref in self._managed_windows
            if ref() is not None and ref() is not window
        ]

    def apply_to_app(self, app: Optional[QApplication] = None) -> None:
        """Install global style, font, palette, stylesheet, and Win11 DWM chrome onto ``app``."""
        target = self._target_app(app)
        if target is None:
            return
        self._app = target

        try:
            from inkflow_pdf.ui.win32_style import (
                install_app_style,
                install_win32_window_styler,
            )

            install_app_style(target, self._tokens)
            install_win32_window_styler(target, self._tokens)
        except Exception:
            pass

        target.setFont(get_ui_font(9.5))
        _apply_app_palette(target, self._tokens)

        windows = self._live_windows()
        if windows:
            if target.styleSheet():
                target.setStyleSheet("")
            for w in windows:
                _apply_stylesheet_to_managed_window(w, self._stylesheet)
        else:
            target.setStyleSheet(self._stylesheet)

    def set_theme(
        self,
        mode: ThemeMode | str,
        *,
        force_emit: bool = False,
    ) -> ThemeTokens:
        """Switch theme mode (``SYSTEM`` / ``LIGHT`` / ``DARK``) dynamically."""
        new_mode = ThemeMode.from_value(mode)
        new_tokens = resolve_theme_tokens(new_mode)
        visual_changed = new_tokens.name != self._tokens.name
        changed = (new_mode != self._mode) or visual_changed

        if visual_changed or force_emit:
            self.theme_about_to_change.emit(new_tokens)

        self._mode = new_mode
        self._tokens = new_tokens
        self._stylesheet = build_stylesheet(new_tokens)

        target = self._target_app()
        if target is not None:
            try:
                from inkflow_pdf.ui.win32_style import (
                    sync_app_style_theme,
                    sync_win32_theme,
                )

                sync_app_style_theme(new_tokens)
                sync_win32_theme(new_tokens)
            except Exception:
                pass
            _apply_app_palette(target, new_tokens)

        windows = self._live_windows()
        if windows:
            if target is not None and target.styleSheet():
                target.setStyleSheet("")
            for w in windows:
                _apply_stylesheet_to_managed_window(w, self._stylesheet)
        elif target is not None:
            target.setStyleSheet(self._stylesheet)

        if changed or force_emit:
            self.theme_changed.emit(new_tokens)
        return new_tokens

    def toggle_light_dark(self) -> ThemeTokens:
        """Toggle between explicit Light and Dark themes."""
        next_mode = ThemeMode.LIGHT if self._tokens.is_dark else ThemeMode.DARK
        return self.set_theme(next_mode)

    def refresh_system_theme(self) -> ThemeTokens:
        """Re-check Windows registry if currently in ``ThemeMode.SYSTEM``."""
        if self._mode == ThemeMode.SYSTEM:
            return self.set_theme(ThemeMode.SYSTEM)
        return self._tokens


def get_theme_manager() -> Optional[ThemeManager]:
    """Return the most recently constructed ``ThemeManager``, if any."""
    return _ACTIVE_THEME_MANAGER
