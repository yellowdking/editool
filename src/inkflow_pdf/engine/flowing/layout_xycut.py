"""Style cue extraction, XY-cut column partitioning, and line merging for Flowing mode."""

from __future__ import annotations

import math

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

from .utils import (
    _FAST_TEXT_DICT_FLAGS,
    _bbox_area,
    _bbox_inter_area,
    _clean_cjk_spaces,
    _color_luminance,
    _int_color_to_hex,
    _is_cjk_char,
    _normalize_title_key,
    _point_in_any_bbox,
    _sanitize_xml_text,
    _strip_subset_prefix,
)

# ---------------------------------------------------------------------------
# Native Page Parser (In-Memory PageIR + XY-Cut Multi-Column Reading Order)
# ---------------------------------------------------------------------------


def _rgb_float_to_hex(color: Any) -> str | None:
    if not color or not isinstance(color, (tuple, list)):
        return None
    if len(color) == 3:
        r, g, b = (int(round(max(0.0, min(1.0, float(c))) * 255)) for c in color)
        if r >= 250 and g >= 250 and b >= 250:
            return None
        return f"{r:02X}{g:02X}{b:02X}"
    if len(color) == 1:
        g = int(round(max(0.0, min(1.0, float(color[0]))) * 255))
        if g >= 250:
            return None
        return f"{g:02X}{g:02X}{g:02X}"
    return None


def _annot_target_bboxes(annot: Any, page_rect: pymupdf.Rect) -> list[BBox]:
    """Extract quadpoint bboxes (or fallback rect) for Highlight/StrikeOut/Underline annotations."""
    boxes: list[BBox] = []
    try:
        verts = getattr(annot, "vertices", None)
        if verts and len(verts) >= 4 and len(verts) % 4 == 0:
            for i in range(0, len(verts), 4):
                pts = verts[i : i + 4]
                xs = [float(p[0]) if isinstance(p, (tuple, list)) else float(p.x) for p in pts]
                ys = [float(p[1]) if isinstance(p, (tuple, list)) else float(p.y) for p in pts]
                qr = pymupdf.Rect(min(xs), min(ys), max(xs), max(ys)) & page_rect
                if not qr.is_empty:
                    boxes.append((float(qr.x0), float(qr.y0), float(qr.x1), float(qr.y1)))
    except Exception:
        boxes = []
    if not boxes:
        try:
            ar = pymupdf.Rect(annot.rect) & page_rect
            if not ar.is_empty:
                boxes.append((float(ar.x0), float(ar.y0), float(ar.x1), float(ar.y1)))
        except Exception:
            pass
    return boxes


