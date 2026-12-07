"""Multi-strategy PDF table detection & cross-page merging facade (``engine.tables``)."""

from __future__ import annotations

from .tables.cells_geometry import (
    DEFAULT_CROSS_PAGE_OVERLAP,
    MAX_WORD_TABLE_COLS,
    _FAST_TEXT_DICT_FLAGS,
    _ILLEGAL_XML_CTRL_RE,
    _NUMERIC_TOKEN_RE,
    _bbox_area,
    _bbox_intersection_area,
    _bbox_iou,
    _bbox_overlap_min,
    _clamp_bbox,
    _clean_cell_line_text,
    _cluster_coords,
    _extract_cell_content,
    _extract_drawings,
    _extract_fill_rects,
    _extract_page_spans,
    _finalize_cell_grid,
    _hex_luminance,
    _int_color_to_cell_hex,
    _is_cjk_char,
    _join_spans_on_line,
    _match_cell_bg_color,
    _nearest_index,
    _resolve_clip_rect,
    _rgb_tuple_to_hex,
    _summarize_cell_color_and_font,
    clamp_table_columns,
    logger,
)
from .tables.lattice_three_line import (
    _assign_rows_to_grid,
    _build_table_from_cell_bboxes,
    _detect_lattice_tables_pdfplumber,
    _detect_lattice_tables_pymupdf,
    _detect_three_line_tables,
    _extract_horizontal_rules,
    _extract_visual_row_fragments,
    _find_col_index,
    _project_column_boundaries,
    _split_rule_group_by_prose,
    _split_wide_space_span,
)
from .tables.stream_shaded import (
    _detect_shaded_borderless_tables,
    _detect_stream_tables,
    _looks_like_prose_two_col,
)
from .tables.merger import (
    _get_page_height,
    _get_row_signature,
    _has_remaining_stream_cues,
    _page_has_table_cues,
    _table_col_bounds,
    column_boundary_overlap,
    detect_and_enhance_tables,
    merge_cross_page_tables,
    release_pdfplumber_caches,
)

__all__ = [
    "DEFAULT_CROSS_PAGE_OVERLAP",
    "MAX_WORD_TABLE_COLS",
    "clamp_table_columns",
    "column_boundary_overlap",
    "detect_and_enhance_tables",
    "merge_cross_page_tables",
]
