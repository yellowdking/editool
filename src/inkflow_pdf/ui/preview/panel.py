"""Top-level PreviewPanel coordinating page navigation, zoom, zones, and preflight inspection."""

from __future__ import annotations

from pathlib import Path

from typing import Any, Callable, Optional, Sequence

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

from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QNativeGestureEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QWheelEvent,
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

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertReport,
    DocKind,
    ErrorCode,
    OCRMode,
    PageAnalysis,
    PageType,
    PresetId,
    QueueItemStatus,
    RecognitionZones,
    ZoneExtractPolicy,
    ZoneRect,
    error_message_zh,
)

from inkflow_pdf.core.page_range import PageRangeError, format_page_range, parse_page_range

from inkflow_pdf.ui.contracts import PreviewKind, QueueItemState, ThemeMode, ThemeTokens

from inkflow_pdf.ui.icons import get_icon, paint_icon, render_icon_pixmap

from inkflow_pdf.ui.preview_service import PreviewService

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
    _current_tokens,
    _repolish,
)
from .cards import (
    _MetricTile,
    _ZoneTogglePill,
)
from .zone_canvas import (
    PdfZoneCanvas,
)
from .builders_mixin import (
    PreviewBuildersMixin,
)
from .zone_report_mixin import (
    PreviewZoneReportMixin,
)

