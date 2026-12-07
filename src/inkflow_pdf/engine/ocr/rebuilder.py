"""Top-level OCRPageResult-to-PageIR geometric layout rebuilder."""

from __future__ import annotations

import statistics

from typing import Any

import numpy as np

from ..ir import (
    BBox,
    EnhancedCell,
    PageBlock,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    TableBlock,
    TextSpan,
)

from .base import OCRLine, OCRPageResult, OCRWord

from .image_enhance import is_graphic_logo_word, normalize_cjk_quotes

from .winrt_ocr import rejoin_ocr_words

from .skew_grid import (
    _canonical_body_font_size,
    _detect_closed_grid_tables,
    _ensure_rgb_ndarray,
    _rgb_to_gray_ndarray,
    _snap_body_font_size,
    estimate_skew_angle,
)
from .toc_margins import (
    _cluster_lines_by_y_center,
    _derotate_bbox,
    _detect_and_rebuild_toc,
    _filter_row_graphic_logos,
    _infer_alignment,
    _make_paragraph_block,
    _merge_line_texts,
    _strip_outer_margin_numbers,
)
from .smart_hf import extract_smart_hf_from_rows

def rebuild_ocr_page(
    ocr_result: OCRPageResult,
    page_geom: PageGeometry,
    img_rgb: Any = None,
    *,
    gray_arr: np.ndarray | None = None,
    known_skew_angle: float | None = None,
    auto_hf: bool = False,
    source_page_index: int | None = None,
) -> PageIR:
    """Convert raw OCRPageResult (+ optional RGB/grayscale page image) into a structured PageIR."""
    warnings = list(ocr_result.warnings)
    img_arr = _ensure_rgb_ndarray(img_rgb)
    logo_gray: np.ndarray | None = None
    if gray_arr is not None:
        logo_gray = _rgb_to_gray_ndarray(np.asarray(gray_arr))
    elif img_arr is not None:
        logo_gray = _rgb_to_gray_ndarray(img_arr)

    img_w = ocr_result.image_width
    img_h = ocr_result.image_height
    if (img_w <= 0 or img_h <= 0) and img_arr is not None:
        img_h, img_w = img_arr.shape[:2]
    elif (img_w <= 0 or img_h <= 0) and logo_gray is not None:
        img_h, img_w = logo_gray.shape[:2]
    if img_w <= 0:
        img_w = max(1, int(round(page_geom.width_pt)))
    if img_h <= 0:
        img_h = max(1, int(round(page_geom.height_pt)))

    sx = page_geom.width_pt / float(img_w)
    sy = page_geom.height_pt / float(img_h)

    if known_skew_angle is not None:
        skew_angle = float(known_skew_angle)
    else:
        skew_angle = float(ocr_result.angle_deg or 0.0)
        if abs(skew_angle) < 0.5 and img_arr is not None:
            skew_angle = estimate_skew_angle(img_arr, min_angle_deg=0.5, max_angle_deg=15.0)

    if ocr_result.is_empty:
        return PageIR(
            page_index=page_geom.page_index,
            geometry=page_geom,
            blocks=[],
            source_kind="ocr",
            skew_angle_deg=skew_angle,
            warnings=warnings,
        )

    # Flatten words with back-reference to line index for table detection
    all_words: list[OCRWord] = []
    word_to_line_idx: list[int] = []
    for li, line in enumerate(ocr_result.lines):
        if line.words:
            for w in line.words:
                all_words.append(w)
                word_to_line_idx.append(li)
        else:
            all_words.append(OCRWord(text=line.text, bbox=line.bbox, confidence=line.confidence))
            word_to_line_idx.append(li)

    # Closed-grid table detection (strict gate + anti-photo texture & 2D density double gate)
    table_blocks: list[TableBlock] = []
    consumed_words: set[int] = set()
    if img_arr is not None or logo_gray is not None:
        table_blocks, consumed_words = _detect_closed_grid_tables(
            img_arr, all_words, sx, sy, gray=logo_gray
        )

    # Build remaining non-table OCR lines in PDF point coordinates (derotated if OCR reported tilt)
    consumed_line_indices: set[int] = set()
    line_word_counts: dict[int, int] = {}
    line_consumed_counts: dict[int, int] = {}
    for wi, li in enumerate(word_to_line_idx):
        line_word_counts[li] = line_word_counts.get(li, 0) + 1
        if wi in consumed_words:
            line_consumed_counts[li] = line_consumed_counts.get(li, 0) + 1
    for li, total_cnt in line_word_counts.items():
        if line_consumed_counts.get(li, 0) >= total_cnt:
            consumed_line_indices.add(li)

    cx = img_w * 0.5
    cy = img_h * 0.5
    coord_angle = float(ocr_result.angle_deg or 0.0)
    if not (0.5 <= abs(coord_angle) <= 15.0):
        coord_angle = 0.0

    pt_lines: list[dict[str, Any]] = []
    for li, line in enumerate(ocr_result.lines):
        if li in consumed_line_indices:
            continue
        if line.words:
            if line_consumed_counts.get(li, 0) > 0:
                active_words = [
                    all_words[wi]
                    for wi, wli in enumerate(word_to_line_idx)
                    if wli == li and wi not in consumed_words
                ]
            else:
                active_words = list(line.words)

            if not active_words:
                continue

            # Filter isolated graphic logo false-OCR tokens on short lines (e.g. publisher emblem)
            if logo_gray is not None and len(active_words) >= 2:
                filtered_words = [
                    w for w in active_words if not is_graphic_logo_word(w, active_words, logo_gray)
                ]
                if not filtered_words:
                    continue
                if len(filtered_words) != len(active_words):
                    active_words = filtered_words
                    text = rejoin_ocr_words(active_words)
                    raw_bbox = (
                        min(w.bbox[0] for w in active_words),
                        min(w.bbox[1] for w in active_words),
                        max(w.bbox[2] for w in active_words),
                        max(w.bbox[3] for w in active_words),
                    )
                elif line_consumed_counts.get(li, 0) > 0:
                    text = rejoin_ocr_words(active_words)
                    raw_bbox = (
                        min(w.bbox[0] for w in active_words),
                        min(w.bbox[1] for w in active_words),
                        max(w.bbox[2] for w in active_words),
                        max(w.bbox[3] for w in active_words),
                    )
                else:
                    text = line.text.strip()
                    raw_bbox = line.bbox
            elif line_consumed_counts.get(li, 0) > 0:
                text = rejoin_ocr_words(active_words)
                raw_bbox = (
                    min(w.bbox[0] for w in active_words),
                    min(w.bbox[1] for w in active_words),
                    max(w.bbox[2] for w in active_words),
                    max(w.bbox[3] for w in active_words),
                )
            else:
                text = line.text.strip()
                raw_bbox = line.bbox
            px_words = active_words
        else:
            text = line.text.strip()
            raw_bbox = line.bbox
            px_words = [OCRWord(text=text, bbox=raw_bbox, confidence=line.confidence)]

        if not text:
            continue

        norm_px = _derotate_bbox(raw_bbox, cx, cy, coord_angle)
        x0 = max(0.0, norm_px[0] * sx)
        y0 = max(0.0, norm_px[1] * sy)
        x1 = min(page_geom.width_pt, norm_px[2] * sx)
        y1 = min(page_geom.height_pt, norm_px[3] * sy)
        h_pt = max(y1 - y0, 4.0)
        font_size_pt = max(6.0, min(72.0, round(h_pt * 0.78, 1)))
        pt_lines.append(
            {
                "text": text,
                "bbox": (x0, y0, x1, y1),
                "px_bbox": raw_bbox,
                "px_words": px_words,
                "h": h_pt,
                "yc": (y0 + y1) * 0.5,
                "font_size": font_size_pt,
            }
        )

    # Y-center same-row clustering (accurately merges left-column text & right/left page numbers)
    merged_rows = _cluster_lines_by_y_center(pt_lines)
    merged_rows = _filter_row_graphic_logos(merged_rows, logo_gray)

    # Generic bidirectional TOC detection & high-precision tab-stop reconstruction
    para_blocks: list[ParagraphBlock] = []
    detected_toc = False
    if merged_rows and not table_blocks:
        toc_blocks, detected_toc = _detect_and_rebuild_toc(merged_rows, page_geom)
        if detected_toc:
            para_blocks = toc_blocks

    # Standard body/heading paragraph reconstruction (when not a TOC page)
    auto_hdr_rec = None
    auto_ftr_rec = None
    auto_hdr_cand = None
    auto_ftr_cand = None
    if auto_hf and merged_rows and not detected_toc:
        (
            merged_rows,
            auto_hdr_rec,
            auto_ftr_rec,
            auto_hdr_cand,
            auto_ftr_cand,
        ) = extract_smart_hf_from_rows(
            merged_rows,
            page_geom,
            gray_arr=logo_gray,
            img_w_px=img_w,
            page_index=page_geom.page_index,
            source_page_index=source_page_index,
        )

    if merged_rows and not detected_toc:
        merged_rows = _strip_outer_margin_numbers(merged_rows, page_geom)

    if merged_rows and not detected_toc:
        heights = [r["h"] for r in merged_rows]
        med_h = statistics.median(heights)
        med_fs = max(6.0, min(72.0, round(med_h * 0.78, 1)))
        canonical_body_fs = _canonical_body_font_size(med_fs)

        x0s = sorted(r["bbox"][0] for r in merged_rows)
        x1s = sorted(r["bbox"][2] for r in merged_rows)
        content_left = x0s[max(0, int(len(x0s) * 0.1))]
        content_right = x1s[min(len(x1s) - 1, int(len(x1s) * 0.9))]
        content_w = max(content_right - content_left, page_geom.width_pt * 0.4)

        for r in merged_rows:
            r["align"] = _infer_alignment(
                r["bbox"][0], r["bbox"][2], page_geom.width_pt, content_left, content_right
            )

        # Group visual lines into paragraphs
        last_row_idx = len(merged_rows) - 1
        groups: list[list[dict[str, Any]]] = [[merged_rows[0]]]
        for r_idx, row in enumerate(merged_rows[1:], start=1):
            prev_group = groups[-1]
            prev = prev_group[-1]
            v_gap = row["bbox"][1] - prev["bbox"][3]
            h_ratio = row["h"] / max(prev["h"], 1.0)
            same_size = 0.72 <= h_ratio <= 1.38
            same_align = row["align"] == prev["align"]
            is_indented_start = (
                row["align"] == "left"
                and (row["bbox"][0] - content_left) > med_h * 1.25
                and (row["bbox"][0] - prev["bbox"][0]) > med_h * 0.8
            )
            prev_short = (
                prev["align"] == "left"
                and (content_right - prev["bbox"][2]) > max(content_w * 0.22, med_h * 4.0)
            )
            blocked_by_table = any(
                prev["bbox"][3] <= tb.bbox[1] <= row["bbox"][1] for tb in table_blocks
            )
            isolated_cand_edge = (
                (r_idx == 1 and auto_hdr_cand is not None)
                or (r_idx == last_row_idx and auto_ftr_cand is not None)
            )

            can_merge = (
                not isolated_cand_edge
                and not blocked_by_table
                and same_size
                and same_align
                and row["align"] == "left"
                and -med_h * 0.2 <= v_gap <= max(med_h * 0.85, 6.0)
                and not is_indented_start
                and not prev_short
            )
            if can_merge:
                prev_group.append(row)
            else:
                groups.append([row])

        for grp in groups:
            text = grp[0]["text"]
            for line_item in grp[1:]:
                text = _merge_line_texts(text, line_item["text"])
            text = normalize_cjk_quotes(text)

            bx0 = min(item["bbox"][0] for item in grp)
            by0 = min(item["bbox"][1] for item in grp)
            bx1 = max(item["bbox"][2] for item in grp)
            by1 = max(item["bbox"][3] for item in grp)
            raw_avg_fs = round(sum(item["font_size"] for item in grp) / len(grp), 1)
            align = grp[0]["align"]

            heading_level = 0
            bold = False
            if len(grp) <= 2 and len(text) <= 80:
                if raw_avg_fs >= med_fs * 1.35:
                    heading_level = 1
                    bold = True
                elif raw_avg_fs >= med_fs * 1.18:
                    heading_level = 2
                    bold = True

            # Smooth body font sizes within ±15% of page median to eliminate OCR line jitter
            if heading_level == 0:
                final_fs = _snap_body_font_size(raw_avg_fs, med_fs, canonical_body_fs)
            else:
                final_fs = round(raw_avg_fs * 2.0) / 2.0

            first_indent = 0.0
            if align == "left" and heading_level == 0:
                delta = grp[0]["bbox"][0] - content_left
                if final_fs * 1.2 <= delta <= final_fs * 3.5:
                    first_indent = round(delta, 1)

            para_blocks.append(
                _make_paragraph_block(
                    text=text,
                    bbox=(bx0, by0, bx1, by1),
                    font_size_pt=final_fs,
                    bold=bold,
                    alignment=align,
                    heading_level=heading_level,
                    space_after_pt=6.0 if heading_level else 4.0,
                    first_line_indent_pt=first_indent,
                )
            )

    blocks: list[PageBlock] = []
    blocks.extend(para_blocks)
    blocks.extend(table_blocks)
    blocks.sort(key=lambda b: (b.bbox[1], b.bbox[0]))

    page_ir_kwargs: dict[str, Any] = {
        "page_index": page_geom.page_index,
        "geometry": page_geom,
        "blocks": blocks,
        "source_kind": "ocr",
        "skew_angle_deg": skew_angle,
        "warnings": warnings,
    }
    page_dc_fields = getattr(PageIR, "__dataclass_fields__", {})
    if detected_toc:
        if "page_role" in page_dc_fields:
            page_ir_kwargs["page_role"] = "toc"
        if "book_role" in page_dc_fields:
            page_ir_kwargs["book_role"] = "toc"

    out_ir = PageIR(**page_ir_kwargs)
    if auto_hf:
        setattr(out_ir, "_auto_hf_checked", True)
        if auto_hdr_rec is not None:
            out_ir.header_text = auto_hdr_rec.text
            out_ir.has_page_header = bool(auto_hdr_rec.text.strip())
            setattr(out_ir, "_auto_hdr_rec", auto_hdr_rec)
        if auto_ftr_rec is not None:
            out_ir.footer_text = auto_ftr_rec.text
            setattr(out_ir, "_auto_ftr_rec", auto_ftr_rec)
        if auto_hdr_cand is not None:
            setattr(out_ir, "_auto_hdr_cand", auto_hdr_cand)
        if auto_ftr_cand is not None:
            setattr(out_ir, "_auto_ftr_cand", auto_ftr_cand)
    return out_ir
