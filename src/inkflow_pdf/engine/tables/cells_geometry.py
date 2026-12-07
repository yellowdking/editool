"""Table cell geometry, span/color extraction, and 63-column OOXML grid clamping."""

from __future__ import annotations

import logging

import math

import re

import statistics

from typing import Any, Mapping, Sequence

import pymupdf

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
