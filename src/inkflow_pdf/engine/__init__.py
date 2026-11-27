"""InkFlow PDF conversion engine package.

Exports lightweight intermediate representation (IR) contracts at package level.
Concrete engine submodules (preflight, preprocessor, flowing_converter,
table_enhancer, exact_converter, cjk_fonts, ooxml_sanitizer, pipeline, ocr)
are imported on demand to keep startup fast and avoid circular imports.
"""

from __future__ import annotations

from .ir import (
    AnnotationSpec,
    BBox,
    ConvertStats,
    DocumentIR,
    EnhancedCell,
    EnhancedTable,
    FormFieldSpec,
    HeaderFooterSpec,
    ImageBlock,
    LinkSpec,
    PageBlock,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessedDoc,
    PreprocessMeta,
    RasterizedRegion,
    SanitizeReport,
    TableBlock,
    TextSpan,
    TocSpec,
)

__all__ = [
    "AnnotationSpec",
    "BBox",
    "ConvertStats",
    "DocumentIR",
    "EnhancedCell",
    "EnhancedTable",
    "FormFieldSpec",
    "HeaderFooterSpec",
    "ImageBlock",
    "LinkSpec",
    "PageBlock",
    "PageGeometry",
    "PageIR",
    "ParagraphBlock",
    "PreprocessedDoc",
    "PreprocessMeta",
    "RasterizedRegion",
    "SanitizeReport",
    "TableBlock",
    "TextSpan",
    "TocSpec",
]
