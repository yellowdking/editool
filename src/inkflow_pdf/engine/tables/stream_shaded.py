"""Whitespace-aligned stream table and zebra/shaded borderless table detectors."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

import pymupdf

from inkflow_pdf.engine.ir import BBox, EnhancedCell, EnhancedTable, PageGeometry

from .cells_geometry import (
    MAX_WORD_TABLE_COLS,
    _NUMERIC_TOKEN_RE,
    _bbox_overlap_min,
    _clamp_bbox,
    _finalize_cell_grid,
    _hex_luminance,
    _match_cell_bg_color,
    clamp_table_columns,
    logger,
)
from .lattice_three_line import (
    _assign_rows_to_grid,
    _extract_visual_row_fragments,
    _project_column_boundaries,
)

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
