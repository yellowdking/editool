"""Non-destructive PDF preprocessing & recognition zone facade (``engine.preprocess``)."""

from __future__ import annotations

from .watermarks import (
    ConversionCancelledError,
    logger,
)
from .orchestrator import (
    preprocess_pdf,
)
from .zones import (
    resolve_page_zones,
    suggest_recognition_zones,
    zone_to_page_pt_bbox,
)
from .bands import (
    ExtractedBandRecord,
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