def _extract_page_style_cues(
    fitz_page: pymupdf.Page,
    table_bboxes: Sequence[BBox],
    *,
    body_clip_bbox: BBox | None = None,
) -> tuple[
    list[tuple[float, float, float]],
    list[tuple[BBox, str]],
    list[BBox],
    list[BBox],
]:
    """Extract (horiz_strokes, highlight_fills, strikeout_boxes, underline_boxes) outside tables."""
    rect = (pymupdf.Rect(body_clip_bbox) & fitz_page.rect) if body_clip_bbox is not None else fitz_page.rect
    if rect.is_empty:
        return [], [], [], []
    page_w = max(float(rect.width), 1.0)
    horiz_strokes: list[tuple[float, float, float]] = []
    highlight_fills: list[tuple[BBox, str]] = []
    strikeout_boxes: list[BBox] = []
    underline_boxes: list[BBox] = []

    try:
        drawings = fitz_page.get_drawings()
    except Exception:
        drawings = []

    for d in drawings:
        stroke_col = d.get("color")
        fill_col = d.get("fill")
        if stroke_col is None and fill_col is None:
            continue

        # 1. Inline background highlight fills (non-white light/pastel pills & marker rectangles)
        if fill_col is not None:
            fill_hex = _rgb_float_to_hex(fill_col)
            drect = d.get("rect")
            if fill_hex and drect is not None:
                dr = pymupdf.Rect(drect) & rect
                if not dr.is_empty and 4.0 <= dr.width <= page_w * 0.92 and 5.0 <= dr.height <= 36.0:
                    cx, cy = (float(dr.x0) + float(dr.x1)) * 0.5, (float(dr.y0) + float(dr.y1)) * 0.5
                    if not _point_in_any_bbox(cx, cy, table_bboxes, pad=2.0):
                        r_v = int(fill_hex[0:2], 16)
                        g_v = int(fill_hex[2:4], 16)
                        b_v = int(fill_hex[4:6], 16)
                        lum = 0.299 * r_v + 0.587 * g_v + 0.114 * b_v
                        if lum >= 115.0:
                            highlight_fills.append(((float(dr.x0), float(dr.y0), float(dr.x1), float(dr.y1)), fill_hex))

        # 2. Thin horizontal strokes & thin filled bars (underline / strikethrough candidates)
        for item in d.get("items") or ():
            if not item:
                continue
            if item[0] == "l" and len(item) >= 3:
                p1, p2 = item[1], item[2]
                if abs(p2.y - p1.y) <= 1.8 and 5.0 <= abs(p2.x - p1.x) <= page_w * 0.90:
                    x0, x1 = min(float(p1.x), float(p2.x)), max(float(p1.x), float(p2.x))
                    y = (float(p1.y) + float(p2.y)) * 0.5
                    if not (rect.y0 <= y <= rect.y1 and x1 >= rect.x0 and x0 <= rect.x1):
                        continue
                    if not _point_in_any_bbox((x0 + x1) * 0.5, y, table_bboxes, pad=2.0):
                        horiz_strokes.append((x0, y, x1))
            elif item[0] == "re" and len(item) >= 2:
                rr = pymupdf.Rect(item[1]) & rect
                if not rr.is_empty and 0.2 <= rr.height <= 2.6 and 5.0 <= rr.width <= page_w * 0.90:
                    x0, x1 = float(rr.x0), float(rr.x1)
                    y = (float(rr.y0) + float(rr.y1)) * 0.5
                    if not _point_in_any_bbox((x0 + x1) * 0.5, y, table_bboxes, pad=2.0):
                        horiz_strokes.append((x0, y, x1))

    # 3. PDF /Highlight, /StrikeOut, /Underline annotations
    try:
        for annot in fitz_page.annots() or ():
            atype = getattr(annot, "type", None) or (-1, "")
            acode = int(atype[0]) if len(atype) >= 1 and atype[0] is not None else -1
            aname = str(atype[1] if len(atype) >= 2 else "").lower()
            tboxes = _annot_target_bboxes(annot, rect)
            if not tboxes:
                continue
            if acode == 8 or "highlight" in aname:
                cols = getattr(annot, "colors", None) or {}
                h_hex = _rgb_float_to_hex(cols.get("stroke") or cols.get("fill")) or "FFF176"
                for tb in tboxes:
                    if not _point_in_any_bbox((tb[0] + tb[2]) * 0.5, (tb[1] + tb[3]) * 0.5, table_bboxes, pad=1.0):
                        highlight_fills.append((tb, h_hex))
            elif acode == 11 or "strike" in aname:
                strikeout_boxes.extend(tboxes)
            elif acode in (9, 10) or "underline" in aname or "squiggly" in aname:
                underline_boxes.extend(tboxes)
    except Exception:
        pass

    return horiz_strokes, highlight_fills, strikeout_boxes, underline_boxes


def _span_is_underlined(
    bbox: BBox,
    underline_segs: list[tuple[float, float, float]],
) -> bool:
    if not underline_segs:
        return False
    sx0, sy0, sx1, sy1 = bbox
    sw = max(sx1 - sx0, 1.0)
    sh = max(sy1 - sy0, 4.0)
    y_min = max(sy0 + sh * 0.76, sy1 - 2.5)
    for ux0, uy, ux1 in underline_segs:
        if y_min <= uy <= (sy1 + 3.0):
            ov = max(0.0, min(sx1, ux1) - max(sx0, ux0))
            if ov / sw >= 0.68:
                return True
    return False


def _span_is_struck(
    bbox: BBox,
    horiz_segs: list[tuple[float, float, float]],
) -> bool:
    if not horiz_segs:
        return False
    sx0, sy0, sx1, sy1 = bbox
    sw = max(sx1 - sx0, 1.0)
    sh = max(sy1 - sy0, 4.0)
    y_lo = sy0 + sh * 0.24
    y_hi = min(sy0 + sh * 0.73, sy1 - 2.6)
    if y_hi < y_lo:
        return False
    for ux0, uy, ux1 in horiz_segs:
        if y_lo <= uy <= y_hi:
            ov = max(0.0, min(sx1, ux1) - max(sx0, ux0))
            if ov / sw >= 0.65:
                return True
    return False


def _span_overlaps_boxes(bbox: BBox, boxes: Sequence[BBox], min_ratio: float = 0.45) -> bool:
    if not boxes:
        return False
    s_area = max(_bbox_area(bbox), 1.0)
    for b in boxes:
        if _bbox_inter_area(bbox, b) / s_area >= min_ratio:
            return True
    return False


