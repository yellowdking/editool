"""Paragraph/heading reconstruction and native PDF page-to-IR parser."""

from __future__ import annotations

import re

import statistics

from typing import Any, Callable, Sequence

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

from inkflow_pdf.engine.preprocessor import (
    ExtractedBandRecord,
    detect_image_header_rule,
    extract_native_band_record,
    extract_ocr_band_record,
    resolve_page_zones,
    synthesize_header_footer_spec,
    zone_to_page_pt_bbox,
)

from .utils import (
    _HEADING_NUM_RE,
    _LIST_START_RE,
    _ORPHAN_CLOSE_PUNCT_CHARS,
    _SECTION_CLAUSE_START_RE,
    _SENTENCE_END_CHARS,
    _bbox_area,
    _bbox_inter_area,
    _bbox_iou,
    _clean_cjk_spaces,
    _is_cjk_char,
    _merge_two_texts,
    _normalize_title_key,
    _point_in_any_bbox,
    _sanitize_xml_text,
)
from .media import (
    _extract_safe_image_bytes,
    _pil_to_safe_rgb_bytes,
    _render_page_rgb,
)
from .layout_xycut import (
    _build_line_text_and_spans,
    _extract_native_text_lines,
    _extract_page_style_cues,
    _merge_same_row_lines,
    _xy_cut_partition,
)

