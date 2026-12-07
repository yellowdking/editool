"""Design tokens, QSS stylesheet builder, and ThemeManager facade (``ui.themes``)."""

from __future__ import annotations

from inkflow_pdf.ui.themes.tokens import (
    DARK_TOKENS,
    LIGHT_TOKENS,
    MONO_FONT_CSS,
    MONO_FONT_FAMILIES,
    UI_FONT_CSS,
    UI_FONT_FAMILIES,
    _pick_installed_family,
    detect_system_dark_mode,
    get_mono_font,
    get_tokens,
    get_ui_font,
    resolve_theme_tokens,
    ui_pt,
)
from inkflow_pdf.ui.themes.stylesheet import (
    _STYLESHEET_CACHE,
    build_stylesheet,
)
from inkflow_pdf.ui.themes.manager import (
    ThemeManager,
    _ACTIVE_THEME_MANAGER,
    _apply_app_palette,
    _apply_stylesheet_to_managed_window,
    get_theme_manager,
)

__all__ = [
    "DARK_TOKENS",
    "LIGHT_TOKENS",
    "MONO_FONT_CSS",
    "MONO_FONT_FAMILIES",
    "ThemeManager",
    "UI_FONT_CSS",
    "UI_FONT_FAMILIES",
    "build_stylesheet",
    "detect_system_dark_mode",
    "get_mono_font",
    "get_theme_manager",
    "get_tokens",
    "get_ui_font",
    "resolve_theme_tokens",
    "ui_pt",
]
