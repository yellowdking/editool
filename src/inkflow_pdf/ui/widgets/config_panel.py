"""Right-pane Tab A conversion configuration sidebar for EdiTool.

Design highlights:
- Scrollable content inside ``QScrollArea`` so compact viewports never clip controls
- Dual conversion mode cards (流式文档 vs 精准版面) with vector icons
- 4 scenario preset capsules linked directly to ``inkflow_pdf.core.presets``
- Output directory toggle (原文件同目录 / 自定义目录) + conflict policy dropdown
- Collapsed-by-default ``CollapsibleSection`` for advanced options
- Strictly NO global ``page_range`` input (enforcing per-file task scoping)
- Pinned bottom action bar with global progress bar, elapsed timer, and
  high-contrast primary CTA (``开始转换`` / ``开始转换 (N)`` <-> ``停止``)
"""

from __future__ import annotations

import sys
from typing import Optional

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertMode,
    ConvertOptions,
    HeaderFooterMode,
    OCRMode,
    PresetId,
)
from inkflow_pdf.core.presets import PRESETS, apply_preset
from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_icon, render_icon_pixmap
from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens
from inkflow_pdf.ui.widgets.common import CollapsibleSection, IconButton, SegmentedControl, StatusBadge


def _repolish(widget: QWidget) -> None:
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)


def _current_tokens(theme: Optional[ThemeTokens | ThemeMode | str] = None) -> ThemeTokens:
    if theme is not None:
        return resolve_theme_tokens(theme)
    mgr = get_theme_manager()
    if mgr is not None:
        return mgr.tokens
    return resolve_theme_tokens(ThemeMode.LIGHT)


def _format_clock(seconds: float) -> str:
    total = max(0, int(round(seconds or 0.0)))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


_PASSTHROUGH_OPTION_ATTRS: tuple[str, ...] = (
    "body_only",
    "body_only_keep_toc",
    "ocr_provider",
    "ocr_hub_url",
    "ocr_hub_key",
    "ocr_hub_model",
)


def _copy_passthrough_attrs(src: object, dst: object) -> None:
    """Preserve OCR Hub & book-mode fields across ``copy()`` / ``apply_preset()``."""
    for attr in _PASSTHROUGH_OPTION_ATTRS:
        if hasattr(src, attr):
            setattr(dst, attr, getattr(src, attr))