def _lines_to_paragraphs(
    raw_lines: list[dict[str, Any]],
    region_left: float,
    region_right: float,
    page_w: float,
    body_fs: float,
    toc_map: dict[str, int],
) -> list[ParagraphBlock]:
    """Cluster ordered single-column visual lines into richly styled ParagraphBlocks."""
    if not raw_lines:
        return []

    lines = _merge_same_row_lines(raw_lines)
    col_w = max(region_right - region_left, 40.0)
    is_full_width_col = col_w >= page_w * 0.55

    enriched: list[dict[str, Any]] = []
    for ln in lines:
        txt, tspans, fw_spaces = _build_line_text_and_spans(ln)
        if not txt.strip():
            continue
        bx0, by0, bx1, by1 = ln["bbox"]
        lw = max(1.0, bx1 - bx0)
        line_fs = float(ln["font_size_pt"])
        fw_indent_pt = round(fw_spaces * line_fs, 1) if fw_spaces > 0 else 0.0

        tot_chars = max(1, sum(len(s.text.strip()) for s in tspans))
        bold_chars = sum(len(s.text.strip()) for s in tspans if s.bold)
        italic_chars = sum(len(s.text.strip()) for s in tspans if s.italic)
        is_bold = (bold_chars / tot_chars) >= 0.65
        is_italic = (italic_chars / tot_chars) >= 0.65

        # Alignment inference relative to page / column body bounds
        align = "left"
        col_center = (region_left + region_right) * 0.5
        page_center = page_w * 0.5
        line_center = (bx0 + bx1) * 0.5
        left_gap = bx0 - region_left
        right_gap = region_right - bx1
        if lw < col_w * 0.86 and fw_spaces == 0:
            center_ref = page_center if is_full_width_col else col_center
            centered_to_ref = abs(line_center - center_ref) <= max(12.0, col_w * 0.06)
            balanced_margins = abs(left_gap - right_gap) <= max(14.0, col_w * 0.06)
            if (centered_to_ref or balanced_margins) and left_gap >= max(12.0, col_w * 0.05) and right_gap >= max(12.0, col_w * 0.05):
                align = "center"
            elif abs(bx1 - region_right) <= max(12.0, col_w * 0.05) and bx0 > col_center:
                align = "right"

        m_list = _LIST_START_RE.match(txt.lstrip()) if align == "left" and fw_spaces == 0 else None
        list_marker = m_list.group(1) if m_list else ""

        enriched.append(
            {
                "text": txt,
                "spans": tspans,
                "bbox": (bx0, by0, bx1, by1),
                "h": ln["h"],
                "fs": line_fs,
                "bold": is_bold,
                "italic": is_italic,
                "align": align,
                "fw_indent_pt": fw_indent_pt,
                "list_marker": list_marker,
            }
        )

    if not enriched:
        return []

    # Group visual lines into logical paragraphs (preserving hanging list continuations & trailing punctuation)
    groups: list[list[dict[str, Any]]] = [[enriched[0]]]
    for curr in enriched[1:]:
        prev = groups[-1][-1]
        grp_head = groups[-1][0]
        v_gap = curr["bbox"][1] - prev["bbox"][3]
        prev_h = max(prev["h"], prev["fs"], 8.0)

        curr_stripped = curr["text"].strip()
        is_orphan_close_punct = bool(
            curr_stripped
            and (
                curr_stripped[0] in _ORPHAN_CLOSE_PUNCT_CHARS
                or all(ch in _ORPHAN_CLOSE_PUNCT_CHARS for ch in curr_stripped)
            )
        )

        same_fs = abs(curr["fs"] - prev["fs"]) <= 1.3 or is_orphan_close_punct
        same_align = (curr["align"] == prev["align"]) or is_orphan_close_punct
        heading_like_prev = (
            prev["fs"] >= body_fs * 1.18
            or (prev["bold"] and not curr["bold"] and len(prev["text"]) <= 60)
            or (_normalize_title_key(prev["text"]) in toc_map)
        )
        heading_like_curr = (
            (curr["fs"] >= body_fs * 1.18 and not is_orphan_close_punct)
            or (_normalize_title_key(curr["text"]) in toc_map)
        )

        list_start = bool(curr["list_marker"]) or bool(_SECTION_CLAUSE_START_RE.match(curr_stripped))

        eff_curr_x0 = curr["bbox"][0] + curr["fw_indent_pt"]
        eff_prev_x0 = prev["bbox"][0] + prev["fw_indent_pt"]

        # Check if current group started as a list item and curr is its hanging-indented continuation line!
        in_hanging_list = (
            bool(grp_head["list_marker"])
            and not list_start
            and not heading_like_curr
            and not heading_like_prev
            and curr["fw_indent_pt"] == 0.0
            and (grp_head["bbox"][0] - 3.0) <= curr["bbox"][0] <= (grp_head["bbox"][0] + max(prev["fs"] * 3.4, 38.0))
            and not (
                prev["text"].rstrip()[-1:] in ("。", "！", "？", ".", "!", "?")
                and (region_right - prev["bbox"][2]) > max(col_w * 0.14, prev["fs"] * 2.2)
            )
        )

        indented_start = (
            not in_hanging_list
            and not is_orphan_close_punct
            and curr["align"] == "left"
            and (eff_curr_x0 - region_left) >= max(body_fs * 1.2, 12.0)
            and (eff_curr_x0 - eff_prev_x0) >= max(body_fs * 0.8, 8.0)
        )

        prev_ends_sent = bool(prev["text"].rstrip() and prev["text"].rstrip()[-1] in _SENTENCE_END_CHARS)
        prev_short_and_done = (
            not is_orphan_close_punct
            and prev["align"] == "left"
            and (region_right - prev["bbox"][2]) > max(col_w * 0.18, body_fs * 3.0)
            and (prev_ends_sent or len(prev["text"]) <= 35)
        )
        prev_very_short = (
            not is_orphan_close_punct
            and prev["align"] == "left"
            and (region_right - prev["bbox"][2]) > max(col_w * 0.35, body_fs * 6.0)
        )

        # Allow official-document 1.5x-1.8x line spacing (e.g. 16pt FangSong on 28pt pitch -> v_gap ~12pt)
        max_v_gap = max(prev_h * (1.05 if not prev_ends_sent else 0.78), prev["fs"] * (1.08 if not prev_ends_sent else 0.82), 8.0)
        if is_orphan_close_punct:
            max_v_gap = max(prev_h * 1.55, prev["fs"] * 1.65, 18.0)

        can_merge = (
            same_fs
            and same_align
            and (curr["align"] == "left" or is_orphan_close_punct)
            and not heading_like_prev
            and not heading_like_curr
            and not indented_start
            and not list_start
            and not prev_short_and_done
            and not prev_very_short
            and (-prev_h * 0.30 <= v_gap <= max_v_gap)
        )

        if can_merge:
            groups[-1].append(curr)
        else:
            groups.append([curr])

    paragraphs: list[ParagraphBlock] = []
    prev_grp_y1: float | None = None

    for grp in groups:
        full_text = grp[0]["text"]
        merged_spans: list[TextSpan] = list(grp[0]["spans"])

        for ln in grp[1:]:
            prev_last = full_text.rstrip()[-1] if full_text.rstrip() else ""
            curr_first = ln["text"].lstrip()[0] if ln["text"].lstrip() else ""
            need_space = (
                bool(prev_last)
                and bool(curr_first)
                and not (_is_cjk_char(prev_last) or _is_cjk_char(curr_first))
                and not (prev_last == "-" and curr_first.isascii() and curr_first.islower())
            )
            full_text = _merge_two_texts(full_text, ln["text"])
            if ln["spans"]:
                first_sp = ln["spans"][0]
                if need_space and not first_sp.text.startswith(" "):
                    first_sp = TextSpan(
                        text=" " + first_sp.text,
                        font_name=first_sp.font_name,
                        font_size_pt=first_sp.font_size_pt,
                        bold=first_sp.bold,
                        italic=first_sp.italic,
                        underline=first_sp.underline,
                        color_hex=first_sp.color_hex,
                        bbox=first_sp.bbox,
                        superscript=first_sp.superscript,
                        subscript=first_sp.subscript,
                        strikethrough=first_sp.strikethrough,
                        bg_color_hex=first_sp.bg_color_hex,
                    )
                elif prev_last == "-" and curr_first.isascii() and curr_first.islower() and merged_spans:
                    merged_spans[-1].text = merged_spans[-1].text.rstrip("-")
                merged_spans.append(first_sp)
                merged_spans.extend(ln["spans"][1:])

        bx0 = min(item["bbox"][0] for item in grp)
        by0 = min(item["bbox"][1] for item in grp)
        bx1 = max(item["bbox"][2] for item in grp)
        by1 = max(item["bbox"][3] for item in grp)
        avg_fs = round(statistics.median([item["fs"] for item in grp]), 1)
        align = grp[0]["align"]
        is_bold = grp[0]["bold"] and all(item["bold"] for item in grp)
        is_italic = grp[0]["italic"] and all(item["italic"] for item in grp)

        # Heading detection: TOC exact match first, then clear typographic hierarchy
        norm_key = _normalize_title_key(full_text)
        heading_level = toc_map.get(norm_key, 0)
        if heading_level == 0 and len(grp) <= 2 and 1 <= len(full_text) <= 80:
            ends_sentence = full_text.rstrip().endswith(("。", "！", "？", ".", ";", "；"))
            if not ends_sentence:
                if avg_fs >= max(body_fs * 1.45, 16.0):
                    heading_level = 1
                elif avg_fs >= max(body_fs * 1.22, 13.0) and (is_bold or align == "center"):
                    heading_level = 2
                elif avg_fs >= body_fs * 1.12 and is_bold and _HEADING_NUM_RE.match(full_text.strip()):
                    heading_level = 3

        # Justify multi-line body paragraphs whose non-final wrapped lines align to the right margin
        if align == "left" and heading_level == 0 and len(grp) >= 2:
            non_final = grp[:-1]
            if all((region_right - it["bbox"][2]) <= max(avg_fs * 2.3, col_w * 0.085) for it in non_final):
                if (max(it["bbox"][2] for it in non_final) - min(it["bbox"][2] for it in non_final)) <= max(avg_fs * 1.6, 18.0):
                    align = "justify"

        # Compute hanging list indents vs standard first-line indent
        first_indent = 0.0
        left_indent = 0.0
        hanging_indent = 0.0
        marker = grp[0]["list_marker"]
        is_list_para = (
            bool(marker)
            and heading_level == 0
            and align in ("left", "justify")
            and not (is_bold and len(grp) == 1 and avg_fs > body_fs * 1.08 and not full_text.rstrip().endswith(("。", "；", ";", ".")))
        )

        if is_list_para:
            marker_x_off = max(0.0, grp[0]["bbox"][0] - region_left)
            if len(grp) >= 2 and grp[1]["bbox"][0] > grp[0]["bbox"][0] + 3.0:
                hang_pt = min(avg_fs * 3.5, grp[1]["bbox"][0] - grp[0]["bbox"][0])
            else:
                em_units = sum(1.0 if _is_cjk_char(c) else 0.55 for c in marker)
                hang_pt = max(avg_fs * 1.25, min(avg_fs * 2.8, em_units * avg_fs))
            hanging_indent = round(hang_pt, 1)
            left_indent = round(marker_x_off + hang_pt, 1)
        elif align in ("left", "justify") and heading_level == 0:
            geom_delta = max(0.0, grp[0]["bbox"][0] - region_left)
            fw_pt = float(grp[0].get("fw_indent_pt", 0.0))
            raw_delta = fw_pt if (fw_pt > 0.0 and geom_delta < avg_fs * 0.8) else geom_delta
            if avg_fs * 1.6 <= raw_delta <= avg_fs * 2.45:
                first_indent = round(avg_fs * 2.0, 1)
            elif avg_fs * 1.15 <= raw_delta <= avg_fs * 4.0:
                first_indent = round(raw_delta, 1)

        # Restore line spacing & inter-paragraph spacing from measured PDF metrics
        line_sp = 1.15
        if len(grp) >= 2:
            steps = [
                ((grp[i]["bbox"][1] + grp[i]["bbox"][3]) * 0.5) - ((grp[i - 1]["bbox"][1] + grp[i - 1]["bbox"][3]) * 0.5)
                for i in range(1, len(grp))
            ]
            valid_steps = [s for s in steps if s > avg_fs * 0.8]
            if valid_steps:
                med_step = statistics.median(valid_steps)
                line_sp = round(max(1.08, min(2.0, med_step / max(6.0, avg_fs * 1.15))), 2)

        if heading_level == 1:
            sp_before = 8.0
        elif heading_level in (2, 3):
            sp_before = 5.0
        elif prev_grp_y1 is not None:
            inter_gap = max(0.0, by0 - prev_grp_y1)
            extra_gap = inter_gap - max(3.0, avg_fs * 0.42)
            sp_before = round(min(18.0, extra_gap * 0.75), 1) if extra_gap >= 3.0 else 0.0
        else:
            sp_before = 0.0

        sp_after = 6.0 if heading_level else (2.5 if is_list_para else 4.0)
        prev_grp_y1 = by1

        paragraphs.append(
            ParagraphBlock(
                text=full_text,
                bbox=(bx0, by0, bx1, by1),
                spans=merged_spans,
                font_size_pt=avg_fs,
                bold=is_bold,
                italic=is_italic,
                alignment=align,
                heading_level=heading_level,
                space_before_pt=sp_before,
                space_after_pt=sp_after,
                line_spacing=line_sp,
                first_line_indent_pt=first_indent,
                left_indent_pt=left_indent,
                hanging_indent_pt=hanging_indent,
            )
        )

    return paragraphs


