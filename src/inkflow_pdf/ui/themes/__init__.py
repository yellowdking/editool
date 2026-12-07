"""Design tokens, QSS stylesheet builder, and ThemeManager facade (``ui.themes``)."""

from __future__ import annotations

from .tokens import (
    DARK_TOKENS,
    LIGHT_TOKENS,
    MONO_FONT_CSS,
    MONO_FONT_FAMILIES,
    UI_FONT_CSS,
    UI_FONT_FAMILIES,
    detect_system_dark_mode,
    get_mono_font,
    get_tokens,
    get_ui_font,
    resolve_theme_tokens,
    ui_pt,
)
from .stylesheet import (
    build_stylesheet,
)
from .manager import (
    ThemeManager,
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
