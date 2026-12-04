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
import sys
import time
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEventLoop, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QFontDatabase, QImage, QWheelEvent
from PySide6.QtTest import QTest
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
from inkflow_pdf.ui.capture_harness import audit_layout_clipping
from inkflow_pdf.ui.contracts import (
    CAPTURE_SCENES,
    PreviewKind,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    WorkbenchProtocol,
)
from inkflow_pdf.ui.main_window import MainWindow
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
    # Register system fonts when Qt offscreen starts with an empty font database
    if not QFontDatabase.families():
        candidates: list[Path] = []
        if sys.platform == "darwin":
            candidates.extend(
                [
                    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
                    Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
                    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
                    Path("/System/Library/Fonts/Menlo.ttc"),
                ]
            )
            try:
                from inkflow_pdf.engine.cjk_fonts import find_system_font

                for role in ("sans", "mono", "serif"):
                    found = find_system_font(role)
                    if found is not None:
                        p = Path(found[0] if isinstance(found, tuple) else found)
                        if p.is_file() and p.name.lower() not in ("pingfang.ttc", "pingfangui.ttc"):
                            candidates.append(p)
            except Exception:
                pass
        else:
            candidates.extend(
                [
                    Path(r"C:\Windows\Fonts\msyh.ttc"),
                    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
                    Path(r"C:\Windows\Fonts\segoeui.ttf"),
                    Path(r"C:\Windows\Fonts\segoeuib.ttf"),
                    Path(r"C:\Windows\Fonts\consola.ttf"),
                    Path(r"C:\Windows\Fonts\consolab.ttf"),
                ]
            )
        seen_fonts: set[Path] = set()
        for font_file in candidates:
            if font_file not in seen_fonts and font_file.is_file():
                seen_fonts.add(font_file)
                QFontDatabase.addApplicationFont(str(font_file))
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


