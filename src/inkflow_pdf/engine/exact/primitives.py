"""Coordinate conversions, docPr ID counter, pdfplumber pool, and section geometry."""

from __future__ import annotations

import dataclasses

import inspect

import io

import logging

import re

from typing import Any, Callable

from docx.document import Document as DocxDocument

from docx.enum.section import WD_ORIENT, WD_SECTION

from docx.oxml import OxmlElement

from docx.oxml.ns import qn

from docx.shared import Pt

from lxml import etree

import pdfplumber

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

from inkflow_pdf.engine.ir import (
    BBox,
    ConvertStats,
    EnhancedCell,
    EnhancedTable,
    PageGeometry,
    PreprocessedDoc,
    WORD_MAX_PAGE_PT,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

logger = logging.getLogger(__name__)

# Unit conversions & image encoding budgets
PT_TO_EMU = 12700
PT_TO_TWIPS = 20
WORD_MAX_TABLE_COLS = 63
SMART_IMAGE_DPI = 240.0
SMART_IMAGE_MIN_MAX_PX = 600
SMART_IMAGE_HARD_CAP_PX = 2200

# OOXML namespaces
NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
NS_V = "urn:schemas-microsoft-com:vml"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _clean_xml_text(text: str) -> str:
    """Strip XML 1.0 illegal control chars & lone surrogates while keeping astral CJK."""
    if not text:
        return ""
    return _ILLEGAL_XML_RE.sub("", text)


def _pt_to_emu(pt: float) -> int:
    return max(0, int(round(pt * PT_TO_EMU)))


def _pt_to_twips(pt: float) -> int:
    return max(0, int(round(pt * PT_TO_TWIPS)))


def _clamp_twips(val: int) -> int:
    return max(WORD_MIN_PAGE_TWIPS, min(WORD_MAX_PAGE_TWIPS, int(val)))


def _rgb_int_to_hex(color_int: int | None) -> str | None:
    """Convert PyMuPDF integer sRGB color (0xRRGGBB) to 6-char hex string."""
    if color_int is None:
        return None
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    if r == 0 and g == 0 and b == 0:
        return None
    return f"{r:02X}{g:02X}{b:02X}"


def _float_rgb_to_hex(rgb: Any, *, allow_dark: bool = False) -> str | None:
    """Convert PyMuPDF float color tuple (0..1) to 6-char hex string for inline highlights."""
    if not isinstance(rgb, (tuple, list)) or len(rgb) not in (1, 3):
        return None
    if len(rgb) == 1:
        r = g = b = int(round(max(0.0, min(1.0, float(rgb[0]))) * 255.0))
    else:
        r = int(round(max(0.0, min(1.0, float(rgb[0]))) * 255.0))
        g = int(round(max(0.0, min(1.0, float(rgb[1]))) * 255.0))
        b = int(round(max(0.0, min(1.0, float(rgb[2]))) * 255.0))
    if r >= 252 and g >= 252 and b >= 252:
        return None
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    if not allow_dark and lum < 135.0:
        return None
    return f"{r:02X}{g:02X}{b:02X}"


def _sp_get(sp: Any, key: str, default: Any = None) -> Any:
    if isinstance(sp, dict):
        return sp.get(key, default)
    return getattr(sp, key, default)


class _DocPrCounter:
    """Monotonically increasing positive integer ID generator for ``wp:docPr/@id``."""

    def __init__(self, start: int = 1) -> None:
        self._value = max(1, int(start))

    def next(self) -> int:
        val = self._value
        self._value += 1
        return val


class _LazyExactPlumberPool:
    """Lazily opens a single shared pdfplumber instance only on pages with table cues."""

    def __init__(self, pdf_bytes: bytes, recycle_every: int = 12) -> None:
        self._pdf_bytes = pdf_bytes
        self._recycle_every = max(4, int(recycle_every))
        self._doc: Any = None
        self._failed = False
        self._uses = 0

    def get(self) -> Any | None:
        if self._failed:
            return None
        if self._doc is not None and self._uses >= self._recycle_every:
            self.close()
        if self._doc is None:
            try:
                self._doc = pdfplumber.open(io.BytesIO(self._pdf_bytes))
                self._uses = 0
            except Exception as exc:
                logger.debug("Exact lazy pdfplumber open failed: %s", exc)
                self._failed = True
                return None
        self._uses += 1
        return self._doc

    def close(self) -> None:
        if self._doc is not None:
            try:
                from inkflow_pdf.engine.table_enhancer import release_pdfplumber_caches

                release_pdfplumber_caches(self._doc)
            except Exception:
                pass
            try:
                self._doc.close()
            except Exception:
                pass
            self._doc = None
            self._uses = 0


def _emit_progress(
    on_progress: Callable[..., Any] | None,
    current_page: int,
    total_pages: int,
    stage: str,
    message: str,
) -> None:
    """Invoke ``on_progress`` adapting seamlessly to ``ConvertProgress`` or positional args."""
    if on_progress is None:
        return
    pct = round((current_page / max(1, total_pages)) * 100.0, 1)
    try:
        sig = inspect.signature(on_progress)
        pos_params = [
            p
            for p in sig.parameters.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if len(pos_params) >= 3:
            on_progress(current_page, total_pages, stage, message)
        else:
            on_progress(
                ConvertProgress(
                    task_id="",
                    current_page=current_page,
                    total_pages=total_pages,
                    percent=pct,
                    stage=stage,
                    message=message,
                )
            )
    except Exception:
        try:
            on_progress(
                ConvertProgress(
                    task_id="",
                    current_page=current_page,
                    total_pages=total_pages,
                    percent=pct,
                    stage=stage,
                    message=message,
                )
            )
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Section & Page Geometry Helpers
# ---------------------------------------------------------------------------


def _rotate_exact_page_geometry_cw(
    geom: PageGeometry | None,
    cw_deg: int,
) -> PageGeometry | None:
    """Return a copy of ``geom`` rotated clockwise by 90, 180, or 270 degrees."""
    if geom is None:
        return None
    deg = int(cw_deg) % 360
    if deg == 90:
        return dataclasses.replace(
            geom,
            width_pt=geom.height_pt,
            height_pt=geom.width_pt,
            margin_top_pt=geom.margin_left_pt,
            margin_right_pt=geom.margin_top_pt,
            margin_bottom_pt=geom.margin_right_pt,
            margin_left_pt=geom.margin_bottom_pt,
        )
    if deg == 180:
        return dataclasses.replace(
            geom,
            margin_top_pt=geom.margin_bottom_pt,
            margin_bottom_pt=geom.margin_top_pt,
            margin_left_pt=geom.margin_right_pt,
            margin_right_pt=geom.margin_left_pt,
        )
    if deg == 270:
        return dataclasses.replace(
            geom,
            width_pt=geom.height_pt,
            height_pt=geom.width_pt,
            margin_top_pt=geom.margin_right_pt,
            margin_right_pt=geom.margin_bottom_pt,
            margin_bottom_pt=geom.margin_left_pt,
            margin_left_pt=geom.margin_top_pt,
        )
    return geom


def _configure_section_geometry(
    section: Any,
    width_pt: float,
    height_pt: float,
    geom: PageGeometry | None,
) -> tuple[int, int, bool]:
    """Configure Word section dimensions (clamped <= 22 in) and explicit orientation."""
    w_twips = _clamp_twips(int(round(width_pt * PT_TO_TWIPS)))
    h_twips = _clamp_twips(int(round(height_pt * PT_TO_TWIPS)))
    is_landscape = w_twips > h_twips

    section.orientation = WD_ORIENT.LANDSCAPE if is_landscape else WD_ORIENT.PORTRAIT
    sect_pr = section._sectPr
    pg_sz = sect_pr.find(qn("w:pgSz"))
    if pg_sz is None:
        pg_sz = OxmlElement("w:pgSz")
        sect_pr.insert(0, pg_sz)
    pg_sz.set(qn("w:w"), str(w_twips))
    pg_sz.set(qn("w:h"), str(h_twips))
    if is_landscape:
        pg_sz.set(qn("w:orient"), "landscape")
    elif qn("w:orient") in pg_sz.attrib:
        del pg_sz.attrib[qn("w:orient")]

    eff_w_pt = w_twips / PT_TO_TWIPS
    eff_h_pt = h_twips / PT_TO_TWIPS
    max_mx = max(10.0, eff_w_pt * 0.2)
    max_my = max(10.0, eff_h_pt * 0.2)
    m_top = min(max_my, max(18.0, geom.margin_top_pt if geom else 36.0))
    m_bot = min(max_my, max(18.0, geom.margin_bottom_pt if geom else 36.0))
    m_left = min(max_mx, max(18.0, geom.margin_left_pt if geom else 36.0))
    m_right = min(max_mx, max(18.0, geom.margin_right_pt if geom else 36.0))

    section.top_margin = Pt(m_top)
    section.bottom_margin = Pt(m_bot)
    section.left_margin = Pt(m_left)
    section.right_margin = Pt(m_right)
    section.header_distance = Pt(min(24.0, m_top * 0.6))
    section.footer_distance = Pt(min(24.0, m_bot * 0.6))

    return w_twips, h_twips, is_landscape


def _add_zero_height_anchor_paragraph(doc: DocxDocument) -> etree._Element:
    """Create a compact zero-spacing paragraph to anchor positioned drawings on a page."""
    p = doc.add_paragraph()
    p_elem = p._p
    p_pr = p_elem.find(qn("w:pPr"))
    if p_pr is None:
        p_pr = OxmlElement("w:pPr")
        p_elem.insert(0, p_pr)
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:before"), "0")
    spacing.set(qn("w:after"), "0")
    spacing.set(qn("w:line"), "20")
    spacing.set(qn("w:lineRule"), "exact")
    p_pr.append(spacing)
    return p_elem


def _add_page_break_paragraph(doc: DocxDocument) -> etree._Element:
    """Insert a clean explicit page break between consecutive same-size pages."""
    p = doc.add_paragraph()
    p_elem = p._p
    p_pr = OxmlElement("w:pPr")
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:before"), "0")
    spacing.set(qn("w:after"), "0")
    p_pr.append(spacing)
    p_elem.insert(0, p_pr)
    r = OxmlElement("w:r")
    br = OxmlElement("w:br")
    br.set(qn("w:type"), "page")
    r.append(br)
    p_elem.append(r)
    return p_elem
