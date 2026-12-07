"""Exact-mode OCR runner, page image fallback, and custom zone band block builders."""

from __future__ import annotations

import re

import statistics

from typing import Any, Callable

from docx.document import Document as DocxDocument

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

from inkflow_pdf.engine.cjk_fonts import (
    astral_cjk_font_for_text,
    clean_cjk_fake_spaces,
    contains_astral_cjk,
    is_cjk_char,
    map_pdf_font,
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

from inkflow_pdf.engine.ocr.base import OCRBackend, OCRPageResult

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
    _DocPrCounter,
    _clean_xml_text,
    _rgb_int_to_hex,
)
from .shapes_media import (
    _attach_anchored_image,
    _encode_smart_image,
)

def _invoke_ocr_backend(
    ocr: OCRBackend,
    image: Image.Image,
    lang_hint: str,
) -> OCRPageResult:
    """Call ``ocr.recognize`` (canonical frozen contract) or ``ocr.recognize_page`` if mocked."""
    fn = getattr(ocr, "recognize", None)
    if callable(fn):
        return fn(image, lang_hint=lang_hint)
    fn_alt = getattr(ocr, "recognize_page", None)
    if callable(fn_alt):
        return fn_alt(image, lang_hint=lang_hint)
    return OCRPageResult(lines=[], image_width=image.width, image_height=image.height)


def _should_use_ocr(
    pa: PageAnalysis | None,
    options: ConvertOptions,
) -> tuple[bool, bool]:
    """Return ``(use_ocr, is_hybrid_invisible_reuse)`` for a page."""
    if pa is not None and pa.page_type == PageType.BLANK:
        return False, False
    if options.ocr_mode == OCRMode.FORCE:
        return True, False
    if options.ocr_mode == OCRMode.OFF:
        return False, False
    if pa is None:
        return False, False
    if pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT):
        return True, False
    if pa.page_type == PageType.HYBRID_OCR:
        if pa.garbled_ratio > 0.03 or pa.visible_chars < 15:
            return True, False
        return False, True
    return False, False


def _is_blank_scan_image(img_rgb: Any) -> bool:
    """Fast <2ms check for effectively blank scanned page images."""
    if img_rgb is None:
        return False
    try:
        from inkflow_pdf.engine.ocr.image_enhance import is_effectively_blank_image

        return bool(is_effectively_blank_image(img_rgb))
    except Exception:
        return False


def _enhance_scan_image(img_rgb: Any) -> Any:
    """Apply thin-stroke scan enhancement only when required by the OCR backend."""
    if img_rgb is None:
        return img_rgb
    try:
        from inkflow_pdf.engine.ocr.image_enhance import enhance_scan_for_ocr

        return enhance_scan_for_ocr(img_rgb)
    except Exception:
        return img_rgb


def _render_page_rgb(page: pymupdf.Page, dpi: int, max_px: int = 3600) -> Image.Image:
    safe_dpi = max(120, min(320, int(dpi or 300)))
    cap_px = max(1000, min(4096, int(max_px or 3600)))
    rect = page.rect
    max_side_pt = max(rect.width, rect.height, 1.0)
    est_px = max_side_pt * (safe_dpi / 72.0)
    if est_px > float(cap_px):
        safe_dpi = max(72, int(round(float(cap_px) * 72.0 / max_side_pt)))
    pix = page.get_pixmap(dpi=safe_dpi, alpha=False, colorspace=pymupdf.csRGB)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _embed_page_image_fallback(
    doc: DocxDocument,
    anchor_p: etree._Element,
    page: pymupdf.Page,
    *,
    dpi: int,
    eff_w_pt: float,
    eff_h_pt: float,
    docpr_counter: _DocPrCounter,
    page_idx: int,
    pre_rendered: Image.Image | None = None,
) -> bool:
    img = pre_rendered if pre_rendered is not None else _render_page_rgb(page, dpi=dpi)
    encoded = _encode_smart_image(
        img,
        disp_w_pt=eff_w_pt,
        disp_h_pt=eff_h_pt,
        force_jpeg=True,
    )
    if pre_rendered is None:
        img.close()
    if encoded is None:
        return False
    img_bytes, _, _ = encoded
    return _attach_anchored_image(
        doc,
        anchor_p,
        img_bytes,
        x_pt=0.0,
        y_pt=0.0,
        w_pt=eff_w_pt,
        h_pt=eff_h_pt,
        docpr_counter=docpr_counter,
        behind_doc=True,
        z_order=251657216,
        name=f"PageFallback_{page_idx + 1}",
    )


class _ExactBlankScanSignal(Exception):
    """Sentinel raised inside scheduler prepare when a scanned page is effectively blank."""


