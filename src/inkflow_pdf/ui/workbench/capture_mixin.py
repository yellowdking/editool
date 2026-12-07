"""Deterministic 12-scene visual capture harness state applier for WorkbenchPage."""

from __future__ import annotations

from pathlib import Path

from typing import Any, Optional, Sequence

from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent, QImage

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

from .samples_dialogs import (
    _ensure_capture_sample_pdfs,
)

class WorkbenchCaptureMixin:
    """Deterministic 12-scene visual capture harness state applier for WorkbenchPage."""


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
