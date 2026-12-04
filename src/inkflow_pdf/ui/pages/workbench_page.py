"""Main conversion workbench page implementing ``WorkbenchProtocol``.

Integrates:
- State 0 centered ``DropZoneWidget`` <-> State 1 compact toolbar + virtualized
  ``QueueListView`` + per-file ``SelectedItemQuickBar``
- Whole-window drag-and-drop file/folder ingestion with recursive ``.pdf`` scan
- Right-hand ``SegmentedControl`` switching between Tab A (``ConfigPanel``) and
  Tab B (``PreviewPanel`` — visual page selection & conversion quality report)
- Strict per-file isolation for ``page_range``, ``selected_pages``, and
  in-memory ``password`` (never written to disk, never mixed into global config)
- Real-time bidirectional sync between per-file ``page_range`` input and
  virtualized thumbnail checkboxes
- Deterministic ``apply_capture_state(scene_id)`` for all 6 ``CAPTURE_SCENES``
  using genuine rendered sample PDFs (zero blank placeholders)
"""

from __future__ import annotations

import os
import sys
import tempfile
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any, Optional, Sequence

from PySide6.QtCore import QMetaMethod, QSize, Qt, Signal
from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent, QImage
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    DocKind,
    ErrorCode,
    FilePreflight,
    OCRMode,
    PageAnalysis,
    PageType,
    PresetId,
    QueueItemStatus,
)
from inkflow_pdf.core.page_range import PageRangeError, format_page_range, parse_page_range
from inkflow_pdf.ui.contracts import (
    PreviewKind,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    ThemeTokens,
)
from inkflow_pdf.ui.icons import get_icon
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens
from inkflow_pdf.ui.widgets.common import Divider, SegmentedControl, StatusBadge
from inkflow_pdf.ui.widgets.config_panel import ConfigPanel
from inkflow_pdf.ui.widgets.drop_zone import (
    DropZoneWidget,
    collect_pdf_paths,
    has_acceptable_drop_urls,
)
from inkflow_pdf.ui.widgets.preview_panel import PreviewPanel
from inkflow_pdf.ui.widgets.queue_list import (
    QueueListModel,
    QueueListView,
    SelectedItemQuickBar,
)

_DEFAULT_CONFIG_RIGHT_WIDTH: int = 362
_DEFAULT_PREVIEW_RIGHT_WIDTH: int = 496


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


def _find_windows_cjk_font() -> Optional[str]:
    try:
        from inkflow_pdf.engine.cjk_fonts import find_system_font

        found = find_system_font("sans")
        if found is not None:
            path = found[0] if isinstance(found, tuple) else found
            if Path(path).is_file():
                return str(path)
    except Exception:
        pass

    candidates = (
        (
            "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Supplemental/Songti.ttc",
            "/System/Library/Fonts/Supplemental/Kaiti.ttc",
        )
        if sys.platform == "darwin"
        else (
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\msyh.ttf",
            r"C:\Windows\Fonts\simhei.ttf",
            r"C:\Windows\Fonts\simsun.ttc",
        )
    )
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return None


def _ensure_capture_sample_pdfs() -> dict[str, Path]:
    """Generate crisp multi-page real PDFs for deterministic visual captures."""
    out_dir = Path(tempfile.gettempdir()) / "inkflow_capture_samples_v1"
    out_dir.mkdir(parents=True, exist_ok=True)

    specs: tuple[tuple[str, str, int, str], ...] = (
        ("report", "2026年度工作总结报告.pdf", 6, "report"),
        ("scan", "扫描合同_财务审批单.pdf", 5, "scan"),
        ("academic", "学术论文_多栏排版研究.pdf", 6, "academic"),
        ("garbled", "旧版字体编码样本.pdf", 4, "garbled"),
    )

    result: dict[str, Path] = {}
    missing = [s for s in specs if not (out_dir / s[1]).is_file()]
    for key, fname, _pages, _style in specs:
        result[key] = out_dir / fname

    if not missing:
        return result

    try:
        import fitz  # PyMuPDF
    except Exception:
        return result

    cjk_font = _find_windows_cjk_font()

    for _key, fname, num_pages, style in missing:
        pdf_path = out_dir / fname
        doc = fitz.open()
        try:
            for p_idx in range(num_pages):
                page = doc.new_page(width=595, height=842)
                if cjk_font:
                    try:
                        page.insert_font(fontname="cjk", fontfile=cjk_font)
                        font_name = "cjk"
                    except Exception:
                        font_name = "helv"
                else:
                    font_name = "helv"

                # Subtle page framing header band
                if style == "report":
                    page.draw_rect(fitz.Rect(0, 0, 595, 76), color=None, fill=(0.95, 0.96, 0.99))
                    page.draw_rect(fitz.Rect(48, 74, 547, 76), color=None, fill=(0.37, 0.42, 0.82))
                    title = (
                        f"2026 年度数字化运营与质量总结报告 · 第 {p_idx + 1} 页"
                        if font_name == "cjk"
                        else f"2026 Annual Operations Summary - Page {p_idx + 1}"
                    )
                    page.insert_text((48, 48), title, fontname=font_name, fontsize=16, color=(0.08, 0.09, 0.14))

                    # Body paragraphs
                    y = 112.0
                    sub = (
                        f"{p_idx + 1}. 核心经营指标与流程转化复盘"
                        if font_name == "cjk"
                        else f"{p_idx + 1}. Core KPI & Workflow Conversion Review"
                    )
                    page.insert_text((48, y), sub, fontname=font_name, fontsize=13, color=(0.15, 0.16, 0.22))
                    y += 24
                    lines = (
                        [
                            "本季度数字化文档处理吞吐量较上季度提升 42.6%，中文公文与多栏学术",
                            "文献的段落重排准确率稳定达到 98.4% 以上，复杂合并单元格跨页表实现",
                            "自动识别与表头续写，显著降低了财务与法务部门二次排版成本。",
                            "全部业务模块均已完成标准化归档，数据核验流程符合质量考核要求。",
                        ]
                        if font_name == "cjk"
                        else [
                            "Offline PDF conversion throughput increased by 42.6% this quarter.",
                            "Paragraph reflow fidelity reached 98.4% across multi-column documents.",
                            "Complex cross-page tables and merged headers are automatically preserved.",
                        ]
                    )
                    for line in lines:
                        page.insert_text((48, y), line, fontname=font_name, fontsize=10.5, color=(0.24, 0.25, 0.30))
                        y += 19

                    # Crisp structured table block
                    y += 16
                    tbl_rect = fitz.Rect(48, y, 547, y + 170)
                    page.draw_rect(tbl_rect, color=(0.76, 0.78, 0.84), width=1.0)
                    page.draw_rect(fitz.Rect(48, y, 547, y + 32), color=None, fill=(0.93, 0.94, 0.98))
                    cols = [48, 210, 330, 440, 547]
                    for cx in cols[1:-1]:
                        page.draw_line((cx, y), (cx, y + 170), color=(0.82, 0.84, 0.88), width=0.8)
                    rows_data = (
                        [
                            ("文档类型", "样本页数", "识别准确率", "平均耗时"),
                            ("中文公文排版", "128 页", "99.1%", "0.24 s/页"),
                            ("学术双栏论文", "96 页", "97.6%", "0.38 s/页"),
                            ("跨页财务三线表", "64 页", "96.8%", "0.41 s/页"),
                            ("混合扫描 OCR 件", "42 页", "94.5%", "0.86 s/页"),
                        ]
                        if font_name == "cjk"
                        else [
                            ("Category", "Pages", "Accuracy", "Latency"),
                            ("Native Report", "128", "99.1%", "0.24 s/p"),
                            ("Academic 2-Col", "96", "97.6%", "0.38 s/p"),
                            ("Financial Table", "64", "96.8%", "0.41 s/p"),
                            ("Hybrid OCR", "42", "94.5%", "0.86 s/p"),
                        ]
                    )
                    for r_idx, r_vals in enumerate(rows_data):
                        ry = y + r_idx * 34
                        if r_idx > 0:
                            page.draw_line((48, ry), (547, ry), color=(0.84, 0.85, 0.89), width=0.7)
                        for c_idx, cell_txt in enumerate(r_vals):
                            page.insert_text(
                                (cols[c_idx] + 10, ry + 21),
                                cell_txt,
                                fontname=font_name,
                                fontsize=9.8 if r_idx == 0 else 9.5,
                                color=(0.12, 0.14, 0.22) if r_idx == 0 else (0.28, 0.30, 0.36),
                            )

                    # Visual chart bars at bottom half
                    cy = y + 210
                    bar_colors = [
                        (0.37, 0.42, 0.82),
                        (0.24, 0.62, 0.44),
                        (0.85, 0.56, 0.14),
                        (0.45, 0.48, 0.60),
                    ]
                    bar_heights = [110, 145, 128, 162]
                    page.draw_rect(fitz.Rect(48, cy, 547, cy + 200), color=(0.86, 0.87, 0.90), fill=(0.985, 0.987, 0.995), width=0.8)
                    for b_i, (bh, bc) in enumerate(zip(bar_heights, bar_colors)):
                        bx = 98 + b_i * 112
                        by = cy + 178 - bh
                        page.draw_rect(fitz.Rect(bx, by, bx + 54, cy + 178), color=None, fill=bc)

                elif style == "academic":
                    title = (
                        f"基于版面图神经网络的双栏文档重排研究 ({p_idx + 1})"
                        if font_name == "cjk"
                        else f"Layout-Aware Multi-Column Reflow Study ({p_idx + 1})"
                    )
                    page.insert_text((48, 56), title, fontname=font_name, fontsize=14, color=(0.1, 0.1, 0.14))
                    page.draw_line((48, 68), (547, 68), color=(0.2, 0.2, 0.25), width=1.0)
                    # Two-column academic text blocks
                    for col_x in (48, 308):
                        for row_i in range(24):
                            ry = 98 + row_i * 26
                            w_bar = 224 if (row_i % 5 != 4) else 156
                            page.draw_rect(fitz.Rect(col_x, ry, col_x + w_bar, ry + 8), color=None, fill=(0.76, 0.78, 0.82))
                            page.draw_rect(fitz.Rect(col_x, ry + 12, col_x + min(w_bar, 200), ry + 17), color=None, fill=(0.85, 0.87, 0.90))
                elif style == "scan":
                    # Warm slightly aged scanned contract look with red stamp accent
                    page.draw_rect(fitz.Rect(0, 0, 595, 842), color=None, fill=(0.985, 0.978, 0.955))
                    page.draw_rect(fitz.Rect(42, 42, 553, 800), color=(0.65, 0.62, 0.56), width=1.2)
                    title = (
                        f"财务采购合同与审批单（扫描存档 · 第 {p_idx + 1} 页）"
                        if font_name == "cjk"
                        else f"Scanned Financial Approval Form - Page {p_idx + 1}"
                    )
                    page.insert_text((64, 86), title, fontname=font_name, fontsize=14, color=(0.22, 0.20, 0.18))
                    for row_i in range(12):
                        ry = 130 + row_i * 44
                        page.draw_rect(fitz.Rect(64, ry, 530, ry + 32), color=(0.78, 0.75, 0.70), width=0.8)
                        page.draw_rect(fitz.Rect(78, ry + 12, 240 + (row_i % 3) * 60, ry + 20), color=None, fill=(0.55, 0.53, 0.49))
                    # Red seal stamp circle
                    page.draw_circle((465, 700), 42, color=(0.82, 0.20, 0.18), width=2.4)
                    page.draw_circle((465, 700), 34, color=(0.82, 0.20, 0.18), width=1.0)
                else:
                    # Garbled font diagnostic sample
                    page.draw_rect(fitz.Rect(48, 48, 547, 108), color=(0.88, 0.72, 0.72), fill=(0.99, 0.95, 0.95), width=1.0)
                    title = (
                        f"历史归档编码异常文档 · 第 {p_idx + 1} 页"
                        if font_name == "cjk"
                        else f"Legacy Font Encoding Sample - Page {p_idx + 1}"
                    )
                    page.insert_text((64, 84), title, fontname=font_name, fontsize=13.5, color=(0.62, 0.16, 0.16))
                    for row_i in range(18):
                        ry = 138 + row_i * 32
                        page.draw_rect(fitz.Rect(48, ry, 500 - (row_i % 4) * 35, ry + 10), color=None, fill=(0.72, 0.73, 0.78))

                # Footer page number
                page.insert_text((275, 816), f"- {p_idx + 1} / {num_pages} -", fontname="helv", fontsize=9, color=(0.48, 0.50, 0.56))
            doc.save(str(pdf_path))
        finally:
            doc.close()

    return result


