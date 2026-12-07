"""Scanned page OCR invocation, orientation sync, and OCR-to-IR adapter."""

from __future__ import annotations

import dataclasses

from typing import Any, Callable, Sequence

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

from .media import (
    _pil_to_safe_rgb_bytes,
    _render_page_rgb,
)

# ---------------------------------------------------------------------------
# OCR Page Pipeline
# ---------------------------------------------------------------------------


def _invoke_ocr(ocr: OCRBackend, image: Any, lang_hint: str) -> OCRPageResult:
    """Invoke OCRBackend.recognize (supporting recognize_page alias on custom mocks)."""
    if hasattr(ocr, "recognize") and callable(ocr.recognize):
        return ocr.recognize(image, lang_hint=lang_hint)
    if hasattr(ocr, "recognize_page") and callable(ocr.recognize_page):
        return ocr.recognize_page(image, lang_hint=lang_hint)  # type: ignore[attr-defined]
    raise AttributeError(f"OCR backend {type(ocr).__name__} lacks recognize()")


def _is_blank_scan_image(img_rgb: Any) -> bool:
    """Safe wrapper calling image_enhance.is_effectively_blank_image with defensive fallback."""
    if img_rgb is None:
        return False
    try:
        from inkflow_pdf.engine.ocr.image_enhance import is_effectively_blank_image

        return bool(is_effectively_blank_image(img_rgb))
    except Exception:
        from inkflow_pdf.engine.book_filter import _is_effectively_blank_fallback

        return bool(_is_effectively_blank_fallback(img_rgb))


def _enhance_scan_image(img_rgb: Any) -> Any:
    """Safe wrapper calling image_enhance.enhance_scan_for_ocr with defensive fallback."""
    if img_rgb is None:
        return img_rgb
    try:
        from inkflow_pdf.engine.ocr.image_enhance import enhance_scan_for_ocr

        return enhance_scan_for_ocr(img_rgb)
    except Exception:
        return img_rgb


def _ocr_long_edge_guardrail(ocr: OCRBackend | None) -> int:
    """Return dynamic long-edge pixel cap from ocr.max_image_dimension (default 3600, up to 4096)."""
    raw_dim = 0
    if ocr is not None:
        raw_dim = int(
            getattr(ocr, "max_image_dimension", 0)
            or getattr(ocr, "_max_dim", 0)
            or 0
        )
    if raw_dim <= 0:
        return 3600
    return max(1200, min(raw_dim, 4096))


def _make_image_fallback_from_pil(
    pil_img: Image.Image,
    page_index: int,
    geom: PageGeometry,
    warning_msg: str,
    *,
    skew_angle: float = 0.0,
    extra_warnings: Sequence[str] = (),
) -> PageIR:
    """Encode an already-rendered PIL RGB page image into a compact fallback PageIR."""
    img_bytes, mime, w_px, h_px = _pil_to_safe_rgb_bytes(
        pil_img,
        force_jpeg=True,
        display_w_pt=geom.width_pt,
        display_h_pt=geom.height_pt,
    )
    ib = ImageBlock(
        bbox=(0.0, 0.0, geom.width_pt, geom.height_pt),
        image_bytes=img_bytes,
        mime_type=mime,
        width_pt=geom.width_pt,
        height_pt=geom.height_pt,
        width_px=w_px,
        height_px=h_px,
        alt_text=f"Page {page_index + 1}",
    )
    warns = list(extra_warnings)
    if warning_msg:
        warns.append(warning_msg)
    return PageIR(
        page_index=page_index,
        geometry=geom,
        blocks=[ib],
        source_kind="image_fallback",
        skew_angle_deg=skew_angle,
        warnings=warns,
    )


def _rotate_page_geometry_cw(geom: PageGeometry, cw_deg: int) -> PageGeometry:
    """Return a copy of ``geom`` rotated clockwise by 90, 180, or 270 degrees."""
    deg = int(cw_deg) % 360
    if deg == 90:
        return dataclasses.replace(
            geom,
            width_pt=geom.height_pt,
            height_pt=geom.width_pt,
            margin_top_pt=geom.margin_left_pt,
            margin_right_pt=geom.margin_top_pt,
            margin_bottom_pt=geom.margin_right_pt,
            margin_left_pt=geom.margin_bottom_pt,
        )
    if deg == 180:
        return dataclasses.replace(
            geom,
            margin_top_pt=geom.margin_bottom_pt,
            margin_bottom_pt=geom.margin_top_pt,
            margin_left_pt=geom.margin_right_pt,
            margin_right_pt=geom.margin_left_pt,
        )
    if deg == 270:
        return dataclasses.replace(
            geom,
            width_pt=geom.height_pt,
            height_pt=geom.width_pt,
            margin_top_pt=geom.margin_right_pt,
            margin_right_pt=geom.margin_bottom_pt,
            margin_bottom_pt=geom.margin_left_pt,
            margin_left_pt=geom.margin_top_pt,
        )
    return geom


