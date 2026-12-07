"""Scanned/native book front-matter filter and cross-page continuation refiner (``engine.book``)."""

from __future__ import annotations

from .book.patterns import (
    BookPageRole,
    _ARABIC_NUM_RE,
    _AUTHOR_TRANSLATOR_CUE_RE,
    _BACK_COVER_TOC_RE,
    _BACK_MATTER_HEADING_RE,
    _BODY_START_HEADING_RE,
    _CHAPTER_HEADING_RE,
    _CHAPTER_PREFIX_ONLY_RE,
    _CLOSING_WRAPPER_PUNCT,
    _COMPOSITE_LEADING_NUM_RE,
    _COMPOSITE_TRAILING_NUM_RE,
    _COPYRIGHT_KEYWORD_GROUPS,
    _COPYRIGHT_TOC_RE,
    _COVER_TOC_RE,
    _FOOTNOTE_START_RE,
    _FRONT_MATTER_HEADING_RE,
    _LIST_OR_CLAUSE_START_RE,
    _NOTES_REFS_HEADING_RE,
    _PUBLISHER_CUE_RE,
    _ROMAN_NUM_RE,
    _SENTENCE_END_PUNCT,
    _SPINE_JACKET_TOC_RE,
    _STANDALONE_PAGE_NUM_RE,
    _TITLE_PAGE_TOC_RE,
    _TOC_ENTRY_LINE_RE,
    _TOC_HEADING_RE,
)
from .book.pre_ocr import (
    _check_blank_image,
    _compute_visual_cover_metrics,
    _extract_median_dims,
    _is_effectively_blank_fallback,
    _normalize_compact,
    _normalize_toc_titles,
    _to_rgb_ndarray,
    classify_pre_ocr_role,
    should_skip_page_before_ocr,
)
from .book.classifier import (
    _char_jaccard,
    _classify_pages_pass_b,
    _copyright_keyword_score,
    _detect_edge_page_number,
    _is_chapter_divider_page,
    _is_cjk_char,
    _is_title_page,
    _is_toc_page,
    _normalize_chapter_divider_page,
    _page_paragraphs,
    _parse_page_num_token,
    _parse_roman_int,
)
from .book.refiner import (
    _ends_complete_sentence,
    _join_continuation_text,
    _merge_ocr_cross_page_continuations,
    _merge_paragraph_into,
    _strip_ocr_headers_footers,
    _tag_page_footnotes,
    filter_and_refine_ocr_pages,
)

__all__ = [
    "BookPageRole",
    "classify_pre_ocr_role",
    "filter_and_refine_ocr_pages",
    "should_skip_page_before_ocr",
]
