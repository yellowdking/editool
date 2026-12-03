"""Complex table detection, enhancement, and cross-page merging for InkFlow PDF.

Supports:
- Bordered (lattice) tables with merged cells (gridSpan / vMerge) and nested multi-line text.
- Three-line academic/financial tables (horizontal rules + vertical gutter projection).
- High-confidence borderless/stream tables (with strict anti-prose / anti-two-column guards).
- Word 63-column hard limit enforcement (automatically coalesces narrowest pseudo-columns).
- Adjacent cross-page table merging (>=85% column boundary overlap) with w:tblHeader marking,
  retaining suppressed continuation bboxes so flowing_converter never duplicates body text.
"""

from __future__ import annotations

import io
import logging
import math
import re
import statistics
from typing import Any, Mapping, Sequence

import pdfplumber
import pymupdf

from inkflow_pdf.core.models import ConvertOptions
from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces, strip_subset_prefix
from inkflow_pdf.engine.ir import BBox, EnhancedCell, EnhancedTable, PageGeometry

logger = logging.getLogger(__name__)

MAX_WORD_TABLE_COLS = 63
DEFAULT_CROSS_PAGE_OVERLAP = 0.85
_FAST_TEXT_DICT_FLAGS = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES

# Illegal XML 1.0 control characters (keep \t \n \r and all valid astral Unicode like 𠮷/𠀀)
_ILLEGAL_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_NUMERIC_TOKEN_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[%‰℃°万元亿$¥€]?$")


# ---------------------------------------------------------------------------
# Geometry & Text Helpers
# ---------------------------------------------------------------------------


def _bbox_area(b: BBox) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _bbox_intersection_area(a: BBox, b: BBox) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    return max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)


def _bbox_iou(a: BBox, b: BBox) -> float:
    inter = _bbox_intersection_area(a, b)
    if inter <= 0.0:
        return 0.0
    union = _bbox_area(a) + _bbox_area(b) - inter
    return inter / union if union > 0.0 else 0.0


def _bbox_overlap_min(a: BBox, b: BBox) -> float:
    inter = _bbox_intersection_area(a, b)
    if inter <= 0.0:
        return 0.0
    min_area = min(_bbox_area(a), _bbox_area(b))
    return inter / min_area if min_area > 0.0 else 0.0


def _clamp_bbox(b: BBox, page_rect: pymupdf.Rect) -> BBox:
    return (
        round(max(float(page_rect.x0), min(float(page_rect.x1), float(b[0]))), 2),
        round(max(float(page_rect.y0), min(float(page_rect.y1), float(b[1]))), 2),
        round(max(float(page_rect.x0), min(float(page_rect.x1), float(b[2]))), 2),
        round(max(float(page_rect.y0), min(float(page_rect.y1), float(b[3]))), 2),
    )