def _extract_native_images(
    fitz_doc: pymupdf.Document,
    fitz_page: pymupdf.Page,
    page_index: int,
    pre: PreprocessedDoc,
    options: ConvertOptions,
    analysis: PageAnalysis,
    table_bboxes: Sequence[BBox],
    *,
    body_clip_bbox: BBox | None = None,
) -> list[ImageBlock]:
    """Extract all visible non-duplicate images safely as sRGB PNG/JPEG with exact visual dimensions."""
    if not options.keep_images:
        return []

    rect = fitz_page.rect
    page_area = max(float(rect.width * rect.height), 1.0)
    skip_full_bg = analysis.page_type == PageType.HYBRID_OCR
    blocks: list[ImageBlock] = []
    seen_bboxes: list[BBox] = []

    def _outside_body_zone(ib: BBox) -> bool:
        if body_clip_bbox is None:
            return False
        inter = _bbox_inter_area(ib, body_clip_bbox)
        if inter <= 0.0:
            return True
        area = max(_bbox_area(ib), 1.0)
        icx_v = (ib[0] + ib[2]) * 0.5
        icy_v = (ib[1] + ib[3]) * 0.5
        in_center = body_clip_bbox[0] <= icx_v <= body_clip_bbox[2] and body_clip_bbox[1] <= icy_v <= body_clip_bbox[3]
        if area < page_area * 0.15 and not in_center and (inter / area) < 0.25:
            return True
        return False

    try:
        img_infos = fitz_page.get_image_info(xrefs=True) or []
    except Exception:
        img_infos = []

    xref_to_smask: dict[int, int] = {}
    try:
        for img_tuple in fitz_page.get_images(full=True) or ():
            if len(img_tuple) >= 2 and int(img_tuple[0]) > 0 and int(img_tuple[1]) > 0:
                xref_to_smask[int(img_tuple[0])] = int(img_tuple[1])
    except Exception:
        pass

    for info in img_infos:
        raw_bb = info.get("bbox")
        if not raw_bb or len(raw_bb) != 4:
            continue
        ir = pymupdf.Rect(raw_bb) & rect
        if ir.is_empty or ir.width < 6.0 or ir.height < 6.0:
            continue
        ibbox: BBox = (round(float(ir.x0), 2), round(float(ir.y0), 2), round(float(ir.x1), 2), round(float(ir.y1), 2))

        if _outside_body_zone(ibbox):
            continue

        # On HYBRID_OCR pages with clean Tr=3 text, skip full-page scan wallpaper
        if skip_full_bg and (_bbox_area(ibbox) / page_area) >= 0.65:
            continue

        # Skip duplicate image overlays at identical bbox
        if any(_bbox_iou(ibbox, sb) >= 0.85 for sb in seen_bboxes):
            continue

        # Skip images wholly enclosed inside a detected table (e.g. cell background fills)
        icx = (ibbox[0] + ibbox[2]) * 0.5
        icy = (ibbox[1] + ibbox[3]) * 0.5
        if _point_in_any_bbox(icx, icy, table_bboxes, pad=1.0) and _bbox_area(ibbox) < page_area * 0.25:
            continue

        extracted = _extract_safe_image_bytes(
            fitz_doc, fitz_page, info, ir, options.dpi_raster, xref_to_smask=xref_to_smask
        )
        if extracted is None:
            continue
        img_bytes, mime, w_px, h_px = extracted
        seen_bboxes.append(ibbox)
        blocks.append(
            ImageBlock(
                bbox=ibbox,
                image_bytes=img_bytes,
                mime_type=mime,
                width_pt=round(float(ir.width), 2),
                height_pt=round(float(ir.height), 2),
                width_px=w_px,
                height_px=h_px,
            )
        )

    # Ensure any preprocessor-rasterized dense vector regions that weren't in get_image_info are included
    for rr in pre.meta.rasterized_regions.get(page_index, []):
        if _outside_body_zone(rr.bbox):
            continue
        if any(_bbox_iou(rr.bbox, sb) >= 0.60 for sb in seen_bboxes):
            continue
        w_pt = max(10.0, rr.bbox[2] - rr.bbox[0])
        h_pt = max(10.0, rr.bbox[3] - rr.bbox[1])
        seen_bboxes.append(rr.bbox)
        blocks.append(
            ImageBlock(
                bbox=rr.bbox,
                image_bytes=rr.png_bytes,
                mime_type="image/png",
                width_pt=round(w_pt, 2),
                height_pt=round(h_pt, 2),
                width_px=rr.width_px,
                height_px=rr.height_px,
            )
        )

    return blocks