def _span_highlight_hex(bbox: BBox, highlight_fills: Sequence[tuple[BBox, str]]) -> str | None:
    if not highlight_fills:
        return None
    s_area = max(_bbox_area(bbox), 1.0)
    best_hex: str | None = None
    best_ratio = 0.0
    for hbox, hhex in highlight_fills:
        ratio = _bbox_inter_area(bbox, hbox) / s_area
        if ratio >= 0.45 and ratio > best_ratio:
            best_ratio = ratio
            best_hex = hhex
    return best_hex


def _extract_native_text_lines(
    fitz_page: pymupdf.Page,
    suppression_bboxes: Sequence[BBox],
    options: ConvertOptions,
    removed_wm_texts: Sequence[str],
    horiz_strokes: list[tuple[float, float, float]],
    highlight_fills: Sequence[tuple[BBox, str]] = (),
    strikeout_boxes: Sequence[BBox] = (),
    underline_boxes: Sequence[BBox] = (),
    body_clip_bbox: BBox | None = None,
) -> list[dict[str, Any]]:
    """Extract visual text lines clipped to body_clip_bbox/page.rect, excluding suppressed tables/H-F/watermarks."""
    rect = (pymupdf.Rect(body_clip_bbox) & fitz_page.rect) if body_clip_bbox is not None else fitz_page.rect
    if rect.is_empty:
        return []
    wm_set = {_normalize_title_key(w) for w in removed_wm_texts if w}
    raw_lines: list[dict[str, Any]] = []

    # Extract with page.rect (not cropped to body_clip_bbox) so spans straddling a margin
    # evaluate their full unclipped center point rather than being sliced into partial chars.
    tdict = fitz_page.get_text("dict", clip=fitz_page.rect, flags=_FAST_TEXT_DICT_FLAGS)
    for blk in tdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or []:
            # Defense-in-depth diagonal watermark check
            dvec = line.get("dir", (1.0, 0.0))
            is_diag = False
            if isinstance(dvec, (list, tuple)) and len(dvec) >= 2:
                angle = abs(math.degrees(math.atan2(float(dvec[1]), float(dvec[0])))) % 180.0
                if 15.0 <= angle <= 75.0 or 105.0 <= angle <= 165.0:
                    is_diag = True
            if options.remove_watermarks and is_diag:
                continue

            kept_spans: list[dict[str, Any]] = []
            pending_fw_spaces = 0
            for sp in line.get("spans") or []:
                raw_txt = _sanitize_xml_text(str(sp.get("text") or ""))
                if not raw_txt:
                    continue
                if not raw_txt.strip():
                    # Track leading fullwidth space-only span (\u3000+) at line start
                    if not kept_spans and "\u3000" in raw_txt:
                        pending_fw_spaces += raw_txt.count("\u3000")
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                sr = pymupdf.Rect(sb) & fitz_page.rect
                if sr.is_empty:
                    continue
                sbbox: BBox = (float(sr.x0), float(sr.y0), float(sr.x1), float(sr.y1))
                cx = (float(sb[0]) + float(sb[2])) * 0.5
                cy = (float(sb[1]) + float(sb[3])) * 0.5
                if body_clip_bbox is not None:
                    if not (body_clip_bbox[0] <= cx <= body_clip_bbox[2] and body_clip_bbox[1] <= cy <= body_clip_bbox[3]):
                        continue

                # Intercept table & header/footer text BEFORE paragraph reconstruction
                if _point_in_any_bbox(cx, cy, suppression_bboxes, pad=2.0):
                    continue

                # Defense-in-depth tiled watermark check
                if options.remove_watermarks and wm_set:
                    if _normalize_title_key(raw_txt) in wm_set and _color_luminance(sp.get("color")) >= 135.0:
                        continue

                if pending_fw_spaces > 0 and not kept_spans:
                    raw_txt = ("\u3000" * pending_fw_spaces) + raw_txt
                    pending_fw_spaces = 0

                font_name = _strip_subset_prefix(str(sp.get("font") or ""))
                flags = int(sp.get("flags", 0))
                fl = font_name.lower()
                is_bold = bool(flags & 16) or any(
                    k in fl for k in ("bold", "heavy", "black", "demi", "semibold", "msyhbd", "simhei", "fzht")
                )
                is_italic = bool(flags & 2) or any(k in fl for k in ("italic", "oblique", "slant"))
                fs = round(max(4.5, min(72.0, float(sp.get("size", 10.5) or 10.5))), 1)
                color_hex = _int_color_to_hex(sp.get("color"))
                is_under = _span_is_underlined(sbbox, horiz_strokes) or _span_overlaps_boxes(sbbox, underline_boxes, 0.45)
                is_strike = _span_is_struck(sbbox, horiz_strokes) or _span_overlaps_boxes(sbbox, strikeout_boxes, 0.45)
                bg_hex = _span_highlight_hex(sbbox, highlight_fills)

                kept_spans.append(
                    {
                        "text": _clean_cjk_spaces(raw_txt),
                        "bbox": sbbox,
                        "font_name": font_name,
                        "font_size_pt": fs,
                        "flags": flags,
                        "bold": is_bold,
                        "italic": is_italic,
                        "underline": is_under,
                        "strikethrough": is_strike,
                        "bg_color_hex": bg_hex,
                        "color_hex": color_hex,
                    }
                )

            if not kept_spans:
                continue

            lx0 = min(s["bbox"][0] for s in kept_spans)
            ly0 = min(s["bbox"][1] for s in kept_spans)
            lx1 = max(s["bbox"][2] for s in kept_spans)
            ly1 = max(s["bbox"][3] for s in kept_spans)
            med_fs = round(statistics.median([s["font_size_pt"] for s in kept_spans]), 1)

            raw_lines.append(
                {
                    "bbox": (lx0, ly0, lx1, ly1),
                    "spans": kept_spans,
                    "font_size_pt": med_fs,
                    "h": max(4.0, ly1 - ly0),
                }
            )

    return raw_lines


