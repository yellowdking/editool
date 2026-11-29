"""End-to-end conversion pipeline facade for InkFlow PDF.

Exposes the two frozen entry points invoked by ``worker_entry.py``, CLI, and tests:
- ``run_preflight(pdf_path, password="", full_scan=False) -> FilePreflight``
- ``run_conversion(pdf_path, output_path, options, password="", task_id="",
                   page_analyses=None, on_progress=None, cancel_event=None) -> ConvertReport``

Pipeline stages:
1. Preflight & encryption/corruption validation (``engine.preflight.analyze_pdf``).
2. Page range resolution & validation (``core.page_range``).
3. Non-destructive in-memory preprocessing (``engine.preprocessor.preprocess_pdf``).
4. Lazy offline OCR backend acquisition (only when needed by mode / page types).
5. Layout conversion dispatch (``convert_flowing`` or ``convert_exact``).
6. Global CJK typography & Layer-1 OOXML sanitization (``cjk_fonts`` + ``ooxml_sanitizer``).
7. Atomic temp-file commit (``core.fs_utils.atomic_replace``) with guaranteed ``.tmp`` cleanup.
"""

from __future__ import annotations

import errno
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable

from docx.document import Document as DocxDocument

from inkflow_pdf.core.fs_utils import (
    DiskFullError,
    FileLockedError,
    atomic_replace,
    get_process_peak_rss_mb,
    get_process_rss_mb,
    make_temp_output_path,
    normalize_long_path,
    resolve_output_path,
    safe_remove,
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
    OCRMode,
    PageAnalysis,
    PageType,
    QueueItemStatus,
    error_message_zh,
)
from inkflow_pdf.core.page_range import PageRangeError, parse_page_range_zero_based
from inkflow_pdf.engine.flowing_converter import FlowingCancelledError, convert_flowing
from inkflow_pdf.engine.ir import ConvertStats, SanitizeReport
from inkflow_pdf.engine.ocr.base import NullOCRBackend, OCRBackend
from inkflow_pdf.engine.ocr.ocr_hub import (
    AutoFallbackOCRBackend,
    OCRHubBackend,
    resolve_ocr_backend,
)
from inkflow_pdf.engine.ocr.winrt_ocr import get_default_ocr_backend
from inkflow_pdf.engine.preflight import analyze_pdf, build_preflight_warnings
from inkflow_pdf.engine.preprocessor import ConversionCancelledError, preprocess_pdf

logger = logging.getLogger(__name__)


