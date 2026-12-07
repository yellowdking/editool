"""Non-destructive PDF preprocessing & recognition zone facade (``engine.preprocess``)."""

from __future__ import annotations

from .preflight import (
    DENSE_VECTOR_THRESHOLD,
    FAST_TEXT_DICT_FLAGS,
    OVERSIZED_TARGET_PT,
    OVERSIZED_THRESHOLD_PT,
    _MUPDF_FATAL_KEYWORDS,
    analyze_page,
)
from .preprocess.watermarks import (
    ConversionCancelledError,
    _DELIM_BYTES,
    _DIGITS_RE,
    _STANDALONE_PAGE_NUM_RE,
    _WHITESPACE_BYTES,
    _WM_ALPHA_THRESHOLD,
    _WM_ANGLE_MAX,
    _WM_ANGLE_MIN,
    _WM_LIGHT_LUM_DIAGONAL,
    _WM_LIGHT_LUM_TILED,
    _check_cancel,
    _collect_watermark_candidates,
    _color_rgb_int_to_lum,
    _decode_pdf_literal_ascii,
    _is_diagonal_angle,
    _is_pure_watermark_xobject,
    _mat_mul,
    _matrix_angle_deg,
    _parse_extgstate_alphas,
    _remove_watermarks_three_layer,
    _strip_watermark_ops_from_stream,
    _to_float,
    _tokenize_pdf_stream,
    logger,
)
from .preprocess.cleaning import (
    _alignment_from_bbox,
    _detect_and_strip_headers_footers,
    _extract_first_int,
    _extract_sidecar_metadata,
    _meltdown_dense_vectors,
    _normalize_geometries,
    _normalize_hf_pattern,
    _purge_outside_cropbox,
)
from .preprocess.orchestrator import (
    _resolve_selected_pages,
    preprocess_pdf,
)
from .preprocess.zones import (
    _SUGGEST_GRID_H,
    _SUGGEST_GRID_W,
    _ZONE_COMP_LEAD_RE,
    _ZONE_COMP_TRAIL_RE,
    _ZONE_ROMAN_RE,
    _ZONE_STANDALONE_NUM_RE,
    _grid_x_bounds,
    _rasterize_page_ink_grid,
    _sample_evenly,
    resolve_page_zones,
    suggest_recognition_zones,
    zone_to_page_pt_bbox,
)
from .preprocess.bands import (
    ExtractedBandRecord,
    _join_band_fragments,
    _parse_band_page_num,
    _roman_to_int,
    _split_band_row_left_right,
    _synthesize_single_band,
    _text_similarity_jaccard,
    detect_image_header_rule,
    extract_native_band_record,
    extract_ocr_band_record,
    synthesize_header_footer_spec,
)

__all__ = [
    "ConversionCancelledError",
    "ExtractedBandRecord",
    "analyze_page",
    "detect_image_header_rule",
    "extract_native_band_record",
    "extract_ocr_band_record",
    "logger",
    "preprocess_pdf",
    "resolve_page_zones",
    "suggest_recognition_zones",
    "synthesize_header_footer_spec",
    "zone_to_page_pt_bbox",
]
