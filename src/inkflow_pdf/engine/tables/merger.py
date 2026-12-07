"""Table detection dispatcher, pdfplumber cache release, and cross-page table merger."""

from __future__ import annotations

import io

import re

from typing import Any, Mapping, Sequence

import pdfplumber

import pymupdf

from inkflow_pdf.core.models import ConvertOptions

from inkflow_pdf.engine.ir import BBox, EnhancedCell, EnhancedTable, PageGeometry

from .cells_geometry import (
    DEFAULT_CROSS_PAGE_OVERLAP,
    _bbox_overlap_min,
    _extract_drawings,
    _extract_fill_rects,
    _extract_page_spans,
    _resolve_clip_rect,
    logger,
)
from .lattice_three_line import (
    _detect_lattice_tables_pdfplumber,
    _detect_lattice_tables_pymupdf,
    _detect_three_line_tables,
    _extract_visual_row_fragments,
)
from .stream_shaded import (
    _detect_stream_tables,
)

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