def _enhanced_to_table_block(et: EnhancedTable) -> TableBlock:
    """Wrap an EnhancedTable into a TableBlock (preserving EnhancedCell spans & metadata)."""
    tb = TableBlock(
        bbox=et.bbox,
        rows=et.rows,
        cols=et.cols,
        cells=et.cells,
        col_widths_pt=list(et.col_widths_pt),
        has_borders=et.has_borders,
        is_three_line=et.is_three_line,
        has_header_row=et.has_header_row,
        header_rows=et.header_rows,
        has_inside_h=et.has_inside_h,
    )
    return tb


def _parse_native_page_to_ir(
    fitz_doc: pymupdf.Document,
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
    analysis: PageAnalysis,
    pre: PreprocessedDoc,
    options: ConvertOptions,
    page_tables: list[EnhancedTable],
    body_fs: float,
) -> PageIR:
    """Parse a native PDF page completely in memory into an ordered PageIR."""
    page_w = max(float(fitz_page.rect.width), 1.0)

    src_pno = int(getattr(geom, "source_page_index", page_index))
    r_body, r_hdr, r_ftr = resolve_page_zones(
        getattr(options, "zones", None),
        src_pno,
        is_landscape=bool(geom.is_landscape),
    )
    pt_body = zone_to_page_pt_bbox(r_body, fitz_page.rect)
    pt_hdr = zone_to_page_pt_bbox(r_hdr, fitz_page.rect)
    pt_ftr = zone_to_page_pt_bbox(r_ftr, fitz_page.rect)

    # Build text suppression bboxes: ALL tables (active + continued_from_prev) + stripped H/F
    suppression_bboxes: list[BBox] = [t.bbox for t in page_tables]
    if pt_body is None and options.hf_mode != HeaderFooterMode.KEEP_BODY:
        suppression_bboxes.extend(pre.meta.header_footer.header_bboxes_by_page.get(page_index, []))
        suppression_bboxes.extend(pre.meta.header_footer.footer_bboxes_by_page.get(page_index, []))

    horiz_strokes, highlight_fills, strike_boxes, under_boxes = _extract_page_style_cues(
        fitz_page, [t.bbox for t in page_tables], body_clip_bbox=pt_body
    )
    text_lines = _extract_native_text_lines(
        fitz_page,
        suppression_bboxes,
        options,
        pre.meta.removed_watermark_texts,
        horiz_strokes,
        highlight_fills=highlight_fills,
        strikeout_boxes=strike_boxes,
        underline_boxes=under_boxes,
        body_clip_bbox=pt_body,
    )
    img_blocks = _extract_native_images(
        fitz_doc,
        fitz_page,
        page_index,
        pre,
        options,
        analysis,
        [t.bbox for t in page_tables],
        body_clip_bbox=pt_body,
    )

    hdr_rec = (
        extract_native_band_record(
            fitz_page,
            pt_hdr,
            page_index=page_index,
            source_page_index=src_pno,
            is_header=True,
        )
        if pt_hdr is not None
        else None
    )
    ftr_rec = (
        extract_native_band_record(
            fitz_page,
            pt_ftr,
            page_index=page_index,
            source_page_index=src_pno,
            is_header=False,
        )
        if pt_ftr is not None
        else None
    )

    # Active tables to emit on this page (skip continued_from_prev — already merged into prior page!)
    active_tables = [t for t in page_tables if not t.continued_from_prev]

    # Build page-level TOC title -> level lookup
    toc_map: dict[str, int] = {}
    for toc in pre.meta.toc:
        if toc.page_index == page_index and 1 <= toc.level <= 3:
            key = _normalize_title_key(toc.title)
            if key:
                toc_map[key] = toc.level

    # Combine all page elements for XY-Cut reading-order partitioning
    layout_items: list[dict[str, Any]] = []
    for ln in text_lines:
        layout_items.append({"kind": "line", "bbox": ln["bbox"], "payload": ln})
    for tb in active_tables:
        layout_items.append({"kind": "table", "bbox": tb.bbox, "payload": tb})
    for ib in img_blocks:
        layout_items.append({"kind": "image", "bbox": ib.bbox, "payload": ib})

    # Compute page-wide body left/right bounds so full-width header/title partitions recognize centering accurately
    default_left = min(72.0, max(24.0, float(geom.margin_left_pt)))
    default_right = max(default_left + 120.0, page_w - min(72.0, max(24.0, float(geom.margin_right_pt))))
    all_x0_vals = [l["bbox"][0] for l in text_lines] + [t.bbox[0] for t in active_tables]
    all_x1_vals = [l["bbox"][2] for l in text_lines] + [t.bbox[2] for t in active_tables]
    if all_x0_vals and all_x1_vals and (max(all_x1_vals) - min(all_x0_vals)) >= page_w * 0.55:
        page_body_left = min(all_x0_vals)
        page_body_right = max(all_x1_vals)
    elif all_x0_vals and all_x1_vals:
        page_body_left = min(min(all_x0_vals), default_left)
        page_body_right = max(max(all_x1_vals), default_right)
    else:
        page_body_left, page_body_right = default_left, default_right

    partitions = _xy_cut_partition(
        layout_items,
        page_w,
        strict_multi_col=options.multi_column_strict,
    )

    ordered_blocks: list[PageBlock] = []
    for part, is_narrow_col in partitions:
        part.sort(key=lambda it: (it["bbox"][1], it["bbox"][0]))
        part_lines = [it["payload"] for it in part if it["kind"] == "line"]
        if is_narrow_col and part_lines:
            p_left = min(l["bbox"][0] for l in part_lines)
            p_right = max(l["bbox"][2] for l in part_lines)
        elif part_lines:
            p_left = min(page_body_left, min(l["bbox"][0] for l in part_lines))
            p_right = max(page_body_right, max(l["bbox"][2] for l in part_lines))
        else:
            p_left, p_right = page_body_left, page_body_right

        # Flush contiguous runs of text lines between tables/images to preserve exact vertical interleaving
        pending_lines: list[dict[str, Any]] = []
        for it in part:
            if it["kind"] == "line":
                pending_lines.append(it["payload"])
            else:
                if pending_lines:
                    ordered_blocks.extend(
                        _lines_to_paragraphs(pending_lines, p_left, p_right, page_w, body_fs, toc_map)
                    )
                    pending_lines = []
                if it["kind"] == "table":
                    ordered_blocks.append(_enhanced_to_table_block(it["payload"]))
                elif it["kind"] == "image":
                    ordered_blocks.append(it["payload"])

        if pending_lines:
            ordered_blocks.extend(
                _lines_to_paragraphs(pending_lines, p_left, p_right, page_w, body_fs, toc_map)
            )

    page_ir = PageIR(
        page_index=page_index,
        geometry=geom,
        blocks=ordered_blocks,
        source_kind="native",
        header_text=hdr_rec.text if hdr_rec is not None else "",
        footer_text=ftr_rec.text if ftr_rec is not None else "",
        has_page_header=(bool(hdr_rec.text.strip()) if hdr_rec is not None else True),
    )
    if hdr_rec is not None:
        setattr(page_ir, "_zone_hdr_rec", hdr_rec)
    if ftr_rec is not None:
        setattr(page_ir, "_zone_ftr_rec", ftr_rec)
    return page_ir


