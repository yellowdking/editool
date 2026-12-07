"""Text, color, bounding-box, and page OCR routing utilities for Flowing mode."""

from __future__ import annotations

import logging

import re

from typing import Any, Callable, Sequence

import pymupdf

from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    HeaderFooterMode,
    OCRMode,
    PageAnalysis,
    PageType,
    ZoneExtractPolicy,
    ZoneRect,
)

from inkflow_pdf.engine.cjk_fonts import (
    astral_cjk_font_for_text,
    clean_cjk_fake_spaces,
    contains_astral_cjk,
    map_pdf_font,
    strip_subset_prefix,
)

from inkflow_pdf.engine.ir import (
    BBox,
    ConvertStats,
    EnhancedCell,
    EnhancedTable,
    ImageBlock,
    PageBlock,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessedDoc,
    TableBlock,
    TextSpan,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

logger = logging.getLogger(__name__)

# Embedded image smart downsampling bounds (240 DPI physical ceiling, clamped 600..2200px)
_MAX_EMBED_IMAGE_PX = 2200
_MIN_EMBED_TARGET_PX = 600
_MAX_IMAGE_DPI = 240.0
_FAST_TEXT_DICT_FLAGS = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES

# Illegal XML 1.0 control characters (strictly preserves valid astral Unicode like 𠮷 / 𠀀)
_ILLEGAL_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

_LIST_START_RE = re.compile(
    r"^("
    r"[•●▪■◆◇○►▶✓✔★☆]\s*"
    r"|[-–—\*]\s+"
    r"|[\u2460-\u2473\u3251-\u325f\u32b1-\u32bf\u2776-\u277f]\s*"
    r"|[\u2474-\u249b\u3220-\u3229\u3280-\u3289]\s*"
    r"|\d{1,3}(?:\.\d{1,3}){0,2}[.、)）]\s*"
    r"|[（(]\d{1,3}[)）]\s*"
    r"|[A-Za-z][.)）]\s+"
    r"|[（(][A-Za-z][)）]\s*"
    r"|[一二三四五六七八九十]+[、.．]\s*"
    r"|[（(][一二三四五六七八九十]+[)）]\s*"
    r")"
)
_SECTION_CLAUSE_START_RE = re.compile(r"^第[一二三四五六七八九十百千0-9]+[章节条款节篇部]\s*")
_HEADING_NUM_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千0-9]+[章节篇部]\b"
    r"|[一二三四五六七八九十]+[、.．]"
    r"|[（(][一二三四五六七八九十]+[)）]"
    r"|\d+(?:\.\d+){0,2}\s+\S)"
)
_SENTENCE_END_CHARS = set("。！？.!?:：；;…")
_ORPHAN_CLOSE_PUNCT_CHARS = set("，。、；：？！）】》」』”’〉〕〗.,;:?!)")


class FlowingCancelledError(InterruptedError):
    """Internal sentinel raised when cancel_event triggers during flowing conversion."""


# ---------------------------------------------------------------------------
# Text & Coordinate Utilities
# ---------------------------------------------------------------------------


def _sanitize_xml_text(text: str) -> str:
    if not text:
        return ""
    cleaned = text.replace("\u00a0", " ")
    cleaned = _ILLEGAL_XML_CTRL_RE.sub("", cleaned)
    cleaned = _SURROGATE_RE.sub("", cleaned)
    return cleaned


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
        or 0xFE30 <= cp <= 0xFE4F
        or 0xFF00 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x323AF
    )


def _has_cjk(text: str) -> bool:
    return any(_is_cjk_char(ch) for ch in text)


def _clean_cjk_spaces(text: str) -> str:
    return clean_cjk_fake_spaces(_sanitize_xml_text(text))


def _strip_subset_prefix(font_name: str) -> str:
    return strip_subset_prefix(font_name.lstrip("/")) if font_name else ""


