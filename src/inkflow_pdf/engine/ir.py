"""Frozen Intermediate Representation (IR) data contracts for InkFlow PDF engine.

All coordinates use PDF points (1 pt = 1/72 inch, 1 pt = 20 twips) with
top-left origin (matching PyMuPDF and pdfplumber conventions).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Union

if TYPE_CHECKING:
    from inkflow_pdf.core.models import PageAnalysis

# (x0, y0, x1, y1) in PDF points, top-left origin
BBox = tuple[float, float, float, float]

# OOXML Word page dimension hard limits (0.1 inch to 22 inches)
WORD_MIN_PAGE_TWIPS = 144
WORD_MAX_PAGE_TWIPS = 31680
WORD_MAX_PAGE_PT = 1584.0  # 22 inches * 72 pt/in


@dataclass
class PageGeometry:
    """Normalized page dimensions and transformation metadata for a single page."""

    page_index: int
    source_page_index: int = 0
    width_pt: float = 595.28
    height_pt: float = 841.89
    orig_width_pt: float = 595.28
    orig_height_pt: float = 841.89
    orig_rotation: int = 0
    cropbox: BBox | None = None
    mediabox: BBox | None = None
    was_cropped: bool = False
    was_rotated: bool = False
    scale_factor: float = 1.0
    margin_top_pt: float = 54.0
    margin_bottom_pt: float = 54.0
    margin_left_pt: float = 54.0
    margin_right_pt: float = 54.0

    @property
    def is_landscape(self) -> bool:
        return self.width_pt > self.height_pt

    @property
    def width_twips(self) -> int:
        val = int(round(self.width_pt * 20.0))
        return max(WORD_MIN_PAGE_TWIPS, min(WORD_MAX_PAGE_TWIPS, val))

    @property
    def height_twips(self) -> int:
        val = int(round(self.height_pt * 20.0))
        return max(WORD_MIN_PAGE_TWIPS, min(WORD_MAX_PAGE_TWIPS, val))


@dataclass
class HeaderFooterSpec:
    """Detected repeating headers, footers, and page numbering metadata."""

    has_header: bool = False
    has_footer: bool = False
    header_text: str = ""
    footer_text: str = ""
    header_alignment: str = "center"  # "left" | "center" | "right"
    footer_alignment: str = "center"  # "left" | "center" | "right"
    has_page_number: bool = False
    page_number_in_header: bool = False
    page_number_in_footer: bool = False
    page_number_prefix: str = ""
    page_number_suffix: str = ""
    header_y_limit_pt: float = 0.0
    footer_y_limit_pt: float = 0.0
    header_bboxes_by_page: dict[int, list[BBox]] = field(default_factory=dict)
    footer_bboxes_by_page: dict[int, list[BBox]] = field(default_factory=dict)
    even_header_text: str = ""
    even_footer_text: str = ""
    header_left: str = ""
    header_right: str = ""
    even_header_left: str = ""
    even_header_right: str = ""
    footer_left: str = ""
    footer_right: str = ""
    even_footer_left: str = ""
    even_footer_right: str = ""
    odd_even_different: bool = False
    different_first_page: bool = False
    page_num_start: int | None = None
    has_header_rule: bool = False
    has_footer_rule: bool = False
    even_header_alignment: str = "center"
    even_footer_alignment: str = "center"


@dataclass
class LinkSpec:
    """Extracted hyperlink metadata for downstream OOXML hyperlink injection."""

    page_index: int
    bbox: BBox
    uri: str
    anchor_text: str = ""
    link_type: str = "uri"  # "uri" | "internal"
    target_page: int | None = None


@dataclass
class TocSpec:
    """Extracted PDF outline / bookmark entry (levels 1-3)."""

    level: int
    title: str
    page_index: int
    source_page_index: int = 0


@dataclass
class FormFieldSpec:
    """Extracted AcroForm widget value from PDF."""

    page_index: int
    name: str
    value: str
    field_type: str = "text"  # "text" | "checkbox" | "choice" | "other"
    bbox: BBox = (0.0, 0.0, 0.0, 0.0)


@dataclass
class AnnotationSpec:
    """Extracted PDF review comment / sticky-note / text annotation."""

    page_index: int
    author: str = ""
    content: str = ""
    annot_type: str = "Text"
    bbox: BBox = (0.0, 0.0, 0.0, 0.0)


@dataclass
class RasterizedRegion:
    """Dense vector region rasterized to PNG to protect downstream converters."""

    page_index: int
    bbox: BBox
    png_bytes: bytes
    width_px: int = 0
    height_px: int = 0
    dpi: int = 200
    drawing_count: int = 0


@dataclass
class PreprocessMeta:
    """Complete sidecar metadata extracted during non-destructive preprocessing."""

    source_path: str = ""
    original_page_count: int = 0
    selected_pages: list[int] = field(default_factory=list)  # 0-based source indices
    page_geometries: list[PageGeometry] = field(default_factory=list)
    header_footer: HeaderFooterSpec = field(default_factory=HeaderFooterSpec)
    links: list[LinkSpec] = field(default_factory=list)
    toc: list[TocSpec] = field(default_factory=list)
    form_fields: list[FormFieldSpec] = field(default_factory=list)
    annotations: list[AnnotationSpec] = field(default_factory=list)
    removed_watermark_texts: list[str] = field(default_factory=list)
    watermark_removed_count: int = 0
    rasterized_regions: dict[int, list[RasterizedRegion]] = field(default_factory=dict)
    dense_vector_pages: list[int] = field(default_factory=list)
    oversized_pages: list[int] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    source_title: str = ""
    source_author: str = ""


@dataclass
class PreprocessedDoc:
    """In-memory normalized PDF plus sidecar metadata and aligned page analyses."""

    pdf_bytes: bytes
    meta: PreprocessMeta
    page_analyses: list[Any] = field(default_factory=list)  # list[PageAnalysis]


@dataclass
class EnhancedCell:
    """Structured table cell with span and typography metadata."""

    row: int
    col: int
    row_span: int = 1
    col_span: int = 1
    text: str = ""
    bbox: BBox = (0.0, 0.0, 0.0, 0.0)
    alignment: str = "left"  # "left" | "center" | "right"
    bold: bool = False
    font_size_pt: float = 10.0
    bg_color: str | None = None
    color_hex: str | None = None
    font_name: str = ""
    is_merged_continuation: bool = False


@dataclass
class EnhancedTable:
    """Enhanced table model produced by table_enhancer and consumed by converters."""

    page_index: int
    bbox: BBox
    rows: int
    cols: int
    cells: list[EnhancedCell] = field(default_factory=list)
    col_widths_pt: list[float] = field(default_factory=list)
    col_boundaries_pt: list[float] = field(default_factory=list)
    has_borders: bool = True
    is_three_line: bool = False
    has_header_row: bool = False
    header_rows: int = 1
    has_inside_h: bool = False
    source: str = "pdfplumber"  # "pdfplumber" | "pymupdf" | "ocr_grid"
    continued_from_prev: bool = False
    merged_page_indices: list[int] = field(default_factory=list)


@dataclass
class TextSpan:
    """Inline styled text run inside a ParagraphBlock."""

    text: str
    font_name: str = ""
    font_size_pt: float = 10.5
    bold: bool = False
    italic: bool = False
    underline: bool = False
    color_hex: str | None = None
    bbox: BBox | None = None
    superscript: bool = False
    subscript: bool = False
    strikethrough: bool = False
    bg_color_hex: str | None = None


@dataclass
class ParagraphBlock:
    """Reconstructed paragraph block for flowing/OCR/fallback page output."""

    text: str
    bbox: BBox
    spans: list[TextSpan] = field(default_factory=list)
    font_size_pt: float = 10.5
    bold: bool = False
    italic: bool = False
    alignment: str = "left"  # "left" | "center" | "right" | "justify"
    heading_level: int = 0
    space_before_pt: float = 0.0
    space_after_pt: float = 4.0
    line_spacing: float = 1.15
    first_line_indent_pt: float = 0.0
    left_indent_pt: float = 0.0
    hanging_indent_pt: float = 0.0
    color_hex: str | None = None
    tab_stops: list[tuple[float, str, str]] = field(default_factory=list)
    tab_stop_right_pt: float = 0.0
    tab_leader: str = ""
    is_toc_entry: bool = False
    is_toc_subtitle: bool = False
    is_footnote: bool = False
    block_type: str = "paragraph"


@dataclass
class TableBlock:
    """Reconstructed table block in PageIR."""

    bbox: BBox
    rows: int
    cols: int
    cells: list[EnhancedCell] = field(default_factory=list)
    grid: list[list[str]] = field(default_factory=list)
    col_widths_pt: list[float] = field(default_factory=list)
    has_borders: bool = True
    is_three_line: bool = False
    has_header_row: bool = False
    header_rows: int = 1
    has_inside_h: bool = False
    block_type: str = "table"


@dataclass
class ImageBlock:
    """Embedded image block in PageIR."""

    bbox: BBox
    image_bytes: bytes
    mime_type: str = "image/png"
    width_pt: float = 0.0
    height_pt: float = 0.0
    width_px: int = 0
    height_px: int = 0
    alt_text: str = ""
    block_type: str = "image"


PageBlock = Union[ParagraphBlock, TableBlock, ImageBlock]


@dataclass
class PageIR:
    """Intermediate layout representation of a single reconstructed page."""

    page_index: int
    geometry: PageGeometry
    blocks: list[PageBlock] = field(default_factory=list)
    source_kind: str = "native"  # "native" | "ocr" | "image_fallback" | "blank_scan"
    skew_angle_deg: float = 0.0
    page_role: str = "body"
    book_role: str = ""
    header_text: str = ""
    footer_text: str = ""
    footer_page_num: str = ""
    has_page_header: bool = True
    warnings: list[str] = field(default_factory=list)


@dataclass
class DocumentIR:
    """Intermediate representation of a multi-page document."""

    pages: list[PageIR] = field(default_factory=list)
    meta: PreprocessMeta = field(default_factory=PreprocessMeta)


@dataclass
class ConvertStats:
    """Conversion metrics returned by flowing_converter and exact_converter."""

    total_pages: int = 0
    converted_pages: int = 0
    native_pages: int = 0
    ocr_pages: int = 0
    fallback_pages: int = 0
    blank_pages: int = 0
    skipped_non_body_pages: int = 0
    tables_detected: int = 0
    tables_merged: int = 0
    images_embedded: int = 0
    watermarks_removed: int = 0
    elapsed_sec: float = 0.0
    warnings: list[str] = field(default_factory=list)
    page_errors: dict[int, str] = field(default_factory=dict)


@dataclass
class SanitizeReport:
    """Final OOXML sanitization and Layer-1 compliance check report."""

    ok: bool = True
    output_path: str = ""
    headers_injected: int = 0
    footers_injected: int = 0
    headings_applied: int = 0
    hyperlinks_injected: int = 0
    forms_appended: int = 0
    annotations_appended: int = 0
    cjk_runs_fixed: int = 0
    fake_spaces_cleaned: int = 0
    docpr_ids_reindexed: int = 0
    invalid_xml_chars_stripped: int = 0
    tables_repaired: int = 0
    pgsz_clamped: int = 0
    cmyk_images_converted: int = 0
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
