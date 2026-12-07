"""Multi-page Flowing conversion coordinator and zone/header/footer pipeline."""

from __future__ import annotations

import dataclasses

import gc

import io

import statistics

import sys
import threading

import time

from typing import Any, Callable, Sequence

from docx import Document

from docx.enum.section import WD_ORIENT, WD_SECTION

import pdfplumber

import pymupdf

from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    HeaderFooterMode,
    OCRMode,
    PageAnalysis,
    PageType,
    ZoneExtractPolicy,
    ZoneRect,
)

from inkflow_pdf.engine.ir import (
    BBox,
    ConvertStats,
    EnhancedCell,
    EnhancedTable,
    ImageBlock,
    PageBlock,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessedDoc,
    TableBlock,
    TextSpan,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

from inkflow_pdf.engine.book_filter import (
    BookPageRole,
    filter_and_refine_ocr_pages,
    should_skip_page_before_ocr,
)

from inkflow_pdf.engine.ocr.base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    OCRBackend,
    OCRPageResult,
)

from inkflow_pdf.engine.ocr import resolve_ocr_backend

from inkflow_pdf.engine.ocr.layout_rebuilder import (
    deskew_image,
    rebuild_ocr_page,
    rotate_rgb_cw,
)

from inkflow_pdf.engine.ocr.scheduler import (
    OCRPagePrefetchScheduler,
    ZonedOCRTaskOutput,
    ZonedOCRTaskSpec,
    recognize_zoned_page,
)

from inkflow_pdf.engine.preprocessor import (
    ExtractedBandRecord,
    detect_image_header_rule,
    extract_native_band_record,
    extract_ocr_band_record,
    resolve_page_zones,
    synthesize_header_footer_spec,
    zone_to_page_pt_bbox,
)

from inkflow_pdf.engine.table_enhancer import (
    MAX_WORD_TABLE_COLS,
    _page_has_table_cues,
    clamp_table_columns,
    detect_and_enhance_tables,
    merge_cross_page_tables,
    release_pdfplumber_caches,
)

from .utils import (
    FlowingCancelledError,
    _FAST_TEXT_DICT_FLAGS,
    _get_page_analysis,
    _get_page_geometry,
    _point_in_any_bbox,
    _should_image_fallback_directly,
    _should_use_ocr,
    logger,
)
from .media import (
    _render_page_rgb,
)
from .native_parser import (
    _make_image_fallback_ir,
    _parse_native_page_to_ir,
    _parse_plain_fallback_to_ir,
)
from .ocr_adapter import (
    _PrecheckShortCircuit,
    _enhance_scan_image,
    _finalize_ocr_output_to_ir,
    _is_blank_scan_image,
    _make_image_fallback_from_pil,
    _ocr_long_edge_guardrail,
    _process_ocr_page_to_ir,
)
from .docx_writer import (
    _apply_section_geometry,
    _needs_new_section,
    _write_page_ir_to_doc,
)

# ---------------------------------------------------------------------------
# Document Body Font Size Calibration
# ---------------------------------------------------------------------------


def _estimate_document_body_font_size(fitz_doc: pymupdf.Document) -> float:
    """Sample up to 15 pages to estimate median body font size for consistent heading detection."""
    sample_sizes: list[float] = []
    limit = min(fitz_doc.page_count, 15)
    for idx in range(limit):
        try:
            page = fitz_doc.load_page(idx)
            tdict = page.get_text("dict", clip=page.rect, flags=_FAST_TEXT_DICT_FLAGS)
            for blk in tdict.get("blocks") or []:
                if blk.get("type") != 0:
                    continue
                for line in blk.get("lines") or []:
                    for sp in line.get("spans") or []:
                        txt = str(sp.get("text") or "").strip()
                        if len(txt) >= 3:
                            sz = float(sp.get("size", 0.0) or 0.0)
                            if 6.0 <= sz <= 24.0:
                                sample_sizes.append(round(sz, 1))
        except Exception:
            continue
        if len(sample_sizes) >= 400:
            break
    if not sample_sizes:
        return 10.5
    return float(statistics.median(sample_sizes))


def _compute_non_table_text_y_bounds(
    fitz_page: pymupdf.Page,
    tables: Sequence[EnhancedTable],
    hf_bboxes: Sequence[BBox],
) -> tuple[float | None, float | None]:
    """Return (min_y, max_y) of body text outside tables and headers/footers on this page."""
    suppress = [t.bbox for t in tables] + list(hf_bboxes)
    min_y: float | None = None
    max_y: float | None = None
    try:
        tdict = fitz_page.get_text("dict", clip=fitz_page.rect, flags=_FAST_TEXT_DICT_FLAGS)
    except Exception:
        return None, None
    for blk in tdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or []:
            for sp in line.get("spans") or []:
                if not str(sp.get("text") or "").strip():
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                cx = (float(sb[0]) + float(sb[2])) * 0.5
                cy = (float(sb[1]) + float(sb[3])) * 0.5
                if _point_in_any_bbox(cx, cy, suppress, pad=2.0):
                    continue
                if min_y is None or float(sb[1]) < min_y:
                    min_y = float(sb[1])
                if max_y is None or float(sb[3]) > max_y:
                    max_y = float(sb[3])
    return min_y, max_y


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


