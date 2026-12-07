"""CJK font mapping, fake-space cleanup, and system font resolver facade (``engine.typography``)."""

from __future__ import annotations

from .aliases import (
    DEFAULT_CJK_FONT,
    DEFAULT_EXTB_FONT,
    DEFAULT_EXTG_FONT,
    DEFAULT_LATIN_FONT,
    DEFAULT_MONO_LATIN_FONT,
    DEFAULT_SERIF_LATIN_FONT,
    W_NS,
    XML_SPACE,
    astral_cjk_font_for_text,
    contains_astral_cjk,
    contains_cjk,
    has_subset_prefix,
    is_astral_cjk,
    is_cjk_char,
    is_cjk_ideograph,
    map_pdf_font,
    resolve_font_name,
    strip_subset_prefix,
)
from .docx_runs import (
    apply_cjk_typography,
    apply_cjk_typography_detailed,
    clean_cjk_fake_spaces,
    set_run_fonts,
)
from .system_fonts import (
    find_system_font,
    load_pil_font,
)

__all__ = [
    "DEFAULT_CJK_FONT",
    "DEFAULT_EXTB_FONT",
    "DEFAULT_EXTG_FONT",
    "DEFAULT_LATIN_FONT",
    "DEFAULT_MONO_LATIN_FONT",
    "DEFAULT_SERIF_LATIN_FONT",
    "apply_cjk_typography",
    "apply_cjk_typography_detailed",
    "astral_cjk_font_for_text",
    "clean_cjk_fake_spaces",
    "contains_astral_cjk",
    "contains_cjk",
    "find_system_font",
    "has_subset_prefix",
    "is_astral_cjk",
    "is_cjk_char",
    "is_cjk_ideograph",
    "load_pil_font",
    "map_pdf_font",
    "resolve_font_name",
    "set_run_fonts",
    "strip_subset_prefix",
    "sys",
]