def _dedupe_warnings(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for w in items:
        s = str(w or "").strip()
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _is_disk_full_oserror(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    return exc.errno == errno.ENOSPC or winerr in (39, 112)


def _is_locked_oserror(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    return winerr in (5, 32, 33) or exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY)


def _count_doc_headings(doc: DocxDocument) -> int:
    count = 0
    try:
        for p in doc.paragraphs:
            style_name = getattr(getattr(p, "style", None), "name", "") or ""
            if style_name.lower().startswith("heading"):
                count += 1
    except Exception:
        pass
    return count


def _needs_ocr_backend(
    page_analyses: list[PageAnalysis],
    options: ConvertOptions,
) -> bool:
    if options.ocr_mode == OCRMode.OFF:
        return False
    if options.ocr_mode == OCRMode.FORCE:
        return any(pa.page_type != PageType.BLANK for pa in page_analyses)
    # OCRMode.AUTO
    for pa in page_analyses:
        if pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT):
            return True
        if pa.page_type == PageType.HYBRID_OCR and (pa.garbled_ratio > 0.03 or pa.visible_chars < 15):
            return True
    return False


def _resolve_target_output(
    pdf_path: Path,
    output_path: str | Path,
    options: ConvertOptions,
) -> tuple[Path, bool]:
    """Determine final destination path and whether conversion should be skipped."""
    raw_out = str(output_path or "").strip()
    if not raw_out:
        return resolve_output_path(
            pdf_path,
            output_dir=options.output_dir or None,
            conflict_policy=options.conflict_policy,
        )

    out_p = Path(raw_out)
    if out_p.exists() and out_p.is_dir():
        return resolve_output_path(
            pdf_path,
            output_dir=out_p,
            conflict_policy=options.conflict_policy,
        )

    if out_p.exists() and options.conflict_policy == ConflictPolicy.SKIP:
        return out_p, True

    out_p.parent.mkdir(parents=True, exist_ok=True)
    return out_p, False


def _resolve_selected_pages_checked(
    total_pages: int,
    options: ConvertOptions,
) -> list[int]:
    """Validate and resolve 0-based page indices from ConvertOptions."""
    if options.selected_pages is not None and len(options.selected_pages) > 0:
        unique = sorted({int(p) for p in options.selected_pages})
        out_of_bounds = [p for p in unique if p < 0 or p >= total_pages]
        if out_of_bounds:
            raise PageRangeError(
                f"所选页码越界（有效范围 0..{max(0, total_pages - 1)}）: {out_of_bounds[0]}"
            )
        return unique

    if options.page_range and options.page_range.strip():
        return parse_page_range_zero_based(options.page_range, total_pages)

    return list(range(total_pages))


# ---------------------------------------------------------------------------
# Public Entry Points
# ---------------------------------------------------------------------------


def run_preflight(
    pdf_path: str | Path,
    password: str = "",
    full_scan: bool = False,
    header_only: bool = False,
) -> FilePreflight:
    """Run PDF preflight analysis safely, preserving original path across long/Unicode paths."""
    orig_str = str(pdf_path)
    try:
        effective_path = normalize_long_path(orig_str) if len(orig_str) >= 240 else orig_str
        result = analyze_pdf(
            effective_path,
            password=password,
            full_scan=full_scan,
            header_only=header_only,
        )
        result.file_path = orig_str
        if not result.file_name:
            result.file_name = Path(orig_str).name
        return result
    except Exception as exc:
        logger.warning("Unexpected preflight error on %s: %s", orig_str, exc)
        return FilePreflight(
            file_path=orig_str,
            doc_kind=DocKind.CORRUPTED,
            error_code=ErrorCode.ERR_INVALID_PDF,
            error_message=f"{error_message_zh(ErrorCode.ERR_INVALID_PDF)}（{exc}）",
            warnings=[str(exc)],
        )


def run_conversion(
    pdf_path: str | Path,
    output_path: str | Path = "",
    options: ConvertOptions | None = None,
    password: str = "",
    task_id: str = "",
    page_analyses: list[PageAnalysis] | None = None,
    on_progress: Callable[[ConvertProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ConvertReport:
    """Execute the full InkFlow PDF -> Word conversion pipeline and return ConvertReport.

    Never raises uncaught exceptions for expected failure modes (missing/corrupt PDF,
    password mismatch, invalid page range, cancellation, locked output, disk full).
    """
    start_ts = time.perf_counter()
    opts = options.copy() if options is not None else ConvertOptions()
    src_str = str(pdf_path)
    src_path = Path(src_str)
    tmp_path: Path | None = None
    ocr_backend: OCRBackend | None = None

    def _elapsed() -> float:
        return round(time.perf_counter() - start_ts, 3)

    def _peak_rss() -> float:
        return max(get_process_rss_mb(), get_process_peak_rss_mb())

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    def _emit_progress(
        current_page: int,
        total_pages: int,
        percent: float,
        stage: str,
        message: str,
    ) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                ConvertProgress(
                    task_id=task_id,
                    current_page=current_page,
                    total_pages=total_pages,
                    percent=round(max(0.0, min(100.0, percent)), 1),
                    stage=stage,
                    message=message,
                    elapsed_sec=_elapsed(),
                    rss_mb=get_process_rss_mb(),
                )
            )
        except Exception:
            pass

    def _fail(
        code: ErrorCode,
        message: str = "",
        *,
        status: QueueItemStatus = QueueItemStatus.FAILED,
        total_pages: int = 0,
        warnings: list[str] | None = None,
    ) -> ConvertReport:
        return ConvertReport(
            task_id=task_id,
            source_path=src_str,
            output_path="",
            status=status,
            error_code=code,
            error_message=message or error_message_zh(code),
            mode=opts.mode,
            preset=opts.preset,
            ocr_mode=opts.ocr_mode,
            total_pages=total_pages,
            elapsed_sec=_elapsed(),
            peak_rss_mb=_peak_rss(),
            warnings=_dedupe_warnings(warnings or []),
        )

    def _cancelled(total_pages: int = 0) -> ConvertReport:
        return _fail(
            ErrorCode.ERR_CANCELLED,
            error_message_zh(ErrorCode.ERR_CANCELLED),
            status=QueueItemStatus.CANCELLED,
            total_pages=total_pages,
        )

    try:
        if _is_cancelled():
            return _cancelled()

        # ------------------------------------------------------------------
        # Stage 1: Fast Header/Password Validation (0% -> 8%, zero duplicate page rescan)
        # ------------------------------------------------------------------
        _emit_progress(0, 0, 2.0, "preflight", "正在检测 PDF 结构与页面类型…")

        preflight = run_preflight(src_str, password=password, header_only=True)
        if not preflight.is_ok:
            return _fail(preflight.error_code, preflight.error_message, warnings=preflight.warnings)

        effective_analyses = list(page_analyses) if page_analyses else None

        if _is_cancelled():
            return _cancelled(total_pages=preflight.page_count)

        # ------------------------------------------------------------------
        # Stage 2: Page Range Resolution & Output Target Resolution (8% -> 10%)
        # ------------------------------------------------------------------
        try:
            selected_pages = _resolve_selected_pages_checked(preflight.page_count, opts)
        except PageRangeError as exc:
            return _fail(
                ErrorCode.ERR_CONVERSION_FAILED,
                f"页码范围无效: {exc}",
                total_pages=preflight.page_count,
            )

        total_selected = len(selected_pages)
        target_path, skipped = _resolve_target_output(src_path, output_path, opts)
        if skipped:
            return ConvertReport(
                task_id=task_id,
                source_path=src_str,
                output_path=str(target_path),
                status=QueueItemStatus.DONE,
                error_code=ErrorCode.OK,
                mode=opts.mode,
                preset=opts.preset,
                ocr_mode=opts.ocr_mode,
                total_pages=total_selected,
                converted_pages=0,
                elapsed_sec=_elapsed(),
                peak_rss_mb=_peak_rss(),
                output_size_bytes=target_path.stat().st_size if target_path.exists() else 0,
                warnings=["目标文件已存在，按 skip 策略跳过"],
            )

        # ------------------------------------------------------------------
        # Stage 3: Non-Destructive Preprocessing (10% -> 22%)
        # ------------------------------------------------------------------
        _emit_progress(0, total_selected, 10.0, "preprocess", "正在执行几何归一化、去水印与结构预处理…")
        effective_src = normalize_long_path(src_str) if len(src_str) >= 240 else src_str
        pre = preprocess_pdf(
            effective_src,
            opts,
            password=password,
            selected_pages=selected_pages,
            page_analyses=effective_analyses,
            cancel_event=cancel_event,
        )

        if _is_cancelled():
            return _cancelled(total_pages=total_selected)

        # ------------------------------------------------------------------
        # Stage 4: Lazy OCR Backend Selection (22%)
        # ------------------------------------------------------------------
        if _needs_ocr_backend(pre.page_analyses, opts):
            ocr_backend = resolve_ocr_backend(
                opts,
                cancel_event=cancel_event,
                fallback_factory=get_default_ocr_backend,
            )
        else:
            ocr_backend = NullOCRBackend()

        # ------------------------------------------------------------------
        # Stage 5: Mode Dispatch -> Flowing or Exact Converter (22% -> 85%)
        # ------------------------------------------------------------------
        def _sub_progress(prog: ConvertProgress) -> None:
            mapped_pct = 22.0 + (max(0.0, min(100.0, prog.percent)) * 0.63)
            _emit_progress(
                prog.current_page,
                prog.total_pages or total_selected,
                mapped_pct,
                prog.stage or opts.mode.value,
                prog.message,
            )

        _emit_progress(0, total_selected, 22.0, opts.mode.value, f"开始转换（共 {total_selected} 页）…")

        if opts.mode == ConvertMode.EXACT:
            try:
                from inkflow_pdf.engine.exact_converter import convert_exact  # type: ignore[import-not-found]
            except ImportError as imp_exc:
                return _fail(
                    ErrorCode.ERR_CONVERSION_FAILED,
                    f"精准版面引擎尚未就绪（engine.exact_converter 不可用）: {imp_exc}",
                    total_pages=total_selected,
                )
            doc, stats = convert_exact(
                pre,
                opts,
                ocr_backend,
                on_progress=_sub_progress,
                cancel_event=cancel_event,
            )
        else:
            doc, stats = convert_flowing(
                pre,
                opts,
                ocr_backend,
                on_progress=_sub_progress,
                cancel_event=cancel_event,
            )

        if _is_cancelled():
            return _cancelled(total_pages=total_selected)

        # Free in-memory normalized PDF buffer before CJK/OOXML ZIP serialization
        pre.pdf_bytes = b""

        # ------------------------------------------------------------------
        # Stage 6: CJK Typography & OOXML Layer-1 Sanitization (85% -> 96%)
        # ------------------------------------------------------------------
        _emit_progress(total_selected, total_selected, 86.0, "sanitize", "正在执行中文字体排印与 OOXML 合规净化…")
        tmp_path = make_temp_output_path(target_path)

        cjk_warnings: list[str] = []
        try:
            from inkflow_pdf.engine.cjk_fonts import apply_cjk_typography  # type: ignore[import-not-found]

            res_w = apply_cjk_typography(doc)
            if isinstance(res_w, list):
                cjk_warnings.extend(str(w) for w in res_w)
        except ImportError:
            pass
        except Exception as cjk_exc:
            logger.warning("apply_cjk_typography warning: %s", cjk_exc)
            cjk_warnings.append(f"CJK 排印增强警告: {cjk_exc}")

        if _is_cancelled():
            return _cancelled(total_pages=total_selected)

        sanitize_report: SanitizeReport | None = None
        try:
            from inkflow_pdf.engine.ooxml_sanitizer import sanitize_and_finalize  # type: ignore[import-not-found]

            sanitize_report = sanitize_and_finalize(doc, pre.meta, opts, tmp_path)
        except ImportError:
            # Graceful fallback only if ooxml_sanitizer is not yet installed in partial test envs
            doc.save(str(tmp_path))
            sanitize_report = SanitizeReport(
                ok=True,
                output_path=str(tmp_path),
                warnings=["ooxml_sanitizer 未就绪，已直接保存标准 python-docx 文档"],
            )

        if _is_cancelled():
            return _cancelled(total_pages=total_selected)

        if not tmp_path.exists():
            # Defensive fallback if a custom mock sanitizer didn't write the file
            doc.save(str(tmp_path))

        # ------------------------------------------------------------------
        # Stage 7: Atomic Commit & Final ConvertReport (96% -> 100%)
        # ------------------------------------------------------------------
        _emit_progress(total_selected, total_selected, 96.0, "saving", "正在原子写入目标 Word 文件…")
        final_path = atomic_replace(
            tmp_path,
            target_path,
            conflict_policy=opts.conflict_policy,
        )
        tmp_path = None  # Successfully moved to final_path

        out_size = final_path.stat().st_size if final_path.exists() else 0
        doc_headings = _count_doc_headings(doc)
        san_headings = sanitize_report.headings_applied if sanitize_report else 0
        san_links = sanitize_report.hyperlinks_injected if sanitize_report else 0

        rotated_cnt = sum(1 for g in pre.meta.page_geometries if g.was_rotated)
        pf_warnings = preflight.warnings or build_preflight_warnings(
            pre.page_analyses, rotated_override=rotated_cnt
        )

        all_warnings: list[str] = []
        all_warnings.extend(pf_warnings)
        all_warnings.extend(pre.meta.warnings)
        all_warnings.extend(stats.warnings)
        all_warnings.extend(cjk_warnings)
        if sanitize_report:
            all_warnings.extend(sanitize_report.warnings)
            if sanitize_report.errors:
                all_warnings.extend(sanitize_report.errors)

        skipped_non_body = int(getattr(stats, "skipped_non_body_pages", 0) or 0)
        if skipped_non_body > 0:
            skip_notice = f"专注正文模式已自动跳过 {skipped_non_body} 页封面/版权/致谢/空白等非正文页"
            logger.info("%s (%s)", skip_notice, src_str)
            all_warnings.append(skip_notice)

        failed_pages = sorted(int(p) for p in stats.page_errors.keys())
        if failed_pages and stats.converted_pages == 0:
            status = QueueItemStatus.FAILED
            err_code = ErrorCode.ERR_CONVERSION_FAILED
            err_msg = f"全部 {total_selected} 页转换失败"
        elif failed_pages:
            status = QueueItemStatus.PARTIAL
            err_code = ErrorCode.OK
            err_msg = ""
        else:
            status = QueueItemStatus.DONE
            err_code = ErrorCode.OK
            err_msg = ""

        # Record OCR engine info in warnings/notes if OCR was actively used
        if stats.ocr_pages > 0 and ocr_backend.name and ocr_backend.name != "null":
            logger.info("Converted %d OCR pages using backend=%s", stats.ocr_pages, ocr_backend.name)

        _emit_progress(total_selected, total_selected, 100.0, "done", "转换完成")

        return ConvertReport(
            task_id=task_id,
            source_path=src_str,
            output_path=str(final_path),
            status=status,
            error_code=err_code,
            error_message=err_msg,
            mode=opts.mode,
            preset=opts.preset,
            ocr_mode=opts.ocr_mode,
            total_pages=total_selected,
            converted_pages=stats.converted_pages,
            ocr_pages=stats.ocr_pages,
            fallback_image_pages=stats.fallback_pages,
            skipped_non_body_pages=skipped_non_body,
            failed_pages=failed_pages,
            tables_detected=stats.tables_detected,
            tables_merged=stats.tables_merged,
            images_extracted=stats.images_embedded,
            watermarks_removed=max(pre.meta.watermark_removed_count, stats.watermarks_removed),
            hyperlinks_restored=san_links,
            headings_restored=max(doc_headings, san_headings),
            elapsed_sec=_elapsed(),
            peak_rss_mb=_peak_rss(),
            output_size_bytes=out_size,
            warnings=_dedupe_warnings(all_warnings),
            sanitized=bool(sanitize_report and sanitize_report.ok),
        )

    except (ConversionCancelledError, FlowingCancelledError):
        return _cancelled()
    except FileNotFoundError:
        return _fail(ErrorCode.ERR_FILE_NOT_FOUND)
    except FileLockedError as exc:
        return _fail(ErrorCode.ERR_FILE_LOCKED, str(exc))
    except DiskFullError as exc:
        return _fail(ErrorCode.ERR_DISK_FULL, str(exc))
    except PermissionError as exc:
        if "密码" in str(exc):
            code = ErrorCode.ERR_WRONG_PASSWORD if password else ErrorCode.ERR_PASSWORD_REQUIRED
            return _fail(code, str(exc))
        return _fail(ErrorCode.ERR_FILE_LOCKED, str(exc))
    except OSError as exc:
        if _is_disk_full_oserror(exc):
            return _fail(ErrorCode.ERR_DISK_FULL, str(exc))
        if _is_locked_oserror(exc):
            return _fail(ErrorCode.ERR_FILE_LOCKED, str(exc))
        return _fail(ErrorCode.ERR_CONVERSION_FAILED, f"文件读写失败: {exc}")
    except Exception as exc:
        if _is_cancelled():
            return _cancelled()
        logger.exception("Unhandled conversion failure on %s", src_str)
        err_code = getattr(exc, "error_code", None)
        if not isinstance(err_code, ErrorCode):
            err_code = ErrorCode.ERR_CONVERSION_FAILED
        return _fail(err_code, f"{error_message_zh(err_code)}: {exc}")
    finally:
        if isinstance(ocr_backend, (OCRHubBackend, AutoFallbackOCRBackend)):
            ocr_backend.close()
        if tmp_path is not None:
            safe_remove(tmp_path)


__all__ = [
    "run_conversion",
    "run_preflight",
]
