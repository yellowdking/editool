"""Top-level WorkbenchPage assembling drop zone, queue list, config drawer, and preview panel."""

from __future__ import annotations

import os

import sys

import uuid

from pathlib import Path

from typing import Any, Optional, Sequence

from PySide6.QtCore import QMetaMethod, QSize, Qt, Signal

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

from inkflow_pdf.ui.contracts import (
    PreviewKind,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    ThemeTokens,
)

from inkflow_pdf.ui.icons import get_icon

from inkflow_pdf.ui.preview_service import PreviewService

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

from .samples_dialogs import (
    _DEFAULT_CONFIG_RIGHT_WIDTH,
    _DEFAULT_PREVIEW_RIGHT_WIDTH,
    _current_tokens,
)
from .capture_mixin import (
    WorkbenchCaptureMixin,
)
from .actions_mixin import (
    WorkbenchActionsMixin,
)

class WorkbenchPage(WorkbenchCaptureMixin, WorkbenchActionsMixin, QWidget):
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
