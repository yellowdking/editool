"""Light/dark design tokens, system dark-mode detector, and cross-platform UI font helpers."""

from __future__ import annotations

import sys

from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal

from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QPalette

from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens

UI_FONT_FAMILIES: tuple[str, ...] = (
    ".AppleSystemUIFont",
    "PingFang SC",
    "Heiti SC",
    "Songti SC",
    "Hiragino Sans GB",
    "Segoe UI Variable Text",
    "Segoe UI",
    "Microsoft YaHei UI",
)

MONO_FONT_FAMILIES: tuple[str, ...] = (
    "Menlo",
    "Monaco",
    "Cascadia Mono",
    "Consolas",
    "JetBrains Mono",
    "Courier New",
)

UI_FONT_CSS: str = (
    '.AppleSystemUIFont, -apple-system, "PingFang SC", "Heiti SC", "Songti SC", '
    '"Hiragino Sans GB", "Segoe UI Variable Text", "Segoe UI", "Microsoft YaHei UI", sans-serif'
)
MONO_FONT_CSS: str = '"Menlo", "Monaco", "Cascadia Mono", "Consolas", monospace'


LIGHT_TOKENS = ThemeTokens(
    name="light",
    is_dark=False,
    # Surface hierarchy (Paper Monochrome)
    bg_canvas="#FAFAFA",
    bg_surface="#FFFFFF",
    bg_elevated="#F4F4F5",
    bg_hover="#EFEFF1",
    bg_sidebar="#F5F5F6",
    bg_input="#FFFFFF",
    bg_selected="#EBECEF",
    # Borders
    border="#E4E4E7",
    border_subtle="#EFEFF2",
    border_strong="#D4D4D8",
    # Typography
    text_primary="#09090B",
    text_secondary="#52525B",
    text_muted="#8A8A94",
    # Accent (surgical periwinkle)
    accent="#5E6AD2",
    accent_hover="#4F5BC4",
    accent_pressed="#434EB3",
    accent_soft="#EFF0FC",
    accent_border="#C7CCF4",
    # Primary CTA (Ink Black)
    cta_bg="#18181B",
    cta_fg="#FFFFFF",
    cta_hover="#27272A",
    cta_pressed="#09090B",
    # Semantic badges
    badge_ok_bg="#F0FDF4",
    badge_ok_fg="#15803D",
    badge_ok_border="#BBF7D0",
    badge_warn_bg="#FFFBEB",
    badge_warn_fg="#B45309",
    badge_warn_border="#FDE68A",
    badge_err_bg="#FEF2F2",
    badge_err_fg="#B91C1C",
    badge_err_border="#FECACA",
    badge_info_bg="#EFF0FC",
    badge_info_fg="#4F5BC4",
    badge_info_border="#C7CCF4",
    # Progress
    progress_track="#E8E8EC",
    progress_fill="#5E6AD2",
    # Destructive action
    danger_bg="#DC2626",
    danger_hover="#B91C1C",
    danger_fg="#FFFFFF",
    # Disabled & scrollbars
    btn_disabled_bg="#F4F4F5",
    btn_disabled_border="#E4E4E7",
    btn_disabled_fg="#A1A1AA",
    scrollbar_rest="#D4D4D8",
    scrollbar_hover="#A1A1AA",
    # Icons
    icon_default="#52525B",
    icon_hover="#09090B",
    icon_muted="#A1A1AA",
    # Native Win11 DWM chrome
    win32_caption="#FAFAFA",
    win32_border="#E4E4E7",
    # Fonts
    font_ui=UI_FONT_CSS,
    font_mono=MONO_FONT_CSS,
)


