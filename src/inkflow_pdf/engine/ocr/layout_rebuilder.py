"""OCR geometric layout rebuilder facade (``skew_grid``, ``toc_margins``, ``rebuilder``)."""

from __future__ import annotations

from .skew_grid import (
    _CHAPTER_GLUED_TITLE_RE,
    _CHAPTER_PREFIX_TOKEN_RE,
    _FUSED_RIGHT_MARGIN_NUM_RE,
    _MARGIN_NUM_RE,
    _ROMAN_VALS,
    _STANDARD_BODY_FONT_SIZES,
    _TOC_DOT_LEADER_ONLY_RE,
    _TOC_DOT_LEADER_STRIP_RE,
    _TOC_INLINE_LEFT_RE,
    _TOC_INLINE_RIGHT_RE,
    _TOC_PAGE_NUM_RE,
    _TOC_TITLE_RE,
    _adaptive_threshold_inv,
    _canonical_body_font_size,
    _cluster_positions,
    _detect_closed_grid_tables,
    _dilate_1d_horiz,
    _dilate_rect_3x3,
    _ensure_rgb_ndarray,
    _erode_1d_horiz,
    _find_grid_component_bboxes,
    _morph_open_horiz,
    _morph_open_vert,
    _otsu_threshold,
    _rejoin_cell_words,
    _rgb_to_gray_ndarray,
    _snap_body_font_size,
    deskew_image,
    estimate_skew_angle,
    rotate_rgb_cw,
)
from .toc_margins import (
    _cluster_lines_by_y_center,
    _derotate_bbox,
    _detect_and_rebuild_toc,
    _filter_row_graphic_logos,
    _infer_alignment,
    _is_mostly_monotonic_pages,
    _join_row_segments,
    _make_paragraph_block,
    _merge_line_texts,
    _normalize_toc_title_text,
    _parse_page_num_value,
    _parse_toc_row_candidates,
    _strip_outer_margin_numbers,
)
from .rebuilder import (
    rebuild_ocr_page,
)

__all__ = [
    "deskew_image",
    "estimate_skew_angle",
    "rebuild_ocr_page",
    "rotate_rgb_cw",
]