def _cluster_coords(values: Sequence[float], tol: float = 3.0) -> list[float]:
    if not values:
        return []
    ordered = sorted(float(v) for v in values)
    clusters: list[list[float]] = [[ordered[0]]]
    for v in ordered[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [round(sum(c) / len(c), 2) for c in clusters]


def _nearest_index(coords: Sequence[float], target: float) -> int:
    best_idx = 0
    best_dist = abs(coords[0] - target)
    for i, c in enumerate(coords[1:], start=1):
        d = abs(c - target)
        if d < best_dist:
            best_dist = d
            best_idx = i
    return best_idx


def _is_cjk_char(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    return (
        0x3000 <= cp <= 0x303F
        or 0x3040 <= cp <= 0x31FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFF00 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x323AF
    )


def _clean_cell_line_text(text: str) -> str:
    cleaned = text.replace("\u00a0", " ")
    cleaned = _ILLEGAL_XML_CTRL_RE.sub("", cleaned)
    cleaned = clean_cjk_fake_spaces(cleaned)
    return cleaned.strip()


def _join_spans_on_line(spans: list[dict[str, Any]]) -> str:
    """Join sorted spans on a single visual line without introducing CJK fake spaces."""
    if not spans:
        return ""
    ordered = sorted(spans, key=lambda s: float(s["bbox"][0]))
    parts: list[str] = []
    prev_x1: float | None = None
    prev_ch = ""
    prev_fs = 10.0

    for sp in ordered:
        raw = _ILLEGAL_XML_CTRL_RE.sub("", str(sp.get("text") or ""))
        if not raw:
            continue
        # Preserve intentional spaces inside ASCII runs while removing pure whitespace gaps between CJK
        stripped = raw.strip()
        if not stripped:
            continue
        bx0 = float(sp["bbox"][0])
        bx1 = float(sp["bbox"][2])
        fs = max(4.0, float(sp.get("size", 10.0) or 10.0))

        if parts and prev_x1 is not None:
            gap = bx0 - prev_x1
            curr_ch = stripped[0]
            if _is_cjk_char(prev_ch) and _is_cjk_char(curr_ch):
                if gap > max(prev_fs, fs) * 1.6:
                    parts.append("   ")
            elif _is_cjk_char(prev_ch) or _is_cjk_char(curr_ch):
                if gap > max(prev_fs, fs) * 0.7:
                    parts.append(" ")
            else:
                if gap > max(prev_fs, fs) * 0.18 or raw.startswith(" "):
                    parts.append(" ")

        parts.append(stripped)
        prev_x1 = bx1
        prev_ch = stripped[-1]
        prev_fs = fs

    return _clean_cell_line_text("".join(parts))


def _rgb_tuple_to_hex(color: Any) -> str | None:
    if not color:
        return None
    if isinstance(color, (tuple, list)):
        if len(color) == 3:
            r, g, b = (int(round(max(0.0, min(1.0, float(c))) * 255)) for c in color)
            if r >= 253 and g >= 253 and b >= 253:
                return None
            return f"{r:02X}{g:02X}{b:02X}"
        if len(color) == 1:
            g = int(round(max(0.0, min(1.0, float(color[0]))) * 255))
            if g >= 253:
                return None
            return f"{g:02X}{g:02X}{g:02X}"
    return None


def _hex_luminance(hex_color: str | None) -> float:
    if not hex_color or len(hex_color) != 6:
        return 255.0
    try:
        r = int(hex_color[0:2], 16)
        g = int(hex_color[2:4], 16)
        b = int(hex_color[4:6], 16)
        return 0.299 * r + 0.587 * g + 0.114 * b
    except Exception:
        return 255.0


def _int_color_to_cell_hex(color_val: Any, bg_color: str | None = None) -> str | None:
    """Convert PyMuPDF 24-bit span color integer to meaningful cell hex color (None for standard black ink)."""
    if color_val is None:
        return None
    try:
        ci = int(color_val) & 0xFFFFFF
    except Exception:
        return None
    r = (ci >> 16) & 0xFF
    g = (ci >> 8) & 0xFF
    b = ci & 0xFF
    # Standard dark gray/black text -> leave None so default theme/automatic dark ink applies
    if r <= 42 and g <= 42 and b <= 42 and (max(r, g, b) - min(r, g, b)) <= 18:
        return None
    # Near-white text is only valid on dark header/cell backgrounds (prevent white-on-white invisibility)
    if r >= 242 and g >= 242 and b >= 242:
        if bg_color and _hex_luminance(bg_color) < 145.0:
            return f"{r:02X}{g:02X}{b:02X}"
        return None
    return f"{r:02X}{g:02X}{b:02X}"


def _summarize_cell_color_and_font(
    spans: Sequence[dict[str, Any]],
    bg_color: str | None = None,
) -> tuple[str | None, str]:
    """Select dominant text color hex (prioritizing semantic red/green/accent ink) and font name."""
    if not spans:
        return None, ""
    color_weights: dict[str, int] = {}
    chromatic_weights: dict[str, int] = {}
    font_weights: dict[str, int] = {}
    total_w = 0

    for sp in spans:
        w = max(1, len(str(sp.get("text") or "").strip()))
        total_w += w
        fn = str(sp.get("font") or "").strip()
        if fn:
            font_weights[fn] = font_weights.get(fn, 0) + w
        chex = _int_color_to_cell_hex(sp.get("color"), bg_color=bg_color)
        if chex:
            color_weights[chex] = color_weights.get(chex, 0) + w
            r = int(chex[0:2], 16)
            g = int(chex[2:4], 16)
            b = int(chex[4:6], 16)
            if max(r, g, b) - min(r, g, b) >= 36:
                chromatic_weights[chex] = chromatic_weights.get(chex, 0) + w

    best_font = max(font_weights.items(), key=lambda kv: kv[1])[0] if font_weights else ""
    best_color: str | None = None
    if chromatic_weights:
        top_c, top_cw = max(chromatic_weights.items(), key=lambda kv: kv[1])
        if top_cw >= max(1, int(total_w * 0.40)):
            best_color = top_c
    if best_color is None and color_weights:
        top_c, top_cw = max(color_weights.items(), key=lambda kv: kv[1])
        if top_cw >= max(1, int(total_w * 0.55)):
            best_color = top_c
    return best_color, best_font


def _match_cell_bg_color(
    cell_bbox: BBox,
    fill_rects: Sequence[tuple[BBox, str]] | None,
    row_band: tuple[float, float] | None = None,
) -> str | None:
    """Match a cell (or its full row band) against non-white background fill rectangles."""
    if not fill_rects:
        return None
    cell_area = max(_bbox_area(cell_bbox), 1.0)
    best_hex: str | None = None
    best_ratio = 0.0
    for fbbox, fhex in fill_rects:
        ratio = _bbox_intersection_area(cell_bbox, fbbox) / cell_area
        if ratio >= 0.48 and ratio > best_ratio:
            best_ratio = ratio
            best_hex = fhex
    if best_hex is not None:
        return best_hex
    if row_band is not None:
        band_box: BBox = (cell_bbox[0], row_band[0], cell_bbox[2], row_band[1])
        band_area = max(_bbox_area(band_box), 1.0)
        for fbbox, fhex in fill_rects:
            ratio = _bbox_intersection_area(band_box, fbbox) / band_area
            if ratio >= 0.50 and ratio > best_ratio:
                best_ratio = ratio
                best_hex = fhex
    return best_hex


def _resolve_clip_rect(
    fitz_page: pymupdf.Page,
    clip_bbox: BBox | pymupdf.Rect | None = None,
    *,
    pad_pt: float = 0.0,
) -> pymupdf.Rect:
    """Resolve optional clip_bbox into a clamped ``pymupdf.Rect`` inside ``fitz_page.rect``."""
    page_rect = fitz_page.rect
    if clip_bbox is None:
        return page_rect
    cr = pymupdf.Rect(clip_bbox)
    if pad_pt > 0.0:
        cr = pymupdf.Rect(cr.x0 - pad_pt, cr.y0 - pad_pt, cr.x1 + pad_pt, cr.y1 + pad_pt)
    return cr & page_rect


def _extract_drawings(
    fitz_page: pymupdf.Page,
    clip_bbox: BBox | pymupdf.Rect | None = None,
) -> list[dict[str, Any]]:
    """Extract page vector drawings optionally filtered to ``clip_bbox``."""
    try:
        drawings = fitz_page.get_drawings() or []
    except Exception:
        return []
    if clip_bbox is None:
        return drawings
    clip_r = _resolve_clip_rect(fitz_page, clip_bbox)
    if clip_r.is_empty:
        return []
    out: list[dict[str, Any]] = []
    for d in drawings:
        r_raw = d.get("rect")
        if r_raw is not None:
            dr = pymupdf.Rect(r_raw)
            if (
                dr.x1 < clip_r.x0 - 0.5
                or dr.x0 > clip_r.x1 + 0.5
                or dr.y1 < clip_r.y0 - 0.5
                or dr.y0 > clip_r.y1 + 0.5
            ):
                continue
        out.append(d)
    return out


def _extract_page_spans(
    fitz_page: pymupdf.Page,
    clip_bbox: BBox | pymupdf.Rect | None = None,
) -> list[dict[str, Any]]:
    """Extract all visible non-empty text spans clipped strictly to ``clip_bbox`` (or ``page.rect``)."""
    rect = _resolve_clip_rect(fitz_page, clip_bbox)
    if rect.is_empty:
        return []
    spans_out: list[dict[str, Any]] = []
    try:
        tdict = fitz_page.get_text("dict", clip=rect, flags=_FAST_TEXT_DICT_FLAGS)
    except Exception:
        return spans_out

    for blk in tdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or []:
            # Skip steep diagonal text (watermarks) inside table cells
            dvec = line.get("dir", (1.0, 0.0))
            if isinstance(dvec, (list, tuple)) and len(dvec) >= 2:
                angle = abs(math.degrees(math.atan2(float(dvec[1]), float(dvec[0])))) % 180.0
                if 15.0 <= angle <= 75.0 or 105.0 <= angle <= 165.0:
                    continue
            for sp in line.get("spans") or []:
                txt = _ILLEGAL_XML_CTRL_RE.sub("", str(sp.get("text") or ""))
                if not txt.strip():
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                sr = pymupdf.Rect(sb) & rect
                if sr.is_empty:
                    continue
                cx = (float(sr.x0) + float(sr.x1)) * 0.5
                cy = (float(sr.y0) + float(sr.y1)) * 0.5
                if not (rect.x0 <= cx <= rect.x1 and rect.y0 <= cy <= rect.y1):
                    continue
                raw_font = str(sp.get("font") or "")
                font_name = strip_subset_prefix(raw_font)
                flags = int(sp.get("flags", 0))
                is_bold = bool(flags & 16) or any(
                    k in raw_font.lower() for k in ("bold", "heavy", "black", "demi", "msyhbd", "simhei", "fzht")
                )
                spans_out.append(
                    {
                        "text": txt,
                        "bbox": (float(sr.x0), float(sr.y0), float(sr.x1), float(sr.y1)),
                        "cx": cx,
                        "cy": cy,
                        "size": float(sp.get("size", 10.0) or 10.0),
                        "bold": is_bold,
                        "font": font_name,
                        "color": sp.get("color"),
                    }
                )
    return spans_out


def _extract_cell_content(
    page_spans: list[dict[str, Any]],
    cell_bbox: BBox,
    fill_rects: list[tuple[BBox, str]] | None = None,
) -> tuple[str, bool, float, str, str | None, str | None, str]:
    """Extract text, bold, font_size, alignment, bg_color, color_hex, and font_name for a cell bbox."""
    cx0, cy0, cx1, cy1 = cell_bbox
    pad_x = 1.5
    pad_y = 1.5
    matched: list[dict[str, Any]] = []
    for sp in page_spans:
        if (cx0 - pad_x) <= sp["cx"] <= (cx1 + pad_x) and (cy0 - pad_y) <= sp["cy"] <= (cy1 + pad_y):
            matched.append(sp)

    bg_color = _match_cell_bg_color(cell_bbox, fill_rects)

    if not matched:
        return "", False, 10.0, "left", bg_color, None, ""

    # Group matched spans into visual lines by Y overlap
    matched.sort(key=lambda s: (s["cy"], s["bbox"][0]))
    visual_lines: list[list[dict[str, Any]]] = []
    for sp in matched:
        sh = max(sp["bbox"][3] - sp["bbox"][1], 2.0)
        placed = False
        for grp in visual_lines:
            gy0 = min(x["bbox"][1] for x in grp)
            gy1 = max(x["bbox"][3] for x in grp)
            gh = max(gy1 - gy0, 2.0)
            overlap = min(gy1, sp["bbox"][3]) - max(gy0, sp["bbox"][1])
            if overlap >= min(sh, gh) * 0.45:
                grp.append(sp)
                placed = True
                break
        if not placed:
            visual_lines.append([sp])

    visual_lines.sort(key=lambda g: min(x["bbox"][1] for x in g))
    line_texts = [_join_spans_on_line(g) for g in visual_lines]
    line_texts = [t for t in line_texts if t]
    full_text = "\n".join(line_texts)

    # Typography summary
    total_chars = sum(len(s["text"].strip()) for s in matched)
    bold_chars = sum(len(s["text"].strip()) for s in matched if s["bold"])
    is_bold = total_chars > 0 and (bold_chars / total_chars) >= 0.60
    sizes = [s["size"] for s in matched]
    avg_fs = round(max(6.0, min(28.0, statistics.median(sizes))), 1) if sizes else 10.0
    color_hex, font_name = _summarize_cell_color_and_font(matched, bg_color=bg_color)

    # Alignment inference inside cell
    cell_w = max(cx1 - cx0, 1.0)
    tx0 = min(s["bbox"][0] for s in matched)
    tx1 = max(s["bbox"][2] for s in matched)
    text_w = max(tx1 - tx0, 1.0)
    left_gap = max(0.0, tx0 - cx0)
    right_gap = max(0.0, cx1 - tx1)

    alignment = "left"
    if text_w < cell_w * 0.78:
        if abs(left_gap - right_gap) <= max(6.0, cell_w * 0.14) and left_gap > 3.0 and right_gap > 3.0:
            alignment = "center"
        elif right_gap < left_gap * 0.45 and left_gap > 6.0:
            alignment = "right"

    return full_text, is_bold, avg_fs, alignment, bg_color, color_hex, font_name


def _extract_fill_rects(
    fitz_page: pymupdf.Page,
    clip_bbox: BBox | pymupdf.Rect | None = None,
) -> list[tuple[BBox, str]]:
    """Extract non-white filled rectangles for cell shading preservation."""
    rect = _resolve_clip_rect(fitz_page, clip_bbox)
    if rect.is_empty:
        return []
    fills: list[tuple[BBox, str]] = []
    drawings = _extract_drawings(fitz_page, clip_bbox=rect)
    page_area = max(float(rect.width * rect.height), 1.0)
    for d in drawings:
        fill = d.get("fill")
        if not fill:
            continue
        hex_c = _rgb_tuple_to_hex(fill)
        if not hex_c:
            continue
        r = d.get("rect")
        if r is None:
            continue
        dr = pymupdf.Rect(r) & rect
        if dr.is_empty or dr.width < 8.0 or dr.height < 6.0:
            continue
        if (dr.width * dr.height) / page_area > 0.85:
            continue
        fills.append(((float(dr.x0), float(dr.y0), float(dr.x1), float(dr.y1)), hex_c))
    return fills


# ---------------------------------------------------------------------------
# Word 63-Column Hard Limit Enforcement
# ---------------------------------------------------------------------------


def clamp_table_columns(
    table: EnhancedTable,
    max_cols: int = MAX_WORD_TABLE_COLS,
) -> EnhancedTable:
    """Guarantee ``table.cols <= max_cols`` (Word hard limit 63) by merging narrowest pseudo-columns."""
    if table.cols <= max_cols or table.cols <= 1:
        return table

    # Build a dense occupancy map of anchor cells
    n_rows = table.rows
    n_cols = table.cols
    widths = list(table.col_widths_pt)
    if len(widths) != n_cols:
        if len(table.col_boundaries_pt) == n_cols + 1:
            widths = [
                max(1.0, table.col_boundaries_pt[i + 1] - table.col_boundaries_pt[i])
                for i in range(n_cols)
            ]
        else:
            total_w = max(10.0, table.bbox[2] - table.bbox[0])
            widths = [total_w / n_cols] * n_cols

    bounds = list(table.col_boundaries_pt)
    if len(bounds) != n_cols + 1:
        x_cur = table.bbox[0]
        bounds = [x_cur]
        for w in widths:
            x_cur += w
            bounds.append(x_cur)

    # Track active anchor cells as mutable dicts
    anchors: list[dict[str, Any]] = []
    for cell in table.cells:
        if cell.is_merged_continuation:
            continue
        anchors.append(
            {
                "row": cell.row,
                "col": cell.col,
                "row_span": max(1, cell.row_span),
                "col_span": max(1, cell.col_span),
                "text": cell.text,
                "bbox": cell.bbox,
                "alignment": cell.alignment,
                "bold": cell.bold,
                "font_size_pt": cell.font_size_pt,
                "bg_color": cell.bg_color,
                "color_hex": cell.color_hex,
                "font_name": cell.font_name,
            }
        )

    def _col_is_empty(col_idx: int) -> bool:
        for a in anchors:
            if a["col"] == col_idx and a["col_span"] == 1 and a["text"].strip():
                return False
        return True

    # Iteratively merge narrowest column (preferring empty pseudo-columns) into narrower neighbor
    while n_cols > max_cols:
        best_merge_left = 0
        best_score = float("inf")
        for c in range(n_cols - 1):
            pair_w = widths[c] + widths[c + 1]
            # Strongly prioritize pairs containing an empty narrow pseudo-column
            empty_bonus = 0.25 if (_col_is_empty(c) or _col_is_empty(c + 1)) else 1.0
            score = pair_w * empty_bonus
            if score < best_score:
                best_score = score
                best_merge_left = c

        k = best_merge_left
        # Merge column k+1 into column k
        widths[k] = round(widths[k] + widths[k + 1], 2)
        del widths[k + 1]
        del bounds[k + 1]

        # Re-index and coalesce anchor cells affected by merging col k+1 -> col k
        by_row_col: dict[tuple[int, int], dict[str, Any]] = {}
        new_anchors: list[dict[str, Any]] = []
        for a in sorted(anchors, key=lambda x: (x["row"], x["col"])):
            c0 = a["col"]
            c1 = c0 + a["col_span"]  # exclusive
            if c1 <= k:
                new_c0, new_c1 = c0, c1
            elif c0 > k + 1:
                new_c0, new_c1 = c0 - 1, c1 - 1
            elif c0 <= k and c1 >= k + 2:
                # Spans across both k and k+1 -> shrink col_span by 1
                new_c0, new_c1 = c0, c1 - 1
            elif c0 <= k and c1 == k + 1:
                # Ends at k (stays at k)
                new_c0, new_c1 = c0, c1
            else:
                # Starts at k+1 -> shifts into k
                new_c0 = k
                new_c1 = max(k + 1, c1 - 1)

            a["col"] = new_c0
            a["col_span"] = max(1, new_c1 - new_c0)

            key = (a["row"], a["col"])
            if key in by_row_col:
                existing = by_row_col[key]
                # Concatenate text from merged pseudo-column
                if a["text"].strip():
                    if existing["text"].strip():
                        existing["text"] = f"{existing['text']} {a['text']}".strip()
                    else:
                        existing["text"] = a["text"]
                existing["col_span"] = max(existing["col_span"], a["col_span"])
                existing["row_span"] = max(existing["row_span"], a["row_span"])
                existing["bbox"] = (
                    min(existing["bbox"][0], a["bbox"][0]),
                    min(existing["bbox"][1], a["bbox"][1]),
                    max(existing["bbox"][2], a["bbox"][2]),
                    max(existing["bbox"][3], a["bbox"][3]),
                )
            else:
                by_row_col[key] = a
                new_anchors.append(a)

        anchors = new_anchors
        n_cols -= 1

    # Rebuild full cell list (anchors + continuation markers)
    rebuilt_cells = _finalize_cell_grid(n_rows, n_cols, anchors)
    return EnhancedTable(
        page_index=table.page_index,
        bbox=table.bbox,
        rows=n_rows,
        cols=n_cols,
        cells=rebuilt_cells,
        col_widths_pt=widths,
        col_boundaries_pt=bounds,
        has_borders=table.has_borders,
        is_three_line=table.is_three_line,
        has_header_row=table.has_header_row,
        header_rows=table.header_rows,
        has_inside_h=table.has_inside_h,
        source=table.source,
        continued_from_prev=table.continued_from_prev,
        merged_page_indices=list(table.merged_page_indices),
    )


def _finalize_cell_grid(
    n_rows: int,
    n_cols: int,
    anchors: list[dict[str, Any]],
) -> list[EnhancedCell]:
    """Produce a conflict-free cell list covering the full n_rows x n_cols grid."""
    occupied: list[list[bool]] = [[False] * n_cols for _ in range(n_rows)]
    cells_out: list[EnhancedCell] = []
    row_bg_colors: dict[int, list[str | None]] = {r: [] for r in range(n_rows)}

    for a in sorted(anchors, key=lambda x: (x["row"], x["col"])):
        r0 = max(0, min(n_rows - 1, int(a["row"])))
        c0 = max(0, min(n_cols - 1, int(a["col"])))
        if occupied[r0][c0]:
            continue

        max_rs = min(max(1, int(a["row_span"])), n_rows - r0)
        max_cs = min(max(1, int(a["col_span"])), n_cols - c0)

        # Clip span so it never collides with an already occupied slot
        actual_cs = 0
        for dc in range(max_cs):
            if occupied[r0][c0 + dc]:
                break
            actual_cs += 1
        actual_cs = max(1, actual_cs)

        actual_rs = 1
        for dr in range(1, max_rs):
            if any(occupied[r0 + dr][c0 + dc] for dc in range(actual_cs)):
                break
            actual_rs += 1

        bg_val = a.get("bg_color")
        if actual_rs == 1:
            row_bg_colors[r0].append(bg_val)

        cells_out.append(
            EnhancedCell(
                row=r0,
                col=c0,
                row_span=actual_rs,
                col_span=actual_cs,
                text=str(a.get("text", "")),
                bbox=a.get("bbox", (0.0, 0.0, 0.0, 0.0)),
                alignment=str(a.get("alignment", "left")),
                bold=bool(a.get("bold", False)),
                font_size_pt=float(a.get("font_size_pt", 10.0)),
                bg_color=bg_val,
                color_hex=a.get("color_hex"),
                font_name=str(a.get("font_name", "")),
                is_merged_continuation=False,
            )
        )
        for dr in range(actual_rs):
            for dc in range(actual_cs):
                occupied[r0 + dr][c0 + dc] = True
                if dr > 0 or dc > 0:
                    cells_out.append(
                        EnhancedCell(
                            row=r0 + dr,
                            col=c0 + dc,
                            row_span=1,
                            col_span=1,
                            text="",
                            bbox=a.get("bbox", (0.0, 0.0, 0.0, 0.0)),
                            bg_color=bg_val,
                            is_merged_continuation=True,
                        )
                    )

    # Propagate uniform row-band background color (e.g. zebra stripes) to any empty cells on that row
    uniform_row_bg: dict[int, str | None] = {}
    for r, bgs in row_bg_colors.items():
        non_null = [b for b in bgs if b]
        if non_null and len(non_null) == len(bgs) and len(set(non_null)) == 1:
            uniform_row_bg[r] = non_null[0]
        else:
            uniform_row_bg[r] = None

    # Fill any gaps with empty cells
    for r in range(n_rows):
        for c in range(n_cols):
            if not occupied[r][c]:
                cells_out.append(EnhancedCell(row=r, col=c, text="", bg_color=uniform_row_bg.get(r)))

    cells_out.sort(key=lambda cell: (cell.row, cell.col))
    return cells_out


# ---------------------------------------------------------------------------
# Strategy A: Lattice (Bordered + Merged Cells + Multi-line Cells)
# ---------------------------------------------------------------------------


def _build_table_from_cell_bboxes(
    cell_bboxes: Sequence[BBox],
    table_bbox: BBox,
    page_index: int,
    page_spans: list[dict[str, Any]],
    fill_rects: list[tuple[BBox, str]],
    page_rect: pymupdf.Rect,
    *,
    source: str = "pdfplumber",
    has_borders: bool = True,
    is_three_line: bool = False,
) -> EnhancedTable | None:
    """Construct an EnhancedTable preserving exact gridSpan/vMerge from cell bboxes."""
    valid_boxes: list[BBox] = []
    for cb in cell_bboxes:
        if cb is None or len(cb) != 4:
            continue
        x0, y0, x1, y1 = float(cb[0]), float(cb[1]), float(cb[2]), float(cb[3])
        if x1 - x0 < 2.0 or y1 - y0 < 2.0:
            continue
        valid_boxes.append((x0, y0, x1, y1))

    if len(valid_boxes) < 2:
        return None

    col_bounds = _cluster_coords(
        [b[0] for b in valid_boxes] + [b[2] for b in valid_boxes],
        tol=3.5,
    )
    row_bounds = _cluster_coords(
        [b[1] for b in valid_boxes] + [b[3] for b in valid_boxes],
        tol=3.5,
    )

    n_cols = len(col_bounds) - 1
    n_rows = len(row_bounds) - 1
    if n_cols < 2 or n_rows < 2:
        return None

    # Deduplicate cells mapping to the same (r0, c0)
    anchors_map: dict[tuple[int, int], dict[str, Any]] = {}
    non_empty_cells = 0

    for cb in valid_boxes:
        c0 = _nearest_index(col_bounds, cb[0])
        c1 = _nearest_index(col_bounds, cb[2])
        r0 = _nearest_index(row_bounds, cb[1])
        r1 = _nearest_index(row_bounds, cb[3])
        if c1 <= c0:
            c1 = min(n_cols, c0 + 1)
        if r1 <= r0:
            r1 = min(n_rows, r0 + 1)
        if r0 >= n_rows or c0 >= n_cols:
            continue

        cs = max(1, min(c1 - c0, n_cols - c0))
        rs = max(1, min(r1 - r0, n_rows - r0))

        text, is_bold, fs, align, bg_color, color_hex, font_name = _extract_cell_content(
            page_spans, cb, fill_rects
        )
        if text.strip():
            non_empty_cells += 1

        key = (r0, c0)
        if key not in anchors_map or (rs * cs) > (anchors_map[key]["row_span"] * anchors_map[key]["col_span"]):
            anchors_map[key] = {
                "row": r0,
                "col": c0,
                "row_span": rs,
                "col_span": cs,
                "text": text,
                "bbox": _clamp_bbox(cb, page_rect),
                "alignment": align,
                "bold": is_bold,
                "font_size_pt": fs,
                "bg_color": bg_color,
                "color_hex": color_hex,
                "font_name": font_name,
            }

    if non_empty_cells < 2:
        return None

    cells = _finalize_cell_grid(n_rows, n_cols, list(anchors_map.values()))
    col_widths = [round(col_bounds[i + 1] - col_bounds[i], 2) for i in range(n_cols)]

    # Detect header row(s) heuristic (supporting multi-row composite headers like rowspan+colspan)
    row0_anchors = [c for c in cells if c.row == 0 and not c.is_merged_continuation]
    has_header = bool(
        is_three_line
        or any(c.bold or c.bg_color or c.col_span > 1 for c in row0_anchors)
        or (n_rows >= 2 and all(c.text.strip() for c in row0_anchors))
    )
    hdr_rows = 1 if has_header else 0
    if has_header and n_rows >= 3 and row0_anchors:
        max_r0_span = max((c.row_span for c in row0_anchors if c.row_span < n_rows), default=1)
        if max_r0_span > 1 and any(c.row_span == 1 for c in row0_anchors):
            hdr_rows = min(3, max_r0_span)
        elif any(c.col_span > 1 for c in row0_anchors):
            row1_anchors = [c for c in cells if c.row == 1 and not c.is_merged_continuation]
            row2_anchors = [c for c in cells if c.row == 2 and not c.is_merged_continuation]
            r0_bgs = {c.bg_color for c in row0_anchors if c.bg_color}
            r1_bgs = {c.bg_color for c in row1_anchors if c.bg_color}
            r2_bgs = {c.bg_color for c in row2_anchors if c.bg_color}
            if row1_anchors and (
                (r0_bgs and r1_bgs == r0_bgs and r2_bgs != r0_bgs)
                or (all(c.bold for c in row1_anchors) and not all(c.bold for c in row2_anchors))
            ):
                hdr_rows = 2

    tb = EnhancedTable(
        page_index=page_index,
        bbox=_clamp_bbox(table_bbox, page_rect),
        rows=n_rows,
        cols=n_cols,
        cells=cells,
        col_widths_pt=col_widths,
        col_boundaries_pt=col_bounds,
        has_borders=has_borders,
        is_three_line=is_three_line,
        has_header_row=has_header,
        header_rows=max(1, hdr_rows) if has_header else 0,
        source=source,
        merged_page_indices=[page_index],
    )
    return clamp_table_columns(tb, MAX_WORD_TABLE_COLS)


def _detect_lattice_tables_pymupdf(
    fitz_page: pymupdf.Page,
    page_index: int,
    page_spans: list[dict[str, Any]],
    fill_rects: list[tuple[BBox, str]],
    *,
    clip_bbox: BBox | pymupdf.Rect | None = None,
) -> list[EnhancedTable]:
    """Primary fast, zero-bloat lattice detector powered by PyMuPDF C engine."""
    results: list[EnhancedTable] = []
    page_rect = _resolve_clip_rect(fitz_page, clip_bbox)
    if page_rect.is_empty:
        return results
    try:
        finder = (
            fitz_page.find_tables(strategy="lines_strict", clip=page_rect)
            if clip_bbox is not None
            else fitz_page.find_tables(strategy="lines_strict")
        )
        for ft in (finder.tables if finder else []):
            tb_bbox = tuple(float(v) for v in ft.bbox)
            if any(_bbox_overlap_min(tb_bbox, existing.bbox) > 0.45 for existing in results):
                continue
            cell_boxes = [
                tuple(float(v) for v in c)
                for c in (ft.cells or [])
                if c is not None and len(c) == 4
            ]
            et = _build_table_from_cell_bboxes(
                cell_boxes,
                tb_bbox,
                page_index,
                page_spans,
                fill_rects,
                page_rect,
                source="pymupdf",
                has_borders=True,
            )
            if et is not None:
                results.append(et)
    except Exception as exc:
        logger.debug("pymupdf lattice detection warning on p%d: %s", page_index, exc)
    return results


def _detect_lattice_tables_pdfplumber(
    fitz_page: pymupdf.Page,
    plumber_page: Any | None,
    page_index: int,
    page_spans: list[dict[str, Any]],
    fill_rects: list[tuple[BBox, str]],
    existing_tables: Sequence[EnhancedTable],
) -> list[EnhancedTable]:
    """Fallback pdfplumber lattice detector when PyMuPDF misses stroked/beveled borders."""
    if plumber_page is None:
        return []
    results: list[EnhancedTable] = []
    page_rect = fitz_page.rect
    try:
        p_tables = plumber_page.find_tables(
            table_settings={
                "vertical_strategy": "lines",
                "horizontal_strategy": "lines",
                "snap_tolerance": 4,
                "join_tolerance": 4,
                "edge_min_length": 8,
                "intersection_tolerance": 4,
            }
        )
        for pt in p_tables or []:
            tb_bbox = tuple(float(v) for v in pt.bbox)
            if any(_bbox_overlap_min(tb_bbox, ex.bbox) > 0.45 for ex in existing_tables) or any(
                _bbox_overlap_min(tb_bbox, ex.bbox) > 0.45 for ex in results
            ):
                continue
            cell_boxes = [tuple(float(v) for v in c) for c in (pt.cells or []) if c]
            et = _build_table_from_cell_bboxes(
                cell_boxes,
                tb_bbox,
                page_index,
                page_spans,
                fill_rects,
                page_rect,
                source="pdfplumber",
                has_borders=True,
            )
            if et is not None:
                results.append(et)
    except Exception as exc:
        logger.debug("pdfplumber lattice detection warning on p%d: %s", page_index, exc)
    return results


# ---------------------------------------------------------------------------
# Strategy B: Three-Line Table Detector (Horizontal Rules + Column Projection)
# ---------------------------------------------------------------------------


def _extract_horizontal_rules(
    fitz_page: pymupdf.Page,
    exclude_bboxes: Sequence[BBox],
    *,
    clip_bbox: BBox | pymupdf.Rect | None = None,
) -> list[tuple[float, float, float, float]]:
    """Extract merged horizontal rule segments (x0, y, x1, thickness) from page drawings."""
    rect = _resolve_clip_rect(fitz_page, clip_bbox)
    if rect.is_empty:
        return []
    page_w = max(float(rect.width), 1.0)
    raw_segs: list[tuple[float, float, float, float]] = []

    drawings = _extract_drawings(fitz_page, clip_bbox=rect)
    if not drawings:
        return []

    for d in drawings:
        # Skip invisible paths
        has_stroke = d.get("color") is not None and float(d.get("width") or 0.0) > 0.0
        has_fill = d.get("fill") is not None
        if not has_stroke and not has_fill:
            continue
        stroke_w = float(d.get("width") or 0.75)

        for item in d.get("items") or ():
            if not item:
                continue
            op = item[0]
            if op == "l" and len(item) >= 3:
                p1, p2 = item[1], item[2]
                x0, y0 = float(p1.x), float(p1.y)
                x1, y1 = float(p2.x), float(p2.y)
                if abs(y1 - y0) <= 2.0 and abs(x1 - x0) >= 20.0:
                    lx0, lx1 = max(float(rect.x0), min(x0, x1)), min(float(rect.x1), max(x0, x1))
                    ly = (y0 + y1) * 0.5
                    if lx1 - lx0 >= 20.0 and rect.y0 <= ly <= rect.y1:
                        raw_segs.append((lx0, ly, lx1, max(0.4, stroke_w)))
            elif op == "re" and len(item) >= 2:
                r = pymupdf.Rect(item[1]) & rect
                if not r.is_empty and r.height <= 4.0 and r.width >= 20.0:
                    raw_segs.append((float(r.x0), (float(r.y0) + float(r.y1)) * 0.5, float(r.x1), max(0.5, float(r.height))))
                elif not r.is_empty and has_stroke and r.width >= page_w * 0.25 and r.height >= 12.0:
                    # Top and bottom edges of a horizontal band rectangle
                    raw_segs.append((float(r.x0), float(r.y0), float(r.x1), max(0.4, stroke_w)))
                    raw_segs.append((float(r.x0), float(r.y1), float(r.x1), max(0.4, stroke_w)))

    if not raw_segs:
        return []

    # Filter segments falling inside already-detected lattice tables
    filtered: list[tuple[float, float, float, float]] = []
    for x0, y, x1, th in raw_segs:
        cx = (x0 + x1) * 0.5
        if any(eb[0] - 4 <= cx <= eb[2] + 4 and eb[1] - 4 <= y <= eb[3] + 4 for eb in exclude_bboxes):
            continue
        filtered.append((x0, y, x1, th))

    if not filtered:
        return []

    # Merge collinear / adjacent horizontal segments at the same Y
    filtered.sort(key=lambda s: (s[1], s[0]))
    merged: list[tuple[float, float, float, float]] = []
    for seg in filtered:
        x0, y, x1, th = seg
        placed = False
        for i, (mx0, my, mx1, mth) in enumerate(merged):
            if abs(y - my) <= 2.5 and x0 <= mx1 + 8.0 and x1 >= mx0 - 8.0:
                merged[i] = (min(mx0, x0), (my + y) * 0.5, max(mx1, x1), max(mth, th))
                placed = True
                break
        if not placed:
            merged.append(seg)

    # Keep substantial rules (>= 25% of page width)
    min_rule_w = max(80.0, page_w * 0.25)
    return [m for m in merged if (m[2] - m[0]) >= min_rule_w]


def _extract_visual_row_fragments(
    spans: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Group spans into visual rows, then split each row into horizontally separated cell fragments."""
    if not spans:
        return []

    ordered = sorted(spans, key=lambda s: (s["cy"], s["bbox"][0]))
    raw_rows: list[list[dict[str, Any]]] = []
    for sp in ordered:
        sh = max(sp["bbox"][3] - sp["bbox"][1], 3.0)
        placed = False
        for row in raw_rows:
            ry0 = min(x["bbox"][1] for x in row)
            ry1 = max(x["bbox"][3] for x in row)
            rh = max(ry1 - ry0, 3.0)
            overlap = min(ry1, sp["bbox"][3]) - max(ry0, sp["bbox"][1])
            if overlap >= min(sh, rh) * 0.45:
                row.append(sp)
                placed = True
                break
        if not placed:
            raw_rows.append([sp])

    raw_rows.sort(key=lambda r: min(x["bbox"][1] for x in r))

    rows_frags: list[list[dict[str, Any]]] = []
    for row in raw_rows:
        row.sort(key=lambda s: s["bbox"][0])
        frags: list[dict[str, Any]] = []
        for sp in row:
            fs = max(6.0, float(sp["size"]))
            # Split single span if it contains 2+ consecutive spaces (common in monospace/tabular streams)
            raw_txt = sp["text"]
            sub_chunks = _split_wide_space_span(sp)
            for chunk in sub_chunks:
                if not frags:
                    frags.append(
                        {
                            "spans": [chunk],
                            "x0": chunk["bbox"][0],
                            "y0": chunk["bbox"][1],
                            "x1": chunk["bbox"][2],
                            "y1": chunk["bbox"][3],
                            "size": chunk["size"],
                        }
                    )
                    continue
                prev = frags[-1]
                gap = chunk["bbox"][0] - prev["x1"]
                gap_thresh = max(6.5, min(prev["size"], fs) * 0.95)
                if gap <= gap_thresh:
                    prev["spans"].append(chunk)
                    prev["x0"] = min(prev["x0"], chunk["bbox"][0])
                    prev["y0"] = min(prev["y0"], chunk["bbox"][1])
                    prev["x1"] = max(prev["x1"], chunk["bbox"][2])
                    prev["y1"] = max(prev["y1"], chunk["bbox"][3])
                else:
                    frags.append(
                        {
                            "spans": [chunk],
                            "x0": chunk["bbox"][0],
                            "y0": chunk["bbox"][1],
                            "x1": chunk["bbox"][2],
                            "y1": chunk["bbox"][3],
                            "size": chunk["size"],
                        }
                    )
        for f in frags:
            f["text"] = _join_spans_on_line(f["spans"])
        frags = [f for f in frags if f["text"]]
        if frags:
            rows_frags.append(frags)

    return rows_frags


def _split_wide_space_span(sp: dict[str, Any]) -> list[dict[str, Any]]:
    """Split a span containing >=2 consecutive spaces or tabs into proportional sub-spans."""
    txt = sp["text"]
    if "  " not in txt and "\t" not in txt:
        return [sp]
    parts = [m for m in re.finditer(r"\S+(?: \S+)*", txt)]
    if len(parts) <= 1:
        return [sp]
    total_len = max(len(txt), 1)
    bx0, by0, bx1, by1 = sp["bbox"]
    bw = max(bx1 - bx0, 1.0)
    out: list[dict[str, Any]] = []
    for m in parts:
        sx0 = bx0 + bw * (m.start() / total_len)
        sx1 = bx0 + bw * (m.end() / total_len)
        out.append(
            {
                **sp,
                "text": m.group(0),
                "bbox": (sx0, by0, sx1, by1),
                "cx": (sx0 + sx1) * 0.5,
            }
        )
    return out


def _project_column_boundaries(
    rows_frags: list[list[dict[str, Any]]],
    x_min: float,
    x_max: float,
    *,
    min_gutter_pt: float = 4.0,
) -> list[float]:
    """Find column boundaries [x_min, cut1, cut2, ..., x_max] by X-occupancy projection."""
    total_w = x_max - x_min
    if total_w < 20.0 or not rows_frags:
        return [x_min, x_max]

    # Sample at 1pt resolution
    bins = max(10, int(math.ceil(total_w)))
    occ = [0] * bins
    row_count = len(rows_frags)

    for row in rows_frags:
        row_mask = bytearray(bins)
        for frag in row:
            fx0 = max(0, min(bins - 1, int(math.floor(frag["x0"] - x_min))))
            fx1 = max(fx0 + 1, min(bins, int(math.ceil(frag["x1"] - x_min))))
            for i in range(fx0, fx1):
                row_mask[i] = 1
        for i in range(bins):
            occ[i] += row_mask[i]

    # Find zero-occupancy (or ultra-low <= 10% for spanned headers) vertical gutters
    max_noise = 0 if row_count <= 4 else max(0, int(row_count * 0.10))
    gutters: list[tuple[int, int]] = []
    in_gap = False
    gap_start = 0

    for i, count in enumerate(occ):
        if count <= max_noise:
            if not in_gap:
                in_gap = True
                gap_start = i
        else:
            if in_gap:
                gutters.append((gap_start, i))
                in_gap = False
    if in_gap:
        gutters.append((gap_start, bins))

    # Ignore leading/trailing margin gutters; keep internal gutters >= min_gutter_pt
    cuts: list[float] = [round(x_min, 2)]
    for gs, ge in gutters:
        if gs <= 2 or ge >= bins - 2:
            continue
        if (ge - gs) >= min_gutter_pt:
            cut_x = round(x_min + (gs + ge) * 0.5, 2)
            if cut_x - cuts[-1] >= 12.0 and (x_max - cut_x) >= 12.0:
                cuts.append(cut_x)
    cuts.append(round(x_max, 2))
    return cuts


def _detect_three_line_tables(
    fitz_page: pymupdf.Page,
    page_index: int,
    page_spans: list[dict[str, Any]],
    fill_rects: list[tuple[BBox, str]],
    existing_tables: Sequence[EnhancedTable],
    *,
    clip_bbox: BBox | pymupdf.Rect | None = None,
) -> list[EnhancedTable]:
    """Detect three-line (三线表) tables using horizontal rules + vertical column projection."""
    page_rect = _resolve_clip_rect(fitz_page, clip_bbox)
    if page_rect.is_empty:
        return []
    page_h = max(float(page_rect.height), 1.0)
    rules = _extract_horizontal_rules(fitz_page, [t.bbox for t in existing_tables], clip_bbox=page_rect)
    if len(rules) < 3:
        return []

    # Group horizontally aligned rules (same [x0, x1] overlap >= 75%)
    rules.sort(key=lambda r: r[1])
    groups: list[list[tuple[float, float, float, float]]] = []
    used = [False] * len(rules)

    for i, r_i in enumerate(rules):
        if used[i]:
            continue
        grp = [r_i]
        used[i] = True
        rx0, _, rx1, _ = r_i
        rw = max(rx1 - rx0, 1.0)
        for j in range(i + 1, len(rules)):
            if used[j]:
                continue
            jx0, jy, jx1, _ = rules[j]
            jw = max(jx1 - jx0, 1.0)
            ov = max(0.0, min(rx1, jx1) - max(rx0, jx0))
            if ov / min(rw, jw) >= 0.75:
                # Check if gap from previous rule in group is reasonable (<= 65% of page height)
                if jy - grp[-1][1] <= page_h * 0.65:
                    grp.append(rules[j])
                    used[j] = True
        if len(grp) >= 3:
            groups.append(grp)

    results: list[EnhancedTable] = []

    for grp in groups:
        grp.sort(key=lambda r: r[1])
        # A single group could contain two consecutive 3-line tables separated by normal prose.
        # Split sub-groups where there is a large body-text gap between rule[k] and rule[k+1].
        sub_groups = _split_rule_group_by_prose(grp, page_spans)

        for sg in sub_groups:
            if len(sg) < 3:
                continue
            tx0 = min(r[0] for r in sg)
            tx1 = max(r[2] for r in sg)
            tw = max(1.0, tx1 - tx0)
            full_rules = [r for r in sg if (r[2] - r[0]) >= tw * 0.82]
            if len(full_rules) < 3:
                full_rules = sg

            ty_top = full_rules[0][1]
            ty_bot = full_rules[-1][1]
            if ty_bot - ty_top < 24.0:
                continue

            table_bbox = _clamp_bbox((tx0, ty_top, tx1, ty_bot), page_rect)
            if any(_bbox_overlap_min(table_bbox, t.bbox) > 0.35 for t in existing_tables) or any(
                _bbox_overlap_min(table_bbox, t.bbox) > 0.35 for t in results
            ):
                continue

            # Gather all spans strictly inside the table vertical and horizontal span
            t_spans = [
                sp
                for sp in page_spans
                if (tx0 - 4.0) <= sp["cx"] <= (tx1 + 4.0)
                and (ty_top - 2.0) <= sp["cy"] <= (ty_bot + 2.0)
            ]
            if len(t_spans) < 4:
                continue

            # Distinguish classic academic three-line table (3-4 rules, unlined body) vs modern
            # horizontal-line report table (no vertical lines, horizontal separator rules between rows)
            band_vis_counts: list[int] = []
            for bi in range(len(full_rules) - 1):
                by0, by1 = full_rules[bi][1], full_rules[bi + 1][1]
                bspans = [sp for sp in t_spans if (by0 - 1.5) < sp["cy"] <= (by1 + 1.5)]
                band_vis_counts.append(len(_extract_visual_row_fragments(bspans)))

            is_modern_hline = False
            if len(full_rules) >= 5:
                is_modern_hline = True
            elif len(full_rules) == 4 and band_vis_counts == [1, 1, 1]:
                outer_th = max(full_rules[0][3], full_rules[-1][3])
                inner_th = min(full_rules[1][3], full_rules[2][3])
                if outer_th <= inner_th * 1.35:
                    is_modern_hline = True

            # Determine header divider rule Y
            ty_hdr = full_rules[1][1]
            if not is_modern_hline and len(full_rules) == 4:
                if band_vis_counts[0] == 1 and band_vis_counts[1] == 1 and band_vis_counts[2] >= 2:
                    ty_hdr = full_rules[2][1]

            if ty_hdr - ty_top < 8.0 or ty_hdr - ty_top > 140.0:
                continue

            hdr_spans = [sp for sp in t_spans if sp["cy"] <= ty_hdr + 1.5]
            body_spans = [sp for sp in t_spans if sp["cy"] > ty_hdr + 1.5]
            if not hdr_spans or not body_spans:
                continue

            hdr_rows = _extract_visual_row_fragments(hdr_spans)
            body_rows = _extract_visual_row_fragments(body_spans)
            if not hdr_rows or not body_rows:
                continue

            # Project column boundaries using body rows + leaf header row (last header row)
            proj_rows = [hdr_rows[-1]] + body_rows
            col_bounds = _project_column_boundaries(proj_rows, tx0, tx1, min_gutter_pt=4.0)
            if len(col_bounds) - 1 < 2:
                # Fallback: try all rows together with slightly tighter gutter
                col_bounds = _project_column_boundaries(hdr_rows + body_rows, tx0, tx1, min_gutter_pt=2.5)
            n_cols = len(col_bounds) - 1
            if n_cols < 2:
                continue

            # Verify multi-column density: at least 45% of rows must occupy >= 2 columns
            all_vis_rows = hdr_rows + body_rows
            multi_col_rows = 0
            for vr in all_vis_rows:
                cols_hit = set()
                for f in vr:
                    fcx = (f["x0"] + f["x1"]) * 0.5
                    c_idx = _find_col_index(col_bounds, fcx)
                    cols_hit.add(c_idx)
                if len(cols_hit) >= 2:
                    multi_col_rows += 1
            if multi_col_rows < max(2, int(len(all_vis_rows) * 0.45)):
                continue

            logical_hdr_rows = _assign_rows_to_grid(hdr_rows, col_bounds, merge_wrapped=False)
            if is_modern_hline:
                logical_body_rows = []
                for bi in range(1, len(full_rules) - 1):
                    by0, by1 = full_rules[bi][1], full_rules[bi + 1][1]
                    bspans = [sp for sp in t_spans if (by0 + 1.0) < sp["cy"] <= (by1 + 1.5)]
                    bvis = _extract_visual_row_fragments(bspans)
                    if not bvis:
                        continue
                    mapped_band = _assign_rows_to_grid(bvis, col_bounds, merge_wrapped=False)
                    if len(mapped_band) == 1:
                        logical_body_rows.append(mapped_band[0])
                    else:
                        # Coalesce multi-line wrapped cells strictly inside one explicit horizontal rule band
                        comb: dict[int, dict[str, Any]] = {}
                        for rdict in mapped_band:
                            for c_idx, c_val in rdict.items():
                                if c_idx in comb:
                                    comb[c_idx]["text"] = f"{comb[c_idx]['text']}\n{c_val['text']}"
                                    comb[c_idx]["y1"] = max(comb[c_idx]["y1"], c_val["y1"])
                                else:
                                    comb[c_idx] = dict(c_val)
                        if comb:
                            logical_body_rows.append(comb)
            else:
                logical_body_rows = _assign_rows_to_grid(body_rows, col_bounds, merge_wrapped=True)

            logical_rows = logical_hdr_rows + logical_body_rows
            n_rows = len(logical_rows)
            if n_rows < 2:
                continue

            hdr_row_count = max(1, len(logical_hdr_rows))
            # Auto-merge vertically unsplit single-column headers alongside spanned super-headers
            has_super_hdr = hdr_row_count >= 2 and any(
                cd["col_span"] > 1 for cd in logical_rows[0].values()
            )

            # Build EnhancedCells (supporting spanned super-headers & multi-row headers)
            anchors: list[dict[str, Any]] = []
            for r_idx, row_cells in enumerate(logical_rows):
                is_hdr_row = r_idx < hdr_row_count
                row_y0 = min((cd["y0"] for cd in row_cells.values()), default=ty_top)
                row_y1 = max((cd["y1"] for cd in row_cells.values()), default=ty_bot)
                for c_idx, cell_data in sorted(row_cells.items()):
                    c_span = cell_data["col_span"]
                    r_span = 1
                    if has_super_hdr and r_idx == 0 and c_span == 1 and hdr_row_count == 2:
                        # Check if column c_idx is empty in header row 1 and not covered by another span
                        col_covered_r1 = any(
                            k <= c_idx < k + v["col_span"] for k, v in logical_rows[1].items()
                        )
                        if not col_covered_r1:
                            r_span = 2

                    cell_bbox = (
                        col_bounds[c_idx],
                        cell_data["y0"],
                        col_bounds[min(n_cols, c_idx + c_span)],
                        cell_data["y1"],
                    )
                    bg_color = _match_cell_bg_color(cell_bbox, fill_rects, row_band=(row_y0 - 2.0, row_y1 + 2.0))
                    color_hex = cell_data.get("color_hex")
                    if color_hex and color_hex in ("FFFFFF", "FEFEFE") and not (bg_color and _hex_luminance(bg_color) < 145.0):
                        color_hex = None
                    anchors.append(
                        {
                            "row": r_idx,
                            "col": c_idx,
                            "row_span": r_span,
                            "col_span": c_span,
                            "text": cell_data["text"],
                            "bbox": _clamp_bbox(cell_bbox, page_rect),
                            "alignment": cell_data["alignment"],
                            "bold": cell_data["bold"] or is_hdr_row,
                            "font_size_pt": cell_data["font_size_pt"],
                            "bg_color": bg_color,
                            "color_hex": color_hex,
                            "font_name": cell_data.get("font_name", ""),
                        }
                    )

            cells = _finalize_cell_grid(n_rows, n_cols, anchors)
            col_widths = [round(col_bounds[i + 1] - col_bounds[i], 2) for i in range(n_cols)]
            et = EnhancedTable(
                page_index=page_index,
                bbox=table_bbox,
                rows=n_rows,
                cols=n_cols,
                cells=cells,
                col_widths_pt=col_widths,
                col_boundaries_pt=col_bounds,
                has_borders=False,
                is_three_line=not is_modern_hline,
                has_header_row=True,
                header_rows=hdr_row_count,
                has_inside_h=is_modern_hline,
                source="pdfplumber",
                merged_page_indices=[page_index],
            )
            results.append(clamp_table_columns(et, MAX_WORD_TABLE_COLS))

    return results


def _split_rule_group_by_prose(
    grp: list[tuple[float, float, float, float]],
    page_spans: list[dict[str, Any]],
) -> list[list[tuple[float, float, float, float]]]:
    """Split a vertical sequence of aligned horizontal rules into separate tables when prose/headings separate them."""
    if len(grp) <= 3:
        return [grp]

    grp_w = max(1.0, max(r[2] for r in grp) - min(r[0] for r in grp))
    sub_groups: list[list[tuple[float, float, float, float]]] = [[grp[0]]]

    for k in range(1, len(grp)):
        prev_r = grp[k - 1]
        curr_r = grp[k]
        tx0 = min(prev_r[0], curr_r[0])
        tx1 = max(prev_r[2], curr_r[2])
        tw = max(tx1 - tx0, 1.0)
        gap_y = curr_r[1] - prev_r[1]
        full_rules_so_far = sum(1 for r in sub_groups[-1] if (r[2] - r[0]) >= grp_w * 0.80)

        # Once current subgroup already forms a complete >=3-full-rule table, check if a non-tabular gap separates a new table
        if len(sub_groups[-1]) >= 3 and full_rules_so_far >= 3 and gap_y >= 24.0:
            between = [
                sp
                for sp in page_spans
                if (tx0 - 6.0) <= sp["cx"] <= (tx1 + 6.0)
                and (prev_r[1] + 2.0) < sp["cy"] < (curr_r[1] - 2.0)
            ]
            between_rows = _extract_visual_row_fragments(between)
            if not between_rows:
                sub_groups.append([curr_r])
                continue

            all_single_col = all(len(r) == 1 for r in between_rows)
            single_wide = sum(
                1 for r in between_rows if len(r) == 1 and (r[0]["x1"] - r[0]["x0"]) > tw * 0.45
            )
            heading_or_caption_like = any(
                len(r) == 1
                and re.match(
                    r"^(?:表|Table|图|Fig|注[:：]|备注"
                    r"|[一二三四五六七八九十]+[、.．]"
                    r"|[（(][一二三四五六七八九十0-9A-Za-z]+[)）]"
                    r"|\d{1,3}(?:\.\d{1,3})*(?:[.、)）]|\s+\S)"
                    r"|第[一二三四五六七八九十百千0-9]+[章节条款节篇部])",
                    r[0]["text"].strip(),
                    re.I,
                )
                for r in between_rows
            )
            if (
                (all_single_col and (heading_or_caption_like or single_wide >= 1 or gap_y >= 40.0))
                or (len(between_rows) >= 2 and single_wide >= len(between_rows) * 0.6)
            ):
                sub_groups.append([curr_r])
                continue

        sub_groups[-1].append(curr_r)

    return sub_groups


def _find_col_index(col_bounds: Sequence[float], cx: float) -> int:
    n_cols = len(col_bounds) - 1
    for c in range(n_cols):
        if col_bounds[c] - 1.0 <= cx <= col_bounds[c + 1] + 1.0:
            return c
    if cx < col_bounds[0]:
        return 0
    return max(0, n_cols - 1)


def _assign_rows_to_grid(
    vis_rows: list[list[dict[str, Any]]],
    col_bounds: Sequence[float],
    *,
    merge_wrapped: bool = True,
) -> list[dict[int, dict[str, Any]]]:
    """Map visual rows into column-indexed logical rows, coalescing wrapped multi-line cells."""
    n_cols = len(col_bounds) - 1
    mapped_rows: list[tuple[float, float, dict[int, dict[str, Any]]]] = []

    for vr in vis_rows:
        row_y0 = min(f["y0"] for f in vr)
        row_y1 = max(f["y1"] for f in vr)
        row_dict: dict[int, dict[str, Any]] = {}

        for f in vr:
            # Check if fragment spans across multiple columns (common in super-headers)
            c_start = _find_col_index(col_bounds, f["x0"] + 2.0)
            c_end = _find_col_index(col_bounds, f["x1"] - 2.0)
            if c_end < c_start:
                c_end = c_start
            # Only treat as col_span > 1 if fragment substantially enters the next column (>25% of col width)
            while c_end > c_start:
                col_w = max(1.0, col_bounds[c_end + 1] - col_bounds[c_end])
                penetration = f["x1"] - col_bounds[c_end]
                if penetration < col_w * 0.22:
                    c_end -= 1
                else:
                    break
            col_span = max(1, c_end - c_start + 1)

            sp_list = f["spans"]
            bold_cnt = sum(len(s["text"].strip()) for s in sp_list if s["bold"])
            tot_cnt = max(1, sum(len(s["text"].strip()) for s in sp_list))
            is_bold = (bold_cnt / tot_cnt) >= 0.6
            fs = round(statistics.median([s["size"] for s in sp_list]), 1)
            # Pass temporary dark bg hint so white text on dark header bands survives
            color_hex, font_name = _summarize_cell_color_and_font(sp_list, bg_color="000000")

            # Infer alignment in column
            cw = max(1.0, col_bounds[min(n_cols, c_start + col_span)] - col_bounds[c_start])
            lgap = max(0.0, f["x0"] - col_bounds[c_start])
            rgap = max(0.0, col_bounds[min(n_cols, c_start + col_span)] - f["x1"])
            align = "left"
            if (f["x1"] - f["x0"]) < cw * 0.78:
                if abs(lgap - rgap) <= max(6.0, cw * 0.16) and lgap > 2.5 and rgap > 2.5:
                    align = "center"
                elif rgap < lgap * 0.45 and lgap > 6.0:
                    align = "right"

            if c_start in row_dict:
                prev_c = row_dict[c_start]
                prev_c["text"] = f"{prev_c['text']} {f['text']}".strip()
                prev_c["col_span"] = max(prev_c["col_span"], col_span)
                prev_c["y0"] = min(prev_c["y0"], f["y0"])
                prev_c["y1"] = max(prev_c["y1"], f["y1"])
                if not prev_c.get("color_hex") and color_hex:
                    prev_c["color_hex"] = color_hex
                if not prev_c.get("font_name") and font_name:
                    prev_c["font_name"] = font_name
            else:
                row_dict[c_start] = {
                    "text": f["text"],
                    "col_span": col_span,
                    "y0": f["y0"],
                    "y1": f["y1"],
                    "bold": is_bold,
                    "font_size_pt": fs,
                    "alignment": align,
                    "color_hex": color_hex,
                    "font_name": font_name,
                }
        if row_dict:
            mapped_rows.append((row_y0, row_y1, row_dict))

    if not merge_wrapped or len(mapped_rows) <= 1:
        return [m[2] for m in mapped_rows]

    # Estimate typical row vertical gap for continuation detection
    gaps = [
        mapped_rows[i][0] - mapped_rows[i - 1][1]
        for i in range(1, len(mapped_rows))
        if mapped_rows[i][0] >= mapped_rows[i - 1][1] - 2.0
    ]
    med_gap = statistics.median(gaps) if gaps else 6.0
    line_heights = [max(6.0, m[1] - m[0]) for m in mapped_rows]
    med_lh = statistics.median(line_heights) if line_heights else 11.0

    # Check if col 0 is populated in most rows (strong anchor for logical row starts)
    col0_populated_ratio = sum(1 for _, _, d in mapped_rows if 0 in d) / len(mapped_rows)

    merged_rows: list[tuple[float, float, dict[int, dict[str, Any]]]] = [mapped_rows[0]]
    for ry0, ry1, rdict in mapped_rows[1:]:
        py0, py1, pdict = merged_rows[-1]
        vgap = ry0 - py1

        # A row is a wrapped multi-line continuation of the previous logical row if:
        # 1. Column 0 is empty on this line while column 0 is populated on the previous row (and >=50% of rows), AND
        # 2. The vertical gap is tight (<= max(med_lh * 0.65, med_gap * 0.85)), AND
        # 3. Every populated column in rdict is already populated in pdict (or fewer than half the cols are hit).
        is_wrapped_cont = (
            col0_populated_ratio >= 0.45
            and 0 in pdict
            and 0 not in rdict
            and len(rdict) <= max(1, n_cols // 2)
            and vgap <= max(med_lh * 0.75, med_gap * 0.95, 6.0)
        )

        if is_wrapped_cont:
            for c_idx, c_val in rdict.items():
                if c_idx in pdict:
                    pdict[c_idx]["text"] = f"{pdict[c_idx]['text']}\n{c_val['text']}"
                    pdict[c_idx]["y1"] = max(pdict[c_idx]["y1"], c_val["y1"])
                else:
                    pdict[c_idx] = c_val
            merged_rows[-1] = (py0, max(py1, ry1), pdict)
        else:
            merged_rows.append((ry0, ry1, rdict))

    return [m[2] for m in merged_rows]


# ---------------------------------------------------------------------------
# Strategy C: Stream / Borderless Table Detector (Anti-Prose Guarded)
# ---------------------------------------------------------------------------


def _looks_like_prose_two_col(
    rows_grid: list[list[str]],
    col_widths: Sequence[float],
    page_w: float,
) -> bool:
    """Return True if a 2-column borderless candidate is actually a 2-column prose layout (e.g. T02)."""
    if len(col_widths) != 2:
        return False
    # Two-column papers have two wide roughly-equal columns (~35%-50% of page width each)
    wide_cols = sum(1 for w in col_widths if w >= page_w * 0.32)
    all_cells = [c.strip() for row in rows_grid for c in row if c.strip()]
    if not all_cells:
        return True
    avg_len = sum(len(c) for c in all_cells) / len(all_cells)
    num_ratio = sum(1 for c in all_cells if _NUMERIC_TOKEN_RE.match(c)) / len(all_cells)
    if wide_cols == 2 and avg_len >= 16.0 and num_ratio < 0.25:
        return True
    if avg_len >= 28.0 and num_ratio < 0.15:
        return True
    return False


def _detect_stream_tables(
    fitz_page: pymupdf.Page,
    plumber_page: Any | None,
    page_index: int,
    page_spans: list[dict[str, Any]],
    fill_rects: list[tuple[BBox, str]],
    existing_tables: Sequence[EnhancedTable],
) -> list[EnhancedTable]:
    """Detect high-confidence borderless/stream tables while strictly rejecting prose columns."""
    if plumber_page is None:
        return []

    page_rect = fitz_page.rect
    page_w = max(float(page_rect.width), 1.0)
    results: list[EnhancedTable] = []

    # Fast pre-check: only invoke pdfplumber text-strategy when >= 3 rows have >= 3 separated fragments
    remaining_spans = [
        sp
        for sp in page_spans
        if not any(
            t.bbox[0] - 3 <= sp["cx"] <= t.bbox[2] + 3 and t.bbox[1] - 3 <= sp["cy"] <= t.bbox[3] + 3
            for t in existing_tables
        )
    ]
    vis_rows = _extract_visual_row_fragments(remaining_spans)
    tabular_rows = [r for r in vis_rows if len(r) >= 3]
    if len(tabular_rows) < 3:
        if fill_rects and len(vis_rows) >= 3 and len(tabular_rows) >= 2:
            return _detect_shaded_borderless_tables(
                page_rect, page_index, remaining_spans, fill_rects, existing_tables
            )
        return []

    try:
        p_tables = plumber_page.find_tables(
            table_settings={
                "vertical_strategy": "text",
                "horizontal_strategy": "text",
                "min_words_vertical": 3,
                "min_words_horizontal": 2,
                "snap_tolerance": 4,
                "intersection_tolerance": 5,
            }
        )
    except Exception as exc:
        logger.debug("pdfplumber stream detection warning on p%d: %s", page_index, exc)
        return []

    for pt in p_tables or []:
        tb_bbox = _clamp_bbox(tuple(float(v) for v in pt.bbox), page_rect)
        if any(_bbox_overlap_min(tb_bbox, t.bbox) > 0.30 for t in existing_tables) or any(
            _bbox_overlap_min(tb_bbox, t.bbox) > 0.30 for t in results
        ):
            continue

        raw_data = pt.extract() or []
        if len(raw_data) < 3:
            continue
        n_cols_raw = max((len(r) for r in raw_data), default=0)
        if n_cols_raw < 3:
            # Strict anti-2-column-paper guard for borderless stream tables
            continue

        # Reject sparse/noisy extractions or prose blocks mis-detected as stream tables
        non_empty = 0
        total_cells = 0
        cell_lengths: list[int] = []
        numeric_cells = 0
        for row in raw_data:
            for cell in row:
                total_cells += 1
                s = (cell or "").strip()
                if s:
                    non_empty += 1
                    cell_lengths.append(len(s))
                    if _NUMERIC_TOKEN_RE.match(s):
                        numeric_cells += 1

        if total_cells == 0 or (non_empty / total_cells) < 0.55:
            continue
        avg_cell_len = sum(cell_lengths) / max(1, len(cell_lengths))
        if avg_cell_len > 36.0 and (numeric_cells / max(1, non_empty)) < 0.15:
            continue

        # Also validate column alignment via our clean projection on spans inside tb_bbox
        sub_spans = [
            sp
            for sp in remaining_spans
            if tb_bbox[0] - 3 <= sp["cx"] <= tb_bbox[2] + 3
            and tb_bbox[1] - 3 <= sp["cy"] <= tb_bbox[3] + 3
        ]
        sub_rows = _extract_visual_row_fragments(sub_spans)
        if len(sub_rows) < 3:
            continue

        col_bounds = _project_column_boundaries(sub_rows, tb_bbox[0], tb_bbox[2], min_gutter_pt=5.0)
        n_cols = len(col_bounds) - 1
        if n_cols < 3:
            continue

        col_widths = [round(col_bounds[i + 1] - col_bounds[i], 2) for i in range(n_cols)]
        grid_texts = [[(c or "").strip() for c in r] for r in raw_data]
        if _looks_like_prose_two_col(grid_texts, col_widths, page_w):
            continue

        logical_rows = _assign_rows_to_grid(sub_rows, col_bounds, merge_wrapped=True)
        if len(logical_rows) < 3:
            continue

        anchors: list[dict[str, Any]] = []
        for r_idx, row_cells in enumerate(logical_rows):
            row_y0 = min((cd["y0"] for cd in row_cells.values()), default=tb_bbox[1])
            row_y1 = max((cd["y1"] for cd in row_cells.values()), default=tb_bbox[3])
            for c_idx, cell_data in sorted(row_cells.items()):
                c_span = cell_data["col_span"]
                cb = (
                    col_bounds[c_idx],
                    cell_data["y0"],
                    col_bounds[min(n_cols, c_idx + c_span)],
                    cell_data["y1"],
                )
                bg_color = _match_cell_bg_color(cb, fill_rects, row_band=(row_y0 - 2.0, row_y1 + 2.0))
                color_hex = cell_data.get("color_hex")
                if color_hex and color_hex in ("FFFFFF", "FEFEFE") and not (bg_color and _hex_luminance(bg_color) < 145.0):
                    color_hex = None
                anchors.append(
                    {
                        "row": r_idx,
                        "col": c_idx,
                        "row_span": 1,
                        "col_span": c_span,
                        "text": cell_data["text"],
                        "bbox": _clamp_bbox(cb, page_rect),
                        "alignment": cell_data["alignment"],
                        "bold": cell_data["bold"] or (r_idx == 0),
                        "font_size_pt": cell_data["font_size_pt"],
                        "bg_color": bg_color,
                        "color_hex": color_hex,
                        "font_name": cell_data.get("font_name", ""),
                    }
                )

        cells = _finalize_cell_grid(len(logical_rows), n_cols, anchors)
        et = EnhancedTable(
            page_index=page_index,
            bbox=tb_bbox,
            rows=len(logical_rows),
            cols=n_cols,
            cells=cells,
            col_widths_pt=col_widths,
            col_boundaries_pt=col_bounds,
            has_borders=False,
            is_three_line=False,
            has_header_row=True,
            header_rows=1,
            source="pdfplumber",
            merged_page_indices=[page_index],
        )
        results.append(clamp_table_columns(et, MAX_WORD_TABLE_COLS))

    # Fallback for shaded/zebra borderless tables when pdfplumber text-strategy misses CJK/compact rows
    if fill_rects:
        results.extend(
            _detect_shaded_borderless_tables(
                page_rect,
                page_index,
                remaining_spans,
                fill_rects,
                list(existing_tables) + results,
            )
        )

    return results


def _detect_shaded_borderless_tables(
    page_rect: pymupdf.Rect,
    page_index: int,
    spans: list[dict[str, Any]],
    fill_rects: list[tuple[BBox, str]],
    existing_tables: Sequence[EnhancedTable],
) -> list[EnhancedTable]:
    """Detect modern borderless tables defined by full-width header/zebra background fill bands."""
    page_w = max(float(page_rect.width), 1.0)
    # Candidate row-shading bands: wide horizontal filled bars (12..54pt tall, >= 35% of page width)
    bands = [
        (fb, fhex)
        for fb, fhex in fill_rects
        if (fb[2] - fb[0]) >= page_w * 0.35
        and 10.0 <= (fb[3] - fb[1]) <= 56.0
        and not any(_bbox_overlap_min(fb, t.bbox) > 0.30 for t in existing_tables)
    ]
    if not bands:
        return []

    bands.sort(key=lambda item: item[0][1])
    band_x0 = min(b[0][0] for b in bands)
    band_x1 = max(b[0][2] for b in bands)
    if band_x1 - band_x0 < page_w * 0.35:
        return []

    # Group spans that fall horizontally within [band_x0, band_x1] and near the vertical span of bands
    top_y = bands[0][0][1] - 4.0
    bot_y = max(b[0][3] for b in bands) + 60.0
    cand_spans = [
        sp
        for sp in spans
        if (band_x0 - 4.0) <= sp["cx"] <= (band_x1 + 4.0)
        and top_y <= sp["cy"] <= bot_y
        and not any(
            t.bbox[0] - 3 <= sp["cx"] <= t.bbox[2] + 3 and t.bbox[1] - 3 <= sp["cy"] <= t.bbox[3] + 3
            for t in existing_tables
        )
    ]
    vis_rows = _extract_visual_row_fragments(cand_spans)
    # Trim trailing non-tabular prose rows below the table
    kept_vis_rows: list[list[dict[str, Any]]] = []
    for vr in vis_rows:
        ry0 = min(f["y0"] for f in vr)
        ry1 = max(f["y1"] for f in vr)
        in_shaded = any(
            min(ry1, fb[3]) - max(ry0, fb[1]) >= min(ry1 - ry0, fb[3] - fb[1]) * 0.40
            for fb, _ in bands
        )
        if len(vr) >= 2 or in_shaded:
            if kept_vis_rows:
                prev_y1 = max(f["y1"] for f in kept_vis_rows[-1])
                if ry0 - prev_y1 > 28.0 and not in_shaded:
                    break
            kept_vis_rows.append(vr)
        elif kept_vis_rows:
            break

    if len(kept_vis_rows) < 3 or sum(1 for r in kept_vis_rows if len(r) >= 3) < 2:
        return []

    tx0 = min(band_x0, min(f["x0"] for r in kept_vis_rows for f in r))
    tx1 = max(band_x1, max(f["x1"] for r in kept_vis_rows for f in r))
    ty0 = min(bands[0][0][1], min(f["y0"] for f in kept_vis_rows[0]))
    ty1 = max(
        max(f["y1"] for f in kept_vis_rows[-1]) + 4.0,
        max((fb[3] for fb, _ in bands if fb[1] <= max(f["y1"] for f in kept_vis_rows[-1])), default=0.0),
    )
    tb_bbox = _clamp_bbox((tx0, ty0, tx1, ty1), page_rect)
    if any(_bbox_overlap_min(tb_bbox, t.bbox) > 0.30 for t in existing_tables):
        return []

    col_bounds = _project_column_boundaries(kept_vis_rows, tx0, tx1, min_gutter_pt=4.5)
    n_cols = len(col_bounds) - 1
    if n_cols < 3:
        return []

    logical_rows = _assign_rows_to_grid(kept_vis_rows, col_bounds, merge_wrapped=True)
    if len(logical_rows) < 3:
        return []

    col_widths = [round(col_bounds[i + 1] - col_bounds[i], 2) for i in range(n_cols)]
    grid_texts = [[cd["text"] for _, cd in sorted(rc.items())] for rc in logical_rows]
    if _looks_like_prose_two_col(grid_texts, col_widths, page_w):
        return []

    anchors: list[dict[str, Any]] = []
    for r_idx, row_cells in enumerate(logical_rows):
        row_y0 = min((cd["y0"] for cd in row_cells.values()), default=tb_bbox[1])
        row_y1 = max((cd["y1"] for cd in row_cells.values()), default=tb_bbox[3])
        for c_idx, cell_data in sorted(row_cells.items()):
            c_span = cell_data["col_span"]
            cb = (
                col_bounds[c_idx],
                cell_data["y0"],
                col_bounds[min(n_cols, c_idx + c_span)],
                cell_data["y1"],
            )
            bg_color = _match_cell_bg_color(cb, fill_rects, row_band=(row_y0 - 2.0, row_y1 + 2.0))
            color_hex = cell_data.get("color_hex")
            if color_hex and color_hex in ("FFFFFF", "FEFEFE") and not (bg_color and _hex_luminance(bg_color) < 145.0):
                color_hex = None
            anchors.append(
                {
                    "row": r_idx,
                    "col": c_idx,
                    "row_span": 1,
                    "col_span": c_span,
                    "text": cell_data["text"],
                    "bbox": _clamp_bbox(cb, page_rect),
                    "alignment": cell_data["alignment"],
                    "bold": cell_data["bold"] or (r_idx == 0),
                    "font_size_pt": cell_data["font_size_pt"],
                    "bg_color": bg_color,
                    "color_hex": color_hex,
                    "font_name": cell_data.get("font_name", ""),
                }
            )

    cells = _finalize_cell_grid(len(logical_rows), n_cols, anchors)
    if not any(c.bg_color for c in cells):
        return []

    et = EnhancedTable(
        page_index=page_index,
        bbox=tb_bbox,
        rows=len(logical_rows),
        cols=n_cols,
        cells=cells,
        col_widths_pt=col_widths,
        col_boundaries_pt=col_bounds,
        has_borders=False,
        is_three_line=False,
        has_header_row=True,
        header_rows=1,
        source="pdfplumber",
        merged_page_indices=[page_index],
    )
    return [clamp_table_columns(et, MAX_WORD_TABLE_COLS)]


# ---------------------------------------------------------------------------
# Public Per-Page Detection Entry Point
# ---------------------------------------------------------------------------


def _page_has_table_cues(
    fitz_page: pymupdf.Page,
    page_spans: list[dict[str, Any]],
    clip_bbox: BBox | pymupdf.Rect | None = None,
) -> tuple[bool, bool]:
    """Quickly check whether a page has (drawing_table_cues, text_stream_cues) to save time on 120p docs."""
    clip_r = _resolve_clip_rect(fitz_page, clip_bbox)
    drawings = _extract_drawings(fitz_page, clip_bbox=clip_r) if not clip_r.is_empty else []

    horiz_count = 0
    vert_count = 0
    rect_count = 0
    for d in drawings:
        for item in d.get("items") or ():
            if not item:
                continue
            op = item[0]
            if op == "l" and len(item) >= 3:
                p1, p2 = item[1], item[2]
                lx0, lx1 = min(float(p1.x), float(p2.x)), max(float(p1.x), float(p2.x))
                ly0, ly1 = min(float(p1.y), float(p2.y)), max(float(p1.y), float(p2.y))
                if clip_bbox is not None and (
                    lx1 < clip_r.x0 or lx0 > clip_r.x1 or ly1 < clip_r.y0 or ly0 > clip_r.y1
                ):
                    continue
                if abs(p2.y - p1.y) <= 2.5 and abs(p2.x - p1.x) >= 15.0:
                    horiz_count += 1
                elif abs(p2.x - p1.x) <= 2.5 and abs(p2.y - p1.y) >= 12.0:
                    vert_count += 1
            elif op == "re" and len(item) >= 2:
                r = pymupdf.Rect(item[1]) & clip_r
                if r.is_empty:
                    continue
                if r.width >= 15.0 and r.height >= 8.0:
                    rect_count += 1
                elif r.width >= 40.0 and r.height <= 4.0:
                    horiz_count += 1
        if horiz_count >= 3 or (horiz_count >= 2 and vert_count >= 2) or rect_count >= 4:
            break

    has_drawing_cues = (horiz_count >= 3) or (horiz_count >= 2 and vert_count >= 2) or (rect_count >= 4)

    # Check if >= 3 visual lines have >= 3 separated spans (stream table cue)
    has_stream_cues = False
    if len(page_spans) >= 9:
        vis_rows = _extract_visual_row_fragments(page_spans)
        if sum(1 for r in vis_rows if len(r) >= 3) >= 3:
            has_stream_cues = True

    return has_drawing_cues, has_stream_cues


def _has_remaining_stream_cues(
    page_spans: list[dict[str, Any]],
    existing_tables: Sequence[EnhancedTable],
) -> bool:
    """Check whether spans OUTSIDE already-detected tables still look like a >=3-col borderless table."""
    remaining = [
        sp
        for sp in page_spans
        if not any(
            t.bbox[0] - 3 <= sp["cx"] <= t.bbox[2] + 3 and t.bbox[1] - 3 <= sp["cy"] <= t.bbox[3] + 3
            for t in existing_tables
        )
    ]
    if len(remaining) < 9:
        return False
    vis_rows = _extract_visual_row_fragments(remaining)
    return sum(1 for r in vis_rows if len(r) >= 3) >= 3


def release_pdfplumber_caches(plumber_doc: Any | None = None) -> None:
    """Clear pdfminer document & CMap caches that otherwise accumulate across multi-page scans."""
    if plumber_doc is not None:
        try:
            inner_doc = getattr(plumber_doc, "doc", None)
            cached = getattr(inner_doc, "_cached_objs", None)
            if isinstance(cached, dict):
                cached.clear()
        except Exception:
            pass
    try:
        from pdfminer.cmapdb import CMapDB  # type: ignore

        cmap_cache = getattr(CMapDB, "_cmap_cache", None)
        if isinstance(cmap_cache, dict) and len(cmap_cache) > 64:
            cmap_cache.clear()
    except Exception:
        pass


def detect_and_enhance_tables(
    pdf_bytes: bytes,
    page_index: int,
    options: ConvertOptions,
    *,
    fitz_doc: pymupdf.Document | None = None,
    plumber_doc: Any | None = None,
    plumber_factory: Any | None = None,
    clip_bbox: BBox | None = None,
) -> list[EnhancedTable]:
    """Detect and enhance all tables on ``page_index`` of an in-memory PDF.

    Strategy order (fast & low-RSS first):
    1. PyMuPDF C-level lattice detector (exact gridSpan/vMerge, near-zero RSS growth).
    2. Pure-PyMuPDF three-line horizontal-rule + column-projection detector.
    3. Lazy pdfplumber lattice fallback ONLY if drawing cues exist yet (1) & (2) found nothing.
    4. Lazy pdfplumber borderless stream detector ONLY if remaining non-table text still has
       >= 3 multi-column tabular rows (anti-prose guarded).
    Always enforces Word's 63-column hard limit.
    """
    if not options.enhance_tables:
        return []

    owns_fitz = fitz_doc is None
    owns_plumber = False

    if fitz_doc is None:
        fitz_doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")

    try:
        if page_index < 0 or page_index >= fitz_doc.page_count:
            return []

        fitz_page = fitz_doc.load_page(page_index)
        eff_clip: pymupdf.Rect | None = None
        if clip_bbox is not None:
            eff_clip = _resolve_clip_rect(fitz_page, clip_bbox, pad_pt=2.0)
            if eff_clip.is_empty or eff_clip.width < 10.0 or eff_clip.height < 10.0:
                return []

        page_spans = _extract_page_spans(fitz_page, clip_bbox=eff_clip)
        if len(page_spans) < 2:
            return []

        has_drawing_cues, has_stream_cues = _page_has_table_cues(fitz_page, page_spans, clip_bbox=eff_clip)
        if not has_drawing_cues and not has_stream_cues:
            return []

        fill_rects = _extract_fill_rects(fitz_page, clip_bbox=eff_clip)
        tables: list[EnhancedTable] = []

        # 1 & 2. Zero-bloat PyMuPDF lattice + three-line detectors first
        if has_drawing_cues:
            tables.extend(
                _detect_lattice_tables_pymupdf(
                    fitz_page, page_index, page_spans, fill_rects, clip_bbox=eff_clip
                )
            )
            tables.extend(
                _detect_three_line_tables(
                    fitz_page, page_index, page_spans, fill_rects, tables, clip_bbox=eff_clip
                )
            )

        # Decide whether pdfplumber is genuinely needed on this page
        need_plumber_lattice = has_drawing_cues and not tables
        need_plumber_stream = has_stream_cues and _has_remaining_stream_cues(page_spans, tables)

        plumber_page = None
        if need_plumber_lattice or need_plumber_stream:
            active_plumber = plumber_doc
            if active_plumber is None and callable(plumber_factory):
                active_plumber = plumber_factory()
            if active_plumber is None:
                try:
                    plumber_doc = pdfplumber.open(io.BytesIO(pdf_bytes))
                    active_plumber = plumber_doc
                    owns_plumber = True
                except Exception as exc:
                    logger.debug("pdfplumber open warning on p%d: %s", page_index, exc)
                    active_plumber = None

            if active_plumber is not None:
                try:
                    if 0 <= page_index < len(active_plumber.pages):
                        plumber_page = active_plumber.pages[page_index]
                        if eff_clip is not None and plumber_page is not None:
                            pb = plumber_page.bbox
                            crop_box = (
                                max(float(pb[0]), float(eff_clip.x0)),
                                max(float(pb[1]), float(eff_clip.y0)),
                                min(float(pb[2]), float(eff_clip.x1)),
                                min(float(pb[3]), float(eff_clip.y1)),
                            )
                            if crop_box[2] > crop_box[0] + 4.0 and crop_box[3] > crop_box[1] + 4.0:
                                plumber_page = plumber_page.crop(crop_box)
                            else:
                                plumber_page = None
                except Exception:
                    plumber_page = None

            if plumber_page is not None:
                if need_plumber_lattice:
                    tables.extend(
                        _detect_lattice_tables_pdfplumber(
                            fitz_page, plumber_page, page_index, page_spans, fill_rects, tables
                        )
                    )
                if need_plumber_stream and _has_remaining_stream_cues(page_spans, tables):
                    tables.extend(
                        _detect_stream_tables(
                            fitz_page, plumber_page, page_index, page_spans, fill_rects, tables
                        )
                    )
                try:
                    plumber_page.flush_cache()
                except Exception:
                    pass
                release_pdfplumber_caches(active_plumber)

        # Deduplicate overlapping tables (prefer lattice > three-line > stream)
        deduped: list[EnhancedTable] = []
        for cand in tables:
            if any(_bbox_overlap_min(cand.bbox, kept.bbox) > 0.45 for kept in deduped):
                continue
            deduped.append(cand)

        deduped.sort(key=lambda t: (t.bbox[1], t.bbox[0]))
        return deduped
    finally:
        if owns_plumber and plumber_doc is not None:
            release_pdfplumber_caches(plumber_doc)
            try:
                plumber_doc.close()
            except Exception:
                pass
        if owns_fitz and fitz_doc is not None:
            try:
                fitz_doc.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Cross-Page Table Merging (>= 85% Column Boundary Overlap + w:tblHeader)
# ---------------------------------------------------------------------------


def column_boundary_overlap(
    bounds_a: Sequence[float],
    bounds_b: Sequence[float],
    tol_pt: float | None = None,
) -> float:
    """Compute column boundary coincidence score in [0.0, 1.0] between two tables."""
    if len(bounds_a) < 2 or len(bounds_b) < 2:
        return 0.0

    wa = max(1.0, float(bounds_a[-1]) - float(bounds_a[0]))
    wb = max(1.0, float(bounds_b[-1]) - float(bounds_b[0]))
    tol = tol_pt if tol_pt is not None else max(6.0, min(wa, wb) * 0.03)

    # Check outer horizontal span overlap first
    inter_w = max(0.0, min(float(bounds_a[-1]), float(bounds_b[-1])) - max(float(bounds_a[0]), float(bounds_b[0])))
    union_w = max(float(bounds_a[-1]), float(bounds_b[-1])) - min(float(bounds_a[0]), float(bounds_b[0]))
    span_iou = inter_w / union_w if union_w > 0.0 else 0.0
    if span_iou < 0.75:
        return round(span_iou * 0.5, 4)

    matched_a = sum(1 for x in bounds_a if any(abs(float(x) - float(y)) <= tol for y in bounds_b))
    matched_b = sum(1 for y in bounds_b if any(abs(float(y) - float(x)) <= tol for x in bounds_a))
    boundary_score = (matched_a + matched_b) / float(len(bounds_a) + len(bounds_b))

    return round(min(1.0, boundary_score * 0.85 + span_iou * 0.15), 4)


def _get_row_signature(table: EnhancedTable, row_idx: int) -> list[str]:
    row_cells = [
        c for c in table.cells if c.row == row_idx and not c.is_merged_continuation
    ]
    row_cells.sort(key=lambda c: c.col)
    return [re.sub(r"\s+", "", c.text) for c in row_cells]


def _get_page_height(
    page_index: int,
    page_geometries: Sequence[PageGeometry] | Mapping[int, PageGeometry] | None,
) -> float:
    if page_geometries is None:
        return 841.89
    if isinstance(page_geometries, Mapping):
        geom = page_geometries.get(page_index)
        return float(geom.height_pt) if geom is not None else 841.89
    if 0 <= page_index < len(page_geometries):
        return float(page_geometries[page_index].height_pt)
    return 841.89


def _table_col_bounds(table: EnhancedTable) -> list[float]:
    if len(table.col_boundaries_pt) == table.cols + 1:
        return list(table.col_boundaries_pt)
    if len(table.col_widths_pt) == table.cols:
        x = float(table.bbox[0])
        out = [x]
        for w in table.col_widths_pt:
            x += float(w)
            out.append(round(x, 2))
        return out
    if table.cols <= 0:
        return []
    step = (table.bbox[2] - table.bbox[0]) / table.cols
    return [round(table.bbox[0] + i * step, 2) for i in range(table.cols + 1)]


def merge_cross_page_tables(
    tables_by_page: dict[int, list[EnhancedTable]],
    page_geometries: Sequence[PageGeometry] | Mapping[int, PageGeometry] | None = None,
    *,
    overlap_threshold: float = DEFAULT_CROSS_PAGE_OVERLAP,
    enabled: bool = True,
    page_text_bounds: Mapping[int, tuple[float | None, float | None]] | None = None,
) -> tuple[dict[int, list[EnhancedTable]], int]:
    """Merge bottom-of-page tables with top-of-next-page continuations.

    Criteria:
    - ``enabled`` is True
    - Adjacent pages ``p`` and ``p + 1``
    - ``table_a`` is the last table on page ``p`` and sits near bottom (or has no body text below it)
    - ``table_b`` is the first table on page ``p + 1`` and sits near top (or has no body text above it)
    - ``table_a.cols == table_b.cols`` and ``column_boundary_overlap >= overlap_threshold`` (default 0.85)

    Merged continuation tables remain in ``tables_by_page[p + 1]`` with
    ``continued_from_prev = True`` so downstream converters still suppress
    raw PDF text inside their bbox without emitting a duplicate Word table.
    The root table has ``has_header_row = True`` (triggering ``w:tblHeader``)
    and ``merged_page_indices`` recording every merged page index.

    Returns ``(tables_by_page, merged_count)``.
    """
    if not enabled or len(tables_by_page) < 2:
        return tables_by_page, 0

    merged_count = 0
    # Track which root table owns a given continuation table (supports 3+ page chains)
    root_by_id: dict[int, EnhancedTable] = {}

    sorted_pages = sorted(tables_by_page.keys())
    for p in sorted_pages:
        if (p + 1) not in tables_by_page:
            continue
        curr_tables = tables_by_page.get(p) or []
        next_tables = tables_by_page.get(p + 1) or []
        if not curr_tables or not next_tables:
            continue

        tail_table = curr_tables[-1]
        head_table = next_tables[0]
        if head_table.continued_from_prev:
            continue

        root_table = root_by_id.get(id(tail_table), tail_table)
        if root_table.cols != head_table.cols or root_table.cols <= 0:
            continue

        # Positional checks: tail_table near bottom of page p, head_table near top of page p+1
        ph_curr = _get_page_height(p, page_geometries)
        ph_next = _get_page_height(p + 1, page_geometries)

        near_bottom = tail_table.bbox[3] >= ph_curr * 0.55
        near_top = head_table.bbox[1] <= ph_next * 0.40

        if page_text_bounds is not None:
            # If caller supplies (first_body_y, last_body_y) outside tables, enforce zero intervening body text
            curr_tb = page_text_bounds.get(p)
            next_tb = page_text_bounds.get(p + 1)
            if curr_tb is not None and curr_tb[1] is not None and curr_tb[1] > tail_table.bbox[3] + 18.0:
                near_bottom = False
            if next_tb is not None and next_tb[0] is not None and next_tb[0] < head_table.bbox[1] - 18.0:
                near_top = False

        if not (near_bottom and near_top):
            continue

        bounds_a = _table_col_bounds(root_table)
        bounds_b = _table_col_bounds(head_table)
        overlap = column_boundary_overlap(bounds_a, bounds_b)
        if overlap < overlap_threshold:
            continue

        # Check whether head_table repeats the header row(s) of root_table
        skip_rows = 0
        max_hdr_check = max(1, min(int(root_table.header_rows or 1), root_table.rows, head_table.rows - 1))
        for cand_n in range(max_hdr_check, 0, -1):
            sigs_match = True
            any_non_empty_sig = False
            for hr in range(cand_n):
                sig_root = _get_row_signature(root_table, hr)
                sig_head = _get_row_signature(head_table, hr)
                if not sig_root or sig_root != sig_head:
                    sigs_match = False
                    break
                if any(s for s in sig_root):
                    any_non_empty_sig = True
            if sigs_match and any_non_empty_sig:
                spans_past_hdr = any(
                    c.row < cand_n and (c.row + c.row_span) > cand_n and not c.is_merged_continuation
                    for c in head_table.cells
                )
                if not spans_past_hdr:
                    skip_rows = cand_n
                    break

        row_offset = root_table.rows - skip_rows
        added_rows = head_table.rows - skip_rows
        if added_rows <= 0:
            continue

        for cell in head_table.cells:
            if cell.row < skip_rows:
                continue
            root_table.cells.append(
                EnhancedCell(
                    row=cell.row + row_offset,
                    col=cell.col,
                    row_span=cell.row_span,
                    col_span=cell.col_span,
                    text=cell.text,
                    bbox=cell.bbox,
                    alignment=cell.alignment,
                    bold=cell.bold,
                    font_size_pt=cell.font_size_pt,
                    bg_color=cell.bg_color,
                    color_hex=cell.color_hex,
                    font_name=cell.font_name,
                    is_merged_continuation=cell.is_merged_continuation,
                )
            )

        root_table.rows += added_rows
        root_table.has_header_row = True
        if p not in root_table.merged_page_indices:
            root_table.merged_page_indices.append(p)
        if (p + 1) not in root_table.merged_page_indices:
            root_table.merged_page_indices.append(p + 1)

        head_table.continued_from_prev = True
        root_by_id[id(head_table)] = root_table
        merged_count += 1

    return tables_by_page, merged_count


__all__ = [
    "DEFAULT_CROSS_PAGE_OVERLAP",
    "MAX_WORD_TABLE_COLS",
    "clamp_table_columns",
    "column_boundary_overlap",
    "detect_and_enhance_tables",
    "merge_cross_page_tables",
]