DARK_TOKENS = ThemeTokens(
    name="dark",
    is_dark=True,
    # Surface hierarchy (Obsidian Graphite)
    bg_canvas="#111216",
    bg_surface="#16181D",
    bg_elevated="#1C1F26",
    bg_hover="#22252E",
    bg_sidebar="#0E0F12",
    bg_input="#0E0F12",
    bg_selected="#242838",
    # Borders
    border="#262933",
    border_subtle="#1E2028",
    border_strong="#363A47",
    # Typography
    text_primary="#F4F4F5",
    text_secondary="#A1A1AA",
    text_muted="#71717A",
    # Accent (surgical periwinkle)
    accent="#7C86E8",
    accent_hover="#929BF0",
    accent_pressed="#6772DE",
    accent_soft="#1D2038",
    accent_border="#343A68",
    # Primary CTA (Ivory)
    cta_bg="#F4F4F5",
    cta_fg="#09090B",
    cta_hover="#FFFFFF",
    cta_pressed="#E4E4E7",
    # Semantic badges
    badge_ok_bg="#102419",
    badge_ok_fg="#4ADE80",
    badge_ok_border="#1B432C",
    badge_warn_bg="#261E0F",
    badge_warn_fg="#FBBF24",
    badge_warn_border="#473616",
    badge_err_bg="#2A1318",
    badge_err_fg="#FB7185",
    badge_err_border="#4E1F29",
    badge_info_bg="#1D2038",
    badge_info_fg="#929BF0",
    badge_info_border="#343A68",
    # Progress
    progress_track="#232630",
    progress_fill="#7C86E8",
    # Destructive action
    danger_bg="#DC2626",
    danger_hover="#EF4444",
    danger_fg="#FFFFFF",
    # Disabled & scrollbars
    btn_disabled_bg="#1C1F26",
    btn_disabled_border="#262933",
    btn_disabled_fg="#52525B",
    scrollbar_rest="#2E313D",
    scrollbar_hover="#4B5062",
    # Icons
    icon_default="#A1A1AA",
    icon_hover="#F4F4F5",
    icon_muted="#52525B",
    # Native Win11 DWM chrome
    win32_caption="#0E0F12",
    win32_border="#262933",
    # Fonts
    font_ui=UI_FONT_CSS,
    font_mono=MONO_FONT_CSS,
)


def detect_system_dark_mode() -> bool:
    """Detect OS dark mode (Windows registry or macOS Qt styleHints; safe fallback: False)."""
    if sys.platform == "darwin":
        try:
            if QGuiApplication.instance() is not None:
                return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
        except Exception:
            pass
        return False
    if sys.platform != "win32":
        return False
    try:
        import winreg

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
            return int(value) == 0
    except Exception:
        return False


def resolve_theme_tokens(mode: ThemeMode | str | ThemeTokens) -> ThemeTokens:
    """Resolve a ``ThemeMode``, theme string, or ``ThemeTokens`` into concrete tokens."""
    if isinstance(mode, ThemeTokens):
        return mode
    parsed = ThemeMode.from_value(mode)
    if parsed == ThemeMode.DARK:
        return DARK_TOKENS
    if parsed == ThemeMode.LIGHT:
        return LIGHT_TOKENS
    return DARK_TOKENS if getattr(sys.modules.get('inkflow_pdf.ui.theme'), 'detect_system_dark_mode', detect_system_dark_mode)() else LIGHT_TOKENS


def get_tokens(theme: ThemeMode | str | ThemeTokens = ThemeMode.LIGHT) -> ThemeTokens:
    """Alias for ``resolve_theme_tokens``."""
    return resolve_theme_tokens(theme)


def _pick_installed_family(candidates: tuple[str, ...], fallback: str) -> str:
    try:
        available = set(QFontDatabase.families())
        for name in candidates:
            if name in available:
                return name
    except Exception:
        pass
    return fallback


def ui_pt(point_size: float) -> float:
    """Scale 96-DPI point sizes to match physical pixel size on macOS 72-DPI logical screens."""
    if sys.platform == "darwin":
        return round(float(point_size) * (96.0 / 72.0), 2)
    return float(point_size)


def get_ui_font(
    point_size: float = 9.5,
    weight: Optional[QFont.Weight] = None,
) -> QFont:
    """Return UI sans font prioritizing native macOS/Windows system UI & CJK families."""
    fallback = "PingFang SC" if sys.platform == "darwin" else "Microsoft YaHei UI"
    primary = _pick_installed_family(UI_FONT_FAMILIES, fallback)
    font = QFont(primary)
    font.setFamilies(list(UI_FONT_FAMILIES))
    font.setPointSizeF(point_size)
    if weight is not None:
        font.setWeight(weight)
    return font


def get_mono_font(
    point_size: float = 9.5,
    weight: Optional[QFont.Weight] = None,
) -> QFont:
    """Return crisp monospace font (SF Mono/Menlo on macOS, Cascadia Mono/Consolas on Windows)."""
    fallback = "Menlo" if sys.platform == "darwin" else "Consolas"
    primary = _pick_installed_family(MONO_FONT_FAMILIES, fallback)
    font = QFont(primary)
    font.setFamilies(list(MONO_FONT_FAMILIES))
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setFixedPitch(True)
    font.setPointSizeF(point_size)
    if weight is not None:
        font.setWeight(weight)
    return font
