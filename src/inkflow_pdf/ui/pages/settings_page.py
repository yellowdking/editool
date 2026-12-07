"""Preferences & offline OCR configuration page backed by ``ConfigManager``."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
from typing import Any, Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf import __version__
from inkflow_pdf.core.config import (
    VALID_AFTER_CONVERT_ACTIONS,
    AppConfig,
    ConfigManager,
)
from inkflow_pdf.core.fs_utils import (
    get_app_data_dir,
    is_portable_mode,
    set_portable_mode,
)
from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertMode,
    OCRProvider,
    PresetId,
    normalize_ocr_model,
)
from inkflow_pdf.core.presets import list_presets
from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_brand_pixmap, get_icon
from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens
from inkflow_pdf.ui.widgets.common import (
    BannerWidget,
    CardFrame,
    Divider,
    PageHeaderBar,
    SegmentedControl,
    StatusBadge,
)

APP_NAME = "EdiTool"
APP_SUBTITLE = "PDF 转 Word"

_LANG_FRIENDLY_NAMES: dict[str, str] = {
    "zh-hans-cn": "简体中文",
    "zh-hans": "简体中文",
    "zh-cn": "简体中文",
    "zh-sg": "简体中文",
    "zh-hant-tw": "繁体中文",
    "zh-hant-hk": "繁体中文",
    "zh-hant": "繁体中文",
    "zh-tw": "繁体中文",
    "zh-hk": "繁体中文",
    "en-us": "英语",
    "en-gb": "英语",
    "en": "英语",
    "ja": "日语",
    "ja-jp": "日语",
    "ko": "韩语",
    "ko-kr": "韩语",
    "system-profile": "系统默认",
}

_OCR_MISSING_CN_HINT = "未安装中文识别语言包"
_OCR_UNAVAILABLE_HINT = "未检测到本地识别语言包"
_NEURAL_MISSING_HINT = "内置识别模型未就绪"


@dataclass
class OcrStatusInfo:
    """Snapshot of local offline OCR availability."""

    available: bool = False
    has_chinese: bool = False
    languages: list[str] = field(default_factory=list)
    reason: str = ""


def probe_neural_ocr_status(tier: str = "accurate") -> OcrStatusInfo:
    """Lightweight offline check of bundled neural OCR model files."""
    try:
        from inkflow_pdf.engine.ocr.neural_ocr import NeuralOCRBackend

        backend = NeuralOCRBackend(model=tier)
        try:
            avail = bool(backend.is_available())
            langs = list(backend.available_languages()) if avail else []
            reason = "" if avail else (backend.unavailable_reason() or _NEURAL_MISSING_HINT)
        finally:
            backend.close()
        return OcrStatusInfo(
            available=avail,
            has_chinese=avail,
            languages=langs,
            reason=reason,
        )
    except Exception:
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_NEURAL_MISSING_HINT,
        )


def probe_winrt_ocr_status() -> OcrStatusInfo:
    """Lightweight read-only probe of OS system OCR language packs (Vision / WinRT)."""
    if sys.platform == "darwin":
        try:
            from inkflow_pdf.engine.ocr.vision_ocr import VisionOCRBackend

            backend = VisionOCRBackend()
            try:
                avail = bool(backend.is_available())
                langs = (
                    list(backend.available_languages())
                    if hasattr(backend, "available_languages")
                    else (["zh-Hans", "zh-Hant", "en-US"] if avail else [])
                )
            finally:
                if hasattr(backend, "close"):
                    backend.close()
            has_cn = any(t.lower().startswith("zh") for t in langs)
            if avail:
                return OcrStatusInfo(
                    available=True,
                    has_chinese=has_cn,
                    languages=langs,
                    reason="" if has_cn else _OCR_MISSING_CN_HINT,
                )
        except Exception:
            pass
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )
    if sys.platform != "win32":
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )
    try:
        from winrt.windows.media.ocr import OcrEngine

        langs = []
        for lang_obj in OcrEngine.available_recognizer_languages:
            tag = str(getattr(lang_obj, "language_tag", "") or "").strip()
            if not tag:
                continue
            try:
                if OcrEngine.is_language_supported(lang_obj):
                    langs.append(tag)
            except Exception:
                langs.append(tag)

        has_cn = any(t.lower().startswith("zh") for t in langs)
        if langs:
            return OcrStatusInfo(
                available=True,
                has_chinese=has_cn,
                languages=langs,
                reason="" if has_cn else _OCR_MISSING_CN_HINT,
            )

        try:
            if OcrEngine.try_create_from_user_profile_languages() is not None:
                return OcrStatusInfo(
                    available=True,
                    has_chinese=False,
                    languages=["system-profile"],
                    reason=_OCR_MISSING_CN_HINT,
                )
        except Exception:
            pass

        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )
    except Exception:
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )


def _current_tokens(theme: Optional[ThemeTokens | ThemeMode | str] = None) -> ThemeTokens:
    if theme is not None:
        return resolve_theme_tokens(theme)
    mgr = get_theme_manager()
    if mgr is not None:
        return mgr.tokens
    return resolve_theme_tokens(ThemeMode.LIGHT)


def _format_lang_tag(tag: str) -> str:
    norm = str(tag or "").strip().lower()
    if not norm:
        return ""
    if norm in _LANG_FRIENDLY_NAMES:
        return _LANG_FRIENDLY_NAMES[norm]
    if norm.startswith(("zh-hant", "zh-tw", "zh-hk", "zh-mo")):
        return "繁体中文"
    if norm.startswith("zh"):
        return "简体中文"
    if norm.startswith("en"):
        return "英语"
    if norm.startswith("ja"):
        return "日语"
    if norm.startswith("ko"):
        return "韩语"
    if norm.startswith("fr"):
        return "法语"
    if norm.startswith("de"):
        return "德语"
    if norm.startswith("es"):
        return "西班牙语"
    if norm.startswith("ru"):
        return "俄语"
    return "其他语言"


def _resolve_ocr_segment_key(provider: Any, model: Any) -> str:
    prov_val = str(getattr(provider, "value", provider) or "neural").strip().lower()
    if prov_val in ("local", "system", "winrt", "vision"):
        return "local"
    return "fast" if normalize_ocr_model(model) == "fast" else "accurate"


class SettingsPage(QWidget):
    """Scrollable card-based settings page synced with ``ConfigManager``."""

    config_changed = Signal(object)  # AppConfig
    theme_mode_changed = Signal(object)  # ThemeMode
    max_workers_changed = Signal(int)
    after_convert_action_changed = Signal(str)
    portable_mode_changed = Signal(bool, str)
    toast_requested = Signal(str, str)
    open_data_dir_requested = Signal(str)

    def __init__(
        self,
        config_manager: Optional[ConfigManager] = None,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        probe_ocr_on_init: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config_manager = config_manager or ConfigManager()
        self._tokens = _current_tokens(theme)
        self._loading = False
        self._ocr_status = OcrStatusInfo()
        self._ocr_status_checked = False

        self._build_ui()
        self.load_from_config(self._config_manager.config)
        self.refresh_portable_status()
        if probe_ocr_on_init:
            self.refresh_ocr_status()

    @property
    def config_manager(self) -> ConfigManager:
        return self._config_manager

    @property
    def ocr_status(self) -> OcrStatusInfo:
        return self._ocr_status

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._header = PageHeaderBar(
            "设置",
            subtitle="",
            parent=self,
        )
        root.addWidget(self._header)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        self._scroll_host = QWidget(self._scroll)
        self._scroll_host.setObjectName("SettingsScrollHost")
        self._scroll_host.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._scroll_host.setAutoFillBackground(True)
        outer_row = QHBoxLayout(self._scroll_host)
        outer_row.setContentsMargins(24, 18, 24, 24)
        outer_row.setSpacing(0)

        self._cards_container = QWidget(self._scroll_host)
        self._cards_container.setObjectName("SettingsCardsContainer")
        self._cards_container.setMaximumWidth(860)
        self._cards_container.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )

        col = QVBoxLayout(self._cards_container)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(14)

        self._cards: list[CardFrame] = [
            self._build_appearance_card(col, self._cards_container),
            self._build_defaults_card(col, self._cards_container),
            self._build_performance_card(col, self._cards_container),
            self._build_ocr_card(col, self._cards_container),
            self._build_storage_about_card(col, self._cards_container),
        ]
        col.addStretch(1)

        outer_row.addWidget(self._cards_container, 1)
        outer_row.addStretch(0)

        self._scroll.setWidget(self._scroll_host)
        root.addWidget(self._scroll, 1)

    # ------------------------------------------------------------------
    # Card Builders (strict parent=card, zero WA_NativeWindow)
    # ------------------------------------------------------------------

    def _build_appearance_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("外观", "", parent=parent)
        self._theme_segment = SegmentedControl(
            [
                (ThemeMode.SYSTEM.value, "跟随系统", "monitor"),
                (ThemeMode.LIGHT.value, "浅色", "sun"),
                (ThemeMode.DARK.value, "深色", "moon"),
            ],
            current=ThemeMode.SYSTEM.value,
            theme=self._tokens,
            parent=card,
        )
        self._theme_segment.current_changed.connect(self._on_theme_selected)
        card.add_widget(self._theme_segment)
        parent_layout.addWidget(card)
        return card

    def _build_defaults_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("默认策略", "", parent=parent)
        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        grid.setColumnMinimumWidth(0, 118)
        grid.setColumnStretch(1, 1)

        # Row 0: output dir strategy
        lbl_out = QLabel("输出位置", card)
        lbl_out.setProperty("role", "subtitle")
        self._out_mode_segment = SegmentedControl(
            [("source", "原文件目录"), ("custom", "指定目录")],
            current="source",
            theme=self._tokens,
            parent=card,
        )
        self._out_mode_segment.current_changed.connect(self._on_output_mode_changed)
        grid.addWidget(lbl_out, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._out_mode_segment, 0, 1)

        # Row 1: custom output directory picker
        lbl_dir = QLabel("输出目录", card)
        lbl_dir.setProperty("role", "subtitle")
        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.setSpacing(8)
        self._out_dir_edit = QLineEdit(card)
        self._out_dir_edit.setPlaceholderText("默认与源文件同目录")
        self._out_dir_edit.editingFinished.connect(self._on_control_changed)
        dir_row.addWidget(self._out_dir_edit, 1)

        self._browse_dir_btn = QPushButton("选择目录", card)
        self._browse_dir_btn.setProperty("size", "sm")
        self._browse_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._browse_dir_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._browse_dir_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._browse_dir_btn.setIconSize(QSize(14, 14))
        self._browse_dir_btn.clicked.connect(self._on_browse_output_dir)
        dir_row.addWidget(self._browse_dir_btn, 0)

        grid.addWidget(lbl_dir, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addLayout(dir_row, 1, 1)

        # Row 2: conflict policy
        lbl_conflict = QLabel("同名文件", card)
        lbl_conflict.setProperty("role", "subtitle")
        self._conflict_combo = QComboBox(card)
        self._conflict_combo.addItem("自动重命名", ConflictPolicy.AUTO_RENAME.value)
        self._conflict_combo.addItem("覆盖已有文件", ConflictPolicy.OVERWRITE.value)
        self._conflict_combo.addItem("跳过已有文件", ConflictPolicy.SKIP.value)
        self._conflict_combo.currentIndexChanged.connect(self._on_control_changed)
        grid.addWidget(lbl_conflict, 2, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._conflict_combo, 2, 1)

        # Row 3: default convert mode
        lbl_mode = QLabel("转换模式", card)
        lbl_mode.setProperty("role", "subtitle")
        self._mode_segment = SegmentedControl(
            [
                (ConvertMode.FLOWING.value, "流式文档"),
                (ConvertMode.EXACT.value, "精准版面"),
            ],
            current=ConvertMode.FLOWING.value,
            theme=self._tokens,
            parent=card,
        )
        self._mode_segment.current_changed.connect(self._on_control_changed)
        grid.addWidget(lbl_mode, 3, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._mode_segment, 3, 1)

        # Row 4: default preset
        lbl_preset = QLabel("场景预设", card)
        lbl_preset.setProperty("role", "subtitle")
        self._preset_combo = QComboBox(card)
        for spec in list_presets():
            self._preset_combo.addItem(spec.name_zh, spec.id.value)
        self._preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        grid.addWidget(lbl_preset, 4, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._preset_combo, 4, 1)

        # Row 5: three-state post-conversion action
        lbl_after = QLabel("完成后", card)
        lbl_after.setProperty("role", "subtitle")
        self._after_action_combo = QComboBox(card)
        self._after_action_combo.addItem("无", "none")
        self._after_action_combo.addItem("打开文档", "open_word_single")
        self._after_action_combo.addItem("打开目录", "open_dir")
        self._after_action_combo.currentIndexChanged.connect(self._on_after_action_changed)
        grid.addWidget(lbl_after, 5, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._after_action_combo, 5, 1)

        card.add_layout(grid)
        parent_layout.addWidget(card)
        return card

    def _build_performance_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("并发", "", parent=parent)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(14)

        lbl = QLabel("并发数", card)
        lbl.setProperty("role", "subtitle")
        lbl.setMinimumWidth(118)
        row.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._workers_segment = SegmentedControl(
            [
                ("1", "1"),
                ("2", "2"),
            ],
            current="1",
            theme=self._tokens,
            parent=card,
        )
        self._workers_segment.current_changed.connect(self._on_workers_changed)
        row.addWidget(self._workers_segment, 1)
        card.add_layout(row)

        parent_layout.addWidget(card)
        return card

    def _build_ocr_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("OCR", "", parent=parent)

        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        grid.setColumnMinimumWidth(0, 118)
        grid.setColumnStretch(1, 1)

        # Row 0: Pure-offline recognition tier / engine
        self._lbl_ocr_provider = QLabel("识别模型", card)
        self._lbl_ocr_provider.setProperty("role", "subtitle")
        self._ocr_provider_segment = SegmentedControl(
            [
                ("accurate", "高精度"),
                ("fast", "快速"),
                ("local", "系统原生"),
            ],
            current="accurate",
            theme=self._tokens,
            parent=card,
        )
        self._ocr_provider_segment.current_changed.connect(self._on_ocr_provider_changed)
        grid.addWidget(self._lbl_ocr_provider, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._ocr_provider_segment, 0, 1)

        # Row 1: Preferred language
        self._lbl_ocr_lang = QLabel("识别语种", card)
        self._lbl_ocr_lang.setProperty("role", "subtitle")
        self._ocr_lang_combo = QComboBox(card)
        self._ocr_lang_combo.addItem("简体中文", "zh-Hans")
        self._ocr_lang_combo.addItem("繁体中文", "zh-Hant")
        self._ocr_lang_combo.addItem("英语", "en-US")
        self._ocr_lang_combo.currentIndexChanged.connect(self._on_control_changed)
        grid.addWidget(self._lbl_ocr_lang, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._ocr_lang_combo, 1, 1)

        # Row 2: Offline engine readiness
        self._lbl_ocr_local = QLabel("状态", card)
        self._lbl_ocr_local.setProperty("role", "subtitle")
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(10)

        self._ocr_badge = StatusBadge("已就绪", tone="ok", parent=card)
        status_row.addWidget(self._ocr_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_langs_lbl = QLabel("", card)
        self._ocr_langs_lbl.setProperty("role", "muted")
        self._ocr_langs_lbl.setWordWrap(True)
        status_row.addWidget(self._ocr_langs_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_recheck_btn = QPushButton("刷新", card)
        self._ocr_recheck_btn.setProperty("size", "sm")
        self._ocr_recheck_btn.setProperty("variant", "ghost")
        self._ocr_recheck_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ocr_recheck_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._ocr_recheck_btn.setIcon(get_icon("refresh", 13, theme=self._tokens))
        self._ocr_recheck_btn.setIconSize(QSize(13, 13))
        self._ocr_recheck_btn.clicked.connect(self._on_ocr_recheck_clicked)
        status_row.addWidget(self._ocr_recheck_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        grid.addWidget(self._lbl_ocr_local, 2, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addLayout(status_row, 2, 1)

        card.add_layout(grid)

        self._ocr_banner = BannerWidget(
            _OCR_MISSING_CN_HINT,
            tone="warn",
            action_text="语言设置" if sys.platform == "win32" else "",
            theme=self._tokens,
            parent=card,
        )
        self._ocr_banner.setVisible(False)
        self._ocr_banner.action_clicked.connect(self._on_open_windows_lang_settings)
        card.add_widget(self._ocr_banner)

        parent_layout.addWidget(card)
        return card

    def _build_storage_about_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("数据与关于", "", parent=parent)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(10)

        lbl_mode = QLabel("运行模式", card)
        lbl_mode.setProperty("role", "subtitle")
        lbl_mode.setMinimumWidth(118)
        mode_row.addWidget(lbl_mode, 0, Qt.AlignmentFlag.AlignVCenter)

        self._portable_badge = StatusBadge("本地模式", tone="neutral", parent=card)
        mode_row.addWidget(self._portable_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        mode_row.addStretch(1)

        self._portable_toggle_btn = QPushButton("开启便携模式", card)
        self._portable_toggle_btn.setProperty("size", "sm")
        self._portable_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._portable_toggle_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._portable_toggle_btn.clicked.connect(self._on_portable_toggle_clicked)
        mode_row.addWidget(self._portable_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        card.add_layout(mode_row)

        self._portable_banner = BannerWidget(
            "",
            tone="info",
            theme=self._tokens,
            parent=card,
        )
        self._portable_banner.setVisible(False)
        card.add_widget(self._portable_banner)

        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.setSpacing(10)

        lbl_data = QLabel("数据目录", card)
        lbl_data.setProperty("role", "subtitle")
        lbl_data.setMinimumWidth(118)
        dir_row.addWidget(lbl_data, 0, Qt.AlignmentFlag.AlignVCenter)

        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl = QLabel(self._data_dir_path, card)
        self._data_path_lbl.setProperty("mono", True)
        self._data_path_lbl.setProperty("role", "subtitle")
        self._data_path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._data_path_lbl.setWordWrap(True)
        dir_row.addWidget(self._data_path_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._open_data_btn = QPushButton("打开目录", card)
        self._open_data_btn.setProperty("size", "sm")
        self._open_data_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_data_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._open_data_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._open_data_btn.setIconSize(QSize(14, 14))
        self._open_data_btn.clicked.connect(self._on_open_data_dir)
        dir_row.addWidget(self._open_data_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._reset_btn = QPushButton("恢复默认", card)
        self._reset_btn.setProperty("size", "sm")
        self._reset_btn.setProperty("variant", "ghost")
        self._reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._reset_btn.clicked.connect(self._on_reset_defaults)
        dir_row.addWidget(self._reset_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        card.add_layout(dir_row)
        card.add_widget(Divider(Qt.Orientation.Horizontal, card))

        # Minimalist brand + version only
        about_row = QHBoxLayout()
        about_row.setContentsMargins(0, 2, 0, 0)
        about_row.setSpacing(10)

        self._brand_lbl = QLabel(card)
        self._brand_lbl.setFixedSize(30, 30)
        self._brand_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._brand_lbl.setPixmap(get_brand_pixmap(28, theme=self._tokens))
        about_row.addWidget(self._brand_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._about_title_lbl = QLabel(f"{APP_NAME} v{__version__}", card)
        self._about_title_lbl.setProperty("role", "section")
        about_row.addWidget(self._about_title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        about_row.addStretch(1)

        card.add_layout(about_row)

        parent_layout.addWidget(card)
        return card

    # ------------------------------------------------------------------
    # State Sync & Persistence
    # ------------------------------------------------------------------

    def load_from_config(self, cfg: AppConfig) -> None:
        self._loading = True
        try:
            self._theme_segment.set_current_key(cfg.theme, emit=False)
            out_key = "source" if cfg.use_source_dir else "custom"
            self._out_mode_segment.set_current_key(out_key, emit=False)
            self._out_dir_edit.setText(cfg.default_output_dir)
            self._sync_output_dir_enabled(not cfg.use_source_dir)

            self._set_combo_by_data(self._conflict_combo, cfg.conflict_policy.value)
            self._mode_segment.set_current_key(cfg.last_mode.value, emit=False)
            self._set_combo_by_data(self._preset_combo, cfg.last_preset.value)
            self._set_combo_by_data(self._after_action_combo, cfg.after_convert_action)

            self._workers_segment.set_current_key(str(cfg.max_workers), emit=False)

            seg_key = _resolve_ocr_segment_key(
                getattr(cfg, "ocr_provider", OCRProvider.NEURAL),
                getattr(cfg, "ocr_model", "accurate"),
            )
            self._ocr_provider_segment.set_current_key(seg_key, emit=False)
            self._set_combo_by_data(self._ocr_lang_combo, cfg.ocr_lang)
            self._sync_ocr_controls_for_key(seg_key)
        finally:
            self._loading = False

    def sync_theme_mode(self, mode: ThemeMode | str) -> None:
        """Keep the theme segmented control aligned when toggled from the nav rail."""
        parsed = ThemeMode.from_value(mode)
        self._theme_segment.set_current_key(parsed.value, emit=False)

    def sync_after_convert_action(self, action: str) -> None:
        """Keep the post-convert action dropdown aligned with Workbench ConfigPanel."""
        norm = action if action in VALID_AFTER_CONVERT_ACTIONS else "none"
        self._after_action_combo.blockSignals(True)
        self._set_combo_by_data(self._after_action_combo, norm)
        self._after_action_combo.blockSignals(False)

    def refresh_portable_status(self) -> bool:
        """Refresh the running mode badge, button text, and effective data path."""
        portable = is_portable_mode()
        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl.setText(self._data_dir_path)

        if portable:
            self._portable_badge.set_badge("便携模式", tone="ok")
            self._portable_toggle_btn.setText("切回本地模式")
            self._portable_toggle_btn.setToolTip("切回本地目录")
        else:
            self._portable_badge.set_badge("本地模式", tone="neutral")
            self._portable_toggle_btn.setText("开启便携模式")
            self._portable_toggle_btn.setToolTip("配置与历史保存到程序目录")
        return portable

    def apply_portable_mode(self, enabled: bool) -> tuple[bool, Path, str]:
        """Switch portable mode on/off with write-permission guard and concise feedback."""
        ok, target_dir, msg = set_portable_mode(
            enabled,
            current_config_path=self._config_manager.path,
        )
        clean_msg = msg.replace("portable.flag ", "").replace("portable.flag", "便携")
        self.refresh_portable_status()
        tone = "ok" if ok else "warn"
        self._portable_banner.set_banner(clean_msg, tone=tone, action_text="")
        self._portable_banner.setVisible(True)
        self.toast_requested.emit(clean_msg, tone)
        if ok:
            self.portable_mode_changed.emit(bool(enabled), str(target_dir))
        return ok, target_dir, clean_msg

    def toggle_portable_mode(self) -> tuple[bool, Path, str]:
        """Toggle between standard local mode and portable mode."""
        return self.apply_portable_mode(not is_portable_mode())

    def _sync_ocr_controls_for_key(self, seg_key: str) -> None:
        is_local = seg_key == "local"
        self._ocr_recheck_btn.setVisible(is_local)
        if not is_local:
            self._ocr_banner.setVisible(False)
            if self._ocr_status_checked:
                self._render_neural_status(seg_key)
        elif self._ocr_status_checked:
            self._render_local_status(self._ocr_status)

    def _render_neural_status(self, tier: str) -> OcrStatusInfo:
        info = probe_neural_ocr_status(tier)
        if info.available:
            self._ocr_badge.set_badge("已就绪", tone="ok")
            self._ocr_langs_lbl.setText("简体中文、繁体中文、英语")
        else:
            self._ocr_badge.set_badge("不可用", tone="warn")
            self._ocr_langs_lbl.setText("")
        self._ocr_banner.setVisible(False)
        return info

    def _render_local_status(self, info: OcrStatusInfo) -> None:
        dedup_langs = list(
            dict.fromkeys(
                label for label in (_format_lang_tag(t) for t in info.languages) if label
            )
        )
        formatted = "、".join(dedup_langs)

        if info.available and info.has_chinese:
            self._ocr_badge.set_badge("已就绪", tone="ok")
            self._ocr_langs_lbl.setText(formatted)
            self._ocr_banner.setVisible(False)
        elif info.available:
            self._ocr_badge.set_badge("缺少中文包", tone="warn")
            self._ocr_langs_lbl.setText(formatted)
            self._ocr_banner.set_banner(
                _OCR_MISSING_CN_HINT,
                tone="warn",
                action_text="语言设置" if sys.platform == "win32" else "",
            )
            self._ocr_banner.setVisible(True)
        else:
            self._ocr_badge.set_badge("不可用", tone="warn")
            self._ocr_langs_lbl.setText("")
            self._ocr_banner.set_banner(
                _OCR_UNAVAILABLE_HINT,
                tone="warn",
                action_text="语言设置" if sys.platform == "win32" else "",
            )
            self._ocr_banner.setVisible(True)

    def refresh_ocr_status(self, status: Optional[OcrStatusInfo] = None) -> OcrStatusInfo:
        seg_key = self._ocr_provider_segment.current_key()
        self._ocr_status_checked = True
        if isinstance(status, OcrStatusInfo):
            self._ocr_status = status
            self._render_local_status(status)
            return status
        if seg_key == "local":
            info = probe_winrt_ocr_status()
            self._ocr_status = info
            self._render_local_status(info)
            return info
        return self._render_neural_status(seg_key)

    def apply_theme(self, tokens: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(tokens)
        self._theme_segment.apply_theme(self._tokens)
        self._out_mode_segment.apply_theme(self._tokens)
        self._mode_segment.apply_theme(self._tokens)
        self._workers_segment.apply_theme(self._tokens)
        self._ocr_provider_segment.apply_theme(self._tokens)
        self._ocr_badge.apply_theme(self._tokens)
        self._ocr_banner.apply_theme(self._tokens)
        self._portable_badge.apply_theme(self._tokens)
        self._portable_banner.apply_theme(self._tokens)
        self._browse_dir_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._ocr_recheck_btn.setIcon(get_icon("refresh", 13, theme=self._tokens))
        self._open_data_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._brand_lbl.setPixmap(get_brand_pixmap(28, theme=self._tokens))

    # ------------------------------------------------------------------
    # Internal Handlers
    # ------------------------------------------------------------------

    @staticmethod
    def _set_combo_by_data(combo: QComboBox, value: str) -> None:
        idx = combo.findData(value)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _sync_output_dir_enabled(self, custom_enabled: bool) -> None:
        self._out_dir_edit.setEnabled(custom_enabled)
        self._browse_dir_btn.setEnabled(custom_enabled)

    def _on_control_changed(self, *_args: object) -> None:
        if not self._loading:
            self._save_from_controls()

    def _on_ocr_recheck_clicked(self, *_args: object) -> None:
        self.refresh_ocr_status()

    def _on_theme_selected(self, key: str) -> None:
        if self._loading:
            return
        mode = ThemeMode.from_value(key)
        self.theme_mode_changed.emit(mode)
        self._save_from_controls()

    def _on_output_mode_changed(self, key: str) -> None:
        self._sync_output_dir_enabled(key == "custom")
        if not self._loading:
            self._save_from_controls()

    def _on_browse_output_dir(self, *_args: object) -> None:
        start_dir = self._out_dir_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择输出目录", start_dir)
        if chosen:
            self._out_dir_edit.setText(chosen)
            self._out_mode_segment.set_current_key("custom", emit=False)
            self._sync_output_dir_enabled(True)
            self._save_from_controls()

    def _on_preset_changed(self, *_args: object) -> None:
        if not self._loading:
            self._save_from_controls()

    def _on_after_action_changed(self, *_args: object) -> None:
        if self._loading:
            return
        cfg = self._save_from_controls()
        self.after_convert_action_changed.emit(cfg.after_convert_action)

    def _on_portable_toggle_clicked(self, *_args: object) -> None:
        self.toggle_portable_mode()

    def _on_workers_changed(self, key: str) -> None:
        workers = 2 if key == "2" else 1
        if not self._loading:
            self._save_from_controls()
            self.max_workers_changed.emit(workers)

    def _on_ocr_provider_changed(self, key: str) -> None:
        self._sync_ocr_controls_for_key(key)
        if self._ocr_status_checked and key == "local":
            self.refresh_ocr_status()
        elif not self._ocr_status_checked and key != "local":
            self._render_neural_status(key)
        if not self._loading:
            self._save_from_controls()

    def _save_from_controls(self) -> AppConfig:
        if self._loading:
            return self._config_manager.config
        cfg = self._config_manager.config
        cfg.theme = self._theme_segment.current_key()
        cfg.use_source_dir = self._out_mode_segment.current_key() != "custom"
        cfg.default_output_dir = self._out_dir_edit.text().strip()
        if not cfg.use_source_dir and cfg.default_output_dir:
            cfg.record_recent_output_dir(cfg.default_output_dir)
        cfg.conflict_policy = ConflictPolicy(
            str(self._conflict_combo.currentData() or ConflictPolicy.AUTO_RENAME.value)
        )
        cfg.last_mode = ConvertMode(self._mode_segment.current_key())
        cfg.last_preset = PresetId(
            str(self._preset_combo.currentData() or PresetId.GENERAL.value)
        )
        cfg.after_convert_action = str(self._after_action_combo.currentData() or "none")
        cfg.max_workers = 2 if self._workers_segment.current_key() == "2" else 1
        cfg.ocr_lang = str(self._ocr_lang_combo.currentData() or "zh-Hans")

        seg_key = self._ocr_provider_segment.current_key()
        if seg_key == "local":
            cfg.ocr_provider = OCRProvider.LOCAL
        else:
            cfg.ocr_provider = OCRProvider.NEURAL
            cfg.ocr_model = "fast" if seg_key == "fast" else "accurate"

        self._config_manager.save(cfg)
        self.config_changed.emit(cfg)
        return cfg

    def _on_open_data_dir(self, *_args: object) -> None:
        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl.setText(self._data_dir_path)
        self.open_data_dir_requested.emit(self._data_dir_path)

    def _on_reset_defaults(self, *_args: object) -> None:
        fresh = self._config_manager.reset()
        self.load_from_config(fresh)
        if self._ocr_status_checked:
            self.refresh_ocr_status()
        self.theme_mode_changed.emit(ThemeMode.from_value(fresh.theme))
        self.max_workers_changed.emit(fresh.max_workers)
        self.after_convert_action_changed.emit(fresh.after_convert_action)
        self.config_changed.emit(fresh)

    @staticmethod
    def _on_open_windows_lang_settings(*_args: object) -> None:
        if sys.platform == "win32":
            try:
                os.startfile("ms-settings:regionlanguage")  # type: ignore[attr-defined]
            except OSError:
                pass


__all__ = [
    "OcrStatusInfo",
    "SettingsPage",
    "probe_neural_ocr_status",
    "probe_winrt_ocr_status",
]