class _PasswordPromptDialog(QDialog):
    """Lightweight fallback password dialog when WorkbenchPage runs standalone."""

    def __init__(
        self,
        file_name: str,
        *,
        has_other_locked: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("解锁 PDF")
        self.setMinimumWidth(360)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel(file_name, self)
        title.setWordWrap(True)
        lay.addWidget(title)

        self._edit = QLineEdit(self)
        self._edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._edit.setPlaceholderText("输入打开密码")
        lay.addWidget(self._edit)

        self._chk_batch = QCheckBox("应用到同批加密文件", self)
        self._chk_batch.setVisible(has_other_locked)
        lay.addWidget(self._chk_batch)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("解锁")
            ok_btn.setProperty("variant", "primary")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def password(self) -> str:
        return self._edit.text()

    def apply_to_others(self) -> bool:
        return self._chk_batch.isVisible() and self._chk_batch.isChecked()


class WorkbenchPage(QWidget):
    """Primary desktop conversion workbench implementing ``WorkbenchProtocol``.

    Frozen Signals (``WorkbenchProtocol``):
        start_requested(list[QueueTaskSpec])
        cancel_requested(str)
        preflight_requested(str, str, str)
        retry_ocr_requested(QueueTaskSpec)
        open_output_requested(str)

    Additional Shell Integration Signals:
        reveal_output_requested(str): Request Explorer reveal for output ``.docx``.
        unlock_dialog_requested(str, str): ``(item_id, file_path)`` to open host modal dialog.
        options_changed(ConvertOptions): Global options changed by user.
    """

    # Frozen WorkbenchProtocol signals
    start_requested = Signal(list)
    cancel_requested = Signal(str)
    preflight_requested = Signal(str, str, str)
    retry_ocr_requested = Signal(object)
    open_output_requested = Signal(str)

    # Extra convenience & V1.1 cross-component signals for MainWindow integration
    reveal_output_requested = Signal(str)
    unlock_dialog_requested = Signal(str, str)
    options_changed = Signal(object)
    items_removed = Signal(list)
    open_source_requested = Signal(str)
    toast_requested = Signal(str, str)
    after_convert_action_changed = Signal(str)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        preview_service: Optional[PreviewService] = None,
        config_manager: Optional[Any] = None,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._config_manager = config_manager
        self._owns_preview_service = preview_service is None
        self._preview_service = preview_service if preview_service is not None else PreviewService(parent=self)
        self._preview_service.page_ready.connect(self._on_queue_thumb_ready)

        self._requested_queue_thumbs: set[str] = set()
        self._is_batch_running: bool = False
        self._batch_total_items: int = 0
        self._batch_elapsed_sec: float = 0.0
        self._drag_overlay_active: bool = False
        self._config_right_w: int = _DEFAULT_CONFIG_RIGHT_WIDTH
        self._preview_right_w: int = _DEFAULT_PREVIEW_RIGHT_WIDTH

        self.setObjectName("WorkbenchPage")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAcceptDrops(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._sync_view_state()
        self.apply_theme(self._tokens)

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setHandleWidth(5)

        # ---- Left Workspace Pane (State 0 DropZone <-> State 1 Queue) ----
        self._left_pane = QWidget(self._splitter)
        self._left_pane.setObjectName("WorkbenchLeftPane")
        self._left_pane.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._left_pane.setMinimumWidth(440)
        left_lay = QVBoxLayout(self._left_pane)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.setSpacing(0)

        self._left_stack = QStackedWidget(self._left_pane)

        # State 0: Centered DropZone
        self._drop_zone = DropZoneWidget(theme=self._tokens, parent=self._left_stack)
        self._drop_zone.files_dropped.connect(self.add_files)
        self._drop_zone.select_files_clicked.connect(self._pick_files)
        self._drop_zone.select_folder_clicked.connect(self._pick_folder)
        self._left_stack.addWidget(self._drop_zone)  # index 0

        # State 1: Compact toolbar + Virtualized QueueListView + SelectedItemQuickBar
        self._queue_host = QWidget(self._left_stack)
        qh_lay = QVBoxLayout(self._queue_host)
        qh_lay.setContentsMargins(12, 10, 10, 10)
        qh_lay.setSpacing(10)

        # Compact queue toolbar
        self._toolbar = QFrame(self._queue_host)
        self._toolbar.setObjectName("QueueCompactToolbar")
        tb_lay = QHBoxLayout(self._toolbar)
        tb_lay.setContentsMargins(2, 0, 2, 0)
        tb_lay.setSpacing(4)

        mod_key = "⌘" if sys.platform == "darwin" else "Ctrl+"
        self._btn_add_files = QPushButton("添加 PDF", self._toolbar)
        self._btn_add_files.setObjectName("ToolbarAddFilesBtn")
        self._btn_add_files.setProperty("compact", True)
        self._btn_add_files.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_add_files.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_add_files.setToolTip(f"添加要转换的 PDF 文件 ({mod_key}O)")
        self._btn_add_files.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_add_files.setIconSize(QSize(14, 14))
        self._btn_add_files.clicked.connect(self._pick_files)
        tb_lay.addWidget(self._btn_add_files)

        self._btn_add_folder = QPushButton("文件夹", self._toolbar)
        self._btn_add_folder.setObjectName("ToolbarAddFolderBtn")
        self._btn_add_folder.setProperty("compact", True)
        self._btn_add_folder.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_add_folder.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_add_folder.setToolTip(f"递归扫描并添加文件夹内的全部 PDF ({mod_key}Shift+O)")
        self._btn_add_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_add_folder.setIconSize(QSize(14, 14))
        self._btn_add_folder.clicked.connect(self._pick_folder)
        tb_lay.addWidget(self._btn_add_folder)

        self._queue_stats_badge = StatusBadge("0 项", tone="neutral", parent=self._toolbar)
        tb_lay.addWidget(self._queue_stats_badge)

        tb_lay.addStretch(1)

        self._btn_clear_done = QPushButton("清已完成", self._toolbar)
        self._btn_clear_done.setObjectName("ToolbarClearDoneBtn")
        self._btn_clear_done.setProperty("variant", "ghost")
        self._btn_clear_done.setProperty("compact", True)
        self._btn_clear_done.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_clear_done.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_clear_done.setToolTip("从队列中移除已转换完成的项目")
        self._btn_clear_done.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_clear_done.clicked.connect(self._clear_completed_items)
        self._btn_clear_done.setVisible(False)
        tb_lay.addWidget(self._btn_clear_done)

        self._btn_clear_failed = QPushButton("清异常", self._toolbar)
        self._btn_clear_failed.setObjectName("ToolbarClearFailedBtn")
        self._btn_clear_failed.setProperty("variant", "ghost")
        self._btn_clear_failed.setProperty("compact", True)
        self._btn_clear_failed.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_clear_failed.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_clear_failed.setToolTip("移除队列中转换失败、损坏或已取消的异常项目")
        self._btn_clear_failed.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_clear_failed.clicked.connect(self._clear_failed_items)
        self._btn_clear_failed.setVisible(False)
        tb_lay.addWidget(self._btn_clear_failed)

        self._btn_clear_all = QPushButton("清空", self._toolbar)
        self._btn_clear_all.setObjectName("ToolbarClearAllBtn")
        self._btn_clear_all.setProperty("variant", "ghost")
        self._btn_clear_all.setProperty("compact", True)
        self._btn_clear_all.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._btn_clear_all.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_clear_all.setToolTip("清空队列中的所有文件")
        self._btn_clear_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_clear_all.clicked.connect(self.clear_queue)
        tb_lay.addWidget(self._btn_clear_all)

        qh_lay.addWidget(self._toolbar)

        # Queue container frame (provides subtle drag-active border feedback)
        self._queue_container = QFrame(self._queue_host)
        self._queue_container.setObjectName("QueueListContainer")
        qc_lay = QVBoxLayout(self._queue_container)
        qc_lay.setContentsMargins(0, 0, 0, 0)
        qc_lay.setSpacing(0)

        self._queue_model = QueueListModel(self._queue_container)
        self._queue_view = QueueListView(
            self._queue_model,
            theme=self._tokens,
            thumb_requester=self._request_queue_thumbnail,
            parent=self._queue_container,
        )
        self._queue_view.item_selected.connect(self._on_queue_item_selected)
        self._queue_view.action_triggered.connect(self._on_queue_action)
        qc_lay.addWidget(self._queue_view, 1)
        qh_lay.addWidget(self._queue_container, 1)

        # Single-file inline page_range & password quick bar
        self._quick_bar = SelectedItemQuickBar(theme=self._tokens, parent=self._queue_host)
        self._quick_bar.page_range_changed.connect(self._on_quickbar_page_range_changed)
        self._quick_bar.unlock_submitted.connect(self._on_quickbar_unlock_submitted)
        self._quick_bar.preview_requested.connect(self._open_preview_for_item)
        self._quick_bar.exit_preview_requested.connect(lambda: self.set_right_tab("config"))
        qh_lay.addWidget(self._quick_bar)

        self._left_stack.addWidget(self._queue_host)  # index 1
        left_lay.addWidget(self._left_stack, 1)

        # ---- Right Inspector Pane (SegmentedControl: 转换配置 | 页面预览) ----
        self._right_pane = QFrame(self._splitter)
        self._right_pane.setObjectName("WorkbenchRightPane")
        self._right_pane.setMinimumWidth(340)
        self._right_pane.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        right_lay = QVBoxLayout(self._right_pane)
        right_lay.setContentsMargins(0, 0, 0, 0)
        right_lay.setSpacing(0)

        # Top tab switcher bar
        tab_header = QWidget(self._right_pane)
        th_lay = QHBoxLayout(tab_header)
        th_lay.setContentsMargins(14, 10, 14, 10)
        th_lay.setSpacing(0)
        self._right_seg = SegmentedControl(
            [("config", "转换配置", "settings"), ("preview", "页面预览", "eye")],
            current="config",
            theme=self._tokens,
            parent=tab_header,
        )
        self._right_seg.current_changed.connect(self._on_right_tab_changed)
        th_lay.addWidget(self._right_seg)
        right_lay.addWidget(tab_header)
        right_lay.addWidget(Divider(Qt.Orientation.Horizontal, self._right_pane))

        self._right_stack = QStackedWidget(self._right_pane)

        # Tab A: ConfigPanel
        initial_after_action = "none"
        if self._config_manager is not None:
            cfg_obj = getattr(self._config_manager, "config", None)
            if cfg_obj is not None:
                initial_after_action = getattr(
                    cfg_obj,
                    "after_convert_action",
                    "open_dir" if getattr(cfg_obj, "open_output_after_convert", False) else "none",
                )
        self._config_panel = ConfigPanel(
            after_convert_action=str(initial_after_action),
            theme=self._tokens,
            parent=self._right_stack,
        )
        self._config_panel.options_changed.connect(self._on_global_options_changed)
        self._config_panel.after_convert_action_changed.connect(self._on_after_convert_action_changed)
        self._config_panel.start_clicked.connect(self._on_start_clicked)
        self._config_panel.stop_clicked.connect(self._on_stop_clicked)
        self._config_panel.open_zones_requested.connect(self._on_open_zones_requested)
        self._right_stack.addWidget(self._config_panel)  # index 0

        # Tab B: PreviewPanel
        self._preview_panel = PreviewPanel(
            preview_service=self._preview_service,
            theme=self._tokens,
            parent=self._right_stack,
        )
        init_opts = self._config_panel.get_options()
        self._preview_panel.set_current_preset(init_opts.preset)
        self._preview_panel.set_body_only_enabled(bool(getattr(init_opts, "body_only", False)))
        self._preview_panel.page_selection_changed.connect(self._on_preview_page_selection_changed)
        self._preview_panel.unlock_requested.connect(self._trigger_unlock_flow)
        self._preview_panel.force_ocr_requested.connect(self._emit_force_ocr)
        self._preview_panel.open_output_requested.connect(self.open_output_requested.emit)
        self._preview_panel.reveal_output_requested.connect(self._emit_reveal_output)
        self._preview_panel.apply_preset_requested.connect(self._on_apply_recommended_preset)
        self._preview_panel.enable_body_only_requested.connect(self._on_enable_body_only_requested)
        self._preview_panel.toast_requested.connect(self._emit_toast)
        self._preview_panel.zones_changed.connect(self._on_item_zones_changed)
        self._preview_panel.apply_zones_to_all_requested.connect(self._on_apply_zones_to_all_requested)
        self._preview_panel.exit_preview_requested.connect(lambda: self.set_right_tab("config"))
        self._right_stack.addWidget(self._preview_panel)  # index 1

        right_lay.addWidget(self._right_stack, 1)

        self._splitter.addWidget(self._left_pane)
        self._splitter.addWidget(self._right_pane)
        self._splitter.setStretchFactor(0, 1)
        self._splitter.setStretchFactor(1, 0)
        self._splitter.setSizes([780, self._config_right_w])

        root.addWidget(self._splitter, 1)

    # ------------------------------------------------------------------
    # Component Accessors
    # ------------------------------------------------------------------

    @property
    def drop_zone(self) -> DropZoneWidget:
        return self._drop_zone

    @property
    def queue_model(self) -> QueueListModel:
        return self._queue_model

    @property
    def queue_view(self) -> QueueListView:
        return self._queue_view

    @property
    def quick_bar(self) -> SelectedItemQuickBar:
        return self._quick_bar

    @property
    def config_panel(self) -> ConfigPanel:
        return self._config_panel

    @property
    def preview_panel(self) -> PreviewPanel:
        return self._preview_panel

    @property
    def preview_service(self) -> PreviewService:
        return self._preview_service

    @property
    def clear_failed_button(self) -> QPushButton:
        return self._btn_clear_failed

    def is_empty_state(self) -> bool:
        return self._queue_model.rowCount() == 0

    def current_right_tab(self) -> str:
        return self._right_seg.current_key()

    # ------------------------------------------------------------------
    # Frozen WorkbenchProtocol Methods
    # ------------------------------------------------------------------

    def add_files(self, paths: Sequence[str]) -> list[str]:
        """Add PDF files/folders (recursively deduplicated) and trigger preflight."""
        existing_keys = {
            os.path.normcase(os.path.normpath(str(Path(it.file_path).resolve())))
            if it.file_path
            else ""
            for it in self._queue_model.items()
        }
        existing_keys.discard("")

        pdfs = collect_pdf_paths(paths, existing_keys=existing_keys)
        if not pdfs:
            return []

        new_states: list[QueueItemState] = []
        for raw_path in pdfs:
            p = Path(raw_path)
            try:
                fsize = int(p.stat().st_size) if p.is_file() else 0
            except OSError:
                fsize = 0
            new_states.append(
                QueueItemState(
                    item_id=f"item-{uuid.uuid4().hex[:10]}",
                    file_path=str(p),
                    file_name=p.name,
                    file_size=fsize,
                    page_count=0,
                    status=QueueItemStatus.PREFLIGHTING,
                )
            )

        added = self._queue_model.add_items(new_states)
        if not added:
            return []

        self._sync_view_state()
        if not self._queue_view.selected_item_id():
            self._queue_view.select_item_id(added[0].item_id)

        added_ids: list[str] = []
        for st in added:
            added_ids.append(st.item_id)
            self.preflight_requested.emit(st.item_id, st.file_path, st.password)

        return added_ids

    def set_global_options(self, options: ConvertOptions) -> None:
        """Push global conversion config into the right-hand ``ConfigPanel``."""
        self._config_panel.set_options(options, emit=False)
        current = self._config_panel.get_options()
        self._preview_panel.set_current_preset(current.preset)
        self._preview_panel.set_body_only_enabled(bool(getattr(current, "body_only", False)))

    def get_global_options(self) -> ConvertOptions:
        """Return current global ``ConvertOptions`` (strictly without per-file ``page_range``)."""
        return self._config_panel.get_options()

    def update_item_preflight(self, item_id: str, preflight: FilePreflight) -> None:
        """Apply preflight results and refresh badges, thumbnail, and preview."""
        item = self._queue_model.update_preflight(item_id, preflight)
        if item is None:
            return

        if not item.is_locked and item.status_key != "INVALID":
            self._requested_queue_thumbs.discard(item_id)
            self._request_queue_thumbnail(item)

        if self._queue_view.selected_item_id() == item_id:
            self._quick_bar.set_item(item)
            self._preview_panel.refresh_item(item)

        self._sync_view_state()

    def update_item_progress(self, item_id: str, progress: ConvertProgress) -> None:
        """Update live per-item page progress and batch progress bar."""
        item = self._queue_model.update_progress(item_id, progress)
        if item is None:
            return
        self._is_batch_running = True
        self._batch_elapsed_sec = max(self._batch_elapsed_sec, float(progress.elapsed_sec))
        self._refresh_global_progress(active_item=item)

    def update_item_done(self, item_id: str, report: ConvertReport) -> None:
        """Mark item terminal (DONE / PARTIAL / FAILED / CANCELLED) and update report."""
        item = self._queue_model.update_done(item_id, report)
        if item is None:
            return

        if self._queue_view.selected_item_id() == item_id:
            self._quick_bar.set_item(item)
            self._preview_panel.refresh_item(item)

        # Determine whether any items are still active in the batch
        items = self._queue_model.items()
        still_running = any(it.status_key in ("CONVERTING", "QUEUED") for it in items)
        if not still_running:
            self._is_batch_running = False
            done_cnt = sum(1 for it in items if it.status_key in ("DONE", "PARTIAL"))
            fail_cnt = sum(1 for it in items if it.status_key == "FAILED")
            summary = f"转换完成 · 成功 {done_cnt} 个" + (f"，失败 {fail_cnt} 个" if fail_cnt else "")
            self._config_panel.set_converting(
                False,
                progress_pct=100.0 if done_cnt > 0 else 0.0,
                status_text=summary,
                elapsed_sec=max(self._batch_elapsed_sec, report.elapsed_sec),
                show_progress_bar=False,
            )
        else:
            self._refresh_global_progress(active_item=None)

        self._sync_view_state()

    def apply_capture_state(self, scene_id: str) -> None:
        """Populate deterministic synthetic scenes for all 6 ``CAPTURE_SCENES``."""
        scene = str(scene_id or "").strip().lower()
        self.clear_queue()
        self._is_batch_running = False
        self._batch_elapsed_sec = 0.0
        self.set_global_options(ConvertOptions())

        if scene == "01_empty":
            self.set_right_tab("config")
            self._config_panel.set_converting(False, show_progress_bar=False)
            self._sync_view_state()
            return

        sample_pdfs = _ensure_capture_sample_pdfs()
        p_report = str(sample_pdfs.get("report", Path("2026年度工作总结报告.pdf")))
        p_scan = str(sample_pdfs.get("scan", Path("扫描合同_财务审批单.pdf")))
        p_acad = str(sample_pdfs.get("academic", Path("学术论文_多栏排版研究.pdf")))
        p_garb = str(sample_pdfs.get("garbled", Path("旧版字体编码样本.pdf")))
        p_locked = str(Path(p_report).parent / "财务报表_机密加密版.pdf")

        def _sync_thumb(item_id: str, path_str: str) -> None:
            if not Path(path_str).is_file():
                return
            try:
                img = self._preview_service.render_page_sync(
                    path_str, 0, kind=PreviewKind.QUEUE_THUMB
                )
                self._queue_model.set_thumbnail(item_id, img)
                self._requested_queue_thumbs.add(item_id)
            except Exception:
                pass

        if scene == "02_queue_preflight":
            items = [
                QueueItemState(
                    item_id="cap-1",
                    file_path=p_report,
                    file_name="2026年度工作总结报告.pdf",
                    file_size=1_930_000,
                    page_count=6,
                    status=QueueItemStatus.READY,
                    page_range="1-4",
                    selected_pages=[1, 2, 3, 4],
                    preflight=FilePreflight(
                        file_path=p_report,
                        file_name="2026年度工作总结报告.pdf",
                        file_size=1_930_000,
                        page_count=6,
                        doc_kind=DocKind.NATIVE,
                        native_pages=6,
                        recommended_preset=PresetId.GENERAL,
                    ),
                ),
                QueueItemState(
                    item_id="cap-2",
                    file_path=p_scan,
                    file_name="扫描合同_财务审批单.pdf",
                    file_size=6_730_000,
                    page_count=5,
                    status=QueueItemStatus.READY,
                    selected_pages=[1, 2, 3, 4, 5],
                    preflight=FilePreflight(
                        file_path=p_scan,
                        file_name="扫描合同_财务审批单.pdf",
                        file_size=6_730_000,
                        page_count=5,
                        doc_kind=DocKind.SCANNED,
                        scanned_pages=5,
                        recommended_preset=PresetId.SCAN,
                    ),
                ),
                QueueItemState(
                    item_id="cap-3",
                    file_path=p_acad,
                    file_name="学术论文_多栏排版研究.pdf",
                    file_size=3_310_000,
                    page_count=6,
                    status=QueueItemStatus.READY,
                    selected_pages=[1, 2, 3, 4, 5, 6],
                    preflight=FilePreflight(
                        file_path=p_acad,
                        file_name="学术论文_多栏排版研究.pdf",
                        file_size=3_310_000,
                        page_count=6,
                        doc_kind=DocKind.HYBRID,
                        native_pages=4,
                        hybrid_ocr_pages=2,
                        recommended_preset=PresetId.ACADEMIC,
                    ),
                ),
                QueueItemState(
                    item_id="cap-4",
                    file_path=p_locked,
                    file_name="财务报表_机密加密版.pdf",
                    file_size=942_000,
                    page_count=8,
                    status=QueueItemStatus.LOCKED,
                    error_code=ErrorCode.ERR_PASSWORD_REQUIRED,
                    error_message="请输入打开密码",
                    preflight=FilePreflight(
                        file_path=p_locked,
                        file_name="财务报表_机密加密版.pdf",
                        file_size=942_000,
                        page_count=8,
                        doc_kind=DocKind.ENCRYPTED,
                        is_encrypted=True,
                        needs_password=True,
                        password_accepted=False,
                        error_code=ErrorCode.ERR_PASSWORD_REQUIRED,
                    ),
                ),
                QueueItemState(
                    item_id="cap-5",
                    file_path=p_garb,
                    file_name="旧版字体编码样本.pdf",
                    file_size=552_000,
                    page_count=4,
                    status=QueueItemStatus.READY,
                    selected_pages=[1, 2, 3, 4],
                    preflight=FilePreflight(
                        file_path=p_garb,
                        file_name="旧版字体编码样本.pdf",
                        file_size=552_000,
                        page_count=4,
                        doc_kind=DocKind.GARBLED,
                        garbled_pages=3,
                        recommended_preset=PresetId.SCAN,
                    ),
                ),
            ]
            self._queue_model.add_items(items)
            for it in items:
                if not it.is_locked:
                    _sync_thumb(it.item_id, it.file_path)
            self._sync_view_state()
            self._queue_view.select_item_id("cap-1")
            self.set_right_tab("config")
            self._config_panel.set_converting(False, show_progress_bar=False)
            return

        if scene == "03_converting":
            rep_done = ConvertReport(
                task_id="cap-1",
                source_path=p_report,
                output_path=str(Path(p_report).with_suffix(".docx")),
                status=QueueItemStatus.DONE,
                total_pages=6,
                converted_pages=6,
                tables_detected=3,
                images_extracted=4,
                elapsed_sec=2.1,
                output_size_bytes=184_320,
                sanitized=True,
            )
            items = [
                QueueItemState(
                    item_id="cap-1",
                    file_path=p_report,
                    file_name="2026年度工作总结报告.pdf",
                    file_size=1_930_000,
                    page_count=6,
                    status=QueueItemStatus.DONE,
                    output_path=rep_done.output_path,
                    elapsed_sec=2.1,
                    report=rep_done,
                    preflight=FilePreflight(
                        file_path=p_report,
                        file_name="2026年度工作总结报告.pdf",
                        file_size=1_930_000,
                        page_count=6,
                        doc_kind=DocKind.NATIVE,
                    ),
                ),
                QueueItemState(
                    item_id="cap-2",
                    file_path=p_acad,
                    file_name="学术论文_多栏排版研究.pdf",
                    file_size=3_310_000,
                    page_count=16,
                    status=QueueItemStatus.CONVERTING,
                    progress_current=11,
                    progress_total=16,
                    progress_stage="复杂表格增强与双栏重排",
                    elapsed_sec=6.8,
                    preflight=FilePreflight(
                        file_path=p_acad,
                        file_name="学术论文_多栏排版研究.pdf",
                        file_size=3_310_000,
                        page_count=16,
                        doc_kind=DocKind.HYBRID,
                    ),
                ),
                QueueItemState(
                    item_id="cap-3",
                    file_path=p_scan,
                    file_name="扫描合同_财务审批单.pdf",
                    file_size=6_730_000,
                    page_count=5,
                    status=QueueItemStatus.QUEUED,
                    preflight=FilePreflight(
                        file_path=p_scan,
                        file_name="扫描合同_财务审批单.pdf",
                        file_size=6_730_000,
                        page_count=5,
                        doc_kind=DocKind.SCANNED,
                    ),
                ),
                QueueItemState(
                    item_id="cap-4",
                    file_path=p_garb,
                    file_name="旧版字体编码样本.pdf",
                    file_size=552_000,
                    page_count=4,
                    status=QueueItemStatus.QUEUED,
                    preflight=FilePreflight(
                        file_path=p_garb,
                        file_name="旧版字体编码样本.pdf",
                        file_size=552_000,
                        page_count=4,
                        doc_kind=DocKind.GARBLED,
                    ),
                ),
            ]
            self._queue_model.add_items(items)
            for it in items:
                _sync_thumb(it.item_id, it.file_path)
            self._is_batch_running = True
            self._sync_view_state()
            self._queue_view.select_item_id("cap-2")
            self.set_right_tab("config")
            self._config_panel.set_converting(
                True,
                progress_pct=54.0,
                status_text="正在转换 2/4 · 学术论文_多栏排版研究.pdf",
                elapsed_sec=9.0,
                show_progress_bar=True,
            )
            return

        if scene in ("04_completed_report", "06_history"):
            rep1 = ConvertReport(
                task_id="cap-1",
                source_path=p_report,
                output_path=str(Path(p_report).with_suffix(".docx")),
                status=QueueItemStatus.DONE,
                mode=ConvertMode.FLOWING,
                preset=PresetId.GENERAL,
                ocr_mode=OCRMode.AUTO,
                total_pages=6,
                converted_pages=6,
                ocr_pages=2,
                tables_detected=3,
                tables_merged=1,
                images_extracted=5,
                watermarks_removed=6,
                elapsed_sec=2.4,
                output_size_bytes=218_400,
                sanitized=True,
                warnings=[
                    "第 3 页检测到跨页财务三线表，已自动合并续表并保留表头",
                    "第 5 页为扫描附图页，已通过 OCR 重建正文",
                ],
            )
            rep2 = ConvertReport(
                task_id="cap-2",
                source_path=p_scan,
                output_path=str(Path(p_scan).with_suffix(".docx")),
                status=QueueItemStatus.DONE,
                mode=ConvertMode.FLOWING,
                preset=PresetId.SCAN,
                ocr_mode=OCRMode.FORCE,
                total_pages=5,
                converted_pages=5,
                ocr_pages=5,
                tables_detected=1,
                images_extracted=2,
                elapsed_sec=7.6,
                output_size_bytes=164_800,
                sanitized=True,
                warnings=["第 2 页存在 2° 扫描倾斜，已自动纠偏后识别"],
            )
            rep3 = ConvertReport(
                task_id="cap-3",
                source_path=p_acad,
                output_path=str(Path(p_acad).with_suffix(".docx")),
                status=QueueItemStatus.PARTIAL,
                mode=ConvertMode.FLOWING,
                preset=PresetId.ACADEMIC,
                total_pages=6,
                converted_pages=5,
                tables_detected=2,
                images_extracted=4,
                elapsed_sec=4.2,
                output_size_bytes=245_100,
                sanitized=True,
                warnings=["第 6 页含超密矢量图，已自动光栅化保真嵌入"],
            )
            p_corrupt = str(Path(p_report).parent / "损坏样本_空白流.pdf")
            rep4 = ConvertReport(
                task_id="cap-4",
                source_path=p_corrupt,
                status=QueueItemStatus.FAILED,
                error_code=ErrorCode.ERR_INVALID_PDF,
                error_message="文件已损坏或不是有效的 PDF 文档",
                elapsed_sec=0.1,
            )
            pf1 = FilePreflight(
                file_path=p_report,
                file_name="2026年度工作总结报告.pdf",
                file_size=1_930_000,
                page_count=6,
                doc_kind=DocKind.HYBRID,
                native_pages=4,
                scanned_pages=2,
                page_analyses=[
                    PageAnalysis(page_index=i, char_count=1080, visible_chars=1070)
                    for i in range(6)
                ],
            )
            items = [
                QueueItemState(
                    item_id="cap-1",
                    file_path=p_report,
                    file_name="2026年度工作总结报告.pdf",
                    file_size=1_930_000,
                    page_count=6,
                    status=QueueItemStatus.DONE,
                    output_path=rep1.output_path,
                    elapsed_sec=2.4,
                    report=rep1,
                    preflight=pf1,
                ),
                QueueItemState(
                    item_id="cap-2",
                    file_path=p_scan,
                    file_name="扫描合同_财务审批单.pdf",
                    file_size=6_730_000,
                    page_count=5,
                    status=QueueItemStatus.DONE,
                    output_path=rep2.output_path,
                    elapsed_sec=7.6,
                    report=rep2,
                    preflight=FilePreflight(
                        file_path=p_scan,
                        file_name="扫描合同_财务审批单.pdf",
                        file_size=6_730_000,
                        page_count=5,
                        doc_kind=DocKind.SCANNED,
                    ),
                ),
                QueueItemState(
                    item_id="cap-3",
                    file_path=p_acad,
                    file_name="学术论文_多栏排版研究.pdf",
                    file_size=3_310_000,
                    page_count=6,
                    status=QueueItemStatus.PARTIAL,
                    output_path=rep3.output_path,
                    elapsed_sec=4.2,
                    report=rep3,
                    preflight=FilePreflight(
                        file_path=p_acad,
                        file_name="学术论文_多栏排版研究.pdf",
                        file_size=3_310_000,
                        page_count=6,
                        doc_kind=DocKind.NATIVE,
                    ),
                ),
                QueueItemState(
                    item_id="cap-4",
                    file_path=p_corrupt,
                    file_name="损坏样本_空白流.pdf",
                    file_size=128,
                    page_count=0,
                    status=QueueItemStatus.FAILED,
                    error_code=ErrorCode.ERR_INVALID_PDF,
                    error_message="文件已损坏或不是有效的 PDF 文档",
                    report=rep4,
                    preflight=FilePreflight(
                        file_path=p_corrupt,
                        file_name="损坏样本_空白流.pdf",
                        file_size=128,
                        page_count=0,
                        doc_kind=DocKind.CORRUPTED,
                        error_code=ErrorCode.ERR_INVALID_PDF,
                    ),
                ),
            ]
            self._queue_model.add_items(items)
            for it in items[:3]:
                _sync_thumb(it.item_id, it.file_path)
            self._sync_view_state()
            self._queue_view.select_item_id("cap-1")
            self.set_right_tab("preview")
            self._preview_panel.set_subtab("report")
            return

        if scene == "05_preview_select":
            items = [
                QueueItemState(
                    item_id="cap-1",
                    file_path=p_report,
                    file_name="2026年度工作总结报告.pdf",
                    file_size=1_930_000,
                    page_count=6,
                    status=QueueItemStatus.READY,
                    page_range="1-3, 5",
                    selected_pages=[1, 2, 3, 5],
                    preflight=FilePreflight(
                        file_path=p_report,
                        file_name="2026年度工作总结报告.pdf",
                        file_size=1_930_000,
                        page_count=6,
                        doc_kind=DocKind.NATIVE,
                        page_analyses=[
                            PageAnalysis(page_index=i, page_type=PageType.SCANNED if i == 4 else PageType.NATIVE)
                            for i in range(6)
                        ],
                    ),
                ),
                QueueItemState(
                    item_id="cap-2",
                    file_path=p_scan,
                    file_name="扫描合同_财务审批单.pdf",
                    file_size=6_730_000,
                    page_count=5,
                    status=QueueItemStatus.READY,
                    selected_pages=[1, 2, 3, 4, 5],
                    preflight=FilePreflight(
                        file_path=p_scan,
                        file_name="扫描合同_财务审批单.pdf",
                        file_size=6_730_000,
                        page_count=5,
                        doc_kind=DocKind.SCANNED,
                    ),
                ),
                QueueItemState(
                    item_id="cap-3",
                    file_path=p_acad,
                    file_name="学术论文_多栏排版研究.pdf",
                    file_size=3_310_000,
                    page_count=6,
                    status=QueueItemStatus.READY,
                    selected_pages=[1, 2, 3, 4, 5, 6],
                    preflight=FilePreflight(
                        file_path=p_acad,
                        file_name="学术论文_多栏排版研究.pdf",
                        file_size=3_310_000,
                        page_count=6,
                        doc_kind=DocKind.HYBRID,
                    ),
                ),
            ]
            self._queue_model.add_items(items)
            for it in items:
                _sync_thumb(it.item_id, it.file_path)

            self._sync_view_state()
            self._queue_view.select_item_id("cap-1")
            self.set_right_tab("preview")
            self._preview_panel.set_subtab("pages")

            # Synchronously render thumbs & canvas for deterministic crisp screenshots
            if Path(p_report).is_file():
                thumb_imgs: dict[int, QImage] = {}
                for pno in range(6):
                    try:
                        thumb_imgs[pno] = self._preview_service.render_page_sync(
                            p_report, pno, kind=PreviewKind.PAGE_THUMB
                        )
                    except Exception:
                        break
                canvas_img: Optional[QImage] = None
                try:
                    canvas_img = self._preview_service.render_page_sync(
                        p_report, 0, kind=PreviewKind.CANVAS
                    )
                except Exception:
                    pass
                self._preview_panel.inject_rendered_pages(
                    thumb_images=thumb_imgs,
                    canvas_page_index=0,
                    canvas_image=canvas_img,
                )
            return

        # Unknown scene fallback -> safe clean empty state
        self.set_right_tab("config")
        self._sync_view_state()

    def apply_theme(self, tokens: ThemeTokens) -> None:
        """Re-tint delegates, icons, cards, and borders on Light/Dark theme switch."""
        self._tokens = _current_tokens(tokens)
        t = self._tokens
        self._drop_zone.apply_theme(t)
        self._queue_view.apply_theme(t)
        self._quick_bar.apply_theme(t)
        self._config_panel.apply_theme(t)
        self._preview_panel.apply_theme(t)
        self._right_seg.apply_theme(t)
        self._queue_stats_badge.apply_theme(t)

        self._btn_add_files.setIcon(get_icon("plus", 14, t.text_primary, theme=t))
        self._btn_add_folder.setIcon(get_icon("folder-open", 14, t.text_primary, theme=t))
        self._apply_queue_drag_style()

    # ------------------------------------------------------------------
    # Additional Public Helpers for MainWindow & Tests
    # ------------------------------------------------------------------

    def get_items(self) -> list[QueueItemState]:
        return self._queue_model.items()

    def get_item(self, item_id: str) -> Optional[QueueItemState]:
        return self._queue_model.item_by_id(item_id)

    def select_item(self, item_id: str) -> bool:
        return self._queue_view.select_item_id(item_id)

    def clear_queue(self) -> None:
        removed = self._queue_model.clear_all()
        for it in removed:
            self._preview_service.cancel_for_file(it.file_path)
        self._requested_queue_thumbs.clear()
        self._quick_bar.set_item(None)
        self._preview_panel.set_item(None)
        self._is_batch_running = False
        self._config_panel.set_converting(False, show_progress_bar=False)
        self._sync_view_state()
        if removed:
            self.items_removed.emit([it.item_id for it in removed])

    def prompt_add_files(self) -> None:
        """Open native file dialog to pick PDF files (triggered by Ctrl+O)."""
        self._pick_files()

    def prompt_add_folder(self) -> None:
        """Open native folder dialog to recursively scan PDFs (triggered by Ctrl+Shift+O)."""
        self._pick_folder()

    def request_start_conversion(self) -> None:
        """Start conversion from any active right-pane tab (triggered by Ctrl+Return)."""
        if self._is_batch_running:
            return
        self._on_start_clicked()

    def request_stop_conversion(self) -> None:
        """Safely stop active batch conversion (triggered by Esc)."""
        if self._is_batch_running:
            self._on_stop_clicked()

    def handle_escape(self) -> bool:
        """Handle Esc hierarchically: stop conversion -> exit zone edit -> exit preview."""
        if self._is_batch_running:
            self._on_stop_clicked()
            return True
        if self.current_right_tab() == "preview":
            if self._preview_panel.is_zone_edit_mode():
                self._preview_panel.set_zone_edit_mode(False)
                return True
            self.set_right_tab("config")
            return True
        return False

    def set_after_convert_action(self, action: str) -> None:
        """Synchronize after-convert automation action from SettingsPage / MainWindow."""
        self._config_panel.set_after_convert_action(action, emit=False)

    def after_convert_action(self) -> str:
        """Return active after-convert automation action key."""
        return self._config_panel.after_convert_action()

    def set_item_password(self, item_id: str, password: str) -> None:
        """Synchronize accepted session password onto ``QueueItemState``."""
        item = self._queue_model.item_by_id(item_id)
        if item is not None:
            item.password = password

    def clear_failed_items(self) -> list[str]:
        """Remove all FAILED / INVALID / CANCELLED items and return removed item_ids."""
        return self._clear_failed_items()

    def set_right_tab(self, key: str) -> None:
        norm = "preview" if key == "preview" else "config"
        self._right_seg.set_current_key(norm, emit=False)
        self._on_right_tab_changed(norm)

    def set_batch_running(self, running: bool) -> None:
        self._is_batch_running = bool(running)
        self._queue_view.set_batch_running(self._is_batch_running)
        self._config_panel.set_converting(self._is_batch_running, show_progress_bar=self._is_batch_running)
        self._sync_view_state()

    def mark_item_queued(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is not None:
            item.status = QueueItemStatus.QUEUED
            self._queue_model.notify_item_changed(item_id)
            self._sync_view_state()

    def submit_password(
        self,
        item_id: str,
        password: str,
        *,
        apply_to_other_locked: bool = False,
    ) -> None:
        """Apply in-memory password to locked item(s) and request async re-preflight."""
        target = self._queue_model.item_by_id(item_id)
        if target is None:
            return
        targets = [target]
        if apply_to_other_locked:
            for other in self._queue_model.items():
                if other.item_id != item_id and other.is_locked:
                    targets.append(other)

        for it in targets:
            it.password = password
            it.status = QueueItemStatus.PREFLIGHTING
            it.error_message = ""
            self._queue_model.notify_item_changed(it.item_id)
            self.preflight_requested.emit(it.item_id, it.file_path, password)

        self._sync_view_state()

    def shutdown(self) -> None:
        if self._owns_preview_service and self._preview_service is not None:
            self._preview_service.shutdown(timeout=2.0)

    # ------------------------------------------------------------------
    # Internal Event Wiring & Bidirectional Sync
    # ------------------------------------------------------------------

    def _on_right_tab_changed(self, key: str) -> None:
        is_preview = key == "preview"
        self._right_stack.setCurrentIndex(1 if is_preview else 0)
        self._quick_bar.set_preview_active(is_preview)
        self._queue_view.set_preview_active(is_preview)
        total_w = self._splitter.width()
        if total_w > 780:
            cur_sizes = self._splitter.sizes()
            if len(cur_sizes) == 2:
                if is_preview:
                    target_r = min(520, max(440, int(total_w * 0.44)))
                    target_l = max(440, total_w - target_r)
                else:
                    target_r = min(380, max(340, self._config_right_w))
                    target_l = max(440, total_w - target_r)
                self._splitter.setSizes([target_l, target_r])

    def _sync_view_state(self) -> None:
        items = self._queue_model.items()
        total = len(items)
        empty = total == 0
        self._left_stack.setCurrentIndex(0 if empty else 1)
        self._queue_view.set_batch_running(self._is_batch_running)

        locked_cnt = sum(1 for it in items if it.is_locked)
        done_cnt = sum(1 for it in items if it.status_key in ("DONE", "PARTIAL"))
        abnormal_cnt = sum(
            1 for it in items if it.status_key in ("FAILED", "INVALID", "CANCELLED")
        )
        empty_pages_cnt = sum(
            1
            for it in items
            if it.is_empty_page_selection
            and not it.is_locked
            and it.status_key != "INVALID"
        )
        convertible_cnt = sum(
            1
            for it in items
            if it.status_key in ("READY", "FAILED", "CANCELLED", "DONE", "PARTIAL")
            and not it.is_locked
            and not it.is_empty_page_selection
        )

        # Stats badge
        parts = [f"{total} 项"]
        if locked_cnt > 0:
            parts.append(f"{locked_cnt} 加密")
        elif done_cnt > 0:
            parts.append(f"{done_cnt} 完成")
        badge_tone = "warn" if locked_cnt > 0 else ("ok" if done_cnt == total and total > 0 else "neutral")
        self._queue_stats_badge.set_badge(" · ".join(parts), badge_tone)

        self._btn_clear_done.setVisible(done_cnt > 0 and not self._is_batch_running)
        self._btn_clear_failed.setVisible(abnormal_cnt > 0 and not self._is_batch_running)
        self._btn_clear_all.setEnabled(total > 0 and not self._is_batch_running)

        self._config_panel.set_queue_summary(
            convertible_cnt,
            total,
            locked_count=locked_cnt,
            empty_pages_count=empty_pages_cnt,
        )
        self._preview_panel.set_queue_count(total)

    def _refresh_global_progress(self, active_item: Optional[QueueItemState]) -> None:
        items = self._queue_model.items()
        eligible = [it for it in items if it.status_key not in ("LOCKED", "INVALID")]
        if not eligible:
            return
        total = len(eligible)
        done_units = 0.0
        completed_count = 0
        current_name = active_item.file_name if active_item is not None else ""
        for it in eligible:
            st = it.status_key
            if st in ("DONE", "PARTIAL", "FAILED", "CANCELLED"):
                done_units += 1.0
                completed_count += 1
            elif st == "CONVERTING":
                done_units += it.progress_ratio
                if not current_name:
                    current_name = it.file_name

        pct = (done_units / float(total)) * 100.0
        idx_disp = min(total, completed_count + 1)
        status_txt = f"正在转换 {idx_disp}/{total}" + (f" · {current_name}" if current_name else "")
        self._config_panel.set_converting(
            True,
            progress_pct=pct,
            status_text=status_txt,
            elapsed_sec=self._batch_elapsed_sec,
            show_progress_bar=True,
        )

    def _persist_global_options(self, options: ConvertOptions) -> None:
        if self._config_manager is None:
            return
        cfg_obj = getattr(self._config_manager, "config", None)
        if cfg_obj is None:
            return
        try:
            update_fn = getattr(cfg_obj, "update_from_options", None)
            if callable(update_fn):
                update_fn(options)
            if hasattr(cfg_obj, "body_only"):
                cfg_obj.body_only = bool(getattr(options, "body_only", False))
            if hasattr(cfg_obj, "body_only_keep_toc"):
                cfg_obj.body_only_keep_toc = bool(getattr(options, "body_only_keep_toc", False))
            save_fn = getattr(self._config_manager, "save", None)
            if callable(save_fn):
                save_fn(cfg_obj)
        except Exception:
            pass

    def _on_global_options_changed(self, options: ConvertOptions) -> None:
        self._preview_panel.set_current_preset(options.preset)
        self._preview_panel.set_body_only_enabled(bool(getattr(options, "body_only", False)))
        self._persist_global_options(options)
        self.options_changed.emit(options)

    def _on_after_convert_action_changed(self, action: str) -> None:
        if self._config_manager is not None:
            cfg_obj = getattr(self._config_manager, "config", None)
            if cfg_obj is not None and hasattr(cfg_obj, "after_convert_action"):
                try:
                    cfg_obj.after_convert_action = action
                    self._config_manager.save(cfg_obj)
                except Exception:
                    pass
        self.after_convert_action_changed.emit(action)

    def _on_apply_recommended_preset(self, preset_id: object) -> None:
        if isinstance(preset_id, PresetId):
            self._config_panel.select_preset(preset_id, emit=True)
            self._preview_panel.set_current_preset(preset_id)

    def _on_enable_body_only_requested(self) -> None:
        self._config_panel.set_body_only(True, emit=True)
        self._preview_panel.set_body_only_enabled(True)

    def _emit_toast(self, message: str, tone: str = "info") -> None:
        if message:
            self.toast_requested.emit(message, tone)

    def _on_queue_item_selected(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id) if item_id else None
        self._quick_bar.set_item(item)
        self._preview_panel.set_item(item)

    def _on_queue_action(self, item_id: str, action: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return

        if action == "remove":
            if item.status_key == "CONVERTING":
                return
            removed = self._queue_model.remove_item(item_id)
            if removed is not None:
                self._preview_service.cancel_for_file(removed.file_path)
                self._requested_queue_thumbs.discard(item_id)
            if self._queue_model.rowCount() > 0:
                cur_id = self._queue_view.selected_item_id()
                if not cur_id:
                    first = self._queue_model.item_at(0)
                    if first is not None:
                        self._queue_view.select_item_id(first.item_id)
            else:
                self._quick_bar.set_item(None)
                self._preview_panel.set_item(None)
            self._sync_view_state()
            if removed is not None:
                self.items_removed.emit([removed.item_id])
            return

        if action in ("move_up", "move_down"):
            if self._is_batch_running or item.is_active:
                return
            delta = -1 if action == "move_up" else 1
            if self._queue_model.move_item(item_id, delta):
                self._queue_view.select_item_id(item_id)
            return

        if action == "preview":
            if (
                self.current_right_tab() == "preview"
                and self._preview_panel.current_subtab == "pages"
                and self._queue_view.selected_item_id() == item_id
            ):
                self.set_right_tab("config")
            else:
                self._open_preview_for_item(item_id)
            return

        if action == "edit_zones":
            self._open_zones_for_item(item_id)
            return

        if action == "report":
            self._queue_view.select_item_id(item_id)
            self._preview_panel.set_item(item, subtab="report")
            self.set_right_tab("preview")
            return

        if action == "open_word":
            out_path = (item.report.output_path if item.report else "") or item.output_path
            if out_path:
                self.open_output_requested.emit(out_path)
            return

        if action == "open_source":
            if item.file_path:
                if self._has_receivers("open_source_requested(QString)"):
                    self.open_source_requested.emit(item.file_path)
                else:
                    self.open_source_requested.emit(item.file_path)
                    if self._has_receivers("open_output_requested(QString)"):
                        self.open_output_requested.emit(item.file_path)
            return

        if action == "reveal":
            out_path = (item.report.output_path if item.report else "") or item.output_path
            has_done_out = item.status_key in ("DONE", "PARTIAL") and bool(out_path)
            target_path = out_path if has_done_out else item.file_path
            if target_path:
                self._emit_reveal_output(target_path)
            return

        if action == "copy_path":
            out_path = (item.report.output_path if item.report else "") or item.output_path
            has_done_out = item.status_key in ("DONE", "PARTIAL") and bool(out_path)
            target_path = out_path if has_done_out else item.file_path
            if target_path:
                cb = QApplication.clipboard()
                if cb is not None:
                    cb.setText(target_path)
                label = "输出文件路径" if has_done_out else "源 PDF 路径"
                self._emit_toast(f"已复制{label}到剪贴板", "ok")
            return

        if action == "force_ocr":
            self._emit_force_ocr(item_id)
            return

        if action == "unlock":
            self._trigger_unlock_flow(item_id)
            return

        if action == "retry":
            if item.is_empty_page_selection:
                self._emit_toast(f"「{item.file_name}」未选择页面，请至少勾选 1 页", "warn")
                return
            spec = self._build_task_spec(item, force_ocr=False)
            self._is_batch_running = True
            self.mark_item_queued(item_id)
            self._config_panel.set_converting(
                True,
                progress_pct=0.0,
                status_text=f"正在重试 · {item.file_name}",
                elapsed_sec=0.0,
                show_progress_bar=True,
            )
            self.start_requested.emit([spec])

    def _on_quickbar_page_range_changed(
        self,
        item_id: str,
        page_range: str,
        selected_pages: list[int],
    ) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        item.explicit_empty_pages = False
        item.page_range = page_range
        item.selected_pages = list(selected_pages)
        self._queue_model.notify_item_changed(item_id)
        self._preview_panel.sync_item_selection(item_id, page_range, selected_pages)
        self._sync_view_state()

    def _on_preview_page_selection_changed(
        self,
        item_id: str,
        page_range: str,
        selected_pages: list[int],
    ) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        item.explicit_empty_pages = bool(not page_range.strip() and len(selected_pages) == 0)
        item.page_range = page_range
        item.selected_pages = list(selected_pages)
        self._queue_model.notify_item_changed(item_id)
        self._quick_bar.sync_page_range_from_preview(item_id, page_range, selected_pages)
        self._sync_view_state()

    def _on_quickbar_unlock_submitted(self, item_id: str, password: str) -> None:
        if password:
            self.submit_password(item_id, password, apply_to_other_locked=False)
        else:
            self._trigger_unlock_flow(item_id)

    def _trigger_unlock_flow(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        if self._has_receivers("unlock_dialog_requested(QString,QString)"):
            self.unlock_dialog_requested.emit(item.item_id, item.file_path)
            return
        # Built-in fallback dialog when running standalone
        other_locked = any(it.item_id != item_id and it.is_locked for it in self._queue_model.items())
        dlg = _PasswordPromptDialog(item.file_name, has_other_locked=other_locked, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.submit_password(item_id, dlg.password(), apply_to_other_locked=dlg.apply_to_others())

    def _open_preview_for_item(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        self._queue_view.select_item_id(item_id)
        self._preview_panel.set_item(item, subtab="pages")
        self.set_right_tab("preview")

    def _open_zones_for_item(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None or item.is_locked or item.status_key == "INVALID":
            return
        self._queue_view.select_item_id(item_id)
        self._preview_panel.set_item(item, subtab="pages")
        self.set_right_tab("preview")
        self._preview_panel.set_zone_edit_mode(True)

    def _on_open_zones_requested(self) -> None:
        item_id = self._queue_view.selected_item_id()
        item = self._queue_model.item_by_id(item_id) if item_id else None
        if item is None or item.is_locked or item.status_key == "INVALID":
            for cand in self._queue_model.items():
                if not cand.is_locked and cand.status_key != "INVALID":
                    item = cand
                    break
        if item is None:
            self.set_right_tab("preview")
            return
        self._open_zones_for_item(item.item_id)

    def _on_item_zones_changed(self, item_id: str, zones: object) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        item.zones = deepcopy(zones) if zones is not None else None
        self._queue_model.notify_item_changed(item_id)

    def _on_apply_zones_to_all_requested(self, zones: object) -> None:
        items = self._queue_model.items()
        if not items or zones is None:
            return
        template = deepcopy(zones)
        if hasattr(template, "enabled"):
            template.enabled = True
        count = 0
        for it in items:
            it.zones = deepcopy(template)
            self._queue_model.notify_item_changed(it.item_id)
            count += 1
        cur_id = self._queue_view.selected_item_id()
        if cur_id:
            cur_item = self._queue_model.item_by_id(cur_id)
            if cur_item is not None:
                self._preview_panel.refresh_item(cur_item)
        self._emit_toast(f"已应用到 {count} 个文件", "ok")

    def _build_task_spec(self, item: QueueItemState, *, force_ocr: bool = False) -> QueueTaskSpec:
        global_opts = self.get_global_options()
        spec = item.to_task_spec(
            global_opts,
            output_dir=global_opts.output_dir,
            force_ocr=force_ocr,
        )
        if spec.options is not None:
            for attr in (
                "body_only",
                "body_only_keep_toc",
                "ocr_provider",
                "ocr_hub_url",
                "ocr_hub_key",
                "ocr_hub_model",
            ):
                if hasattr(global_opts, attr):
                    setattr(spec.options, attr, getattr(global_opts, attr))
        return spec

    def _on_start_clicked(self) -> None:
        all_items = self._queue_model.items()
        if not all_items:
            self._emit_toast("请先添加要转换的 PDF 文件", "warn")
            return

        specs: list[QueueTaskSpec] = []
        empty_items: list[QueueItemState] = []
        invalid_range_items: list[QueueItemState] = []

        for it in all_items:
            if it.status_key in ("READY", "FAILED", "CANCELLED", "DONE", "PARTIAL") and not it.is_locked:
                if it.is_empty_page_selection:
                    empty_items.append(it)
                    continue
                # Validate selected pages for items with custom ranges
                if it.page_range.strip() and it.page_count > 0:
                    try:
                        pages = parse_page_range(it.page_range, it.page_count)
                        it.selected_pages = pages
                        it.page_range = format_page_range(pages, total_pages=it.page_count, collapse_all=True)
                    except PageRangeError:
                        invalid_range_items.append(it)
                        continue
                specs.append(self._build_task_spec(it, force_ocr=False))

        if not specs:
            if empty_items:
                self._emit_toast(
                    f"「{empty_items[0].file_name}」未选择页面，请至少勾选 1 页",
                    "warn",
                )
            elif invalid_range_items:
                self._emit_toast(
                    f"「{invalid_range_items[0].file_name}」页码范围格式有误，请检查",
                    "err",
                )
            elif any(it.is_locked for it in all_items):
                self._emit_toast("请先输入密码解锁加密 PDF 文件", "warn")
            return

        if empty_items:
            self._emit_toast(
                f"已跳过未选页文件「{empty_items[0].file_name}」（请至少勾选 1 页）",
                "warn",
            )

        self._is_batch_running = True
        self._batch_total_items = len(specs)
        self._batch_elapsed_sec = 0.0
        for spec in specs:
            self.mark_item_queued(spec.item_id)

        self._config_panel.set_converting(
            True,
            progress_pct=0.0,
            status_text=f"正在准备转换 {len(specs)} 个文件...",
            elapsed_sec=0.0,
            show_progress_bar=True,
        )
        self.start_requested.emit(specs)

    def _on_stop_clicked(self) -> None:
        self.cancel_requested.emit("")

    def _emit_force_ocr(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None or item.is_locked or item.status_key == "INVALID":
            return
        if item.is_empty_page_selection:
            self._emit_toast(f"「{item.file_name}」未选择页面，请至少勾选 1 页", "warn")
            return
        spec = self._build_task_spec(item, force_ocr=True)
        self.retry_ocr_requested.emit(spec)

    def _emit_reveal_output(self, output_path: str) -> None:
        if self._has_receivers("reveal_output_requested(QString)"):
            self.reveal_output_requested.emit(output_path)
        else:
            parent_dir = str(Path(output_path).parent)
            self.open_output_requested.emit(parent_dir)

    def _has_receivers(self, signature: str) -> bool:
        try:
            from PySide6.QtCore import SIGNAL

            if self.receivers(SIGNAL(signature)) > 0:
                return True
        except Exception:
            pass
        try:
            sig_name = signature.split("(", 1)[0].strip()
            meta = self.metaObject()
            for idx in range(meta.methodCount()):
                method = meta.method(idx)
                if bytes(method.name()).decode("utf-8", errors="ignore") == sig_name:
                    return bool(self.isSignalConnected(method))
        except Exception:
            pass
        return False

    def _clear_completed_items(self) -> None:
        removed = self._queue_model.clear_completed()
        self._finalize_bulk_removed(removed)

    def _clear_failed_items(self) -> list[str]:
        removed = self._queue_model.clear_failed()
        return self._finalize_bulk_removed(removed)

    def _finalize_bulk_removed(self, removed: Sequence[QueueItemState]) -> list[str]:
        if not removed:
            return []
        for it in removed:
            self._preview_service.cancel_for_file(it.file_path)
            self._requested_queue_thumbs.discard(it.item_id)
        if self._queue_model.rowCount() == 0:
            self._quick_bar.set_item(None)
            self._preview_panel.set_item(None)
        elif not self._queue_view.selected_item_id():
            first = self._queue_model.item_at(0)
            if first is not None:
                self._queue_view.select_item_id(first.item_id)
        self._sync_view_state()
        removed_ids = [it.item_id for it in removed]
        self.items_removed.emit(removed_ids)
        return removed_ids

    # ------------------------------------------------------------------
    # Queue Lazy Thumbnail Loading
    # ------------------------------------------------------------------

    def _request_queue_thumbnail(self, item: QueueItemState) -> None:
        if not item.file_path or item.is_locked or item.status_key == "INVALID":
            return
        cached = self._preview_service.get_cached_image(
            item.file_path,
            0,
            kind=PreviewKind.QUEUE_THUMB,
            password=item.password,
        )
        if cached is not None:
            self._queue_model.set_thumbnail(item.item_id, cached)
            self._requested_queue_thumbs.add(item.item_id)
            return
        if item.item_id in self._requested_queue_thumbs:
            return
        if not Path(item.file_path).is_file():
            return
        self._requested_queue_thumbs.add(item.item_id)
        self._preview_service.request_page(
            item.file_path,
            0,
            kind=PreviewKind.QUEUE_THUMB,
            password=item.password,
        )

    def _on_queue_thumb_ready(
        self,
        _req_id: str,
        file_path: str,
        page_index: int,
        kind: object,
        qimage: object,
    ) -> None:
        if kind != PreviewKind.QUEUE_THUMB or page_index != 0:
            return
        if not isinstance(qimage, QImage) or qimage.isNull():
            return
        for it in self._queue_model.items():
            if it.file_path == file_path:
                self._queue_model.set_thumbnail(it.item_id, qimage)

    # ------------------------------------------------------------------
    # File / Folder Pickers & Whole-Window Drag-Drop
    # ------------------------------------------------------------------

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要转换的 PDF 文件",
            "",
            "PDF 文档 (*.pdf);;所有文件 (*.*)",
        )
        if files:
            self.add_files(files)

    def _pick_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择包含 PDF 的文件夹", "")
        if folder:
            self.add_files([folder])

    def _apply_queue_drag_style(self) -> None:
        want = bool(self._drag_overlay_active)
        if self._queue_container.property("dragHover") != want:
            self._queue_container.setProperty("dragHover", want)
            _repolish(self._queue_container)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime is not None and mime.hasUrls() and has_acceptable_drop_urls(mime.urls()):
            self._drag_overlay_active = True
            self._apply_queue_drag_style()
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drag_overlay_active = False
        self._apply_queue_drag_style()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._drag_overlay_active = False
        self._apply_queue_drag_style()
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            event.ignore()
            return
        raw_paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]
        added = self.add_files(raw_paths)
        if added:
            event.acceptProposedAction()
        else:
            event.ignore()


__all__ = ["WorkbenchPage"]
