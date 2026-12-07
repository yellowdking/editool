"""Exact coordinate-anchored conversion facade (delegating to ``engine.exact``)."""

from __future__ import annotations

from .exact.primitives import (
    NS_A,
    NS_MC,
    NS_PIC,
    NS_R,
    NS_V,
    NS_W,
    NS_WP,
    NS_WPS,
    PT_TO_EMU,
    PT_TO_TWIPS,
    SMART_IMAGE_DPI,
    SMART_IMAGE_HARD_CAP_PX,
    SMART_IMAGE_MIN_MAX_PX,
    WORD_MAX_TABLE_COLS,
    XML_SPACE,
    _DocPrCounter,
    _ILLEGAL_XML_RE,
    _LazyExactPlumberPool,
    _add_page_break_paragraph,
    _add_zero_height_anchor_paragraph,
    _clamp_twips,
    _clean_xml_text,
    _configure_section_geometry,
    _emit_progress,
    _float_rgb_to_hex,
    _pt_to_emu,
    _pt_to_twips,
    _rgb_int_to_hex,
    _rotate_exact_page_geometry_cw,
    _sp_get,
    logger,
)
from .exact.shapes_media import (
    _attach_anchored_image,
    _build_styled_paragraph_elem,
    _compute_aspect_locked_dims,
    _encode_smart_image,
    _extract_pixmap_srgb_png,
    _normalize_image_to_srgb_png,
    build_alternate_content_textbox,
    build_anchored_image_drawing,
)
from .exact.tables_text import (
    _append_fixed_layout_table,
    _bbox_center_in_any,
    _bbox_mostly_covered,
    _compute_neighbor_max_width,
    _detect_page_tables_for_exact,
    _extract_page_style_cues,
    _extract_segments_from_pdf_line,
    _match_span_decorations,
    _sort_blocks_reading_order,
)
from .exact.ocr_bands import (
    _ExactBlankScanSignal,
    _bbox_outside_zone,
    _embed_page_image_fallback,
    _enhance_scan_image,
    _invoke_ocr_backend,
    _is_band_stable_repeating,
    _is_blank_scan_image,
    _native_band_to_exact_blocks,
    _ocr_result_to_exact_blocks,
    _render_page_rgb,
    _should_use_ocr,
)
from .exact.orchestrator import (
    convert_exact,
)

__all__ = [
    "build_alternate_content_textbox",
    "build_anchored_image_drawing",
    "convert_exact",
]