class _PrecheckShortCircuit(Exception):
    """Internal signal carrying a pre-OCR skipped/blank PageIR out of scheduler prepare."""

    def __init__(self, page_ir: PageIR) -> None:
        super().__init__(page_ir.source_kind)
        self.page_ir = page_ir


def _finalize_ocr_output_to_ir(
    *,
    page_index: int,
    role_page_index: int,
    geom: PageGeometry,
    analysis: PageAnalysis,
    options: ConvertOptions,
    ocr: OCRBackend,
    pil_img: Image.Image,
    deskewed_rgb: Any,
    skew_angle: float,
    r_hdr: ZoneRect | None,
    r_ftr: ZoneRect | None,
    has_rule_hint: bool,
    body_result: OCRPageResult,
    header_result: OCRPageResult | None,
    footer_result: OCRPageResult | None,
) -> tuple[PageIR, bool]:
    """Convert OCR results (body + optional header/footer) into a structured ``PageIR``."""
    if body_result.is_empty:
        warn = f"第 {page_index + 1} 页离线 OCR 未识别到有效文字，已嵌入高清页面图像保留内容。"
        return (
            _make_image_fallback_from_pil(
                pil_img,
                page_index,
                geom,
                warn,
                skew_angle=skew_angle,
                extra_warnings=body_result.warnings,
            ),
            False,
        )

    eff_rgb = deskewed_rgb
    eff_geom = geom
    orient_deg = int(getattr(body_result, "orientation_deg", 0) or 0)
    if orient_deg in (90, 180, 270):
        eff_rgb = rotate_rgb_cw(deskewed_rgb, orient_deg)
        eff_geom = _rotate_page_geometry_cw(geom, orient_deg)

    zones_cfg = getattr(options, "zones", None)
    zones_enabled = bool(zones_cfg is not None and getattr(zones_cfg, "enabled", False))
    use_auto_hf = (
        not zones_enabled
        and r_hdr is None
        and r_ftr is None
        and options.hf_mode != HeaderFooterMode.KEEP_BODY
    )

    page_ir = rebuild_ocr_page(
        body_result,
        eff_geom,
        img_rgb=eff_rgb,
        known_skew_angle=skew_angle,
        auto_hf=use_auto_hf,
        source_page_index=role_page_index,
    )
    if abs(skew_angle) >= 0.5:
        page_ir.skew_angle_deg = skew_angle
    if analysis.page_type == PageType.GARBLED:
        page_ir.warnings.append(
            f"第 {page_index + 1} 页检测到编码异常/缺 /ToUnicode，已自动使用离线 OCR（{ocr.name}）重建文本。"
        )

    page_rect_pt = pymupdf.Rect(0.0, 0.0, eff_geom.width_pt, eff_geom.height_pt)
    if r_hdr is not None:
        pt_hdr = zone_to_page_pt_bbox(r_hdr, page_rect_pt)
        hdr_rec = extract_ocr_band_record(
            header_result,
            pt_hdr,
            eff_geom.width_pt,
            eff_geom.height_pt,
            page_index=page_index,
            source_page_index=role_page_index,
            has_rule=has_rule_hint,
        )
        page_ir.header_text = hdr_rec.text
        page_ir.has_page_header = bool(hdr_rec.text.strip())
        setattr(page_ir, "_zone_hdr_rec", hdr_rec)

    if r_ftr is not None:
        pt_ftr = zone_to_page_pt_bbox(r_ftr, page_rect_pt)
        ftr_rec = extract_ocr_band_record(
            footer_result,
            pt_ftr,
            eff_geom.width_pt,
            eff_geom.height_pt,
            page_index=page_index,
            source_page_index=role_page_index,
            has_rule=False,
        )
        page_ir.footer_text = ftr_rec.text
        setattr(page_ir, "_zone_ftr_rec", ftr_rec)

    return page_ir, True