def _parse_plain_fallback_to_ir(
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
) -> PageIR:
    """Minimal exception-safe PyMuPDF plain paragraph extraction fallback."""
    blocks: list[PageBlock] = []
    raw_text = _sanitize_xml_text(fitz_page.get_text("text", clip=fitz_page.rect) or "")
    y = geom.margin_top_pt
    for para_str in re.split(r"\n{2,}", raw_text):
        cleaned = _clean_cjk_spaces(re.sub(r"[ \t]*\n[ \t]*", "", para_str).strip())
        if not cleaned:
            continue
        blocks.append(
            ParagraphBlock(
                text=cleaned,
                bbox=(geom.margin_left_pt, y, max(geom.margin_left_pt + 100.0, geom.width_pt - geom.margin_right_pt), y + 14.0),
                spans=[TextSpan(text=cleaned, font_size_pt=10.5)],
                font_size_pt=10.5,
            )
        )
        y += 18.0
    return PageIR(page_index=page_index, geometry=geom, blocks=blocks, source_kind="native")


def _make_image_fallback_ir(
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
    dpi: int,
    pdf_bytes: bytes,
    warning_msg: str,
) -> PageIR:
    """Render entire page as a compact high-res sRGB JPEG ImageBlock (never outputs an empty page)."""
    pil_img = _render_page_rgb(fitz_page, dpi=dpi, pdf_bytes=pdf_bytes, page_index=page_index)
    try:
        img_bytes, mime, w_px, h_px = _pil_to_safe_rgb_bytes(
            pil_img,
            force_jpeg=True,
            display_w_pt=geom.width_pt,
            display_h_pt=geom.height_pt,
        )
    finally:
        pil_img.close()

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
    return PageIR(
        page_index=page_index,
        geometry=geom,
        blocks=[ib],
        source_kind="image_fallback",
        warnings=[warning_msg] if warning_msg else [],
    )
