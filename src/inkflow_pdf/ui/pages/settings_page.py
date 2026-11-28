"""Preferences & environment diagnostics page backed by ``ConfigManager``."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
from typing import Optional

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
    can_enable_portable_mode,
    get_app_data_dir,
    is_portable_mode,
    set_portable_mode,
)
from inkflow_pdf.core.models import ConflictPolicy, ConvertMode, PresetId
from inkflow_pdf.core.presets import get_preset, list_presets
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
APP_SUBTITLE = "本地离线 PDF 转 Word 工作台"

_LANG_FRIENDLY_NAMES: dict[str, str] = {
    "zh-hans-cn": "简体中文 (zh-Hans-CN)",
    "zh-hans": "简体中文 (zh-Hans)",
    "zh-hant-tw": "繁体中文 (zh-Hant-TW)",
    "zh-hant-hk": "繁体中文 (zh-Hant-HK)",
    "en-us": "英语 · 美国 (en-US)",
    "en-gb": "英语 · 英国 (en-GB)",
    "ja": "日语 (ja)",
    "ko": "韩语 (ko)",
}

_OCR_INSTALL_GUIDE = (
    "如需离线识别中文扫描件或乱码 PDF，请打开 Windows「设置 → 时间和语言 → 语言和区域」，"
    "添加或展开「中文(简体，中国)」→「语言选项」，安装光学字符识别（OCR）组件后点击「重新检测」。"
)


@dataclass
class OcrStatusInfo:
    """Snapshot of local Windows native WinRT OCR availability."""

    available: bool = False
    has_chinese: bool = False
    languages: list[str] = field(default_factory=list)
    reason: str = ""


def probe_winrt_ocr_status() -> OcrStatusInfo:
    """Lightweight read-only probe of Windows native WinRT OCR language packs.

    Reads ``OcrEngine.available_recognizer_languages`` without creating an
    ``asyncio.Runner`` or holding long-lived WinRT engines on the GUI thread.
    """
    if sys.platform != "win32":
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason="WinRT 离线 OCR 仅在 Windows 10/11 环境可用。",
        )
    try:
        from winrt.windows.media.ocr import OcrEngine

        langs: list[str] = []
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
                reason="" if has_cn else _OCR_INSTALL_GUIDE,
            )

        # Fallback: check user profile recognizer
        try:
            if OcrEngine.try_create_from_user_profile_languages() is not None:
                return OcrStatusInfo(
                    available=True,
                    has_chinese=False,
                    languages=["system-profile"],
                    reason=_OCR_INSTALL_GUIDE,
                )
        except Exception:
            pass

        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_INSTALL_GUIDE,
        )
    except Exception as exc:
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=f"无法检测 Windows WinRT OCR 组件（{exc}）。{_OCR_INSTALL_GUIDE}",
        )


def _current_tokens(theme: Optional[ThemeTokens | ThemeMode | str] = None) -> ThemeTokens:
    if theme is not None:
        return resolve_theme_tokens(theme)
    mgr = get_theme_manager()
    if mgr is not None:
        return mgr.tokens
    return resolve_theme_tokens(ThemeMode.LIGHT)


def _format_lang_tag(tag: str) -> str:
    return _LANG_FRIENDLY_NAMES.get(tag.lower(), tag)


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
            "偏好设置",
            subtitle="外观主题、默认转换策略、离线 OCR 与本地数据管理",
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
    # Card Builders
    # ------------------------------------------------------------------

    def _build_appearance_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame(
            "外观与主题",
            "在 Paper Monochrome 浅色与 Obsidian Graphite 深色之间自由切换，并同步 Windows 原生标题栏。",
            parent=parent,
        )
        self._theme_segment = SegmentedControl(
            [
                (ThemeMode.SYSTEM.value, "跟随系统", "monitor"),
                (ThemeMode.LIGHT.value, "浅色 · Paper", "sun"),
                (ThemeMode.DARK.value, "深色 · Obsidian", "moon"),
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
        card = CardFrame(
            "默认输出与转换策略",
            "新导入工作台的任务默认沿用此处配置（单个文件的页码范围与密码仅在工作台内存独立管理）。",
            parent=parent,
        )
        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        grid.setColumnMinimumWidth(0, 118)
        grid.setColumnStretch(1, 1)

        # Row 0: output dir strategy
        lbl_out = QLabel("默认输出位置", card)
        lbl_out.setProperty("role", "subtitle")
        self._out_mode_segment = SegmentedControl(
            [("source", "保存到原文件同目录"), ("custom", "保存到指定文件夹")],
            current="source",
            theme=self._tokens,
            parent=card,
        )
        self._out_mode_segment.current_changed.connect(self._on_output_mode_changed)
        grid.addWidget(lbl_out, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._out_mode_segment, 0, 1)

        # Row 1: custom output directory picker
        lbl_dir = QLabel("自定义输出目录", card)
        lbl_dir.setProperty("role", "subtitle")
        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.setSpacing(8)
        self._out_dir_edit = QLineEdit(card)
        self._out_dir_edit.setPlaceholderText("未指定时自动输出至源 PDF 同目录")
        self._out_dir_edit.editingFinished.connect(self._save_from_controls)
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
        lbl_conflict = QLabel("同名文件策略", card)
        lbl_conflict.setProperty("role", "subtitle")
        self._conflict_combo = QComboBox(card)
        self._conflict_combo.addItem("自动追加序号（推荐，永不覆盖）", ConflictPolicy.AUTO_RENAME.value)
        self._conflict_combo.addItem("覆盖已有同名文件", ConflictPolicy.OVERWRITE.value)
        self._conflict_combo.addItem("跳过已存在的输出文件", ConflictPolicy.SKIP.value)
        self._conflict_combo.currentIndexChanged.connect(self._save_from_controls)
        grid.addWidget(lbl_conflict, 2, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._conflict_combo, 2, 1)

        # Row 3: default convert mode
        lbl_mode = QLabel("默认转换模式", card)
        lbl_mode.setProperty("role", "subtitle")
        self._mode_segment = SegmentedControl(
            [
                (ConvertMode.FLOWING.value, "可编辑流式文档（推荐）"),
                (ConvertMode.EXACT.value, "精准保留版面"),
            ],
            current=ConvertMode.FLOWING.value,
            theme=self._tokens,
            parent=card,
        )
        self._mode_segment.current_changed.connect(self._save_from_controls)
        grid.addWidget(lbl_mode, 3, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._mode_segment, 3, 1)

        # Row 4: default preset
        lbl_preset = QLabel("默认场景预设", card)
        lbl_preset.setProperty("role", "subtitle")
        preset_col = QVBoxLayout()
        preset_col.setContentsMargins(0, 0, 0, 0)
        preset_col.setSpacing(4)
        self._preset_combo = QComboBox(card)
        for spec in list_presets():
            self._preset_combo.addItem(f"{spec.name_zh}（{spec.name_en}）", spec.id.value)
        self._preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        preset_col.addWidget(self._preset_combo)

        self._preset_desc_lbl = QLabel("", card)
        self._preset_desc_lbl.setProperty("role", "muted")
        self._preset_desc_lbl.setWordWrap(True)
        preset_col.addWidget(self._preset_desc_lbl)

        grid.addWidget(lbl_preset, 4, 0, Qt.AlignmentFlag.AlignTop)
        grid.addLayout(preset_col, 4, 1)

        # Row 5: three-state post-conversion action
        lbl_after = QLabel("转换完成后动作", card)
        lbl_after.setProperty("role", "subtitle")
        self._after_action_combo = QComboBox(card)
        self._after_action_combo.addItem("不自动打开", "none")
        self._after_action_combo.addItem("单文件自动打开 Word（批量打开目录）", "open_word_single")
        self._after_action_combo.addItem("自动打开输出目录", "open_dir")
        self._after_action_combo.currentIndexChanged.connect(self._on_after_action_changed)
        grid.addWidget(lbl_after, 5, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._after_action_combo, 5, 1)

        card.add_layout(grid)
        parent_layout.addWidget(card)
        return card

    def _build_performance_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame(
            "性能与进程并发",
            "每个转换任务均运行在独立无头子进程中，单文件异常绝不拖垮主界面。",
            parent=parent,
        )
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(14)

        lbl = QLabel("Worker 并发进程数", card)
        lbl.setProperty("role", "subtitle")
        lbl.setMinimumWidth(118)
        row.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._workers_segment = SegmentedControl(
            [
                ("1", "1 个进程（默认 · 稳健低内存）"),
                ("2", "2 个进程（批量并行加速）"),
            ],
            current="1",
            theme=self._tokens,
            parent=card,
        )
        self._workers_segment.current_changed.connect(self._on_workers_changed)
        row.addWidget(self._workers_segment, 1)
        card.add_layout(row)

        self._worker_mem_banner = BannerWidget(
            "单进程隔离转换：常规峰值内存约 150–350 MB，处理百页长文档更稳妥。",
            tone="info",
            theme=self._tokens,
            parent=card,
        )
        card.add_widget(self._worker_mem_banner)
        parent_layout.addWidget(card)
        return card

    def _build_ocr_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame(
            "离线 OCR 状态",
            "直接调用 Windows 原生 WinRT OCR 引擎识别扫描件与乱码页，零额外模型体积、完全离线。",
            parent=parent,
        )

        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)

        lbl_engine = QLabel("本机识别语言包：", card)
        lbl_engine.setProperty("role", "subtitle")
        status_row.addWidget(lbl_engine, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_badge = StatusBadge("检测中...", tone="neutral", parent=card)
        status_row.addWidget(self._ocr_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_langs_lbl = QLabel("", card)
        self._ocr_langs_lbl.setProperty("role", "muted")
        self._ocr_langs_lbl.setProperty("mono", True)
        self._ocr_langs_lbl.setWordWrap(True)
        status_row.addWidget(self._ocr_langs_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_recheck_btn = QPushButton("重新检测", card)
        self._ocr_recheck_btn.setProperty("size", "sm")
        self._ocr_recheck_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ocr_recheck_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._ocr_recheck_btn.setIcon(get_icon("refresh", 13, theme=self._tokens))
        self._ocr_recheck_btn.setIconSize(QSize(13, 13))
        self._ocr_recheck_btn.clicked.connect(self.refresh_ocr_status)
        status_row.addWidget(self._ocr_recheck_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        card.add_layout(status_row)

        # Preferred OCR language selector
        lang_row = QHBoxLayout()
        lang_row.setContentsMargins(0, 2, 0, 0)
        lang_row.setSpacing(14)
        lbl_lang = QLabel("首选 OCR 语种", card)
        lbl_lang.setProperty("role", "subtitle")
        lbl_lang.setMinimumWidth(118)
        lang_row.addWidget(lbl_lang, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_lang_combo = QComboBox(card)
        self._ocr_lang_combo.addItem("简体中文优先 (zh-Hans)", "zh-Hans")
        self._ocr_lang_combo.addItem("繁体中文优先 (zh-Hant)", "zh-Hant")
        self._ocr_lang_combo.addItem("英语优先 (en-US)", "en-US")
        self._ocr_lang_combo.currentIndexChanged.connect(self._save_from_controls)
        lang_row.addWidget(self._ocr_lang_combo, 1)
        card.add_layout(lang_row)

        # Status / install guidance banner
        self._ocr_banner = BannerWidget(
            "正在检测本机 Windows 离线 OCR 语言包...",
            tone="info",
            action_text="打开语言设置",
            theme=self._tokens,
            parent=card,
        )
        self._ocr_banner.action_clicked.connect(self._on_open_windows_lang_settings)
        card.add_widget(self._ocr_banner)

        parent_layout.addWidget(card)
        return card

    def _build_storage_about_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame(
            "数据目录与关于",
            "支持标准系统本地目录与随身便携模式（portable.flag），单文件 EXE 亦可放进 U 盘随身携带配置。",
            parent=parent,
        )

        # Running mode status badge & one-click portable toggle
        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(10)

        lbl_mode = QLabel("当前运行模式", card)
        lbl_mode.setProperty("role", "subtitle")
        lbl_mode.setMinimumWidth(118)
        mode_row.addWidget(lbl_mode, 0, Qt.AlignmentFlag.AlignVCenter)

        self._portable_badge = StatusBadge("标准本地模式", tone="neutral", parent=card)
        mode_row.addWidget(self._portable_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._portable_desc_lbl = QLabel("", card)
        self._portable_desc_lbl.setProperty("role", "muted")
        self._portable_desc_lbl.setWordWrap(True)
        self._portable_desc_lbl.setMinimumWidth(80)
        mode_row.addWidget(self._portable_desc_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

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

        lbl_data = QLabel("本地数据路径", card)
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

        # Brand & Open Source info
        about_row = QHBoxLayout()
        about_row.setContentsMargins(0, 2, 0, 0)
        about_row.setSpacing(12)

        self._brand_lbl = QLabel(card)
        self._brand_lbl.setFixedSize(32, 32)
        self._brand_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._brand_lbl.setPixmap(get_brand_pixmap(30, theme=self._tokens))
        about_row.addWidget(self._brand_lbl, 0, Qt.AlignmentFlag.AlignTop)

        about_col = QVBoxLayout()
        about_col.setContentsMargins(0, 0, 0, 0)
        about_col.setSpacing(3)

        title_lbl = QLabel(f"{APP_NAME} v{__version__}", card)
        title_lbl.setProperty("role", "section")
        about_col.addWidget(title_lbl)

        privacy_lbl = QLabel(
            f"{APP_SUBTITLE} · 100% 本地离线高保真转换，绝不上传文档内容或将打开密码落盘。",
            card,
        )
        privacy_lbl.setProperty("role", "subtitle")
        privacy_lbl.setWordWrap(True)
        about_col.addWidget(privacy_lbl)

        stack_lbl = QLabel(
            "开源技术栈：PySide6 · PyMuPDF · pypdfium2 · pdfplumber · python-docx · Pillow · NumPy · lxml · Windows WinRT OCR",
            card,
        )
        stack_lbl.setProperty("role", "muted")
        stack_lbl.setWordWrap(True)
        about_col.addWidget(stack_lbl)

        about_row.addLayout(about_col, 1)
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
            self._update_preset_desc(cfg.last_preset)
            self._set_combo_by_data(self._after_action_combo, cfg.after_convert_action)

            self._workers_segment.set_current_key(str(cfg.max_workers), emit=False)
            self._update_worker_banner(cfg.max_workers)

            self._set_combo_by_data(self._ocr_lang_combo, cfg.ocr_lang)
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
        writable = can_enable_portable_mode()
        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl.setText(self._data_dir_path)

        if portable:
            self._portable_badge.set_badge("随身便携模式 (portable.flag)", tone="ok")
            self._portable_desc_lbl.setText("已启用同级 portable.flag，配置与历史保存在 EdiTool_Data")
            self._portable_toggle_btn.setText("切回本地模式")
            self._portable_toggle_btn.setToolTip("移除 portable.flag 并切回标准系统用户目录")
        else:
            self._portable_badge.set_badge("标准本地模式", tone="neutral")
            if writable:
                self._portable_desc_lbl.setText("配置与历史保存在系统本地目录，替换更新单文件 EXE 不丢设置")
            else:
                self._portable_desc_lbl.setText("当前程序目录为只读，自动使用系统本地目录保障稳定运行")
            self._portable_toggle_btn.setText("开启便携模式")
            self._portable_toggle_btn.setToolTip("在程序同级目录创建 portable.flag 并使用 EdiTool_Data")
        return portable

    def apply_portable_mode(self, enabled: bool) -> tuple[bool, Path, str]:
        """Switch portable mode on/off with write-permission guard and friendly feedback."""
        ok, target_dir, msg = set_portable_mode(
            enabled,
            current_config_path=self._config_manager.path,
        )
        self.refresh_portable_status()
        tone = "ok" if ok else "warn"
        self._portable_banner.set_banner(msg, tone=tone, action_text="")
        self._portable_banner.setVisible(True)
        self.toast_requested.emit(msg, tone)
        if ok:
            self.portable_mode_changed.emit(bool(enabled), str(target_dir))
        return ok, target_dir, msg

    def toggle_portable_mode(self) -> tuple[bool, Path, str]:
        """Toggle between standard local mode and portable.flag mode."""
        return self.apply_portable_mode(not is_portable_mode())

    def refresh_ocr_status(self, status: Optional[OcrStatusInfo] = None) -> OcrStatusInfo:
        info = status if status is not None else probe_winrt_ocr_status()
        self._ocr_status = info

        if info.available and info.has_chinese:
            self._ocr_badge.set_badge("已就绪", tone="ok")
            formatted = "、".join(_format_lang_tag(t) for t in info.languages)
            self._ocr_langs_lbl.setText(formatted)
            self._ocr_banner.set_banner(
                "Windows 原生 WinRT 离线 OCR 已就绪，扫描件与缺字映射 PDF 将自动在本地识别重建可编辑文本。",
                tone="ok",
                action_text="",
            )
        elif info.available:
            self._ocr_badge.set_badge("缺少中文语言包", tone="warn")
            formatted = "、".join(_format_lang_tag(t) for t in info.languages)
            self._ocr_langs_lbl.setText(formatted or "仅系统默认语言")
            self._ocr_banner.set_banner(
                info.reason or _OCR_INSTALL_GUIDE,
                tone="warn",
                action_text="打开语言设置" if sys.platform == "win32" else "",
            )
        else:
            self._ocr_badge.set_badge("未检测到语言包", tone="warn")
            self._ocr_langs_lbl.setText("无可用离线识别语言")
            self._ocr_banner.set_banner(
                info.reason or _OCR_INSTALL_GUIDE,
                tone="warn",
                action_text="打开语言设置" if sys.platform == "win32" else "",
            )
        return info

    def apply_theme(self, tokens: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(tokens)
        self._theme_segment.apply_theme(self._tokens)
        self._out_mode_segment.apply_theme(self._tokens)
        self._mode_segment.apply_theme(self._tokens)
        self._workers_segment.apply_theme(self._tokens)
        self._worker_mem_banner.apply_theme(self._tokens)
        self._ocr_badge.apply_theme(self._tokens)
        self._ocr_banner.apply_theme(self._tokens)
        self._portable_badge.apply_theme(self._tokens)
        self._portable_banner.apply_theme(self._tokens)
        self._browse_dir_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._ocr_recheck_btn.setIcon(get_icon("refresh", 13, theme=self._tokens))
        self._open_data_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._brand_lbl.setPixmap(get_brand_pixmap(30, theme=self._tokens))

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

    def _update_preset_desc(self, preset_id: PresetId) -> None:
        try:
            spec = get_preset(preset_id)
            self._preset_desc_lbl.setText(spec.description_zh)
        except KeyError:
            self._preset_desc_lbl.setText("")

    def _update_worker_banner(self, workers: int) -> None:
        if workers >= 2:
            self._worker_mem_banner.set_banner(
                "内存提示：开启 2 个并发 Worker 将同时驻留两份转换引擎，峰值内存可能升至 700–1100 MB；"
                "若处理 100 页以上或高分辨率扫描件，建议切回 1 个进程。",
                tone="warn",
            )
        else:
            self._worker_mem_banner.set_banner(
                "单进程隔离转换：常规峰值内存约 150–350 MB，崩溃自动重启，稳定性与资源占用最均衡。",
                tone="info",
            )

    def _on_theme_selected(self, key: str) -> None:
        if self._loading:
            return
        mode = ThemeMode.from_value(key)
        self._save_from_controls()
        self.theme_mode_changed.emit(mode)

    def _on_output_mode_changed(self, key: str) -> None:
        self._sync_output_dir_enabled(key == "custom")
        if not self._loading:
            self._save_from_controls()

    def _on_browse_output_dir(self) -> None:
        start_dir = self._out_dir_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择默认输出文件夹", start_dir)
        if chosen:
            self._out_dir_edit.setText(chosen)
            self._out_mode_segment.set_current_key("custom", emit=False)
            self._sync_output_dir_enabled(True)
            self._save_from_controls()

    def _on_preset_changed(self) -> None:
        preset_val = str(self._preset_combo.currentData() or PresetId.GENERAL.value)
        try:
            preset = PresetId(preset_val)
        except ValueError:
            preset = PresetId.GENERAL
        self._update_preset_desc(preset)
        if not self._loading:
            self._save_from_controls()

    def _on_after_action_changed(self) -> None:
        if self._loading:
            return
        cfg = self._save_from_controls()
        self.after_convert_action_changed.emit(cfg.after_convert_action)

    def _on_portable_toggle_clicked(self) -> None:
        self.toggle_portable_mode()

    def _on_workers_changed(self, key: str) -> None:
        workers = 2 if key == "2" else 1
        self._update_worker_banner(workers)
        if not self._loading:
            self._save_from_controls()
            self.max_workers_changed.emit(workers)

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

        self._config_manager.save(cfg)
        self.config_changed.emit(cfg)
        return cfg

    def _on_open_data_dir(self) -> None:
        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl.setText(self._data_dir_path)
        self.open_data_dir_requested.emit(self._data_dir_path)

    def _on_reset_defaults(self) -> None:
        fresh = self._config_manager.reset()
        self.load_from_config(fresh)
        self.theme_mode_changed.emit(ThemeMode.from_value(fresh.theme))
        self.max_workers_changed.emit(fresh.max_workers)
        self.after_convert_action_changed.emit(fresh.after_convert_action)
        self.config_changed.emit(fresh)

    @staticmethod
    def _on_open_windows_lang_settings() -> None:
        if sys.platform == "win32":
            try:
                os.startfile("ms-settings:regionlanguage")  # type: ignore[attr-defined]
            except OSError:
                pass


__all__ = ["OcrStatusInfo", "SettingsPage", "probe_winrt_ocr_status"]