def _process_ocr_page_to_ir(
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
    analysis: PageAnalysis,
    options: ConvertOptions,
    ocr: OCRBackend | None,
    pdf_bytes: bytes,
    *,
    total_pages: int = 1,
    median_w: float = 0.0,
    median_h: float = 0.0,
    toc_titles: Sequence[str] = (),
    role_page_index: int | None = None,
) -> tuple[PageIR, bool]:
    """Run Pass-A blank/cover gate + deskew + enhance + offline OCR -> rebuild_ocr_page.

    Returns ``(PageIR, used_ocr)``. Blank scanned pages always return
    ``source_kind="blank_scan"`` with zero embedded blank JPEG (regardless of ``body_only``).
    """
    raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
    if raw_opt_dpi == 300 and ocr is not None:
        eff_ocr_dpi = int(getattr(ocr, "preferred_dpi", 300) or 300)
    else:
        eff_ocr_dpi = raw_opt_dpi
    dpi = max(150, min(320, eff_ocr_dpi))
    max_px = _ocr_long_edge_guardrail(ocr)
    eff_role_idx = page_index if role_page_index is None else int(role_page_index)

    # Zero-cost geometry & bookmark Pass A pre-check (skips giant dust jackets without rendering!)
    if getattr(options, "body_only", False):
        skip_fast, role_fast = should_skip_page_before_ocr(
            page_index=eff_role_idx,
            total_pages=total_pages,
            geom=geom,
            median_w=median_w,
            median_h=median_h,
            img_rgb=None,
            toc_titles=toc_titles,
            options=options,
        )
        if skip_fast:
            return (
                PageIR(
                    page_index=page_index,
                    geometry=geom,
                    blocks=[],
                    source_kind="skipped_pre_ocr",
                    page_role=role_fast.value,
                    book_role=role_fast.value,
                ),
                False,
            )

    ocr_available = ocr is not None and ocr.is_available()
    render_dpi = dpi if ocr_available else max(140, min(260, int(options.dpi_raster or 200)))
    pil_img = _render_page_rgb(
        fitz_page,
        dpi=render_dpi,
        pdf_bytes=pdf_bytes,
        page_index=page_index,
        max_px=max_px,
    )
    try:
        # Global blank scan interception (regardless of body_only: never embed blank white JPEG!)
        if _is_blank_scan_image(pil_img):
            return (
                PageIR(
                    page_index=page_index,
                    geometry=geom,
                    blocks=[],
                    source_kind="blank_scan",
                    page_role=BookPageRole.BLANK.value,
                    book_role=BookPageRole.BLANK.value,
                ),
                False,
            )

        # Pass A visual cover / back-cover interception under body_only=True
        if getattr(options, "body_only", False):
            skip_vis, role_vis = should_skip_page_before_ocr(
                page_index=eff_role_idx,
                total_pages=total_pages,
                geom=geom,
                median_w=median_w,
                median_h=median_h,
                img_rgb=pil_img,
                toc_titles=toc_titles,
                options=options,
            )
            if skip_vis:
                return (
                    PageIR(
                        page_index=page_index,
                        geometry=geom,
                        blocks=[],
                        source_kind="skipped_pre_ocr",
                        page_role=role_vis.value,
                        book_role=role_vis.value,
                    ),
                    False,
                )

        if not ocr_available:
            reason = (
                ocr.unavailable_reason()
                if ocr is not None and ocr.unavailable_reason()
                else DEFAULT_OCR_UNAVAILABLE_GUIDE
            )
            warn = f"第 {page_index + 1} 页跳过 OCR（{reason}），已嵌入高清页面图像。"
            return _make_image_fallback_from_pil(pil_img, page_index, geom, warn), False

        assert ocr is not None
        deskewed_rgb, skew_angle = deskew_image(pil_img, min_angle_deg=0.5, max_angle_deg=15.0)
        if getattr(ocr, "needs_stroke_enhancement", False):
            ocr_input_rgb = _enhance_scan_image(deskewed_rgb)
        else:
            ocr_input_rgb = deskewed_rgb

        r_body, r_hdr, r_ftr = resolve_page_zones(
            getattr(options, "zones", None),
            int(getattr(geom, "source_page_index", page_index)),
            is_landscape=bool(geom.is_landscape),
        )
        has_rule_hint = detect_image_header_rule(deskewed_rgb, r_hdr) if r_hdr is not None else False

        if r_body is not None:
            body_res, hdr_res, ftr_res = recognize_zoned_page(
                ocr,
                ocr_input_rgb,
                r_body,
                r_hdr,
                r_ftr,
                lang_hint=options.ocr_lang,
            )
        else:
            body_res = _invoke_ocr(ocr, ocr_input_rgb, options.ocr_lang)
            hdr_res, ftr_res = None, None

        return _finalize_ocr_output_to_ir(
            page_index=page_index,
            role_page_index=eff_role_idx,
            geom=geom,
            analysis=analysis,
            options=options,
            ocr=ocr,
            pil_img=pil_img,
            deskewed_rgb=deskewed_rgb,
            skew_angle=skew_angle,
            r_hdr=r_hdr,
            r_ftr=r_ftr,
            has_rule_hint=has_rule_hint,
            body_result=body_res,
            header_result=hdr_res,
            footer_result=ftr_res,
        )
    finally:
        try:
            pil_img.close()
        except Exception:
            pass