def _split_line_across_gutter(
    line: dict[str, Any],
    gutter_x: float,
    gutter_tol: float = 2.0,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """If a single PyMuPDF line accidentally merges left & right columns across a gutter, split its spans."""
    left_spans = [s for s in line["spans"] if (s["bbox"][0] + s["bbox"][2]) * 0.5 < gutter_x]
    right_spans = [s for s in line["spans"] if (s["bbox"][0] + s["bbox"][2]) * 0.5 >= gutter_x]
    if not left_spans or not right_spans:
        return None, None
    max_left_x1 = max(s["bbox"][2] for s in left_spans)
    min_right_x0 = min(s["bbox"][0] for s in right_spans)
    # Require a genuine empty gap at gutter_x (wide enough to be a column gutter)
    if (min_right_x0 - max_left_x1) < max(8.0, gutter_tol):
        return None, None

    def _make_sub(sps: list[dict[str, Any]]) -> dict[str, Any]:
        bx0 = min(s["bbox"][0] for s in sps)
        by0 = min(s["bbox"][1] for s in sps)
        bx1 = max(s["bbox"][2] for s in sps)
        by1 = max(s["bbox"][3] for s in sps)
        return {
            "bbox": (bx0, by0, bx1, by1),
            "spans": sps,
            "font_size_pt": round(statistics.median([s["font_size_pt"] for s in sps]), 1),
            "h": max(4.0, by1 - by0),
        }

    return _make_sub(left_spans), _make_sub(right_spans)


def _find_vertical_gutter(
    items: list[dict[str, Any]],
    page_w: float,
    *,
    strict_multi_col: bool = False,
) -> float | None:
    """Detect a clean vertical column gutter X-coordinate inside a horizontal band."""
    text_items = [it for it in items if it["kind"] == "line"]
    min_lines = 4 if not strict_multi_col else 2
    if len(text_items) < min_lines:
        return None

    bx0 = min(it["bbox"][0] for it in items)
    bx1 = max(it["bbox"][2] for it in items)
    bw = bx1 - bx0
    if bw < page_w * 0.48:
        return None

    # Discretize X range [bx0, bx1] at 1pt bins
    bins = max(20, int(math.ceil(bw)))
    occ = [0] * bins
    for it in items:
        ix0 = max(0, min(bins - 1, int(math.floor(it["bbox"][0] - bx0))))
        ix1 = max(ix0 + 1, min(bins, int(math.ceil(it["bbox"][2] - bx0))))
        for i in range(ix0, ix1):
            occ[i] += 1

    # Search central zone [25% .. 75%] of band width for widest zero-occupancy gutter
    z_start = int(bins * 0.25)
    z_end = int(bins * 0.75)
    min_gutter = max(8.0, page_w * 0.015)

    best_gap: tuple[int, int] | None = None
    in_gap = False
    gs = 0
    for i in range(z_start, z_end):
        if occ[i] == 0:
            if not in_gap:
                in_gap = True
                gs = i
        else:
            if in_gap:
                if (i - gs) >= min_gutter and (best_gap is None or (i - gs) > (best_gap[1] - best_gap[0])):
                    best_gap = (gs, i)
                in_gap = False
    if in_gap and (z_end - gs) >= min_gutter:
        if best_gap is None or (z_end - gs) > (best_gap[1] - best_gap[0]):
            best_gap = (gs, z_end)

    if best_gap is None:
        return None

    cut_x = bx0 + (best_gap[0] + best_gap[1]) * 0.5
    left_lines = [it for it in text_items if it["bbox"][2] <= cut_x + 1.0]
    right_lines = [it for it in text_items if it["bbox"][0] >= cut_x - 1.0]
    if len(left_lines) < 2 or len(right_lines) < 2:
        return None

    # Ensure both sides actually span vertical space (not a single left/right header row)
    left_y_span = max(it["bbox"][3] for it in left_lines) - min(it["bbox"][1] for it in left_lines)
    right_y_span = max(it["bbox"][3] for it in right_lines) - min(it["bbox"][1] for it in right_lines)
    if left_y_span < 14.0 or right_y_span < 14.0:
        return None

    return cut_x


def _split_horizontal_bands(items: list[dict[str, Any]], gap_tol: float = 1.0) -> list[list[dict[str, Any]]]:
    """Partition items into non-overlapping top-to-bottom horizontal bands."""
    if not items:
        return []
    ordered = sorted(items, key=lambda it: (it["bbox"][1], it["bbox"][0]))
    bands: list[list[dict[str, Any]]] = [[ordered[0]]]
    curr_max_y = ordered[0]["bbox"][3]

    for it in ordered[1:]:
        if it["bbox"][1] >= curr_max_y + gap_tol:
            bands.append([it])
            curr_max_y = it["bbox"][3]
        else:
            bands[-1].append(it)
            curr_max_y = max(curr_max_y, it["bbox"][3])
    return bands


def _xy_cut_partition(
    items: list[dict[str, Any]],
    page_w: float,
    *,
    strict_multi_col: bool = False,
    depth: int = 0,
    in_column: bool = False,
) -> list[tuple[list[dict[str, Any]], bool]]:
    """Recursive XY-Cut returning ordered (leaf_items, is_narrow_column) partitions."""
    if not items:
        return []
    if len(items) == 1 or depth >= 6:
        return [(items, in_column)]

    # Step 1: Try horizontal band cut first (separates full-width titles/abstracts/figures from 2-col body)
    bands = _split_horizontal_bands(items, gap_tol=0.5)
    if len(bands) > 1:
        # Check if ALL consecutive bands share a common vertical gutter (e.g. two columns with aligned rows!)
        # If the whole region ALREADY has a clean vertical gutter AND >= 2 lines per side,
        # cutting vertically BEFORE horizontal bands prevents left-right-left-right row interleaving!
        whole_gutter = _find_vertical_gutter(items, page_w, strict_multi_col=strict_multi_col)
        if whole_gutter is not None:
            left = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 < whole_gutter]
            right = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 >= whole_gutter]
            if left and right:
                return _xy_cut_partition(
                    left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                ) + _xy_cut_partition(
                    right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                )

        # Otherwise separate into spanning vs columnar horizontal bands!
        # Group consecutive bands that don't cross a shared center gutter so aligned 2-col paragraphs stay together!
        merged_bands = _coalesce_columnar_bands(bands, page_w, strict_multi_col=strict_multi_col)
        result: list[tuple[list[dict[str, Any]], bool]] = []
        for b in merged_bands:
            if len(b) == len(items):
                result.append((b, in_column))
            else:
                result.extend(
                    _xy_cut_partition(
                        b, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=in_column
                    )
                )
        return result

    # Step 2: Single horizontal band — try vertical gutter cut!
    cut_x = _find_vertical_gutter(items, page_w, strict_multi_col=strict_multi_col)
    if cut_x is not None:
        left = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 < cut_x]
        right = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 >= cut_x]
        if left and right:
            return _xy_cut_partition(
                left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
            ) + _xy_cut_partition(
                right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
            )

    # Step 3: Check if a few wide lines accidentally fused across a clear two-column center gutter
    text_items = [it for it in items if it["kind"] == "line"]
    if len(text_items) >= 4:
        mid_x = page_w * 0.5
        # Try splitting any PyMuPDF line that contains spans on both sides of mid_x with a wide gap
        split_any = False
        expanded: list[dict[str, Any]] = []
        for it in items:
            if it["kind"] == "line" and it["bbox"][0] < mid_x - 10.0 and it["bbox"][2] > mid_x + 10.0:
                l_sub, r_sub = _split_line_across_gutter(it["payload"], mid_x, gutter_tol=10.0)
                if l_sub is not None and r_sub is not None:
                    expanded.append({"kind": "line", "bbox": l_sub["bbox"], "payload": l_sub})
                    expanded.append({"kind": "line", "bbox": r_sub["bbox"], "payload": r_sub})
                    split_any = True
                    continue
            expanded.append(it)
        if split_any:
            cut2 = _find_vertical_gutter(expanded, page_w, strict_multi_col=strict_multi_col)
            if cut2 is not None:
                left = [it for it in expanded if (it["bbox"][0] + it["bbox"][2]) * 0.5 < cut2]
                right = [it for it in expanded if (it["bbox"][0] + it["bbox"][2]) * 0.5 >= cut2]
                if left and right:
                    return _xy_cut_partition(
                        left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                    ) + _xy_cut_partition(
                        right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                    )

    return [(items, in_column)]