def _assert_quickbar_zero_overlap(wb: WorkbenchPage, context: str) -> None:
    """Ensure SelectedItemQuickBar children never overlap or slice glyphs at compact widths."""
    _pump(30)
    qb = wb.quick_bar
    if not qb.isVisible():
        return
    direct_children = [
        c for c in qb.findChildren(QWidget, options=Qt.FindChildOption.FindDirectChildrenOnly) if c.isVisible()
    ]
    qb_rect = qb.rect()
    for i, c1 in enumerate(direct_children):
        g1 = c1.geometry()
        assert qb_rect.contains(g1.adjusted(1, 1, -1, -1)), (
            f"[{context}] QuickBar child {c1.objectName() or type(c1).__name__} overflows bar: {g1} vs {qb_rect}"
        )
        for c2 in direct_children[i + 1 :]:
            g2 = c2.geometry()
            assert not g1.intersects(g2), (
                f"[{context}] QuickBar children overlap: "
                f"{c1.objectName() or type(c1).__name__}({g1}) vs "
                f"{c2.objectName() or type(c2).__name__}({g2})"
            )
    for btn in (qb._btn_preview, qb._btn_unlock):
        if btn.isVisible():
            assert btn.width() >= btn.sizeHint().width(), (
                f"[{context}] QuickBar button {btn.text()!r} squeezed: "
                f"width={btn.width()} < sizeHint={btn.sizeHint().width()}"
            )
    if qb._range_badge.isVisible():
        assert qb._range_badge.width() >= qb._range_badge.sizeHint().width(), (
            f"[{context}] QuickBar range badge squeezed: "
            f"width={qb._range_badge.width()} < sizeHint={qb._range_badge.sizeHint().width()}"
        )
    if qb._name_label.isVisible() and qb._name_label.text():
        fm = qb._name_label.fontMetrics()
        txt_w = fm.horizontalAdvance(qb._name_label.text())
        assert qb._name_label.width() >= txt_w - 1, (
            f"[{context}] QuickBar filename sliced mid-glyph {qb._name_label.text()!r}: "
            f"label_w={qb._name_label.width()} < text_w={txt_w}"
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
        assert wb.config_panel.cta_button.text() == "停止"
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
def test_all_capture_scenes_light_dark_and_zero_clipping(
    qapp: QApplication, scene_id: str, tmp_path: Path
) -> None:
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
        assert audit_layout_clipping(wb, scene_label=f"light_{scene_id}_1144x760") == []

        # Switch live to Dark theme and re-verify
        wb.apply_theme(DARK_TOKENS)
        _pump(40)
        pm_dark = wb.grab()
        assert not pm_dark.isNull()
        _assert_no_clipped_controls(wb, f"dark_{scene_id}_1144x760")
        assert audit_layout_clipping(wb, scene_label=f"dark_{scene_id}_1144x760") == []

        # Verify compact minimum window budget (960 - 56 = 904 x 640) also has zero clipping
        wb.resize(904, 640)
        _pump(40)
        _assert_no_clipped_controls(wb, f"dark_{scene_id}_904x640")
        assert audit_layout_clipping(wb, scene_label=f"dark_{scene_id}_904x640") == []
    finally:
        wb.close()
        svc.shutdown()

    # Also verify full MainWindow shell at 1200x760 and 960x640 minimum window budget
    from inkflow_pdf.core.config import ConfigManager
    from inkflow_pdf.core.history import HistoryStore

    cfg_mgr = ConfigManager(tmp_path / f"cfg_{scene_id}.json")
    hist_store = HistoryStore(tmp_path / f"hist_{scene_id}.db")
    theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    theme_mgr.apply_to_app(qapp)
    shell_svc = PreviewService()
    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        preview_service=shell_svc,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    try:
        win.resize(1200, 760)
        win.show()
        _pump(30)
        if scene_id == "06_history":
            win.set_current_page("history")
            win.history_page.refresh()
        else:
            win.set_current_page("workbench")
            win.workbench_page.apply_capture_state(scene_id)
        _pump(40)
        assert audit_layout_clipping(win, scene_label=f"win_light_{scene_id}_1200x760") == []

        win.resize(960, 640)
        _pump(40)
        assert audit_layout_clipping(win, scene_label=f"win_light_{scene_id}_960x640") == []
        if scene_id != "06_history":
            _assert_quickbar_zero_overlap(win.workbench_page, f"win_light_{scene_id}_960x640")
            # Also explicitly switch right tab to preview at 960x640 to test narrowest queue pane!
            win.workbench_page.set_right_tab("preview")
            _pump(30)
            _assert_quickbar_zero_overlap(win.workbench_page, f"win_light_{scene_id}_960x640_preview_tab")

        theme_mgr.set_theme(ThemeMode.DARK, force_emit=True)
        _pump(40)
        assert audit_layout_clipping(win, scene_label=f"win_dark_{scene_id}_960x640") == []
        if scene_id != "06_history":
            _assert_quickbar_zero_overlap(win.workbench_page, f"win_dark_{scene_id}_960x640")
    finally:
        win.close()
        win.cleanup()


# ---------------------------------------------------------------------------
# 6. V1.1 Empty Page Selection Guard (explicit_empty_pages)
# ---------------------------------------------------------------------------


def test_explicit_empty_pages_guard_and_recovery(qapp: QApplication, tmp_path: Path) -> None:
    pdf_a = _create_pdf(tmp_path / "empty_guard_a.pdf", num_pages=5)
    pdf_b = _create_pdf(tmp_path / "empty_guard_b.pdf", num_pages=3)

    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()

    try:
        ids = wb.add_files([str(pdf_a), str(pdf_b)])
        wb.update_item_preflight(
            ids[0],
            FilePreflight(file_path=str(pdf_a), page_count=5, doc_kind=DocKind.NATIVE),
        )
        wb.update_item_preflight(
            ids[1],
            FilePreflight(file_path=str(pdf_b), page_count=3, doc_kind=DocKind.NATIVE),
        )

        started: list[list[QueueTaskSpec]] = []
        toasts: list[tuple[str, str]] = []
        wb.start_requested.connect(started.append)
        wb.toast_requested.connect(lambda msg, tone: toasts.append((msg, tone)))

        # Remove second item first to test single-file empty-page block
        wb._on_queue_action(ids[1], "remove")
        wb.select_item(ids[0])
        wb.set_right_tab("preview")
        _pump()

        # Clear all pages -> explicit_empty_pages becomes True
        wb.preview_panel._on_clear_selection()
        _pump()
        item_a = wb.get_item(ids[0])
        assert item_a is not None
        assert item_a.explicit_empty_pages is True
        assert item_a.is_empty_page_selection is True
        assert item_a.selected_pages == []
        # Verify to_task_spec never turns explicit empty into None ("all pages")
        spec_empty = item_a.to_task_spec(ConvertOptions())
        assert spec_empty.explicit_empty_pages is True
        assert spec_empty.options is not None and spec_empty.options.selected_pages == []

        # CTA disabled with friendly prompt, and request_start_conversion emits toast & blocks start
        assert wb.config_panel.cta_button.isEnabled() is False
        assert "请至少勾选 1 页" in wb.config_panel.cta_button.text()
        wb.request_start_conversion()
        assert started == []
        assert any("请至少勾选 1 页" in m for m, _t in toasts)

        # Force OCR & Retry are also blocked when 0 pages selected
        toasts.clear()
        wb._emit_force_ocr(ids[0])
        assert any("请至少勾选 1 页" in m for m, _t in toasts)

        # Re-add doc_b, switch selection away and back -> doc_a stays 0/5 (never silently re-checks all!)
        ids_b = wb.add_files([str(pdf_b)])
        wb.update_item_preflight(
            ids_b[0],
            FilePreflight(file_path=str(pdf_b), page_count=3, doc_kind=DocKind.NATIVE),
        )
        wb.select_item(ids_b[0])
        _pump()
        wb.select_item(ids[0])
        _pump()
        assert wb.preview_panel.thumb_model.checked_pages_sorted() == []
        assert "0/5" in wb.quick_bar._range_badge.text()

        # Recovery 1: Toggling page 3 clears explicit_empty_pages automatically
        wb.preview_panel.thumb_list.page_toggled.emit(3)
        _pump()
        assert item_a.explicit_empty_pages is False
        assert item_a.selected_pages == [3]
        assert item_a.page_range == "3"

        # Clear again, then Recovery 2: Typing page range in QuickBar clears explicit_empty_pages
        wb.preview_panel._on_clear_selection()
        _pump()
        assert item_a.explicit_empty_pages is True
        wb.quick_bar.page_range_edit.setText("2-4")
        _pump()
        assert item_a.explicit_empty_pages is False
        assert item_a.selected_pages == [2, 3, 4]

        # Cross-tab start conversion via Ctrl+Return method works directly from preview tab!
        wb.set_right_tab("preview")
        wb.request_start_conversion()
        assert len(started) == 1
        assert len(started[0]) == 2
        by_id = {s.item_id: s for s in started[0]}
        assert by_id[ids[0]].selected_pages == [2, 3, 4]
        assert by_id[ids_b[0]].selected_pages == [1, 2, 3]

        # Stop conversion via Esc method emits cancel_requested("")
        cancels: list[str] = []
        wb.cancel_requested.connect(cancels.append)
        wb.request_stop_conversion()
        assert cancels == [""]
    finally:
        wb.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 7. Context Menu, Clipboard Copy, Queue Keyboard Stream & Dynamic Clear-Failed
# ---------------------------------------------------------------------------


def test_context_menu_keyboard_stream_reorder_and_clear_failed(
    qapp: QApplication, tmp_path: Path
) -> None:
    p1 = _create_pdf(tmp_path / "one.pdf", num_pages=2)
    p2 = _create_pdf(tmp_path / "two.pdf", num_pages=2)
    p3 = _create_pdf(tmp_path / "three.pdf", num_pages=2)
    out_docx = tmp_path / "one.docx"
    out_docx.write_bytes(b"docx-content")

    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()
    wb.activateWindow()
    _pump()

    try:
        ids = wb.add_files([str(p1), str(p2), str(p3)])
        for iid, path in zip(ids, (p1, p2, p3)):
            wb.update_item_preflight(
                iid,
                FilePreflight(file_path=str(path), page_count=2, doc_kind=DocKind.NATIVE),
            )

        # Clear-failed button hidden when no abnormal items exist
        assert wb.clear_failed_button.isVisible() is False

        # Signals capture
        opened_outputs: list[str] = []
        opened_sources: list[str] = []
        revealed_paths: list[str] = []
        removed_batches: list[list[str]] = []
        unlock_dialogs: list[tuple[str, str]] = []
        toasts: list[tuple[str, str]] = []

        wb.open_output_requested.connect(opened_outputs.append)
        wb.open_source_requested.connect(opened_sources.append)
        wb.reveal_output_requested.connect(revealed_paths.append)
        wb.items_removed.connect(removed_batches.append)
        wb.unlock_dialog_requested.connect(lambda iid, fp: unlock_dialogs.append((iid, fp)))
        wb.toast_requested.connect(lambda m, t: toasts.append((m, t)))

        # Context menu on READY item (ids[1], middle row):
        item2 = wb.get_item(ids[1])
        assert item2 is not None
        menu_light = wb.queue_view.build_context_menu(item2)
        assert LIGHT_TOKENS.bg_surface in menu_light.styleSheet()
        act_by_key = {a.data(): a for a in menu_light.actions() if a.data()}
        expected_keys = {
            "open_word",
            "open_source",
            "reveal",
            "copy_path",
            "preview",
            "report",
            "force_ocr",
            "move_up",
            "move_down",
            "remove",
        }
        assert expected_keys.issubset(set(act_by_key.keys()))
        assert act_by_key["open_word"].isEnabled() is False
        assert act_by_key["open_source"].isEnabled() is True
        assert act_by_key["move_up"].isEnabled() is True
        assert act_by_key["move_down"].isEnabled() is True

        # Copy path on READY item copies source PDF path & emits toast
        act_by_key["copy_path"].trigger()
        assert QApplication.clipboard().text() == str(p2)
        assert any("源 PDF" in m for m, _ in toasts)

        # Reveal on READY item reveals source PDF path
        act_by_key["reveal"].trigger()
        assert revealed_paths[-1] == str(p2)

        # Open source PDF emits open_source_requested
        act_by_key["open_source"].trigger()
        assert opened_sources == [str(p2)]

        # Mark item 1 as DONE and check context menu in Dark theme
        wb.apply_theme(DARK_TOKENS)
        wb.update_item_done(
            ids[0],
            ConvertReport(
                task_id=ids[0],
                source_path=str(p1),
                output_path=str(out_docx),
                status=QueueItemStatus.DONE,
                total_pages=2,
                converted_pages=2,
            ),
        )
        item1 = wb.get_item(ids[0])
        assert item1 is not None
        menu_dark = wb.queue_view.build_context_menu(item1)
        assert DARK_TOKENS.bg_surface in menu_dark.styleSheet()
        dark_acts = {a.data(): a for a in menu_dark.actions() if a.data()}
        assert dark_acts["open_word"].isEnabled() is True
        assert dark_acts["move_up"].isEnabled() is False  # top row cannot move up
        dark_acts["copy_path"].trigger()
        assert QApplication.clipboard().text() == str(out_docx)
        dark_acts["reveal"].trigger()
        assert revealed_paths[-1] == str(out_docx)

        # Queue keyboard reordering: Alt+Up / Alt+Down on QueueListView
        wb.select_item(ids[1])
        wb.queue_view.setFocus()
        _pump()
        QTest.keyClick(wb.queue_view, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        _pump()
        assert [it.item_id for it in wb.get_items()] == [ids[1], ids[0], ids[2]]
        QTest.keyClick(wb.queue_view, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        _pump()
        assert [it.item_id for it in wb.get_items()] == [ids[0], ids[1], ids[2]]

        # Input focus guard: pressing Delete / Backspace / Alt+Up inside PerFilePageRangeEdit
        # MUST edit text and NEVER delete or reorder queue items!
        wb.select_item(ids[1])
        wb.quick_bar.page_range_edit.setFocus()
        wb.quick_bar.page_range_edit.setText("1-2")
        _pump()
        QTest.keyClick(wb.quick_bar.page_range_edit, Qt.Key.Key_Backspace)
        QTest.keyClick(
            wb.quick_bar.page_range_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier
        )
        _pump()
        assert len(wb.get_items()) == 3
        assert [it.item_id for it in wb.get_items()] == [ids[0], ids[1], ids[2]]

        # Return key default actions: DONE -> open_word, READY -> preview, LOCKED -> unlock
        wb.select_item(ids[0])
        wb.queue_view.setFocus()
        _pump()
        QTest.keyClick(wb.queue_view, Qt.Key.Key_Return)
        assert opened_outputs[-1] == str(out_docx)

        wb.set_right_tab("config")
        wb.select_item(ids[1])
        wb.queue_view.setFocus()
        QTest.keyClick(wb.queue_view, Qt.Key.Key_Return)
        assert wb.current_right_tab() == "preview"

        # Wrong password clears stale password on QueueItemState; Return triggers unlock dialog
        wb.submit_password(ids[2], "wrong-pw")
        assert wb.get_item(ids[2]).password == "wrong-pw"
        wb.update_item_preflight(
            ids[2],
            FilePreflight(
                file_path=str(p3),
                doc_kind=DocKind.ENCRYPTED,
                is_encrypted=True,
                needs_password=True,
                password_accepted=False,
                error_code=ErrorCode.ERR_WRONG_PASSWORD,
            ),
        )
        assert wb.get_item(ids[2]).password == ""
        wb.select_item(ids[2])
        wb.queue_view.setFocus()
        QTest.keyClick(wb.queue_view, Qt.Key.Key_Return)
        assert unlock_dialogs == [(ids[2], str(p3))]

        # Delete key removes selected item and emits items_removed([ids[2]])
        QTest.keyClick(wb.queue_view, Qt.Key.Key_Delete)
        _pump()
        assert wb.get_item(ids[2]) is None
        assert removed_batches[-1] == [ids[2]]

        # Dynamic Clear-Failed button appears when item fails, and removes all abnormal items
        wb.update_item_done(
            ids[1],
            ConvertReport(
                task_id=ids[1],
                source_path=str(p2),
                status=QueueItemStatus.FAILED,
                error_code=ErrorCode.ERR_INVALID_PDF,
                error_message="损坏样本",
            ),
        )
        _pump()
        assert wb.clear_failed_button.isVisible() is True
        wb.clear_failed_button.click()
        _pump()
        assert wb.get_item(ids[1]) is None
        assert removed_batches[-1] == [ids[1]]
        assert wb.clear_failed_button.isVisible() is False
    finally:
        wb.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 8. After-Convert Action Sync, Copy Report Summary, Apply Preset & Smooth Preview
# ---------------------------------------------------------------------------


def test_after_convert_sync_report_copy_apply_preset_and_preview_ux(
    qapp: QApplication, tmp_path: Path
) -> None:
    pdf = _create_pdf(tmp_path / "ux_preview.pdf", num_pages=6)
    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()
    wb.activateWindow()
    _pump()

    try:
        # 1. ConfigPanel QSS integer px check & after_convert_action bidirectional sync
        for card in wb.config_panel._mode_cards.values():
            assert "11.5px" not in card._sub_lbl.styleSheet()
            assert "12px" in card._sub_lbl.styleSheet()
            assert card._sub_lbl.isHidden() is True
            assert card._badge is None

        after_events: list[str] = []
        wb.after_convert_action_changed.connect(after_events.append)
        assert wb.after_convert_action() == "none"

        combo = wb.config_panel.after_convert_combo
        idx_single = combo.findData("open_word_single")
        assert idx_single >= 0
        combo.setCurrentIndex(idx_single)
        assert after_events == ["open_word_single"]
        assert wb.after_convert_action() == "open_word_single"

        # Programmatic sync from SettingsPage/MainWindow does not re-emit loop
        wb.set_after_convert_action("open_dir")
        assert wb.after_convert_action() == "open_dir"
        assert combo.currentData() == "open_dir"
        assert after_events == ["open_word_single"]

        # 2. Preflight state: Copy report summary + One-click apply recommended preset
        ids = wb.add_files([str(pdf)])
        wb.update_item_preflight(
            ids[0],
            FilePreflight(
                file_path=str(pdf),
                file_name="ux_preview.pdf",
                page_count=6,
                doc_kind=DocKind.SCANNED,
                scanned_pages=6,
                recommended_preset=PresetId.SCAN,
                warnings=["第 2 页为低对比度扫描页"],
            ),
        )
        wb.select_item(ids[0])
        wb.set_right_tab("preview")
        wb.preview_panel.set_subtab("report")
        _pump()

        toasts: list[tuple[str, str]] = []
        wb.toast_requested.connect(lambda m, t: toasts.append((m, t)))

        assert wb.preview_panel.copy_report_button.isVisible() is True
        assert wb.preview_panel.apply_preset_button.isVisible() is True

        # Copy preflight report summary
        wb.preview_panel.copy_report_button.click()
        pf_clip = QApplication.clipboard().text()
        assert "ux_preview.pdf" in pf_clip
        assert "扫描件 OCR" in pf_clip
        assert "第 2 页为低对比度扫描页" in pf_clip
        assert any("已复制质量体检摘要" in m for m, _ in toasts)

        # Click "一键套用推荐预设" -> switches ConfigPanel to PresetId.SCAN!
        assert wb.get_global_options().preset == PresetId.GENERAL
        wb.preview_panel.apply_preset_button.click()
        _pump()
        assert wb.get_global_options().preset == PresetId.SCAN
        assert wb.get_global_options().ocr_mode == OCRMode.FORCE

        # Failed state report copy
        wb.update_item_done(
            ids[0],
            ConvertReport(
                task_id=ids[0],
                source_path=str(pdf),
                status=QueueItemStatus.FAILED,
                error_code=ErrorCode.ERR_WORKER_CRASH,
                error_message="模拟子进程异常中断",
                elapsed_sec=0.5,
            ),
        )
        _pump()
        assert wb.preview_panel.apply_preset_button.isVisible() is False
        wb.preview_panel.copy_report_button.click()
        fail_clip = QApplication.clipboard().text()
        assert "转换失败" in fail_clip and "模拟子进程异常中断" in fail_clip

        # Completed state report copy
        wb.update_item_done(
            ids[0],
            ConvertReport(
                task_id=ids[0],
                source_path=str(pdf),
                output_path=str(tmp_path / "ux_preview.docx"),
                status=QueueItemStatus.DONE,
                total_pages=6,
                converted_pages=6,
                tables_detected=4,
                tables_merged=1,
                ocr_pages=6,
                elapsed_sec=3.2,
                warnings=["第 5 页倾斜已自动校正"],
            ),
        )
        _pump()
        wb.preview_panel.copy_report_button.click()
        done_clip = QApplication.clipboard().text()
        assert "转换完成" in done_clip
        assert "表格 4 个" in done_clip
        assert "第 5 页倾斜已自动校正" in done_clip

        # 3. Preview canvas: rapid page flip cancels previous CANVAS request & prefetches page+1
        wb.preview_panel.set_subtab("pages")
        _pump()

        cancelled_reqs: list[str] = []
        requested_calls: list[tuple[int, PreviewKind, Any]] = []
        orig_cancel = svc.cancel_request
        orig_request = svc.request_page

        def _spy_cancel(req_id: str) -> bool:
            cancelled_reqs.append(req_id)
            return orig_cancel(req_id)

        def _spy_request(
            file_path: str | Path,
            page_index: int = 0,
            *,
            kind: PreviewKind = PreviewKind.QUEUE_THUMB,
            max_edge: Any = None,
            password: str = "",
            priority: Any = None,
        ) -> str:
            requested_calls.append((int(page_index), kind, priority))
            return orig_request(
                file_path,
                page_index,
                kind=kind,
                max_edge=max_edge,
                password=password,
                priority=priority,
            )

        svc.cancel_request = _spy_cancel  # type: ignore[method-assign]
        svc.request_page = _spy_request  # type: ignore[method-assign]
        try:
            svc.clear_cache()
            wb.preview_panel.jump_to_page(2)
            first_req_id = wb.preview_panel._active_canvas_req_id
            assert first_req_id != ""
            # Rapidly flip to page 4 before page 2 finishes
            wb.preview_panel.jump_to_page(4)
            assert first_req_id in cancelled_reqs

            # Wait for page 4 (index 3) to render -> verifies low-priority prefetch of page 5 (index 4)!
            deadline = time.monotonic() + 4.0
            while time.monotonic() < deadline:
                _pump(25)
                if any(
                    p_idx == 4 and k == PreviewKind.CANVAS and prio == 25
                    for p_idx, k, prio in requested_calls
                ):
                    break
            assert any(
                p_idx == 4 and k == PreviewKind.CANVAS and prio == 25
                for p_idx, k, prio in requested_calls
            )
        finally:
            svc.cancel_request = orig_cancel  # type: ignore[method-assign]
            svc.request_page = orig_request  # type: ignore[method-assign]

        # 4. 50ms resizeEvent debounce coalescing check
        img = svc.render_page_sync(pdf, 0, kind=PreviewKind.CANVAS)
        wb.preview_panel.jump_to_page(1)
        wb.preview_panel.inject_rendered_pages(canvas_page_index=0, canvas_image=img)
        wb.preview_panel._set_fit_width()

        scale_calls = 0
        orig_apply_pm = wb.preview_panel._apply_canvas_pixmap

        def _counted_apply() -> None:
            nonlocal scale_calls
            scale_calls += 1
            orig_apply_pm()

        wb.preview_panel._apply_canvas_pixmap = _counted_apply  # type: ignore[method-assign]
        try:
            for w_step in (460, 480, 500, 520, 540):
                wb.preview_panel.resize(w_step, 680)
            # Immediately after burst, timer is active and 0 synchronous re-scales ran!
            assert wb.preview_panel.resize_debounce_timer.interval() == 50
            assert wb.preview_panel.resize_debounce_timer.isActive() is True
            assert scale_calls == 0
            # Wait > 50ms for single coalesced rescale
            time.sleep(0.08)
            _pump(40)
            assert scale_calls == 1
        finally:
            wb.preview_panel._apply_canvas_pixmap = orig_apply_pm  # type: ignore[method-assign]

        # 5. Keyboard navigation, Ctrl++/Ctrl+-/Ctrl+0, Ctrl+Wheel zoom, and page-input focus guard
        wb.preview_panel.jump_to_page(2)
        wb.preview_panel.setFocus()
        _pump()

        QTest.keyClick(wb.preview_panel, Qt.Key.Key_Right)
        assert wb.preview_panel.active_page == 3
        QTest.keyClick(wb.preview_panel, Qt.Key.Key_PageDown)
        assert wb.preview_panel.active_page == 4
        QTest.keyClick(wb.preview_panel, Qt.Key.Key_Left)
        assert wb.preview_panel.active_page == 3
        QTest.keyClick(wb.preview_panel, Qt.Key.Key_PageUp)
        assert wb.preview_panel.active_page == 2

        # Focus guard on PreviewPageInput: Left/Right moves cursor, NEVER flips pages!
        wb.preview_panel._page_num_edit.setFocus()
        _pump()
        QTest.keyClick(wb.preview_panel._page_num_edit, Qt.Key.Key_Right)
        QTest.keyClick(wb.preview_panel._page_num_edit, Qt.Key.Key_Left)
        assert wb.preview_panel.active_page == 2

        # Return focus to canvas scroll & test Ctrl++/Ctrl+-/Ctrl+0 + Ctrl+Wheel
        wb.preview_panel._canvas_scroll.setFocus()
        _pump()
        QTest.keyClick(wb.preview_panel._canvas_scroll, Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier)
        assert wb.preview_panel.is_fit_width is False
        assert wb.preview_panel.zoom_factor == pytest.approx(1.2)

        QTest.keyClick(wb.preview_panel._canvas_scroll, Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
        assert wb.preview_panel.zoom_factor == pytest.approx(1.0)

        wheel_up = QWheelEvent(
            QPointF(100, 100),
            QPointF(100, 100),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.ControlModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QCoreApplication.sendEvent(wb.preview_panel._canvas_scroll.viewport(), wheel_up)
        assert wb.preview_panel.zoom_factor == pytest.approx(1.1)

        QTest.keyClick(wb.preview_panel._canvas_scroll, Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
        assert wb.preview_panel.is_fit_width is True
    finally:
        wb.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 9. V1.2 Book Body-Only Toggle, Preflight Recommendation & Skipped Summary
# ---------------------------------------------------------------------------


def test_v12_body_only_toggle_book_recommendation_and_skipped_summary(
    qapp: QApplication, tmp_path: Path
) -> None:
    from inkflow_pdf.core.config import ConfigManager
    from inkflow_pdf.core.history import HistoryStore

    pdf = _create_pdf(tmp_path / "scanned_book_sample.pdf", num_pages=6)
    cfg_mgr = ConfigManager(tmp_path / "v12_ui_cfg.json")
    hist_store = HistoryStore(tmp_path / "v12_ui_hist.db")
    theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    theme_mgr.apply_to_app(qapp)

    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, config_manager=cfg_mgr, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()
    _pump()

    try:
        cfg_panel = wb.config_panel
        prev_panel = wb.preview_panel

        # 1. Defaults: body_only=False, body_only_keep_toc=False, child row hidden & disabled
        init_opts = wb.get_global_options()
        assert bool(getattr(init_opts, "body_only", False)) is False
        assert bool(getattr(init_opts, "body_only_keep_toc", False)) is False
        assert cfg_panel.body_only_checkbox.isChecked() is False
        assert cfg_panel.body_only_sub_row.isVisible() is False
        assert cfg_panel.body_only_keep_toc_checkbox.isEnabled() is False
        assert cfg_panel.body_only_checkbox.text() == "专注正文"
        assert cfg_panel.body_only_keep_toc_checkbox.text() == "保留目录页"

        # 2. Bidirectional set_options / get_options & linked sub-switch visibility
        emitted_opts: list[ConvertOptions] = []
        wb.options_changed.connect(emitted_opts.append)

        cfg_panel.body_only_checkbox.click()
        _pump()
        assert cfg_panel.body_only_sub_row.isVisible() is True
        assert cfg_panel.body_only_keep_toc_checkbox.isEnabled() is True
        assert bool(getattr(wb.get_global_options(), "body_only", False)) is True
        assert bool(getattr(wb.get_global_options(), "body_only_keep_toc", False)) is False
        assert len(emitted_opts) == 1
        assert bool(getattr(emitted_opts[-1], "body_only", False)) is True

        # Check child checkbox width / zero horizontal clipping
        for chk in (cfg_panel.body_only_checkbox, cfg_panel.body_only_keep_toc_checkbox):
            assert chk.width() >= chk.sizeHint().width() - 2, (
                f"Checkbox {chk.text()!r} clipped: width={chk.width()} < hint={chk.sizeHint().width()}"
            )

        cfg_panel.body_only_keep_toc_checkbox.click()
        _pump()
        assert bool(getattr(wb.get_global_options(), "body_only_keep_toc", False)) is True
        assert len(emitted_opts) == 2

        # Preset switches preserve body_only & body_only_keep_toc
        cfg_panel.select_preset(PresetId.SCAN, emit=True)
        _pump()
        after_preset = wb.get_global_options()
        assert after_preset.preset == PresetId.SCAN
        assert bool(getattr(after_preset, "body_only", False)) is True
        assert bool(getattr(after_preset, "body_only_keep_toc", False)) is True

        # Reset back to False via set_global_options (no signal emission)
        count_before = len(emitted_opts)
        reset_opts = ConvertOptions()
        setattr(reset_opts, "body_only", False)
        setattr(reset_opts, "body_only_keep_toc", False)
        wb.set_global_options(reset_opts)
        _pump()
        assert len(emitted_opts) == count_before
        assert cfg_panel.body_only_checkbox.isChecked() is False
        assert cfg_panel.body_only_sub_row.isVisible() is False
        assert cfg_panel.body_only_keep_toc_checkbox.isEnabled() is False

        # 3. Preflight looks_like_book=False -> recommendation banner hidden
        ids = wb.add_files([str(pdf)])
        pf_normal = FilePreflight(
            file_path=str(pdf),
            file_name="scanned_book_sample.pdf",
            page_count=6,
            doc_kind=DocKind.SCANNED,
            scanned_pages=6,
            recommended_preset=PresetId.SCAN,
        )
        setattr(pf_normal, "looks_like_book", False)
        wb.update_item_preflight(ids[0], pf_normal)
        wb.select_item(ids[0])
        wb.set_right_tab("preview")
        prev_panel.set_subtab("report")
        _pump()
        assert prev_panel.book_recommend_banner.isVisible() is False

        # 4. Preflight looks_like_book=True & body_only=False -> gentle recommendation visible
        pf_book = FilePreflight(
            file_path=str(pdf),
            file_name="scanned_book_sample.pdf",
            page_count=120,
            doc_kind=DocKind.SCANNED,
            scanned_pages=120,
            recommended_preset=PresetId.SCAN,
        )
        setattr(pf_book, "looks_like_book", True)
        wb.update_item_preflight(ids[0], pf_book)
        _pump()
        assert prev_panel.book_recommend_banner.isVisible() is True
        assert prev_panel.enable_body_only_button.isVisible() is True
        assert prev_panel._book_rec_lbl.text() == "检测到书籍版式"
        assert prev_panel.enable_body_only_button.text() == "开启专注正文"

        # Click "一键开启专注正文" -> enables ConfigPanel, persists to ConfigManager, hides banner
        toasts: list[tuple[str, str]] = []
        wb.toast_requested.connect(lambda m, t: toasts.append((m, t)))
        count_before = len(emitted_opts)
        prev_panel.enable_body_only_button.click()
        _pump()
        assert cfg_panel.body_only_checkbox.isChecked() is True
        assert cfg_panel.body_only_sub_row.isVisibleTo(cfg_panel) is True
        assert cfg_panel.body_only_keep_toc_checkbox.isEnabled() is True
        assert bool(getattr(wb.get_global_options(), "body_only", False)) is True
        assert len(emitted_opts) == count_before + 1
        assert prev_panel.book_recommend_banner.isVisible() is False
        assert any("专注正文" in m for m, _ in toasts)

        # Persisted in ConfigManager if AppConfig supports body_only
        reloaded = cfg_mgr.load()
        if hasattr(reloaded, "body_only"):
            assert reloaded.body_only is True

        # Enable keep_toc and start conversion -> QueueTaskSpec carries both flags!
        cfg_panel.body_only_keep_toc_checkbox.click()
        _pump()
        batches: list[list[QueueTaskSpec]] = []
        wb.start_requested.connect(batches.append)
        wb.request_start_conversion()
        _pump()
        assert len(batches) == 1
        spec_opts = batches[0][0].options
        assert spec_opts is not None
        assert bool(getattr(spec_opts, "body_only", False)) is True
        assert bool(getattr(spec_opts, "body_only_keep_toc", False)) is True

        # 5. Completed quality report with skipped_non_body_pages == 0 vs > 0
        rep_zero = ConvertReport(
            task_id=ids[0],
            source_path=str(pdf),
            output_path=str(tmp_path / "scanned_book_sample.docx"),
            status=QueueItemStatus.DONE,
            total_pages=120,
            converted_pages=120,
            ocr_pages=120,
            elapsed_sec=12.5,
        )
        setattr(rep_zero, "skipped_non_body_pages", 0)
        wb.update_item_done(ids[0], rep_zero)
        _pump()
        assert prev_panel.skipped_non_body_tile.isVisible() is False
        assert "已过滤非正文页" not in prev_panel.build_report_summary_text()

        rep_skipped = ConvertReport(
            task_id=ids[0],
            source_path=str(pdf),
            output_path=str(tmp_path / "scanned_book_sample.docx"),
            status=QueueItemStatus.DONE,
            total_pages=120,
            converted_pages=106,
            ocr_pages=106,
            elapsed_sec=11.2,
        )
        setattr(rep_skipped, "skipped_non_body_pages", 14)
        wb.update_item_done(ids[0], rep_skipped)
        _pump()
        assert prev_panel.skipped_non_body_tile.isVisible() is True
        assert "14 页" in prev_panel.skipped_non_body_tile._val_lbl.text()
        assert "已过滤非正文页：14 页" in prev_panel._rep_meta_lbl.text()
        tile_qss = prev_panel.skipped_non_body_tile.styleSheet()
        assert "QFrame#ReportSkippedNonBodyTile" in tile_qss
        assert LIGHT_TOKENS.bg_elevated in tile_qss
        assert LIGHT_TOKENS.border in tile_qss

        prev_panel.copy_report_button.click()
        clip_txt = QApplication.clipboard().text()
        assert "已过滤非正文页：14 页" in clip_txt
    finally:
        wb.close()
        svc.shutdown()

    # 6. Dual-theme 1200x760 & 960x640 zero-clipping audit with new V1.2 controls visible
    shell_svc = PreviewService()
    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        preview_service=shell_svc,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    try:
        win.show()
        wpage = win.workbench_page
        pf_book2 = FilePreflight(
            file_path=str(pdf),
            file_name="scanned_book_sample.pdf",
            page_count=120,
            doc_kind=DocKind.SCANNED,
            scanned_pages=120,
            recommended_preset=PresetId.SCAN,
        )
        setattr(pf_book2, "looks_like_book", True)
        book_item = QueueItemState(
            item_id="v12-book-1",
            file_path=str(pdf),
            file_name="scanned_book_sample.pdf",
            file_size=1_234_567,
            page_count=120,
            status=QueueItemStatus.READY,
            preflight=pf_book2,
        )
        wpage.queue_model.add_items([book_item])
        wpage._sync_view_state()
        wpage.select_item("v12-book-1")

        for theme_mode in (ThemeMode.LIGHT, ThemeMode.DARK):
            theme_mgr.set_theme(theme_mode, force_emit=True)
            for width, height in ((1200, 760), (960, 640)):
                win.resize(width, height)
                # Config tab with body_only=True (both main + child checkboxes visible)
                wpage.config_panel.set_body_only(True, keep_toc=True, emit=False)
                wpage.set_right_tab("config")
                _pump(35)
                tag = f"v12_{theme_mode.value}_{width}x{height}_config"
                assert audit_layout_clipping(win, scene_label=tag) == []
                _assert_no_clipped_controls(wpage, tag)
                _assert_quickbar_zero_overlap(wpage, tag)
                for chk in (
                    wpage.config_panel.body_only_checkbox,
                    wpage.config_panel.body_only_keep_toc_checkbox,
                ):
                    assert chk.width() >= chk.sizeHint().width() - 2, (
                        f"[{tag}] Checkbox clipped: {chk.text()!r} w={chk.width()} < hint={chk.sizeHint().width()}"
                    )

                # Preview report tab with looks_like_book recommendation banner visible
                wpage.config_panel.set_body_only(False, emit=True)
                wpage.set_right_tab("preview")
                wpage.preview_panel.set_subtab("report")
                _pump(35)
                tag_rec = f"v12_{theme_mode.value}_{width}x{height}_book_rec"
                assert wpage.preview_panel.book_recommend_banner.isVisible() is True
                assert audit_layout_clipping(win, scene_label=tag_rec) == []
                _assert_no_clipped_controls(wpage, tag_rec)
                _assert_quickbar_zero_overlap(wpage, tag_rec)
    finally:
        win.close()
        win.cleanup()


# ---------------------------------------------------------------------------
# 10. V1.3 Minimalist UI Copy Audit, Zero WA_NativeWindow & OCR Hub Passthrough
# ---------------------------------------------------------------------------


def _collect_visible_ui_strings(root: QWidget) -> list[str]:
    """Collect text, placeholderText, and combo item texts across child widgets."""
    from PySide6.QtWidgets import QAbstractButton, QLabel

    texts: list[str] = []
    for w in [root, *root.findChildren(QWidget)]:
        if isinstance(w, (QLabel, QAbstractButton)):
            txt = w.text()
            if txt:
                texts.append(txt)
        elif isinstance(w, QLineEdit):
            for s in (w.text(), w.placeholderText()):
                if s:
                    texts.append(s)
        elif isinstance(w, QComboBox):
            for i in range(w.count()):
                it_txt = w.itemText(i)
                if it_txt:
                    texts.append(it_txt)
        tip = w.toolTip()
        if tip:
            texts.append(tip)
    return texts


def test_v13_minimal_copy_compliance_and_ocr_hub_options_passthrough(
    qapp: QApplication, tmp_path: Path
) -> None:
    import inkflow_pdf.core.models as models_mod
    from inkflow_pdf.ui.pages.workbench_page import _PasswordPromptDialog

    pdf = _create_pdf(tmp_path / "v13_sample.pdf", num_pages=5)
    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()
    _pump()

    banned_tokens = (
        "WinRT",
        "OHP-v1",
        "PP-OCR",
        "ONNX",
        "不离本机",
        "绝不落盘",
        "驻留内存",
        "安全停止",
        "一键开启",
        "默认推荐",
    )

    try:
        # 1. DropZone minimal copy & zero feature propaganda pills
        dz = wb.drop_zone
        assert dz._title_label.text() == "拖入 PDF 或文件夹"
        assert dz.select_files_button.text() == "选择文件"
        assert dz.select_folder_button.text() == "选择文件夹"
        assert not hasattr(dz, "_subtitle_label")
        assert dz.findChildren(QWidget, "DropFeaturePill") == []

        # 2. ConfigPanel minimal labels, CTA states, and hidden mode subtitles/badges
        cp = wb.config_panel
        assert cp._mode_cards[ConvertMode.FLOWING]._title_lbl.text() == "流式文档"
        assert cp._mode_cards[ConvertMode.EXACT]._title_lbl.text() == "精准版面"
        for card in cp._mode_cards.values():
            assert card._sub_lbl.isHidden() is True
            assert card._badge is None
        assert not hasattr(cp, "_preset_desc_lbl")
        assert cp.body_only_checkbox.text() == "专注正文"
        assert cp.body_only_keep_toc_checkbox.text() == "保留目录页"
        assert [cp._ocr_combo.itemText(i) for i in range(cp._ocr_combo.count())] == [
            "自动",
            "强制",
            "关闭",
        ]
        assert [
            cp._chk_keep_images.text(),
            cp._chk_remove_watermarks.text(),
            cp._chk_enhance_tables.text(),
            cp._chk_merge_tables.text(),
            cp._chk_multi_column.text(),
        ] == ["保留图片", "去除水印", "表格增强", "跨页表合并", "多栏顺序"]
        assert cp.cta_button.text() == "开始转换"

        # 3. PreviewPanel empty states, OCR tile without engine name, and Force OCR button
        pp = wb.preview_panel
        assert pp._empty_preview._title_label.text() == "选择文件预览"
        assert pp._empty_preview._subtitle_label.isHidden() is True
        assert pp._locked_preview._title_label.text() == "输入密码解锁"
        assert pp._locked_preview._subtitle_label.isHidden() is True
        assert pp._empty_report._title_label.text() == "暂无报告"
        assert pp._empty_report._subtitle_label.isHidden() is True
        assert pp._tile_ocr._name_lbl.text() == "OCR 页数"
        assert pp._btn_force_ocr.text() == "强制 OCR 重转"

        # 4. QuickBar & fallback PasswordPromptDialog minimal placeholders
        qb = wb.quick_bar
        assert qb.page_range_edit.placeholderText() == "如 1-5, 8"
        assert qb.password_edit.placeholderText() == "输入打开密码"

        dlg = _PasswordPromptDialog("secret.pdf", has_other_locked=True, parent=wb)
        try:
            assert dlg._edit.placeholderText() == "输入打开密码"
            assert dlg._chk_batch.text() == "应用到同批加密文件"
            for s in _collect_visible_ui_strings(dlg):
                for banned in banned_tokens:
                    assert banned.lower() not in s.lower(), f"Banned {banned!r} found in dialog: {s!r}"
        finally:
            dlg.close()

        # 5. OCR Hub fields lossless passthrough across set_options / options() / presets / modes / specs
        ocr_provider_cls = getattr(models_mod, "OCRProvider", None)
        hub_provider_val = ocr_provider_cls.OCR_HUB if ocr_provider_cls is not None else "ocr_hub"

        hub_opts = ConvertOptions()
        setattr(hub_opts, "ocr_provider", hub_provider_val)
        setattr(hub_opts, "ocr_hub_url", "10.0.0.88:18620")
        setattr(hub_opts, "ocr_hub_key", "sk-hub-secret-99")
        setattr(hub_opts, "ocr_hub_model", "fast")

        wb.set_global_options(hub_opts)
        for pid in (PresetId.GENERAL, PresetId.ACADEMIC, PresetId.TABLE, PresetId.SCAN):
            cp.select_preset(pid, emit=True)
            for got in (cp.options(), cp.get_options(), wb.get_global_options()):
                assert getattr(got, "ocr_provider", None) == hub_provider_val
                assert getattr(got, "ocr_hub_url", None) == "10.0.0.88:18620"
                assert getattr(got, "ocr_hub_key", None) == "sk-hub-secret-99"
                assert getattr(got, "ocr_hub_model", None) == "fast"

        cp._on_mode_selected(ConvertMode.EXACT)
        cp.set_body_only(True, keep_toc=True, emit=True)
        got_after_mode = cp.options()
        assert got_after_mode.mode == ConvertMode.EXACT
        assert getattr(got_after_mode, "ocr_provider", None) == hub_provider_val
        assert getattr(got_after_mode, "ocr_hub_url", None) == "10.0.0.88:18620"
        assert getattr(got_after_mode, "ocr_hub_key", None) == "sk-hub-secret-99"
        assert getattr(got_after_mode, "ocr_hub_model", None) == "fast"

        # Verify task specs emitted on start_requested & retry_ocr_requested preserve ocr_hub_*
        ids = wb.add_files([str(pdf)])
        wb.update_item_preflight(
            ids[0],
            FilePreflight(
                file_path=str(pdf),
                page_count=5,
                doc_kind=DocKind.SCANNED,
                scanned_pages=5,
                recommended_preset=PresetId.SCAN,
            ),
        )
        _pump()
        assert cp.cta_button.text() == "开始转换 (1)"
        assert pp._tile_ocr._val_lbl.text() == "预计 5 页"
        assert "WinRT" not in pp._tile_ocr._val_lbl.text()

        started: list[list[QueueTaskSpec]] = []
        retries: list[QueueTaskSpec] = []
        wb.start_requested.connect(started.append)
        wb.retry_ocr_requested.connect(retries.append)

        cp.cta_button.click()
        assert len(started) == 1
        start_opts = started[0][0].options
        assert start_opts is not None
        assert getattr(start_opts, "ocr_provider", None) == hub_provider_val
        assert getattr(start_opts, "ocr_hub_url", None) == "10.0.0.88:18620"
        assert getattr(start_opts, "ocr_hub_key", None) == "sk-hub-secret-99"
        assert getattr(start_opts, "ocr_hub_model", None) == "fast"

        wb.update_item_done(
            ids[0],
            ConvertReport(
                task_id=ids[0],
                source_path=str(pdf),
                output_path=str(tmp_path / "v13_sample.docx"),
                status=QueueItemStatus.DONE,
                total_pages=5,
                converted_pages=5,
                ocr_pages=5,
                elapsed_sec=1.9,
            ),
        )
        _pump()
        assert pp._tile_ocr._val_lbl.text() == "5 页"
        assert "WinRT" not in pp._tile_ocr._val_lbl.text()

        wb._emit_force_ocr(ids[0])
        assert len(retries) == 1
        retry_opts = retries[0].options
        assert retry_opts is not None
        assert retry_opts.ocr_mode == OCRMode.FORCE
        assert getattr(retry_opts, "ocr_provider", None) == hub_provider_val
        assert getattr(retry_opts, "ocr_hub_url", None) == "10.0.0.88:18620"
        assert getattr(retry_opts, "ocr_hub_key", None) == "sk-hub-secret-99"
        assert getattr(retry_opts, "ocr_hub_model", None) == "fast"

        # 6. Sweep all workbench capture scenes for banned copy & WA_NativeWindow == False
        for scene_id in ("01_empty", "02_queue_preflight", "03_converting", "04_completed_report", "05_preview_select"):
            wb.apply_capture_state(scene_id)
            _pump(25)
            for s in _collect_visible_ui_strings(wb):
                for banned in banned_tokens:
                    assert banned.lower() not in s.lower(), (
                        f"[{scene_id}] Banned token {banned!r} found in workbench UI text: {s!r}"
                    )
            native_kids = [
                f"{type(w).__name__}({w.objectName()})"
                for w in wb.findChildren(QWidget)
                if w.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)
            ]
            assert native_kids == [], f"[{scene_id}] Unexpected WA_NativeWindow children: {native_kids}"
    finally:
        wb.close()
        svc.shutdown()


# ---------------------------------------------------------------------------
# 11. V1.5.0 Minimal Custom Recognition Zones, 3-Zone Canvas, Broadcast & Zero-Clipping
# ---------------------------------------------------------------------------


def test_v15_zone_canvas_drag_pills_snap_anti_overlap_and_zero_native_handles(
    qapp: QApplication, tmp_path: Path
) -> None:
    from inkflow_pdf.core.models import RecognitionZones, ZoneExtractPolicy, ZoneRect

    pdf = _create_pdf(tmp_path / "v15_zones.pdf", num_pages=6)
    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()

    try:
        toasts: list[tuple[str, str]] = []
        wb.toast_requested.connect(lambda msg, tone: toasts.append((msg, tone)))

        ids = wb.add_files([str(pdf)])
        wb.update_item_preflight(
            ids[0],
            FilePreflight(file_path=str(pdf), page_count=6, doc_kind=DocKind.NATIVE),
        )
        _pump(30)

        # ConfigPanel "crop" icon button next to HeaderFooterCombo jumps to Preview + Zone Edit Mode
        wb.config_panel.advanced_section.set_expanded(True, emit=True)
        wb.config_panel.open_zones_button.click()
        _pump(35)

        pp = wb.preview_panel
        assert wb.current_right_tab() == "preview"
        assert pp.current_subtab == "pages"
        assert pp.is_zone_edit_mode() is True
        assert pp.zone_bar.isVisible() is True
        assert pp.zone_bar.height() == 28

        canvas = pp.zone_canvas
        # Zero child widgets / zero WA_NativeWindow on pure QPainter PdfZoneCanvas
        assert canvas.findChildren(QWidget) == []
        assert not canvas.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)

        # Ensure deterministic page image & initial body-only zone for interactive geometry testing
        canvas_img = svc.render_page_sync(pdf, 0, kind=PreviewKind.CANVAS)
        pp.inject_rendered_pages(canvas_page_index=0, canvas_image=canvas_img)
        init_zones = RecognitionZones(
            enabled=True,
            body=ZoneRect(0.08, 0.14, 0.92, 0.86),
        )
        canvas.set_zones(init_zones)
        _pump(25)

        # Click "+ 页眉" pure-QPainter pill
        hdr_pill = canvas.add_header_pill_rect()
        assert not hdr_pill.isNull()
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, hdr_pill.center().toPoint())
        _pump(20)
        item = wb.get_item(ids[0])
        assert item is not None and item.zones is not None
        assert item.zones.header_policy == ZoneExtractPolicy.SEPARATE
        assert item.zones.header is not None

        # Click "+ 页脚" pure-QPainter pill
        ftr_pill = canvas.add_footer_pill_rect()
        assert not ftr_pill.isNull()
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, ftr_pill.center().toPoint())
        _pump(20)
        assert item.zones.footer_policy == ZoneExtractPolicy.SEPARATE
        assert item.zones.footer is not None

        # Drag body top handle upward past header.y1 -> anti-overlap must enforce >= 0.004 gap
        top_handle = canvas.handle_rects("body")["t"].center().toPoint()
        above_hdr = QPoint(top_handle.x(), 2)
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, top_handle)
        QTest.mouseMove(canvas, above_hdr)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, above_hdr)
        _pump(20)
        assert item.zones.body.y0 >= item.zones.header.y1 + 0.004 - 1e-4

        # Drag body bottom handle downward past footer.y0 -> anti-overlap must enforce >= 0.004 gap
        bot_handle = canvas.handle_rects("body")["b"].center().toPoint()
        below_ftr = QPoint(bot_handle.x(), canvas.height() - 2)
        QTest.mousePress(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bot_handle)
        QTest.mouseMove(canvas, below_ftr)
        QTest.mouseRelease(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, below_ftr)
        _pump(20)
        assert item.zones.body.y1 <= item.zones.footer.y0 - 0.004 + 1e-4

        # Click "页眉 ×" micro-close rect on canvas
        assert not canvas.grab().isNull()
        close_hdr = canvas.close_tag_rect("header")
        assert not close_hdr.isNull()
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, close_hdr.center().toPoint())
        _pump(20)
        assert item.zones.header_policy == ZoneExtractPolicy.IGNORE
        assert item.zones.header is None

        # Select body & keyboard nudge (Shift+Right) & Esc exits edit mode
        body_center = canvas.zone_rect_px("body").center().toPoint()
        QTest.mouseClick(canvas, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, body_center)
        _pump(15)
        old_x0 = item.zones.body.x0
        canvas.setFocus()
        QTest.keyClick(canvas, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
        _pump(15)
        assert item.zones.body.x0 != old_x0 or item.zones.body.x1 == 1.0

        # Reset button clears zones & emits "已重置" toast
        pp._btn_zone_reset.click()
        _pump(20)
        assert item.zones is None
        assert any(msg == "已重置" for msg, _ in toasts)

        # Esc exits zone edit mode cleanly
        QTest.keyClick(canvas, Qt.Key.Key_Escape)
        _pump(15)
        assert pp.is_zone_edit_mode() is False
        assert pp.zone_bar.isVisible() is False
    finally:
        wb.close()
        svc.shutdown()


def test_v15_apply_zones_to_all_broadcast_isolation_and_queue_card(
    qapp: QApplication, tmp_path: Path
) -> None:
    from inkflow_pdf.core.models import RecognitionZones, ZoneExtractPolicy, ZoneRect

    pdf_a = _create_pdf(tmp_path / "broadcast_a.pdf", num_pages=4)
    pdf_b = _create_pdf(tmp_path / "broadcast_b.pdf", num_pages=5)
    svc = PreviewService()
    wb = WorkbenchPage(preview_service=svc, theme=LIGHT_TOKENS)
    wb.resize(1144, 760)
    wb.show()

    try:
        toasts: list[tuple[str, str]] = []
        wb.toast_requested.connect(lambda msg, tone: toasts.append((msg, tone)))

        ids = wb.add_files([str(pdf_a), str(pdf_b)])
        wb.update_item_preflight(
            ids[0], FilePreflight(file_path=str(pdf_a), page_count=4, doc_kind=DocKind.NATIVE)
        )
        wb.update_item_preflight(
            ids[1], FilePreflight(file_path=str(pdf_b), page_count=5, doc_kind=DocKind.SCANNED)
        )
        _pump(30)

        wb._open_zones_for_item(ids[0])
        _pump(25)
        pp = wb.preview_panel
        assert pp._btn_zone_apply_all.isVisible() is True

        custom = RecognitionZones(
            enabled=True,
            body=ZoneRect(0.08, 0.12, 0.92, 0.88),
            header_policy=ZoneExtractPolicy.SEPARATE,
            header=ZoneRect(0.08, 0.03, 0.92, 0.09),
        )
        pp.zone_canvas.set_zones(custom)
        pp._btn_zone_apply_all.click()
        _pump(25)

        it0 = wb.get_item(ids[0])
        it1 = wb.get_item(ids[1])
        assert it0 is not None and it1 is not None
        assert it0.zones is not None and it1.zones is not None
        assert it0.zones == custom and it1.zones == custom
        assert it0.zones is not it1.zones
        # Mutating one does not mutate the other (deep copy isolation)
        it0.zones.body = ZoneRect(0.15, 0.15, 0.85, 0.85)
        assert it1.zones.body == custom.body
        assert any(msg == "已应用到 2 个文件" for msg, _ in toasts)

        # Context menu includes "识别区域"
        menu = wb.queue_view.build_context_menu(it1)
        act_keys = [a.data() for a in menu.actions() if a.data()]
        assert "edit_zones" in act_keys
        menu.close()

        # Queue view paints card row 2 with "· 区域" in Light & Dark without error
        assert not wb.queue_view.grab().isNull()
        wb.apply_theme(DARK_TOKENS)
        _pump(20)
        assert not wb.queue_view.grab().isNull()
    finally:
        wb.close()
        svc.shutdown()


def test_v15_zone_edit_dual_theme_zero_clipping_1200x760_and_960x640(
    qapp: QApplication, tmp_path: Path
) -> None:
    from inkflow_pdf.core.config import ConfigManager
    from inkflow_pdf.core.history import HistoryStore
    from inkflow_pdf.core.models import RecognitionZones, ZoneRect

    pdf1 = _create_pdf(tmp_path / "clip_1.pdf", num_pages=6)
    pdf2 = _create_pdf(tmp_path / "clip_2.pdf", num_pages=4)
    cfg_mgr = ConfigManager(tmp_path / "cfg_v15.json")
    hist_store = HistoryStore(tmp_path / "hist_v15.db")
    theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    theme_mgr.apply_to_app(qapp)
    svc = PreviewService()
    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        preview_service=svc,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    try:
        win.show()
        wb = win.workbench_page
        ids = wb.add_files([str(pdf1), str(pdf2)])
        wb.update_item_preflight(
            ids[0], FilePreflight(file_path=str(pdf1), page_count=6, doc_kind=DocKind.NATIVE)
        )
        wb.update_item_preflight(
            ids[1], FilePreflight(file_path=str(pdf2), page_count=4, doc_kind=DocKind.NATIVE)
        )
        wb._open_zones_for_item(ids[0])
        wb.preview_panel.zone_canvas.set_zones(
            RecognitionZones(enabled=True, body=ZoneRect(0.08, 0.12, 0.92, 0.88))
        )
        _pump(30)

        for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
            theme_mgr.set_theme(mode, force_emit=True)
            for width, height in ((1200, 760), (960, 640)):
                win.resize(width, height)
                _pump(35)
                tag = f"v15_zone_edit_{mode.value}_{width}x{height}"
                assert wb.preview_panel.zone_bar.isVisible() is True
                assert wb.preview_panel._btn_zone_apply_all.isVisible() is True
                assert audit_layout_clipping(win, scene_label=tag) == []
                _assert_no_clipped_controls(wb, tag)
                _assert_quickbar_zero_overlap(wb, tag)
                native_kids = [
                    f"{type(w).__name__}({w.objectName()})"
                    for w in win.findChildren(QWidget)
                    if w.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)
                ]
                assert native_kids == [], f"[{tag}] Unexpected WA_NativeWindow: {native_kids}"
    finally:
        win.close()
        win.cleanup()