class _LazyPlumberPool:
    """Lazily opens pdfplumber only when actually needed and recycles it every N pages to cap RSS."""

    def __init__(self, pdf_bytes: bytes, recycle_every: int = 12) -> None:
        self._pdf_bytes = pdf_bytes
        self._recycle_every = max(4, int(recycle_every))
        self._doc: Any = None
        self._failed = False
        self._uses = 0

    def get(self) -> Any | None:
        if self._failed:
            return None
        if self._doc is not None and self._uses >= self._recycle_every:
            self.close()
        if self._doc is None:
            try:
                self._doc = pdfplumber.open(io.BytesIO(self._pdf_bytes))
                self._uses = 0
            except Exception as exc:
                logger.debug("Lazy pdfplumber open failed: %s", exc)
                self._failed = True
                return None
        self._uses += 1
        return self._doc

    def close(self) -> None:
        if self._doc is not None:
            release_pdfplumber_caches(self._doc)
            try:
                self._doc.close()
            except Exception:
                pass
            self._doc = None
            self._uses = 0
            gc.collect()


def convert_flowing(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr: OCRBackend | None = None,
    on_progress: Callable[[ConvertProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    *,
    ocr_backend: OCRBackend | None = None,
) -> tuple[Document, ConvertStats]:
    """Convert a PreprocessedDoc into an editable flowing Word Document.

    Operates strictly on a single ``docx.Document()`` instance to guarantee
    intact OOXML relationship IDs across mixed native, complex-table, and OCR pages.
    """
    t0 = time.perf_counter()
    doc = Document()
    stats = ConvertStats(watermarks_removed=pre.meta.watermark_removed_count)
    eff_ocr: OCRBackend | None = ocr_backend if ocr_backend is not None else ocr
    owned_ocr: OCRBackend | None = None

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise FlowingCancelledError("流式转换已被用户取消")

    def _emit(page_num: int, total: int, pct: float, stage: str, msg: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                ConvertProgress(
                    task_id="",
                    current_page=page_num,
                    total_pages=total,
                    percent=round(pct, 1),
                    stage=stage,
                    message=msg,
                    elapsed_sec=round(time.perf_counter() - t0, 3),
                )
            )
        except Exception:
            pass

    fitz_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    plumber_pool = _LazyPlumberPool(pre.pdf_bytes, recycle_every=12)

    try:
        total_pages = int(fitz_doc.page_count)
        stats.total_pages = total_pages
        if total_pages == 0:
            stats.elapsed_sec = round(time.perf_counter() - t0, 3)
            return doc, stats

        body_fs = _estimate_document_body_font_size(fitz_doc)

        # Phase 1: Lightweight table pre-pass across native pages (enables cross-page merging!)
        tables_by_page: dict[int, list[EnhancedTable]] = {}
        page_text_bounds: dict[int, tuple[float | None, float | None]] = {}

        if options.enhance_tables:
            for pno in range(total_pages):
                _check_cancel()
                analysis = _get_page_analysis(pre, pno)
                if (
                    analysis.page_type == PageType.BLANK
                    or _should_use_ocr(analysis, options)
                    or _should_image_fallback_directly(analysis, options)
                ):
                    continue

                fitz_page = fitz_doc.load_page(pno)
                geom_p = _get_page_geometry(pre, pno, fitz_page)
                r_body_p, _, _ = resolve_page_zones(
                    getattr(options, "zones", None),
                    int(getattr(geom_p, "source_page_index", pno)),
                    is_landscape=bool(geom_p.is_landscape),
                )
                pt_body_p = zone_to_page_pt_bbox(r_body_p, fitz_page.rect)
                try:
                    found = detect_and_enhance_tables(
                        pre.pdf_bytes,
                        pno,
                        options,
                        fitz_doc=fitz_doc,
                        plumber_factory=plumber_pool.get,
                        clip_bbox=pt_body_p,
                    )
                except Exception as exc:
                    logger.debug("Table detection error on p%d: %s", pno, exc)
                    found = []

                if found:
                    tables_by_page[pno] = found
                    hf_bb: list[BBox] = []
                    if options.hf_mode != HeaderFooterMode.KEEP_BODY:
                        hf_bb.extend(pre.meta.header_footer.header_bboxes_by_page.get(pno, []))
                        hf_bb.extend(pre.meta.header_footer.footer_bboxes_by_page.get(pno, []))
                    page_text_bounds[pno] = _compute_non_table_text_y_bounds(fitz_page, found, hf_bb)

                if (pno + 1) % 20 == 0:
                    pymupdf.TOOLS.store_shrink(100)
                    gc.collect()

            # Release pdfplumber immediately after table pre-pass to free memory before page writing
            plumber_pool.close()

            if tables_by_page and options.merge_cross_page_tables:
                tables_by_page, merged_cnt = merge_cross_page_tables(
                    tables_by_page,
                    pre.meta.page_geometries,
                    enabled=True,
                    page_text_bounds=page_text_bounds,
                )
                stats.tables_merged = merged_cnt

        # Compute document-wide median page dimensions & TOC bookmarks for Pass A/B filtering
        all_w: list[float] = []
        all_h: list[float] = []
        if pre.meta.page_geometries:
            for g in pre.meta.page_geometries:
                if g.width_pt > 1.0 and g.height_pt > 1.0:
                    all_w.append(float(g.width_pt))
                    all_h.append(float(g.height_pt))
        else:
            for idx in range(total_pages):
                r = fitz_doc.load_page(idx).rect
                all_w.append(float(r.width))
                all_h.append(float(r.height))
        median_w = float(statistics.median(all_w)) if all_w else 595.28
        median_h = float(statistics.median(all_h)) if all_h else 841.89

        toc_titles_by_page: dict[int, list[str]] = {}
        for toc_item in getattr(pre.meta, "toc", None) or []:
            t_str = str(getattr(toc_item, "title", "") or "").strip()
            t_pidx = int(getattr(toc_item, "page_index", -1))
            if t_str and t_pidx >= 0:
                toc_titles_by_page.setdefault(t_pidx, []).append(t_str)

        body_only = bool(getattr(options, "body_only", False))
        orig_total_pages = max(
            total_pages, int(getattr(pre.meta, "original_page_count", 0) or 0)
        )
        is_subset_doc = orig_total_pages > total_pages
        ocr_candidate_count = sum(
            1 for pno in range(total_pages) if _should_use_ocr(_get_page_analysis(pre, pno), options)
        )
        if eff_ocr is None and ocr_candidate_count > 0:
            eff_ocr = resolve_ocr_backend(options, cancel_event=cancel_event)
        # Use lightweight text-only PageIR buffering when body_only=True or multi-page OCR book
        # (pure native docs with body_only=False keep the zero-overhead direct streaming path for T12 RSS)
        use_book_buffer = body_only or (ocr_candidate_count >= 2)

        def _starts_with_table_cont(pno_i: int) -> bool:
            ptbls = tables_by_page.get(pno_i, [])
            return (
                bool(ptbls)
                and ptbls[0].continued_from_prev
                and (
                    page_text_bounds.get(pno_i, (None, None))[0] is None
                    or (page_text_bounds[pno_i][0] or 0) > ptbls[0].bbox[3]
                )
            )

        def _sync_zones_hf_meta(kept_pages_seq: Sequence[PageIR]) -> None:
            zones_cfg = getattr(options, "zones", None)
            if not (zones_cfg and zones_cfg.enabled):
                return
            has_hdr_sep = zones_cfg.header_policy == ZoneExtractPolicy.SEPARATE
            has_ftr_sep = zones_cfg.footer_policy == ZoneExtractPolicy.SEPARATE
            if not has_hdr_sep and not has_ftr_sep:
                return
            hdr_recs: list[ExtractedBandRecord] = []
            ftr_recs: list[ExtractedBandRecord] = []
            first_has_hdr = True
            for out_pos, p_ir in enumerate(kept_pages_seq):
                if out_pos == 0 and not getattr(p_ir, "has_page_header", True):
                    first_has_hdr = False
                h_rec = getattr(p_ir, "_zone_hdr_rec", None)
                if isinstance(h_rec, ExtractedBandRecord):
                    hdr_recs.append(dataclasses.replace(h_rec, page_index=out_pos))
                f_rec = getattr(p_ir, "_zone_ftr_rec", None)
                if isinstance(f_rec, ExtractedBandRecord):
                    ftr_recs.append(dataclasses.replace(f_rec, page_index=out_pos))
            pre.meta.header_footer = synthesize_header_footer_spec(
                hdr_recs,
                ftr_recs,
                has_header_policy=has_hdr_sep,
                has_footer_policy=has_ftr_sep,
                first_page_has_header=first_has_hdr,
            )

        if use_book_buffer:
            # Phase 2 (Buffered Book Path): lightweight PageIR collection -> Pass B refinement -> single Document write
            buffered_pages: list[PageIR] = []

            # Set up concurrent OCRPagePrefetchScheduler when >= 2 OCR pages exist
            ocr_pnos = [
                pno
                for pno in range(total_pages)
                if _should_use_ocr(_get_page_analysis(pre, pno), options)
            ]
            use_scheduler = (
                len(ocr_pnos) >= 2 and eff_ocr is not None and eff_ocr.is_available()
            )
            sched_iter: Any = None
            sched_pno_set: set[int] = set()
            sched_ctx: dict[int, dict[str, Any]] = {}
            fitz_lock = threading.Lock()

            if use_scheduler:
                assert eff_ocr is not None
                raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
                eff_ocr_dpi = (
                    int(getattr(eff_ocr, "preferred_dpi", 300) or 300)
                    if raw_opt_dpi == 300
                    else raw_opt_dpi
                )
                sched_dpi = max(150, min(320, eff_ocr_dpi))
                sched_max_px = _ocr_long_edge_guardrail(eff_ocr)
                task_factories: list[Any] = []

                for ocr_pno in ocr_pnos:
                    g_o = _get_page_geometry(pre, ocr_pno)
                    role_o = int(getattr(g_o, "source_page_index", ocr_pno)) if is_subset_doc else ocr_pno
                    tocs_o = toc_titles_by_page.get(ocr_pno, [])
                    if body_only:
                        skip_fast, role_fast = should_skip_page_before_ocr(
                            page_index=role_o,
                            total_pages=orig_total_pages,
                            geom=g_o,
                            median_w=median_w,
                            median_h=median_h,
                            img_rgb=None,
                            toc_titles=tocs_o,
                            options=options,
                        )
                        if skip_fast:
                            sched_ctx[ocr_pno] = {
                                "pre_ir": PageIR(
                                    page_index=ocr_pno,
                                    geometry=g_o,
                                    blocks=[],
                                    source_kind="skipped_pre_ocr",
                                    page_role=role_fast.value,
                                    book_role=role_fast.value,
                                )
                            }
                            continue

                    sched_pno_set.add(ocr_pno)

                    def _make_factory(
                        p_idx: int = ocr_pno,
                        p_geom: PageGeometry = g_o,
                        p_role: int = role_o,
                        p_tocs: list[str] = tocs_o,
                    ) -> Any:
                        def _prepare() -> ZonedOCRTaskSpec:
                            with fitz_lock:
                                fp = fitz_doc.load_page(p_idx)
                                p_geom_local = _get_page_geometry(pre, p_idx, fp)
                                pil_im = _render_page_rgb(
                                    fp,
                                    dpi=sched_dpi,
                                    pdf_bytes=pre.pdf_bytes,
                                    page_index=p_idx,
                                    max_px=sched_max_px,
                                )
                            if _is_blank_scan_image(pil_im):
                                pil_im.close()
                                raise _PrecheckShortCircuit(
                                    PageIR(
                                        page_index=p_idx,
                                        geometry=p_geom_local,
                                        blocks=[],
                                        source_kind="blank_scan",
                                        page_role=BookPageRole.BLANK.value,
                                        book_role=BookPageRole.BLANK.value,
                                    )
                                )
                            if body_only:
                                skip_v, role_v = should_skip_page_before_ocr(
                                    page_index=p_role,
                                    total_pages=orig_total_pages,
                                    geom=p_geom_local,
                                    median_w=median_w,
                                    median_h=median_h,
                                    img_rgb=pil_im,
                                    toc_titles=p_tocs,
                                    options=options,
                                )
                                if skip_v:
                                    pil_im.close()
                                    raise _PrecheckShortCircuit(
                                        PageIR(
                                            page_index=p_idx,
                                            geometry=p_geom_local,
                                            blocks=[],
                                            source_kind="skipped_pre_ocr",
                                            page_role=role_v.value,
                                            book_role=role_v.value,
                                        )
                                    )

                            deskewed_rgb, skew_ang = deskew_image(pil_im, min_angle_deg=0.5, max_angle_deg=15.0)
                            ocr_in = (
                                _enhance_scan_image(deskewed_rgb)
                                if getattr(eff_ocr, "needs_stroke_enhancement", False)
                                else deskewed_rgb
                            )
                            r_b, r_h, r_f = resolve_page_zones(
                                getattr(options, "zones", None),
                                int(getattr(p_geom_local, "source_page_index", p_idx)),
                                is_landscape=bool(p_geom_local.is_landscape),
                            )
                            h_rule = detect_image_header_rule(deskewed_rgb, r_h) if r_h is not None else False
                            sched_ctx[p_idx] = {
                                "pil_img": pil_im,
                                "deskewed_rgb": deskewed_rgb,
                                "skew_angle": skew_ang,
                                "geom": p_geom_local,
                                "r_hdr": r_h,
                                "r_ftr": r_f,
                                "has_rule": h_rule,
                                "role": p_role,
                            }
                            return ZonedOCRTaskSpec(
                                page_index=p_idx,
                                image=ocr_in,
                                lang_hint=options.ocr_lang,
                                body_rect=r_b,
                                header_rect=r_h,
                                footer_rect=r_f,
                                has_header_rule_hint=h_rule,
                            )

                        return _prepare

                    task_factories.append(_make_factory())

                if task_factories:
                    scheduler = OCRPagePrefetchScheduler(
                        eff_ocr,
                        task_factories,
                        cancel_event=cancel_event,
                    )
                    sched_iter = iter(scheduler.iter_results())

            try:
                for pno in range(total_pages):
                    _check_cancel()
                    with fitz_lock:
                        fitz_page = fitz_doc.load_page(pno)
                        geom = _get_page_geometry(pre, pno, fitz_page)
                    role_pno = (
                        int(getattr(geom, "source_page_index", pno)) if is_subset_doc else pno
                    )
                    analysis = _get_page_analysis(pre, pno)
                    page_tables = tables_by_page.get(pno, [])
                    p_toc_titles = toc_titles_by_page.get(pno, [])

                    try:
                        if analysis.page_type == PageType.BLANK:
                            stats.blank_pages += 1
                            if body_only:
                                stats.skipped_non_body_pages += 1
                            else:
                                stats.converted_pages += 1
                            _emit(
                                pno + 1,
                                total_pages,
                                (pno + 1) / total_pages * 90.0,
                                "flowing",
                                f"第 {pno + 1}/{total_pages} 页（空白页）",
                            )
                            continue

                        if _should_use_ocr(analysis, options):
                            if use_scheduler and pno in sched_ctx and "pre_ir" in sched_ctx[pno]:
                                page_ir = sched_ctx.pop(pno)["pre_ir"]
                            elif use_scheduler and pno in sched_pno_set and sched_iter is not None:
                                out: ZonedOCRTaskOutput = next(sched_iter)
                                ctx = sched_ctx.pop(pno, {})
                                pil_im_ctx = ctx.get("pil_img")
                                try:
                                    if isinstance(out.error, _PrecheckShortCircuit):
                                        page_ir = out.error.page_ir
                                    elif out.error is not None:
                                        raise out.error
                                    else:
                                        assert eff_ocr is not None
                                        assert pil_im_ctx is not None
                                        page_ir, _used = _finalize_ocr_output_to_ir(
                                            page_index=pno,
                                            role_page_index=int(ctx.get("role", role_pno)),
                                            geom=ctx.get("geom", geom),
                                            analysis=analysis,
                                            options=options,
                                            ocr=eff_ocr,
                                            pil_img=pil_im_ctx,
                                            deskewed_rgb=ctx["deskewed_rgb"],
                                            skew_angle=float(ctx.get("skew_angle", 0.0)),
                                            r_hdr=ctx.get("r_hdr"),
                                            r_ftr=ctx.get("r_ftr"),
                                            has_rule_hint=bool(ctx.get("has_rule", False)),
                                            body_result=out.body_result,
                                            header_result=out.header_result,
                                            footer_result=out.footer_result,
                                        )
                                finally:
                                    if pil_im_ctx is not None:
                                        try:
                                            pil_im_ctx.close()
                                        except Exception:
                                            pass
                            else:
                                page_ir, _used_ocr = _process_ocr_page_to_ir(
                                    fitz_page,
                                    pno,
                                    geom,
                                    analysis,
                                    options,
                                    eff_ocr,
                                    pre.pdf_bytes,
                                    total_pages=orig_total_pages,
                                    median_w=median_w,
                                    median_h=median_h,
                                    toc_titles=p_toc_titles,
                                    role_page_index=role_pno,
                                )
                            if page_ir.source_kind == "blank_scan":
                                stats.blank_pages += 1
                                if body_only:
                                    stats.skipped_non_body_pages += 1
                                else:
                                    stats.converted_pages += 1
                            elif page_ir.source_kind == "skipped_pre_ocr":
                                stats.skipped_non_body_pages += 1
                            else:
                                buffered_pages.append(page_ir)

                        elif _should_image_fallback_directly(analysis, options):
                            if body_only:
                                skip_pre, _ = should_skip_page_before_ocr(
                                    page_index=role_pno,
                                    total_pages=orig_total_pages,
                                    geom=geom,
                                    median_w=median_w,
                                    median_h=median_h,
                                    img_rgb=None,
                                    toc_titles=p_toc_titles,
                                    options=options,
                                )
                                if skip_pre:
                                    stats.skipped_non_body_pages += 1
                                    continue
                            warn = (
                                f"第 {pno + 1} 页为{'乱码/缺字库' if analysis.page_type == PageType.GARBLED else '扫描/转曲'}页"
                                "且已关闭 OCR，已降级保留高清页面图像。"
                            )
                            pil_fb = _render_page_rgb(
                                fitz_page, dpi=options.dpi_raster, pdf_bytes=pre.pdf_bytes, page_index=pno
                            )
                            try:
                                if _is_blank_scan_image(pil_fb):
                                    stats.blank_pages += 1
                                    if body_only:
                                        stats.skipped_non_body_pages += 1
                                    else:
                                        stats.converted_pages += 1
                                    continue
                                if body_only:
                                    skip_vis, _ = should_skip_page_before_ocr(
                                        page_index=role_pno,
                                        total_pages=orig_total_pages,
                                        geom=geom,
                                        median_w=median_w,
                                        median_h=median_h,
                                        img_rgb=pil_fb,
                                        toc_titles=p_toc_titles,
                                        options=options,
                                    )
                                    if skip_vis:
                                        stats.skipped_non_body_pages += 1
                                        continue
                                buffered_pages.append(_make_image_fallback_from_pil(pil_fb, pno, geom, warn))
                            finally:
                                pil_fb.close()

                        else:
                            # NATIVE (or clean HYBRID_OCR) page under body_only / mixed book mode
                            if body_only:
                                skip_pre, _ = should_skip_page_before_ocr(
                                    page_index=role_pno,
                                    total_pages=orig_total_pages,
                                    geom=geom,
                                    median_w=median_w,
                                    median_h=median_h,
                                    img_rgb=None,
                                    toc_titles=p_toc_titles,
                                    options=options,
                                )
                                if skip_pre:
                                    stats.skipped_non_body_pages += 1
                                    continue
                            try:
                                page_ir = getattr(sys.modules.get('inkflow_pdf.engine.flowing_converter'), '_parse_native_page_to_ir', _parse_native_page_to_ir)(
                                    fitz_doc,
                                    fitz_page,
                                    pno,
                                    geom,
                                    analysis,
                                    pre,
                                    options,
                                    page_tables,
                                    body_fs,
                                )
                            except Exception as parse_exc:
                                logger.warning("Native parse failed on p%d, degrading to plain text: %s", pno, parse_exc)
                                stats.warnings.append(f"第 {pno + 1} 页版面解析异常（{parse_exc}），已降级为纯文本直出。")
                                page_ir = _parse_plain_fallback_to_ir(fitz_page, pno, geom)
                            buffered_pages.append(page_ir)

                    except FlowingCancelledError:
                        raise
                    except Exception as page_exc:
                        logger.warning("Page %d conversion failed, falling back to page image: %s", pno + 1, page_exc)
                        try:
                            fb_warn = f"第 {pno + 1} 页转换异常（{page_exc}），已自动降级为高清页图嵌入。"
                            with fitz_lock:
                                fp_fb = fitz_doc.load_page(pno)
                                fb_ir = _make_image_fallback_ir(
                                    fp_fb, pno, geom, options.dpi_raster, pre.pdf_bytes, fb_warn
                                )
                            buffered_pages.append(fb_ir)
                        except Exception as fatal_exc:
                            stats.page_errors[pno] = str(fatal_exc)
                            stats.warnings.append(f"第 {pno + 1} 页降级嵌入失败: {fatal_exc}")

                    _emit(
                        pno + 1,
                        total_pages,
                        (pno + 1) / total_pages * 90.0,
                        "flowing",
                        f"已完成第 {pno + 1}/{total_pages} 页",
                    )

                    if (pno + 1) % 15 == 0:
                        pymupdf.TOOLS.store_shrink(100)
                        gc.collect()
            finally:
                if sched_iter is not None and hasattr(sched_iter, "close"):
                    try:
                        sched_iter.close()
                    except Exception:
                        pass
                for rem_ctx in sched_ctx.values():
                    rem_pil = rem_ctx.get("pil_img")
                    if rem_pil is not None:
                        try:
                            rem_pil.close()
                        except Exception:
                            pass
                sched_ctx.clear()

            _check_cancel()
            refined_pages, pass_b_skipped = filter_and_refine_ocr_pages(buffered_pages, pre.meta, options)
            stats.skipped_non_body_pages += pass_b_skipped
            buffered_pages.clear()
            _sync_zones_hf_meta(refined_pages)

            prev_geom = None
            prev_emitted = False
            section_initialized = False

            for page_ir in refined_pages:
                _check_cancel()
                if page_ir.source_kind == "ocr":
                    stats.ocr_pages += 1
                elif page_ir.source_kind == "image_fallback":
                    stats.fallback_pages += 1
                elif page_ir.source_kind == "native":
                    stats.native_pages += 1
                stats.warnings.extend(page_ir.warnings)
                stats.converted_pages += 1

                if not page_ir.blocks:
                    continue

                need_pb = False
                if not section_initialized:
                    _apply_section_geometry(doc.sections[0], page_ir.geometry)
                    section_initialized = True
                else:
                    assert prev_geom is not None
                    if _needs_new_section(prev_geom, page_ir.geometry):
                        new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                        _apply_section_geometry(new_sec, page_ir.geometry)
                        need_pb = False
                    else:
                        suppress_pb = bool(getattr(page_ir, "_suppress_page_break", False))
                        need_pb = prev_emitted and not suppress_pb and not _starts_with_table_cont(page_ir.page_index)

                prev_geom = page_ir.geometry
                emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                prev_emitted = prev_emitted or emitted

            refined_pages.clear()
            _emit(total_pages, total_pages, 100.0, "flowing", f"已完成全部 {total_pages} 页")

        else:
            # Phase 2 (Direct Streaming Path): zero-buffer per-page conversion for native / single-OCR docs
            prev_geom = None
            prev_emitted = False
            section_initialized = False
            first_page_geom: PageGeometry | None = None
            stream_hf_stubs: list[PageIR] = []
            stream_auto_hf_stubs: list[PageIR] = []

            def _record_stream_hf(page_ir: PageIR) -> None:
                zones_cfg = getattr(options, "zones", None)
                if zones_cfg and zones_cfg.enabled:
                    if (
                        zones_cfg.header_policy == ZoneExtractPolicy.SEPARATE
                        or zones_cfg.footer_policy == ZoneExtractPolicy.SEPARATE
                    ):
                        stub = PageIR(
                            page_index=page_ir.page_index,
                            geometry=page_ir.geometry,
                            has_page_header=getattr(page_ir, "has_page_header", True),
                        )
                        if hasattr(page_ir, "_zone_hdr_rec"):
                            setattr(stub, "_zone_hdr_rec", getattr(page_ir, "_zone_hdr_rec"))
                        if hasattr(page_ir, "_zone_ftr_rec"):
                            setattr(stub, "_zone_ftr_rec", getattr(page_ir, "_zone_ftr_rec"))
                        stream_hf_stubs.append(stub)
                    return

                if page_ir.source_kind == "ocr" and (
                    hasattr(page_ir, "_auto_hdr_rec") or hasattr(page_ir, "_auto_ftr_rec")
                ):
                    auto_stub = PageIR(
                        page_index=page_ir.page_index,
                        geometry=page_ir.geometry,
                        source_kind="ocr",
                        page_role=getattr(page_ir, "page_role", "body"),
                        book_role=getattr(page_ir, "book_role", "body"),
                        has_page_header=getattr(page_ir, "has_page_header", True),
                    )
                    setattr(auto_stub, "_auto_hf_checked", True)
                    if hasattr(page_ir, "_auto_hdr_rec"):
                        setattr(auto_stub, "_auto_hdr_rec", getattr(page_ir, "_auto_hdr_rec"))
                    if hasattr(page_ir, "_auto_ftr_rec"):
                        setattr(auto_stub, "_auto_ftr_rec", getattr(page_ir, "_auto_ftr_rec"))
                    stream_auto_hf_stubs.append(auto_stub)

            def _commit_streaming_page(page_ir: PageIR, pno_i: int) -> None:
                nonlocal prev_geom, prev_emitted, section_initialized
                _record_stream_hf(page_ir)
                if not page_ir.blocks:
                    return
                need_pb = False
                if not section_initialized:
                    _apply_section_geometry(doc.sections[0], page_ir.geometry)
                    section_initialized = True
                else:
                    assert prev_geom is not None
                    if _needs_new_section(prev_geom, page_ir.geometry):
                        new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                        _apply_section_geometry(new_sec, page_ir.geometry)
                        need_pb = False
                    else:
                        need_pb = prev_emitted and not _starts_with_table_cont(pno_i)
                prev_geom = page_ir.geometry
                emitted = _write_page_ir_to_doc(
                    doc,
                    page_ir,
                    options,
                    stats,
                    need_page_break_before=need_pb,
                )
                prev_emitted = prev_emitted or emitted

            for pno in range(total_pages):
                _check_cancel()
                fitz_page = fitz_doc.load_page(pno)
                geom = _get_page_geometry(pre, pno, fitz_page)
                if first_page_geom is None:
                    first_page_geom = geom
                analysis = _get_page_analysis(pre, pno)
                page_tables = tables_by_page.get(pno, [])

                # Route by PageType & OCR policy, isolating every single-page exception
                try:
                    if analysis.page_type == PageType.BLANK:
                        stats.blank_pages += 1
                        stats.converted_pages += 1
                        _emit(pno + 1, total_pages, (pno + 1) / total_pages * 100.0, "flowing", f"第 {pno + 1}/{total_pages} 页（空白页）")
                        continue

                    if _should_use_ocr(analysis, options):
                        role_pno_s = (
                            int(getattr(geom, "source_page_index", pno)) if is_subset_doc else pno
                        )
                        page_ir, used_ocr = _process_ocr_page_to_ir(
                            fitz_page,
                            pno,
                            geom,
                            analysis,
                            options,
                            eff_ocr,
                            pre.pdf_bytes,
                            total_pages=orig_total_pages,
                            median_w=median_w,
                            median_h=median_h,
                            toc_titles=toc_titles_by_page.get(pno, []),
                            role_page_index=role_pno_s,
                        )
                        if page_ir.source_kind == "blank_scan":
                            stats.blank_pages += 1
                            stats.converted_pages += 1
                        else:
                            _commit_streaming_page(page_ir, pno)
                            if used_ocr:
                                stats.ocr_pages += 1
                            else:
                                stats.fallback_pages += 1
                            stats.warnings.extend(page_ir.warnings)
                            stats.converted_pages += 1

                    elif _should_image_fallback_directly(analysis, options):
                        warn = (
                            f"第 {pno + 1} 页为{'乱码/缺字库' if analysis.page_type == PageType.GARBLED else '扫描/转曲'}页"
                            "且已关闭 OCR，已降级保留高清页面图像。"
                        )
                        pil_fb = _render_page_rgb(
                            fitz_page, dpi=options.dpi_raster, pdf_bytes=pre.pdf_bytes, page_index=pno
                        )
                        try:
                            if _is_blank_scan_image(pil_fb):
                                stats.blank_pages += 1
                                stats.converted_pages += 1
                            else:
                                page_ir = _make_image_fallback_from_pil(pil_fb, pno, geom, warn)
                                _commit_streaming_page(page_ir, pno)
                                stats.fallback_pages += 1
                                stats.warnings.extend(page_ir.warnings)
                                stats.converted_pages += 1
                        finally:
                            pil_fb.close()

                    else:
                        # NATIVE (or clean HYBRID_OCR) page: parse in memory first so failures never pollute doc
                        try:
                            page_ir = getattr(sys.modules.get('inkflow_pdf.engine.flowing_converter'), '_parse_native_page_to_ir', _parse_native_page_to_ir)(
                                fitz_doc,
                                fitz_page,
                                pno,
                                geom,
                                analysis,
                                pre,
                                options,
                                page_tables,
                                body_fs,
                            )
                        except Exception as parse_exc:
                            logger.warning("Native parse failed on p%d, degrading to plain text: %s", pno, parse_exc)
                            stats.warnings.append(f"第 {pno + 1} 页版面解析异常（{parse_exc}），已降级为纯文本直出。")
                            page_ir = _parse_plain_fallback_to_ir(fitz_page, pno, geom)

                        _commit_streaming_page(page_ir, pno)
                        stats.native_pages += 1
                        stats.warnings.extend(page_ir.warnings)
                        stats.converted_pages += 1

                except FlowingCancelledError:
                    raise
                except Exception as page_exc:
                    # Last-resort isolation: render page as image so main Document stays valid and complete
                    logger.warning("Page %d conversion failed, falling back to page image: %s", pno + 1, page_exc)
                    try:
                        fb_warn = f"第 {pno + 1} 页转换异常（{page_exc}），已自动降级为高清页图嵌入。"
                        fb_ir = _make_image_fallback_ir(
                            fitz_page, pno, geom, options.dpi_raster, pre.pdf_bytes, fb_warn
                        )
                        _commit_streaming_page(fb_ir, pno)
                        stats.fallback_pages += 1
                        stats.warnings.append(fb_warn)
                        stats.converted_pages += 1
                    except Exception as fatal_exc:
                        stats.page_errors[pno] = str(fatal_exc)
                        stats.warnings.append(f"第 {pno + 1} 页降级嵌入失败: {fatal_exc}")

                _emit(
                    pno + 1,
                    total_pages,
                    (pno + 1) / total_pages * 100.0,
                    "flowing",
                    f"已完成第 {pno + 1}/{total_pages} 页",
                )

                # Periodic memory cleanup for large documents (T12 120-page RSS < 100MB delta)
                if (pno + 1) % 15 == 0:
                    pymupdf.TOOLS.store_shrink(100)
                    gc.collect()

            if not section_initialized and first_page_geom is not None:
                _apply_section_geometry(doc.sections[0], first_page_geom)
            if stream_hf_stubs:
                _sync_zones_hf_meta(stream_hf_stubs)
                stream_hf_stubs.clear()
            elif stream_auto_hf_stubs:
                from inkflow_pdf.engine.ocr.smart_hf import refine_multi_page_ocr_hf

                refine_multi_page_ocr_hf(stream_auto_hf_stubs, pre.meta, options)
                stream_auto_hf_stubs.clear()

        # Ensure non-empty body so Word always opens cleanly even on all-blank PDFs
        if not prev_emitted and len(doc.paragraphs) == 0 and len(doc.tables) == 0:
            doc.add_paragraph("")

        stats.elapsed_sec = round(time.perf_counter() - t0, 3)
        return doc, stats
    finally:
        if owned_ocr is not None:
            owned_ocr.close()
        plumber_pool.close()
        try:
            fitz_doc.close()
        except Exception:
            pass
        pymupdf.TOOLS.store_shrink(100)
        gc.collect()