class _ModeOptionCard(QFrame):
    """Selectable card for Flowing vs Exact conversion mode."""

    clicked = Signal(object)

    def __init__(
        self,
        mode: ConvertMode,
        *,
        icon_name: str,
        title: str,
        subtitle: str,
        badge_text: str = "",
        theme: ThemeTokens,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._mode = mode
        self._icon_name = icon_name
        self._tokens = theme
        self._selected = False
        self.setObjectName(f"ModeCard_{mode.value}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        row = QHBoxLayout(self)
        row.setContentsMargins(11, 9, 11, 9)
        row.setSpacing(10)

        self._icon_well = QFrame(self)
        self._icon_well.setObjectName("ModeCardIconWell")
        self._icon_well.setFixedSize(32, 32)
        wl = QVBoxLayout(self._icon_well)
        wl.setContentsMargins(0, 0, 0, 0)
        wl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._icon_lbl = QLabel(self._icon_well)
        self._icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        wl.addWidget(self._icon_lbl)
        row.addWidget(self._icon_well, 0, Qt.AlignmentFlag.AlignVCenter)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)

        top_line = QHBoxLayout()
        top_line.setContentsMargins(0, 0, 0, 0)
        top_line.setSpacing(6)

        self._title_lbl = QLabel(title, self)
        self._title_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        top_line.addWidget(self._title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._badge: Optional[StatusBadge] = None
        if badge_text:
            self._badge = StatusBadge(badge_text, tone="info", parent=self)
            self._badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            top_line.addWidget(self._badge, 0, Qt.AlignmentFlag.AlignVCenter)
        top_line.addStretch(1)
        text_col.addLayout(top_line)

        self._sub_lbl = QLabel(subtitle, self)
        self._sub_lbl.setWordWrap(True)
        self._sub_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        if subtitle:
            text_col.addWidget(self._sub_lbl)
        else:
            self._sub_lbl.hide()
        row.addLayout(text_col, 1)

        self._check_lbl = QLabel(self)
        self._check_lbl.setFixedSize(16, 16)
        self._check_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._check_lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        row.addWidget(self._check_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.apply_theme(theme)

    @property
    def mode(self) -> ConvertMode:
        return self._mode

    def is_selected(self) -> bool:
        return self._selected

    def set_selected(self, selected: bool) -> None:
        flag = bool(selected)
        if flag != self._selected:
            self._selected = flag
            self._refresh_visuals()

    def mouseReleaseEvent(self, event: object) -> None:
        btn_fn = getattr(event, "button", None)
        if callable(btn_fn) and btn_fn() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self._mode)
        super().mouseReleaseEvent(event)  # type: ignore[arg-type]

    def _refresh_visuals(self) -> None:
        t = self._tokens
        if self._selected:
            bg = t.accent_soft
            bd = t.accent
            bd_w = "1.5px"
            well_bg = t.bg_surface
            well_bd = t.accent_border
            ic_col = t.accent
        else:
            bg = t.bg_surface
            bd = t.border
            bd_w = "1px"
            well_bg = t.bg_elevated
            well_bd = t.border
            ic_col = t.icon_default

        self.setStyleSheet(
            f"QFrame#{self.objectName()} {{"
            f" background-color: {bg};"
            f" border: {bd_w} solid {bd};"
            f" border-radius: 10px;"
            f"}}"
            f"QFrame#{self.objectName()}:hover {{"
            f" border-color: {t.accent if self._selected else t.border_strong};"
            f"}}"
        )
        self._icon_well.setStyleSheet(
            f"QFrame#ModeCardIconWell {{"
            f" background-color: {well_bg};"
            f" border: 1px solid {well_bd};"
            f" border-radius: 8px;"
            f"}}"
        )
        self._icon_lbl.setPixmap(render_icon_pixmap(self._icon_name, 17, ic_col, stroke_width=1.65))
        self._title_lbl.setStyleSheet(
            f"color: {t.text_primary}; font-size: 13px; font-weight: 600;"
        )
        self._sub_lbl.setStyleSheet(
            f"color: {t.text_secondary}; font-size: 12px;"
        )
        if self._selected:
            self._check_lbl.setPixmap(render_icon_pixmap("check-circle", 16, t.accent, stroke_width=1.8))
        else:
            self._check_lbl.clear()
        if self._badge is not None:
            self._badge.apply_theme(t)

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens
        self._refresh_visuals()


_PRESET_UI_META: tuple[tuple[PresetId, str, str], ...] = (
    (PresetId.GENERAL, "通用均衡", "sparkles"),
    (PresetId.ACADEMIC, "学术双栏", "file-text"),
    (PresetId.TABLE, "表格优先", "table"),
    (PresetId.SCAN, "扫描件 OCR", "scan"),
)

_CONFLICT_ITEMS: tuple[tuple[ConflictPolicy, str], ...] = (
    (ConflictPolicy.AUTO_RENAME, "自动追加序号"),
    (ConflictPolicy.OVERWRITE, "覆盖原文件"),
    (ConflictPolicy.SKIP, "跳过已有"),
)

_AFTER_CONVERT_ITEMS: tuple[tuple[str, str], ...] = (
    ("none", "不自动打开"),
    ("open_word_single", "单文件自动打开 Word"),
    ("open_dir", "打开输出目录"),
)


def normalize_after_convert_action(action: object) -> str:
    """Normalize after-convert automation policy key."""
    if isinstance(action, bool):
        return "open_dir" if action else "none"
    raw = str(action or "none").strip().lower()
    if raw in ("none", "open_word_single", "open_dir"):
        return raw
    if raw in ("open_word", "word", "single"):
        return "open_word_single"
    if raw in ("true", "1", "dir", "folder"):
        return "open_dir"
    return "none"

_OCR_ITEMS: tuple[tuple[OCRMode, str], ...] = (
    (OCRMode.AUTO, "自动"),
    (OCRMode.FORCE, "强制"),
    (OCRMode.OFF, "关闭"),
)

_HF_ITEMS: tuple[tuple[HeaderFooterMode, str], ...] = (
    (HeaderFooterMode.NATIVE, "原生页眉页脚"),
    (HeaderFooterMode.IGNORE, "忽略页眉页脚"),
    (HeaderFooterMode.KEEP_BODY, "保留为正文"),
)


class ConfigPanel(QWidget):
    """Right-pane Tab A global conversion configuration panel with pinned CTA bar.

    Signals:
        options_changed(ConvertOptions): Emitted whenever user edits global options.
        start_clicked(): Emitted when the primary "开始转换" CTA is clicked.
        stop_clicked(): Emitted when the active "停止" CTA is clicked.
    """

    options_changed = Signal(object)
    after_convert_action_changed = Signal(str)
    start_clicked = Signal()
    stop_clicked = Signal()
    open_zones_requested = Signal()

    def __init__(
        self,
        *,
        options: Optional[ConvertOptions] = None,
        after_convert_action: str = "none",
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._syncing = False
        self._is_converting = False
        self._convertible_count = 0
        self._total_count = 0
        self._locked_count = 0
        self._empty_pages_count = 0
        self._after_convert_action: str = normalize_after_convert_action(after_convert_action)
        self._raw_status_text = "就绪"
        self._body_only = bool(getattr(options, "body_only", False)) if options is not None else False
        self._body_only_keep_toc = (
            bool(getattr(options, "body_only_keep_toc", False)) if options is not None else False
        )
        self._options = (options.copy() if options is not None else ConvertOptions())
        if options is not None:
            _copy_passthrough_attrs(options, self._options)
        setattr(self._options, "body_only", self._body_only)
        setattr(self._options, "body_only_keep_toc", self._body_only_keep_toc)
        # Enforce scope isolation: ConfigPanel never carries per-file page ranges
        self._options.page_range = ""
        self._options.selected_pages = None

        self.setMinimumWidth(330)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Scrollable form body
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._content = QWidget(self._scroll)
        body = QVBoxLayout(self._content)
        body.setContentsMargins(14, 12, 14, 14)
        body.setSpacing(12)

        # 1. Conversion Mode Section
        body.addWidget(self._make_section_label("转换模式", parent=self._content))
        mode_col = QVBoxLayout()
        mode_col.setContentsMargins(0, 0, 0, 0)
        mode_col.setSpacing(8)

        self._mode_cards: dict[ConvertMode, _ModeOptionCard] = {
            ConvertMode.FLOWING: _ModeOptionCard(
                ConvertMode.FLOWING,
                icon_name="file-word",
                title="流式文档",
                subtitle="",
                theme=self._tokens,
                parent=self._content,
            ),
            ConvertMode.EXACT: _ModeOptionCard(
                ConvertMode.EXACT,
                icon_name="layers",
                title="精准版面",
                subtitle="",
                theme=self._tokens,
                parent=self._content,
            ),
        }
        for card in self._mode_cards.values():
            card.clicked.connect(self._on_mode_selected)
            mode_col.addWidget(card)
        body.addLayout(mode_col)

        # 2. Scenario Quick Presets (4 capsules in 2x2 grid)
        preset_header = QHBoxLayout()
        preset_header.setContentsMargins(0, 0, 0, 0)
        preset_header.addWidget(self._make_section_label("场景预设", parent=self._content))
        preset_header.addStretch(1)
        body.addLayout(preset_header)

        preset_grid = QGridLayout()
        preset_grid.setContentsMargins(0, 0, 0, 0)
        preset_grid.setHorizontalSpacing(8)
        preset_grid.setVerticalSpacing(8)

        self._preset_group = QButtonGroup(self)
        self._preset_group.setExclusive(True)
        self._preset_buttons: dict[PresetId, QPushButton] = {}
        for idx, (pid, label, icon_name) in enumerate(_PRESET_UI_META):
            btn = QPushButton(label, self._content)
            btn.setObjectName(f"PresetPill_{pid.value}")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setMinimumHeight(34)
            btn.setIconSize(QSize(14, 14))
            btn.clicked.connect(lambda _checked=False, p=pid: self.select_preset(p, emit=True))
            self._preset_group.addButton(btn)
            self._preset_buttons[pid] = btn
            preset_grid.addWidget(btn, idx // 2, idx % 2)
        body.addLayout(preset_grid)

        # 2.5 Book Scan Optimization (Body-Only Filter + Linked Keep-TOC Sub-switch)
        body.addWidget(self._make_section_label("书籍优化", parent=self._content))
        self._book_filter_card = QFrame(self._content)
        self._book_filter_card.setObjectName("BookFilterCard")
        self._book_filter_card.setProperty("card", True)
        bf_lay = QVBoxLayout(self._book_filter_card)
        bf_lay.setContentsMargins(10, 9, 10, 9)
        bf_lay.setSpacing(6)

        self._chk_body_only = QCheckBox(
            "专注正文",
            self._book_filter_card,
        )
        self._chk_body_only.setObjectName("BodyOnlyCheckBox")
        self._chk_body_only.setCursor(Qt.CursorShape.PointingHandCursor)
        self._chk_body_only.toggled.connect(self._on_body_only_toggled)
        bf_lay.addWidget(self._chk_body_only)

        self._body_only_sub_row = QFrame(self._book_filter_card)
        self._body_only_sub_row.setObjectName("BodyOnlySubRow")
        sub_lay = QHBoxLayout(self._body_only_sub_row)
        sub_lay.setContentsMargins(12, 2, 0, 2)
        sub_lay.setSpacing(6)

        self._chk_body_only_keep_toc = QCheckBox(
            "保留目录页",
            self._body_only_sub_row,
        )
        self._chk_body_only_keep_toc.setObjectName("BodyOnlyKeepTocCheckBox")
        self._chk_body_only_keep_toc.setCursor(Qt.CursorShape.PointingHandCursor)
        self._chk_body_only_keep_toc.toggled.connect(self._on_control_edited)
        sub_lay.addWidget(self._chk_body_only_keep_toc)
        sub_lay.addStretch(1)

        self._body_only_sub_row.setVisible(False)
        self._chk_body_only_keep_toc.setEnabled(False)
        bf_lay.addWidget(self._body_only_sub_row)
        body.addWidget(self._book_filter_card)

        # 3. Output Settings Card
        body.addWidget(self._make_section_label("输出设置", parent=self._content))
        self._output_card = QFrame(self._content)
        self._output_card.setProperty("card", True)
        out_lay = QVBoxLayout(self._output_card)
        out_lay.setContentsMargins(12, 10, 12, 10)
        out_lay.setSpacing(9)

        self._output_seg = SegmentedControl(
            [("same_dir", "原文件同目录"), ("custom_dir", "自定义目录")],
            current="same_dir",
            theme=self._tokens,
            parent=self._output_card,
        )
        self._output_seg.current_changed.connect(self._on_output_mode_changed)
        out_lay.addWidget(self._output_seg)

        self._custom_dir_row = QWidget(self._output_card)
        dir_row_lay = QHBoxLayout(self._custom_dir_row)
        dir_row_lay.setContentsMargins(0, 0, 0, 0)
        dir_row_lay.setSpacing(6)
        self._output_dir_edit = QLineEdit(self._custom_dir_row)
        self._output_dir_edit.setObjectName("OutputDirEdit")
        self._output_dir_edit.setPlaceholderText("输出文件夹路径")
        self._output_dir_edit.textChanged.connect(self._on_control_edited)
        dir_row_lay.addWidget(self._output_dir_edit, 1)

        self._btn_browse_dir = QPushButton("选择", self._custom_dir_row)
        self._btn_browse_dir.setProperty("compact", True)
        self._btn_browse_dir.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_browse_dir.setIconSize(QSize(13, 13))
        self._btn_browse_dir.clicked.connect(self._browse_output_dir)
        dir_row_lay.addWidget(self._btn_browse_dir)
        self._custom_dir_row.setVisible(False)
        out_lay.addWidget(self._custom_dir_row)

        conflict_row = QHBoxLayout()
        conflict_row.setContentsMargins(0, 0, 0, 0)
        conflict_row.setSpacing(8)
        conflict_lbl = QLabel("重名策略", self._output_card)
        conflict_lbl.setProperty("role", "subtitle")
        conflict_row.addWidget(conflict_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._conflict_combo = QComboBox(self._output_card)
        self._conflict_combo.setObjectName("ConflictPolicyCombo")
        for policy, label in _CONFLICT_ITEMS:
            self._conflict_combo.addItem(label, policy)
        self._conflict_combo.currentIndexChanged.connect(self._on_control_edited)
        conflict_row.addWidget(self._conflict_combo, 1)
        out_lay.addLayout(conflict_row)

        after_row = QHBoxLayout()
        after_row.setContentsMargins(0, 0, 0, 0)
        after_row.setSpacing(8)
        after_lbl = QLabel("转后动作", self._output_card)
        after_lbl.setProperty("role", "subtitle")
        after_row.addWidget(after_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._after_convert_combo = QComboBox(self._output_card)
        self._after_convert_combo.setObjectName("AfterConvertActionCombo")
        for act_key, act_label in _AFTER_CONVERT_ITEMS:
            self._after_convert_combo.addItem(act_label, act_key)
        self._select_combo_data(self._after_convert_combo, self._after_convert_action)
        self._after_convert_combo.currentIndexChanged.connect(self._on_after_convert_changed)
        after_row.addWidget(self._after_convert_combo, 1)
        out_lay.addLayout(after_row)

        body.addWidget(self._output_card)

        # 4. Advanced Options (Default Collapsed)
        self._advanced_section = CollapsibleSection(
            "高级选项",
            expanded=False,
            summary="自动 · 原生页眉",
            theme=self._tokens,
            parent=self._content,
        )
        adv_host = self._advanced_section.content_widget
        adv_lay = self._advanced_section.content_layout
        adv_lay.setSpacing(9)

        # OCR policy
        ocr_row = QHBoxLayout()
        ocr_row.setContentsMargins(0, 0, 0, 0)
        ocr_row.setSpacing(8)
        ocr_lbl = QLabel("OCR 策略", adv_host)
        ocr_lbl.setProperty("role", "subtitle")
        ocr_lbl.setMinimumWidth(62)
        ocr_row.addWidget(ocr_lbl)
        self._ocr_combo = QComboBox(adv_host)
        self._ocr_combo.setObjectName("OcrModeCombo")
        for ocr_val, label in _OCR_ITEMS:
            self._ocr_combo.addItem(label, ocr_val)
        self._ocr_combo.currentIndexChanged.connect(self._on_control_edited)
        ocr_row.addWidget(self._ocr_combo, 1)
        adv_lay.addLayout(ocr_row)

        # Header / Footer policy
        hf_row = QHBoxLayout()
        hf_row.setContentsMargins(0, 0, 0, 0)
        hf_row.setSpacing(8)
        hf_lbl = QLabel("页眉页脚", adv_host)
        hf_lbl.setProperty("role", "subtitle")
        hf_lbl.setMinimumWidth(62)
        hf_row.addWidget(hf_lbl)
        self._hf_combo = QComboBox(adv_host)
        self._hf_combo.setObjectName("HeaderFooterCombo")
        for hf_val, label in _HF_ITEMS:
            self._hf_combo.addItem(label, hf_val)
        self._hf_combo.currentIndexChanged.connect(self._on_control_edited)
        hf_row.addWidget(self._hf_combo, 1)
        self._btn_open_zones = IconButton(
            "crop",
            tooltip="识别区域",
            icon_size=14,
            button_size=26,
            theme=self._tokens,
            parent=adv_host,
        )
        self._btn_open_zones.setObjectName("ConfigOpenZonesBtn")
        self._btn_open_zones.clicked.connect(self.open_zones_requested.emit)
        hf_row.addWidget(self._btn_open_zones, 0, Qt.AlignmentFlag.AlignVCenter)
        adv_lay.addLayout(hf_row)

        # Checkboxes
        self._chk_keep_images = QCheckBox("保留图片", adv_host)
        self._chk_remove_watermarks = QCheckBox("去除水印", adv_host)
        self._chk_enhance_tables = QCheckBox("表格增强", adv_host)
        self._chk_merge_tables = QCheckBox("跨页表合并", adv_host)
        self._chk_multi_column = QCheckBox("多栏顺序", adv_host)

        for chk in (
            self._chk_keep_images,
            self._chk_remove_watermarks,
            self._chk_enhance_tables,
            self._chk_merge_tables,
            self._chk_multi_column,
        ):
            chk.toggled.connect(self._on_control_edited)
            adv_lay.addWidget(chk)

        body.addWidget(self._advanced_section)
        body.addStretch(1)

        self._scroll.setWidget(self._content)
        root.addWidget(self._scroll, 1)

        # 5. Pinned Bottom Action Bar
        self._action_bar = QFrame(self)
        self._action_bar.setObjectName("ConfigActionBar")
        self._action_bar.setProperty("actionBar", True)
        bar_lay = QVBoxLayout(self._action_bar)
        bar_lay.setContentsMargins(14, 10, 14, 12)
        bar_lay.setSpacing(8)

        # Global progress section (shown during batch progress or when summary active)
        self._progress_box = QWidget(self._action_bar)
        prog_lay = QVBoxLayout(self._progress_box)
        prog_lay.setContentsMargins(0, 0, 0, 0)
        prog_lay.setSpacing(5)

        prog_text_row = QHBoxLayout()
        prog_text_row.setContentsMargins(0, 0, 0, 0)
        prog_text_row.setSpacing(8)
        self._global_status_lbl = QLabel("就绪", self._progress_box)
        self._global_status_lbl.setProperty("role", "subtitle")
        self._global_status_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        prog_text_row.addWidget(self._global_status_lbl, 1)

        self._global_elapsed_lbl = QLabel("00:00", self._progress_box)
        self._global_elapsed_lbl.setProperty("role", "muted")
        self._global_elapsed_lbl.setProperty("mono", True)
        prog_text_row.addWidget(self._global_elapsed_lbl, 0)
        prog_lay.addLayout(prog_text_row)

        self._global_progress_bar = QProgressBar(self._progress_box)
        self._global_progress_bar.setRange(0, 100)
        self._global_progress_bar.setValue(0)
        self._global_progress_bar.setTextVisible(False)
        self._global_progress_bar.setFixedHeight(7)
        prog_lay.addWidget(self._global_progress_bar)
        self._progress_box.setVisible(False)
        bar_lay.addWidget(self._progress_box)

        # Full-width high-contrast CTA button
        self._cta_btn = QPushButton("开始转换", self._action_bar)
        self._cta_btn.setObjectName("PrimaryConvertCtaBtn")
        self._cta_btn.setProperty("variant", "primary")
        self._cta_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cta_btn.setMinimumHeight(40)
        self._cta_btn.setIconSize(QSize(15, 15))
        self._cta_btn.setEnabled(False)
        self._cta_btn.clicked.connect(self._on_cta_clicked)
        bar_lay.addWidget(self._cta_btn)

        root.addWidget(self._action_bar, 0)

        self.set_options(self._options, emit=False)
        self.apply_theme(self._tokens)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _make_section_label(text: str, parent: Optional[QWidget] = None) -> QLabel:
        lbl = QLabel(text, parent)
        lbl.setProperty("role", "micro")
        return lbl

    @property
    def cta_button(self) -> QPushButton:
        return self._cta_btn

    @property
    def advanced_section(self) -> CollapsibleSection:
        return self._advanced_section

    @property
    def preset_buttons(self) -> dict[PresetId, QPushButton]:
        return self._preset_buttons

    @property
    def after_convert_combo(self) -> QComboBox:
        return self._after_convert_combo

    @property
    def body_only_checkbox(self) -> QCheckBox:
        return self._chk_body_only

    @property
    def body_only_keep_toc_checkbox(self) -> QCheckBox:
        return self._chk_body_only_keep_toc

    @property
    def body_only_sub_row(self) -> QFrame:
        return self._body_only_sub_row

    @property
    def open_zones_button(self) -> IconButton:
        return self._btn_open_zones

    def after_convert_action(self) -> str:
        """Return active after-convert automation action key."""
        return self._after_convert_action

    def set_after_convert_action(self, action: str, *, emit: bool = False) -> None:
        """Synchronize after-convert automation action from SettingsPage / MainWindow."""
        norm = normalize_after_convert_action(action)
        changed = norm != self._after_convert_action
        self._after_convert_action = norm
        self._syncing = True
        try:
            self._select_combo_data(self._after_convert_combo, norm)
        finally:
            self._syncing = False
        if emit and changed:
            self.after_convert_action_changed.emit(norm)

    # ------------------------------------------------------------------
    # Public Options API
    # ------------------------------------------------------------------

    def set_options(self, options: ConvertOptions, *, emit: bool = False) -> None:
        """Push global ``ConvertOptions`` into all controls (ignores per-file page_range)."""
        body_only = bool(getattr(options, "body_only", False))
        keep_toc = bool(getattr(options, "body_only_keep_toc", False))

        opts = options.copy()
        _copy_passthrough_attrs(options, opts)
        opts.page_range = ""
        opts.selected_pages = None
        setattr(opts, "body_only", body_only)
        setattr(opts, "body_only_keep_toc", keep_toc)
        self._body_only = body_only
        self._body_only_keep_toc = keep_toc
        self._options = opts

        self._syncing = True
        try:
            for mode, card in self._mode_cards.items():
                card.set_selected(mode == opts.mode)

            for pid, btn in self._preset_buttons.items():
                btn.setChecked(pid == opts.preset)

            self._chk_body_only.setChecked(body_only)
            self._chk_body_only_keep_toc.setChecked(keep_toc)
            self._sync_body_only_sub_visibility(body_only)

            has_custom_dir = bool(opts.output_dir.strip())
            self._output_seg.set_current_key("custom_dir" if has_custom_dir else "same_dir", emit=False)
            self._custom_dir_row.setVisible(has_custom_dir)
            self._output_dir_edit.setText(opts.output_dir)

            self._select_combo_data(self._conflict_combo, opts.conflict_policy)
            self._select_combo_data(self._ocr_combo, opts.ocr_mode)
            self._select_combo_data(self._hf_combo, opts.hf_mode)

            self._chk_keep_images.setChecked(bool(opts.keep_images))
            self._chk_remove_watermarks.setChecked(bool(opts.remove_watermarks))
            self._chk_enhance_tables.setChecked(bool(opts.enhance_tables))
            self._chk_merge_tables.setChecked(bool(opts.merge_cross_page_tables))
            self._chk_multi_column.setChecked(bool(opts.multi_column_strict))
            self._refresh_preset_styles()
            self._refresh_advanced_summary()
        finally:
            self._syncing = False

        if emit:
            self.options_changed.emit(self.get_options())

    def get_options(self) -> ConvertOptions:
        """Return current global ``ConvertOptions`` (always empty ``page_range``)."""
        copied = self._options.copy(page_range="", selected_pages=None)
        _copy_passthrough_attrs(self._options, copied)
        copied.page_range = ""
        copied.selected_pages = None
        setattr(copied, "body_only", bool(self._body_only))
        setattr(copied, "body_only_keep_toc", bool(self._body_only_keep_toc))
        return copied

    def options(self) -> ConvertOptions:
        """Alias for ``get_options()``."""
        return self.get_options()

    def set_body_only(
        self,
        enabled: bool,
        *,
        keep_toc: Optional[bool] = None,
        emit: bool = True,
    ) -> ConvertOptions:
        """Programmatically toggle book body-only mode (and optional keep-TOC)."""
        opts = self.get_options()
        setattr(opts, "body_only", bool(enabled))
        if keep_toc is not None:
            setattr(opts, "body_only_keep_toc", bool(keep_toc))
        self.set_options(opts, emit=emit)
        return self.get_options()

    def select_preset(self, preset_id: PresetId, *, emit: bool = True) -> ConvertOptions:
        """Apply one of the 4 frozen presets from ``core/presets.py``."""
        body_only = self._body_only
        keep_toc = self._body_only_keep_toc
        updated = apply_preset(preset_id, base=self._options)
        _copy_passthrough_attrs(self._options, updated)
        updated.page_range = ""
        updated.selected_pages = None
        setattr(updated, "body_only", body_only)
        setattr(updated, "body_only_keep_toc", keep_toc)
        self.set_options(updated, emit=emit)
        return self.get_options()

    def set_output_dir(self, directory: str, *, emit: bool = True) -> None:
        """Programmatically set custom output directory (or empty for source dir)."""
        cleaned = (directory or "").strip()
        self._options.output_dir = cleaned
        self.set_options(self._options, emit=emit)

    def set_queue_summary(
        self,
        convertible_count: int,
        total_count: int,
        *,
        locked_count: int = 0,
        empty_pages_count: int = 0,
    ) -> None:
        """Update primary CTA count & enabled state based on queue readiness."""
        self._convertible_count = max(0, int(convertible_count))
        self._total_count = max(0, int(total_count))
        self._locked_count = max(0, int(locked_count))
        self._empty_pages_count = max(0, int(empty_pages_count))
        self._refresh_cta()

    def set_converting(
        self,
        is_converting: bool,
        *,
        progress_pct: Optional[float] = None,
        status_text: Optional[str] = None,
        elapsed_sec: Optional[float] = None,
        show_progress_bar: Optional[bool] = None,
    ) -> None:
        """Switch CTA between ``开始转换`` and ``停止`` and update global progress."""
        self._is_converting = bool(is_converting)
        if progress_pct is not None:
            pct = max(0, min(100, int(round(progress_pct))))
            self._global_progress_bar.setValue(pct)
        if status_text is not None:
            self._raw_status_text = status_text
            self._refresh_elided_status()
        if elapsed_sec is not None:
            self._global_elapsed_lbl.setText(_format_clock(elapsed_sec))

        if show_progress_bar is not None:
            self._progress_box.setVisible(bool(show_progress_bar))
        else:
            self._progress_box.setVisible(self._is_converting)

        self._refresh_cta()

    def _refresh_elided_status(self) -> None:
        avail = max(140, self._action_bar.width() - 88)
        elided = self._global_status_lbl.fontMetrics().elidedText(
            self._raw_status_text,
            Qt.TextElideMode.ElideRight,
            avail,
        )
        self._global_status_lbl.setText(elided)
        self._global_status_lbl.setToolTip(self._raw_status_text)

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        self._refresh_elided_status()

    # ------------------------------------------------------------------
    # Internal Event Handlers
    # ------------------------------------------------------------------

    @staticmethod
    def _select_combo_data(combo: QComboBox, target: object) -> None:
        for i in range(combo.count()):
            if combo.itemData(i) == target:
                combo.setCurrentIndex(i)
                return

    def _on_mode_selected(self, mode: ConvertMode) -> None:
        if self._syncing:
            return
        self._options.mode = mode
        for m, card in self._mode_cards.items():
            card.set_selected(m == mode)
        self.options_changed.emit(self.get_options())

    def _on_output_mode_changed(self, key: str) -> None:
        if self._syncing:
            return
        is_custom = key == "custom_dir"
        self._custom_dir_row.setVisible(is_custom)
        if not is_custom:
            self._options.output_dir = ""
        else:
            self._options.output_dir = self._output_dir_edit.text().strip()
        self.options_changed.emit(self.get_options())

    def _browse_output_dir(self) -> None:
        start_dir = self._output_dir_edit.text().strip() or ""
        chosen = QFileDialog.getExistingDirectory(self, "选择 Word 输出目录", start_dir)
        if chosen:
            self._output_dir_edit.setText(chosen)

    def _sync_body_only_sub_visibility(self, enabled: bool) -> None:
        flag = bool(enabled)
        self._body_only_sub_row.setVisible(flag)
        self._chk_body_only_keep_toc.setEnabled(flag)

    def _on_body_only_toggled(self, checked: bool) -> None:
        self._sync_body_only_sub_visibility(checked)
        self._on_control_edited()

    def _on_control_edited(self, *_args: object) -> None:
        if self._syncing:
            return
        if self._output_seg.current_key() == "custom_dir":
            self._options.output_dir = self._output_dir_edit.text().strip()
        else:
            self._options.output_dir = ""

        conflict_data = self._conflict_combo.currentData()
        if isinstance(conflict_data, ConflictPolicy):
            self._options.conflict_policy = conflict_data

        ocr_data = self._ocr_combo.currentData()
        if isinstance(ocr_data, OCRMode):
            self._options.ocr_mode = ocr_data

        hf_data = self._hf_combo.currentData()
        if isinstance(hf_data, HeaderFooterMode):
            self._options.hf_mode = hf_data

        self._body_only = self._chk_body_only.isChecked()
        self._body_only_keep_toc = self._chk_body_only_keep_toc.isChecked()
        setattr(self._options, "body_only", self._body_only)
        setattr(self._options, "body_only_keep_toc", self._body_only_keep_toc)

        self._options.keep_images = self._chk_keep_images.isChecked()
        self._options.remove_watermarks = self._chk_remove_watermarks.isChecked()
        self._options.enhance_tables = self._chk_enhance_tables.isChecked()
        self._options.merge_cross_page_tables = self._chk_merge_tables.isChecked()
        self._options.multi_column_strict = self._chk_multi_column.isChecked()

        self._refresh_advanced_summary()
        self.options_changed.emit(self.get_options())

    def _on_after_convert_changed(self, *_args: object) -> None:
        if self._syncing:
            return
        norm = normalize_after_convert_action(self._after_convert_combo.currentData())
        if norm != self._after_convert_action:
            self._after_convert_action = norm
            self.after_convert_action_changed.emit(norm)

    def _on_cta_clicked(self) -> None:
        if self._is_converting:
            self.stop_clicked.emit()
        else:
            self.start_clicked.emit()

    def _refresh_advanced_summary(self) -> None:
        ocr_short = {
            OCRMode.AUTO: "自动",
            OCRMode.FORCE: "强制",
            OCRMode.OFF: "关闭",
        }.get(self._options.ocr_mode, "自动")
        hf_short = {
            HeaderFooterMode.NATIVE: "原生页眉",
            HeaderFooterMode.IGNORE: "忽略页眉",
            HeaderFooterMode.KEEP_BODY: "保留正文",
        }.get(self._options.hf_mode, "原生页眉")
        extras = []
        if self._options.remove_watermarks:
            extras.append("去水印")
        if self._options.enhance_tables:
            extras.append("表格增强")
        summary = " · ".join([ocr_short, hf_short, *extras[:1]])
        self._advanced_section.set_summary(summary)

    def _refresh_cta(self) -> None:
        t = self._tokens
        if self._is_converting:
            self._cta_btn.setText("停止")
            self._cta_btn.setToolTip("停止 (Esc)")
            self._cta_btn.setProperty("variant", "danger")
            self._cta_btn.setEnabled(True)
            self._cta_btn.setIcon(get_icon("stop", 14, t.danger_fg, theme=t))
        else:
            n = self._convertible_count
            if n > 0:
                start_shortcut = "⌘↩" if sys.platform == "darwin" else "Ctrl+Enter"
                self._cta_btn.setText(f"开始转换 ({n})")
                self._cta_btn.setToolTip(f"开始转换 ({start_shortcut})")
                self._cta_btn.setEnabled(True)
            elif self._empty_pages_count > 0:
                self._cta_btn.setText("请至少勾选 1 页")
                self._cta_btn.setToolTip("请至少勾选 1 页")
                self._cta_btn.setEnabled(False)
            elif self._locked_count > 0:
                self._cta_btn.setText(f"请先解锁 ({self._locked_count})")
                self._cta_btn.setToolTip("请先输入打开密码")
                self._cta_btn.setEnabled(False)
            else:
                self._cta_btn.setText("开始转换")
                self._cta_btn.setToolTip("")
                self._cta_btn.setEnabled(False)
            self._cta_btn.setProperty("variant", "primary")
            ic_col = t.cta_fg if self._cta_btn.isEnabled() else t.btn_disabled_fg
            self._cta_btn.setIcon(get_icon("play", 14, ic_col, theme=t))
        _repolish(self._cta_btn)

    def _refresh_preset_styles(self) -> None:
        t = self._tokens
        for pid, _label, icon_name in _PRESET_UI_META:
            btn = self._preset_buttons[pid]
            checked = btn.isChecked()
            if checked:
                btn.setStyleSheet(
                    f"QPushButton#{btn.objectName()} {{"
                    f" background-color: {t.accent_soft};"
                    f" color: {t.accent};"
                    f" border: 1.5px solid {t.accent};"
                    f" border-radius: 8px;"
                    f" font-weight: 600;"
                    f" padding: 5px 10px;"
                    f"}}"
                )
                btn.setIcon(get_icon(icon_name, 14, t.accent, theme=t))
            else:
                btn.setStyleSheet(
                    f"QPushButton#{btn.objectName()} {{"
                    f" background-color: {t.bg_surface};"
                    f" color: {t.text_primary};"
                    f" border: 1px solid {t.border};"
                    f" border-radius: 8px;"
                    f" font-weight: 500;"
                    f" padding: 5px 10px;"
                    f"}}"
                    f"QPushButton#{btn.objectName()}:hover {{"
                    f" background-color: {t.bg_hover};"
                    f" border-color: {t.border_strong};"
                    f"}}"
                )
                btn.setIcon(get_icon(icon_name, 14, t.icon_default, theme=t))

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        t = self._tokens
        for card in self._mode_cards.values():
            card.apply_theme(t)
        self._refresh_preset_styles()
        self._output_seg.apply_theme(t)
        self._advanced_section.apply_theme(t)
        self._btn_open_zones.apply_theme(t)
        self._btn_browse_dir.setIcon(
            get_icon("folder-open", 13, t.icon_default, theme=t)
        )
        self._chk_body_only.setStyleSheet(
            f"QCheckBox#BodyOnlyCheckBox {{ font-size: 12px; font-weight: 600; color: {t.text_primary}; spacing: 6px; }}"
        )
        self._chk_body_only_keep_toc.setStyleSheet(
            f"QCheckBox#BodyOnlyKeepTocCheckBox {{ font-size: 12px; color: {t.text_secondary}; spacing: 6px; }}"
            f"QCheckBox#BodyOnlyKeepTocCheckBox:disabled {{ color: {t.btn_disabled_fg}; }}"
        )
        self._body_only_sub_row.setStyleSheet(
            f"QFrame#BodyOnlySubRow {{"
            f" background: transparent;"
            f" border: none;"
            f" border-left: 2px solid {t.accent_border};"
            f" margin-left: 7px;"
            f"}}"
        )
        self._refresh_cta()
        _repolish(self._book_filter_card)
        _repolish(self._output_card)
        _repolish(self._action_bar)


__all__ = ["ConfigPanel", "normalize_after_convert_action"]