class PreviewPanel(PreviewBuildersMixin, PreviewZoneReportMixin, QFrame):
    """Right-pane Tab B combining virtualized page-selection preview and quality report.

    Signals:
        page_selection_changed(str, str, list): ``(item_id, canonical_page_range, sorted_pages)``
        unlock_requested(str): User clicked unlock for a locked PDF.
        force_ocr_requested(str): User clicked ``强制 OCR 重转``.
        open_output_requested(str): Open generated ``.docx``.
        reveal_output_requested(str): Reveal generated ``.docx`` in Explorer.
    """

    page_selection_changed = Signal(str, str, list)
    unlock_requested = Signal(str)
    force_ocr_requested = Signal(str)
    open_output_requested = Signal(str)
    reveal_output_requested = Signal(str)
    apply_preset_requested = Signal(object)
    enable_body_only_requested = Signal()
    toast_requested = Signal(str, str)
    zones_changed = Signal(str, object)
    apply_zones_to_all_requested = Signal(object)
    exit_preview_requested = Signal()

    def __init__(
        self,
        *,
        preview_service: Optional[PreviewService] = None,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._preview_service = preview_service
        self._owns_service = False
        if self._preview_service is None:
            self._preview_service = PreviewService(parent=self)
            self._owns_service = True

        self._preview_service.page_ready.connect(self._on_preview_ready)
        self._preview_service.page_failed.connect(self._on_preview_failed)
        self._preview_service.silhouette_ready.connect(self._on_silhouette_ready)
        self._preview_service.silhouette_failed.connect(self._on_silhouette_failed)

        self._item: Optional[QueueItemState] = None
        self._active_page: int = 1  # 1-based
        self._zoom_factor: float = 1.0
        self._fit_width: bool = True
        self._raw_canvas_pixmap: Optional[QPixmap] = None
        self._silhouette_pixmap: Optional[QPixmap] = None
        self._pending_silhouette_req_id: str = ""
        self._zone_edit_mode: bool = False
        self._use_silhouette: bool = True
        self._draft_zones: Optional[RecognitionZones] = None
        self._queue_count: int = 1
        self._requested_thumbs: set[tuple[str, int]] = set()
        self._pending_canvas_req: Optional[tuple[str, int]] = None
        self._active_canvas_req_id: str = ""
        self._prefetch_canvas_req_id: str = ""
        self._prefetch_canvas_page: int = -1
        self._current_preset: Optional[PresetId] = None
        self._recommended_preset: Optional[PresetId] = None
        self._body_only_enabled: bool = False
        self._current_warnings: list[str] = []
        self._syncing_page_edit = False

        self._resize_debounce_timer = QTimer(self)
        self._resize_debounce_timer.setSingleShot(True)
        self._resize_debounce_timer.setInterval(50)
        self._resize_debounce_timer.timeout.connect(self._on_resize_debounced)

        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumWidth(330)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 12)
        root.setSpacing(10)

        # Sub-view switcher (页面预览 | 质量体检) + 退出预览 action
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self._subtab_seg = SegmentedControl(
            [("pages", "页面预览", "eye"), ("report", "质量体检", "check-circle")],
            current="pages",
            theme=self._tokens,
            parent=self,
        )
        self._subtab_seg.current_changed.connect(self._on_subtab_changed)
        top_row.addWidget(self._subtab_seg, 1)

        self._btn_exit_preview = QPushButton("退出预览", self)
        self._btn_exit_preview.setObjectName("ExitPreviewBtn")
        self._btn_exit_preview.setProperty("variant", "outline")
        self._btn_exit_preview.setProperty("compact", True)
        self._btn_exit_preview.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._btn_exit_preview.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_exit_preview.setIconSize(QSize(13, 13))
        self._btn_exit_preview.setToolTip("退出预览 (Esc)")
        self._btn_exit_preview.clicked.connect(self.exit_preview_requested.emit)
        top_row.addWidget(self._btn_exit_preview, 0, Qt.AlignmentFlag.AlignVCenter)

        root.addLayout(top_row)

        # Stacked sub-views
        self._sub_stack = QStackedWidget(self)
        self._pages_view = self._build_pages_view()
        self._report_view = self._build_report_view()
        self._sub_stack.addWidget(self._pages_view)   # index 0: pages
        self._sub_stack.addWidget(self._report_view)  # index 1: report
        root.addWidget(self._sub_stack, 1)

        self.set_item(None)
        self.apply_theme(self._tokens)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    @property
    def preview_service(self) -> PreviewService:
        assert self._preview_service is not None
        return self._preview_service

    @property
    def thumb_model(self) -> PageThumbListModel:
        return self._thumb_model

    @property
    def thumb_list(self) -> PageThumbListView:
        return self._thumb_list

    @property
    def active_page(self) -> int:
        return self._active_page

    @property
    def current_subtab(self) -> str:
        return self._subtab_seg.current_key()

    @property
    def zoom_factor(self) -> float:
        return self._zoom_factor

    @property
    def is_fit_width(self) -> bool:
        return self._fit_width

    @property
    def copy_report_button(self) -> QPushButton:
        return self._btn_copy_report

    @property
    def apply_preset_button(self) -> QPushButton:
        return self._btn_apply_preset

    @property
    def enable_body_only_button(self) -> QPushButton:
        return self._btn_enable_body_only

    @property
    def book_recommend_banner(self) -> QFrame:
        return self._book_recommend_card

    @property
    def skipped_non_body_tile(self) -> _MetricTile:
        return self._tile_skipped_non_body

    @property
    def resize_debounce_timer(self) -> QTimer:
        return self._resize_debounce_timer

    @property
    def zone_canvas(self) -> PdfZoneCanvas:
        return self._canvas

    @property
    def zone_toggle_button(self) -> _ZoneTogglePill:
        return self._btn_zone_edit

    @property
    def zone_bar(self) -> QFrame:
        return self._zone_bar

    @property
    def exit_preview_button(self) -> QPushButton:
        return self._btn_exit_preview

    def is_zone_edit_mode(self) -> bool:
        return self._zone_edit_mode

    def set_queue_count(self, count: int) -> None:
        self._queue_count = max(0, int(count))
        self._btn_zone_apply_all.setVisible(self._queue_count > 1)

    def set_zone_edit_mode(self, enabled: bool) -> None:
        flag = bool(enabled)
        if self._item is None or self._item.is_locked or self._item.status_key == "INVALID":
            flag = False
        if self._btn_zone_edit.isChecked() != flag:
            self._btn_zone_edit.blockSignals(True)
            self._btn_zone_edit.setChecked(flag)
            self._btn_zone_edit.blockSignals(False)
        self._apply_zone_edit_state(flag)

    def set_current_preset(self, preset_id: Optional[PresetId]) -> None:
        """Keep track of the active global preset in ConfigPanel."""
        self._current_preset = preset_id
        if self._item is not None and self._item.report is None and self._item.preflight is not None:
            self._sync_apply_preset_button()

    def set_body_only_enabled(self, enabled: bool) -> None:
        """Keep track of whether global ConfigPanel currently enables ``body_only``."""
        self._body_only_enabled = bool(enabled)
        self._sync_book_recommend_banner()

    def set_subtab(self, key: str) -> None:
        norm = "report" if key == "report" else "pages"
        self._subtab_seg.set_current_key(norm, emit=False)
        self._sub_stack.setCurrentIndex(1 if norm == "report" else 0)

    def _on_subtab_changed(self, key: str) -> None:
        self._sub_stack.setCurrentIndex(1 if key == "report" else 0)

    def set_item(
        self,
        item: Optional[QueueItemState],
        *,
        subtab: Optional[str] = None,
    ) -> None:
        """Display ``item`` in the preview & inspection panel."""
        same_file = (
            self._item is not None
            and item is not None
            and self._item.item_id == item.item_id
            and self._item.file_path == item.file_path
            and self._item.password == item.password
        )
        self._item = item

        if not same_file:
            if self._preview_service is not None:
                if self._active_canvas_req_id:
                    self._preview_service.cancel_request(self._active_canvas_req_id)
                if self._prefetch_canvas_req_id:
                    self._preview_service.cancel_request(self._prefetch_canvas_req_id)
                if self._pending_silhouette_req_id:
                    self._preview_service.cancel_request(self._pending_silhouette_req_id)
            self._active_page = 1
            self._raw_canvas_pixmap = None
            self._silhouette_pixmap = None
            self._pending_silhouette_req_id = ""
            self._draft_zones = None
            self._requested_thumbs.clear()
            self._pending_canvas_req = None
            self._active_canvas_req_id = ""
            self._prefetch_canvas_req_id = ""
            self._prefetch_canvas_page = -1

        self._sync_item_zones_to_canvas()
        self._refresh_pages_view(keep_pixmaps=same_file)
        self._refresh_report_view()

        if subtab is not None:
            self.set_subtab(subtab)

    def refresh_item(self, item: QueueItemState) -> None:
        """Refresh view when ``item`` metadata, unlock status, or report updates."""
        if self._item is None or self._item.item_id != item.item_id:
            return
        self.set_item(item)

    def sync_item_selection(
        self,
        item_id: str,
        page_range: str,
        selected_pages: Sequence[int],
    ) -> None:
        """Synchronize thumbnail checkboxes when per-file ``page_range`` input changes."""
        if self._item is None or self._item.item_id != item_id:
            return
        total = self._item.page_count
        if total <= 0:
            return
        if not (page_range or "").strip() and not selected_pages:
            if self._item.is_empty_page_selection:
                pages: Sequence[int] = []
            else:
                pages = list(range(1, total + 1))
        else:
            pages = selected_pages
        self._thumb_model.set_checked_pages(pages)
        self._update_selection_badge()

    def jump_to_page(self, page_num: int) -> None:
        """Jump HD preview canvas and thumbnail strip to 1-based ``page_num``."""
        if self._item is None or self._item.page_count <= 0:
            return
        clamped = max(1, min(int(page_num), self._item.page_count))
        self._active_page = clamped
        self._syncing_page_edit = True
        try:
            self._page_num_edit.setText(str(clamped))
            self._page_total_lbl.setText(f"/ {self._item.page_count}")
        finally:
            self._syncing_page_edit = False

        idx = self._thumb_model.index(clamped - 1, 0)
        if idx.isValid():
            self._thumb_list.setCurrentIndex(idx)
            self._thumb_list.scrollTo(idx, QAbstractItemView.ScrollHint.EnsureVisible)

        self._btn_prev_page.setEnabled(clamped > 1)
        self._btn_next_page.setEnabled(clamped < self._item.page_count)
        self._canvas.set_page_parity(clamped - 1)
        self._request_canvas_page(clamped - 1)

    def inject_rendered_pages(
        self,
        *,
        thumb_images: Optional[dict[int, QImage]] = None,
        canvas_page_index: Optional[int] = None,
        canvas_image: Optional[QImage] = None,
    ) -> None:
        """Synchronously populate rendered thumbnails/canvas (used by deterministic capture)."""
        if thumb_images:
            for p_idx, img in thumb_images.items():
                self._thumb_model.set_page_pixmap(p_idx, img)
        if canvas_image is not None and not canvas_image.isNull():
            if canvas_page_index is None or canvas_page_index == (self._active_page - 1):
                self._raw_canvas_pixmap = QPixmap.fromImage(canvas_image)
                self._apply_canvas_pixmap()

    # ------------------------------------------------------------------
    # Pages Sub-view Logic
    # ------------------------------------------------------------------

    def _refresh_pages_view(self, *, keep_pixmaps: bool = False) -> None:
        item = self._item
        if item is None:
            self.set_zone_edit_mode(False)
            self._pages_state_stack.setCurrentIndex(0)
            return
        if item.is_locked:
            self.set_zone_edit_mode(False)
            self._pages_state_stack.setCurrentIndex(1)
            return
        if item.status_key == "INVALID" or item.page_count <= 0:
            self.set_zone_edit_mode(False)
            if item.status_key == "PREFLIGHTING":
                self._invalid_preview.set_content(
                    title="预检中",
                    subtitle="",
                    icon_name="scan",
                    icon_tone="info",
                )
            else:
                self._invalid_preview.set_content(
                    title="无法预览",
                    subtitle=item.error_message or "",
                    icon_name="x-circle",
                    icon_tone="err",
                )
            self._pages_state_stack.setCurrentIndex(2)
            return

        total = item.page_count
        checked = self._resolve_checked_pages(item)
        warn_pages: set[int] = set()
        if item.preflight is not None:
            for pa in item.preflight.page_analyses:
                if pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.HYBRID_OCR):
                    warn_pages.add(pa.page_index + 1)

        self._thumb_model.set_document(
            total,
            checked,
            warn_pages=warn_pages,
            clear_pixmaps=not keep_pixmaps,
        )
        self._pages_state_stack.setCurrentIndex(3)
        self._update_selection_badge()
        self.jump_to_page(min(self._active_page, total))
        if self._zone_edit_mode and self._use_silhouette:
            self._request_silhouette()

    @staticmethod
    def _resolve_checked_pages(item: QueueItemState) -> list[int]:
        total = item.page_count
        if total <= 0:
            return []
        if item.is_empty_page_selection:
            return []
        if item.page_range.strip():
            try:
                return parse_page_range(item.page_range, total)
            except PageRangeError:
                pass
        if item.selected_pages:
            valid = sorted({p for p in item.selected_pages if 1 <= p <= total})
            if valid:
                return valid
        return list(range(1, total + 1))

    def _update_selection_badge(self) -> None:
        total = self._thumb_model.rowCount()
        checked = len(self._thumb_model.checked_pages_sorted())
        tone = "warn" if checked == 0 else ("neutral" if checked == total else "info")
        self._sel_count_badge.set_badge(f"已选 {checked}/{total} 页", tone)

    def _emit_selection_change(self, pages: list[int]) -> None:
        self._update_selection_badge()
        if self._item is None:
            return
        total = self._item.page_count
        if not pages:
            expr = ""
        else:
            expr = format_page_range(pages, total_pages=total, collapse_all=True)
        self.page_selection_changed.emit(self._item.item_id, expr, list(pages))

    def _on_page_toggled(self, page_num: int) -> None:
        pages = self._thumb_model.toggle_page(page_num)
        self._emit_selection_change(pages)

    def _on_select_all(self) -> None:
        pages = self._thumb_model.select_all()
        self._emit_selection_change(pages)

    def _on_invert_selection(self) -> None:
        pages = self._thumb_model.invert_selection()
        self._emit_selection_change(pages)

    def _on_clear_selection(self) -> None:
        pages = self._thumb_model.clear_selection()
        self._emit_selection_change(pages)

    def _on_page_input_commit(self) -> None:
        if self._syncing_page_edit or self._item is None:
            return
        raw = self._page_num_edit.text().strip()
        if raw.isdigit():
            self.jump_to_page(int(raw))
        else:
            self._page_num_edit.setText(str(self._active_page))

    def _step_zoom(self, delta: float) -> None:
        self._fit_width = False
        self._zoom_factor = max(0.5, min(2.5, round(self._zoom_factor + delta, 2)))
        self._zoom_lbl.setText(f"{int(round(self._zoom_factor * 100))}%")
        self._apply_canvas_pixmap()

    def _set_fit_width(self) -> None:
        self._fit_width = True
        self._zoom_factor = 1.0
        self._zoom_lbl.setText("适应")
        self._apply_canvas_pixmap()

    def _request_page_thumb(self, page_index: int) -> None:
        item = self._item
        if item is None or item.is_locked or not item.file_path or self._preview_service is None:
            return
        key = (item.file_path, page_index)
        cached = self._preview_service.get_cached_image(
            item.file_path,
            page_index,
            kind=PreviewKind.PAGE_THUMB,
            password=item.password,
        )
        if cached is not None:
            self._thumb_model.set_page_pixmap(page_index, cached)
            return
        if key in self._requested_thumbs:
            return
        if not Path(item.file_path).is_file():
            return
        self._requested_thumbs.add(key)
        self._preview_service.request_page(
            item.file_path,
            page_index,
            kind=PreviewKind.PAGE_THUMB,
            password=item.password,
        )

    def _request_canvas_page(self, page_index: int) -> None:
        item = self._item
        if item is None or item.is_locked or self._preview_service is None:
            return
        target_req = (item.file_path, page_index)
        if self._active_canvas_req_id and self._pending_canvas_req != target_req:
            self._preview_service.cancel_request(self._active_canvas_req_id)
            self._active_canvas_req_id = ""
        if self._prefetch_canvas_req_id and self._prefetch_canvas_page != page_index:
            self._preview_service.cancel_request(self._prefetch_canvas_req_id)
            self._prefetch_canvas_req_id = ""
            self._prefetch_canvas_page = -1

        self._pending_canvas_req = target_req
        cached = self._preview_service.get_cached_image(
            item.file_path,
            page_index,
            kind=PreviewKind.CANVAS,
            password=item.password,
        )
        if cached is not None:
            self._active_canvas_req_id = ""
            self._raw_canvas_pixmap = QPixmap.fromImage(cached)
            self._apply_canvas_pixmap()
            self._prefetch_adjacent_page(page_index + 1)
            return
        if not item.file_path or not Path(item.file_path).is_file():
            self._active_canvas_req_id = ""
            self._raw_canvas_pixmap = None
            self._canvas_label.setPixmap(QPixmap())
            self._canvas_label.setText(f"第 {page_index + 1} 页预览暂不可用")
            return
        self._canvas_label.setText(f"正在渲染第 {page_index + 1} 页...")
        self._active_canvas_req_id = self._preview_service.request_page(
            item.file_path,
            page_index,
            kind=PreviewKind.CANVAS,
            password=item.password,
            priority=0,
        )

    def _prefetch_adjacent_page(self, next_page_index: int) -> None:
        """Low-priority prefetch of ``next_page_index`` (page + 1) after active page settles."""
        item = self._item
        if item is None or item.is_locked or self._preview_service is None:
            return
        if next_page_index < 0 or next_page_index >= item.page_count:
            return
        if not item.file_path or not Path(item.file_path).is_file():
            return
        if (
            self._preview_service.get_cached_image(
                item.file_path,
                next_page_index,
                kind=PreviewKind.CANVAS,
                password=item.password,
            )
            is not None
        ):
            return
        if self._prefetch_canvas_req_id and self._prefetch_canvas_page == next_page_index:
            return
        if self._prefetch_canvas_req_id:
            self._preview_service.cancel_request(self._prefetch_canvas_req_id)
        self._prefetch_canvas_page = next_page_index
        self._prefetch_canvas_req_id = self._preview_service.request_page(
            item.file_path,
            next_page_index,
            kind=PreviewKind.CANVAS,
            password=item.password,
            priority=25,
        )

    def _on_preview_ready(
        self,
        _req_id: str,
        file_path: str,
        page_index: int,
        kind: object,
        qimage: object,
    ) -> None:
        if self._item is None or self._item.file_path != file_path:
            return
        if not isinstance(qimage, QImage) or qimage.isNull():
            return
        if kind == PreviewKind.PAGE_THUMB:
            self._thumb_model.set_page_pixmap(page_index, qimage)
        elif kind == PreviewKind.CANVAS:
            if page_index == self._prefetch_canvas_page:
                self._prefetch_canvas_req_id = ""
                self._prefetch_canvas_page = -1
            if page_index == (self._active_page - 1):
                self._active_canvas_req_id = ""
                self._raw_canvas_pixmap = QPixmap.fromImage(qimage)
                self._apply_canvas_pixmap()
                self._prefetch_adjacent_page(page_index + 1)

    def _on_preview_failed(
        self,
        _req_id: str,
        file_path: str,
        page_index: int,
        error_code: str,
        error_message: str,
    ) -> None:
        if self._item is None or self._item.file_path != file_path:
            return
        if error_code in ("ERR_PASSWORD_REQUIRED", "ERR_WRONG_PASSWORD"):
            self._pages_state_stack.setCurrentIndex(1)
            return
        if page_index == (self._active_page - 1):
            self._canvas_label.setPixmap(QPixmap())
            self._canvas_label.setText(error_message or "页面渲染失败")

    def _apply_canvas_pixmap(self) -> None:
        pm = (
            self._silhouette_pixmap
            if (
                self._zone_edit_mode
                and self._use_silhouette
                and self._silhouette_pixmap is not None
                and not self._silhouette_pixmap.isNull()
            )
            else self._raw_canvas_pixmap
        )
        if pm is None or pm.isNull():
            return
        vp = self._canvas_scroll.viewport()
        avail_w = max(180, (vp.width() if vp is not None else 320) - 24)
        if self._fit_width:
            target_w = avail_w
        else:
            target_w = max(120, int(round(avail_w * self._zoom_factor)))
        dpr = max(1.0, float(self._canvas.devicePixelRatioF()))
        phys_w = max(1, int(round(target_w * dpr)))
        scaled = pm.scaledToWidth(phys_w, Qt.TransformationMode.SmoothTransformation)
        scaled.setDevicePixelRatio(dpr)
        logical_size = QSize(
            max(1, int(round(scaled.width() / dpr))),
            max(1, int(round(scaled.height() / dpr))),
        )
        self._canvas.set_display_pixmap(scaled, logical_size)

    def _on_resize_debounced(self) -> None:
        if self._raw_canvas_pixmap is not None and self._fit_width:
            self._apply_canvas_pixmap()

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        if self._raw_canvas_pixmap is not None and self._fit_width:
            self._resize_debounce_timer.start(50)

    def _is_text_input_focused(self) -> bool:
        fw = QApplication.focusWidget()
        return isinstance(fw, QLineEdit) or self._page_num_edit.hasFocus()

    def _handle_ctrl_wheel(self, event: QWheelEvent) -> bool:
        if self.current_subtab != "pages":
            return False
        if self._item is None or self._item.is_locked or self._item.page_count <= 0:
            return False
        if self._pages_state_stack.currentIndex() != 3:
            return False
        angle_y = event.angleDelta().y()
        if angle_y == 0:
            angle_y = event.pixelDelta().y()
        if angle_y == 0:
            return False
        self._step_zoom(0.1 if angle_y > 0 else -0.1)
        event.accept()
        return True

    def _handle_preview_key_event(self, event: QKeyEvent) -> bool:
        if self._is_text_input_focused():
            return False
        if self.current_subtab != "pages":
            return False
        if self._item is None or self._item.is_locked or self._item.page_count <= 0:
            return False

        mods = event.modifiers()
        key = event.key()

        if self._zone_edit_mode:
            if key == Qt.Key.Key_Escape:
                self.set_zone_edit_mode(False)
                event.accept()
                return True
            if key in (
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
                Qt.Key.Key_Left,
                Qt.Key.Key_Right,
            ) and not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
                self._canvas.keyPressEvent(event)
                return event.isAccepted()

        if mods & Qt.KeyboardModifier.ControlModifier:
            if key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
                self._step_zoom(0.2)
                event.accept()
                return True
            if key in (Qt.Key.Key_Minus, Qt.Key.Key_Underscore):
                self._step_zoom(-0.2)
                event.accept()
                return True
            if key == Qt.Key.Key_0:
                self._set_fit_width()
                event.accept()
                return True
            return False

        if not (mods & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)):
            if key in (Qt.Key.Key_Left, Qt.Key.Key_PageUp):
                self.jump_to_page(self._active_page - 1)
                event.accept()
                return True
            if key in (Qt.Key.Key_Right, Qt.Key.Key_PageDown):
                self.jump_to_page(self._active_page + 1)
                event.accept()
                return True

        return False

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        t = self._tokens
        self._subtab_seg.apply_theme(t)
        self._btn_exit_preview.setIcon(get_icon("chevron-left", 13, t.text_primary, theme=t))
        _repolish(self._btn_exit_preview)
        self._empty_preview.apply_theme(t)
        self._locked_preview.apply_theme(t)
        self._invalid_preview.apply_theme(t)
        self._empty_report.apply_theme(t)
        self._sel_count_badge.apply_theme(t)
        self._rep_status_badge.apply_theme(t)
        self._thumb_list.apply_theme(t)

        for btn in (
            self._btn_prev_page,
            self._btn_next_page,
            self._btn_zoom_out,
            self._btn_zoom_in,
            self._btn_fit_width,
        ):
            btn.apply_theme(t)

        for tile in self._metric_tiles:
            tile.apply_theme(t)

        _repolish(self._page_num_edit)
        self._canvas.apply_theme(t)
        self._btn_zone_edit.set_dot_color(t.accent)
        self._btn_zone_edit.setIcon(get_icon("crop", 13, t.accent if self._btn_zone_edit.isChecked() else t.text_secondary, theme=t))
        _repolish(self._btn_zone_edit)
        _repolish(self._zone_bar)
        for zbtn in (
            self._btn_zone_header,
            self._btn_zone_footer,
            self._btn_zone_silhouette,
            self._btn_zone_reset,
            self._btn_zone_apply_all,
        ):
            _repolish(zbtn)
        if self._silhouette_pixmap is not None:
            self._silhouette_pixmap = None
            if self._zone_edit_mode and self._use_silhouette:
                self._request_silhouette()
        self._btn_force_ocr.setIcon(get_icon("scan", 15, t.accent, theme=t))
        self._btn_rep_open.setIcon(get_icon("external-link", 13, t.cta_fg, theme=t))
        self._btn_rep_reveal.setIcon(get_icon("folder-open", 13, t.text_primary, theme=t))
        self._btn_copy_report.setIcon(get_icon("copy", 13, t.text_primary, theme=t))
        self._btn_apply_preset.setIcon(get_icon("sparkles", 13, "#FFFFFF", theme=t))
        self._btn_enable_body_only.setIcon(get_icon("sparkles", 13, "#FFFFFF", theme=t))
        self._book_rec_icon.setPixmap(
            render_icon_pixmap("info", 15, t.badge_info_fg, stroke_width=1.75)
        )
        _repolish(self._book_rec_lbl)
        _repolish(self._book_recommend_card)

        if self._item is not None and (self._item.report is not None or self._item.preflight is not None):
            self._refresh_report_view()

    def shutdown(self) -> None:
        self._resize_debounce_timer.stop()
        if self._owns_service and self._preview_service is not None:
            self._preview_service.shutdown(timeout=2.0)
