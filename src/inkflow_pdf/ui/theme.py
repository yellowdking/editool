"""Dual-theme design system for InkFlow PDF (墨转 PDF).

Implements two monochrome-first themes with surgical periwinkle accents:
- **Paper Monochrome (Light)**: ``#FAFAFA`` canvas, ``#FFFFFF`` surfaces,
  ``#18181B`` ink-black primary CTA.
- **Obsidian Graphite (Dark)**: ``#111216`` canvas, ``#16181D`` surfaces,
  ``#F4F4F5`` ivory primary CTA.
- **System**: Automatic Windows dark/light theme detection via registry
  (``AppsUseLightTheme``), falling back safely to Light on non-Windows.
"""

from __future__ import annotations

import sys
import weakref
from typing import Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontDatabase, QGuiApplication, QPalette
from PySide6.QtWidgets import QApplication, QWidget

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
    return DARK_TOKENS if detect_system_dark_mode() else LIGHT_TOKENS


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


_STYLESHEET_CACHE: dict[ThemeTokens, str] = {}


def build_stylesheet(tokens: ThemeTokens | ThemeMode | str = LIGHT_TOKENS) -> str:
    """Build complete minimal, high-DPI-safe Qt6 QSS for Paper Monochrome / Obsidian Graphite."""
    t = resolve_theme_tokens(tokens)
    cached = _STYLESHEET_CACHE.get(t)
    if cached is not None:
        return cached
    qss = f"""
/* ===== Global ===== */
QMainWindow, QDialog {{
    background-color: {t.bg_canvas};
    color: {t.text_primary};
    font-family: {t.font_ui};
    font-size: 13px;
}}

QWidget {{
    color: {t.text_primary};
    font-family: {t.font_ui};
    font-size: 13px;
}}

QLabel {{
    background: transparent;
}}

QLabel[role="display"] {{
    font-size: 20px;
    font-weight: 700;
    color: {t.text_primary};
}}

QLabel[role="title"], QLabel[role="page-title"] {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
}}

QLabel[role="section"] {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
}}

QLabel[role="subtitle"] {{
    font-size: 12px;
    color: {t.text_secondary};
}}

QLabel[role="muted"] {{
    font-size: 12px;
    color: {t.text_muted};
}}

QLabel[role="micro"] {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_muted};
}}

QLabel[mono="true"], QLineEdit[mono="true"], QPlainTextEdit[mono="true"] {{
    font-family: {t.font_mono};
}}

/* ===== Semantic Status Badges ===== */
QLabel[statusBadge="true"] {{
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 11px;
    font-weight: 600;
    background-color: {t.bg_elevated};
    color: {t.text_secondary};
    border: 1px solid {t.border};
}}

QLabel[statusBadge="true"][tone="ok"],
QLabel[statusBadge="true"][tone="success"] {{
    background-color: {t.badge_ok_bg};
    color: {t.badge_ok_fg};
    border: 1px solid {t.badge_ok_border};
}}

QLabel[statusBadge="true"][tone="warn"],
QLabel[statusBadge="true"][tone="warning"] {{
    background-color: {t.badge_warn_bg};
    color: {t.badge_warn_fg};
    border: 1px solid {t.badge_warn_border};
}}

QLabel[statusBadge="true"][tone="err"],
QLabel[statusBadge="true"][tone="error"],
QLabel[statusBadge="true"][tone="danger"] {{
    background-color: {t.badge_err_bg};
    color: {t.badge_err_fg};
    border: 1px solid {t.badge_err_border};
}}

QLabel[statusBadge="true"][tone="info"],
QLabel[statusBadge="true"][tone="accent"] {{
    background-color: {t.badge_info_bg};
    color: {t.badge_info_fg};
    border: 1px solid {t.badge_info_border};
}}

QLabel[statusBadge="true"][tone="neutral"],
QLabel[statusBadge="true"][tone="muted"] {{
    background-color: {t.bg_elevated};
    color: {t.text_secondary};
    border: 1px solid {t.border};
}}

QLabel[statusBadge="true"][clickable="true"][tone="info"]:hover {{
    background-color: {t.accent_soft};
    color: {t.accent};
    border: 1px solid {t.accent};
}}

QLabel[statusBadge="true"][clickable="true"][tone="warn"]:hover {{
    border: 1px solid {t.badge_warn_fg};
}}

QLabel[statusBadge="true"][clickable="true"][tone="err"]:hover {{
    border: 1px solid {t.badge_err_fg};
}}

QLabel[statusBadge="true"][clickable="true"][tone="neutral"]:hover,
QLabel[statusBadge="true"][clickable="true"][tone="muted"]:hover {{
    background-color: {t.bg_hover};
    color: {t.text_primary};
    border: 1px solid {t.border_strong};
}}

/* ===== Sidebar & Shell Navigation ===== */
QFrame#Sidebar {{
    background-color: {t.bg_sidebar};
    border: none;
    border-right: 1px solid {t.border};
}}

QLabel#AppBrandTitle {{
    font-size: 14px;
    font-weight: 700;
    color: {t.text_primary};
}}

QLabel#AppBrandSub {{
    font-size: 11px;
    color: {t.text_muted};
}}

QFrame#SidebarDivider, QFrame[divider="horizontal"] {{
    background-color: {t.border};
    max-height: 1px;
    min-height: 1px;
    border: none;
}}

QFrame[divider="vertical"] {{
    background-color: {t.border};
    max-width: 1px;
    min-width: 1px;
    border: none;
}}

QPushButton[nav="true"] {{
    text-align: left;
    padding: 7px 11px;
    border-radius: 7px;
    border: 1px solid transparent;
    background-color: transparent;
    color: {t.text_secondary};
    font-size: 13px;
    font-weight: 500;
    min-height: 22px;
}}

QPushButton[nav="true"]:hover {{
    background-color: {t.bg_hover};
    color: {t.text_primary};
}}

QPushButton[nav="true"]:checked {{
    background-color: {t.bg_selected};
    color: {t.text_primary};
    font-weight: 600;
}}

/* ===== Page Headers & Action Bars ===== */
QFrame#PageHeaderBar, QWidget#PageHeaderBar {{
    background-color: {t.bg_canvas};
    border: none;
    border-bottom: 1px solid {t.border};
}}

QFrame[actionBar="true"] {{
    background-color: {t.bg_surface};
    border: none;
    border-top: 1px solid {t.border};
}}

QFrame[summaryStrip="true"] {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border_subtle};
    border-radius: 8px;
}}

/* ===== Cards & Containers ===== */
QFrame[card="true"] {{
    background-color: {t.bg_surface};
    border: 1px solid {t.border};
    border-radius: 10px;
}}

QFrame[card="true"][elevated="true"] {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border};
    border-radius: 10px;
}}

QFrame[card="true"][interactive="true"]:hover {{
    border-color: {t.border_strong};
}}

/* ===== Collapsible Section ===== */
QFrame[collapsible="true"] {{
    background-color: {t.bg_surface};
    border: 1px solid {t.border};
    border-radius: 10px;
}}

QPushButton[collapsibleHeader="true"] {{
    background-color: transparent;
    border: none;
    border-radius: 8px;
    padding: 8px 12px;
    text-align: left;
    color: {t.text_primary};
    font-size: 13px;
    font-weight: 600;
    min-height: 22px;
}}

QPushButton[collapsibleHeader="true"]:hover {{
    background-color: {t.bg_hover};
}}

/* ===== Empty State & Drop Zone ===== */
QFrame#EmptyStateIconWell {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border};
    border-radius: 24px;
}}

QFrame#DropZone {{
    background-color: {t.bg_surface};
    border: 1.5px dashed {t.border_strong};
    border-radius: 12px;
}}

QFrame#DropZone[compact="true"] {{
    background-color: {t.bg_surface};
    border: 1px dashed {t.border_strong};
    border-radius: 9px;
}}

QFrame#DropZone[dragActive="true"] {{
    background-color: {t.accent_soft};
    border: 1.5px dashed {t.accent};
}}

/* ===== Segmented Control ===== */
QFrame[segmented="true"] {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border};
    border-radius: 8px;
    padding: 2px;
}}

QPushButton[segment="true"] {{
    background-color: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 4px 11px;
    font-size: 12px;
    font-weight: 500;
    min-height: 22px;
}}

QPushButton[segment="true"]:hover {{
    color: {t.text_primary};
    background-color: transparent;
    border-color: transparent;
}}

QPushButton[segment="true"]:checked {{
    background-color: transparent;
    color: {t.text_primary};
    border: 1px solid transparent;
    font-weight: 600;
}}

/* ===== Workbench Page ===== */
QWidget#WorkbenchPage, QWidget#WorkbenchLeftPane {{
    background-color: {t.bg_canvas};
}}

QFrame#QueueCompactToolbar QPushButton[variant="ghost"] {{
    padding: 3px 6px;
}}

QFrame#WorkbenchRightPane {{
    background-color: {t.bg_surface};
    border-left: 1px solid {t.border};
}}

QFrame#QueueListContainer {{
    background: transparent;
    border: none;
}}

QFrame#QueueListContainer[dragHover="true"] {{
    background-color: {t.accent_soft};
    border: 1.5px dashed {t.accent};
    border-radius: 10px;
}}

/* ===== Buttons (QPushButton & QToolButton) ===== */
QPushButton, QToolButton {{
    background-color: {t.bg_surface};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 7px;
    padding: 5px 12px;
    font-weight: 500;
    min-height: 22px;
}}

QPushButton:hover, QToolButton:hover {{
    background-color: {t.bg_hover};
    border-color: {t.border_strong};
}}

QPushButton:pressed, QToolButton:pressed {{
    background-color: {t.bg_selected};
}}

QPushButton:disabled, QToolButton:disabled {{
    color: {t.btn_disabled_fg};
    background-color: {t.btn_disabled_bg};
    border-color: {t.btn_disabled_border};
}}

QPushButton:focus, QToolButton:focus {{
    border-color: {t.accent};
}}

/* Monochrome Ink (Light) / Ivory (Dark) Primary CTA */
QPushButton[variant="primary"], QToolButton[variant="primary"] {{
    background-color: {t.cta_bg};
    color: {t.cta_fg};
    border: 1px solid {t.cta_bg};
    font-weight: 600;
}}

QPushButton[variant="primary"]:hover, QToolButton[variant="primary"]:hover {{
    background-color: {t.cta_hover};
    border-color: {t.cta_hover};
}}

QPushButton[variant="primary"]:pressed, QToolButton[variant="primary"]:pressed {{
    background-color: {t.cta_pressed};
    border-color: {t.cta_pressed};
}}

QPushButton[variant="primary"]:disabled, QToolButton[variant="primary"]:disabled {{
    background-color: {t.btn_disabled_bg};
    border-color: {t.btn_disabled_border};
    color: {t.btn_disabled_fg};
}}

/* Accent Button */
QPushButton[variant="accent"], QToolButton[variant="accent"] {{
    background-color: {t.accent};
    color: #FFFFFF;
    border: 1px solid {t.accent};
    font-weight: 600;
}}

QPushButton[variant="accent"]:hover, QToolButton[variant="accent"]:hover {{
    background-color: {t.accent_hover};
    border-color: {t.accent_hover};
}}

QPushButton[variant="accent"]:pressed, QToolButton[variant="accent"]:pressed {{
    background-color: {t.accent_pressed};
    border-color: {t.accent_pressed};
}}

/* Danger Button */
QPushButton[variant="danger"], QToolButton[variant="danger"] {{
    background-color: {t.danger_bg};
    color: {t.danger_fg};
    border: 1px solid {t.danger_bg};
    font-weight: 600;
}}

QPushButton[variant="danger"]:hover, QToolButton[variant="danger"]:hover {{
    background-color: {t.danger_hover};
    border-color: {t.danger_hover};
}}

QPushButton[variant="danger-outline"], QToolButton[variant="danger-outline"] {{
    background-color: transparent;
    color: {t.badge_err_fg};
    border: 1px solid {t.badge_err_border};
    font-weight: 600;
}}

QPushButton[variant="danger-outline"]:hover, QToolButton[variant="danger-outline"]:hover {{
    background-color: {t.badge_err_bg};
    border-color: {t.badge_err_fg};
}}

/* Ghost & Outline Buttons */
QPushButton[variant="ghost"], QToolButton[variant="ghost"] {{
    background-color: transparent;
    border: 1px solid transparent;
    color: {t.text_secondary};
}}

QPushButton[variant="ghost"]:hover, QToolButton[variant="ghost"]:hover {{
    background-color: {t.bg_hover};
    color: {t.text_primary};
    border-color: transparent;
}}

QPushButton[variant="ghost"]:disabled, QToolButton[variant="ghost"]:disabled {{
    background-color: transparent;
    border-color: transparent;
    color: {t.btn_disabled_fg};
}}

QPushButton[variant="outline"], QToolButton[variant="outline"] {{
    background-color: transparent;
    border: 1px solid {t.border_strong};
    color: {t.text_primary};
    font-weight: 600;
}}

QPushButton[variant="outline"]:hover, QToolButton[variant="outline"]:hover {{
    background-color: {t.bg_hover};
    border-color: {t.text_secondary};
}}

QPushButton[size="sm"], QPushButton[compact="true"],
QToolButton[size="sm"], QToolButton[compact="true"] {{
    padding: 3px 9px;
    font-size: 12px;
    min-height: 20px;
}}

QPushButton[iconOnly="true"], QToolButton[iconOnly="true"],
QToolButton[iconButton="true"] {{
    padding: 4px;
    min-width: 26px;
    min-height: 26px;
    border-radius: 6px;
}}

/* ===== Inputs (Indicators & arrows painted by AppProxyStyle) ===== */
QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QComboBox {{
    background-color: {t.bg_input};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 7px;
    padding: 4px 10px;
    selection-background-color: {t.accent};
    selection-color: #FFFFFF;
}}

QLineEdit {{
    padding: 4px 10px;
    min-height: 24px;
}}

QSpinBox, QComboBox {{
    min-height: 24px;
    padding-right: 14px;
}}

QComboBox {{
    padding-right: 28px;
}}

QComboBox::drop-down {{
    subcontrol-origin: padding;
    subcontrol-position: top right;
    width: 26px;
    border: none;
    background: transparent;
}}

QComboBox::down-arrow {{
    width: 0px;
    height: 0px;
    border: none;
    image: none;
}}

QLineEdit:hover, QPlainTextEdit:hover, QTextEdit:hover, QSpinBox:hover, QComboBox:hover {{
    border-color: {t.border_strong};
}}

QLineEdit:focus, QPlainTextEdit:focus, QTextEdit:focus, QSpinBox:focus, QComboBox:focus {{
    border: 1px solid {t.accent};
}}

QLineEdit:disabled, QPlainTextEdit:disabled, QTextEdit:disabled, QSpinBox:disabled, QComboBox:disabled {{
    background-color: {t.bg_elevated};
    color: {t.btn_disabled_fg};
    border-color: {t.border_subtle};
}}

QComboBox QAbstractItemView {{
    background-color: {t.bg_surface};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 7px;
    padding: 3px;
    selection-background-color: {t.bg_selected};
    selection-color: {t.text_primary};
    outline: none;
}}

/* ===== CheckBox & RadioButton ===== */
QCheckBox, QRadioButton {{
    spacing: 8px;
    color: {t.text_primary};
    background: transparent;
}}

QCheckBox:disabled, QRadioButton:disabled {{
    color: {t.btn_disabled_fg};
}}

/* ===== Tabs ===== */
QTabWidget::pane {{
    border: 1px solid {t.border};
    border-radius: 8px;
    background-color: {t.bg_surface};
    top: -1px;
}}

QTabWidget[borderless="true"]::pane {{
    border: none;
    background-color: transparent;
    top: 0px;
}}

QTabBar::tab {{
    background-color: transparent;
    color: {t.text_secondary};
    padding: 7px 14px;
    border: none;
    border-bottom: 2px solid transparent;
    font-size: 13px;
    font-weight: 500;
    margin-right: 2px;
}}

QTabBar::tab:hover {{
    color: {t.text_primary};
    background-color: {t.bg_hover};
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}}

QTabBar::tab:selected {{
    color: {t.text_primary};
    border-bottom: 2px solid {t.accent};
    font-weight: 600;
}}

/* ===== Lists & Tables ===== */
QListWidget, QListView {{
    background-color: {t.bg_surface};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 9px;
    padding: 4px;
    outline: none;
}}

QListView[frameless="true"], QListWidget[frameless="true"] {{
    background-color: transparent;
    border: none;
    padding: 0px;
}}

QTableView, QTableWidget, QTreeView, QTreeWidget {{
    background-color: {t.bg_surface};
    alternate-background-color: {t.bg_canvas};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 9px;
    gridline-color: transparent;
    selection-background-color: {t.bg_selected};
    selection-color: {t.text_primary};
    outline: none;
}}

QHeaderView {{
    background-color: {t.bg_elevated};
    border: none;
}}

QHeaderView::section {{
    background-color: {t.bg_elevated};
    color: {t.text_secondary};
    border: none;
    border-right: 1px solid {t.border_subtle};
    border-bottom: 1px solid {t.border};
    padding: 6px 10px;
    font-weight: 600;
    font-size: 12px;
}}

QHeaderView::section:last {{
    border-right: none;
}}

/* ===== Progress Bar ===== */
QProgressBar {{
    background-color: {t.progress_track};
    border: none;
    border-radius: 4px;
    text-align: center;
    min-height: 7px;
    max-height: 10px;
    color: transparent;
}}

QProgressBar::chunk {{
    background-color: {t.progress_fill};
    border-radius: 4px;
}}

/* ===== Banners & Toasts ===== */
QFrame[banner="true"] {{
    background-color: {t.bg_surface};
    border: 1px solid {t.border};
    border-radius: 8px;
}}

QFrame[banner="true"][tone="info"] {{
    background-color: {t.badge_info_bg};
    border-color: {t.badge_info_border};
}}

QFrame[banner="true"][tone="ok"],
QFrame[banner="true"][tone="success"] {{
    background-color: {t.badge_ok_bg};
    border-color: {t.badge_ok_border};
}}

QFrame[banner="true"][tone="warn"],
QFrame[banner="true"][tone="warning"] {{
    background-color: {t.badge_warn_bg};
    border-color: {t.badge_warn_border};
}}

QFrame[banner="true"][tone="err"],
QFrame[banner="true"][tone="error"] {{
    background-color: {t.badge_err_bg};
    border-color: {t.badge_err_border};
}}

/* ===== Scroll Area & Slim Scrollbars ===== */
QScrollArea {{
    background-color: {t.bg_canvas};
    border: none;
}}

QScrollArea > QWidget#qt_scrollarea_viewport,
QScrollArea > QWidget > QWidget {{
    background-color: {t.bg_canvas};
}}

QAbstractScrollArea::corner {{
    background-color: {t.bg_canvas};
    border: none;
}}

QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 2px;
}}

QScrollBar::handle:vertical {{
    background: {t.scrollbar_rest};
    min-height: 28px;
    border-radius: 3px;
    margin: 0px 2px;
}}

QScrollBar::handle:vertical:hover {{
    background: {t.scrollbar_hover};
    margin: 0px 1px;
    border-radius: 4px;
}}

QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical,
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{
    background: transparent;
    height: 0px;
}}

QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 2px;
}}

QScrollBar::handle:horizontal {{
    background: {t.scrollbar_rest};
    min-width: 28px;
    border-radius: 3px;
    margin: 2px 0px;
}}

QScrollBar::handle:horizontal:hover {{
    background: {t.scrollbar_hover};
    margin: 1px 0px;
    border-radius: 4px;
}}

QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal,
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{
    background: transparent;
    width: 0px;
}}

/* ===== Menus, Splitters, StatusBar, ToolTip ===== */
QMenu {{
    background-color: {t.bg_surface};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 8px;
    padding: 4px;
}}

QMenu::item {{
    padding: 6px 24px 6px 12px;
    border-radius: 5px;
    color: {t.text_primary};
}}

QMenu::item:selected {{
    background-color: {t.bg_hover};
}}

QMenu::item:disabled {{
    color: {t.text_muted};
}}

QMenu::separator {{
    height: 1px;
    background-color: {t.border_subtle};
    margin: 4px 8px;
}}

QSplitter::handle {{
    background-color: transparent;
}}

QSplitter::handle:horizontal {{
    width: 5px;
    margin: 4px 1px;
    border-left: 1px solid {t.border_subtle};
}}

QSplitter::handle:vertical {{
    height: 5px;
    margin: 1px 4px;
    border-top: 1px solid {t.border_subtle};
}}

QSplitter::handle:hover {{
    background-color: {t.accent_soft};
    border-color: {t.accent};
}}

QStatusBar {{
    background-color: {t.bg_canvas};
    border-top: 1px solid {t.border};
    color: {t.text_secondary};
    font-size: 12px;
}}

/* ===== Navigation Rail & Hot-Path Controls ===== */
QToolButton[navRail="true"] {{
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 9px;
}}

QToolButton[navRail="true"]:hover {{
    background-color: {t.bg_hover};
}}

QToolButton[navRail="true"]:checked {{
    background-color: {t.accent_soft};
    border: 1px solid {t.accent_border};
}}

QFrame#OcrHubCmdFrame {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border};
    border-radius: 7px;
}}

QFrame[modeCard="true"] {{
    background-color: {t.bg_surface};
    border: 1px solid {t.border};
    border-radius: 9px;
}}

QFrame[modeCard="true"]:hover {{
    border-color: {t.border_strong};
}}

QFrame[modeCard="true"][selected="true"] {{
    background-color: {t.accent_soft};
    border: 1.5px solid {t.accent};
}}

QFrame[modeCard="true"][selected="true"]:hover {{
    border-color: {t.accent};
}}

QFrame#ModeCardIconWell {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border};
    border-radius: 7px;
}}

QFrame#ModeCardIconWell[selected="true"] {{
    background-color: {t.bg_surface};
    border: 1px solid {t.accent_border};
    border-radius: 7px;
}}

QPushButton[presetPill="true"] {{
    background-color: {t.bg_surface};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 8px;
    font-weight: 500;
    padding: 5px 10px;
}}

QPushButton[presetPill="true"]:hover {{
    background-color: {t.bg_hover};
    border-color: {t.border_strong};
}}

QPushButton[presetPill="true"]:checked {{
    background-color: {t.accent_soft};
    color: {t.accent};
    border: 1.5px solid {t.accent};
    font-weight: 600;
}}

QCheckBox#BodyOnlyCheckBox {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_primary};
    spacing: 6px;
}}

QCheckBox#BodyOnlyKeepTocCheckBox {{
    font-size: 12px;
    color: {t.text_secondary};
    spacing: 6px;
}}

QCheckBox#BodyOnlyKeepTocCheckBox:disabled {{
    color: {t.btn_disabled_fg};
}}

QFrame#BodyOnlySubRow {{
    background: transparent;
    border: none;
    border-left: 2px solid {t.accent_border};
    margin-left: 7px;
}}

QLineEdit#PreviewPageInput {{
    background-color: {t.bg_input};
    color: {t.text_primary};
    border: 1px solid {t.border};
    border-radius: 6px;
    padding: 0px 4px;
    min-height: 0px;
    max-height: 26px;
}}

QLineEdit#PreviewPageInput:focus {{
    border: 1px solid {t.accent};
}}

QPushButton#ZoneEditToggleBtn {{
    background-color: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 6px;
    padding: 2px 7px;
    min-height: 18px;
    font-size: 12px;
}}

QPushButton#ZoneEditToggleBtn:hover {{
    background-color: {t.bg_hover};
    color: {t.text_primary};
}}

QPushButton#ZoneEditToggleBtn:checked {{
    background-color: {t.accent_soft};
    color: {t.accent};
    border: 1px solid {t.accent_border};
    font-weight: 600;
}}

QFrame#PreviewZoneBar QPushButton {{
    background-color: transparent;
    color: {t.text_secondary};
    border: 1px solid {t.border};
    border-radius: 6px;
    padding: 2px 8px;
    min-height: 18px;
    font-size: 12px;
}}

QFrame#PreviewZoneBar QPushButton:hover {{
    background-color: {t.bg_hover};
    color: {t.text_primary};
}}

QFrame#PreviewZoneBar QPushButton:checked {{
    background-color: {t.accent_soft};
    color: {t.accent};
    border-color: {t.accent_border};
    font-weight: 600;
}}

QFrame#PreviewZoneBar QPushButton#ZoneResetBtn {{
    border-color: transparent;
}}

QFrame#PreviewZoneBar QPushButton#ZoneApplyAllBtn {{
    border-color: {t.border_strong};
    color: {t.text_primary};
    font-weight: 600;
}}

QLabel#BookRecommendLabel {{
    color: {t.badge_info_fg};
    font-size: 12px;
    font-weight: 500;
}}

QFrame#ReportMetricTile {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border_subtle};
    border-radius: 8px;
}}

QLabel[metricVal="true"] {{
    color: {t.text_primary};
    font-size: 15px;
    font-weight: 700;
}}

QFrame#RangeInputBox {{
    background-color: {t.bg_input};
    border: 1px solid {t.border};
    border-radius: 7px;
}}

QFrame#RangeInputBox[focused="true"] {{
    border: 1px solid {t.accent};
}}

QFrame#RangeInputBox[invalid="true"] {{
    border: 1.5px solid {t.badge_err_fg};
}}

QFrame#RangeInputBox[disabled="true"] {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border_subtle};
}}

QLineEdit#PerFilePageRangeEdit {{
    background: transparent;
    border: none;
    padding: 0px;
    margin: 0px;
    min-height: 0px;
    color: {t.text_primary};
}}

QLineEdit#PerFilePageRangeEdit:disabled {{
    color: {t.btn_disabled_fg};
}}

QToolButton#ClearRangeBtn {{
    background: transparent;
    border: none;
    border-radius: 4px;
    padding: 0px;
    min-width: 20px;
    min-height: 20px;
    max-width: 20px;
    max-height: 20px;
}}

QToolButton#ClearRangeBtn:hover {{
    background-color: {t.bg_hover};
}}

QFrame#DropIconWell {{
    background-color: {t.bg_elevated};
    border: 1px solid {t.border};
    border-radius: 16px;
}}

QFrame#DropIconWell[dragActive="true"] {{
    background-color: {t.accent_soft};
    border: 1px solid {t.accent};
    border-radius: 16px;
}}

QLabel#DropTitleLabel {{
    font-size: 15px;
    font-weight: 600;
    color: {t.text_primary};
}}

QToolTip {{
    background-color: {t.bg_surface};
    color: {t.text_primary};
    border: 1px solid {t.border_strong};
    border-radius: 6px;
    padding: 5px 9px;
    font-size: 12px;
}}
"""
    _STYLESHEET_CACHE[t] = qss
    return qss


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
