"""OOXML Layer-1 compliance sanitizer & metadata injector facade (``engine.ooxml``)."""

from __future__ import annotations

from .xml_utils import (
    A,
    MC,
    NS_A,
    NS_MC,
    NS_O,
    NS_PIC,
    NS_R,
    NS_REL,
    NS_V,
    NS_W,
    NS_W10,
    NS_W14,
    NS_WP,
    NS_WP14,
    NS_WPS,
    R,
    REL,
    REQUIRED_DOCUMENT_NSMAP,
    V,
    W,
    WORD_MAX_TABLE_COLS,
    WP,
    XML_SPACE,
    logger,
    strip_invalid_xml_chars,
)
from .opc_repair import (
    sanitize_and_finalize,
    sanitize_docx_bytes,
)

__all__ = [
    "REQUIRED_DOCUMENT_NSMAP",
    "apply_cjk_typography_detailed",
    "sanitize_and_finalize",
    "sanitize_docx_bytes",
    "strip_invalid_xml_chars",
]