def _bbox_outside_zone(bbox: BBox, zone: BBox | None, page_area: float) -> bool:
    if zone is None:
        return False
    ix0 = max(bbox[0], zone[0])
    iy0 = max(bbox[1], zone[1])
    ix1 = min(bbox[2], zone[2])
    iy1 = min(bbox[3], zone[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return True
    area = max(1.0, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
    cx = (bbox[0] + bbox[2]) * 0.5
    cy = (bbox[1] + bbox[3]) * 0.5
    in_center = zone[0] <= cx <= zone[2] and zone[1] <= cy <= zone[3]
    if area < page_area * 0.15 and not in_center and (inter / area) < 0.25:
        return True
    return False


def _ocr_result_to_exact_blocks(
    ocr_res: OCRPageResult | None,
    eff_w_pt: float,
    eff_h_pt: float,
    fallback_w_px: int,
    fallback_h_px: int,
    *,
    canonical_fn: Any,
    snap_fn: Any,
) -> list[dict[str, Any]]:
    """Build positioned textbox blocks from ``OCRPageResult`` using its own independent median size."""
    if ocr_res is None or ocr_res.is_empty:
        return []
    img_w = max(1, ocr_res.image_width or fallback_w_px)
    img_h = max(1, ocr_res.image_height or fallback_h_px)
    sx = eff_w_pt / float(img_w)
    sy = eff_h_pt / float(img_h)

    raw_items: list[tuple[int, BBox, str, float]] = []
    for li, line in enumerate(ocr_res.lines):
        txt = clean_cjk_fake_spaces(_clean_xml_text(line.text.strip()))
        if not txt:
            continue
        lx0 = max(0.0, line.bbox[0] * sx)
        ly0 = max(0.0, line.bbox[1] * sy)
        lx1 = min(eff_w_pt, line.bbox[2] * sx)
        ly1 = min(eff_h_pt, line.bbox[3] * sy)
        h_pt = max(6.0, ly1 - ly0)
        est_fs = max(6.0, min(48.0, round(h_pt * 0.78, 1)))
        raw_items.append((li, (lx0, ly0, lx1, ly1), txt, est_fs))

    if not raw_items:
        return []
    med_fs = statistics.median(it[3] for it in raw_items)
    canon_fs = canonical_fn(med_fs)

    blocks: list[dict[str, Any]] = []
    for li, lbbox, txt, est_fs in raw_items:
        smoothed_fs = snap_fn(est_fs, med_fs, canon_fs)
        blocks.append(
            {
                "bbox": lbbox,
                "lines": [[{"text": txt, "size_pt": smoothed_fs}]],
                "_line_idx": li,
            }
        )
    return blocks


def _native_band_to_exact_blocks(
    rec: ExtractedBandRecord,
    page_rect: pymupdf.Rect,
    coord_scale: float,
) -> list[dict[str, Any]]:
    """Convert native header/footer ``ExtractedBandRecord`` into positioned blocks with own median font size."""
    if not rec.items:
        return []
    med_fs = max(5.0, float(rec.font_size_pt or 9.0) * coord_scale)
    blocks: list[dict[str, Any]] = []
    for it in rec.items:
        bb = it.get("bbox")
        txt = str(it.get("text") or "").strip()
        if not bb or not txt:
            continue
        blocks.append(
            {
                "bbox": (
                    (float(bb[0]) - float(page_rect.x0)) * coord_scale,
                    (float(bb[1]) - float(page_rect.y0)) * coord_scale,
                    (float(bb[2]) - float(page_rect.x0)) * coord_scale,
                    (float(bb[3]) - float(page_rect.y0)) * coord_scale,
                ),
                "lines": [
                    [
                        {
                            "text": txt,
                            "font": str(it.get("font") or ""),
                            "size_pt": med_fs,
                            "bold": bool(it.get("bold", False)),
                            "italic": bool(it.get("italic", False)),
                            "color_hex": _rgb_int_to_hex(it.get("color")),
                        }
                    ]
                ],
            }
        )
    return blocks


def _is_band_stable_repeating(records: list[ExtractedBandRecord]) -> bool:
    """Return True if extracted header/footer records form a stable repeating pattern across >=2 pages."""
    non_empty = [r for r in records if (r.text or "").strip()]
    if len(non_empty) < 2:
        return False

    norm_counts: dict[str, int] = {}
    for rec in non_empty:
        pat = re.sub(r"\d+", "{N}", re.sub(r"\s+", " ", rec.text.strip()))
        norm_counts[pat] = norm_counts.get(pat, 0) + 1

    # Repeating identical/numbered pattern across >=2 pages OR odd/even pair covering all pages
    if any(cnt >= 2 for cnt in norm_counts.values()):
        top_two = sum(sorted(norm_counts.values(), reverse=True)[:2])
        if top_two >= max(2, int(len(non_empty) * 0.5)):
            return True

    # Two pages with differing odd/even chapter/book titles + incrementing numbers
    if len(non_empty) == 2 and all(re.search(r"\d+", r.text) for r in non_empty):
        return True

    return False