def _coalesce_columnar_bands(
    bands: list[list[dict[str, Any]]],
    page_w: float,
    *,
    strict_multi_col: bool = False,
) -> list[list[dict[str, Any]]]:
    """Merge consecutive horizontal bands that belong to the same multi-column section.

    Critical for T02 (two-column papers whose left & right lines share the exact same Y baseline):
    without coalescing, horizontal banding would slice each row into its own band and read
    Left-Row1 -> Right-Row1 -> Left-Row2 -> Right-Row2 (destroying reading order LIS!).
    By coalescing consecutive non-spanning bands, the entire two-column body stays one block
    and gets cleanly cut vertically into Left-Column (top-to-bottom) then Right-Column!
    """
    if len(bands) <= 1:
        return bands

    # Estimate page center gutter candidate from all non-spanning items
    mid_x = page_w * 0.5

    def _band_is_spanning(band: list[dict[str, Any]]) -> bool:
        # Check if any item in this band crosses the center zone cleanly without a wide internal gap
        for it in band:
            x0, _, x1, _ = it["bbox"]
            if x0 < mid_x - 14.0 and x1 > mid_x + 14.0:
                if it["kind"] == "line":
                    l_sub, r_sub = _split_line_across_gutter(it["payload"], mid_x, gutter_tol=10.0)
                    if l_sub is not None and r_sub is not None:
                        continue
                return True
        return False

    grouped: list[list[dict[str, Any]]] = []
    curr_non_spanning: list[dict[str, Any]] = []
    curr_spanning_lines: list[dict[str, Any]] = []

    for band in bands:
        if _band_is_spanning(band):
            if curr_non_spanning:
                grouped.append(curr_non_spanning)
                curr_non_spanning = []
            # Coalesce consecutive full-width text-line bands (e.g. multi-line abstracts/paragraphs)
            if all(it["kind"] == "line" for it in band):
                curr_spanning_lines.extend(band)
            else:
                if curr_spanning_lines:
                    grouped.append(curr_spanning_lines)
                    curr_spanning_lines = []
                grouped.append(band)
        else:
            # If band is a single left-side tail line directly continuing a full-width paragraph
            # (e.g. wrapped short final line or lone closing punctuation '：'), keep it attached!
            if (
                curr_spanning_lines
                and len(band) == 1
                and band[0]["kind"] == "line"
                and band[0]["bbox"][0] < mid_x - 14.0
                and (band[0]["bbox"][1] - max(it["bbox"][3] for it in curr_spanning_lines)) <= 18.0
            ):
                curr_spanning_lines.append(band[0])
                continue
            if curr_spanning_lines:
                grouped.append(curr_spanning_lines)
                curr_spanning_lines = []
            curr_non_spanning.extend(band)

    if curr_spanning_lines:
        grouped.append(curr_spanning_lines)
    if curr_non_spanning:
        grouped.append(curr_non_spanning)

    # Re-expand any accidentally-joined two-column lines inside non-spanning groups
    expanded_groups: list[list[dict[str, Any]]] = []
    for grp in grouped:
        expanded: list[dict[str, Any]] = []
        for it in grp:
            if it["kind"] == "line" and it["bbox"][0] < mid_x - 14.0 and it["bbox"][2] > mid_x + 14.0:
                l_sub, r_sub = _split_line_across_gutter(it["payload"], mid_x, gutter_tol=10.0)
                if l_sub is not None and r_sub is not None:
                    expanded.append({"kind": "line", "bbox": l_sub["bbox"], "payload": l_sub})
                    expanded.append({"kind": "line", "bbox": r_sub["bbox"], "payload": r_sub})
                    continue
            expanded.append(it)
        expanded_groups.append(expanded)

    # Coalesce adjacent pure-line groups when NEITHER group actually contains a multi-column vertical gutter
    # (prevents single-column pages from splitting short lines / lists away from neighboring full-width lines)
    final_groups: list[list[dict[str, Any]]] = []
    for grp in expanded_groups:
        if (
            final_groups
            and all(it["kind"] == "line" for it in final_groups[-1])
            and all(it["kind"] == "line" for it in grp)
            and _find_vertical_gutter(final_groups[-1], page_w, strict_multi_col=strict_multi_col) is None
            and _find_vertical_gutter(grp, page_w, strict_multi_col=strict_multi_col) is None
        ):
            final_groups[-1].extend(grp)
        else:
            final_groups.append(grp)

    return final_groups