def _int_color_to_hex(color_val: Any) -> str | None:
    if color_val is None:
        return None
    try:
        ci = int(color_val) & 0xFFFFFF
        return f"{ci:06X}"
    except Exception:
        return None


def _color_luminance(color_val: Any) -> float:
    try:
        ci = int(color_val) & 0xFFFFFF
        r = (ci >> 16) & 0xFF
        g = (ci >> 8) & 0xFF
        b = ci & 0xFF
        return 0.299 * r + 0.587 * g + 0.114 * b
    except Exception:
        return 0.0


def _bbox_area(b: BBox) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _bbox_inter_area(a: BBox, b: BBox) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    return max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)


def _bbox_iou(a: BBox, b: BBox) -> float:
    inter = _bbox_inter_area(a, b)
    if inter <= 0.0:
        return 0.0
    union = _bbox_area(a) + _bbox_area(b) - inter
    return inter / union if union > 0.0 else 0.0


def _point_in_any_bbox(cx: float, cy: float, bboxes: Sequence[BBox], pad: float = 2.0) -> bool:
    for b in bboxes:
        if (b[0] - pad) <= cx <= (b[2] + pad) and (b[1] - pad) <= cy <= (b[3] + pad):
            return True
    return False


def _merge_two_texts(prev_text: str, next_text: str) -> str:
    """Join wrapped text lines cleanly without introducing CJK fake spaces."""
    a = prev_text.rstrip()
    b = next_text.lstrip()
    if not a:
        return b
    if not b:
        return a
    last_ch = a[-1]
    first_ch = b[0]
    if last_ch == "-" and len(a) >= 2 and a[-2].isascii() and a[-2].isalpha() and first_ch.isascii() and first_ch.islower():
        return a[:-1] + b
    if _is_cjk_char(last_ch) or _is_cjk_char(first_ch):
        return a + b
    return a + " " + b


def _normalize_title_key(text: str) -> str:
    return re.sub(r"\s+", "", text or "").strip().lower()


def _get_page_geometry(
    pre: PreprocessedDoc,
    page_index: int,
    fitz_page: pymupdf.Page | None = None,
) -> PageGeometry:
    if 0 <= page_index < len(pre.meta.page_geometries):
        return pre.meta.page_geometries[page_index]
    if fitz_page is not None:
        r = fitz_page.rect
        return PageGeometry(
            page_index=page_index,
            source_page_index=page_index,
            width_pt=float(r.width),
            height_pt=float(r.height),
            orig_width_pt=float(r.width),
            orig_height_pt=float(r.height),
        )
    return PageGeometry(page_index=page_index, source_page_index=page_index)


def _get_page_analysis(pre: PreprocessedDoc, page_index: int) -> PageAnalysis:
    if 0 <= page_index < len(pre.page_analyses):
        pa = pre.page_analyses[page_index]
        if isinstance(pa, PageAnalysis):
            return pa
    return PageAnalysis(page_index=page_index, page_type=PageType.NATIVE)


def _should_use_ocr(analysis: PageAnalysis, options: ConvertOptions) -> bool:
    """Decide whether a page should go through the offline OCR pipeline."""
    if analysis.page_type == PageType.BLANK:
        return False
    if options.ocr_mode == OCRMode.FORCE:
        return True
    if options.ocr_mode == OCRMode.OFF:
        return False
    # OCRMode.AUTO
    if analysis.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT):
        return True
    if analysis.page_type == PageType.HYBRID_OCR:
        # Use existing clean Tr=3 text layer when healthy; OCR only if garbled or sparse
        if analysis.garbled_ratio > 0.03 or analysis.visible_chars < 15:
            return True
        return False
    return False


def _should_image_fallback_directly(analysis: PageAnalysis, options: ConvertOptions) -> bool:
    """When OCR is OFF on SCANNED/GARBLED/VECTOR_TEXT, embed page image instead of garbled/empty text."""
    if options.ocr_mode != OCRMode.OFF:
        return False
    return analysis.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT)
