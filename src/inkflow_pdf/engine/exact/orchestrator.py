"""End-to-end Exact layout conversion coordinator."""

from __future__ import annotations

import gc

import threading

import time

from typing import Any, Callable

import docx

from docx.document import Document as DocxDocument

from docx.enum.section import WD_ORIENT, WD_SECTION

from docx.oxml import OxmlElement

from lxml import etree

from PIL import Image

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
    PageGeometry,
    PreprocessedDoc,
    WORD_MAX_PAGE_PT,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

from inkflow_pdf.engine.ocr import resolve_ocr_backend

from inkflow_pdf.engine.ocr.base import OCRBackend, OCRPageResult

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

from .primitives import (
    PT_TO_TWIPS,
    _DocPrCounter,
    _LazyExactPlumberPool,
    _add_page_break_paragraph,
    _add_zero_height_anchor_paragraph,
    _clamp_twips,
    _configure_section_geometry,
    _emit_progress,
    _rotate_exact_page_geometry_cw,
    logger,
)
from .shapes_media import (
    _attach_anchored_image,
    _encode_smart_image,
    _extract_pixmap_srgb_png,
    _normalize_image_to_srgb_png,
    build_alternate_content_textbox,
)
from .tables_text import (
    _append_fixed_layout_table,
    _bbox_center_in_any,
    _bbox_mostly_covered,
    _compute_neighbor_max_width,
    _detect_page_tables_for_exact,
    _extract_page_style_cues,
    _extract_segments_from_pdf_line,
    _sort_blocks_reading_order,
)
from .ocr_bands import (
    _ExactBlankScanSignal,
    _bbox_outside_zone,
    _embed_page_image_fallback,
    _enhance_scan_image,
    _invoke_ocr_backend,
    _is_band_stable_repeating,
    _is_blank_scan_image,
    _native_band_to_exact_blocks,
    _ocr_result_to_exact_blocks,
    _render_page_rgb,
    _should_use_ocr,
)

# ---------------------------------------------------------------------------
# Main Public Entry Point
# ---------------------------------------------------------------------------


