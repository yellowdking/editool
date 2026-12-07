"""Closed-grid lattice detectors (PyMuPDF/pdfplumber) and academic three-line table detector."""

from __future__ import annotations

import math

import re

import statistics

from typing import Any, Mapping, Sequence

import pymupdf

from inkflow_pdf.engine.ir import BBox, EnhancedCell, EnhancedTable, PageGeometry

from .cells_geometry import (
    MAX_WORD_TABLE_COLS,
    _bbox_overlap_min,
    _clamp_bbox,
    _cluster_coords,
    _extract_cell_content,
    _extract_drawings,
    _finalize_cell_grid,
    _hex_luminance,
    _join_spans_on_line,
    _match_cell_bg_color,
    _nearest_index,
    _resolve_clip_rect,
    _summarize_cell_color_and_font,
    clamp_table_columns,
    logger,
)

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
