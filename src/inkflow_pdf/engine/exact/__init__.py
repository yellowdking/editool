"""Exact coordinate-anchored conversion facade (delegating to ``engine.exact``)."""

from __future__ import annotations

from .primitives import (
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
    logger,
)
from .shapes_media import (
    build_alternate_content_textbox,
    build_anchored_image_drawing,
)
from .orchestrator import (
    convert_exact,
)

__all__ = [
    "build_alternate_content_textbox",
    "build_anchored_image_drawing",
    "convert_exact",
]
