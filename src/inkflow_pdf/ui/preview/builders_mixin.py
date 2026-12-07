"""Sub-view widget tree builders for the pages canvas tab and preflight report tab."""

from __future__ import annotations

import sys

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)

from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.ui.widgets.common import (
    Divider,
    EmptyStateWidget,
    IconButton,
    SegmentedControl,
    StatusBadge,
)

from .thumbs import (
    PageThumbListModel,
    PageThumbListView,
)
from .cards import (
    _MetricTile,
    _WarningRowCard,
    _ZoneTogglePill,
)
from .zone_canvas import (
    PdfZoneCanvas,
)

class PreviewBuildersMixin:
    """Sub-view widget tree builders for the pages canvas tab and preflight report tab."""


    # ------------------------------------------------------------------
    # Sub-view Builders
    # ------------------------------------------------------------------

    def _build_pages_view(self) -> QWidget:
        host = QWidget(self)
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._pages_state_stack = QStackedWidget(host)

        # State 0: Empty / No selection
        self._empty_preview = EmptyStateWidget(
            "eye",
            "选择文件预览",
            "",
            theme=self._tokens,
            parent=host,
        )
        self._pages_state_stack.addWidget(self._empty_preview)  # 0

        # State 1: Locked PDF prompt
        self._locked_preview = EmptyStateWidget(
            "lock",
            "输入密码解锁",
            "",
            icon_tone="warn",
            theme=self._tokens,
            parent=host,
        )
        locked_btn = QPushButton("解锁", self._locked_preview)
        locked_btn.setProperty("variant", "primary")
        locked_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_locked_unlock = self._locked_preview.add_action(
            locked_btn,
            self._on_unlock_clicked,
            variant="primary",
            icon_name="unlock",
        )
        self._pages_state_stack.addWidget(self._locked_preview)  # 1

        # State 2: Invalid / Error PDF
        self._invalid_preview = EmptyStateWidget(
            "x-circle",
            "无法预览",
            "",
            icon_tone="err",
            theme=self._tokens,
            parent=host,
        )
        self._pages_state_stack.addWidget(self._invalid_preview)  # 2

        # State 3: Active PDF Viewer + Thumbnail Strip
        viewer = QWidget(host)
        v_lay = QVBoxLayout(viewer)
        v_lay.setContentsMargins(0, 0, 0, 0)
        v_lay.setSpacing(6)

        # Selection toolbar
        sel_bar = QFrame(viewer)
        sel_bar.setProperty("summaryStrip", True)
        sb_lay = QHBoxLayout(sel_bar)
        sb_lay.setContentsMargins(8, 4, 6, 4)
        sb_lay.setSpacing(4)

        self._sel_count_badge = StatusBadge("已选 0/0 页", tone="info", parent=sel_bar)
        sb_lay.addWidget(self._sel_count_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        sb_lay.addStretch(1)

        self._btn_sel_all = QPushButton("全选", sel_bar)
        self._btn_sel_inv = QPushButton("反选", sel_bar)
        self._btn_sel_clr = QPushButton("清除", sel_bar)
        for btn, handler in (
            (self._btn_sel_all, self._on_select_all),
            (self._btn_sel_inv, self._on_invert_selection),
            (self._btn_sel_clr, self._on_clear_selection),
        ):
            btn.setProperty("variant", "ghost")
            btn.setProperty("compact", True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(handler)
            sb_lay.addWidget(btn)

        sel_div = Divider(Qt.Orientation.Vertical, sel_bar)
        sel_div.setFixedHeight(16)
        sb_lay.addWidget(sel_div, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_zone_edit = _ZoneTogglePill("识别区域", sel_bar)
        self._btn_zone_edit.setObjectName("ZoneEditToggleBtn")
        self._btn_zone_edit.setCheckable(True)
        self._btn_zone_edit.setProperty("compact", True)
        self._btn_zone_edit.setIconSize(QSize(13, 13))
        self._btn_zone_edit.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zone_edit.toggled.connect(self._on_zone_edit_toggled)
        sb_lay.addWidget(self._btn_zone_edit, 0, Qt.AlignmentFlag.AlignVCenter)
        v_lay.addWidget(sel_bar)

        # Compact 28px zone edit bar (only visible when 识别区域 is checked)
        self._zone_bar = QFrame(viewer)
        self._zone_bar.setObjectName("PreviewZoneBar")
        self._zone_bar.setProperty("summaryStrip", True)
        self._zone_bar.setFixedHeight(28)
        zb_lay = QHBoxLayout(self._zone_bar)
        zb_lay.setContentsMargins(8, 2, 8, 2)
        zb_lay.setSpacing(4)

        self._btn_zone_header = QPushButton("页眉", self._zone_bar)
        self._btn_zone_header.setObjectName("ZoneHeaderToggleBtn")
        self._btn_zone_header.setCheckable(True)
        self._btn_zone_header.setProperty("compact", True)
        self._btn_zone_header.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zone_header.clicked.connect(self._on_zone_header_clicked)
        zb_lay.addWidget(self._btn_zone_header, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_zone_footer = QPushButton("页脚", self._zone_bar)
        self._btn_zone_footer.setObjectName("ZoneFooterToggleBtn")
        self._btn_zone_footer.setCheckable(True)
        self._btn_zone_footer.setProperty("compact", True)
        self._btn_zone_footer.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zone_footer.clicked.connect(self._on_zone_footer_clicked)
        zb_lay.addWidget(self._btn_zone_footer, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_zone_silhouette = QPushButton("叠影", self._zone_bar)
        self._btn_zone_silhouette.setObjectName("ZoneSilhouetteToggleBtn")
        self._btn_zone_silhouette.setCheckable(True)
        self._btn_zone_silhouette.setChecked(True)
        self._btn_zone_silhouette.setProperty("compact", True)
        self._btn_zone_silhouette.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zone_silhouette.toggled.connect(self._on_zone_silhouette_toggled)
        zb_lay.addWidget(self._btn_zone_silhouette, 0, Qt.AlignmentFlag.AlignVCenter)

        zb_lay.addStretch(1)

        self._btn_zone_reset = QPushButton("重置", self._zone_bar)
        self._btn_zone_reset.setObjectName("ZoneResetBtn")
        self._btn_zone_reset.setProperty("variant", "ghost")
        self._btn_zone_reset.setProperty("compact", True)
        self._btn_zone_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zone_reset.clicked.connect(self._on_zone_reset_clicked)
        zb_lay.addWidget(self._btn_zone_reset, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_zone_apply_all = QPushButton("应用全部", self._zone_bar)
        self._btn_zone_apply_all.setObjectName("ZoneApplyAllBtn")
        self._btn_zone_apply_all.setProperty("variant", "outline")
        self._btn_zone_apply_all.setProperty("compact", True)
        self._btn_zone_apply_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_zone_apply_all.clicked.connect(self._on_zone_apply_all_clicked)
        self._btn_zone_apply_all.setVisible(False)
        zb_lay.addWidget(self._btn_zone_apply_all, 0, Qt.AlignmentFlag.AlignVCenter)

        self._zone_bar.setVisible(False)
        v_lay.addWidget(self._zone_bar)

        # Split area: left thumbnail QListView + right HD canvas
        split_row = QHBoxLayout()
        split_row.setContentsMargins(0, 0, 0, 0)
        split_row.setSpacing(8)

        self._thumb_model = PageThumbListModel(viewer)
        self._thumb_list = PageThumbListView(
            self._thumb_model,
            theme=self._tokens,
            thumb_requester=self._request_page_thumb,
            parent=viewer,
        )
        self._thumb_list.page_toggled.connect(self._on_page_toggled)
        self._thumb_list.page_activated.connect(self.jump_to_page)
        split_row.addWidget(self._thumb_list, 0)

        # Right canvas column
        canvas_card = QFrame(viewer)
        canvas_card.setProperty("card", True)
        c_lay = QVBoxLayout(canvas_card)
        c_lay.setContentsMargins(8, 6, 8, 8)
        c_lay.setSpacing(6)

        # Canvas toolbar (page nav + zoom controls)
        nav_row = QHBoxLayout()
        nav_row.setContentsMargins(0, 0, 0, 0)
        nav_row.setSpacing(4)

        self._btn_prev_page = IconButton("chevron-left", tooltip="上一页 (← / PgUp)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_prev_page.clicked.connect(lambda: self.jump_to_page(self._active_page - 1))
        nav_row.addWidget(self._btn_prev_page, 0, Qt.AlignmentFlag.AlignVCenter)

        self._page_num_edit = QLineEdit("1", canvas_card)
        self._page_num_edit.setObjectName("PreviewPageInput")
        self._page_num_edit.setProperty("mono", True)
        self._page_num_edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._page_num_edit.setFixedSize(40, 26)
        self._page_num_edit.returnPressed.connect(self._on_page_input_commit)
        nav_row.addWidget(self._page_num_edit, 0, Qt.AlignmentFlag.AlignVCenter)

        self._page_total_lbl = QLabel("/ 1", canvas_card)
        self._page_total_lbl.setProperty("role", "muted")
        self._page_total_lbl.setProperty("mono", True)
        self._page_total_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._page_total_lbl.setFixedHeight(26)
        nav_row.addWidget(self._page_total_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_next_page = IconButton("chevron-right", tooltip="下一页 (→ / PgDn)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_next_page.clicked.connect(lambda: self.jump_to_page(self._active_page + 1))
        nav_row.addWidget(self._btn_next_page, 0, Qt.AlignmentFlag.AlignVCenter)

        nav_row.addStretch(1)

        mod_key = "⌘" if sys.platform == "darwin" else "Ctrl+"
        self._btn_zoom_out = IconButton("zoom-out", tooltip=f"缩小 ({mod_key}-)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_zoom_out.clicked.connect(lambda: self._step_zoom(-0.2))
        nav_row.addWidget(self._btn_zoom_out, 0, Qt.AlignmentFlag.AlignVCenter)

        self._zoom_lbl = QLabel("适应", canvas_card)
        self._zoom_lbl.setProperty("role", "muted")
        self._zoom_lbl.setProperty("mono", True)
        self._zoom_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._zoom_lbl.setMinimumWidth(38)
        self._zoom_lbl.setFixedHeight(26)
        nav_row.addWidget(self._zoom_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_zoom_in = IconButton("zoom-in", tooltip=f"放大 ({mod_key}+)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_zoom_in.clicked.connect(lambda: self._step_zoom(0.2))
        nav_row.addWidget(self._btn_zoom_in, 0, Qt.AlignmentFlag.AlignVCenter)

        self._btn_fit_width = IconButton("fit-width", tooltip=f"适应宽度 ({mod_key}0)", icon_size=14, button_size=26, theme=self._tokens, parent=canvas_card)
        self._btn_fit_width.clicked.connect(self._set_fit_width)
        nav_row.addWidget(self._btn_fit_width, 0, Qt.AlignmentFlag.AlignVCenter)

        c_lay.addLayout(nav_row)
        c_lay.addWidget(Divider(Qt.Orientation.Horizontal, canvas_card))

        # Canvas scroll area
        self._canvas_scroll = QScrollArea(canvas_card)
        self._canvas_scroll.setWidgetResizable(True)
        self._canvas_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._canvas_scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._canvas_scroll.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._thumb_list.installEventFilter(self)
        self._canvas_scroll.installEventFilter(self)
        self._canvas_scroll.viewport().installEventFilter(self)

        self._canvas_holder = QWidget(self._canvas_scroll)
        holder_lay = QVBoxLayout(self._canvas_holder)
        holder_lay.setContentsMargins(8, 8, 8, 8)
        holder_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._canvas = PdfZoneCanvas("正在渲染页面...", theme=self._tokens, parent=self._canvas_holder)
        self._canvas_label = self._canvas
        self._canvas.zones_committed.connect(self._on_canvas_zones_committed)
        self._canvas.edit_exit_requested.connect(lambda: self.set_zone_edit_mode(False))
        holder_lay.addWidget(self._canvas, 0, Qt.AlignmentFlag.AlignCenter)

        self._canvas_scroll.setWidget(self._canvas_holder)
        c_lay.addWidget(self._canvas_scroll, 1)

        split_row.addWidget(canvas_card, 1)
        v_lay.addLayout(split_row, 1)

        self._pages_state_stack.addWidget(viewer)  # 3
        lay.addWidget(self._pages_state_stack, 1)
        return host

    def _build_report_view(self) -> QWidget:
        host = QWidget(self)
        lay = QVBoxLayout(host)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        self._report_state_stack = QStackedWidget(host)

        self._empty_report = EmptyStateWidget(
            "check-circle",
            "暂无报告",
            "",
            theme=self._tokens,
            parent=host,
        )
        self._report_state_stack.addWidget(self._empty_report)  # 0

        # Active report scrollable body
        scroll = QScrollArea(host)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        body_w = QWidget(scroll)
        body = QVBoxLayout(body_w)
        body.setContentsMargins(2, 2, 2, 6)
        body.setSpacing(10)

        # Header summary card
        self._rep_header_card = QFrame(body_w)
        self._rep_header_card.setProperty("card", True)
        rh_lay = QVBoxLayout(self._rep_header_card)
        rh_lay.setContentsMargins(12, 10, 12, 10)
        rh_lay.setSpacing(8)

        rh_top = QHBoxLayout()
        rh_top.setContentsMargins(0, 0, 0, 0)
        rh_top.setSpacing(8)
        self._rep_title_lbl = QLabel("质量体检", self._rep_header_card)
        self._rep_title_lbl.setProperty("role", "section")
        self._rep_title_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        rh_top.addWidget(self._rep_title_lbl, 1)

        self._rep_status_badge = StatusBadge("转换完成", tone="ok", parent=self._rep_header_card)
        rh_top.addWidget(self._rep_status_badge, 0)
        rh_lay.addLayout(rh_top)

        self._rep_meta_lbl = QLabel("", self._rep_header_card)
        self._rep_meta_lbl.setProperty("role", "muted")
        self._rep_meta_lbl.setWordWrap(True)
        rh_lay.addWidget(self._rep_meta_lbl)

        # Quick open/reveal row
        self._rep_actions_row = QWidget(self._rep_header_card)
        ra_lay = QHBoxLayout(self._rep_actions_row)
        ra_lay.setContentsMargins(0, 2, 0, 0)
        ra_lay.setSpacing(8)
        self._btn_rep_open = QPushButton("打开 Word", self._rep_actions_row)
        self._btn_rep_open.setProperty("variant", "primary")
        self._btn_rep_open.setProperty("compact", True)
        self._btn_rep_open.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_rep_open.clicked.connect(self._on_open_output_clicked)
        ra_lay.addWidget(self._btn_rep_open)

        self._btn_rep_reveal = QPushButton("定位文件夹", self._rep_actions_row)
        self._btn_rep_reveal.setProperty("variant", "outline")
        self._btn_rep_reveal.setProperty("compact", True)
        self._btn_rep_reveal.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_rep_reveal.clicked.connect(self._on_reveal_output_clicked)
        ra_lay.addWidget(self._btn_rep_reveal)
        ra_lay.addStretch(1)
        rh_lay.addWidget(self._rep_actions_row)

        # Diagnostic actions row: Copy report summary (all states) + Apply recommended preset (preflight)
        self._rep_diag_row = QWidget(self._rep_header_card)
        rd_lay = QHBoxLayout(self._rep_diag_row)
        rd_lay.setContentsMargins(0, 2, 0, 0)
        rd_lay.setSpacing(6)

        self._btn_copy_report = QPushButton("复制摘要", self._rep_diag_row)
        self._btn_copy_report.setObjectName("ReportCopySummaryBtn")
        self._btn_copy_report.setProperty("variant", "outline")
        self._btn_copy_report.setProperty("compact", True)
        self._btn_copy_report.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_copy_report.setIconSize(QSize(13, 13))
        self._btn_copy_report.clicked.connect(self.copy_report_summary)
        rd_lay.addWidget(self._btn_copy_report)

        self._btn_apply_preset = QPushButton("套用推荐预设", self._rep_diag_row)
        self._btn_apply_preset.setObjectName("ReportApplyPresetBtn")
        self._btn_apply_preset.setProperty("variant", "accent")
        self._btn_apply_preset.setProperty("compact", True)
        self._btn_apply_preset.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_apply_preset.setIconSize(QSize(13, 13))
        self._btn_apply_preset.clicked.connect(self._on_apply_preset_clicked)
        self._btn_apply_preset.setVisible(False)
        rd_lay.addWidget(self._btn_apply_preset)

        rd_lay.addStretch(1)
        rh_lay.addWidget(self._rep_diag_row)
        body.addWidget(self._rep_header_card)

        # Gentle book preflight recommendation banner (looks_like_book & not body_only)
        self._book_recommend_card = QFrame(body_w)
        self._book_recommend_card.setObjectName("BookRecommendBanner")
        self._book_recommend_card.setProperty("banner", True)
        self._book_recommend_card.setProperty("tone", "info")
        br_lay = QHBoxLayout(self._book_recommend_card)
        br_lay.setContentsMargins(11, 8, 10, 8)
        br_lay.setSpacing(8)

        self._book_rec_icon = QLabel(self._book_recommend_card)
        self._book_rec_icon.setFixedSize(16, 16)
        self._book_rec_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        br_lay.addWidget(self._book_rec_icon, 0, Qt.AlignmentFlag.AlignVCenter)

        self._book_rec_lbl = QLabel("检测到书籍版式", self._book_recommend_card)
        self._book_rec_lbl.setObjectName("BookRecommendLabel")
        self._book_rec_lbl.setWordWrap(True)
        br_lay.addWidget(self._book_rec_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._btn_enable_body_only = QPushButton("开启专注正文", self._book_recommend_card)
        self._btn_enable_body_only.setObjectName("ReportEnableBodyOnlyBtn")
        self._btn_enable_body_only.setProperty("variant", "accent")
        self._btn_enable_body_only.setProperty("compact", True)
        self._btn_enable_body_only.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_enable_body_only.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_enable_body_only.setIconSize(QSize(13, 13))
        self._btn_enable_body_only.clicked.connect(self._on_enable_body_only_clicked)
        br_lay.addWidget(self._btn_enable_body_only, 0, Qt.AlignmentFlag.AlignVCenter)

        self._book_recommend_card.setVisible(False)
        body.addWidget(self._book_recommend_card)

        # KPI Grid (2 columns x 3 rows + optional full-width skipped non-body tile)
        kpi_grid = QGridLayout()
        kpi_grid.setContentsMargins(0, 0, 0, 0)
        kpi_grid.setHorizontalSpacing(8)
        kpi_grid.setVerticalSpacing(8)

        self._tile_elapsed = _MetricTile("转换耗时", "—", theme=self._tokens, parent=body_w)
        self._tile_pages = _MetricTile("转换页数", "—", theme=self._tokens, parent=body_w)
        self._tile_chars = _MetricTile("提取字数", "—", theme=self._tokens, parent=body_w)
        self._tile_tables = _MetricTile("识别表格", "—", theme=self._tokens, parent=body_w)
        self._tile_images = _MetricTile("提取图片", "—", theme=self._tokens, parent=body_w)
        self._tile_ocr = _MetricTile("OCR 页数", "—", theme=self._tokens, parent=body_w)
        self._tile_skipped_non_body = _MetricTile(
            "已过滤非正文页", "—", theme=self._tokens, parent=body_w
        )
        self._tile_skipped_non_body.setObjectName("ReportSkippedNonBodyTile")
        self._tile_skipped_non_body.apply_theme(self._tokens)
        self._tile_skipped_non_body.setVisible(False)

        self._metric_tiles: list[_MetricTile] = [
            self._tile_elapsed,
            self._tile_pages,
            self._tile_chars,
            self._tile_tables,
            self._tile_images,
            self._tile_ocr,
        ]
        for idx, tile in enumerate(self._metric_tiles):
            kpi_grid.addWidget(tile, idx // 2, idx % 2)
        kpi_grid.addWidget(self._tile_skipped_non_body, 3, 0, 1, 2)
        self._metric_tiles.append(self._tile_skipped_non_body)
        body.addLayout(kpi_grid)

        # Per-page warnings card
        self._warnings_card = QFrame(body_w)
        self._warnings_card.setProperty("card", True)
        wc_lay = QVBoxLayout(self._warnings_card)
        wc_lay.setContentsMargins(12, 10, 12, 10)
        wc_lay.setSpacing(6)

        w_head = QHBoxLayout()
        w_head.setContentsMargins(0, 0, 0, 0)
        self._warnings_title_lbl = QLabel("逐页提示", self._warnings_card)
        self._warnings_title_lbl.setProperty("role", "section")
        w_head.addWidget(self._warnings_title_lbl)
        w_head.addStretch(1)
        self._warnings_hint_lbl = QLabel("点击跳页", self._warnings_card)
        self._warnings_hint_lbl.setProperty("role", "muted")
        w_head.addWidget(self._warnings_hint_lbl)
        wc_lay.addLayout(w_head)

        self._warnings_list_lay = QVBoxLayout()
        self._warnings_list_lay.setContentsMargins(0, 2, 0, 0)
        self._warnings_list_lay.setSpacing(6)
        wc_lay.addLayout(self._warnings_list_lay)
        self._warning_buttons: list[_WarningRowCard] = []
        body.addWidget(self._warnings_card)

        # Prominent Force-OCR Recovery CTA
        self._btn_force_ocr = QPushButton("强制 OCR 重转", body_w)
        self._btn_force_ocr.setObjectName("ReportForceOcrBtn")
        self._btn_force_ocr.setProperty("variant", "outline")
        self._btn_force_ocr.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_force_ocr.setMinimumHeight(38)
        self._btn_force_ocr.setIconSize(QSize(15, 15))
        self._btn_force_ocr.clicked.connect(self._on_force_ocr_clicked)
        body.addWidget(self._btn_force_ocr)

        body.addStretch(1)
        scroll.setWidget(body_w)
        self._report_state_stack.addWidget(scroll)  # 1
        lay.addWidget(self._report_state_stack, 1)
        return host