def test_v201_quickbar_all_pages_click_and_exit_preview_flows(
    qapp: QApplication, tmp_path: Path
) -> None:
    import pymupdf
    from PIL import Image, ImageDraw
    from inkflow_pdf.core.config import ConfigManager
    from inkflow_pdf.core.history import HistoryStore
    from inkflow_pdf.engine.preprocessor import suggest_recognition_zones

    # 1) Verify scanned PDF with a tiny corner stamp does NOT collapse suggested body zone
    scan_pdf = tmp_path / "scan_with_stamp.pdf"
    doc = pymupdf.open()
    for pno in range(6):
        pg = doc.new_page(width=595, height=842)
        img = Image.new("L", (595, 842), 250)
        dr = ImageDraw.Draw(img)
        for row_y in range(110, 720, 26):
            dr.rectangle([70, row_y, 520, row_y + 10], fill=30)
        import io

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        pg.insert_image(pg.rect, stream=buf.getvalue())
        pg.insert_text((552, 825), f"Z-{pno + 1}", fontsize=7)
    doc.save(str(scan_pdf))
    doc.close()

    suggested = suggest_recognition_zones(scan_pdf)
    assert (suggested.body.x1 - suggested.body.x0) > 0.55
    assert (suggested.body.y1 - suggested.body.y0) > 0.55
    assert suggested.body.x0 < 0.25 and suggested.body.y0 < 0.25

    # 2) Verify QuickBar "全部 N 页" clickable pill & all 4 "退出预览" exit paths
    pdf2 = _create_pdf(tmp_path / "second_doc.pdf", num_pages=4)
    cfg_mgr = ConfigManager(tmp_path / "cfg_v201.json")
    hist_store = HistoryStore(tmp_path / "hist_v201.db")
    theme_mgr = ThemeManager(mode=ThemeMode.DARK, app=qapp)
    theme_mgr.apply_to_app(qapp)
    svc = PreviewService()
    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        preview_service=svc,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    try:
        win.show()
        win.resize(1200, 760)
        wb = win.workbench_page
        qb = wb.quick_bar
        pp = wb.preview_panel

        ids = wb.add_files([str(scan_pdf), str(pdf2)])
        wb.update_item_preflight(
            ids[0], FilePreflight(file_path=str(scan_pdf), page_count=6, doc_kind=DocKind.SCANNED)
        )
        wb.update_item_preflight(
            ids[1], FilePreflight(file_path=str(pdf2), page_count=4, doc_kind=DocKind.NATIVE)
        )
        _pump(25)

        # Badge uses active "info" tone (not muted gray "neutral") and pointing-hand cursor
        assert qb._range_badge.text() == "全部 6 页"
        assert qb._range_badge.tone == "info"
        assert qb._range_badge.is_clickable() is True
        assert qb._range_badge.cursor().shape() == Qt.CursorShape.PointingHandCursor
        assert qb._btn_preview.text() == "选页预览"
        assert wb.current_right_tab() == "config"

        # Clicking "全部 6 页" from config opens page preview & flips button to "退出预览"
        QTest.mouseClick(qb._range_badge, Qt.MouseButton.LeftButton)
        _pump(20)
        assert wb.current_right_tab() == "preview"
        assert qb.is_preview_active() is True
        assert qb._btn_preview.text() == "退出预览"
        assert pp.exit_preview_button.isVisible() is True

        # Exit path 1: PreviewPanel top-right "退出预览" button
        QTest.mouseClick(pp.exit_preview_button, Qt.MouseButton.LeftButton)
        _pump(20)
        assert wb.current_right_tab() == "config"
        assert qb._btn_preview.text() == "选页预览"

        # Enter via QuickBar "选页预览", then Exit path 2: click QuickBar "退出预览" again
        QTest.mouseClick(qb._btn_preview, Qt.MouseButton.LeftButton)
        _pump(20)
        assert wb.current_right_tab() == "preview"
        assert qb._btn_preview.text() == "退出预览"
        QTest.mouseClick(qb._btn_preview, Qt.MouseButton.LeftButton)
        _pump(20)
        assert wb.current_right_tab() == "config"

        # Partial range -> clicking badge resets back to "全部 6 页" without leaving current tab
        qb.page_range_edit.setText("2-4")
        _pump(15)
        assert qb._range_badge.text() == "已选 3/6 页"
        QTest.mouseClick(qb._range_badge, Qt.MouseButton.LeftButton)
        _pump(15)
        item0 = wb.get_item(ids[0])
        assert item0 is not None
        assert item0.page_range == ""
        assert item0.selected_pages == [1, 2, 3, 4, 5, 6]
        assert qb._range_badge.text() == "全部 6 页"

        # Explicit 0-page selection -> clicking badge also restores all 6 pages
        wb.set_right_tab("preview")
        pp._on_clear_selection()
        _pump(15)
        assert qb._range_badge.text() == "0/6 页"
        assert qb._range_badge.tone == "warn"
        QTest.mouseClick(qb._range_badge, Qt.MouseButton.LeftButton)
        _pump(15)
        assert item0.explicit_empty_pages is False
        assert item0.selected_pages == [1, 2, 3, 4, 5, 6]
        assert pp.thumb_model.checked_pages_sorted() == [1, 2, 3, 4, 5, 6]
        assert qb._range_badge.text() == "全部 6 页"

        # Exit path 3: Queue card "preview" action on already-selected item toggles back to config,
        # while triggering on second item switches preview target
        wb._on_queue_action(ids[1], "preview")
        _pump(15)
        assert wb.current_right_tab() == "preview"
        assert wb.queue_view.selected_item_id() == ids[1]
        wb._on_queue_action(ids[1], "preview")
        _pump(15)
        assert wb.current_right_tab() == "config"

        # Exit path 4: Esc exits zone-edit first, then exits preview back to config
        wb._open_zones_for_item(ids[0])
        _pump(20)
        assert wb.current_right_tab() == "preview"
        assert pp.is_zone_edit_mode() is True
        win._on_escape_shortcut()
        _pump(15)
        assert pp.is_zone_edit_mode() is False
        assert wb.current_right_tab() == "preview"
        win._on_escape_shortcut()
        _pump(15)
        assert wb.current_right_tab() == "config"

        # Layout zero-clipping & zero-overlap check in both themes & sizes
        wb.set_right_tab("preview")
        for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
            theme_mgr.set_theme(mode, force_emit=True)
            for width, height in ((1200, 760), (960, 640)):
                win.resize(width, height)
                _pump(30)
                tag = f"v201_preview_{mode.value}_{width}x{height}"
                assert audit_layout_clipping(win, scene_label=tag) == []
                _assert_no_clipped_controls(wb, tag)
                _assert_quickbar_zero_overlap(wb, tag)

        # Clearing queue while inside preview still leaves "退出预览" enabled to exit
        wb.clear_queue()
        _pump(15)
        assert wb.current_right_tab() == "preview"
        assert qb._btn_preview.isEnabled() is True
        assert qb._btn_preview.text() == "退出预览"
        QTest.mouseClick(qb._btn_preview, Qt.MouseButton.LeftButton)
        _pump(15)
        assert wb.current_right_tab() == "config"
    finally:
        win.close()
        win.cleanup()
