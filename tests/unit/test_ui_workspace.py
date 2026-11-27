"""Unit tests for InkFlow PDF desktop workbench UI (dev-ui-workspace).

Runs cleanly under ``QT_QPA_PLATFORM=offscreen`` and verifies:
- ``WorkbenchProtocol`` structural & signal contract compliance
- State 0 (DropZoneWidget) <-> State 1 (QueueListView) transitions & recursive
  folder PDF ingestion with deduplication
- Virtualized ``QListView`` + ``QAbstractListModel`` + ``QStyledItemDelegate``
  rendering (including 120-file queue scalability & non-overlapping hotzones)
- Real-time bidirectional sync between per-file ``page_range`` input and
  virtualized thumbnail checkboxes + strict per-file scope isolation
- All 4 scenario presets linked to ``inkflow_pdf.core.presets``
- Quality report metrics, clickable warning-to-page jumps, and force-OCR retry
- All 6 frozen ``CAPTURE_SCENES`` across Light & Dark themes with zero widget
  clipping at both 1144x760 (default workbench) and 904x640 (minimum workbench)
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEventLoop, QPoint, QRect, Qt
from PySide6.QtGui import QFontDatabase, QImage
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QLineEdit,
    QListView,
    QPushButton,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertMode,
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    DocKind,
    ErrorCode,
    FilePreflight,
    HeaderFooterMode,
    OCRMode,
    PageAnalysis,
    PresetId,
    QueueItemStatus,
)
from inkflow_pdf.core.presets import PRESETS
from inkflow_pdf.ui.contracts import (
    CAPTURE_SCENES,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    WorkbenchProtocol,
)
from inkflow_pdf.ui.pages.workbench_page import WorkbenchPage
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import DARK_TOKENS, LIGHT_TOKENS, ThemeManager
from inkflow_pdf.ui.widgets.config_panel import ConfigPanel
from inkflow_pdf.ui.widgets.drop_zone import DropZoneWidget, collect_pdf_paths
from inkflow_pdf.ui.widgets.preview_panel import (
    PageThumbListModel,
    PageThumbListView,
    PreviewPanel,
    extract_warning_page_number,
)
from inkflow_pdf.ui.widgets.queue_list import (
    QueueItemDelegate,
    QueueListModel,
    QueueListView,
    format_done_summary,
    preflight_badge_info,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    # Register Windows system fonts when Qt offscreen starts with an empty font database
    if not QFontDatabase.families():
        for font_file in (
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\msyhbd.ttc",
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\consola.ttf",
            r"C:\Windows\Fonts\consolab.ttf",
        ):
            if Path(font_file).is_file():
                QFontDatabase.addApplicationFont(font_file)
    mgr = ThemeManager(mode=ThemeMode.LIGHT, app=app)
    mgr.apply_to_app(app)
    return app


def _pump(ms: int = 20) -> None:
    QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, ms)


def _create_pdf(path: Path, num_pages: int = 6) -> Path:
    import fitz

    path.parent.mkdir(parents=True, exist_ok=True)
    doc = fitz.open()
    try:
        for i in range(num_pages):
            page = doc.new_page(width=595, height=842)
            page.draw_rect(fitz.Rect(36, 36, 559, 806), color=(0.25, 0.35, 0.72), width=1.5)
            page.insert_text((64, 90), f"InkFlow Workspace Test Page {i + 1}", fontsize=18)
        doc.save(str(path))
    finally:
        doc.close()
    return path


def _assert_no_clipped_controls(root: QWidget, context: str) -> None:
    """Audit visible interactive controls to ensure none are squashed/clipped."""
    _pump(30)
    for child in root.findChildren(QWidget):
        if not child.isVisible():
            continue
        if isinstance(child, (QPushButton, QLineEdit, QComboBox)):
            w, h = child.width(), child.height()
            min_hint = child.minimumSizeHint()
            assert w > 0 and h > 0, f"[{context}] zero-sized widget {child.objectName() or type(child).__name__}"
            if min_hint.height() > 0:
                assert h >= min_hint.height() - 2, (
                    f"[{context}] vertically clipped {child.objectName() or type(child).__name__}: "
                    f"height={h} < min_hint={min_hint.height()}"
                )
            if isinstance(child, QPushButton) and child.text():
                fm = child.fontMetrics()
                text_w = fm.horizontalAdvance(child.text())
                assert w >= text_w + 8, (
                    f"[{context}] text clipped on button {child.text()!r}: width={w} < text_w={text_w}"
                )


# ---------------------------------------------------------------------------
# 1. DropZone & Recursive PDF Collection
# ---------------------------------------------------------------------------


def test_drop_zone_and_recursive_pdf_collection(qapp: QApplication, tmp_path: Path) -> None:
    p1 = _create_pdf(tmp_path / "a.pdf", num_pages=1)
    p2 = _create_pdf(tmp_path / "nested" / "b.PDF", num_pages=1)
    (tmp_path / "nested" / "ignore.txt").write_text("hello", encoding="utf-8")

    # Duplicate input + directory recursion should yield 2 unique PDFs
    collected = collect_pdf_paths([str(p1), str(tmp_path), str(p2)])
    assert len(collected) == 2
    assert {Path(p).name.lower() for p in collected} == {"a.pdf", "b.pdf"}

    dz = DropZoneWidget(theme=LIGHT_TOKENS)
    dz.resize(680, 560)
    dz.show()
    _pump()
    assert not dz.grab().isNull()

    # Signals fire cleanly
    clicked: list[str] = []
    dz.select_files_clicked.connect(lambda: clicked.append("files"))
    dz.select_folder_clicked.connect(lambda: clicked.append("folder"))
    dz.select_files_button.click()
    dz.select_folder_button.click()
    assert clicked == ["files", "folder"]

    dz.apply_theme(DARK_TOKENS)
    _pump()
    assert not dz.grab().isNull()
    dz.close()


# ---------------------------------------------------------------------------
# 2. Virtualized Queue Model, Delegate & 120-File Scalability
# ---------------------------------------------------------------------------


def test_virtualized_queue_model_delegate_and_hotzones(qapp: QApplication) -> None:
    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    try:
        assert isinstance(wb, WorkbenchProtocol)
        assert isinstance(wb.queue_view, QListView)
        assert isinstance(wb.queue_model, QueueListModel)
        assert isinstance(wb.queue_view.itemDelegate(), QueueItemDelegate)
        assert wb.is_empty_state() is True

        # Add 120 items to prove virtualized model handles large batches with zero per-row widgets
        bulk_items = [
            QueueItemState(
                item_id=f"bulk-{i}",
                file_path=f"C:/docs/batch_{i:03d}.pdf",
                file_name=f"batch_{i:03d}.pdf",
                file_size=1024 * (i + 10),
                page_count=10,
                status=QueueItemStatus.READY,
                preflight=FilePreflight(
                    file_path=f"C:/docs/batch_{i:03d}.pdf",
                    page_count=10,
                    doc_kind=DocKind.NATIVE,
                ),
            )
            for i in range(120)
        ]
        t0 = time.perf_counter()
        added = wb.queue_model.add_items(bulk_items)
        elapsed = time.perf_counter() - t0
        assert len(added) == 120
        assert elapsed < 1.0
        # No per-row QWidget children inside queue viewport
        assert wb.queue_view.viewport().findChildren(QWidget) == []

        # Verify all 6 semantic preflight badge texts
        cases = [
            (DocKind.NATIVE, QueueItemStatus.READY, "原生文字", "ok"),
            (DocKind.SCANNED, QueueItemStatus.READY, "扫描件·需OCR", "warn"),
            (DocKind.HYBRID, QueueItemStatus.READY, "图文混合", "info"),
            (DocKind.GARBLED, QueueItemStatus.READY, "编码异常", "err"),
            (DocKind.ENCRYPTED, QueueItemStatus.LOCKED, "已加密", "warn"),
            (DocKind.CORRUPTED, QueueItemStatus.INVALID, "异常文件", "err"),
        ]
        for kind, status, exp_text, exp_tone in cases:
            st = QueueItemState(
                item_id="t",
                file_path="C:/t.pdf",
                status=status,
                preflight=FilePreflight(
                    file_path="C:/t.pdf",
                    doc_kind=kind,
                    needs_password=(status == QueueItemStatus.LOCKED),
                    password_accepted=(status != QueueItemStatus.LOCKED),
                ),
            )
            assert preflight_badge_info(st) == (exp_text, exp_tone)

        # Verify DONE hotzones don't overlap each other
        done_item = QueueItemState(
            item_id="done-1",
            file_path="C:/done.pdf",
            page_count=12,
            status=QueueItemStatus.DONE,
            output_path="C:/done.docx",
            report=ConvertReport(
                task_id="done-1",
                output_path="C:/done.docx",
                status=QueueItemStatus.DONE,
                total_pages=12,
                converted_pages=12,
                tables_detected=3,
                elapsed_sec=2.4,
            ),
        )
        summary = format_done_summary(done_item)
        assert "完成" in summary and "2.4s" in summary and "12页" in summary and "3表格" in summary

        delegate = wb.queue_view.card_delegate
        zones = delegate.compute_hotzones(QRect(0, 0, 680, 84), done_item)
        for key in ("open_word", "reveal", "report", "force_ocr", "remove"):
            assert key in zones
        rects = list(zones.values())
        for i in range(len(rects)):
            for j in range(i + 1, len(rects)):
                assert not rects[i].intersects(rects[j]), f"Overlapping hotzones: {rects[i]} vs {rects[j]}"
    finally:
        wb.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 3. Bidirectional Per-File Page Range <-> Thumbnail Checkbox Sync & Scope Isolation
# ---------------------------------------------------------------------------


def test_bidirectional_page_range_sync_and_scoping(qapp: QApplication, tmp_path: Path) -> None:
    pdf_a = _create_pdf(tmp_path / "doc_a.pdf", num_pages=6)
    pdf_b = _create_pdf(tmp_path / "doc_b.pdf", num_pages=4)

    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()

    try:
        preflight_reqs: list[tuple[str, str, str]] = []
        wb.preflight_requested.connect(lambda iid, fp, pw: preflight_reqs.append((iid, fp, pw)))

        ids = wb.add_files([str(pdf_a), str(pdf_b)])
        assert len(ids) == 2
        assert wb.is_empty_state() is False
        assert len(preflight_reqs) == 2

        # Duplicate add is ignored
        assert wb.add_files([str(pdf_a)]) == []

        # Push preflight results
        wb.update_item_preflight(
            ids[0],
            FilePreflight(file_path=str(pdf_a), page_count=6, doc_kind=DocKind.NATIVE),
        )
        wb.update_item_preflight(
            ids[1],
            FilePreflight(file_path=str(pdf_b), page_count=4, doc_kind=DocKind.SCANNED),
        )

        # Select doc_a and type "1-3, 5" into per-file inline quick bar
        wb.select_item(ids[0])
        wb.set_right_tab("preview")
        _pump()

        assert isinstance(wb.preview_panel.thumb_list, PageThumbListView)
        assert isinstance(wb.preview_panel.thumb_model, PageThumbListModel)

        wb.quick_bar.page_range_edit.setText("1-3, 5")
        _pump()
        assert wb.quick_bar.is_range_valid is True
        assert wb.get_item(ids[0]).page_range == "1-3, 5"
        assert wb.get_item(ids[0]).selected_pages == [1, 2, 3, 5]
        assert wb.preview_panel.thumb_model.checked_pages_sorted() == [1, 2, 3, 5]

        # Toggle page 4 in PreviewPanel -> should merge into "1-5" and sync back to quick bar!
        wb.preview_panel.thumb_list.page_toggled.emit(4)
        _pump()
        assert wb.preview_panel.thumb_model.checked_pages_sorted() == [1, 2, 3, 4, 5]
        assert wb.get_item(ids[0]).page_range == "1-5"
        assert wb.quick_bar.page_range_edit.text() == "1-5"

        # Invert selection -> only page 6 remains selected
        wb.preview_panel._on_invert_selection()
        _pump()
        assert wb.preview_panel.thumb_model.checked_pages_sorted() == [6]
        assert wb.get_item(ids[0]).page_range == "6"
        assert wb.quick_bar.page_range_edit.text() == "6"

        # Clear selection -> 0 checked, then toggling page 2 yields "2"
        wb.preview_panel._on_clear_selection()
        _pump()
        assert wb.preview_panel.thumb_model.checked_pages_sorted() == []
        wb.preview_panel.thumb_list.page_toggled.emit(2)
        _pump()
        assert wb.get_item(ids[0]).page_range == "2"
        assert wb.quick_bar.page_range_edit.text() == "2"

        # Select All collapses page_range back to "" (all pages)
        wb.preview_panel._on_select_all()
        _pump()
        assert wb.preview_panel.thumb_model.checked_pages_sorted() == [1, 2, 3, 4, 5, 6]
        assert wb.get_item(ids[0]).page_range == ""

        # Re-apply "1-3, 5" to doc_a and verify doc_b stays completely isolated!
        wb.quick_bar.page_range_edit.setText("1-3, 5")
        _pump()
        wb.select_item(ids[1])
        _pump()
        assert wb.quick_bar.page_range_edit.text() == ""
        assert wb.get_item(ids[1]).page_range == ""
        assert wb.get_global_options().page_range == ""
        assert wb.get_global_options().selected_pages is None

        # Invalid page range marks invalid without crashing
        wb.quick_bar.page_range_edit.setText("1-99")
        _pump()
        assert wb.quick_bar.is_range_valid is False
        wb.quick_bar.page_range_edit.setText("")
        _pump()
        assert wb.quick_bar.is_range_valid is True

        # Start conversion emits isolated QueueTaskSpec per file
        started_batches: list[list[QueueTaskSpec]] = []
        wb.start_requested.connect(started_batches.append)
        wb.config_panel.cta_button.click()
        _pump()
        assert len(started_batches) == 1
        specs = {s.item_id: s for s in started_batches[0]}
        assert specs[ids[0]].page_range == "1-3, 5"
        assert specs[ids[0]].options.page_range == "1-3, 5"
        assert specs[ids[1]].page_range == ""
        assert specs[ids[1]].options.page_range == ""
        assert wb.get_global_options().page_range == ""

        # While converting, clicking CTA emits cancel_requested("")
        cancels: list[str] = []
        wb.cancel_requested.connect(cancels.append)
        wb.update_item_progress(
            ids[0],
            ConvertProgress(task_id=ids[0], current_page=2, total_pages=4, elapsed_sec=1.5),
        )
        _pump()
        assert "安全停止" in wb.config_panel.cta_button.text()
        wb.config_panel.cta_button.click()
        assert cancels == [""]

        # Complete item & test force-OCR retry + warning click jump
        wb.update_item_done(
            ids[0],
            ConvertReport(
                task_id=ids[0],
                source_path=str(pdf_a),
                output_path=str(tmp_path / "doc_a.docx"),
                status=QueueItemStatus.DONE,
                total_pages=6,
                converted_pages=6,
                ocr_pages=1,
                tables_detected=2,
                elapsed_sec=1.8,
                warnings=["第 4 页检测到低置信度文字，建议核对"],
            ),
        )
        wb.update_item_done(
            ids[1],
            ConvertReport(
                task_id=ids[1],
                source_path=str(pdf_b),
                output_path=str(tmp_path / "doc_b.docx"),
                status=QueueItemStatus.DONE,
                total_pages=4,
                converted_pages=4,
                elapsed_sec=2.2,
            ),
        )
        _pump()
        assert "开始转换" in wb.config_panel.cta_button.text()

        # Verify clickable warning jumps from report subtab to page 4 in pages subtab
        assert extract_warning_page_number("第 4 页检测到异常") == 4
        assert extract_warning_page_number("Page 12 warning") == 12
        wb.select_item(ids[0])
        wb.set_right_tab("preview")
        wb.preview_panel.set_subtab("report")
        _pump()
        assert len(wb.preview_panel._warning_buttons) == 1
        wb.preview_panel._warning_buttons[0].click()
        _pump()
        assert wb.preview_panel.current_subtab == "pages"
        assert wb.preview_panel.active_page == 4

        # Verify force-OCR retry signal
        retries: list[QueueTaskSpec] = []
        wb.retry_ocr_requested.connect(retries.append)
        wb.preview_panel._on_force_ocr_clicked()
        assert len(retries) == 1
        assert retries[0].force_ocr is True
        assert retries[0].options.ocr_mode == OCRMode.FORCE
        # Global OCR mode remains untouched
        assert wb.get_global_options().ocr_mode == OCRMode.AUTO
    finally:
        wb.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 4. ConfigPanel 4-Preset Linkage & Zero Global Page Range
# ---------------------------------------------------------------------------


def test_config_panel_presets_and_advanced_options(qapp: QApplication) -> None:
    panel = ConfigPanel(theme=LIGHT_TOKENS)
    panel.resize(360, 720)
    panel.show()
    _pump()

    try:
        # Advanced section defaults to collapsed
        assert panel.advanced_section.is_expanded() is False

        # Preserve custom output dir and conflict policy across preset switches
        panel.set_output_dir("C:/CustomOut", emit=False)
        opts_before = panel.get_options()
        opts_before.conflict_policy = ConflictPolicy.OVERWRITE
        panel.set_options(opts_before, emit=False)

        emitted: list[ConvertOptions] = []
        panel.options_changed.connect(emitted.append)

        for pid in (PresetId.GENERAL, PresetId.ACADEMIC, PresetId.TABLE, PresetId.SCAN):
            panel.preset_buttons[pid].click()
            _pump()
            got = panel.get_options()
            spec = PRESETS[pid]
            assert got.preset == pid
            assert got.mode == spec.mode
            assert got.ocr_mode == spec.ocr_mode
            assert got.hf_mode == spec.hf_mode
            assert got.keep_images == spec.keep_images
            assert got.remove_watermarks == spec.remove_watermarks
            assert got.enhance_tables == spec.enhance_tables
            assert got.merge_cross_page_tables == spec.merge_cross_page_tables
            assert got.multi_column_strict == spec.multi_column_strict
            # Non-preset output fields preserved
            assert got.output_dir == "C:/CustomOut"
            assert got.conflict_policy == ConflictPolicy.OVERWRITE
            # Strictly never carries global page_range
            assert got.page_range == ""
            assert got.selected_pages is None

        assert len(emitted) == 4

        # Expand advanced options and check no clipped controls
        panel.advanced_section.set_expanded(True, emit=True)
        _pump()
        _assert_no_clipped_controls(panel, "config_panel_expanded")

        panel.apply_theme(DARK_TOKENS)
        _pump()
        assert not panel.grab().isNull()
    finally:
        panel.close()


# ---------------------------------------------------------------------------
# 5. All 6 CAPTURE_SCENES x Light & Dark Themes + Zero-Clipping Audit
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("scene_id", CAPTURE_SCENES)
def test_all_capture_scenes_light_dark_and_zero_clipping(qapp: QApplication, scene_id: str) -> None:
    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()

    try:
        wb.apply_capture_state(scene_id)
        _pump(40)
        pm_light = wb.grab()
        assert not pm_light.isNull()
        assert pm_light.width() >= 1144 and pm_light.height() >= 760
        _assert_no_clipped_controls(wb, f"light_{scene_id}_1144x760")

        # Switch live to Dark theme and re-verify
        wb.apply_theme(DARK_TOKENS)
        _pump(40)
        pm_dark = wb.grab()
        assert not pm_dark.isNull()
        _assert_no_clipped_controls(wb, f"dark_{scene_id}_1144x760")

        # Verify compact minimum window budget (960 - 56 = 904 x 640) also has zero clipping
        wb.resize(904, 640)
        _pump(40)
        _assert_no_clipped_controls(wb, f"dark_{scene_id}_904x640")
    finally:
        wb.close()
        svc.shutdown()
