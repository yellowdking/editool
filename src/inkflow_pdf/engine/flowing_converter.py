"""Flowing layout conversion facade (delegating to modular ``engine.flowing`` subpackage)."""

from __future__ import annotations

from .flowing.utils import (
    FlowingCancelledError,
    _FAST_TEXT_DICT_FLAGS,
    _HEADING_NUM_RE,
    _ILLEGAL_XML_CTRL_RE,
    _LIST_START_RE,
    _MAX_EMBED_IMAGE_PX,
    _MAX_IMAGE_DPI,
    _MIN_EMBED_TARGET_PX,
    _ORPHAN_CLOSE_PUNCT_CHARS,
    _SECTION_CLAUSE_START_RE,
    _SENTENCE_END_CHARS,
    _SURROGATE_RE,
    _bbox_area,
    _bbox_inter_area,
    _bbox_iou,
    _clean_cjk_spaces,
    _color_luminance,
    _get_page_analysis,
    _get_page_geometry,
    _has_cjk,
    _int_color_to_hex,
    _is_cjk_char,
    _merge_two_texts,
    _normalize_title_key,
    _point_in_any_bbox,
    _sanitize_xml_text,
    _should_image_fallback_directly,
    _should_use_ocr,
    _strip_subset_prefix,
    logger,
)
from .flowing.media import (
    _compute_proportional_target_size,
    _extract_safe_image_bytes,
    _is_low_color_graphic,
    _pil_to_safe_rgb_bytes,
    _pixmap_to_pil,
    _render_page_rgb,
    _resolve_smask_xref,
)
from .flowing.layout_xycut import (
    _annot_target_bboxes,
    _build_line_text_and_spans,
    _coalesce_columnar_bands,
    _extract_native_text_lines,
    _extract_page_style_cues,
    _find_vertical_gutter,
    _merge_same_row_lines,
    _rgb_float_to_hex,
    _span_highlight_hex,
    _span_is_struck,
    _span_is_underlined,
    _span_overlaps_boxes,
    _split_horizontal_bands,
    _split_line_across_gutter,
    _xy_cut_partition,
)
from .flowing.native_parser import (
    _enhanced_to_table_block,
    _extract_native_images,
    _lines_to_paragraphs,
    _make_image_fallback_ir,
    _parse_native_page_to_ir,
    _parse_plain_fallback_to_ir,
)
from .flowing.ocr_adapter import (
    _PrecheckShortCircuit,
    _enhance_scan_image,
    _finalize_ocr_output_to_ir,
    _invoke_ocr,
    _is_blank_scan_image,
    _make_image_fallback_from_pil,
    _ocr_long_edge_guardrail,
    _process_ocr_page_to_ir,
    _rotate_page_geometry_cw,
)
from .flowing.docx_writer import (
    _alignment_to_wd,
    _apply_paragraph_tab_stops,
    _apply_section_geometry,
    _compute_printable_width_pt,
    _needs_new_section,
    _set_run_cjk_fonts,
    _set_run_shading,
    _write_image_to_doc,
    _write_page_ir_to_doc,
    _write_paragraph_to_doc,
    _write_table_to_doc,
)
from .flowing.orchestrator import (
    _LazyPlumberPool,
    _compute_non_table_text_y_bounds,
    _estimate_document_body_font_size,
    convert_flowing,
)

__all__ = [
    "FlowingCancelledError",
    "convert_flowing",
]