def _merge_same_row_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge text line fragments (including shifted superscripts/subscripts) on the same visual line."""
    if len(lines) <= 1:
        return lines
    ordered = sorted(lines, key=lambda l: (l["bbox"][1], l["bbox"][0]))
    merged: list[dict[str, Any]] = [ordered[0]]
    for ln in ordered[1:]:
        prev = merged[-1]
        py0, py1 = prev["bbox"][1], prev["bbox"][3]
        cy0, cy1 = ln["bbox"][1], ln["bbox"][3]
        ov = min(py1, cy1) - max(py0, cy0)
        min_h = max(1.0, min(prev["h"], ln["h"]))
        max_h = max(prev["h"], ln["h"], 4.0)
        min_fs = min(prev["font_size_pt"], ln["font_size_pt"])
        max_fs = max(prev["font_size_pt"], ln["font_size_pt"], 1.0)

        # Allow smaller superscript/subscript fragments shifted slightly up/down to join their host line
        is_script_companion = (
            min_fs <= max_fs * 0.80
            and ov >= -1.5
            and abs(((py0 + py1) * 0.5) - ((cy0 + cy1) * 0.5)) <= max_h * 0.62
            and not any(
                min(a["bbox"][2], b["bbox"][2]) - max(a["bbox"][0], b["bbox"][0]) > 2.5
                for a in prev["spans"]
                for b in ln["spans"]
            )
        )
        if (ov / min_h >= 0.52) or is_script_companion:
            comb_spans = sorted(prev["spans"] + ln["spans"], key=lambda s: s["bbox"][0])
            bx0 = min(prev["bbox"][0], ln["bbox"][0])
            by0 = min(py0, cy0)
            bx1 = max(prev["bbox"][2], ln["bbox"][2])
            by1 = max(py1, cy1)
            prev["spans"] = comb_spans
            prev["bbox"] = (bx0, by0, bx1, by1)
            prev["h"] = max(4.0, by1 - by0)
            prev["font_size_pt"] = round(
                max(s["font_size_pt"] for s in comb_spans)
                if is_script_companion
                else statistics.median([s["font_size_pt"] for s in comb_spans]),
                1,
            )
        else:
            merged.append(ln)
    return merged


def _build_line_text_and_spans(line: dict[str, Any]) -> tuple[str, list[TextSpan], int]:
    """Convert raw PyMuPDF line spans into clean styled TextSpan list, full string, and leading \\u3000 count."""
    spans_raw = sorted(line["spans"], key=lambda s: s["bbox"][0])
    out_spans: list[TextSpan] = []
    parts: list[str] = []
    prev_x1: float | None = None
    prev_ch = ""
    prev_fs = 10.5
    prev_was_script = False
    prev_had_wide_trail = 0
    leading_fw_spaces = 0

    # Determine dominant baseline & font size on this line for superscript/subscript detection
    max_line_fs = max((float(s["font_size_pt"]) for s in spans_raw), default=10.5)
    base_candidates = [s for s in spans_raw if float(s["font_size_pt"]) >= max_line_fs * 0.82] or spans_raw
    base_fs = float(statistics.median([float(s["font_size_pt"]) for s in base_candidates]))
    base_y0 = float(statistics.median([float(s["bbox"][1]) for s in base_candidates]))
    base_y1 = float(statistics.median([float(s["bbox"][3]) for s in base_candidates]))
    base_cy = (base_y0 + base_y1) * 0.5
    base_h = max(6.0, base_y1 - base_y0)

    for sp in spans_raw:
        txt = sp["text"]
        if not txt:
            continue

        # Capture leading \u3000 fullwidth indent on the very first text span before stripping
        if not parts:
            m_fw = re.match(r"^[ \t]*(\u3000+)", txt)
            if m_fw:
                leading_fw_spaces += len(m_fw.group(1))
                txt = txt[m_fw.end() :]

        m_lead_sp = re.match(r"^([ ]+)", txt)
        m_trail_sp = re.search(r"([ ]+)$", txt)
        lead_sp_cnt = len(m_lead_sp.group(1)) if m_lead_sp else 0
        trail_sp_cnt = len(m_trail_sp.group(1)) if m_trail_sp else 0

        stripped = txt.strip(" \t\r\n\u3000")
        if not stripped:
            continue
        bx0, by0, bx1, by1 = sp["bbox"]
        fs = float(sp["font_size_pt"])
        sp_flags = int(sp.get("flags", 0))
        scy = (by0 + by1) * 0.5

        # Detect separate-glyph superscript / subscript (e.g. m², H₂O, 10⁻⁵, 文献[1])
        is_sup = False
        is_sub = False
        if len(spans_raw) >= 2 and len(stripped) <= 12 and (
            fs <= base_fs * 0.80 or (bool(sp_flags & 1) and fs < base_fs * 0.94)
        ):
            if scy <= base_cy - base_h * 0.10 or by1 <= base_y1 - base_h * 0.14 or (bool(sp_flags & 1) and scy <= base_cy):
                is_sup = True
            elif scy >= base_cy + base_h * 0.10 or (by1 >= base_y1 + base_h * 0.06 and by0 >= base_y0 + base_h * 0.18):
                is_sub = True

        # Compensate font size so Word vertAlign doesn't shrink an already-small PDF glyph twice
        emit_fs = round(min(base_fs, max(fs, fs / 0.62)), 1) if (is_sup or is_sub) else fs

        prefix_space = ""
        if parts and prev_x1 is not None:
            gap = bx0 - prev_x1
            curr_ch = stripped[0]
            boundary_spaces = prev_had_wide_trail + lead_sp_cnt
            if "\t" in txt[: max(1, lead_sp_cnt + 1)]:
                prefix_space = "\t"
            elif boundary_spaces >= 3:
                prefix_space = " " * min(12, boundary_spaces)
            elif (is_sup or is_sub or prev_was_script) and gap <= base_fs * 0.45:
                prefix_space = ""
            elif _is_cjk_char(prev_ch) and _is_cjk_char(curr_ch):
                max_f = max(prev_fs, emit_fs)
                if gap >= max_f * 1.45:
                    n_col_sp = max(3, min(12, int(round(gap / max(3.5, max_f * 0.45)))))
                    prefix_space = " " * n_col_sp
            elif _is_cjk_char(prev_ch) or _is_cjk_char(curr_ch):
                max_f = max(prev_fs, emit_fs)
                if gap >= max_f * 1.65:
                    n_col_sp = max(3, min(12, int(round(gap / max(3.5, max_f * 0.45)))))
                    prefix_space = " " * n_col_sp
                elif gap > max_f * 0.75:
                    prefix_space = " "
            else:
                if gap > max(prev_fs, emit_fs) * 0.16 or lead_sp_cnt >= 1:
                    prefix_space = " "

        piece = prefix_space + stripped
        parts.append(piece)

        is_strike = bool(sp.get("strikethrough", False))
        bg_hex = sp.get("bg_color_hex")

        # Coalesce adjacent spans ONLY when all character & rich style attributes match
        if (
            out_spans
            and out_spans[-1].bold == sp["bold"]
            and out_spans[-1].italic == sp["italic"]
            and out_spans[-1].underline == sp["underline"]
            and out_spans[-1].strikethrough == is_strike
            and out_spans[-1].superscript == is_sup
            and out_spans[-1].subscript == is_sub
            and out_spans[-1].bg_color_hex == bg_hex
            and out_spans[-1].color_hex == sp["color_hex"]
            and abs(out_spans[-1].font_size_pt - emit_fs) < 0.2
            and out_spans[-1].font_name == sp["font_name"]
        ):
            out_spans[-1].text += piece
        else:
            out_spans.append(
                TextSpan(
                    text=piece,
                    font_name=sp["font_name"],
                    font_size_pt=emit_fs,
                    bold=sp["bold"],
                    italic=sp["italic"],
                    underline=sp["underline"],
                    color_hex=sp["color_hex"],
                    bbox=sp["bbox"],
                    superscript=is_sup,
                    subscript=is_sub,
                    strikethrough=is_strike,
                    bg_color_hex=bg_hex,
                )
            )
        prev_x1 = bx1
        prev_ch = stripped[-1]
        prev_fs = emit_fs
        prev_was_script = is_sup or is_sub
        prev_had_wide_trail = trail_sp_cnt

    return "".join(parts), out_spans, leading_fw_spaces
