"""Parameterized Qt Style Sheet (QSS) builder for light and dark themes."""

from __future__ import annotations

from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens

from .tokens import (
    LIGHT_TOKENS,
    resolve_theme_tokens,
)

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