def convert_exact(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr: OCRBackend | None = None,
    on_progress: Callable[..., Any] | None = None,
    cancel_event: threading.Event | None = None,
    *,
    ocr_backend: OCRBackend | None = None,
) -> tuple[DocxDocument, ConvertStats]:
    """Convert a ``PreprocessedDoc`` to a 1:1 visual-fidelity Word ``Document``."""
    t0 = time.perf_counter()
    doc = docx.Document()
    stats = ConvertStats()
    docpr_counter = _DocPrCounter(start=1)
    ocr_unavailable_warned = False
    eff_ocr: OCRBackend | None = ocr_backend if ocr_backend is not None else ocr
    owned_ocr: OCRBackend | None = None

    pdf_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    plumber_pool = _LazyExactPlumberPool(pre.pdf_bytes, recycle_every=12)
    fitz_lock = threading.Lock()
    sched_iter: Any = None
    sched_ctx: dict[int, dict[str, Any]] = {}
    try:
        total_pages = len(pdf_doc)
        stats.total_pages = total_pages
        if total_pages == 0:
            stats.elapsed_sec = round(time.perf_counter() - t0, 3)
            return doc, stats

        analyses_by_idx: dict[int, PageAnalysis] = {}
        for pos, pa in enumerate(pre.page_analyses or []):
            analyses_by_idx[pos] = pa

        ocr_pnos = [
            i
            for i in range(total_pages)
            if _should_use_ocr(analyses_by_idx.get(i), options)[0]
        ]
        if eff_ocr is None and ocr_pnos:
            eff_ocr = resolve_ocr_backend(options, cancel_event=cancel_event)

        geom_list = pre.meta.page_geometries or []
        hf_spec = pre.meta.header_footer
        prev_section_sig: tuple[int, int, bool] | None = None

        zones_cfg = getattr(options, "zones", None)
        zones_enabled = bool(zones_cfg and zones_cfg.enabled)
        exact_hdr_entries: list[dict[str, Any]] = []
        exact_ftr_entries: list[dict[str, Any]] = []
        auto_exact_hf_pages: list[dict[str, Any]] = []

        use_scheduler = (
            len(ocr_pnos) >= 2 and eff_ocr is not None and eff_ocr.is_available()
        )
        sched_pno_set: set[int] = set(ocr_pnos) if use_scheduler else set()
        if use_scheduler:
            assert eff_ocr is not None
            raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
            eff_ocr_dpi = (
                int(getattr(eff_ocr, "preferred_dpi", 300) or 300)
                if raw_opt_dpi == 300
                else raw_opt_dpi
            )
            max_px = int(getattr(eff_ocr, "max_image_dimension", 3600) or 3600)
            task_factories: list[Any] = []
            for o_pno in ocr_pnos:
                def _make_exact_factory(p_idx: int = o_pno) -> Any:
                    def _prep() -> ZonedOCRTaskSpec:
                        with fitz_lock:
                            pg = pdf_doc[p_idx]
                            rgb_im = _render_page_rgb(pg, dpi=eff_ocr_dpi, max_px=max_px)
                            pg_w = float(pg.rect.width)
                            pg_h = float(pg.rect.height)
                        if _is_blank_scan_image(rgb_im):
                            rgb_im.close()
                            raise _ExactBlankScanSignal()
                        work_im = rgb_im
                        try:
                            from inkflow_pdf.engine.ocr.layout_rebuilder import deskew_image

                            deskewed_arr, angle = deskew_image(rgb_im)
                            if abs(angle) >= 0.5 and hasattr(deskewed_arr, "shape"):
                                work_im = Image.fromarray(deskewed_arr)
                        except Exception:
                            pass
                        ocr_in = (
                            _enhance_scan_image(work_im)
                            if getattr(eff_ocr, "needs_stroke_enhancement", False)
                            else work_im
                        )
                        g_o = geom_list[p_idx] if p_idx < len(geom_list) else None
                        src_idx_o = int(getattr(g_o, "source_page_index", p_idx)) if g_o is not None else p_idx
                        is_land_o = bool(g_o.is_landscape) if g_o is not None else (pg_w > pg_h)
                        r_b, r_h, r_f = resolve_page_zones(zones_cfg, src_idx_o, is_landscape=is_land_o)
                        h_rule = detect_image_header_rule(work_im, r_h) if r_h is not None else False
                        sched_ctx[p_idx] = {
                            "rgb_img": rgb_im,
                            "work_img": work_im,
                            "ocr_input_img": ocr_in,
                            "r_body": r_b,
                            "r_hdr": r_h,
                            "r_ftr": r_f,
                            "has_rule": h_rule,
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
                    return _prep
                task_factories.append(_make_exact_factory())

            scheduler = OCRPagePrefetchScheduler(
                eff_ocr,
                task_factories,
                cancel_event=cancel_event,
            )
            sched_iter = iter(scheduler.iter_results())

        for page_idx in range(total_pages):
            if cancel_event is not None and cancel_event.is_set():
                stats.warnings.append("转换已取消")
                break

            with fitz_lock:
                page = pdf_doc[page_idx]
            pa = analyses_by_idx.get(page_idx)
            geom = geom_list[page_idx] if page_idx < len(geom_list) else None
            src_page_idx = int(getattr(geom, "source_page_index", page_idx)) if geom is not None else page_idx

            raw_w_pt = float(geom.width_pt) if geom is not None and geom.width_pt > 0 else float(page.rect.width)
            raw_h_pt = float(geom.height_pt) if geom is not None and geom.height_pt > 0 else float(page.rect.height)

            coord_scale = 1.0
            if raw_w_pt > WORD_MAX_PAGE_PT or raw_h_pt > WORD_MAX_PAGE_PT:
                coord_scale = min(
                    WORD_MAX_PAGE_PT / max(raw_w_pt, 1.0),
                    WORD_MAX_PAGE_PT / max(raw_h_pt, 1.0),
                )
            eff_w_pt = max(7.2, min(WORD_MAX_PAGE_PT, raw_w_pt * coord_scale))
            eff_h_pt = max(7.2, min(WORD_MAX_PAGE_PT, raw_h_pt * coord_scale))
            eff_w_twips = _clamp_twips(int(round(eff_w_pt * PT_TO_TWIPS)))
            eff_h_twips = _clamp_twips(int(round(eff_h_pt * PT_TO_TWIPS)))
            eff_land = eff_w_twips > eff_h_twips

            r_body, r_hdr, r_ftr = resolve_page_zones(
                zones_cfg, src_page_idx, is_landscape=eff_land
            )
            pt_body = zone_to_page_pt_bbox(r_body, page.rect)
            pt_hdr = zone_to_page_pt_bbox(r_hdr, page.rect)
            pt_ftr = zone_to_page_pt_bbox(r_ftr, page.rect)

            page_owns_section = False
            page_brk_p: etree._Element | None = None
            if page_idx == 0:
                prev_section_sig = _configure_section_geometry(
                    doc.sections[0], eff_w_pt, eff_h_pt, geom
                )
                page_owns_section = True
            else:
                assert prev_section_sig is not None
                dims_changed = (
                    abs(eff_w_twips - prev_section_sig[0]) > 20
                    or abs(eff_h_twips - prev_section_sig[1]) > 20
                    or eff_land != prev_section_sig[2]
                )
                if dims_changed:
                    new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                    prev_section_sig = _configure_section_geometry(
                        new_sec, eff_w_pt, eff_h_pt, geom
                    )
                    page_owns_section = True
                else:
                    page_brk_p = _add_page_break_paragraph(doc)

            anchor_p = _add_zero_height_anchor_paragraph(doc)
            z_base = 251658240

            try:
                # ---- Case 1: Blank page ----
                if pa is not None and pa.page_type == PageType.BLANK:
                    stats.blank_pages += 1
                    stats.converted_pages += 1
                    _emit_progress(
                        on_progress,
                        page_idx + 1,
                        total_pages,
                        "exact",
                        f"已处理第 {page_idx + 1}/{total_pages} 页（空白页）",
                    )
                    continue

                use_ocr, is_hybrid_reuse = _should_use_ocr(pa, options)

                # ---- Case 2: Scanned / Garbled / Force-OCR page ----
                if use_ocr or (
                    options.ocr_mode == OCRMode.OFF
                    and pa is not None
                    and pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT)
                ):
                    if use_ocr and eff_ocr is not None and eff_ocr.is_available():
                        try:
                            from inkflow_pdf.engine.ocr.layout_rebuilder import (
                                _canonical_body_font_size,
                                _snap_body_font_size,
                                deskew_image,
                            )
                        except Exception:
                            _canonical_body_font_size = lambda x: x  # noqa: E731
                            _snap_body_font_size = lambda r, m, c: r  # noqa: E731
                            deskew_image = None  # type: ignore[assignment]

                        rgb_img: Any = None
                        work_img: Any = None
                        ocr_input_img: Any = None
                        has_rule_hint = False
                        hdr_res: OCRPageResult | None = None
                        ftr_res: OCRPageResult | None = None
                        try:
                            if use_scheduler and page_idx in sched_pno_set and sched_iter is not None:
                                sched_out = next(sched_iter)
                                ctx = sched_ctx.pop(page_idx, {})
                                rgb_img = ctx.get("rgb_img")
                                work_img = ctx.get("work_img") or rgb_img
                                ocr_input_img = ctx.get("ocr_input_img") or work_img
                                has_rule_hint = bool(ctx.get("has_rule", False))
                                if isinstance(sched_out.error, _ExactBlankScanSignal):
                                    stats.blank_pages += 1
                                    stats.converted_pages += 1
                                    _emit_progress(
                                        on_progress,
                                        page_idx + 1,
                                        total_pages,
                                        "exact",
                                        f"已处理第 {page_idx + 1}/{total_pages} 页（空白扫描页）",
                                    )
                                    continue
                                if sched_out.error is not None:
                                    raise sched_out.error
                                ocr_res = sched_out.body_result
                                hdr_res = sched_out.header_result
                                ftr_res = sched_out.footer_result
                            else:
                                raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
                                eff_ocr_dpi = (
                                    int(getattr(eff_ocr, "preferred_dpi", 300) or 300)
                                    if raw_opt_dpi == 300
                                    else raw_opt_dpi
                                )
                                max_px = int(getattr(eff_ocr, "max_image_dimension", 3600) or 3600)
                                rgb_img = _render_page_rgb(page, dpi=eff_ocr_dpi, max_px=max_px)
                                if _is_blank_scan_image(rgb_img):
                                    stats.blank_pages += 1
                                    stats.converted_pages += 1
                                    _emit_progress(
                                        on_progress,
                                        page_idx + 1,
                                        total_pages,
                                        "exact",
                                        f"已处理第 {page_idx + 1}/{total_pages} 页（空白扫描页）",
                                    )
                                    continue

                                work_img = rgb_img
                                if deskew_image is not None:
                                    try:
                                        deskewed_arr, angle = deskew_image(rgb_img)
                                        if abs(angle) >= 0.5 and hasattr(deskewed_arr, "shape"):
                                            work_img = Image.fromarray(deskewed_arr)
                                    except Exception:
                                        pass

                                if getattr(eff_ocr, "needs_stroke_enhancement", False):
                                    ocr_input_img = _enhance_scan_image(work_img)
                                else:
                                    ocr_input_img = work_img

                                if r_body is not None:
                                    has_rule_hint = (
                                        detect_image_header_rule(work_img, r_hdr)
                                        if r_hdr is not None
                                        else False
                                    )
                                    ocr_res, hdr_res, ftr_res = recognize_zoned_page(
                                        eff_ocr,
                                        ocr_input_img,
                                        r_body,
                                        r_hdr,
                                        r_ftr,
                                        lang_hint=options.ocr_lang,
                                    )
                                else:
                                    ocr_res = _invoke_ocr_backend(eff_ocr, ocr_input_img, options.ocr_lang)

                            for res_w in (ocr_res, hdr_res, ftr_res):
                                if res_w is not None and res_w.warnings:
                                    stats.warnings.extend(res_w.warnings)

                            has_band_text = (
                                (hdr_res is not None and not hdr_res.is_empty)
                                or (ftr_res is not None and not ftr_res.is_empty)
                            )
                            if not ocr_res.is_empty or has_band_text:
                                orient_deg = int(getattr(ocr_res, "orientation_deg", 0) or 0)
                                if orient_deg in (90, 270):
                                    eff_w_pt, eff_h_pt = eff_h_pt, eff_w_pt
                                    eff_geom = _rotate_exact_page_geometry_cw(geom, orient_deg)
                                    eff_w_twips = _clamp_twips(int(round(eff_w_pt * PT_TO_TWIPS)))
                                    eff_h_twips = _clamp_twips(int(round(eff_h_pt * PT_TO_TWIPS)))
                                    eff_land = eff_w_twips > eff_h_twips
                                    if page_owns_section:
                                        prev_section_sig = _configure_section_geometry(
                                            doc.sections[-1], eff_w_pt, eff_h_pt, eff_geom
                                        )
                                    else:
                                        assert prev_section_sig is not None
                                        if (
                                            abs(eff_w_twips - prev_section_sig[0]) > 20
                                            or abs(eff_h_twips - prev_section_sig[1]) > 20
                                            or eff_land != prev_section_sig[2]
                                        ):
                                            body_el = doc._body._body
                                            if page_brk_p is not None and page_brk_p.getparent() is body_el:
                                                body_el.remove(page_brk_p)
                                            if anchor_p.getparent() is body_el:
                                                body_el.remove(anchor_p)
                                            new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                                            prev_section_sig = _configure_section_geometry(
                                                new_sec, eff_w_pt, eff_h_pt, eff_geom
                                            )
                                            anchor_p = _add_zero_height_anchor_paragraph(doc)

                                fb_w = work_img.width if work_img is not None else 1
                                fb_h = work_img.height if work_img is not None else 1
                                body_ocr_res = ocr_res
                                auto_hdr_rec = None
                                auto_ftr_rec = None
                                auto_hdr_cand_info = None
                                auto_ftr_cand_info = None
                                if (
                                    not zones_enabled
                                    and r_hdr is None
                                    and r_ftr is None
                                    and options.hf_mode != HeaderFooterMode.KEEP_BODY
                                ):
                                    from inkflow_pdf.engine.ocr.smart_hf import split_exact_ocr_smart_hf

                                    (
                                        body_ocr_res,
                                        auto_hdr_rec,
                                        auto_ftr_rec,
                                        auto_hdr_cand_info,
                                        auto_ftr_cand_info,
                                    ) = split_exact_ocr_smart_hf(
                                        ocr_res,
                                        eff_w_pt,
                                        eff_h_pt,
                                        img_rgb=work_img,
                                        page_index=page_idx,
                                        source_page_index=src_page_idx,
                                        geom=geom,
                                    )

                                ocr_blocks = _ocr_result_to_exact_blocks(
                                    body_ocr_res,
                                    eff_w_pt,
                                    eff_h_pt,
                                    fb_w,
                                    fb_h,
                                    canonical_fn=_canonical_body_font_size,
                                    snap_fn=_snap_body_font_size,
                                )

                                hdr_cand_lines = auto_hdr_cand_info[1] if auto_hdr_cand_info is not None else set()
                                ftr_cand_lines = auto_ftr_cand_info[1] if auto_ftr_cand_info is not None else set()
                                hdr_cand_runs: list[etree._Element] = []
                                ftr_cand_runs: list[etree._Element] = []

                                ocr_obstacles = [b["bbox"] for b in ocr_blocks]
                                for b_i, blk in enumerate(
                                    _sort_blocks_reading_order(ocr_blocks, eff_w_pt)
                                ):
                                    bx0, by0, bx1, by1 = blk["bbox"]
                                    max_w = _compute_neighbor_max_width(
                                        bx0, by0, bx1, by1, ocr_obstacles, eff_w_pt
                                    )
                                    tb = build_alternate_content_textbox(
                                        x_pt=bx0,
                                        y_pt=by0,
                                        w_pt=max(20.0, bx1 - bx0),
                                        h_pt=max(10.0, by1 - by0),
                                        paragraphs=blk["lines"],
                                        docpr_id=docpr_counter.next(),
                                        z_order=z_base + b_i,
                                        prefer_cjk=options.cjk_font,
                                        page_w_pt=eff_w_pt,
                                        page_h_pt=eff_h_pt,
                                        max_w_pt=max_w,
                                    )
                                    run_el = OxmlElement("w:r")
                                    run_el.append(tb)
                                    anchor_p.append(run_el)
                                    blk_li = blk.get("_line_idx")
                                    if blk_li in hdr_cand_lines:
                                        hdr_cand_runs.append(run_el)
                                    if blk_li in ftr_cand_lines:
                                        ftr_cand_runs.append(run_el)

                                if (
                                    not zones_enabled
                                    and r_hdr is None
                                    and r_ftr is None
                                    and options.hf_mode != HeaderFooterMode.KEEP_BODY
                                ):
                                    auto_exact_hf_pages.append(
                                        {
                                            "page_index": page_idx,
                                            "hdr_rec": auto_hdr_rec,
                                            "ftr_rec": auto_ftr_rec,
                                            "hdr_cand": auto_hdr_cand_info[0] if auto_hdr_cand_info else None,
                                            "hdr_runs": hdr_cand_runs,
                                            "ftr_cand": auto_ftr_cand_info[0] if auto_ftr_cand_info else None,
                                            "ftr_runs": ftr_cand_runs,
                                        }
                                    )

                                eff_rect = pymupdf.Rect(0.0, 0.0, eff_w_pt, eff_h_pt)
                                if r_hdr is not None:
                                    band_pt_h = zone_to_page_pt_bbox(r_hdr, eff_rect)
                                    rec_h = (
                                        extract_ocr_band_record(
                                            hdr_res,
                                            band_pt_h,
                                            eff_w_pt,
                                            eff_h_pt,
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                            has_rule=has_rule_hint,
                                        )
                                        if hdr_res is not None
                                        else ExtractedBandRecord(
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                            text="",
                                            has_rule=has_rule_hint,
                                        )
                                    )
                                    hdr_blocks = _ocr_result_to_exact_blocks(
                                        hdr_res,
                                        eff_w_pt,
                                        eff_h_pt,
                                        fb_w,
                                        fb_h,
                                        canonical_fn=_canonical_body_font_size,
                                        snap_fn=_snap_body_font_size,
                                    )
                                    exact_hdr_entries.append(
                                        {
                                            "page_index": page_idx,
                                            "anchor_p": anchor_p,
                                            "rec": rec_h,
                                            "blocks": hdr_blocks,
                                            "eff_w_pt": eff_w_pt,
                                            "eff_h_pt": eff_h_pt,
                                            "obstacles": ocr_obstacles,
                                        }
                                    )

                                if r_ftr is not None:
                                    band_pt_f = zone_to_page_pt_bbox(r_ftr, eff_rect)
                                    rec_f = (
                                        extract_ocr_band_record(
                                            ftr_res,
                                            band_pt_f,
                                            eff_w_pt,
                                            eff_h_pt,
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                        )
                                        if ftr_res is not None
                                        else ExtractedBandRecord(
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                            text="",
                                        )
                                    )
                                    ftr_blocks = _ocr_result_to_exact_blocks(
                                        ftr_res,
                                        eff_w_pt,
                                        eff_h_pt,
                                        fb_w,
                                        fb_h,
                                        canonical_fn=_canonical_body_font_size,
                                        snap_fn=_snap_body_font_size,
                                    )
                                    exact_ftr_entries.append(
                                        {
                                            "page_index": page_idx,
                                            "anchor_p": anchor_p,
                                            "rec": rec_f,
                                            "blocks": ftr_blocks,
                                            "eff_w_pt": eff_w_pt,
                                            "eff_h_pt": eff_h_pt,
                                            "obstacles": ocr_obstacles,
                                        }
                                    )

                                stats.ocr_pages += 1
                                stats.converted_pages += 1
                            else:
                                if _embed_page_image_fallback(
                                    doc,
                                    anchor_p,
                                    page,
                                    dpi=options.dpi_raster,
                                    eff_w_pt=eff_w_pt,
                                    eff_h_pt=eff_h_pt,
                                    docpr_counter=docpr_counter,
                                    page_idx=page_idx,
                                    pre_rendered=rgb_img,
                                ):
                                    stats.images_embedded += 1
                                stats.fallback_pages += 1
                                stats.converted_pages += 1
                                stats.warnings.append(
                                    f"第 {page_idx + 1} 页 OCR 未检出文字，已保留高清页面图像。"
                                )
                        finally:
                            if ocr_input_img is not None and ocr_input_img is not work_img and hasattr(ocr_input_img, "close"):
                                ocr_input_img.close()
                            if work_img is not None and work_img is not rgb_img and hasattr(work_img, "close"):
                                work_img.close()
                            if rgb_img is not None and hasattr(rgb_img, "close"):
                                rgb_img.close()
                    else:
                        if use_ocr and not ocr_unavailable_warned:
                            reason = (
                                eff_ocr.unavailable_reason()
                                if eff_ocr is not None
                                else "离线 OCR 不可用，已降级保留页面图像。"
                            )
                            if reason:
                                stats.warnings.append(reason)
                            ocr_unavailable_warned = True
                        if _embed_page_image_fallback(
                            doc,
                            anchor_p,
                            page,
                            dpi=options.dpi_raster,
                            eff_w_pt=eff_w_pt,
                            eff_h_pt=eff_h_pt,
                            docpr_counter=docpr_counter,
                            page_idx=page_idx,
                        ):
                            stats.images_embedded += 1
                        stats.fallback_pages += 1
                        stats.converted_pages += 1

                    _emit_progress(
                        on_progress,
                        page_idx + 1,
                        total_pages,
                        "exact",
                        f"已完成第 {page_idx + 1}/{total_pages} 页（OCR/图像精准还原）",
                    )
                    continue

                # ---- Case 3: Native / Hybrid-Reuse Exact Page ----
                # 3a. Embed rasterized dense-vector regions behind text
                page_area = max(1.0, page.rect.width * page.rect.height)
                raster_bboxes: list[BBox] = []
                if options.keep_images:
                    for reg in pre.meta.rasterized_regions.get(page_idx, []):
                        if _bbox_outside_zone(reg.bbox, pt_body, page_area):
                            continue
                        rx0, ry0, rx1, ry1 = reg.bbox
                        rw_pt = (rx1 - rx0) * coord_scale
                        rh_pt = (ry1 - ry0) * coord_scale
                        norm = _normalize_image_to_srgb_png(
                            reg.png_bytes, disp_w_pt=rw_pt, disp_h_pt=rh_pt
                        )
                        if norm is None:
                            continue
                        img_b, _, _ = norm
                        ok = _attach_anchored_image(
                            doc,
                            anchor_p,
                            img_b,
                            x_pt=rx0 * coord_scale,
                            y_pt=ry0 * coord_scale,
                            w_pt=rw_pt,
                            h_pt=rh_pt,
                            docpr_counter=docpr_counter,
                            behind_doc=True,
                            z_order=251656192,
                            name=f"VectorRegion_P{page_idx + 1}",
                        )
                        if ok:
                            stats.images_embedded += 1
                            raster_bboxes.append(reg.bbox)

                # 3b. Extract and position PDF images (smart 240 DPI downsampling + sRGB PNG/JPEG)
                if options.keep_images and not is_hybrid_reuse:
                    smask_by_xref: dict[int, int] = {}
                    image_placements: list[tuple[int, pymupdf.Rect]] = []
                    seen_xref_lookup: set[int] = set()
                    for img_tuple in page.get_images(full=True):
                        if not img_tuple:
                            continue
                        xref_i = int(img_tuple[0] or 0)
                        if len(img_tuple) >= 2:
                            smask_by_xref[xref_i] = int(img_tuple[1] or 0)
                        if xref_i <= 0:
                            continue
                        w_px = int(img_tuple[2] or 0) if len(img_tuple) > 2 else 0
                        h_px = int(img_tuple[3] or 0) if len(img_tuple) > 3 else 0
                        if w_px * h_px > 2_000_000:
                            try:
                                ir_fast = page.get_image_bbox(img_tuple)
                                if not ir_fast.is_infinite and not ir_fast.is_empty:
                                    image_placements.append((xref_i, pymupdf.Rect(ir_fast)))
                                    continue
                            except Exception:
                                pass
                        if xref_i not in seen_xref_lookup:
                            seen_xref_lookup.add(xref_i)
                            try:
                                for ir in page.get_image_rects(xref_i):
                                    image_placements.append((xref_i, pymupdf.Rect(ir)))
                            except Exception:
                                pass

                    if not image_placements:
                        # Fallback for inline BI..EI images without XObject xref (no stream hashing!)
                        try:
                            for info in page.get_image_info(hashes=False, xrefs=False) or ():
                                ib = info.get("bbox")
                                if ib and len(ib) == 4:
                                    image_placements.append((0, pymupdf.Rect(ib)))
                        except Exception:
                            pass

                    seen_img_keys: set[tuple[int, int, int, int, int]] = set()
                    for xref, ir_rect in image_placements:
                        ix0, iy0, ix1, iy1 = float(ir_rect.x0), float(ir_rect.y0), float(ir_rect.x1), float(ir_rect.y1)
                        cx0 = max(page.rect.x0, ix0)
                        cy0 = max(page.rect.y0, iy0)
                        cx1 = min(page.rect.x1, ix1)
                        cy1 = min(page.rect.y1, iy1)
                        iw, ih = cx1 - cx0, cy1 - cy0
                        if iw < 4.0 or ih < 4.0:
                            continue
                        if _bbox_outside_zone((cx0, cy0, cx1, cy1), pt_body, page_area):
                            continue
                        if any(_bbox_mostly_covered((cx0, cy0, cx1, cy1), rb) for rb in raster_bboxes):
                            continue
                        key = (xref, int(round(cx0)), int(round(cy0)), int(round(cx1)), int(round(cy1)))
                        if key in seen_img_keys:
                            continue
                        seen_img_keys.add(key)

                        disp_w_pt = iw * coord_scale
                        disp_h_pt = ih * coord_scale
                        extracted: tuple[bytes, int, int] | None = None
                        if xref > 0:
                            extracted = _extract_pixmap_srgb_png(
                                pdf_doc,
                                xref,
                                smask=smask_by_xref.get(xref, 0),
                                disp_w_pt=disp_w_pt,
                                disp_h_pt=disp_h_pt,
                            )
                        if extracted is None:
                            try:
                                clip_rect = pymupdf.Rect(cx0, cy0, cx1, cy1)
                                cpix = page.get_pixmap(
                                    clip=clip_rect,
                                    dpi=min(200, options.dpi_raster),
                                    alpha=False,
                                    colorspace=pymupdf.csRGB,
                                )
                                pil_c = Image.frombytes("RGB", (cpix.width, cpix.height), cpix.samples)
                                extracted = _encode_smart_image(
                                    pil_c,
                                    disp_w_pt=disp_w_pt,
                                    disp_h_pt=disp_h_pt,
                                )
                            except Exception:
                                extracted = None
                        if extracted is None:
                            continue

                        img_bytes, _, _ = extracted
                        behind = (iw * ih) / page_area > 0.65
                        ok = _attach_anchored_image(
                            doc,
                            anchor_p,
                            img_bytes,
                            x_pt=(cx0 - page.rect.x0) * coord_scale,
                            y_pt=(cy0 - page.rect.y0) * coord_scale,
                            w_pt=disp_w_pt,
                            h_pt=disp_h_pt,
                            docpr_counter=docpr_counter,
                            behind_doc=behind,
                            z_order=251657216,
                            name=f"Image_P{page_idx + 1}_{xref}",
                        )
                        if ok:
                            stats.images_embedded += 1

                # 3c. Detect tables on this page reusing shared pdf_doc & lazy plumber_pool
                page_tables = sorted(
                    _detect_page_tables_for_exact(
                        pre.pdf_bytes,
                        pdf_doc,
                        plumber_pool,
                        page,
                        page_idx,
                        options,
                        clip_bbox=pt_body,
                    ),
                    key=lambda t: (t.bbox[1], t.bbox[0]),
                )
                valid_tables = [t for t in page_tables if t.rows > 0 and t.cols > 0]
                table_bboxes: list[BBox] = [t.bbox for t in valid_tables]

                # 3d. Extract native text blocks strictly clipped to page.rect (without decoding bitmaps!)
                hf_exclude_bboxes: list[BBox] = []
                if pt_body is None and options.hf_mode in (HeaderFooterMode.NATIVE, HeaderFooterMode.IGNORE):
                    hf_exclude_bboxes.extend(hf_spec.header_bboxes_by_page.get(page_idx, []))
                    hf_exclude_bboxes.extend(hf_spec.footer_bboxes_by_page.get(page_idx, []))

                highlight_rects, strike_rects, underline_rects, horiz_rules = _extract_page_style_cues(
                    page,
                    table_bboxes,
                    body_clip_bbox=pt_body,
                )

                text_flags = (
                    (
                        pymupdf.TEXT_PRESERVE_WHITESPACE
                        | pymupdf.TEXT_PRESERVE_LIGATURES
                        | pymupdf.TEXT_MEDIABOX_CLIP
                    )
                    & ~pymupdf.TEXT_PRESERVE_IMAGES
                )
                text_clip = page.rect
                text_dict = (
                    page.get_text("dict", clip=text_clip, flags=text_flags)
                    if not text_clip.is_empty
                    else {"blocks": []}
                )
                raw_blocks = text_dict.get("blocks", [])

                positioned_blocks: list[dict[str, Any]] = []
                for blk in raw_blocks:
                    if blk.get("type", 0) != 0:
                        continue

                    # Coalesce vertically overlapping lines on the same visual row first so raised
                    # superscripts / lowered subscripts split into separate PyMuPDF line dicts
                    # reunite with their baseline host spans before rich-style & gap analysis!
                    filtered_lines: list[dict[str, Any]] = []
                    for line in blk.get("lines", []):
                        lb = line.get("bbox")
                        if not lb or len(lb) != 4:
                            continue
                        raw_spans = list(line.get("spans", []))
                        if pt_body is not None:
                            kept_spans = []
                            for sp in raw_spans:
                                sb = sp.get("bbox")
                                if sb and len(sb) == 4:
                                    scx = (float(sb[0]) + float(sb[2])) * 0.5
                                    scy = (float(sb[1]) + float(sb[3])) * 0.5
                                    if (
                                        (pt_body[0] - 0.5) <= scx <= (pt_body[2] + 0.5)
                                        and (pt_body[1] - 0.5) <= scy <= (pt_body[3] + 0.5)
                                    ):
                                        kept_spans.append(sp)
                            if not kept_spans:
                                continue
                            raw_spans = kept_spans
                            lb_tuple: BBox = (
                                min(float(s["bbox"][0]) for s in raw_spans),
                                min(float(s["bbox"][1]) for s in raw_spans),
                                max(float(s["bbox"][2]) for s in raw_spans),
                                max(float(s["bbox"][3]) for s in raw_spans),
                            )
                        else:
                            lb_tuple = (float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3]))
                        if table_bboxes and _bbox_center_in_any(lb_tuple, table_bboxes, pad=1.5):
                            continue
                        if hf_exclude_bboxes and _bbox_center_in_any(lb_tuple, hf_exclude_bboxes, pad=2.0):
                            continue
                        filtered_lines.append({"bbox": lb_tuple, "spans": raw_spans})

                    filtered_lines.sort(key=lambda it: ((it["bbox"][1] + it["bbox"][3]) * 0.5, it["bbox"][0]))
                    visual_lines: list[dict[str, Any]] = []
                    for fl in filtered_lines:
                        if not visual_lines:
                            visual_lines.append(fl)
                            continue
                        prev_vl = visual_lines[-1]
                        pa_b = prev_vl["bbox"]
                        cb_b = fl["bbox"]
                        ov_y = min(pa_b[3], cb_b[3]) - max(pa_b[1], cb_b[1])
                        min_lh = max(1.0, min(pa_b[3] - pa_b[1], cb_b[3] - cb_b[1]))
                        max_lh = max(1.0, max(pa_b[3] - pa_b[1], cb_b[3] - cb_b[1]))
                        cy_diff = abs(((pa_b[1] + pa_b[3]) - (cb_b[1] + cb_b[3])) * 0.5)
                        if ov_y >= min_lh * 0.40 or cy_diff <= max_lh * 0.42:
                            prev_vl["spans"].extend(fl["spans"])
                            prev_vl["bbox"] = (
                                min(pa_b[0], cb_b[0]),
                                min(pa_b[1], cb_b[1]),
                                max(pa_b[2], cb_b[2]),
                                max(pa_b[3], cb_b[3]),
                            )
                        else:
                            visual_lines.append(fl)

                    blk_segments: list[tuple[dict[str, Any], bool]] = []
                    for vline in visual_lines:
                        segs, was_split = _extract_segments_from_pdf_line(
                            vline,
                            coord_scale=coord_scale,
                            highlight_rects=highlight_rects,
                            strike_rects=strike_rects,
                            underline_rects=underline_rects,
                            horiz_rules=horiz_rules,
                        )
                        for seg in segs:
                            blk_segments.append((seg, was_split))

                    if not blk_segments:
                        continue

                    # Check if this PyMuPDF block contains side-by-side column segments on the same Y band
                    has_horiz_split = any(ws for _, ws in blk_segments)
                    if not has_horiz_split and len(blk_segments) >= 2:
                        for idx_s in range(len(blk_segments) - 1):
                            sa = blk_segments[idx_s][0]["bbox"]
                            sb = blk_segments[idx_s + 1][0]["bbox"]
                            ov_y = min(sa[3], sb[3]) - max(sa[1], sb[1])
                            min_sh = max(1.0, min(sa[3] - sa[1], sb[3] - sb[1]))
                            xgap = max(sb[0] - sa[2], sa[0] - sb[2])
                            ref_fs = max(blk_segments[idx_s][0]["raw_fs"], blk_segments[idx_s + 1][0]["raw_fs"])
                            if ov_y >= min_sh * 0.50 and xgap > 2.0 * ref_fs:
                                has_horiz_split = True
                                break

                    if has_horiz_split:
                        # Emit each horizontally separated segment as its own independent positioned textbox
                        for seg, _ in blk_segments:
                            sx0, sy0, sx1, sy1 = seg["bbox"]
                            if sx1 <= sx0 or sy1 <= sy0:
                                continue
                            positioned_blocks.append(
                                {
                                    "bbox": (
                                        (sx0 - page.rect.x0) * coord_scale,
                                        (sy0 - page.rect.y0) * coord_scale,
                                        (sx1 - page.rect.x0) * coord_scale,
                                        (sy1 - page.rect.y0) * coord_scale,
                                    ),
                                    "lines": [seg["spans"]],
                                }
                            )
                    else:
                        segs_only = [s for s, _ in blk_segments]
                        lx0_min = min(s["bbox"][0] for s in segs_only)
                        ly0_min = min(s["bbox"][1] for s in segs_only)
                        lx1_max = max(s["bbox"][2] for s in segs_only)
                        ly1_max = max(s["bbox"][3] for s in segs_only)
                        if lx1_max <= lx0_min or ly1_max <= ly0_min:
                            continue

                        line_entries: list[Any] = []
                        for idx_l, s in enumerate(segs_only):
                            indent_pt = max(0.0, (s["bbox"][0] - lx0_min) * coord_scale)
                            ls_pt: float | None = None
                            if idx_l + 1 < len(segs_only):
                                step_pt = (segs_only[idx_l + 1]["bbox"][1] - s["bbox"][1]) * coord_scale
                                if 6.0 <= step_pt <= s["raw_fs"] * coord_scale * 2.4:
                                    ls_pt = step_pt
                            if indent_pt >= 3.0 or ls_pt is not None:
                                line_entries.append(
                                    {
                                        "spans": s["spans"],
                                        "left_indent_pt": indent_pt if indent_pt <= 60.0 else 0.0,
                                        "line_spacing_pt": ls_pt,
                                    }
                                )
                            else:
                                line_entries.append(s["spans"])

                        positioned_blocks.append(
                            {
                                "bbox": (
                                    (lx0_min - page.rect.x0) * coord_scale,
                                    (ly0_min - page.rect.y0) * coord_scale,
                                    (lx1_max - page.rect.x0) * coord_scale,
                                    (ly1_max - page.rect.y0) * coord_scale,
                                ),
                                "lines": line_entries,
                            }
                        )

                ordered_blocks = _sort_blocks_reading_order(positioned_blocks, eff_w_pt)
                scaled_table_bboxes: list[BBox] = [
                    (
                        (tb[0] - page.rect.x0) * coord_scale,
                        (tb[1] - page.rect.y0) * coord_scale,
                        (tb[2] - page.rect.x0) * coord_scale,
                        (tb[3] - page.rect.y0) * coord_scale,
                    )
                    for tb in table_bboxes
                ]
                all_obstacles: list[BBox] = [b["bbox"] for b in ordered_blocks] + scaled_table_bboxes

                def _emit_tb_into(target_p: etree._Element, blk: dict[str, Any], idx_z: int) -> None:
                    bx0, by0, bx1, by1 = blk["bbox"]
                    max_w = _compute_neighbor_max_width(bx0, by0, bx1, by1, all_obstacles, eff_w_pt)
                    alt_tb = build_alternate_content_textbox(
                        x_pt=bx0,
                        y_pt=by0,
                        w_pt=max(16.0, bx1 - bx0),
                        h_pt=max(10.0, by1 - by0),
                        paragraphs=blk["lines"],
                        docpr_id=docpr_counter.next(),
                        z_order=z_base + idx_z,
                        prefer_cjk=options.cjk_font,
                        page_w_pt=eff_w_pt,
                        page_h_pt=eff_h_pt,
                        max_w_pt=max_w,
                    )
                    run_el = OxmlElement("w:r")
                    run_el.append(alt_tb)
                    target_p.append(run_el)

                # 3e. Interleave textboxes and top-level fixed-layout tables in Y reading order
                if not valid_tables:
                    for b_i, blk in enumerate(ordered_blocks):
                        _emit_tb_into(anchor_p, blk, b_i)
                else:
                    cur_anchor_p = anchor_p
                    remaining = list(ordered_blocks)
                    z_seq = 0
                    for tbl in valid_tables:
                        tbl_y_scaled = (tbl.bbox[1] - page.rect.y0) * coord_scale
                        before_tbl = [b for b in remaining if b["bbox"][1] <= tbl_y_scaled + 2.0]
                        remaining = [b for b in remaining if b["bbox"][1] > tbl_y_scaled + 2.0]
                        for blk in before_tbl:
                            _emit_tb_into(cur_anchor_p, blk, z_seq)
                            z_seq += 1
                        next_anchor = _append_fixed_layout_table(
                            doc,
                            tbl,
                            coord_scale=coord_scale,
                            prefer_cjk=options.cjk_font,
                        )
                        if next_anchor is not None:
                            stats.tables_detected += 1
                            cur_anchor_p = next_anchor
                    for blk in remaining:
                        _emit_tb_into(cur_anchor_p, blk, z_seq)
                        z_seq += 1

                if pt_hdr is not None:
                    rec_h = extract_native_band_record(
                        page,
                        pt_hdr,
                        page_index=page_idx,
                        source_page_index=src_page_idx,
                        is_header=True,
                    )
                    hdr_blocks = _native_band_to_exact_blocks(rec_h, page.rect, coord_scale)
                    exact_hdr_entries.append(
                        {
                            "page_index": page_idx,
                            "anchor_p": anchor_p,
                            "rec": rec_h,
                            "blocks": hdr_blocks,
                            "eff_w_pt": eff_w_pt,
                            "eff_h_pt": eff_h_pt,
                            "obstacles": all_obstacles,
                        }
                    )

                if pt_ftr is not None:
                    rec_f = extract_native_band_record(
                        page,
                        pt_ftr,
                        page_index=page_idx,
                        source_page_index=src_page_idx,
                        is_header=False,
                    )
                    ftr_blocks = _native_band_to_exact_blocks(rec_f, page.rect, coord_scale)
                    exact_ftr_entries.append(
                        {
                            "page_index": page_idx,
                            "anchor_p": anchor_p,
                            "rec": rec_f,
                            "blocks": ftr_blocks,
                            "eff_w_pt": eff_w_pt,
                            "eff_h_pt": eff_h_pt,
                            "obstacles": all_obstacles,
                        }
                    )

                stats.native_pages += 1
                stats.converted_pages += 1

            except Exception as page_exc:
                logger.warning("Exact conversion error on page %d: %s", page_idx + 1, page_exc)
                stats.page_errors[page_idx] = str(page_exc)
                stats.warnings.append(f"第 {page_idx + 1} 页精准转换异常，已降级保留页面图像: {page_exc}")
                try:
                    if _embed_page_image_fallback(
                        doc,
                        anchor_p,
                        page,
                        dpi=options.dpi_raster,
                        eff_w_pt=eff_w_pt,
                        eff_h_pt=eff_h_pt,
                        docpr_counter=docpr_counter,
                        page_idx=page_idx,
                    ):
                        stats.images_embedded += 1
                    stats.fallback_pages += 1
                    stats.converted_pages += 1
                except Exception:
                    pass

            if (page_idx + 1) % 20 == 0:
                pymupdf.TOOLS.store_shrink(100)
                gc.collect()

            _emit_progress(
                on_progress,
                page_idx + 1,
                total_pages,
                "exact",
                f"已完成第 {page_idx + 1}/{total_pages} 页",
            )

        if zones_enabled and zones_cfg is not None:
            hdr_active = zones_cfg.header_policy == ZoneExtractPolicy.SEPARATE
            ftr_active = zones_cfg.footer_policy == ZoneExtractPolicy.SEPARATE
            hdr_recs = [e["rec"] for e in exact_hdr_entries]
            ftr_recs = [e["rec"] for e in exact_ftr_entries]
            hdr_use_native = (
                hdr_active
                and options.hf_mode == HeaderFooterMode.NATIVE
                and _is_band_stable_repeating(hdr_recs)
            )
            ftr_use_native = (
                ftr_active
                and options.hf_mode == HeaderFooterMode.NATIVE
                and _is_band_stable_repeating(ftr_recs)
            )
            if hdr_use_native or ftr_use_native:
                first_has_hdr = True
                p0_entries = [e for e in exact_hdr_entries if e["page_index"] == 0]
                if p0_entries and not (p0_entries[0]["rec"].text or "").strip():
                    first_has_hdr = False
                pre.meta.header_footer = synthesize_header_footer_spec(
                    hdr_recs if hdr_use_native else [],
                    ftr_recs if ftr_use_native else [],
                    has_header_policy=hdr_use_native,
                    has_footer_policy=ftr_use_native,
                    first_page_has_header=first_has_hdr,
                )

            def _emit_band_inplace_boxes(entries: list[dict[str, Any]], z_off_base: int) -> None:
                for ent in entries:
                    w_pt = ent["eff_w_pt"]
                    h_pt = ent["eff_h_pt"]
                    obs = ent["obstacles"]
                    ap = ent["anchor_p"]
                    for z_off, blk in enumerate(ent["blocks"]):
                        bx0, by0, bx1, by1 = blk["bbox"]
                        max_w = _compute_neighbor_max_width(bx0, by0, bx1, by1, obs, w_pt)
                        tb = build_alternate_content_textbox(
                            x_pt=bx0,
                            y_pt=by0,
                            w_pt=max(16.0, bx1 - bx0),
                            h_pt=max(8.0, by1 - by0),
                            paragraphs=blk["lines"],
                            docpr_id=docpr_counter.next(),
                            z_order=z_off_base + z_off,
                            prefer_cjk=options.cjk_font,
                            page_w_pt=w_pt,
                            page_h_pt=h_pt,
                            max_w_pt=max_w,
                        )
                        run_el = OxmlElement("w:r")
                        run_el.append(tb)
                        ap.append(run_el)

            if hdr_active and not hdr_use_native:
                _emit_band_inplace_boxes(exact_hdr_entries, 251659000)
            if ftr_active and not ftr_use_native:
                _emit_band_inplace_boxes(exact_ftr_entries, 251659100)
        elif auto_exact_hf_pages:
            from inkflow_pdf.engine.ocr.smart_hf import finalize_exact_smart_hf

            finalize_exact_smart_hf(auto_exact_hf_pages, pre.meta, options)

    finally:
        if sched_iter is not None and hasattr(sched_iter, "close"):
            try:
                sched_iter.close()
            except Exception:
                pass
        for rem in sched_ctx.values():
            for k in ("ocr_input_img", "work_img", "rgb_img"):
                im = rem.get(k)
                if im is not None and hasattr(im, "close"):
                    try:
                        im.close()
                    except Exception:
                        pass
        sched_ctx.clear()
        if owned_ocr is not None:
            owned_ocr.close()
        plumber_pool.close()
        pdf_doc.close()

    stats.watermarks_removed = pre.meta.watermark_removed_count
    stats.elapsed_sec = round(time.perf_counter() - t0, 3)
    return doc, stats
