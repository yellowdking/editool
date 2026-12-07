"""Smooth cross-fade light/dark theme transition and deferred offscreen page restyling."""

from __future__ import annotations

import sys

from PySide6.QtCore import (
    QEasingCurve,
    QFileSystemWatcher,
    QObject,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)

from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)

from inkflow_pdf.ui.contracts import QueueTaskSpec, ThemeMode, ThemeTokens

from inkflow_pdf.ui.icons import get_brand_icon, get_brand_pixmap, get_icon

from inkflow_pdf.ui.win32_style import (
    DwmFrameState,
    apply_native_titlebar_theme,
    apply_win32_window_theme,
    interpolate_native_titlebar_theme,
)

from .dialogs_overlay import (
    _repolish,
    _resolve_shell_window_icon,
)

class MainWindowThemeMixin:
    """Smooth cross-fade light/dark theme transition and deferred offscreen page restyling."""


    def toggle_theme(self) -> None:
        new_tokens = self.theme_manager.toggle_light_dark()
        cfg = self.config_manager.config
        cfg.theme = new_tokens.name
        try:
            self.config_manager.save(cfg)
        except OSError:
            pass
        self.settings_page.sync_theme_mode(self.theme_manager.mode)

    def set_theme_animation_enabled(
        self, enabled: bool, *, duration_ms: int = 240
    ) -> None:
        self._theme_animations_enabled = bool(enabled)
        self._theme_transition_duration_ms = max(1, int(duration_ms))
        if not self._theme_animations_enabled:
            self._is_preparing_theme_transition = False
            if hasattr(self, "_transition_overlay"):
                self._transition_overlay.stop_immediately()
            self._pending_theme_snapshot = None
            self._flush_all_deferred_pages()

    def is_theme_transition_active(self) -> bool:
        return (
            hasattr(self, "_transition_overlay")
            and self._transition_overlay.isVisible()
            and self._transition_overlay.opacity() > 0.001
        )

    def defers_native_titlebar_sync(self) -> bool:
        return bool(
            self._is_preparing_theme_transition or self.is_theme_transition_active()
        )

    def apply_managed_stylesheet(self, stylesheet: str) -> None:
        self._last_managed_qss = stylesheet
        if self.styleSheet():
            self.setStyleSheet("")
        self._nav_rail.setStyleSheet(stylesheet)
        if self._is_preparing_theme_transition:
            active_key = self.current_page_key()
            for key in self._page_keys:
                page = self._page_widget(key)
                if page is None:
                    continue
                if key == active_key:
                    page.setStyleSheet(stylesheet)
                    self._deferred_qss_pages.discard(key)
                else:
                    self._deferred_qss_pages.add(key)
        else:
            self._deferred_qss_pages.clear()
            for key in self._page_keys:
                page = self._page_widget(key)
                if page is not None:
                    page.setStyleSheet(stylesheet)

    def _on_theme_about_to_change(self, new_tokens: ThemeTokens) -> None:
        if (
            self._cleaned_up
            or not self._theme_animations_enabled
            or not self.isVisible()
            or new_tokens.name == self._tokens.name
        ):
            return
        central = self.centralWidget()
        if central is None:
            return
        self._deferred_page_timer.stop()
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        size = central.size()
        snap = QPixmap(
            max(1, round(size.width() * dpr)),
            max(1, round(size.height() * dpr)),
        )
        snap.setDevicePixelRatio(dpr)
        snap.fill(Qt.GlobalColor.transparent)
        central.render(snap)
        self._transition_overlay.stop_immediately()
        self._dwm_anim_from = self._current_dwm_state
        self._dwm_anim_to = DwmFrameState.from_tokens(new_tokens)
        self._is_preparing_theme_transition = True
        self._pending_theme_snapshot = snap
        self._transition_overlay.prepare_pre_swap(
            snap, new_tokens.bg_canvas, initial_progress=0.05
        )
        central.setUpdatesEnabled(False)
        self._updates_suspended_for_theme = True

    def _on_settings_theme_changed(self, mode: ThemeMode) -> None:
        self.theme_manager.set_theme(mode)

    def _apply_theme_to_page(self, key: str, tokens: ThemeTokens) -> None:
        page = self._page_widget(key)
        if page is None:
            return
        apply_fn = getattr(page, "apply_theme", None)
        if callable(apply_fn):
            if key == "workbench":
                try:
                    apply_fn(tokens)
                except Exception:
                    pass
            else:
                apply_fn(tokens)
        if key == "settings":
            scroll_host = getattr(self.settings_page, "_scroll_host", None)
            if scroll_host is not None:
                scroll_host.setAutoFillBackground(True)

    def _flush_deferred_page(self, key: str) -> None:
        if self._cleaned_up:
            return
        if key in self._deferred_qss_pages:
            self._deferred_qss_pages.discard(key)
            page = self._page_widget(key)
            if page is not None and self._last_managed_qss:
                if page.styleSheet() != self._last_managed_qss:
                    page.setStyleSheet(self._last_managed_qss)
        if key in self._deferred_theme_pages:
            self._deferred_theme_pages.discard(key)
            self._apply_theme_to_page(key, self._tokens)

    def _flush_next_deferred_page(self) -> None:
        if self._cleaned_up:
            return
        pending = [
            k
            for k in self._page_keys
            if k in self._deferred_qss_pages or k in self._deferred_theme_pages
        ]
        if not pending:
            return
        self._flush_deferred_page(pending[0])
        if any(
            k in self._deferred_qss_pages or k in self._deferred_theme_pages
            for k in self._page_keys
        ):
            self._deferred_page_timer.start(35)

    def _flush_all_deferred_pages(self) -> None:
        if hasattr(self, "_deferred_page_timer"):
            self._deferred_page_timer.stop()
        for key in self._page_keys:
            self._flush_deferred_page(key)

    def _on_theme_transition_progress(self, progress: float) -> None:
        if self._cleaned_up:
            return
        self._current_dwm_state = interpolate_native_titlebar_theme(
            self, self._dwm_anim_from, self._dwm_anim_to, progress
        )

    def _on_theme_transition_finished(self) -> None:
        if self._cleaned_up:
            return
        if sys.platform == "win32":
            apply_win32_window_theme(self, self._tokens, force=True)
        else:
            apply_native_titlebar_theme(self, self._tokens)
        self._current_dwm_state = DwmFrameState.from_tokens(self._tokens)
        if self._deferred_qss_pages or self._deferred_theme_pages:
            self._deferred_page_timer.start(35)

    def _apply_theme(self, tokens: ThemeTokens) -> None:
        was_preparing = self._is_preparing_theme_transition
        try:
            self._tokens = tokens
            self.setWindowIcon(_resolve_shell_window_icon(tokens))
            self._brand_lbl.setPixmap(get_brand_pixmap(30, theme=tokens))
            self._refresh_nav_styles()

            mod_label = "⌘" if sys.platform == "darwin" else "Ctrl+"
            toggle_icon = "sun" if tokens.is_dark else "moon"
            toggle_tip = (
                f"切换至浅色主题 ({mod_label}Shift+T)"
                if tokens.is_dark
                else f"切换至深色主题 ({mod_label}Shift+T)"
            )
            self._theme_toggle_btn.setIcon(get_icon(toggle_icon, 18, theme=tokens))
            self._theme_toggle_btn.setToolTip(toggle_tip)

            active_key = self.current_page_key()
            if was_preparing:
                self._deferred_theme_pages.discard(active_key)
                self._apply_theme_to_page(active_key, tokens)
                for key in self._page_keys:
                    if key != active_key:
                        self._deferred_theme_pages.add(key)
                if active_key == "settings" and hasattr(self.settings_page, "_theme_segment"):
                    finish_fn = getattr(
                        self.settings_page._theme_segment,
                        "finish_pill_animation_immediately",
                        None,
                    )
                    if callable(finish_fn):
                        finish_fn()
            else:
                self._deferred_theme_pages.clear()
                for key in self._page_keys:
                    self._apply_theme_to_page(key, tokens)

            self.toast.apply_theme(tokens)
            if not was_preparing:
                apply_native_titlebar_theme(self, tokens)
                self._current_dwm_state = DwmFrameState.from_tokens(tokens)
        finally:
            self._is_preparing_theme_transition = False
            if self._updates_suspended_for_theme:
                self._updates_suspended_for_theme = False
                central = self.centralWidget()
                if central is not None:
                    central.setUpdatesEnabled(True)
            snap = self._pending_theme_snapshot
            self._pending_theme_snapshot = None
            if (
                snap is not None
                and not snap.isNull()
                and not self._cleaned_up
                and hasattr(self, "_transition_overlay")
            ):
                self._transition_overlay.start_fade(
                    snap,
                    duration_ms=self._theme_transition_duration_ms,
                    start_opacity=0.92,
                )

    def _refresh_nav_styles(self) -> None:
        t = self._tokens
        active_key = self.current_page_key()
        for key, btn in self._nav_buttons.items():
            is_active = key == active_key
            icon_col = t.accent if is_active else t.icon_default
            btn.setIcon(
                get_icon(
                    self._nav_icon_names[key],
                    size=20,
                    color=icon_col,
                    active_color=t.text_primary if not is_active else t.accent,
                    theme=t,
                )
            )
            if btn.styleSheet():
                btn.setStyleSheet("")
            _repolish(btn)
