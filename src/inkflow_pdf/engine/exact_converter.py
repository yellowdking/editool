"""Exact-layout 1:1 visual fidelity PDF-to-Word conversion engine.

Produces Word 2016 / 365 / WPS-compliant ``.docx`` documents that preserve exact
page dimensions, orientations, sections, positioned textboxes, tables, and images:
- Per-page ``w:sectPr`` sizing (clamped to <= 22 in / 31680 twips) & landscape flags.
- Positioned textboxes strictly wrapped in Word 2016/WPS ``<mc:AlternateContent>``
  (DrawingML ``<mc:Choice Requires="wps">`` + lightweight VML ``<mc:Fallback>``)
  with globally unique positive integer ``wp:docPr/@id``, generous anti-wrap margin,
  and automatic splitting of wide-gap same-line column segments (``gap > 2.0 * fs``).
- Character-level rich styling: superscript/subscript (``w:vertAlign`` + base font-size
  restoration), inline highlight/background shading (``w:shd``), and strikethrough
  (``w:strike``), plus cell ``w:vAlign="center"``, ``color_hex``, multi-row headers,
  and three-line vs horizontal-rule table borders.
- Shared single ``pymupdf.Document`` handle + lazy shared ``pdfplumber`` pool (zero O(N²)
  per-page PDF re-opening) and smart 240 DPI (``600..2200px``) aspect-locked image
  downsampling with content-aware PNG/JPEG(quality=85) encoding.
"""

from __future__ import annotations

import dataclasses
import gc
import inspect
import io
import logging
import re
import statistics
import threading
import time
from typing import Any, Callable

import docx
from docx.document import Document as DocxDocument
from docx.enum.section import WD_ORIENT, WD_SECTION
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from lxml import etree
import numpy as np
import pdfplumber
from PIL import Image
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
    is_cjk_char,
    map_pdf_font,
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
from inkflow_pdf.engine.ocr.base import OCRBackend, OCRPageResult
from inkflow_pdf.engine.ocr.ocr_hub import (
    AutoFallbackOCRBackend,
    OCRHubBackend,
    resolve_ocr_backend,
)
from inkflow_pdf.engine.ocr.scheduler import (
    OCRPagePrefetchScheduler,
    ZonedOCRTaskOutput,
    ZonedOCRTaskSpec,
    recognize_zoned_page,
)
from inkflow_pdf.engine.preprocessor import (
    ExtractedBandRecord,
    detect_image_header_rule,
    extract_native_band_record,
    extract_ocr_band_record,
    resolve_page_zones,
    synthesize_header_footer_spec,
    zone_to_page_pt_bbox,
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


# ---------------------------------------------------------------------------
# Word 2016/WPS <mc:AlternateContent> Positioned Textbox & Rich Run Builder
# ---------------------------------------------------------------------------


def _build_styled_paragraph_elem(
    spans: list[Any],
    *,
    prefer_cjk: str = "",
    alignment: str = "left",
    line_spacing_pt: float | None = None,
    left_indent_pt: float = 0.0,
) -> etree._Element:
    """Build a clean ``<w:p>`` element containing rich styled ``<w:r>`` runs."""
    p_el = etree.Element(f"{{{NS_W}}}p")
    p_pr = etree.SubElement(p_el, f"{{{NS_W}}}pPr")

    spacing = etree.SubElement(p_pr, f"{{{NS_W}}}spacing")
    spacing.set(f"{{{NS_W}}}before", "0")
    spacing.set(f"{{{NS_W}}}after", "0")
    if line_spacing_pt and line_spacing_pt >= 6.0:
        spacing.set(f"{{{NS_W}}}line", str(max(120, int(round(line_spacing_pt * PT_TO_TWIPS)))))
        spacing.set(f"{{{NS_W}}}lineRule", "atLeast")

    if left_indent_pt >= 1.5:
        ind_el = etree.SubElement(p_pr, f"{{{NS_W}}}ind")
        ind_el.set(f"{{{NS_W}}}left", str(_pt_to_twips(left_indent_pt)))

    if alignment in ("center", "right", "both", "justify"):
        jc = etree.SubElement(p_pr, f"{{{NS_W}}}jc")
        jc.set(f"{{{NS_W}}}val", "both" if alignment == "justify" else alignment)

    for sp in spans:
        raw_txt = _clean_xml_text(str(_sp_get(sp, "text", "") or ""))
        txt = clean_cjk_fake_spaces(raw_txt)
        if not txt:
            continue

        r_el = etree.SubElement(p_el, f"{{{NS_W}}}r")
        r_pr = etree.SubElement(r_el, f"{{{NS_W}}}rPr")

        font_hint = str(_sp_get(sp, "font", "") or _sp_get(sp, "font_name", "") or "")
        has_astral = contains_astral_cjk(txt)
        latin_font, cjk_font = map_pdf_font(
            font_hint,
            prefer_cjk=prefer_cjk,
            has_astral=False,
        )
        if has_astral and all(not c.isascii() for c in txt if not c.isspace()):
            cjk_font = astral_cjk_font_for_text(txt)

        rfonts = etree.SubElement(r_pr, f"{{{NS_W}}}rFonts")
        rfonts.set(f"{{{NS_W}}}ascii", latin_font)
        rfonts.set(f"{{{NS_W}}}hAnsi", latin_font)
        rfonts.set(f"{{{NS_W}}}eastAsia", cjk_font)
        rfonts.set(f"{{{NS_W}}}cs", latin_font)

        if _sp_get(sp, "bold", False):
            etree.SubElement(r_pr, f"{{{NS_W}}}b")
            etree.SubElement(r_pr, f"{{{NS_W}}}bCs")
        if _sp_get(sp, "italic", False):
            etree.SubElement(r_pr, f"{{{NS_W}}}i")
            etree.SubElement(r_pr, f"{{{NS_W}}}iCs")
        if _sp_get(sp, "strikethrough", False) or _sp_get(sp, "strike", False):
            etree.SubElement(r_pr, f"{{{NS_W}}}strike")

        color_hex = _sp_get(sp, "color_hex", None)
        if color_hex:
            c_clean = str(color_hex).lstrip("#").upper()
            if re.fullmatch(r"[0-9A-F]{6}", c_clean):
                col_el = etree.SubElement(r_pr, f"{{{NS_W}}}color")
                col_el.set(f"{{{NS_W}}}val", c_clean)

        is_sup = bool(_sp_get(sp, "superscript", False))
        is_sub = bool(_sp_get(sp, "subscript", False)) and not is_sup
        raw_sz = float(_sp_get(sp, "size_pt", None) or _sp_get(sp, "font_size_pt", 10.5) or 10.5)
        if is_sup or is_sub:
            # Compensate base font size so Word's superscript/subscript scaling doesn't double-shrink glyphs
            base_sz = _sp_get(sp, "base_size_pt", None)
            size_pt = float(base_sz) if base_sz else round(raw_sz / 0.65, 1)
        else:
            size_pt = raw_sz
        half_pt = max(10, min(288, int(round(size_pt * 2.0))))
        sz = etree.SubElement(r_pr, f"{{{NS_W}}}sz")
        sz.set(f"{{{NS_W}}}val", str(half_pt))
        sz_cs = etree.SubElement(r_pr, f"{{{NS_W}}}szCs")
        sz_cs.set(f"{{{NS_W}}}val", str(half_pt))

        if _sp_get(sp, "underline", False):
            u_el = etree.SubElement(r_pr, f"{{{NS_W}}}u")
            u_el.set(f"{{{NS_W}}}val", "single")

        bg_hex = _sp_get(sp, "bg_color_hex", None) or _sp_get(sp, "highlight_hex", None)
        if bg_hex:
            bg_clean = str(bg_hex).lstrip("#").upper()
            if re.fullmatch(r"[0-9A-F]{6}", bg_clean):
                shd_el = etree.SubElement(r_pr, f"{{{NS_W}}}shd")
                shd_el.set(f"{{{NS_W}}}val", "clear")
                shd_el.set(f"{{{NS_W}}}color", "auto")
                shd_el.set(f"{{{NS_W}}}fill", bg_clean)

        if is_sup or is_sub:
            va_el = etree.SubElement(r_pr, f"{{{NS_W}}}vertAlign")
            va_el.set(f"{{{NS_W}}}val", "superscript" if is_sup else "subscript")

        t_el = etree.SubElement(r_el, f"{{{NS_W}}}t")
        t_el.text = txt
        if txt[0].isspace() or txt[-1].isspace():
            t_el.set(XML_SPACE, "preserve")

    return p_el


def build_alternate_content_textbox(
    *,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    paragraphs: list[Any],
    docpr_id: int,
    z_order: int = 251658240,
    prefer_cjk: str = "",
    page_w_pt: float = 595.28,
    page_h_pt: float = 841.89,
    max_w_pt: float | None = None,
) -> etree._Element:
    """Create a Word 2016 / WPS compliant ``<mc:AlternateContent>`` positioned textbox.

    ``<mc:Choice Requires="wps">`` holds DrawingML ``w:drawing/wp:anchor/wps:wsp``.
    ``<mc:Fallback>`` holds a lightweight VML ``w:pict/v:shape/v:textbox``.
    Strictly contains only ``w:p`` paragraphs — never nested tables or drawings.
    """
    safe_x = max(0.0, min(x_pt, max(0.0, page_w_pt - 8.0)))
    safe_y = max(0.0, min(y_pt, max(0.0, page_h_pt - 8.0)))
    # Generous width headroom (+14% + 10pt) clamped to right neighbor/page edge to prevent wrap overlap
    padded_w = max(14.0, w_pt + max(10.0, w_pt * 0.14))
    avail_w = max(12.0, page_w_pt - safe_x)
    if max_w_pt is not None and max_w_pt > 0.0:
        avail_w = min(avail_w, max(w_pt + 2.0, max_w_pt))
    safe_w = min(padded_w, avail_w)
    safe_h = max(10.0, min(h_pt + 4.0, max(10.0, page_h_pt - safe_y)))

    x_emu = _pt_to_emu(safe_x)
    y_emu = _pt_to_emu(safe_y)
    w_emu = max(PT_TO_EMU, _pt_to_emu(safe_w))
    h_emu = max(PT_TO_EMU, _pt_to_emu(safe_h))

    nsmap = {
        "mc": NS_MC,
        "w": NS_W,
        "wp": NS_WP,
        "a": NS_A,
        "wps": NS_WPS,
        "v": NS_V,
    }
    alt = etree.Element(f"{{{NS_MC}}}AlternateContent", nsmap=nsmap)

    # ---- Choice: Word 2010+ / 2016 / 365 / WPS DrawingML Textbox ----
    choice = etree.SubElement(alt, f"{{{NS_MC}}}Choice")
    choice.set("Requires", "wps")

    drawing = etree.SubElement(choice, f"{{{NS_W}}}drawing")
    anchor = etree.SubElement(
        drawing,
        f"{{{NS_WP}}}anchor",
        distT="0",
        distB="0",
        distL="0",
        distR="0",
        simplePos="0",
        relativeHeight=str(max(1, int(z_order))),
        behindDoc="0",
        locked="0",
        layoutInCell="1",
        allowOverlap="1",
    )
    etree.SubElement(anchor, f"{{{NS_WP}}}simplePos", x="0", y="0")

    pos_h = etree.SubElement(anchor, f"{{{NS_WP}}}positionH", relativeFrom="page")
    pos_h_off = etree.SubElement(pos_h, f"{{{NS_WP}}}posOffset")
    pos_h_off.text = str(x_emu)

    pos_v = etree.SubElement(anchor, f"{{{NS_WP}}}positionV", relativeFrom="page")
    pos_v_off = etree.SubElement(pos_v, f"{{{NS_WP}}}posOffset")
    pos_v_off.text = str(y_emu)

    etree.SubElement(anchor, f"{{{NS_WP}}}extent", cx=str(w_emu), cy=str(h_emu))
    etree.SubElement(anchor, f"{{{NS_WP}}}effectExtent", l="0", t="0", r="0", b="0")
    etree.SubElement(anchor, f"{{{NS_WP}}}wrapNone")
    etree.SubElement(
        anchor,
        f"{{{NS_WP}}}docPr",
        id=str(docpr_id),
        name=f"TextBox {docpr_id}",
    )
    cnv_gf = etree.SubElement(anchor, f"{{{NS_WP}}}cNvGraphicFramePr")
    etree.SubElement(cnv_gf, f"{{{NS_A}}}graphicFrameLocks", noChangeAspect="0")

    graphic = etree.SubElement(anchor, f"{{{NS_A}}}graphic")
    graphic_data = etree.SubElement(
        graphic,
        f"{{{NS_A}}}graphicData",
        uri=NS_WPS,
    )
    wsp = etree.SubElement(graphic_data, f"{{{NS_WPS}}}wsp")
    etree.SubElement(wsp, f"{{{NS_WPS}}}cNvSpPr", txBox="1")

    sp_pr = etree.SubElement(wsp, f"{{{NS_WPS}}}spPr")
    xfrm = etree.SubElement(sp_pr, f"{{{NS_A}}}xfrm")
    etree.SubElement(xfrm, f"{{{NS_A}}}off", x="0", y="0")
    etree.SubElement(xfrm, f"{{{NS_A}}}ext", cx=str(w_emu), cy=str(h_emu))
    prst_geom = etree.SubElement(sp_pr, f"{{{NS_A}}}prstGeom", prst="rect")
    etree.SubElement(prst_geom, f"{{{NS_A}}}avLst")
    etree.SubElement(sp_pr, f"{{{NS_A}}}noFill")
    ln = etree.SubElement(sp_pr, f"{{{NS_A}}}ln")
    etree.SubElement(ln, f"{{{NS_A}}}noFill")

    txbx = etree.SubElement(wsp, f"{{{NS_WPS}}}txbx")
    txbx_content = etree.SubElement(txbx, f"{{{NS_W}}}txbxContent")

    fallback_lines: list[str] = []
    for para_entry in paragraphs:
        if isinstance(para_entry, dict) and "spans" in para_entry:
            para_spans = para_entry.get("spans") or []
            p_indent = float(para_entry.get("left_indent_pt", 0.0) or 0.0)
            p_ls = para_entry.get("line_spacing_pt")
            p_align = str(para_entry.get("alignment", "left") or "left")
        else:
            para_spans = para_entry
            p_indent = 0.0
            p_ls = None
            p_align = "left"

        p_el = _build_styled_paragraph_elem(
            para_spans,
            prefer_cjk=prefer_cjk,
            alignment=p_align,
            line_spacing_pt=p_ls,
            left_indent_pt=p_indent,
        )
        if p_el.find(f"{{{NS_W}}}r") is not None:
            txbx_content.append(p_el)
            line_txt = "".join(
                clean_cjk_fake_spaces(_clean_xml_text(str(_sp_get(s, "text", "") or "")))
                for s in para_spans
            )
            if line_txt:
                fallback_lines.append(line_txt)

    if len(txbx_content) == 0:
        etree.SubElement(txbx_content, f"{{{NS_W}}}p")

    body_pr = etree.SubElement(
        wsp,
        f"{{{NS_WPS}}}bodyPr",
        rot="0",
        spcFirstLastPara="0",
        vertOverflow="overflow",
        horzOverflow="overflow",
        vert="horz",
        wrap="square",
        lIns="0",
        tIns="0",
        rIns="0",
        bIns="0",
        numCol="1",
        spcCol="0",
        rtlCol="0",
        fromWordArt="0",
        anchor="t",
        anchorCtr="0",
        forceAA="0",
        compatLnSpc="1",
    )
    tx_warp = etree.SubElement(body_pr, f"{{{NS_A}}}prstTxWarp", prst="textNoShape")
    etree.SubElement(tx_warp, f"{{{NS_A}}}avLst")
    etree.SubElement(body_pr, f"{{{NS_A}}}spAutoFit")

    # ---- Fallback: Lightweight VML Textbox for legacy Word readers ----
    fallback = etree.SubElement(alt, f"{{{NS_MC}}}Fallback")
    pict = etree.SubElement(fallback, f"{{{NS_W}}}pict")
    v_style = (
        f"position:absolute;margin-left:{safe_x:.2f}pt;margin-top:{safe_y:.2f}pt;"
        f"width:{safe_w:.2f}pt;height:{safe_h:.2f}pt;z-index:{docpr_id};"
        f"mso-position-horizontal-relative:page;mso-position-vertical-relative:page"
    )
    v_shape = etree.SubElement(
        pict,
        f"{{{NS_V}}}shape",
        id=f"_x0000_s{1024 + docpr_id}",
        style=v_style,
        filled="f",
        stroked="f",
    )
    v_textbox = etree.SubElement(v_shape, f"{{{NS_V}}}textbox", inset="0,0,0,0")
    fb_content = etree.SubElement(v_textbox, f"{{{NS_W}}}txbxContent")
    if fallback_lines:
        for line_txt in fallback_lines:
            fb_p = etree.SubElement(fb_content, f"{{{NS_W}}}p")
            fb_r = etree.SubElement(fb_p, f"{{{NS_W}}}r")
            fb_t = etree.SubElement(fb_r, f"{{{NS_W}}}t")
            fb_t.text = line_txt
            if line_txt[0].isspace() or line_txt[-1].isspace():
                fb_t.set(XML_SPACE, "preserve")
    else:
        etree.SubElement(fb_content, f"{{{NS_W}}}p")

    return alt


# ---------------------------------------------------------------------------
# Smart 240 DPI Aspect-Locked Image Downsampling & PNG/JPEG Encoding
# ---------------------------------------------------------------------------


def _compute_aspect_locked_dims(orig_w: int, orig_h: int, max_dim_px: int) -> tuple[int, int]:
    """Scale ``(orig_w, orig_h)`` to fit ``max_dim_px`` with aspect-ratio error < 0.2%."""
    long_side = max(orig_w, orig_h)
    if long_side <= max_dim_px:
        return orig_w, orig_h

    orig_ar = orig_w / float(max(1, orig_h))
    scale = max_dim_px / float(long_side)
    base_w = max(1, int(round(orig_w * scale)))
    base_h = max(1, int(round(orig_h * scale)))

    best_pair = (base_w, base_h)
    best_err = abs((base_w / float(base_h)) - orig_ar) / orig_ar
    if best_err < 0.0015:
        return best_pair

    for dw in (-1, 0, 1):
        cw = max(1, min(max_dim_px, base_w + dw))
        for dh in (-1, 0, 1):
            ch = max(1, min(max_dim_px, base_h + dh))
            err = abs((cw / float(ch)) - orig_ar) / orig_ar
            if err < best_err:
                best_err = err
                best_pair = (cw, ch)
    return best_pair


def _encode_smart_image(
    pil_im: Image.Image,
    *,
    disp_w_pt: float = 0.0,
    disp_h_pt: float = 0.0,
    had_alpha: bool = False,
    force_jpeg: bool = False,
) -> tuple[bytes, int, int] | None:
    """Downsample to 240 DPI display cap (600..2200px) and encode as PNG or JPEG(quality=85)."""
    w, h = pil_im.size
    if w <= 0 or h <= 0:
        return None

    alpha_present = had_alpha or (
        pil_im.mode in ("RGBA", "LA", "PA")
        or (pil_im.mode == "P" and "transparency" in pil_im.info)
    )
    if alpha_present:
        rgba = pil_im.convert("RGBA")
        bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgb_im = Image.alpha_composite(bg, rgba).convert("RGB")
    elif pil_im.mode != "RGB":
        rgb_im = pil_im.convert("RGB")
    else:
        rgb_im = pil_im

    if disp_w_pt > 1.0 or disp_h_pt > 1.0:
        disp_long_pt = max(disp_w_pt, disp_h_pt)
        target_px = int(round(disp_long_pt * SMART_IMAGE_DPI / 72.0))
        max_px = max(SMART_IMAGE_MIN_MAX_PX, min(SMART_IMAGE_HARD_CAP_PX, target_px))
    else:
        max_px = SMART_IMAGE_HARD_CAP_PX

    new_w, new_h = _compute_aspect_locked_dims(w, h, max_px)
    if (new_w, new_h) != (w, h):
        # Fast integer box pre-reduction on huge 48MP images before Lanczos filter
        reduce_factor = min(w // max(1, new_w), h // max(1, new_h)) // 2
        if reduce_factor >= 2:
            rgb_im = rgb_im.reduce(reduce_factor)
        rgb_im = rgb_im.resize((new_w, new_h), resample=Image.Resampling.LANCZOS)

    use_jpeg = False
    if force_jpeg and not alpha_present:
        use_jpeg = True
    elif not alpha_present and (new_w * new_h) >= 160_000:
        tw = min(128, new_w)
        th = min(128, new_h)
        thumb = np.asarray(
            rgb_im.resize((tw, th), resample=Image.Resampling.NEAREST),
            dtype=np.uint8,
        )
        flat_h = float(np.mean(np.all(thumb[:, 1:, :] == thumb[:, :-1, :], axis=2))) if tw > 1 else 1.0
        flat_v = float(np.mean(np.all(thumb[1:, :, :] == thumb[:-1, :, :], axis=2))) if th > 1 else 1.0
        flat_ratio = 0.5 * (flat_h + flat_v)
        unique_colors = int(np.unique(thumb.reshape(-1, 3), axis=0).shape[0])
        if flat_ratio < 0.55 or unique_colors > 1024:
            use_jpeg = True

    buf = io.BytesIO()
    if use_jpeg:
        rgb_im.save(buf, format="JPEG", quality=85, optimize=True)
    else:
        rgb_im.save(buf, format="PNG", optimize=True)
    return buf.getvalue(), new_w, new_h


def _normalize_image_to_srgb_png(
    img_bytes: bytes,
    *,
    disp_w_pt: float = 0.0,
    disp_h_pt: float = 0.0,
) -> tuple[bytes, int, int] | None:
    """Decode image bytes via Pillow, downsample to 240 DPI cap, and encode cleanly as sRGB."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            im.load()
            return _encode_smart_image(im, disp_w_pt=disp_w_pt, disp_h_pt=disp_h_pt)
    except Exception:
        return None


def _extract_pixmap_srgb_png(
    pdf_doc: pymupdf.Document,
    xref: int,
    smask: int = 0,
    *,
    disp_w_pt: float = 0.0,
    disp_h_pt: float = 0.0,
) -> tuple[bytes, int, int] | None:
    """Extract PDF image xref via MuPDF Pixmap (CMYK/SMask safe) with smart 240 DPI encoding."""
    pix = None
    mask_pix = None
    combined = None
    had_alpha = bool(smask and smask > 0)
    try:
        pix = pymupdf.Pixmap(pdf_doc, xref)
        if pix.alpha:
            had_alpha = True
        if pix.colorspace is None or pix.colorspace.n != 3:
            rgb_pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            pix = rgb_pix

        if smask and smask > 0:
            try:
                mask_pix = pymupdf.Pixmap(pdf_doc, smask)
                if mask_pix.width == pix.width and mask_pix.height == pix.height:
                    if mask_pix.colorspace is not None and mask_pix.colorspace.n != 1:
                        mask_pix = pymupdf.Pixmap(pymupdf.csGRAY, mask_pix)
                    if pix.alpha:
                        pix = pymupdf.Pixmap(pix, 0)
                    combined = pymupdf.Pixmap(pix, mask_pix)
                    pix = combined
                    had_alpha = True
            except Exception:
                pass

        mode = "RGBA" if pix.alpha else "RGB"
        pil_im = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
        return _encode_smart_image(
            pil_im,
            disp_w_pt=disp_w_pt,
            disp_h_pt=disp_h_pt,
            had_alpha=had_alpha,
        )
    except Exception:
        try:
            raw = pdf_doc.extract_image(xref)
            if raw and raw.get("image"):
                return _normalize_image_to_srgb_png(
                    raw["image"],
                    disp_w_pt=disp_w_pt,
                    disp_h_pt=disp_h_pt,
                )
        except Exception:
            return None
        return None


def build_anchored_image_drawing(
    *,
    r_id: str,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_id: int,
    behind_doc: bool = True,
    z_order: int = 251657216,
    name: str = "",
) -> etree._Element:
    """Build a normative DrawingML ``<w:drawing><wp:anchor relativeFrom="page">`` picture."""
    x_emu = _pt_to_emu(max(0.0, x_pt))
    y_emu = _pt_to_emu(max(0.0, y_pt))
    w_emu = max(PT_TO_EMU, _pt_to_emu(max(2.0, w_pt)))
    h_emu = max(PT_TO_EMU, _pt_to_emu(max(2.0, h_pt)))
    img_name = name or f"Picture {docpr_id}"

    nsmap = {
        "w": NS_W,
        "wp": NS_WP,
        "a": NS_A,
        "pic": NS_PIC,
        "r": NS_R,
    }
    drawing = etree.Element(f"{{{NS_W}}}drawing", nsmap=nsmap)
    anchor = etree.SubElement(
        drawing,
        f"{{{NS_WP}}}anchor",
        distT="0",
        distB="0",
        distL="0",
        distR="0",
        simplePos="0",
        relativeHeight=str(max(1, int(z_order))),
        behindDoc="1" if behind_doc else "0",
        locked="0",
        layoutInCell="1",
        allowOverlap="1",
    )
    etree.SubElement(anchor, f"{{{NS_WP}}}simplePos", x="0", y="0")

    pos_h = etree.SubElement(anchor, f"{{{NS_WP}}}positionH", relativeFrom="page")
    pos_h_off = etree.SubElement(pos_h, f"{{{NS_WP}}}posOffset")
    pos_h_off.text = str(x_emu)

    pos_v = etree.SubElement(anchor, f"{{{NS_WP}}}positionV", relativeFrom="page")
    pos_v_off = etree.SubElement(pos_v, f"{{{NS_WP}}}posOffset")
    pos_v_off.text = str(y_emu)

    etree.SubElement(anchor, f"{{{NS_WP}}}extent", cx=str(w_emu), cy=str(h_emu))
    etree.SubElement(anchor, f"{{{NS_WP}}}effectExtent", l="0", t="0", r="0", b="0")
    etree.SubElement(anchor, f"{{{NS_WP}}}wrapNone")
    etree.SubElement(anchor, f"{{{NS_WP}}}docPr", id=str(docpr_id), name=img_name)
    cnv_gf = etree.SubElement(anchor, f"{{{NS_WP}}}cNvGraphicFramePr")
    etree.SubElement(cnv_gf, f"{{{NS_A}}}graphicFrameLocks", noChangeAspect="1")

    graphic = etree.SubElement(anchor, f"{{{NS_A}}}graphic")
    graphic_data = etree.SubElement(graphic, f"{{{NS_A}}}graphicData", uri=NS_PIC)
    pic = etree.SubElement(graphic_data, f"{{{NS_PIC}}}pic")

    nv_pic_pr = etree.SubElement(pic, f"{{{NS_PIC}}}nvPicPr")
    etree.SubElement(nv_pic_pr, f"{{{NS_PIC}}}cNvPr", id=str(docpr_id), name=img_name)
    etree.SubElement(nv_pic_pr, f"{{{NS_PIC}}}cNvPicPr")

    blip_fill = etree.SubElement(pic, f"{{{NS_PIC}}}blipFill")
    blip = etree.SubElement(blip_fill, f"{{{NS_A}}}blip")
    blip.set(f"{{{NS_R}}}embed", r_id)
    stretch = etree.SubElement(blip_fill, f"{{{NS_A}}}stretch")
    etree.SubElement(stretch, f"{{{NS_A}}}fillRect")

    sp_pr = etree.SubElement(pic, f"{{{NS_PIC}}}spPr")
    xfrm = etree.SubElement(sp_pr, f"{{{NS_A}}}xfrm")
    etree.SubElement(xfrm, f"{{{NS_A}}}off", x="0", y="0")
    etree.SubElement(xfrm, f"{{{NS_A}}}ext", cx=str(w_emu), cy=str(h_emu))
    prst_geom = etree.SubElement(sp_pr, f"{{{NS_A}}}prstGeom", prst="rect")
    etree.SubElement(prst_geom, f"{{{NS_A}}}avLst")

    return drawing


def _attach_anchored_image(
    doc: DocxDocument,
    anchor_p: etree._Element,
    img_bytes: bytes,
    *,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_counter: _DocPrCounter,
    behind_doc: bool = True,
    z_order: int = 251657216,
    name: str = "",
) -> bool:
    """Register image bytes on ``doc.part`` and append an anchored drawing run to ``anchor_p``."""
    try:
        r_id, _ = doc.part.get_or_add_image(io.BytesIO(img_bytes))
    except Exception as exc:
        logger.warning("Failed to add image to docx part: %s", exc)
        return False

    docpr_id = docpr_counter.next()
    drawing = build_anchored_image_drawing(
        r_id=r_id,
        x_pt=x_pt,
        y_pt=y_pt,
        w_pt=w_pt,
        h_pt=h_pt,
        docpr_id=docpr_id,
        behind_doc=behind_doc,
        z_order=z_order,
        name=name or f"Image {docpr_id}",
    )
    run_el = OxmlElement("w:r")
    run_el.append(drawing)
    anchor_p.append(run_el)
    return True


# ---------------------------------------------------------------------------
# Fixed-Layout Top-Level Table Builder (NEVER Nested Inside Textboxes)
# ---------------------------------------------------------------------------


def _detect_page_tables_for_exact(
    pdf_bytes: bytes,
    pdf_doc: pymupdf.Document,
    plumber_pool: _LazyExactPlumberPool,
    page: pymupdf.Page,
    page_idx: int,
    options: ConvertOptions,
    *,
    clip_bbox: BBox | None = None,
) -> list[EnhancedTable]:
    """Detect structured tables reusing shared ``pdf_doc`` and lazy ``plumber_pool``."""
    if options.enhance_tables:
        try:
            from inkflow_pdf.engine.table_enhancer import detect_and_enhance_tables

            tables = detect_and_enhance_tables(
                pdf_bytes,
                page_idx,
                options,
                fitz_doc=pdf_doc,
                plumber_factory=plumber_pool.get,
                clip_bbox=clip_bbox,
            )
            if tables:
                return tables
        except Exception as exc:
            logger.debug("table_enhancer fallback on page %d: %s", page_idx, exc)

    # Lightweight PyMuPDF lattice fallback when enhance_tables=False
    found: list[EnhancedTable] = []
    if not page.get_drawings():
        return found
    try:
        if clip_bbox is not None:
            clip_r = pymupdf.Rect(
                clip_bbox[0] - 2.0, clip_bbox[1] - 2.0, clip_bbox[2] + 2.0, clip_bbox[3] + 2.0
            ) & page.rect
            if clip_r.is_empty:
                return []
            finder = page.find_tables(clip=clip_r)
        else:
            finder = page.find_tables()
        raw_tables = getattr(finder, "tables", None) or []
    except Exception:
        return []

    for tbl in raw_tables:
        try:
            rows_data = tbl.extract() or []
            if not rows_data:
                continue
            n_rows = len(rows_data)
            n_cols = max((len(r) for r in rows_data), default=0)
            if n_rows == 0 or n_cols == 0:
                continue
            n_cols = min(n_cols, WORD_MAX_TABLE_COLS)
            bx0, by0, bx1, by1 = [float(v) for v in tbl.bbox]
            col_w = max(12.0, (bx1 - bx0) / max(1, n_cols))
            cells: list[EnhancedCell] = []
            for r_i, row in enumerate(rows_data):
                for c_i in range(n_cols):
                    val = str(row[c_i] or "").strip() if c_i < len(row) and row[c_i] is not None else ""
                    cells.append(
                        EnhancedCell(
                            row=r_i,
                            col=c_i,
                            text=val,
                            bold=(r_i == 0),
                            font_size_pt=9.5,
                        )
                    )
            found.append(
                EnhancedTable(
                    page_index=page_idx,
                    bbox=(bx0, by0, bx1, by1),
                    rows=n_rows,
                    cols=n_cols,
                    cells=cells,
                    col_widths_pt=[col_w] * n_cols,
                    has_borders=True,
                    has_header_row=True,
                    source="pymupdf",
                )
            )
        except Exception:
            continue
    return found


def _append_fixed_layout_table(
    doc: DocxDocument,
    table: EnhancedTable,
    *,
    coord_scale: float = 1.0,
    prefer_cjk: str = "",
) -> etree._Element | None:
    """Emit a top-level ``w:tbl`` with ``w:tblLayout w:type="fixed"`` and exact positioning."""
    n_rows = max(0, int(table.rows))
    n_cols = max(0, min(WORD_MAX_TABLE_COLS, int(table.cols)))
    if n_rows == 0 or n_cols == 0:
        return None

    header_rows = max(1, min(n_rows, int(getattr(table, "header_rows", 1) or 1)))
    has_inside_h = bool(getattr(table, "has_inside_h", False))

    bx0, by0, bx1, by1 = table.bbox
    sx0 = max(0.0, bx0 * coord_scale)
    sy0 = max(0.0, by0 * coord_scale)
    total_w_pt = max(36.0, (bx1 - bx0) * coord_scale)

    col_widths_pt = [w * coord_scale for w in (table.col_widths_pt or [])][:n_cols]
    if len(col_widths_pt) < n_cols:
        default_w = total_w_pt / n_cols
        col_widths_pt.extend([default_w] * (n_cols - len(col_widths_pt)))
    col_twips = [max(180, _pt_to_twips(w)) for w in col_widths_pt]
    total_twips = sum(col_twips)

    tbl_el = etree.Element(f"{{{NS_W}}}tbl")
    tbl_pr = etree.SubElement(tbl_el, f"{{{NS_W}}}tblPr")

    tblp = etree.SubElement(tbl_pr, f"{{{NS_W}}}tblpPr")
    tblp.set(f"{{{NS_W}}}leftFromText", "0")
    tblp.set(f"{{{NS_W}}}rightFromText", "0")
    tblp.set(f"{{{NS_W}}}topFromText", "0")
    tblp.set(f"{{{NS_W}}}bottomFromText", "0")
    tblp.set(f"{{{NS_W}}}vertAnchor", "page")
    tblp.set(f"{{{NS_W}}}horzAnchor", "page")
    tblp.set(f"{{{NS_W}}}tblpX", str(_pt_to_twips(sx0)))
    tblp.set(f"{{{NS_W}}}tblpY", str(_pt_to_twips(sy0)))

    tbl_w = etree.SubElement(tbl_pr, f"{{{NS_W}}}tblW")
    tbl_w.set(f"{{{NS_W}}}w", str(total_twips))
    tbl_w.set(f"{{{NS_W}}}type", "dxa")

    # Borders: classic three-line vs horizontal-only modern report vs full lattice vs borderless
    borders = etree.SubElement(tbl_pr, f"{{{NS_W}}}tblBorders")
    if table.is_three_line:
        for side, val, sz, col in (
            ("top", "single", "12", "333333"),
            ("bottom", "single", "12", "333333"),
            ("left", "none", "0", "auto"),
            ("right", "none", "0", "auto"),
            ("insideH", "none", "0", "auto"),
            ("insideV", "none", "0", "auto"),
        ):
            b_el = etree.SubElement(borders, f"{{{NS_W}}}{side}")
            b_el.set(f"{{{NS_W}}}val", val)
            if val != "none":
                b_el.set(f"{{{NS_W}}}sz", sz)
                b_el.set(f"{{{NS_W}}}space", "0")
                b_el.set(f"{{{NS_W}}}color", col)
    elif has_inside_h:
        for side, val, sz, col in (
            ("top", "single", "8", "666666"),
            ("bottom", "single", "8", "666666"),
            ("left", "none", "0", "auto"),
            ("right", "none", "0", "auto"),
            ("insideH", "single", "4", "CCCCCC"),
            ("insideV", "none", "0", "auto"),
        ):
            b_el = etree.SubElement(borders, f"{{{NS_W}}}{side}")
            b_el.set(f"{{{NS_W}}}val", val)
            if val != "none":
                b_el.set(f"{{{NS_W}}}sz", sz)
                b_el.set(f"{{{NS_W}}}space", "0")
                b_el.set(f"{{{NS_W}}}color", col)
    elif table.has_borders:
        for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
            b_el = etree.SubElement(borders, f"{{{NS_W}}}{side}")
            b_el.set(f"{{{NS_W}}}val", "single")
            b_el.set(f"{{{NS_W}}}sz", "4")
            b_el.set(f"{{{NS_W}}}space", "0")
            b_el.set(f"{{{NS_W}}}color", "888888")
    else:
        for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
            b_el = etree.SubElement(borders, f"{{{NS_W}}}{side}")
            b_el.set(f"{{{NS_W}}}val", "none")

    tbl_layout = etree.SubElement(tbl_pr, f"{{{NS_W}}}tblLayout")
    tbl_layout.set(f"{{{NS_W}}}type", "fixed")

    cell_mar = etree.SubElement(tbl_pr, f"{{{NS_W}}}tblCellMar")
    for side, pad in (("top", "40"), ("bottom", "40"), ("left", "72"), ("right", "72")):
        m_el = etree.SubElement(cell_mar, f"{{{NS_W}}}{side}")
        m_el.set(f"{{{NS_W}}}w", pad)
        m_el.set(f"{{{NS_W}}}type", "dxa")

    tbl_grid = etree.SubElement(tbl_el, f"{{{NS_W}}}tblGrid")
    for cw in col_twips:
        gc_el = etree.SubElement(tbl_grid, f"{{{NS_W}}}gridCol")
        gc_el.set(f"{{{NS_W}}}w", str(cw))

    cell_map: dict[tuple[int, int], EnhancedCell] = {}
    for cell in table.cells:
        if 0 <= cell.row < n_rows and 0 <= cell.col < n_cols:
            cell_map[(cell.row, cell.col)] = cell

    vmerge_covered: set[tuple[int, int]] = set()
    vmerge_starts: dict[tuple[int, int], int] = {}
    for (r_i, c_i), cell in cell_map.items():
        rspan = max(1, min(n_rows - r_i, int(cell.row_span)))
        cspan = max(1, min(n_cols - c_i, int(cell.col_span)))
        if rspan > 1:
            vmerge_starts[(r_i, c_i)] = cspan
            for rr in range(r_i + 1, r_i + rspan):
                for cc in range(c_i, c_i + cspan):
                    vmerge_covered.add((rr, cc))

    for r_i in range(n_rows):
        tr_el = etree.SubElement(tbl_el, f"{{{NS_W}}}tr")
        if r_i < header_rows and (table.has_header_row or table.is_three_line):
            tr_pr = etree.SubElement(tr_el, f"{{{NS_W}}}trPr")
            etree.SubElement(tr_pr, f"{{{NS_W}}}tblHeader")

        c_i = 0
        while c_i < n_cols:
            cell = cell_map.get((r_i, c_i))
            is_v_cont = (r_i, c_i) in vmerge_covered or bool(
                cell is not None and cell.is_merged_continuation
            )
            cspan = 1
            if cell is not None and not is_v_cont:
                cspan = max(1, min(n_cols - c_i, int(cell.col_span)))
            elif is_v_cont:
                for rr in range(r_i - 1, -1, -1):
                    if (rr, c_i) in vmerge_starts:
                        cspan = min(n_cols - c_i, vmerge_starts[(rr, c_i)])
                        break

            tc_el = etree.SubElement(tr_el, f"{{{NS_W}}}tc")
            tc_pr = etree.SubElement(tc_el, f"{{{NS_W}}}tcPr")
            tc_w = etree.SubElement(tc_pr, f"{{{NS_W}}}tcW")
            tc_w.set(f"{{{NS_W}}}w", str(sum(col_twips[c_i : c_i + cspan])))
            tc_w.set(f"{{{NS_W}}}type", "dxa")

            if cspan > 1:
                gs = etree.SubElement(tc_pr, f"{{{NS_W}}}gridSpan")
                gs.set(f"{{{NS_W}}}val", str(cspan))
            if (r_i, c_i) in vmerge_starts:
                vm = etree.SubElement(tc_pr, f"{{{NS_W}}}vMerge")
                vm.set(f"{{{NS_W}}}val", "restart")
            elif is_v_cont:
                etree.SubElement(tc_pr, f"{{{NS_W}}}vMerge")

            # Header bottom separator rule under the last header row
            if (table.is_three_line or has_inside_h) and r_i == header_rows - 1:
                tc_b = etree.SubElement(tc_pr, f"{{{NS_W}}}tcBorders")
                bot = etree.SubElement(tc_b, f"{{{NS_W}}}bottom")
                bot.set(f"{{{NS_W}}}val", "single")
                bot.set(f"{{{NS_W}}}sz", "6")
                bot.set(f"{{{NS_W}}}space", "0")
                bot.set(f"{{{NS_W}}}color", "333333")

            if cell is not None and cell.bg_color:
                bg_hex = str(cell.bg_color).lstrip("#").upper()
                if re.fullmatch(r"[0-9A-F]{6}", bg_hex):
                    shd = etree.SubElement(tc_pr, f"{{{NS_W}}}shd")
                    shd.set(f"{{{NS_W}}}val", "clear")
                    shd.set(f"{{{NS_W}}}color", "auto")
                    shd.set(f"{{{NS_W}}}fill", bg_hex)

            valign = etree.SubElement(tc_pr, f"{{{NS_W}}}vAlign")
            valign.set(f"{{{NS_W}}}val", "center")

            cell_text = "" if is_v_cont else (cell.text if cell is not None else "")
            cell_color = getattr(cell, "color_hex", None) if cell is not None else None
            cell_font = str(getattr(cell, "font_name", "") or "") if cell is not None else ""
            lines = cell_text.splitlines() if cell_text else [""]
            for line_str in lines:
                span_dict: dict[str, Any] = {
                    "text": line_str,
                    "font": cell_font,
                    "size_pt": (cell.font_size_pt * coord_scale) if cell is not None else 9.5,
                    "bold": bool(cell.bold) if cell is not None else (r_i < header_rows),
                    "color_hex": cell_color,
                }
                p_el = _build_styled_paragraph_elem(
                    [span_dict],
                    prefer_cjk=prefer_cjk,
                    alignment=cell.alignment if cell is not None else "left",
                )
                tc_el.append(p_el)

            if len(tc_el) == 0 or tc_el[-1].tag != f"{{{NS_W}}}p":
                etree.SubElement(tc_el, f"{{{NS_W}}}p")

            c_i += cspan

    body = doc.element.body
    sect_pr = body.find(f"{{{NS_W}}}sectPr")
    if sect_pr is not None:
        body.insert(list(body).index(sect_pr), tbl_el)
    else:
        body.append(tbl_el)

    return _add_zero_height_anchor_paragraph(doc)


# ---------------------------------------------------------------------------
# Rich Style Annotation/Drawing Cues & Column-Safe Text Segment Clustering
# ---------------------------------------------------------------------------


def _extract_page_style_cues(
    page: pymupdf.Page,
    table_bboxes: list[BBox],
    *,
    body_clip_bbox: BBox | None = None,
) -> tuple[list[tuple[BBox, str]], list[BBox], list[BBox], list[tuple[float, float, float]]]:
    """Collect inline highlight color rects, strikeout rects, underline rects, and thin horiz rules."""
    rect = (pymupdf.Rect(body_clip_bbox) & page.rect) if body_clip_bbox is not None else page.rect
    if rect.is_empty:
        return [], [], [], []
    page_area = max(1.0, float(rect.width * rect.height))
    highlight_rects: list[tuple[BBox, str]] = []
    strike_rects: list[BBox] = []
    underline_rects: list[BBox] = []
    horiz_rules: list[tuple[float, float, float]] = []

    # 1. PDF markup annotations (/Highlight, /StrikeOut, /Underline)
    try:
        for annot in page.annots() or ():
            subtype = annot.type[1] if annot.type and len(annot.type) > 1 else ""
            if subtype not in ("Highlight", "StrikeOut", "Underline"):
                continue
            ar = pymupdf.Rect(annot.rect) & rect if getattr(annot, "rect", None) else pymupdf.Rect()
            if ar.is_empty:
                continue
            ab: BBox = (float(ar.x0), float(ar.y0), float(ar.x1), float(ar.y1))
            if subtype == "Highlight":
                colors = getattr(annot, "colors", None) or {}
                raw_col = colors.get("stroke") or colors.get("fill")
                hex_col = _float_rgb_to_hex(raw_col, allow_dark=False) or "FFF59D"
                highlight_rects.append((ab, hex_col))
            elif subtype == "StrikeOut":
                strike_rects.append(ab)
            elif subtype == "Underline":
                underline_rects.append(ab)
    except Exception:
        pass

    # 2. Vector drawings outside tables (inline light background fills + underline/strikeout lines)
    try:
        drawings = page.get_drawings() or []
    except Exception:
        drawings = []

    for d in drawings:
        dr_raw = d.get("rect")
        if dr_raw is None:
            continue
        r_raw = pymupdf.Rect(dr_raw)
        dx0 = max(float(rect.x0), float(r_raw.x0))
        dy0 = max(float(rect.y0), float(r_raw.y0))
        dx1 = min(float(rect.x1), float(r_raw.x1))
        dy1 = min(float(rect.y1), float(r_raw.y1))
        if dx1 < dx0 or dy1 < dy0 or (dx1 - dx0 < 0.5 and dy1 - dy0 < 0.5):
            continue
        db: BBox = (dx0, dy0, dx1, dy1)
        if table_bboxes and _bbox_center_in_any(db, table_bboxes, pad=1.0):
            continue

        dw = dx1 - dx0
        dh = dy1 - dy0
        fill_col = d.get("fill")
        stroke_col = d.get("color")

        # Extract explicit horizontal line segments ("l", p1, p2) including zero-height strokes
        for item in d.get("items") or ():
            if item and item[0] == "l" and len(item) >= 3:
                pt1, pt2 = item[1], item[2]
                px0 = max(float(rect.x0), min(float(pt1.x), float(pt2.x)))
                px1 = min(float(rect.x1), max(float(pt1.x), float(pt2.x)))
                py_mid = (float(pt1.y) + float(pt2.y)) * 0.5
                if abs(float(pt1.y) - float(pt2.y)) <= 1.5 and (px1 - px0) >= 4.0:
                    if not (table_bboxes and _bbox_center_in_any((px0, py_mid, px1, py_mid), table_bboxes, pad=1.0)):
                        horiz_rules.append((px0, py_mid, px1))

        # Thin horizontal line or filled thin bar -> candidate strikeout / underline
        if dw >= 4.0 and dh <= 2.8 and (stroke_col is not None or fill_col is not None):
            horiz_rules.append((dx0, (dy0 + dy1) * 0.5, dx1))
            continue

        # Inline background color box behind text
        if fill_col is not None and dw >= 4.0 and 4.0 <= dh <= 36.0 and (dw * dh) < page_area * 0.22:
            hex_fill = _float_rgb_to_hex(fill_col, allow_dark=False)
            if hex_fill:
                highlight_rects.append((db, hex_fill))

    return highlight_rects, strike_rects, underline_rects, horiz_rules


def _match_span_decorations(
    sb: BBox,
    highlight_rects: list[tuple[BBox, str]],
    strike_rects: list[BBox],
    underline_rects: list[BBox],
    horiz_rules: list[tuple[float, float, float]],
) -> tuple[str | None, bool, bool]:
    """Return ``(bg_color_hex, strikethrough, underline)`` for a span bbox."""
    sx0, sy0, sx1, sy1 = sb
    sw = max(1.0, sx1 - sx0)
    sh = max(1.0, sy1 - sy0)
    scy = (sy0 + sy1) * 0.5

    bg_hex: str | None = None
    for hb, hcol in highlight_rects:
        ix = min(sx1, hb[2]) - max(sx0, hb[0])
        iy = min(sy1, hb[3]) - max(sy0, hb[1])
        if ix > sw * 0.45 and iy > sh * 0.40:
            bg_hex = hcol
            break

    is_strike = False
    for stb in strike_rects:
        if min(sx1, stb[2]) - max(sx0, stb[0]) >= sw * 0.40 and stb[1] - 2.0 <= scy <= stb[3] + 2.0:
            is_strike = True
            break

    is_under = False
    for ulb in underline_rects:
        if min(sx1, ulb[2]) - max(sx0, ulb[0]) >= sw * 0.40 and sy0 <= ulb[3] + 3.0 and sy1 >= ulb[1] - 3.0:
            is_under = True
            break

    if horiz_rules and sh >= 3.0:
        min_ov = max(2.5, sw * 0.45)
        for lx0, ly, lx1 in horiz_rules:
            if min(sx1, lx1) - max(sx0, lx0) < min_ov:
                continue
            rel_y = (ly - sy0) / sh
            if 0.28 <= rel_y <= 0.74:
                is_strike = True
            elif 0.78 <= rel_y <= 1.20:
                is_under = True

    return bg_hex, is_strike, is_under


def _extract_segments_from_pdf_line(
    line: dict[str, Any],
    *,
    coord_scale: float,
    highlight_rects: list[tuple[BBox, str]],
    strike_rects: list[BBox],
    underline_rects: list[BBox],
    horiz_rules: list[tuple[float, float, float]],
) -> tuple[list[dict[str, Any]], bool]:
    """Convert one PyMuPDF ``line`` into 1+ horizontal span segments (splitting gaps > 2.0*fs)."""
    raw_items: list[dict[str, Any]] = []
    for sp in line.get("spans", []):
        raw_t = _clean_xml_text(str(sp.get("text", "")))
        if not raw_t:
            continue
        sb_raw = sp.get("bbox")
        if not sb_raw or len(sb_raw) != 4:
            continue
        sb: BBox = (float(sb_raw[0]), float(sb_raw[1]), float(sb_raw[2]), float(sb_raw[3]))
        flags = int(sp.get("flags", 0) or 0)
        font_name = str(sp.get("font", "") or "")
        raw_fs = max(4.0, float(sp.get("size", 10.5) or 10.5))
        is_bold = bool(flags & 16) or ("bold" in font_name.lower())
        is_italic = bool(flags & 2) or ("italic" in font_name.lower() or "oblique" in font_name.lower())
        color_hex = _rgb_int_to_hex(sp.get("color"))
        bg_hex, is_strike, is_under = _match_span_decorations(
            sb, highlight_rects, strike_rects, underline_rects, horiz_rules
        )
        raw_items.append(
            {
                "text": raw_t,
                "bbox": sb,
                "flags": flags,
                "raw_fs": raw_fs,
                "size_pt": max(5.0, raw_fs * coord_scale),
                "font": font_name,
                "bold": is_bold,
                "italic": is_italic,
                "color_hex": color_hex,
                "bg_color_hex": bg_hex,
                "strikethrough": is_strike,
                "underline": is_under,
                "superscript": False,
                "subscript": False,
                "base_size_pt": None,
            }
        )

    if not raw_items:
        return [], False

    raw_items.sort(key=lambda s: s["bbox"][0])

    # Detect superscript / subscript relative to dominant baseline spans on this line
    non_empty = [s for s in raw_items if s["text"].strip()]
    if len(non_empty) >= 2:
        max_fs = max(s["raw_fs"] for s in non_empty)
        ref_spans = [s for s in non_empty if s["raw_fs"] >= max_fs * 0.82 and not (s["flags"] & 1)]
        if not ref_spans:
            ref_spans = [s for s in non_empty if s["raw_fs"] >= max_fs * 0.82]
        if ref_spans:
            base_raw_fs = statistics.mean(s["raw_fs"] for s in ref_spans)
            ref_y0 = statistics.mean(s["bbox"][1] for s in ref_spans)
            ref_y1 = statistics.mean(s["bbox"][3] for s in ref_spans)
            ref_h = max(4.0, ref_y1 - ref_y0)
            ref_cy = (ref_y0 + ref_y1) * 0.5

            for s in non_empty:
                if s in ref_spans:
                    continue
                is_flag_sup = bool(s["flags"] & 1)
                if s["raw_fs"] <= base_raw_fs * 0.78 or (is_flag_sup and s["raw_fs"] <= base_raw_fs * 0.92):
                    sy0, sy1 = s["bbox"][1], s["bbox"][3]
                    scy = (sy0 + sy1) * 0.5
                    if (ref_cy - scy) >= ref_h * 0.10 or (ref_y1 - sy1) >= ref_h * 0.18:
                        s["superscript"] = True
                        s["base_size_pt"] = max(5.0, base_raw_fs * coord_scale)
                    elif (scy - ref_cy) >= ref_h * 0.10 or (sy1 - ref_y1) >= ref_h * 0.08:
                        s["subscript"] = True
                        s["base_size_pt"] = max(5.0, base_raw_fs * coord_scale)
                    elif is_flag_sup:
                        s["superscript"] = True
                        s["base_size_pt"] = max(5.0, base_raw_fs * coord_scale)

    # Split horizontal wide gaps (> 2.0 * font_size) into independent segments
    seg_groups: list[list[dict[str, Any]]] = [[raw_items[0]]]
    for cur in raw_items[1:]:
        prev = seg_groups[-1][-1]
        gap = cur["bbox"][0] - prev["bbox"][2]
        ref_fs = max(prev["raw_fs"], cur["raw_fs"])
        if gap > 2.0 * ref_fs:
            seg_groups.append([cur])
        else:
            # Prevent Latin/numeric kerning glue without introducing CJK fake spaces
            prev_txt = prev["text"]
            cur_txt = cur["text"]
            if (
                prev_txt
                and cur_txt
                and not prev_txt[-1].isspace()
                and not cur_txt[0].isspace()
                and not (
                    prev["superscript"]
                    or prev["subscript"]
                    or cur["superscript"]
                    or cur["subscript"]
                )
            ):
                if not is_cjk_char(prev_txt[-1]) and not is_cjk_char(cur_txt[0]):
                    if gap > 0.24 * ref_fs:
                        cur = dict(cur)
                        cur["text"] = " " + cur_txt
            seg_groups[-1].append(cur)

    segments_out: list[dict[str, Any]] = []
    for grp in seg_groups:
        if not any(s["text"].strip() for s in grp):
            continue
        gx0 = min(s["bbox"][0] for s in grp)
        gy0 = min(s["bbox"][1] for s in grp)
        gx1 = max(s["bbox"][2] for s in grp)
        gy1 = max(s["bbox"][3] for s in grp)
        max_s_fs = max(s["raw_fs"] for s in grp)
        segments_out.append(
            {
                "bbox": (gx0, gy0, gx1, gy1),
                "raw_fs": max_s_fs,
                "spans": grp,
            }
        )

    was_split = len(segments_out) > 1
    return segments_out, was_split


def _bbox_center_in_any(bbox: BBox, regions: list[BBox], pad: float = 2.0) -> bool:
    cx = (bbox[0] + bbox[2]) * 0.5
    cy = (bbox[1] + bbox[3]) * 0.5
    for rx0, ry0, rx1, ry1 in regions:
        if rx0 - pad <= cx <= rx1 + pad and ry0 - pad <= cy <= ry1 + pad:
            return True
    return False


def _bbox_mostly_covered(inner: BBox, outer: BBox, threshold: float = 0.85) -> bool:
    ix0 = max(inner[0], outer[0])
    iy0 = max(inner[1], outer[1])
    ix1 = min(inner[2], outer[2])
    iy1 = min(inner[3], outer[3])
    if ix1 <= ix0 or iy1 <= iy0:
        return False
    inter = (ix1 - ix0) * (iy1 - iy0)
    area = max(1e-3, (inner[2] - inner[0]) * (inner[3] - inner[1]))
    return (inter / area) >= threshold


def _sort_blocks_reading_order(
    blocks: list[dict[str, Any]],
    page_w_pt: float,
) -> list[dict[str, Any]]:
    """Sort positioned text blocks in natural reading order (supporting 2-column pages)."""
    if len(blocks) <= 2:
        return sorted(blocks, key=lambda b: (round(b["bbox"][1] / 3.0), round(b["bbox"][0], 1)))

    mid_x = page_w_pt * 0.5
    full_span: list[dict[str, Any]] = []
    left_col: list[dict[str, Any]] = []
    right_col: list[dict[str, Any]] = []

    for b in blocks:
        x0, _, x1, _ = b["bbox"]
        w = x1 - x0
        if w > page_w_pt * 0.58 or (x0 < mid_x - 24.0 and x1 > mid_x + 24.0):
            full_span.append(b)
        elif (x0 + x1) * 0.5 <= mid_x:
            left_col.append(b)
        else:
            right_col.append(b)

    # Detect genuine two-column band (at least 2 blocks in both left & right with vertical overlap,
    # excluding side-by-side single-line key/value rows that share identical row baselines)
    if len(left_col) >= 2 and len(right_col) >= 2:
        left_y0 = min(b["bbox"][1] for b in left_col)
        left_y1 = max(b["bbox"][3] for b in left_col)
        right_y0 = min(b["bbox"][1] for b in right_col)
        right_y1 = max(b["bbox"][3] for b in right_col)
        overlap = min(left_y1, right_y1) - max(left_y0, right_y0)
        has_multi_line_prose = any(len(b.get("lines", ())) >= 2 for b in (left_col + right_col)) or (
            len(left_col) + len(right_col) >= 6
        )
        if overlap > 40.0 and has_multi_line_prose:
            col_top = min(left_y0, right_y0)
            col_bot = max(left_y1, right_y1)
            top_full = sorted(
                [b for b in full_span if b["bbox"][3] <= col_top + 12.0],
                key=lambda b: (round(b["bbox"][1] / 3.0), b["bbox"][0]),
            )
            bot_full = sorted(
                [b for b in full_span if b["bbox"][1] >= col_bot - 12.0],
                key=lambda b: (round(b["bbox"][1] / 3.0), b["bbox"][0]),
            )
            mid_full = [b for b in full_span if b not in top_full and b not in bot_full]
            left_sorted = sorted(left_col, key=lambda b: (b["bbox"][1], b["bbox"][0]))
            right_sorted = sorted(right_col, key=lambda b: (b["bbox"][1], b["bbox"][0]))
            mid_sorted = sorted(mid_full, key=lambda b: (b["bbox"][1], b["bbox"][0]))
            return top_full + left_sorted + right_sorted + mid_sorted + bot_full

    return sorted(blocks, key=lambda b: (round(b["bbox"][1] / 3.0), round(b["bbox"][0], 1)))


def _compute_neighbor_max_width(
    bx0: float,
    by0: float,
    bx1: float,
    by1: float,
    obstacle_bboxes: list[BBox],
    page_w_pt: float,
) -> float:
    """Compute maximum safe width for a textbox before colliding with any right-hand neighbor."""
    right_limit = page_w_pt - 4.0
    for ox0, oy0, ox1, oy1 in obstacle_bboxes:
        if ox0 <= bx1 - 2.0:
            continue
        if min(by1, oy1) - max(by0, oy0) > 2.0:
            right_limit = min(right_limit, ox0 - 2.0)
    return max(bx1 - bx0 + 2.0, right_limit - bx0)


def _invoke_ocr_backend(
    ocr: OCRBackend,
    image: Image.Image,
    lang_hint: str,
) -> OCRPageResult:
    """Call ``ocr.recognize`` (canonical frozen contract) or ``ocr.recognize_page`` if mocked."""
    fn = getattr(ocr, "recognize", None)
    if callable(fn):
        return fn(image, lang_hint=lang_hint)
    fn_alt = getattr(ocr, "recognize_page", None)
    if callable(fn_alt):
        return fn_alt(image, lang_hint=lang_hint)
    return OCRPageResult(lines=[], image_width=image.width, image_height=image.height)


def _should_use_ocr(
    pa: PageAnalysis | None,
    options: ConvertOptions,
) -> tuple[bool, bool]:
    """Return ``(use_ocr, is_hybrid_invisible_reuse)`` for a page."""
    if pa is not None and pa.page_type == PageType.BLANK:
        return False, False
    if options.ocr_mode == OCRMode.FORCE:
        return True, False
    if options.ocr_mode == OCRMode.OFF:
        return False, False
    if pa is None:
        return False, False
    if pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT):
        return True, False
    if pa.page_type == PageType.HYBRID_OCR:
        if pa.garbled_ratio > 0.03 or pa.visible_chars < 15:
            return True, False
        return False, True
    return False, False


def _is_blank_scan_image(img_rgb: Any) -> bool:
    """Fast <2ms check for effectively blank scanned page images."""
    if img_rgb is None:
        return False
    try:
        from inkflow_pdf.engine.ocr.image_enhance import is_effectively_blank_image

        return bool(is_effectively_blank_image(img_rgb))
    except Exception:
        return False


def _enhance_scan_image(img_rgb: Any) -> Any:
    """Apply thin-stroke scan enhancement only when required by the OCR backend."""
    if img_rgb is None:
        return img_rgb
    try:
        from inkflow_pdf.engine.ocr.image_enhance import enhance_scan_for_ocr

        return enhance_scan_for_ocr(img_rgb)
    except Exception:
        return img_rgb


def _render_page_rgb(page: pymupdf.Page, dpi: int, max_px: int = 3600) -> Image.Image:
    safe_dpi = max(120, min(320, int(dpi or 300)))
    cap_px = max(1000, min(4096, int(max_px or 3600)))
    rect = page.rect
    max_side_pt = max(rect.width, rect.height, 1.0)
    est_px = max_side_pt * (safe_dpi / 72.0)
    if est_px > float(cap_px):
        safe_dpi = max(72, int(round(float(cap_px) * 72.0 / max_side_pt)))
    pix = page.get_pixmap(dpi=safe_dpi, alpha=False, colorspace=pymupdf.csRGB)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def _embed_page_image_fallback(
    doc: DocxDocument,
    anchor_p: etree._Element,
    page: pymupdf.Page,
    *,
    dpi: int,
    eff_w_pt: float,
    eff_h_pt: float,
    docpr_counter: _DocPrCounter,
    page_idx: int,
    pre_rendered: Image.Image | None = None,
) -> bool:
    img = pre_rendered if pre_rendered is not None else _render_page_rgb(page, dpi=dpi)
    encoded = _encode_smart_image(
        img,
        disp_w_pt=eff_w_pt,
        disp_h_pt=eff_h_pt,
        force_jpeg=True,
    )
    if pre_rendered is None:
        img.close()
    if encoded is None:
        return False
    img_bytes, _, _ = encoded
    return _attach_anchored_image(
        doc,
        anchor_p,
        img_bytes,
        x_pt=0.0,
        y_pt=0.0,
        w_pt=eff_w_pt,
        h_pt=eff_h_pt,
        docpr_counter=docpr_counter,
        behind_doc=True,
        z_order=251657216,
        name=f"PageFallback_{page_idx + 1}",
    )


class _ExactBlankScanSignal(Exception):
    """Sentinel raised inside scheduler prepare when a scanned page is effectively blank."""


def _bbox_outside_zone(bbox: BBox, zone: BBox | None, page_area: float) -> bool:
    if zone is None:
        return False
    ix0 = max(bbox[0], zone[0])
    iy0 = max(bbox[1], zone[1])
    ix1 = min(bbox[2], zone[2])
    iy1 = min(bbox[3], zone[3])
    inter = max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)
    if inter <= 0.0:
        return True
    area = max(1.0, (bbox[2] - bbox[0]) * (bbox[3] - bbox[1]))
    cx = (bbox[0] + bbox[2]) * 0.5
    cy = (bbox[1] + bbox[3]) * 0.5
    in_center = zone[0] <= cx <= zone[2] and zone[1] <= cy <= zone[3]
    if area < page_area * 0.15 and not in_center and (inter / area) < 0.25:
        return True
    return False


def _ocr_result_to_exact_blocks(
    ocr_res: OCRPageResult | None,
    eff_w_pt: float,
    eff_h_pt: float,
    fallback_w_px: int,
    fallback_h_px: int,
    *,
    canonical_fn: Any,
    snap_fn: Any,
) -> list[dict[str, Any]]:
    """Build positioned textbox blocks from ``OCRPageResult`` using its own independent median size."""
    if ocr_res is None or ocr_res.is_empty:
        return []
    img_w = max(1, ocr_res.image_width or fallback_w_px)
    img_h = max(1, ocr_res.image_height or fallback_h_px)
    sx = eff_w_pt / float(img_w)
    sy = eff_h_pt / float(img_h)

    raw_items: list[tuple[BBox, str, float]] = []
    for line in ocr_res.lines:
        txt = clean_cjk_fake_spaces(_clean_xml_text(line.text.strip()))
        if not txt:
            continue
        lx0 = max(0.0, line.bbox[0] * sx)
        ly0 = max(0.0, line.bbox[1] * sy)
        lx1 = min(eff_w_pt, line.bbox[2] * sx)
        ly1 = min(eff_h_pt, line.bbox[3] * sy)
        h_pt = max(6.0, ly1 - ly0)
        est_fs = max(6.0, min(48.0, round(h_pt * 0.78, 1)))
        raw_items.append(((lx0, ly0, lx1, ly1), txt, est_fs))

    if not raw_items:
        return []
    med_fs = statistics.median(it[2] for it in raw_items)
    canon_fs = canonical_fn(med_fs)

    blocks: list[dict[str, Any]] = []
    for lbbox, txt, est_fs in raw_items:
        smoothed_fs = snap_fn(est_fs, med_fs, canon_fs)
        blocks.append(
            {
                "bbox": lbbox,
                "lines": [[{"text": txt, "size_pt": smoothed_fs}]],
            }
        )
    return blocks


def _native_band_to_exact_blocks(
    rec: ExtractedBandRecord,
    page_rect: pymupdf.Rect,
    coord_scale: float,
) -> list[dict[str, Any]]:
    """Convert native header/footer ``ExtractedBandRecord`` into positioned blocks with own median font size."""
    if not rec.items:
        return []
    med_fs = max(5.0, float(rec.font_size_pt or 9.0) * coord_scale)
    blocks: list[dict[str, Any]] = []
    for it in rec.items:
        bb = it.get("bbox")
        txt = str(it.get("text") or "").strip()
        if not bb or not txt:
            continue
        blocks.append(
            {
                "bbox": (
                    (float(bb[0]) - float(page_rect.x0)) * coord_scale,
                    (float(bb[1]) - float(page_rect.y0)) * coord_scale,
                    (float(bb[2]) - float(page_rect.x0)) * coord_scale,
                    (float(bb[3]) - float(page_rect.y0)) * coord_scale,
                ),
                "lines": [
                    [
                        {
                            "text": txt,
                            "font": str(it.get("font") or ""),
                            "size_pt": med_fs,
                            "bold": bool(it.get("bold", False)),
                            "italic": bool(it.get("italic", False)),
                            "color_hex": _rgb_int_to_hex(it.get("color")),
                        }
                    ]
                ],
            }
        )
    return blocks

def _is_band_stable_repeating(records: list[ExtractedBandRecord]) -> bool:
    """Return True if extracted header/footer records form a stable repeating pattern across >=2 pages."""
    non_empty = [r for r in records if (r.text or "").strip()]
    if len(non_empty) < 2:
        return False

    norm_counts: dict[str, int] = {}
    for rec in non_empty:
        pat = re.sub(r"\d+", "{N}", re.sub(r"\s+", " ", rec.text.strip()))
        norm_counts[pat] = norm_counts.get(pat, 0) + 1

    # Repeating identical/numbered pattern across >=2 pages OR odd/even pair covering all pages
    if any(cnt >= 2 for cnt in norm_counts.values()):
        top_two = sum(sorted(norm_counts.values(), reverse=True)[:2])
        if top_two >= max(2, int(len(non_empty) * 0.5)):
            return True

    # Two pages with differing odd/even chapter/book titles + incrementing numbers
    if len(non_empty) == 2 and all(re.search(r"\d+", r.text) for r in non_empty):
        return True

    return False


# ---------------------------------------------------------------------------
# Main Public Entry Point
# ---------------------------------------------------------------------------


def convert_exact(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr: OCRBackend | None = None,
    on_progress: Callable[..., Any] | None = None,
    cancel_event: threading.Event | None = None,
    *,
    ocr_backend: OCRBackend | None = None,
) -> tuple[DocxDocument, ConvertStats]:
    """Convert a ``PreprocessedDoc`` to a 1:1 visual-fidelity Word ``Document``."""
    t0 = time.perf_counter()
    doc = docx.Document()
    stats = ConvertStats()
    docpr_counter = _DocPrCounter(start=1)
    ocr_unavailable_warned = False
    eff_ocr: OCRBackend | None = ocr_backend if ocr_backend is not None else ocr
    owned_ocr: OCRBackend | None = None

    pdf_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    plumber_pool = _LazyExactPlumberPool(pre.pdf_bytes, recycle_every=12)
    fitz_lock = threading.Lock()
    sched_iter: Any = None
    sched_ctx: dict[int, dict[str, Any]] = {}
    try:
        total_pages = len(pdf_doc)
        stats.total_pages = total_pages
        if total_pages == 0:
            stats.elapsed_sec = round(time.perf_counter() - t0, 3)
            return doc, stats

        analyses_by_idx: dict[int, PageAnalysis] = {}
        for pos, pa in enumerate(pre.page_analyses or []):
            analyses_by_idx[pos] = pa

        ocr_pnos = [
            i
            for i in range(total_pages)
            if _should_use_ocr(analyses_by_idx.get(i), options)[0]
        ]
        if eff_ocr is None and ocr_pnos:
            eff_ocr = resolve_ocr_backend(options, cancel_event=cancel_event)
            if isinstance(eff_ocr, (OCRHubBackend, AutoFallbackOCRBackend)):
                owned_ocr = eff_ocr

        geom_list = pre.meta.page_geometries or []
        hf_spec = pre.meta.header_footer
        prev_section_sig: tuple[int, int, bool] | None = None

        zones_cfg = getattr(options, "zones", None)
        zones_enabled = bool(zones_cfg and zones_cfg.enabled)
        exact_hdr_entries: list[dict[str, Any]] = []
        exact_ftr_entries: list[dict[str, Any]] = []

        use_scheduler = (
            len(ocr_pnos) >= 2 and eff_ocr is not None and eff_ocr.is_available()
        )
        sched_pno_set: set[int] = set(ocr_pnos) if use_scheduler else set()
        if use_scheduler:
            assert eff_ocr is not None
            raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
            eff_ocr_dpi = (
                int(getattr(eff_ocr, "preferred_dpi", 300) or 300)
                if raw_opt_dpi == 300
                else raw_opt_dpi
            )
            max_px = int(getattr(eff_ocr, "max_image_dimension", 3600) or 3600)
            task_factories: list[Any] = []
            for o_pno in ocr_pnos:
                def _make_exact_factory(p_idx: int = o_pno) -> Any:
                    def _prep() -> ZonedOCRTaskSpec:
                        with fitz_lock:
                            pg = pdf_doc[p_idx]
                            rgb_im = _render_page_rgb(pg, dpi=eff_ocr_dpi, max_px=max_px)
                            pg_w = float(pg.rect.width)
                            pg_h = float(pg.rect.height)
                        if _is_blank_scan_image(rgb_im):
                            rgb_im.close()
                            raise _ExactBlankScanSignal()
                        work_im = rgb_im
                        try:
                            from inkflow_pdf.engine.ocr.layout_rebuilder import deskew_image

                            deskewed_arr, angle = deskew_image(rgb_im)
                            if abs(angle) >= 0.5 and hasattr(deskewed_arr, "shape"):
                                work_im = Image.fromarray(deskewed_arr)
                        except Exception:
                            pass
                        ocr_in = (
                            _enhance_scan_image(work_im)
                            if getattr(eff_ocr, "needs_stroke_enhancement", False)
                            else work_im
                        )
                        g_o = geom_list[p_idx] if p_idx < len(geom_list) else None
                        src_idx_o = int(getattr(g_o, "source_page_index", p_idx)) if g_o is not None else p_idx
                        is_land_o = bool(g_o.is_landscape) if g_o is not None else (pg_w > pg_h)
                        r_b, r_h, r_f = resolve_page_zones(zones_cfg, src_idx_o, is_landscape=is_land_o)
                        h_rule = detect_image_header_rule(work_im, r_h) if r_h is not None else False
                        sched_ctx[p_idx] = {
                            "rgb_img": rgb_im,
                            "work_img": work_im,
                            "ocr_input_img": ocr_in,
                            "r_body": r_b,
                            "r_hdr": r_h,
                            "r_ftr": r_f,
                            "has_rule": h_rule,
                        }
                        return ZonedOCRTaskSpec(
                            page_index=p_idx,
                            image=ocr_in,
                            lang_hint=options.ocr_lang,
                            body_rect=r_b,
                            header_rect=r_h,
                            footer_rect=r_f,
                            has_header_rule_hint=h_rule,
                        )
                    return _prep
                task_factories.append(_make_exact_factory())

            scheduler = OCRPagePrefetchScheduler(
                eff_ocr,
                task_factories,
                cancel_event=cancel_event,
            )
            sched_iter = iter(scheduler.iter_results())

        for page_idx in range(total_pages):
            if cancel_event is not None and cancel_event.is_set():
                stats.warnings.append("转换已取消")
                break

            with fitz_lock:
                page = pdf_doc[page_idx]
            pa = analyses_by_idx.get(page_idx)
            geom = geom_list[page_idx] if page_idx < len(geom_list) else None
            src_page_idx = int(getattr(geom, "source_page_index", page_idx)) if geom is not None else page_idx

            raw_w_pt = float(geom.width_pt) if geom is not None and geom.width_pt > 0 else float(page.rect.width)
            raw_h_pt = float(geom.height_pt) if geom is not None and geom.height_pt > 0 else float(page.rect.height)

            coord_scale = 1.0
            if raw_w_pt > WORD_MAX_PAGE_PT or raw_h_pt > WORD_MAX_PAGE_PT:
                coord_scale = min(
                    WORD_MAX_PAGE_PT / max(raw_w_pt, 1.0),
                    WORD_MAX_PAGE_PT / max(raw_h_pt, 1.0),
                )
            eff_w_pt = max(7.2, min(WORD_MAX_PAGE_PT, raw_w_pt * coord_scale))
            eff_h_pt = max(7.2, min(WORD_MAX_PAGE_PT, raw_h_pt * coord_scale))
            eff_w_twips = _clamp_twips(int(round(eff_w_pt * PT_TO_TWIPS)))
            eff_h_twips = _clamp_twips(int(round(eff_h_pt * PT_TO_TWIPS)))
            eff_land = eff_w_twips > eff_h_twips

            r_body, r_hdr, r_ftr = resolve_page_zones(
                zones_cfg, src_page_idx, is_landscape=eff_land
            )
            pt_body = zone_to_page_pt_bbox(r_body, page.rect)
            pt_hdr = zone_to_page_pt_bbox(r_hdr, page.rect)
            pt_ftr = zone_to_page_pt_bbox(r_ftr, page.rect)

            page_owns_section = False
            page_brk_p: etree._Element | None = None
            if page_idx == 0:
                prev_section_sig = _configure_section_geometry(
                    doc.sections[0], eff_w_pt, eff_h_pt, geom
                )
                page_owns_section = True
            else:
                assert prev_section_sig is not None
                dims_changed = (
                    abs(eff_w_twips - prev_section_sig[0]) > 20
                    or abs(eff_h_twips - prev_section_sig[1]) > 20
                    or eff_land != prev_section_sig[2]
                )
                if dims_changed:
                    new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                    prev_section_sig = _configure_section_geometry(
                        new_sec, eff_w_pt, eff_h_pt, geom
                    )
                    page_owns_section = True
                else:
                    page_brk_p = _add_page_break_paragraph(doc)

            anchor_p = _add_zero_height_anchor_paragraph(doc)
            z_base = 251658240

            try:
                # ---- Case 1: Blank page ----
                if pa is not None and pa.page_type == PageType.BLANK:
                    stats.blank_pages += 1
                    stats.converted_pages += 1
                    _emit_progress(
                        on_progress,
                        page_idx + 1,
                        total_pages,
                        "exact",
                        f"已处理第 {page_idx + 1}/{total_pages} 页（空白页）",
                    )
                    continue

                use_ocr, is_hybrid_reuse = _should_use_ocr(pa, options)

                # ---- Case 2: Scanned / Garbled / Force-OCR page ----
                if use_ocr or (
                    options.ocr_mode == OCRMode.OFF
                    and pa is not None
                    and pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT)
                ):
                    if use_ocr and eff_ocr is not None and eff_ocr.is_available():
                        try:
                            from inkflow_pdf.engine.ocr.layout_rebuilder import (
                                _canonical_body_font_size,
                                _snap_body_font_size,
                                deskew_image,
                            )
                        except Exception:
                            _canonical_body_font_size = lambda x: x  # noqa: E731
                            _snap_body_font_size = lambda r, m, c: r  # noqa: E731
                            deskew_image = None  # type: ignore[assignment]

                        rgb_img: Any = None
                        work_img: Any = None
                        ocr_input_img: Any = None
                        has_rule_hint = False
                        hdr_res: OCRPageResult | None = None
                        ftr_res: OCRPageResult | None = None
                        try:
                            if use_scheduler and page_idx in sched_pno_set and sched_iter is not None:
                                sched_out = next(sched_iter)
                                ctx = sched_ctx.pop(page_idx, {})
                                rgb_img = ctx.get("rgb_img")
                                work_img = ctx.get("work_img") or rgb_img
                                ocr_input_img = ctx.get("ocr_input_img") or work_img
                                has_rule_hint = bool(ctx.get("has_rule", False))
                                if isinstance(sched_out.error, _ExactBlankScanSignal):
                                    stats.blank_pages += 1
                                    stats.converted_pages += 1
                                    _emit_progress(
                                        on_progress,
                                        page_idx + 1,
                                        total_pages,
                                        "exact",
                                        f"已处理第 {page_idx + 1}/{total_pages} 页（空白扫描页）",
                                    )
                                    continue
                                if sched_out.error is not None:
                                    raise sched_out.error
                                ocr_res = sched_out.body_result
                                hdr_res = sched_out.header_result
                                ftr_res = sched_out.footer_result
                            else:
                                raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
                                eff_ocr_dpi = (
                                    int(getattr(eff_ocr, "preferred_dpi", 300) or 300)
                                    if raw_opt_dpi == 300
                                    else raw_opt_dpi
                                )
                                max_px = int(getattr(eff_ocr, "max_image_dimension", 3600) or 3600)
                                rgb_img = _render_page_rgb(page, dpi=eff_ocr_dpi, max_px=max_px)
                                if _is_blank_scan_image(rgb_img):
                                    stats.blank_pages += 1
                                    stats.converted_pages += 1
                                    _emit_progress(
                                        on_progress,
                                        page_idx + 1,
                                        total_pages,
                                        "exact",
                                        f"已处理第 {page_idx + 1}/{total_pages} 页（空白扫描页）",
                                    )
                                    continue
                                work_img = rgb_img
                                if deskew_image is not None:
                                    try:
                                        deskewed_arr, angle = deskew_image(rgb_img)
                                        if abs(angle) >= 0.5 and hasattr(deskewed_arr, "shape"):
                                            work_img = Image.fromarray(deskewed_arr)
                                    except Exception:
                                        pass
                                ocr_input_img = (
                                    _enhance_scan_image(work_img)
                                    if getattr(eff_ocr, "needs_stroke_enhancement", False)
                                    else work_img
                                )
                                has_rule_hint = (
                                    detect_image_header_rule(work_img, r_hdr)
                                    if r_hdr is not None
                                    else False
                                )
                                ocr_res, hdr_res, ftr_res = recognize_page_zones(
                                    eff_ocr,
                                    ocr_input_img,
                                    lang_hint=options.ocr_lang,
                                    body_rect=r_body,
                                    header_rect=r_hdr,
                                    footer_rect=r_ftr,
                                    has_header_rule_hint=has_rule_hint,
                                )
                            if cancel_event is not None and cancel_event.is_set():
                                stats.warnings.append("转换已取消")
                                break
                            # Collect non-empty header/footer zone OCR text
                            if r_hdr is not None and hdr_res is not None:
                                h_txt = " ".join(
                                    (b.text or "").strip() for b in hdr_res.blocks if (b.text or "").strip()
                                ).strip()
                                if h_txt:
                                    exact_hdr_entries.append({
                                        "page_idx": page_idx,
                                        "record": ExtractedBandRecord(
                                            page_index=page_idx,
                                            band_kind="header",
                                            text=h_txt,
                                            source_mode="ocr",
                                            has_top_or_bottom_rule=has_rule_hint,
                                            zone_rect=r_hdr,
                                        ),
                                        "blocks": list(hdr_res.blocks),
                                        "page_w": eff_w_pt,
                                        "page_h": eff_h_pt,
                                        "has_rule": has_rule_hint,
                                    })
                            if r_ftr is not None and ftr_res is not None:
                                f_txt = " ".join(
                                    (b.text or "").strip() for b in ftr_res.blocks if (b.text or "").strip()
                                ).strip()
                                if f_txt:
                                    exact_ftr_entries.append({
                                        "page_idx": page_idx,
                                        "record": ExtractedBandRecord(
                                            page_index=page_idx,
                                            band_kind="footer",
                                            text=f_txt,
                                            source_mode="ocr",
                                            zone_rect=r_ftr,
                                        ),
                                        "blocks": list(ftr_res.blocks),
                                        "page_w": eff_w_pt,
                                        "page_h": eff_h_pt,
                                        "has_rule": False,
                                    })

                            if ocr_res.blocks:
                                img_w, img_h = work_img.size
                                sx = eff_w_pt / max(img_w, 1)
                                sy = eff_h_pt / max(img_h, 1)

                                filtered_blocks = [
                                    b
                                    for b in ocr_res.blocks
                                    if not (
                                        hf_spec is not None
                                        and _is_hf_bbox(
                                            (
                                                b.bbox[0] * sx,
                                                b.bbox[1] * sy,
                                                b.bbox[2] * sx,
                                                b.bbox[3] * sy,
                                            ),
                                            hf_spec,
                                            raw_h_pt * coord_scale,
                                        )
                                    )
                                ]
                                sorted_blocks = _sort_reading_order_blocks(filtered_blocks)
                                if not sorted_blocks:
                                    sorted_blocks = filtered_blocks

                                # Pre-compute page median font size for body text normalization
                                _page_raw_fonts: list[float] = []
                                for _fb in sorted_blocks:
                                    _fl_cnt = max(1, len((_fb.text or "").splitlines()))
                                    _fb_h = (_fb.bbox[3] - _fb.bbox[1]) * sy
                                    _fs = _canonical_body_font_size(
                                        max(6.0, min(48.0, (_fb_h / _fl_cnt) * 0.72))
                                    )
                                    _page_raw_fonts.append(_fs)
                                _page_median_fs = (
                                    float(sorted(_page_raw_fonts)[len(_page_raw_fonts) // 2])
                                    if _page_raw_fonts
                                    else 10.5
                                )
                                if abs(_page_median_fs - 10.5) <= 1.2:
                                    _page_median_fs = 10.5

                                for b_idx, blk in enumerate(sorted_blocks):
                                    bx0 = blk.bbox[0] * sx
                                    by0 = blk.bbox[1] * sy
                                    bx1 = blk.bbox[2] * sx
                                    by1 = blk.bbox[3] * sy
                                    if blk.block_type in ("figure", "stamp") or not blk.text.strip():
                                        crop_box = (
                                            max(0, int(blk.bbox[0])),
                                            max(0, int(blk.bbox[1])),
                                            min(img_w, int(math.ceil(blk.bbox[2]))),
                                            min(img_h, int(math.ceil(blk.bbox[3]))),
                                        )
                                        if crop_box[2] > crop_box[0] + 2 and crop_box[3] > crop_box[1] + 2:
                                            crop_im = work_img.crop(crop_box)
                                            buf = io.BytesIO()
                                            crop_im.save(buf, format="PNG")
                                            crop_im.close()
                                            _add_floating_image_anchor(
                                                doc,
                                                anchor_p,
                                                buf.getvalue(),
                                                x_pt=bx0,
                                                y_pt=by0,
                                                w_pt=max(2.0, bx1 - bx0),
                                                h_pt=max(2.0, by1 - by0),
                                                docpr_id=docpr_counter.next(),
                                                relative_height=z_base + b_idx,
                                            )
                                            stats.total_images += 1
                                        continue

                                    txt = blk.text.strip()
                                    if not txt:
                                        continue
                                    line_cnt = max(1, len(txt.splitlines()))
                                    raw_fs = max(6.0, min(48.0, ((by1 - by0) / line_cnt) * 0.72))
                                    cand_fs = _canonical_body_font_size(raw_fs)
                                    # Heading vs body: snap body text to page median
                                    is_heading = (
                                        line_cnt <= 2
                                        and len(txt) <= 45
                                        and cand_fs >= _page_median_fs * 1.18
                                    )
                                    est_font_pt = (
                                        cand_fs
                                        if is_heading
                                        else _snap_body_font_size(
                                            raw_fs, _page_median_fs, len(txt)
                                        )
                                    )
                                    is_cjk = bool(_CJK_RE.search(txt))
                                    est_font_pt = max(6.5, min(36.0, est_font_pt))
                                    pad_w = max(6.0, est_font_pt * 1.2)
                                    pad_h = max(4.0, est_font_pt * 0.5)
                                    runs_data = [
                                        {
                                            "text": txt,
                                            "font_name": _pick_exact_font(None, is_cjk=is_cjk),
                                            "size_pt": est_font_pt,
                                            "bold": is_heading,
                                            "italic": False,
                                            "color_rgb": (0, 0, 0),
                                        }
                                    ]
                                    _add_floating_textbox(
                                        anchor_p,
                                        runs_data=runs_data,
                                        x_pt=bx0,
                                        y_pt=by0,
                                        w_pt=max(12.0, (bx1 - bx0) + pad_w),
                                        h_pt=max(10.0, (by1 - by0) + pad_h),
                                        docpr_id=docpr_counter.next(),
                                        relative_height=z_base + 500 + b_idx,
                                        align=blk.align,
                                        line_spacing_pt=max(est_font_pt * 1.2, (by1 - by0) / line_cnt) if line_cnt > 1 else None,
                                    )

                                stats.ocr_pages += 1
                                stats.converted_pages += 1
                                _emit_progress(
                                    on_progress,
                                    page_idx + 1,
                                    total_pages,
                                    "exact",
                                    f"已处理第 {page_idx + 1}/{total_pages} 页（OCR 还原）",
                                )
                                continue
                            else:
                                # Fallback: OCR yielded 0 blocks -> embed full page image
                                buf = io.BytesIO()
                                work_img.save(buf, format="PNG")
                                _add_floating_image_anchor(
                                    doc,
                                    anchor_p,
                                    buf.getvalue(),
                                    x_pt=0.0,
                                    y_pt=0.0,
                                    w_pt=eff_w_pt,
                                    h_pt=eff_h_pt,
                                    docpr_id=docpr_counter.next(),
                                    relative_height=z_base,
                                )
                                stats.total_images += 1
                                stats.ocr_pages += 1
                                stats.converted_pages += 1
                                _emit_progress(
                                    on_progress,
                                    page_idx + 1,
                                    total_pages,
                                    "exact",
                                    f"已处理第 {page_idx + 1}/{total_pages} 页（整页图像兜底）",
                                )
                                continue
                        finally:
                            for _im in (ocr_input_img, work_img, rgb_img):
                                if _im is not None:
                                    try:
                                        _im.close()
                                    except Exception:
                                        pass
                    else:
                        # No OCR backend available or OCR OFF -> full-page high-DPI image
                        if use_ocr and not ocr_unavailable_warned:
                            ocr_unavailable_warned = True
                            stats.warnings.append(
                                "当前环境未检测到可用 OCR 引擎，扫描页已自动嵌入高清页面图像。"
                            )
                        dpi_fb = max(150, min(300, int(getattr(options, "dpi_ocr", 200) or 200)))
                        rgb_img = _render_page_rgb(page, dpi=dpi_fb, max_px=3000)
                        try:
                            buf = io.BytesIO()
                            rgb_img.save(buf, format="PNG")
                            _add_floating_image_anchor(
                                doc,
                                anchor_p,
                                buf.getvalue(),
                                x_pt=0.0,
                                y_pt=0.0,
                                w_pt=eff_w_pt,
                                h_pt=eff_h_pt,
                                docpr_id=docpr_counter.next(),
                                relative_height=z_base,
                            )
                            stats.total_images += 1
                            stats.converted_pages += 1
                            _emit_progress(
                                on_progress,
                                page_idx + 1,
                                total_pages,
                                "exact",
                                f"已处理第 {page_idx + 1}/{total_pages} 页（高保真图像页）",
                            )
                            continue
                        finally:
                            rgb_img.close()

                # ---- Case 3: Native Vector / Digital / Hybrid Page ----
                if zones_enabled:
                    p_txt_dict = page.get_text("dict")
                    if pt_hdr is not None:
                        h_txt = _extract_pt_bbox_text(p_txt_dict, pt_hdr)
                        if h_txt:
                            exact_hdr_entries.append({
                                "page_idx": page_idx,
                                "record": ExtractedBandRecord(
                                    page_index=page_idx,
                                    band_kind="header",
                                    text=h_txt,
                                    source_mode="native",
                                    zone_rect=r_hdr,
                                ),
                                "blocks": [],
                                "text": h_txt,
                                "page_w": eff_w_pt,
                                "page_h": eff_h_pt,
                                "has_rule": False,
                            })
                    if pt_ftr is not None:
                        f_txt = _extract_pt_bbox_text(p_txt_dict, pt_ftr)
                        if f_txt:
                            exact_ftr_entries.append({
                                "page_idx": page_idx,
                                "record": ExtractedBandRecord(
                                    page_index=page_idx,
                                    band_kind="footer",
                                    text=f_txt,
                                    source_mode="native",
                                    zone_rect=r_ftr,
                                ),
                                "blocks": [],
                                "text": f_txt,
                                "page_w": eff_w_pt,
                                "page_h": eff_h_pt,
                                "has_rule": False,
                            })

                raw_dict = page.get_text("rawdict")
                raw_blocks = raw_dict.get("blocks", []) if isinstance(raw_dict, dict) else []
                text_blocks = [b for b in raw_blocks if b.get("type") == 0]
                img_blocks = [b for b in raw_blocks if b.get("type") == 1]

                # Layer 1: Native images + vector graphics
                page_images: list[dict[str, Any]] = []
                try:
                    for info in page.get_image_info(xrefs=True):
                        bbox = info.get("bbox")
                        xref = info.get("xref")
                        if not bbox or len(bbox) < 4:
                            continue
                        x0, y0, x1, y1 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
                        if x1 - x0 < 2.0 or y1 - y0 < 2.0:
                            continue
                        if pt_body is not None and (
                            _pt_bbox_inside(bbox, pt_hdr) or _pt_bbox_inside(bbox, pt_ftr)
                        ):
                            continue
                        img_bytes: bytes | None = None
                        if xref and xref > 0:
                            try:
                                extracted = pdf_doc.extract_image(xref)
                                if extracted and extracted.get("image"):
                                    raw_b = extracted["image"]
                                    ext = str(extracted.get("ext", "")).lower()
                                    if ext in ("png", "jpeg", "jpg"):
                                        img_bytes = raw_b
                                    else:
                                        with Image.open(io.BytesIO(raw_b)) as _im:
                                            _buf = io.BytesIO()
                                            _im.convert("RGBA").save(_buf, format="PNG")
                                            img_bytes = _buf.getvalue()
                            except Exception:
                                img_bytes = None
                        if img_bytes is None:
                            clip_rect = pymupdf.Rect(x0, y0, x1, y1) & page.rect
                            if clip_rect.width >= 2 and clip_rect.height >= 2:
                                pix = page.get_pixmap(dpi=200, clip=clip_rect, alpha=False)
                                img_bytes = pix.tobytes("png")
                        if img_bytes:
                            page_images.append({
                                "bbox": (x0, y0, x1, y1),
                                "bytes": img_bytes,
                            })
                except Exception:
                    pass

                # Also fallback to type-1 image blocks if get_image_info missed any
                if not page_images and img_blocks:
                    for ib in img_blocks:
                        bbox = ib.get("bbox")
                        raw_b = ib.get("image")
                        if not bbox or not raw_b:
                            continue
                        if pt_body is not None and (
                            _pt_bbox_inside(bbox, pt_hdr) or _pt_bbox_inside(bbox, pt_ftr)
                        ):
                            continue
                        try:
                            with Image.open(io.BytesIO(raw_b)) as _im:
                                _buf = io.BytesIO()
                                _im.convert("RGBA").save(_buf, format="PNG")
                                page_images.append({
                                    "bbox": (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])),
                                    "bytes": _buf.getvalue(),
                                })
                        except Exception:
                            pass

                # Detect tables via pdfplumber (skip when disabled or on oversized pages)
                plumber_tables: list[dict[str, Any]] = []
                if options.table_mode != TableMode.OFF:
                    try:
                        p_page = plumber_pool.get_page(page_idx)
                        if p_page is not None:
                            for t_obj in p_page.find_tables() or []:
                                t_bbox = getattr(t_obj, "bbox", None)
                                rows = t_obj.extract()
                                if not t_bbox or not rows:
                                    continue
                                if pt_body is not None and (
                                    _pt_bbox_inside(t_bbox, pt_hdr) or _pt_bbox_inside(t_bbox, pt_ftr)
                                ):
                                    continue
                                if sum(1 for r in rows if any((c or "").strip() for c in r)) < 1:
                                    continue
                                plumber_tables.append({
                                    "bbox": (
                                        float(t_bbox[0]),
                                        float(t_bbox[1]),
                                        float(t_bbox[2]),
                                        float(t_bbox[3]),
                                    ),
                                    "rows": rows,
                                })
                    except Exception:
                        pass

                # Vector drawings -> group non-table drawings into tight PNG overlays,
                # plus standalone horizontal rules as thin vector strokes.
                drawings: list[Any] = []
                try:
                    drawings = page.get_drawings() or []
                except Exception:
                    drawings = []

                table_bboxes = [t["bbox"] for t in plumber_tables]
                # Filter out drawings inside table bboxes, header/footer band, or zone header/footer
                non_table_rects: list[tuple[float, float, float, float]] = []
                standalone_rules: list[tuple[float, float, float, float, tuple[int, int, int]]] = []
                for dr in drawings:
                    d_rect = dr.get("rect")
                    if not d_rect:
                        continue
                    db = (float(d_rect.x0), float(d_rect.y0), float(d_rect.x1), float(d_rect.y1))
                    dw = db[2] - db[0]
                    dh = db[3] - db[1]
                    if dw < 0.5 and dh < 0.5:
                        continue
                    # Skip full-page white background fill
                    fill_col = dr.get("fill")
                    if (
                        dw >= raw_w_pt * 0.95
                        and dh >= raw_h_pt * 0.95
                        and fill_col is not None
                        and all(c >= 0.98 for c in fill_col[:3])
                    ):
                        continue
                    if hf_spec is not None and _is_hf_bbox(db, hf_spec, raw_h_pt):
                        continue
                    if pt_body is not None and (
                        _pt_bbox_inside(db, pt_hdr) or _pt_bbox_inside(db, pt_ftr)
                    ):
                        continue
                    if any(_bbox_overlaps(db, tb, margin=2.0) for tb in table_bboxes):
                        continue
                    # Detect thin horizontal rule
                    if dw >= 12.0 and dh <= 2.5 and dr.get("stroke_opacity", 1.0) > 0:
                        col_rgb = _color_tuple_from_float(dr.get("color") or dr.get("fill"))
                        standalone_rules.append((db[0], db[1], db[2], db[3], col_rgb))
                    else:
                        non_table_rects.append(db)

                # Merge nearby vector drawing rects into clusters, skipping regions
                # heavily covered by text (e.g., underline or subtle shading)
                vec_clusters = _cluster_vector_rects(non_table_rects, gap=8.0)

                z_cursor = z_base
                for im_info in page_images:
                    ix0, iy0, ix1, iy1 = im_info["bbox"]
                    _add_floating_image_anchor(
                        doc,
                        anchor_p,
                        im_info["bytes"],
                        x_pt=ix0 * coord_scale,
                        y_pt=iy0 * coord_scale,
                        w_pt=max(1.0, (ix1 - ix0) * coord_scale),
                        h_pt=max(1.0, (iy1 - iy0) * coord_scale),
                        docpr_id=docpr_counter.next(),
                        relative_height=z_cursor,
                    )
                    z_cursor += 1
                    stats.total_images += 1

                for vx0, vy0, vx1, vy1 in vec_clusters:
                    vw = vx1 - vx0
                    vh = vy1 - vy0
                    if vw < 4.0 or vh < 4.0:
                        continue
                    # Skip clusters that completely cover an already-extracted raster image
                    if any(_bbox_overlaps((vx0, vy0, vx1, vy1), im["bbox"], margin=1.0) for im in page_images):
                        continue
                    # Render only vector shapes (without text) if large, or clean clip if isolated
                    clip_r = pymupdf.Rect(vx0, vy0, vx1, vy1) & page.rect
                    if clip_r.width < 4.0 or clip_r.height < 4.0:
                        continue
                    # Check if any text block sits inside this vector cluster (e.g. flowchart box or callout)
                    has_text_inside = any(
                        _bbox_overlaps((vx0, vy0, vx1, vy1), tb.get("bbox", (0, 0, 0, 0)), margin=0.0)
                        for tb in text_blocks
                    )
                    if has_text_inside and vw > raw_w_pt * 0.5 and vh > raw_h_pt * 0.5:
                        # Huge frame/border around body text -> don't rasterize text into image
                        continue
                    pix = page.get_pixmap(dpi=200, clip=clip_r, alpha=False)
                    _add_floating_image_anchor(
                        doc,
                        anchor_p,
                        pix.tobytes("png"),
                        x_pt=clip_r.x0 * coord_scale,
                        y_pt=clip_r.y0 * coord_scale,
                        w_pt=max(2.0, clip_r.width * coord_scale),
                        h_pt=max(2.0, clip_r.height * coord_scale),
                        docpr_id=docpr_counter.next(),
                        relative_height=z_cursor,
                    )
                    z_cursor += 1
                    stats.total_images += 1

                # Render standalone horizontal rules as thin bordered textboxes
                for rx0, ry0, rx1, ry1, rcol in standalone_rules:
                    _add_floating_rule(
                        anchor_p,
                        x_pt=rx0 * coord_scale,
                        y_pt=ry0 * coord_scale,
                        w_pt=max(2.0, (rx1 - rx0) * coord_scale),
                        thickness_pt=max(0.5, (ry1 - ry0) * coord_scale),
                        color_rgb=rcol,
                        docpr_id=docpr_counter.next(),
                        relative_height=z_cursor,
                    )
                    z_cursor += 1

                # Layer 2: Floating Tables
                for tb_info in plumber_tables:
                    tx0, ty0, tx1, ty1 = tb_info["bbox"]
                    _add_floating_table_textbox(
                        anchor_p,
                        rows=tb_info["rows"],
                        x_pt=tx0 * coord_scale,
                        y_pt=ty0 * coord_scale,
                        w_pt=max(12.0, (tx1 - tx0) * coord_scale),
                        h_pt=max(12.0, (ty1 - ty0) * coord_scale),
                        docpr_id=docpr_counter.next(),
                        relative_height=z_cursor + 200,
                    )
                    z_cursor += 1
                    stats.total_tables += 1

                # Layer 3: Text lines / visual paragraphs in floating textboxes
                text_items = _build_exact_text_boxes(
                    text_blocks,
                    page_w_pt=raw_w_pt,
                    page_h_pt=raw_h_pt,
                    hf_spec=hf_spec,
                    table_bboxes=table_bboxes,
                    skip_bboxes=[b for b in (pt_hdr, pt_ftr) if b is not None],
                )
                for idx_tb, item in enumerate(text_items):
                    _add_floating_textbox(
                        anchor_p,
                        runs_data=item["runs"],
                        x_pt=item["x"] * coord_scale,
                        y_pt=item["y"] * coord_scale,
                        w_pt=max(8.0, item["w"] * coord_scale),
                        h_pt=max(8.0, item["h"] * coord_scale),
                        docpr_id=docpr_counter.next(),
                        relative_height=z_base + 1000 + idx_tb,
                        align=item.get("align", "left"),
                        line_spacing_pt=item.get("line_spacing_pt", 0.0) * coord_scale
                        if item.get("line_spacing_pt")
                        else None,
                    )

                # Hybrid page: if page also had inline scanned images needing OCR
                if is_hybrid_reuse and eff_ocr is not None and eff_ocr.is_available():
                    stats.ocr_pages += 1
                stats.converted_pages += 1
                _emit_progress(
                    on_progress,
                    page_idx + 1,
                    total_pages,
                    "exact",
                    f"已处理第 {page_idx + 1}/{total_pages} 页",
                )
            except Exception as exc:
                stats.warnings.append(f"第 {page_idx + 1} 页精确还原失败，已降级为整页图像: {exc}")
                try:
                    rgb_fb = _render_page_rgb(page, dpi=180, max_px=2800)
                    try:
                        buf_fb = io.BytesIO()
                        rgb_fb.save(buf_fb, format="PNG")
                        _add_floating_image_anchor(
                            doc,
                            anchor_p,
                            buf_fb.getvalue(),
                            x_pt=0.0,
                            y_pt=0.0,
                            w_pt=eff_w_pt,
                            h_pt=eff_h_pt,
                            docpr_id=docpr_counter.next(),
                            relative_height=z_base,
                        )
                        stats.total_images += 1
                        stats.converted_pages += 1
                    finally:
                        rgb_fb.close()
                except Exception as exc2:
                    stats.warnings.append(f"第 {page_idx + 1} 页整页图像降级也失败: {exc2}")

        # Apply native Word Header/Footer
        if zones_enabled:
            hdr_stable = _is_band_stable_repeating([e["record"] for e in exact_hdr_entries])
            ftr_stable = _is_band_stable_repeating([e["record"] for e in exact_ftr_entries])
            if hdr_stable and exact_hdr_entries:
                first_h = exact_hdr_entries[0]
                if first_h.get("blocks"):
                    _write_exact_zone_hf_blocks(
                        doc.sections[0].header,
                        first_h["blocks"],
                        page_w_pt=first_h["page_w"],
                        page_h_pt=first_h["page_h"],
                        has_rule=bool(first_h.get("has_rule", False)),
                        is_header=True,
                    )
                elif first_h.get("text"):
                    p = doc.sections[0].header.paragraphs[0] if doc.sections[0].header.paragraphs else doc.sections[0].header.add_paragraph()
                    p.text = first_h["text"]
            elif exact_hdr_entries:
                # Non-repeating header zone content -> render as body floating textboxes
                pass

            if ftr_stable and exact_ftr_entries:
                first_f = exact_ftr_entries[0]
                if first_f.get("blocks"):
                    _write_exact_zone_hf_blocks(
                        doc.sections[0].footer,
                        first_f["blocks"],
                        page_w_pt=first_f["page_w"],
                        page_h_pt=first_f["page_h"],
                        has_rule=False,
                        is_header=False,
                    )
                elif first_f.get("text"):
                    p = doc.sections[0].footer.paragraphs[0] if doc.sections[0].footer.paragraphs else doc.sections[0].footer.add_paragraph()
                    p.text = first_f["text"]
        elif hf_spec is not None:
            _apply_exact_header_footer(doc, hf_spec)
    finally:
        for _c_map in sched_ctx.values():
            for _im in (_c_map.get("ocr_input_img"), _c_map.get("work_img"), _c_map.get("rgb_img")):
                if _im is not None:
                    try:
                        _im.close()
                    except Exception:
                        pass
        sched_ctx.clear()
        if owned_ocr is not None:
            try:
                owned_ocr.close()
            except Exception:
                pass
        plumber_pool.close()
        pdf_doc.close()

    stats.elapsed_sec = round(time.perf_counter() - t0, 3)
    return doc, stats


# ---------------------------------------------------------------------------
# Internal Helpers: Section, Anchor, Coordinates
# ---------------------------------------------------------------------------


def _clamp_twips(val: int) -> int:
    return max(WORD_MIN_TWIPS, min(WORD_MAX_TWIPS, val))


def _configure_section_geometry(
    section: Any,
    width_pt: float,
    height_pt: float,
    geom: Any | None,
) -> tuple[int, int, bool]:
    w_twips = _clamp_twips(int(round(width_pt * PT_TO_TWIPS)))
    h_twips = _clamp_twips(int(round(height_pt * PT_TO_TWIPS)))
    is_land = w_twips > h_twips

    section.orientation = WD_ORIENT.LANDSCAPE if is_land else WD_ORIENT.PORTRAIT
    section.page_width = Twips(w_twips)
    section.page_height = Twips(h_twips)
    # Zero margins for exact 0,0 origin coordinates
    section.top_margin = Twips(0)
    section.bottom_margin = Twips(0)
    section.left_margin = Twips(0)
    section.right_margin = Twips(0)
    section.header_distance = Twips(int(round(14 * PT_TO_TWIPS)))
    section.footer_distance = Twips(int(round(14 * PT_TO_TWIPS)))
    return (w_twips, h_twips, is_land)


def _add_page_break_paragraph(doc: DocxDocument) -> etree._Element:
    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:before"), "0")
    spacing.set(qn("w:after"), "0")
    spacing.set(qn("w:line"), "20")
    spacing.set(qn("w:lineRule"), "exact")
    pPr.append(spacing)
    run = p.add_run()
    br = OxmlElement("w:br")
    br.set(qn("w:type"), "page")
    run._r.append(br)
    return p._p


def _add_zero_height_anchor_paragraph(doc: DocxDocument) -> etree._Element:
    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    spacing = OxmlElement("w:spacing")
    spacing.set(qn("w:before"), "0")
    spacing.set(qn("w:after"), "0")
    spacing.set(qn("w:line"), "20")
    spacing.set(qn("w:lineRule"), "exact")
    pPr.append(spacing)
    rPr = OxmlElement("w:rPr")
    sz = OxmlElement("w:sz")
    sz.set(qn("w:val"), "2")
    rPr.append(sz)
    pPr.append(rPr)
    return p._p


def _is_hf_bbox(bbox: tuple[float, float, float, float], hf_spec: Any, page_h_pt: float) -> bool:
    if hf_spec is None or page_h_pt <= 0:
        return False
    y0, y1 = bbox[1], bbox[3]
    yc = (y0 + y1) * 0.5
    if getattr(hf_spec, "has_header", False):
        h_zone = float(getattr(hf_spec, "header_height_pt", 0.0) or 0.0)
        if h_zone > 0 and yc <= h_zone:
            return True
    if getattr(hf_spec, "has_footer", False):
        f_zone = float(getattr(hf_spec, "footer_height_pt", 0.0) or 0.0)
        if f_zone > 0 and yc >= page_h_pt - f_zone:
            return True
    return False


def _bbox_overlaps(
    a: tuple[float, float, float, float],
    b: tuple[float, float, float, float],
    margin: float = 0.0,
) -> bool:
    return not (
        a[2] + margin <= b[0]
        or b[2] + margin <= a[0]
        or a[3] + margin <= b[1]
        or b[3] + margin <= a[1]
    )


def _cluster_vector_rects(
    rects: list[tuple[float, float, float, float]],
    gap: float = 8.0,
) -> list[tuple[float, float, float, float]]:
    if not rects:
        return []
    clusters = list(rects)
    changed = True
    while changed:
        changed = False
        out: list[tuple[float, float, float, float]] = []
        used = [False] * len(clusters)
        for i in range(len(clusters)):
            if used[i]:
                continue
            cur = clusters[i]
            used[i] = True
            for j in range(i + 1, len(clusters)):
                if used[j]:
                    continue
                if _bbox_overlaps(cur, clusters[j], margin=gap):
                    cur = (
                        min(cur[0], clusters[j][0]),
                        min(cur[1], clusters[j][1]),
                        max(cur[2], clusters[j][2]),
                        max(cur[3], clusters[j][3]),
                    )
                    used[j] = True
                    changed = True
            out.append(cur)
        clusters = out
    return clusters


def _color_tuple_from_float(col: Any) -> tuple[int, int, int]:
    if not col or not isinstance(col, (tuple, list)):
        return (0, 0, 0)
    if len(col) >= 3:
        return (
            max(0, min(255, int(round(float(col[0]) * 255)))),
            max(0, min(255, int(round(float(col[1]) * 255)))),
            max(0, min(255, int(round(float(col[2]) * 255)))),
        )
    if len(col) == 1:
        g = max(0, min(255, int(round(float(col[0]) * 255))))
        return (g, g, g)
    return (0, 0, 0)


def _color_tuple_from_int(col_int: int | None) -> tuple[int, int, int]:
    if col_int is None:
        return (0, 0, 0)
    r = (col_int >> 16) & 0xFF
    g = (col_int >> 8) & 0xFF
    b = col_int & 0xFF
    return (r, g, b)


# ---------------------------------------------------------------------------
# Internal Helpers: Native Text Grouping & Fonts
# ---------------------------------------------------------------------------


def _pick_exact_font(pdf_font_name: str | None, is_cjk: bool = False) -> str:
    if pdf_font_name:
        low = pdf_font_name.lower()
        for key, mapped in _FONT_MAP.items():
            if key in low:
                return mapped
    return "宋体" if is_cjk else "Calibri"


def _extract_span_text(span: dict[str, Any]) -> str:
    if "text" in span and isinstance(span["text"], str):
        return span["text"]
    chars = span.get("chars")
    if isinstance(chars, list):
        return "".join(str(ch.get("c", "")) for ch in chars if isinstance(ch, dict))
    return ""


def _build_exact_text_boxes(
    text_blocks: list[dict[str, Any]],
    *,
    page_w_pt: float,
    page_h_pt: float,
    hf_spec: Any,
    table_bboxes: list[tuple[float, float, float, float]],
    skip_bboxes: list[tuple[float, float, float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Convert PyMuPDF rawdict text blocks into positioned floating textbox specs."""
    all_lines: list[dict[str, Any]] = []
    for blk in text_blocks:
        for ln in blk.get("lines", []):
            lb = ln.get("bbox")
            if not lb or len(lb) < 4:
                continue
            lb_t = (float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3]))
            if hf_spec is not None and _is_hf_bbox(lb_t, hf_spec, page_h_pt):
                continue
            if skip_bboxes and any(_pt_bbox_inside(lb_t, sb) for sb in skip_bboxes):
                continue
            if any(_bbox_overlaps(lb_t, tb, margin=-1.5) for tb in table_bboxes):
                continue

            spans_runs: list[dict[str, Any]] = []
            for sp in ln.get("spans", []):
                stxt = _extract_span_text(sp)
                if not stxt:
                    continue
                flags = int(sp.get("flags", 0) or 0)
                fname_raw = str(sp.get("font", "") or "")
                is_bold = bool(flags & 16) or ("bold" in fname_raw.lower()) or ("black" in fname_raw.lower())
                is_italic = bool(flags & 2) or ("italic" in fname_raw.lower()) or ("oblique" in fname_raw.lower())
                fsize = float(sp.get("size", 10.5) or 10.5)
                fsize = max(5.0, min(72.0, fsize))
                is_cjk = bool(_CJK_RE.search(stxt))
                spans_runs.append({
                    "text": stxt,
                    "font_name": _pick_exact_font(fname_raw, is_cjk=is_cjk),
                    "size_pt": fsize,
                    "bold": is_bold,
                    "italic": is_italic,
                    "color_rgb": _color_tuple_from_int(sp.get("color")),
                })
            full_line_txt = "".join(r["text"] for r in spans_runs)
            if not full_line_txt.strip():
                continue
            all_lines.append({
                "bbox": lb_t,
                "runs": spans_runs,
                "text": full_line_txt,
                "max_fs": max((r["size_pt"] for r in spans_runs), default=10.5),
            })

    if not all_lines:
        return []

    # Sort top-to-bottom, left-to-right
    all_lines.sort(key=lambda it: (round(it["bbox"][1], 1), round(it["bbox"][0], 1)))

    # Group vertically contiguous lines that share similar left margin and don't collide across columns
    boxes: list[dict[str, Any]] = []
    cur_group: list[dict[str, Any]] = []

    def _flush_group(grp: list[dict[str, Any]]) -> None:
        if not grp:
            return
        x0 = min(g["bbox"][0] for g in grp)
        y0 = min(g["bbox"][1] for g in grp)
        x1 = max(g["bbox"][2] for g in grp)
        y1 = max(g["bbox"][3] for g in grp)
        max_fs = max(g["max_fs"] for g in grp)
        # Alignment heuristic
        align = "left"
        if len(grp) == 1:
            cx = (x0 + x1) * 0.5
            if abs(cx - page_w_pt * 0.5) <= 20.0 and (x1 - x0) < page_w_pt * 0.65:
                align = "center"
            elif x0 > page_w_pt * 0.6 and x1 > page_w_pt * 0.8:
                align = "right"

        merged_runs: list[dict[str, Any]] = []
        for idx_g, g in enumerate(grp):
            if idx_g > 0:
                merged_runs.append({
                    "text": "\n",
                    "font_name": g["runs"][0]["font_name"],
                    "size_pt": g["runs"][0]["size_pt"],
                    "bold": False,
                    "italic": False,
                    "color_rgb": (0, 0, 0),
                })
            merged_runs.extend(g["runs"])

        avg_line_h = (y1 - y0) / max(1, len(grp))
        pad_w = max(8.0, max_fs * 1.4)
        pad_h = max(4.0, max_fs * 0.45)
        boxes.append({
            "x": x0,
            "y": y0,
            "w": (x1 - x0) + pad_w,
            "h": (y1 - y0) + pad_h,
            "runs": merged_runs,
            "align": align,
            "line_spacing_pt": avg_line_h if len(grp) > 1 else 0.0,
        })

    for ln in all_lines:
        if not cur_group:
            cur_group = [ln]
            continue
        prev = cur_group[-1]
        pb = prev["bbox"]
        cb = ln["bbox"]
        v_gap = cb[1] - pb[3]
        fs_ref = max(prev["max_fs"], ln["max_fs"], 8.0)
        same_left = abs(cb[0] - pb[0]) <= max(8.0, fs_ref * 1.2)
        same_font_tier = abs(ln["max_fs"] - prev["max_fs"]) <= 2.5
        if (
            -fs_ref * 0.3 <= v_gap <= fs_ref * 0.85
            and same_left
            and same_font_tier
        ):
            cur_group.append(ln)
        else:
            _flush_group(cur_group)
            cur_group = [ln]

    _flush_group(cur_group)
    return boxes


# ---------------------------------------------------------------------------
# Internal Helpers: OOXML DrawingML Builders (Floating Images, Textboxes, Tables)
# ---------------------------------------------------------------------------


def _add_floating_image_anchor(
    doc: DocxDocument,
    anchor_p: etree._Element,
    img_bytes: bytes,
    *,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_id: int,
    relative_height: int,
) -> None:
    """Embed a floating ``wp:anchor`` image at exact ``(x_pt, y_pt)`` relative to page."""
    part = doc.part
    _rId, image = part.get_or_add_image(io.BytesIO(img_bytes))
    # Map rId to paragraph's part relationship
    rId = part.relate_to(image, RT.IMAGE)

    cx = max(12700, int(round(w_pt * PT_TO_EMU)))
    cy = max(12700, int(round(h_pt * PT_TO_EMU)))
    pos_x = int(round(x_pt * PT_TO_EMU))
    pos_y = int(round(y_pt * PT_TO_EMU))

    r_el = OxmlElement("w:r")
    drawing = etree.SubElement(r_el, qn("w:drawing"))
    anchor = etree.SubElement(
        drawing,
        qn("wp:anchor"),
        {
            "distT": "0",
            "distB": "0",
            "distL": "0",
            "distR": "0",
            "simplePos": "0",
            "relativeHeight": str(relative_height),
            "behindDoc": "1",
            "locked": "0",
            "layoutInCell": "1",
            "allowOverlap": "1",
        },
    )
    sp = etree.SubElement(anchor, qn("wp:simplePos"), {"x": "0", "y": "0"})
    posH = etree.SubElement(anchor, qn("wp:positionH"), {"relativeFrom": "page"})
    poH = etree.SubElement(posH, qn("wp:posOffset"))
    poH.text = str(pos_x)
    posV = etree.SubElement(anchor, qn("wp:positionV"), {"relativeFrom": "page"})
    poV = etree.SubElement(posV, qn("wp:posOffset"))
    poV.text = str(pos_y)
    etree.SubElement(anchor, qn("wp:extent"), {"cx": str(cx), "cy": str(cy)})
    etree.SubElement(
        anchor,
        qn("wp:effectExtent"),
        {"l": "0", "t": "0", "r": "0", "b": "0"},
    )
    etree.SubElement(anchor, qn("wp:wrapNone"))
    etree.SubElement(
        anchor,
        qn("wp:docPr"),
        {"id": str(docpr_id), "name": f"Image_{docpr_id}"},
    )
    cNv = etree.SubElement(anchor, qn("wp:cNvGraphicFramePr"))
    etree.SubElement(cNv, f"{{{NS_A}}}graphicFrameLocks", {"noChangeAspect": "1"})

    graphic = etree.SubElement(anchor, f"{{{NS_A}}}graphic")
    gdata = etree.SubElement(
        graphic,
        f"{{{NS_A}}}graphicData",
        {"uri": "http://schemas.openxmlformats.org/drawingml/2006/picture"},
    )
    pic = etree.SubElement(gdata, f"{{{NS_PIC}}}pic")
    nvPicPr = etree.SubElement(pic, f"{{{NS_PIC}}}nvPicPr")
    etree.SubElement(
        nvPicPr,
        f"{{{NS_PIC}}}cNvPr",
        {"id": str(docpr_id), "name": f"Picture_{docpr_id}"},
    )
    etree.SubElement(nvPicPr, f"{{{NS_PIC}}}cNvPicPr")
    blipFill = etree.SubElement(pic, f"{{{NS_PIC}}}blipFill")
    etree.SubElement(blipFill, f"{{{NS_A}}}blip", {qn("r:embed"): rId})
    stretch = etree.SubElement(blipFill, f"{{{NS_A}}}stretch")
    etree.SubElement(stretch, f"{{{NS_A}}}fillRect")
    spPr = etree.SubElement(pic, f"{{{NS_PIC}}}spPr")
    xfrm = etree.SubElement(spPr, f"{{{NS_A}}}xfrm")
    etree.SubElement(xfrm, f"{{{NS_A}}}off", {"x": "0", "y": "0"})
    etree.SubElement(xfrm, f"{{{NS_A}}}ext", {"cx": str(cx), "cy": str(cy)})
    prstGeom = etree.SubElement(spPr, f"{{{NS_A}}}prstGeom", {"prst": "rect"})
    etree.SubElement(prstGeom, f"{{{NS_A}}}avLst")

    anchor_p.append(r_el)


def _build_txbx_anchor_shell(
    anchor_p: etree._Element,
    *,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_id: int,
    relative_height: int,
    fill_rgb: tuple[int, int, int] | None = None,
) -> etree._Element:
    """Create a borderless, zero-inset ``wps:wsp`` floating textbox and return its ``w:txbxContent``."""
    cx = max(12700, int(round(w_pt * PT_TO_EMU)))
    cy = max(12700, int(round(h_pt * PT_TO_EMU)))
    pos_x = int(round(x_pt * PT_TO_EMU))
    pos_y = int(round(y_pt * PT_TO_EMU))

    r_el = OxmlElement("w:r")
    drawing = etree.SubElement(r_el, qn("w:drawing"))
    anchor = etree.SubElement(
        drawing,
        qn("wp:anchor"),
        {
            "distT": "0",
            "distB": "0",
            "distL": "0",
            "distR": "0",
            "simplePos": "0",
            "relativeHeight": str(relative_height),
            "behindDoc": "0",
            "locked": "0",
            "layoutInCell": "1",
            "allowOverlap": "1",
        },
    )
    etree.SubElement(anchor, qn("wp:simplePos"), {"x": "0", "y": "0"})
    posH = etree.SubElement(anchor, qn("wp:positionH"), {"relativeFrom": "page"})
    poH = etree.SubElement(posH, qn("wp:posOffset"))
    poH.text = str(pos_x)
    posV = etree.SubElement(anchor, qn("wp:positionV"), {"relativeFrom": "page"})
    poV = etree.SubElement(posV, qn("wp:posOffset"))
    poV.text = str(pos_y)
    etree.SubElement(anchor, qn("wp:extent"), {"cx": str(cx), "cy": str(cy)})
    etree.SubElement(
        anchor,
        qn("wp:effectExtent"),
        {"l": "0", "t": "0", "r": "0", "b": "0"},
    )
    etree.SubElement(anchor, qn("wp:wrapNone"))
    etree.SubElement(
        anchor,
        qn("wp:docPr"),
        {"id": str(docpr_id), "name": f"TextBox_{docpr_id}"},
    )
    cNv = etree.SubElement(anchor, qn("wp:cNvGraphicFramePr"))
    etree.SubElement(cNv, f"{{{NS_A}}}graphicFrameLocks")

    graphic = etree.SubElement(anchor, f"{{{NS_A}}}graphic")
    gdata = etree.SubElement(
        graphic,
        f"{{{NS_A}}}graphicData",
        {"uri": "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"},
    )
    wsp = etree.SubElement(gdata, f"{{{NS_WPS}}}wsp")
    etree.SubElement(wsp, f"{{{NS_WPS}}}cNvSpPr", {"txBox": "1"})
    spPr = etree.SubElement(wsp, f"{{{NS_WPS}}}spPr")
    xfrm = etree.SubElement(spPr, f"{{{NS_A}}}xfrm")
    etree.SubElement(xfrm, f"{{{NS_A}}}off", {"x": "0", "y": "0"})
    etree.SubElement(xfrm, f"{{{NS_A}}}ext", {"cx": str(cx), "cy": str(cy)})
    prstGeom = etree.SubElement(spPr, f"{{{NS_A}}}prstGeom", {"prst": "rect"})
    etree.SubElement(prstGeom, f"{{{NS_A}}}avLst")
    if fill_rgb is not None:
        solid = etree.SubElement(spPr, f"{{{NS_A}}}solidFill")
        etree.SubElement(
            solid,
            f"{{{NS_A}}}srgbClr",
            {"val": f"{fill_rgb[0]:02X}{fill_rgb[1]:02X}{fill_rgb[2]:02X}"},
        )
    else:
        etree.SubElement(spPr, f"{{{NS_A}}}noFill")
    ln = etree.SubElement(spPr, f"{{{NS_A}}}ln")
    etree.SubElement(ln, f"{{{NS_A}}}noFill")

    txbx = etree.SubElement(wsp, f"{{{NS_WPS}}}txbx")
    txbx_content = etree.SubElement(txbx, qn("w:txbxContent"))
    bodyPr = etree.SubElement(
        wsp,
        f"{{{NS_WPS}}}bodyPr",
        {
            "rot": "0",
            "vert": "horz",
            "wrap": "square",
            "lIns": "0",
            "tIns": "0",
            "rIns": "0",
            "bIns": "0",
            "anchor": "t",
            "anchorCtr": "0",
        },
    )
    etree.SubElement(bodyPr, f"{{{NS_A}}}noAutofit")
    anchor_p.append(r_el)
    return txbx_content


def _add_floating_rule(
    anchor_p: etree._Element,
    *,
    x_pt: float,
    y_pt: float,
    w_pt: float,
    thickness_pt: float,
    color_rgb: tuple[int, int, int],
    docpr_id: int,
    relative_height: int,
) -> None:
    txbx_content = _build_txbx_anchor_shell(
        anchor_p,
        x_pt=x_pt,
        y_pt=y_pt,
        w_pt=w_pt,
        h_pt=max(0.75, thickness_pt),
        docpr_id=docpr_id,
        relative_height=relative_height,
        fill_rgb=color_rgb,
    )
    p_el = etree.SubElement(txbx_content, qn("w:p"))
    pPr = etree.SubElement(p_el, qn("w:pPr"))
    etree.SubElement(
        pPr,
        qn("w:spacing"),
        {"{http://schemas.openxmlformats.org/wordprocessingml/2006/main}before": "0",
         "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}after": "0",
         "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}line": "20",
         "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}lineRule": "exact"},
    )


def _add_floating_textbox(
    anchor_p: etree._Element,
    *,
    runs_data: list[dict[str, Any]],
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_id: int,
    relative_height: int,
    align: str = "left",
    line_spacing_pt: float | None = None,
) -> None:
    txbx_content = _build_txbx_anchor_shell(
        anchor_p,
        x_pt=x_pt,
        y_pt=y_pt,
        w_pt=w_pt,
        h_pt=h_pt,
        docpr_id=docpr_id,
        relative_height=relative_height,
        fill_rgb=None,
    )

    # Split runs by explicit "\n" into separate paragraphs for clean line spacing
    para_groups: list[list[dict[str, Any]]] = [[]]
    for rd in runs_data:
        txt = rd["text"]
        if "\n" in txt:
            parts = txt.split("\n")
            for idx_p, part in enumerate(parts):
                if idx_p > 0:
                    para_groups.append([])
                if part:
                    para_groups[-1].append({**rd, "text": part})
        else:
            para_groups[-1].append(rd)

    jc_map = {"left": "left", "center": "center", "right": "right", "justify": "both"}
    jc_val = jc_map.get(align, "left")

    for grp in para_groups:
        p_el = etree.SubElement(txbx_content, qn("w:p"))
        pPr = etree.SubElement(p_el, qn("w:pPr"))
        sp_attrs: dict[str, str] = {
            qn("w:before"): "0",
            qn("w:after"): "0",
        }
        if line_spacing_pt and line_spacing_pt > 2.0:
            sp_attrs[qn("w:line")] = str(int(round(line_spacing_pt * PT_TO_TWIPS)))
            sp_attrs[qn("w:lineRule")] = "atLeast"
        etree.SubElement(pPr, qn("w:spacing"), sp_attrs)
        if jc_val != "left":
            etree.SubElement(pPr, qn("w:jc"), {qn("w:val"): jc_val})

        for rd in grp:
            r_el = etree.SubElement(p_el, qn("w:r"))
            rPr = etree.SubElement(r_el, qn("w:rPr"))
            fname = rd.get("font_name", "宋体")
            etree.SubElement(
                rPr,
                qn("w:rFonts"),
                {
                    qn("w:ascii"): fname,
                    qn("w:eastAsia"): fname,
                    qn("w:hAnsi"): fname,
                    qn("w:cs"): fname,
                },
            )
            if rd.get("bold"):
                etree.SubElement(rPr, qn("w:b"))
            if rd.get("italic"):
                etree.SubElement(rPr, qn("w:i"))
            col = rd.get("color_rgb", (0, 0, 0))
            etree.SubElement(
                rPr,
                qn("w:color"),
                {qn("w:val"): f"{col[0]:02X}{col[1]:02X}{col[2]:02X}"},
            )
            sz_hp = str(max(8, int(round(float(rd.get("size_pt", 10.5)) * 2))))
            etree.SubElement(rPr, qn("w:sz"), {qn("w:val"): sz_hp})
            etree.SubElement(rPr, qn("w:szCs"), {qn("w:val"): sz_hp})
            t_el = etree.SubElement(r_el, qn("w:t"))
            t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            t_el.text = rd["text"]


def _add_floating_table_textbox(
    anchor_p: etree._Element,
    *,
    rows: list[list[str | None]],
    x_pt: float,
    y_pt: float,
    w_pt: float,
    h_pt: float,
    docpr_id: int,
    relative_height: int,
) -> None:
    if not rows:
        return
    num_cols = max(len(r) for r in rows)
    if num_cols <= 0:
        return
    txbx_content = _build_txbx_anchor_shell(
        anchor_p,
        x_pt=x_pt,
        y_pt=y_pt,
        w_pt=w_pt + 4.0,
        h_pt=h_pt + 4.0,
        docpr_id=docpr_id,
        relative_height=relative_height,
        fill_rgb=(255, 255, 255),
    )

    tbl = etree.SubElement(txbx_content, qn("w:tbl"))
    tblPr = etree.SubElement(tbl, qn("w:tblPr"))
    tbl_w_twips = max(240, int(round(w_pt * PT_TO_TWIPS)))
    etree.SubElement(
        tblPr,
        qn("w:tblW"),
        {qn("w:w"): str(tbl_w_twips), qn("w:type"): "dxa"},
    )
    tblBorders = etree.SubElement(tblPr, qn("w:tblBorders"))
    for b_name in ("top", "left", "bottom", "right", "insideH", "insideV"):
        etree.SubElement(
            tblBorders,
            qn(f"w:{b_name}"),
            {
                qn("w:val"): "single",
                qn("w:sz"): "4",
                qn("w:space"): "0",
                qn("w:color"): "444444",
            },
        )
    tblGrid = etree.SubElement(tbl, qn("w:tblGrid"))
    col_w = max(120, tbl_w_twips // num_cols)
    for _ in range(num_cols):
        etree.SubElement(tblGrid, qn("w:gridCol"), {qn("w:w"): str(col_w)})

    for row in rows:
        tr = etree.SubElement(tbl, qn("w:tr"))
        for c_idx in range(num_cols):
            val = (row[c_idx] if c_idx < len(row) else "") or ""
            tc = etree.SubElement(tr, qn("w:tc"))
            tcPr = etree.SubElement(tc, qn("w:tcPr"))
            etree.SubElement(
                tcPr,
                qn("w:tcW"),
                {qn("w:w"): str(col_w), qn("w:type"): "dxa"},
            )
            p_el = etree.SubElement(tc, qn("w:p"))
            pPr = etree.SubElement(p_el, qn("w:pPr"))
            etree.SubElement(
                pPr,
                qn("w:spacing"),
                {qn("w:before"): "20", qn("w:after"): "20"},
            )
            r_el = etree.SubElement(p_el, qn("w:r"))
            rPr = etree.SubElement(r_el, qn("w:rPr"))
            fname = "宋体" if _CJK_RE.search(val) else "Calibri"
            etree.SubElement(
                rPr,
                qn("w:rFonts"),
                {
                    qn("w:ascii"): fname,
                    qn("w:eastAsia"): fname,
                    qn("w:hAnsi"): fname,
                },
            )
            etree.SubElement(rPr, qn("w:sz"), {qn("w:val"): "18"})
            etree.SubElement(rPr, qn("w:szCs"), {qn("w:val"): "18"})
            t_el = etree.SubElement(r_el, qn("w:t"))
            t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
            t_el.text = val.strip()

    # OOXML requires a paragraph after a table inside txbxContent
    tail_p = etree.SubElement(txbx_content, qn("w:p"))
    tail_pPr = etree.SubElement(tail_p, qn("w:pPr"))
    etree.SubElement(
        tail_pPr,
        qn("w:spacing"),
        {
            qn("w:before"): "0",
            qn("w:after"): "0",
            qn("w:line"): "20",
            qn("w:lineRule"): "exact",
        },
    )


# ---------------------------------------------------------------------------
# Internal Helpers: Native Word Header / Footer & Progress
# ---------------------------------------------------------------------------


def _apply_exact_header_footer(doc: DocxDocument, hf_spec: Any) -> None:
    if hf_spec is None or not doc.sections:
        return
    sec0 = doc.sections[0]
    if getattr(hf_spec, "has_header", False) and getattr(hf_spec, "header_text", None):
        hdr = sec0.header
        hdr.is_linked_to_previous = False
        p = hdr.paragraphs[0] if hdr.paragraphs else hdr.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = p.add_run(str(hf_spec.header_text))
        run.font.size = Pt(8.5)
        run.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
    if getattr(hf_spec, "has_footer", False):
        ftr = sec0.footer
        ftr.is_linked_to_previous = False
        p = ftr.paragraphs[0] if ftr.paragraphs else ftr.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        ftxt = getattr(hf_spec, "footer_text", None)
        if ftxt:
            run = p.add_run(str(ftxt))
            run.font.size = Pt(8.5)
            run.font.color.rgb = RGBColor(0x66, 0x66, 0x66)
        elif getattr(hf_spec, "has_page_number", False):
            _append_page_field(p)


def _append_page_field(p: Any) -> None:
    r_begin = p.add_run()
    fldChar1 = OxmlElement("w:fldChar")
    fldChar1.set(qn("w:fldCharType"), "begin")
    r_begin._r.append(fldChar1)

    r_instr = p.add_run()
    instrText = OxmlElement("w:instrText")
    instrText.set(qn("xml:space"), "preserve")
    instrText.text = " PAGE "
    r_instr._r.append(instrText)

    r_sep = p.add_run()
    fldChar2 = OxmlElement("w:fldChar")
    fldChar2.set(qn("w:fldCharType"), "separate")
    r_sep._r.append(fldChar2)

    r_val = p.add_run("1")
    r_val.font.size = Pt(8.5)
    r_val.font.color.rgb = RGBColor(0x66, 0x66, 0x66)

    r_end = p.add_run()
    fldChar3 = OxmlElement("w:fldChar")
    fldChar3.set(qn("w:fldCharType"), "end")
    r_end._r.append(fldChar3)


def _emit_progress(
    on_progress: Callable[..., Any] | None,
    current: int,
    total: int,
    stage: str,
    message: str,
) -> None:
    if on_progress is None:
        return
    try:
        on_progress(current, total, stage, message)
    except TypeError:
        try:
            on_progress(int(current * 100 / max(1, total)), message)
        except Exception:
            pass
    except Exception:
        pass
                                        "exact",
                                        f"已处理第 {page_idx + 1}/{total_pages} 页（空白扫描页）",
                                    )
                                    continue

                                work_img = rgb_img
                                if deskew_image is not None:
                                    try:
                                        deskewed_arr, angle = deskew_image(rgb_img)
                                        if abs(angle) >= 0.5 and hasattr(deskewed_arr, "shape"):
                                            work_img = Image.fromarray(deskewed_arr)
                                    except Exception:
                                        pass

                                if getattr(eff_ocr, "needs_stroke_enhancement", False):
                                    ocr_input_img = _enhance_scan_image(work_img)
                                else:
                                    ocr_input_img = work_img

                                if r_body is not None:
                                    has_rule_hint = (
                                        detect_image_header_rule(work_img, r_hdr)
                                        if r_hdr is not None
                                        else False
                                    )
                                    ocr_res, hdr_res, ftr_res = recognize_zoned_page(
                                        eff_ocr,
                                        ocr_input_img,
                                        r_body,
                                        r_hdr,
                                        r_ftr,
                                        lang_hint=options.ocr_lang,
                                    )
                                else:
                                    ocr_res = _invoke_ocr_backend(eff_ocr, ocr_input_img, options.ocr_lang)

                            for res_w in (ocr_res, hdr_res, ftr_res):
                                if res_w is not None and res_w.warnings:
                                    stats.warnings.extend(res_w.warnings)

                            has_band_text = (
                                (hdr_res is not None and not hdr_res.is_empty)
                                or (ftr_res is not None and not ftr_res.is_empty)
                            )
                            if not ocr_res.is_empty or has_band_text:
                                orient_deg = int(getattr(ocr_res, "orientation_deg", 0) or 0)
                                if orient_deg in (90, 270):
                                    eff_w_pt, eff_h_pt = eff_h_pt, eff_w_pt
                                    eff_geom = _rotate_exact_page_geometry_cw(geom, orient_deg)
                                    eff_w_twips = _clamp_twips(int(round(eff_w_pt * PT_TO_TWIPS)))
                                    eff_h_twips = _clamp_twips(int(round(eff_h_pt * PT_TO_TWIPS)))
                                    eff_land = eff_w_twips > eff_h_twips
                                    if page_owns_section:
                                        prev_section_sig = _configure_section_geometry(
                                            doc.sections[-1], eff_w_pt, eff_h_pt, eff_geom
                                        )
                                    else:
                                        assert prev_section_sig is not None
                                        if (
                                            abs(eff_w_twips - prev_section_sig[0]) > 20
                                            or abs(eff_h_twips - prev_section_sig[1]) > 20
                                            or eff_land != prev_section_sig[2]
                                        ):
                                            body_el = doc._body._body
                                            if page_brk_p is not None and page_brk_p.getparent() is body_el:
                                                body_el.remove(page_brk_p)
                                            if anchor_p.getparent() is body_el:
                                                body_el.remove(anchor_p)
                                            new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                                            prev_section_sig = _configure_section_geometry(
                                                new_sec, eff_w_pt, eff_h_pt, eff_geom
                                            )
                                            anchor_p = _add_zero_height_anchor_paragraph(doc)

                                fb_w = work_img.width if work_img is not None else 1
                                fb_h = work_img.height if work_img is not None else 1
                                ocr_blocks = _ocr_result_to_exact_blocks(
                                    ocr_res,
                                    eff_w_pt,
                                    eff_h_pt,
                                    fb_w,
                                    fb_h,
                                    canonical_fn=_canonical_body_font_size,
                                    snap_fn=_snap_body_font_size,
                                )

                                ocr_obstacles = [b["bbox"] for b in ocr_blocks]
                                for b_i, blk in enumerate(
                                    _sort_blocks_reading_order(ocr_blocks, eff_w_pt)
                                ):
                                    bx0, by0, bx1, by1 = blk["bbox"]
                                    max_w = _compute_neighbor_max_width(
                                        bx0, by0, bx1, by1, ocr_obstacles, eff_w_pt
                                    )
                                    tb = build_alternate_content_textbox(
                                        x_pt=bx0,
                                        y_pt=by0,
                                        w_pt=max(20.0, bx1 - bx0),
                                        h_pt=max(10.0, by1 - by0),
                                        paragraphs=blk["lines"],
                                        docpr_id=docpr_counter.next(),
                                        z_order=z_base + b_i,
                                        prefer_cjk=options.cjk_font,
                                        page_w_pt=eff_w_pt,
                                        page_h_pt=eff_h_pt,
                                        max_w_pt=max_w,
                                    )
                                    run_el = OxmlElement("w:r")
                                    run_el.append(tb)
                                    anchor_p.append(run_el)

                                eff_rect = pymupdf.Rect(0.0, 0.0, eff_w_pt, eff_h_pt)
                                if r_hdr is not None:
                                    band_pt_h = zone_to_page_pt_bbox(r_hdr, eff_rect)
                                    rec_h = (
                                        extract_ocr_band_record(
                                            hdr_res,
                                            band_pt_h,
                                            eff_w_pt,
                                            eff_h_pt,
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                            has_rule=has_rule_hint,
                                        )
                                        if hdr_res is not None
                                        else ExtractedBandRecord(
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                            text="",
                                            has_rule=has_rule_hint,
                                        )
                                    )
                                    hdr_blocks = _ocr_result_to_exact_blocks(
                                        hdr_res,
                                        eff_w_pt,
                                        eff_h_pt,
                                        fb_w,
                                        fb_h,
                                        canonical_fn=_canonical_body_font_size,
                                        snap_fn=_snap_body_font_size,
                                    )
                                    exact_hdr_entries.append(
                                        {
                                            "page_index": page_idx,
                                            "anchor_p": anchor_p,
                                            "rec": rec_h,
                                            "blocks": hdr_blocks,
                                            "eff_w_pt": eff_w_pt,
                                            "eff_h_pt": eff_h_pt,
                                            "obstacles": ocr_obstacles,
                                        }
                                    )

                                if r_ftr is not None:
                                    band_pt_f = zone_to_page_pt_bbox(r_ftr, eff_rect)
                                    rec_f = (
                                        extract_ocr_band_record(
                                            ftr_res,
                                            band_pt_f,
                                            eff_w_pt,
                                            eff_h_pt,
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                        )
                                        if ftr_res is not None
                                        else ExtractedBandRecord(
                                            page_index=page_idx,
                                            source_page_index=src_page_idx,
                                            text="",
                                        )
                                    )
                                    ftr_blocks = _ocr_result_to_exact_blocks(
                                        ftr_res,
                                        eff_w_pt,
                                        eff_h_pt,
                                        fb_w,
                                        fb_h,
                                        canonical_fn=_canonical_body_font_size,
                                        snap_fn=_snap_body_font_size,
                                    )
                                    exact_ftr_entries.append(
                                        {
                                            "page_index": page_idx,
                                            "anchor_p": anchor_p,
                                            "rec": rec_f,
                                            "blocks": ftr_blocks,
                                            "eff_w_pt": eff_w_pt,
                                            "eff_h_pt": eff_h_pt,
                                            "obstacles": ocr_obstacles,
                                        }
                                    )

                                stats.ocr_pages += 1
                                stats.converted_pages += 1
                            else:
                                if _embed_page_image_fallback(
                                    doc,
                                    anchor_p,
                                    page,
                                    dpi=options.dpi_raster,
                                    eff_w_pt=eff_w_pt,
                                    eff_h_pt=eff_h_pt,
                                    docpr_counter=docpr_counter,
                                    page_idx=page_idx,
                                    pre_rendered=rgb_img,
                                ):
                                    stats.images_embedded += 1
                                stats.fallback_pages += 1
                                stats.converted_pages += 1
                                stats.warnings.append(
                                    f"第 {page_idx + 1} 页 OCR 未检出文字，已保留高清页面图像。"
                                )
                        finally:
                            if ocr_input_img is not None and ocr_input_img is not work_img and hasattr(ocr_input_img, "close"):
                                ocr_input_img.close()
                            if work_img is not None and work_img is not rgb_img and hasattr(work_img, "close"):
                                work_img.close()
                            if rgb_img is not None and hasattr(rgb_img, "close"):
                                rgb_img.close()
                    else:
                        if use_ocr and not ocr_unavailable_warned:
                            reason = (
                                eff_ocr.unavailable_reason()
                                if eff_ocr is not None
                                else "离线 OCR 不可用，已降级保留页面图像。"
                            )
                            if reason:
                                stats.warnings.append(reason)
                            ocr_unavailable_warned = True
                        if _embed_page_image_fallback(
                            doc,
                            anchor_p,
                            page,
                            dpi=options.dpi_raster,
                            eff_w_pt=eff_w_pt,
                            eff_h_pt=eff_h_pt,
                            docpr_counter=docpr_counter,
                            page_idx=page_idx,
                        ):
                            stats.images_embedded += 1
                        stats.fallback_pages += 1
                        stats.converted_pages += 1

                    _emit_progress(
                        on_progress,
                        page_idx + 1,
                        total_pages,
                        "exact",
                        f"已完成第 {page_idx + 1}/{total_pages} 页（OCR/图像精准还原）",
                    )
                    continue

                # ---- Case 3: Native / Hybrid-Reuse Exact Page ----
                # 3a. Embed rasterized dense-vector regions behind text
                page_area = max(1.0, page.rect.width * page.rect.height)
                raster_bboxes: list[BBox] = []
                if options.keep_images:
                    for reg in pre.meta.rasterized_regions.get(page_idx, []):
                        if _bbox_outside_zone(reg.bbox, pt_body, page_area):
                            continue
                        rx0, ry0, rx1, ry1 = reg.bbox
                        rw_pt = (rx1 - rx0) * coord_scale
                        rh_pt = (ry1 - ry0) * coord_scale
                        norm = _normalize_image_to_srgb_png(
                            reg.png_bytes, disp_w_pt=rw_pt, disp_h_pt=rh_pt
                        )
                        if norm is None:
                            continue
                        img_b, _, _ = norm
                        ok = _attach_anchored_image(
                            doc,
                            anchor_p,
                            img_b,
                            x_pt=rx0 * coord_scale,
                            y_pt=ry0 * coord_scale,
                            w_pt=rw_pt,
                            h_pt=rh_pt,
                            docpr_counter=docpr_counter,
                            behind_doc=True,
                            z_order=251656192,
                            name=f"VectorRegion_P{page_idx + 1}",
                        )
                        if ok:
                            stats.images_embedded += 1
                            raster_bboxes.append(reg.bbox)

                # 3b. Extract and position PDF images (smart 240 DPI downsampling + sRGB PNG/JPEG)
                if options.keep_images and not is_hybrid_reuse:
                    smask_by_xref: dict[int, int] = {}
                    image_placements: list[tuple[int, pymupdf.Rect]] = []
                    seen_xref_lookup: set[int] = set()
                    for img_tuple in page.get_images(full=True):
                        if not img_tuple:
                            continue
                        xref_i = int(img_tuple[0] or 0)
                        if len(img_tuple) >= 2:
                            smask_by_xref[xref_i] = int(img_tuple[1] or 0)
                        if xref_i <= 0:
                            continue
                        w_px = int(img_tuple[2] or 0) if len(img_tuple) > 2 else 0
                        h_px = int(img_tuple[3] or 0) if len(img_tuple) > 3 else 0
                        if w_px * h_px > 2_000_000:
                            try:
                                ir_fast = page.get_image_bbox(img_tuple)
                                if not ir_fast.is_infinite and not ir_fast.is_empty:
                                    image_placements.append((xref_i, pymupdf.Rect(ir_fast)))
                                    continue
                            except Exception:
                                pass
                        if xref_i not in seen_xref_lookup:
                            seen_xref_lookup.add(xref_i)
                            try:
                                for ir in page.get_image_rects(xref_i):
                                    image_placements.append((xref_i, pymupdf.Rect(ir)))
                            except Exception:
                                pass

                    if not image_placements:
                        # Fallback for inline BI..EI images without XObject xref (no stream hashing!)
                        try:
                            for info in page.get_image_info(hashes=False, xrefs=False) or ():
                                ib = info.get("bbox")
                                if ib and len(ib) == 4:
                                    image_placements.append((0, pymupdf.Rect(ib)))
                        except Exception:
                            pass

                    seen_img_keys: set[tuple[int, int, int, int, int]] = set()
                    for xref, ir_rect in image_placements:
                        ix0, iy0, ix1, iy1 = float(ir_rect.x0), float(ir_rect.y0), float(ir_rect.x1), float(ir_rect.y1)
                        cx0 = max(page.rect.x0, ix0)
                        cy0 = max(page.rect.y0, iy0)
                        cx1 = min(page.rect.x1, ix1)
                        cy1 = min(page.rect.y1, iy1)
                        iw, ih = cx1 - cx0, cy1 - cy0
                        if iw < 4.0 or ih < 4.0:
                            continue
                        if _bbox_outside_zone((cx0, cy0, cx1, cy1), pt_body, page_area):
                            continue
                        if any(_bbox_mostly_covered((cx0, cy0, cx1, cy1), rb) for rb in raster_bboxes):
                            continue
                        key = (xref, int(round(cx0)), int(round(cy0)), int(round(cx1)), int(round(cy1)))
                        if key in seen_img_keys:
                            continue
                        seen_img_keys.add(key)

                        disp_w_pt = iw * coord_scale
                        disp_h_pt = ih * coord_scale
                        extracted: tuple[bytes, int, int] | None = None
                        if xref > 0:
                            extracted = _extract_pixmap_srgb_png(
                                pdf_doc,
                                xref,
                                smask=smask_by_xref.get(xref, 0),
                                disp_w_pt=disp_w_pt,
                                disp_h_pt=disp_h_pt,
                            )
                        if extracted is None:
                            try:
                                clip_rect = pymupdf.Rect(cx0, cy0, cx1, cy1)
                                cpix = page.get_pixmap(
                                    clip=clip_rect,
                                    dpi=min(200, options.dpi_raster),
                                    alpha=False,
                                    colorspace=pymupdf.csRGB,
                                )
                                pil_c = Image.frombytes("RGB", (cpix.width, cpix.height), cpix.samples)
                                extracted = _encode_smart_image(
                                    pil_c,
                                    disp_w_pt=disp_w_pt,
                                    disp_h_pt=disp_h_pt,
                                )
                            except Exception:
                                extracted = None
                        if extracted is None:
                            continue

                        img_bytes, _, _ = extracted
                        behind = (iw * ih) / page_area > 0.65
                        ok = _attach_anchored_image(
                            doc,
                            anchor_p,
                            img_bytes,
                            x_pt=(cx0 - page.rect.x0) * coord_scale,
                            y_pt=(cy0 - page.rect.y0) * coord_scale,
                            w_pt=disp_w_pt,
                            h_pt=disp_h_pt,
                            docpr_counter=docpr_counter,
                            behind_doc=behind,
                            z_order=251657216,
                            name=f"Image_P{page_idx + 1}_{xref}",
                        )
                        if ok:
                            stats.images_embedded += 1

                # 3c. Detect tables on this page reusing shared pdf_doc & lazy plumber_pool
                page_tables = sorted(
                    _detect_page_tables_for_exact(
                        pre.pdf_bytes,
                        pdf_doc,
                        plumber_pool,
                        page,
                        page_idx,
                        options,
                        clip_bbox=pt_body,
                    ),
                    key=lambda t: (t.bbox[1], t.bbox[0]),
                )
                valid_tables = [t for t in page_tables if t.rows > 0 and t.cols > 0]
                table_bboxes: list[BBox] = [t.bbox for t in valid_tables]

                # 3d. Extract native text blocks strictly clipped to page.rect (without decoding bitmaps!)
                hf_exclude_bboxes: list[BBox] = []
                if pt_body is None and options.hf_mode in (HeaderFooterMode.NATIVE, HeaderFooterMode.IGNORE):
                    hf_exclude_bboxes.extend(hf_spec.header_bboxes_by_page.get(page_idx, []))
                    hf_exclude_bboxes.extend(hf_spec.footer_bboxes_by_page.get(page_idx, []))

                highlight_rects, strike_rects, underline_rects, horiz_rules = _extract_page_style_cues(
                    page,
                    table_bboxes,
                    body_clip_bbox=pt_body,
                )

                text_flags = (
                    (
                        pymupdf.TEXT_PRESERVE_WHITESPACE
                        | pymupdf.TEXT_PRESERVE_LIGATURES
                        | pymupdf.TEXT_MEDIABOX_CLIP
                    )
                    & ~pymupdf.TEXT_PRESERVE_IMAGES
                )
                text_clip = page.rect
                text_dict = (
                    page.get_text("dict", clip=text_clip, flags=text_flags)
                    if not text_clip.is_empty
                    else {"blocks": []}
                )
                raw_blocks = text_dict.get("blocks", [])

                positioned_blocks: list[dict[str, Any]] = []
                for blk in raw_blocks:
                    if blk.get("type", 0) != 0:
                        continue

                    # Coalesce vertically overlapping lines on the same visual row first so raised
                    # superscripts / lowered subscripts split into separate PyMuPDF line dicts
                    # reunite with their baseline host spans before rich-style & gap analysis!
                    filtered_lines: list[dict[str, Any]] = []
                    for line in blk.get("lines", []):
                        lb = line.get("bbox")
                        if not lb or len(lb) != 4:
                            continue
                        raw_spans = list(line.get("spans", []))
                        if pt_body is not None:
                            kept_spans = []
                            for sp in raw_spans:
                                sb = sp.get("bbox")
                                if sb and len(sb) == 4:
                                    scx = (float(sb[0]) + float(sb[2])) * 0.5
                                    scy = (float(sb[1]) + float(sb[3])) * 0.5
                                    if (
                                        (pt_body[0] - 0.5) <= scx <= (pt_body[2] + 0.5)
                                        and (pt_body[1] - 0.5) <= scy <= (pt_body[3] + 0.5)
                                    ):
                                        kept_spans.append(sp)
                            if not kept_spans:
                                continue
                            raw_spans = kept_spans
                            lb_tuple: BBox = (
                                min(float(s["bbox"][0]) for s in raw_spans),
                                min(float(s["bbox"][1]) for s in raw_spans),
                                max(float(s["bbox"][2]) for s in raw_spans),
                                max(float(s["bbox"][3]) for s in raw_spans),
                            )
                        else:
                            lb_tuple = (float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3]))
                        if table_bboxes and _bbox_center_in_any(lb_tuple, table_bboxes, pad=1.5):
                            continue
                        if hf_exclude_bboxes and _bbox_center_in_any(lb_tuple, hf_exclude_bboxes, pad=2.0):
                            continue
                        filtered_lines.append({"bbox": lb_tuple, "spans": raw_spans})

                    filtered_lines.sort(key=lambda it: ((it["bbox"][1] + it["bbox"][3]) * 0.5, it["bbox"][0]))
                    visual_lines: list[dict[str, Any]] = []
                    for fl in filtered_lines:
                        if not visual_lines:
                            visual_lines.append(fl)
                            continue
                        prev_vl = visual_lines[-1]
                        pa_b = prev_vl["bbox"]
                        cb_b = fl["bbox"]
                        ov_y = min(pa_b[3], cb_b[3]) - max(pa_b[1], cb_b[1])
                        min_lh = max(1.0, min(pa_b[3] - pa_b[1], cb_b[3] - cb_b[1]))
                        max_lh = max(1.0, max(pa_b[3] - pa_b[1], cb_b[3] - cb_b[1]))
                        cy_diff = abs(((pa_b[1] + pa_b[3]) - (cb_b[1] + cb_b[3])) * 0.5)
                        if ov_y >= min_lh * 0.40 or cy_diff <= max_lh * 0.42:
                            prev_vl["spans"].extend(fl["spans"])
                            prev_vl["bbox"] = (
                                min(pa_b[0], cb_b[0]),
                                min(pa_b[1], cb_b[1]),
                                max(pa_b[2], cb_b[2]),
                                max(pa_b[3], cb_b[3]),
                            )
                        else:
                            visual_lines.append(fl)

                    blk_segments: list[tuple[dict[str, Any], bool]] = []
                    for vline in visual_lines:
                        segs, was_split = _extract_segments_from_pdf_line(
                            vline,
                            coord_scale=coord_scale,
                            highlight_rects=highlight_rects,
                            strike_rects=strike_rects,
                            underline_rects=underline_rects,
                            horiz_rules=horiz_rules,
                        )
                        for seg in segs:
                            blk_segments.append((seg, was_split))

                    if not blk_segments:
                        continue

                    # Check if this PyMuPDF block contains side-by-side column segments on the same Y band
                    has_horiz_split = any(ws for _, ws in blk_segments)
                    if not has_horiz_split and len(blk_segments) >= 2:
                        for idx_s in range(len(blk_segments) - 1):
                            sa = blk_segments[idx_s][0]["bbox"]
                            sb = blk_segments[idx_s + 1][0]["bbox"]
                            ov_y = min(sa[3], sb[3]) - max(sa[1], sb[1])
                            min_sh = max(1.0, min(sa[3] - sa[1], sb[3] - sb[1]))
                            xgap = max(sb[0] - sa[2], sa[0] - sb[2])
                            ref_fs = max(blk_segments[idx_s][0]["raw_fs"], blk_segments[idx_s + 1][0]["raw_fs"])
                            if ov_y >= min_sh * 0.50 and xgap > 2.0 * ref_fs:
                                has_horiz_split = True
                                break

                    if has_horiz_split:
                        # Emit each horizontally separated segment as its own independent positioned textbox
                        for seg, _ in blk_segments:
                            sx0, sy0, sx1, sy1 = seg["bbox"]
                            if sx1 <= sx0 or sy1 <= sy0:
                                continue
                            positioned_blocks.append(
                                {
                                    "bbox": (
                                        (sx0 - page.rect.x0) * coord_scale,
                                        (sy0 - page.rect.y0) * coord_scale,
                                        (sx1 - page.rect.x0) * coord_scale,
                                        (sy1 - page.rect.y0) * coord_scale,
                                    ),
                                    "lines": [seg["spans"]],
                                }
                            )
                    else:
                        segs_only = [s for s, _ in blk_segments]
                        lx0_min = min(s["bbox"][0] for s in segs_only)
                        ly0_min = min(s["bbox"][1] for s in segs_only)
                        lx1_max = max(s["bbox"][2] for s in segs_only)
                        ly1_max = max(s["bbox"][3] for s in segs_only)
                        if lx1_max <= lx0_min or ly1_max <= ly0_min:
                            continue

                        line_entries: list[Any] = []
                        for idx_l, s in enumerate(segs_only):
                            indent_pt = max(0.0, (s["bbox"][0] - lx0_min) * coord_scale)
                            ls_pt: float | None = None
                            if idx_l + 1 < len(segs_only):
                                step_pt = (segs_only[idx_l + 1]["bbox"][1] - s["bbox"][1]) * coord_scale
                                if 6.0 <= step_pt <= s["raw_fs"] * coord_scale * 2.4:
                                    ls_pt = step_pt
                            if indent_pt >= 3.0 or ls_pt is not None:
                                line_entries.append(
                                    {
                                        "spans": s["spans"],
                                        "left_indent_pt": indent_pt if indent_pt <= 60.0 else 0.0,
                                        "line_spacing_pt": ls_pt,
                                    }
                                )
                            else:
                                line_entries.append(s["spans"])

                        positioned_blocks.append(
                            {
                                "bbox": (
                                    (lx0_min - page.rect.x0) * coord_scale,
                                    (ly0_min - page.rect.y0) * coord_scale,
                                    (lx1_max - page.rect.x0) * coord_scale,
                                    (ly1_max - page.rect.y0) * coord_scale,
                                ),
                                "lines": line_entries,
                            }
                        )

                ordered_blocks = _sort_blocks_reading_order(positioned_blocks, eff_w_pt)
                scaled_table_bboxes: list[BBox] = [
                    (
                        (tb[0] - page.rect.x0) * coord_scale,
                        (tb[1] - page.rect.y0) * coord_scale,
                        (tb[2] - page.rect.x0) * coord_scale,
                        (tb[3] - page.rect.y0) * coord_scale,
                    )
                    for tb in table_bboxes
                ]
                all_obstacles: list[BBox] = [b["bbox"] for b in ordered_blocks] + scaled_table_bboxes

                def _emit_tb_into(target_p: etree._Element, blk: dict[str, Any], idx_z: int) -> None:
                    bx0, by0, bx1, by1 = blk["bbox"]
                    max_w = _compute_neighbor_max_width(bx0, by0, bx1, by1, all_obstacles, eff_w_pt)
                    alt_tb = build_alternate_content_textbox(
                        x_pt=bx0,
                        y_pt=by0,
                        w_pt=max(16.0, bx1 - bx0),
                        h_pt=max(10.0, by1 - by0),
                        paragraphs=blk["lines"],
                        docpr_id=docpr_counter.next(),
                        z_order=z_base + idx_z,
                        prefer_cjk=options.cjk_font,
                        page_w_pt=eff_w_pt,
                        page_h_pt=eff_h_pt,
                        max_w_pt=max_w,
                    )
                    run_el = OxmlElement("w:r")
                    run_el.append(alt_tb)
                    target_p.append(run_el)

                # 3e. Interleave textboxes and top-level fixed-layout tables in Y reading order
                if not valid_tables:
                    for b_i, blk in enumerate(ordered_blocks):
                        _emit_tb_into(anchor_p, blk, b_i)
                else:
                    cur_anchor_p = anchor_p
                    remaining = list(ordered_blocks)
                    z_seq = 0
                    for tbl in valid_tables:
                        tbl_y_scaled = (tbl.bbox[1] - page.rect.y0) * coord_scale
                        before_tbl = [b for b in remaining if b["bbox"][1] <= tbl_y_scaled + 2.0]
                        remaining = [b for b in remaining if b["bbox"][1] > tbl_y_scaled + 2.0]
                        for blk in before_tbl:
                            _emit_tb_into(cur_anchor_p, blk, z_seq)
                            z_seq += 1
                        next_anchor = _append_fixed_layout_table(
                            doc,
                            tbl,
                            coord_scale=coord_scale,
                            prefer_cjk=options.cjk_font,
                        )
                        if next_anchor is not None:
                            stats.tables_detected += 1
                            cur_anchor_p = next_anchor
                    for blk in remaining:
                        _emit_tb_into(cur_anchor_p, blk, z_seq)
                        z_seq += 1

                if pt_hdr is not None:
                    rec_h = extract_native_band_record(
                        page,
                        pt_hdr,
                        page_index=page_idx,
                        source_page_index=src_page_idx,
                        is_header=True,
                    )
                    hdr_blocks = _native_band_to_exact_blocks(rec_h, page.rect, coord_scale)
                    exact_hdr_entries.append(
                        {
                            "page_index": page_idx,
                            "anchor_p": anchor_p,
                            "rec": rec_h,
                            "blocks": hdr_blocks,
                            "eff_w_pt": eff_w_pt,
                            "eff_h_pt": eff_h_pt,
                            "obstacles": all_obstacles,
                        }
                    )

                if pt_ftr is not None:
                    rec_f = extract_native_band_record(
                        page,
                        pt_ftr,
                        page_index=page_idx,
                        source_page_index=src_page_idx,
                        is_header=False,
                    )
                    ftr_blocks = _native_band_to_exact_blocks(rec_f, page.rect, coord_scale)
                    exact_ftr_entries.append(
                        {
                            "page_index": page_idx,
                            "anchor_p": anchor_p,
                            "rec": rec_f,
                            "blocks": ftr_blocks,
                            "eff_w_pt": eff_w_pt,
                            "eff_h_pt": eff_h_pt,
                            "obstacles": all_obstacles,
                        }
                    )

                stats.native_pages += 1
                stats.converted_pages += 1

            except Exception as page_exc:
                logger.warning("Exact conversion error on page %d: %s", page_idx + 1, page_exc)
                stats.page_errors[page_idx] = str(page_exc)
                stats.warnings.append(f"第 {page_idx + 1} 页精准转换异常，已降级保留页面图像: {page_exc}")
                try:
                    if _embed_page_image_fallback(
                        doc,
                        anchor_p,
                        page,
                        dpi=options.dpi_raster,
                        eff_w_pt=eff_w_pt,
                        eff_h_pt=eff_h_pt,
                        docpr_counter=docpr_counter,
                        page_idx=page_idx,
                    ):
                        stats.images_embedded += 1
                    stats.fallback_pages += 1
                    stats.converted_pages += 1
                except Exception:
                    pass

            if (page_idx + 1) % 20 == 0:
                pymupdf.TOOLS.store_shrink(100)
                gc.collect()

            _emit_progress(
                on_progress,
                page_idx + 1,
                total_pages,
                "exact",
                f"已完成第 {page_idx + 1}/{total_pages} 页",
            )

        if zones_enabled and zones_cfg is not None:
            hdr_active = zones_cfg.header_policy == ZoneExtractPolicy.SEPARATE
            ftr_active = zones_cfg.footer_policy == ZoneExtractPolicy.SEPARATE
            hdr_recs = [e["rec"] for e in exact_hdr_entries]
            ftr_recs = [e["rec"] for e in exact_ftr_entries]
            hdr_use_native = (
                hdr_active
                and options.hf_mode == HeaderFooterMode.NATIVE
                and _is_band_stable_repeating(hdr_recs)
            )
            ftr_use_native = (
                ftr_active
                and options.hf_mode == HeaderFooterMode.NATIVE
                and _is_band_stable_repeating(ftr_recs)
            )
            if hdr_use_native or ftr_use_native:
                first_has_hdr = True
                p0_entries = [e for e in exact_hdr_entries if e["page_index"] == 0]
                if p0_entries and not (p0_entries[0]["rec"].text or "").strip():
                    first_has_hdr = False
                pre.meta.header_footer = synthesize_header_footer_spec(
                    hdr_recs if hdr_use_native else [],
                    ftr_recs if ftr_use_native else [],
                    has_header_policy=hdr_use_native,
                    has_footer_policy=ftr_use_native,
                    first_page_has_header=first_has_hdr,
                )

            def _emit_band_inplace_boxes(entries: list[dict[str, Any]], z_off_base: int) -> None:
                for ent in entries:
                    w_pt = ent["eff_w_pt"]
                    h_pt = ent["eff_h_pt"]
                    obs = ent["obstacles"]
                    ap = ent["anchor_p"]
                    for z_off, blk in enumerate(ent["blocks"]):
                        bx0, by0, bx1, by1 = blk["bbox"]
                        max_w = _compute_neighbor_max_width(bx0, by0, bx1, by1, obs, w_pt)
                        tb = build_alternate_content_textbox(
                            x_pt=bx0,
                            y_pt=by0,
                            w_pt=max(16.0, bx1 - bx0),
                            h_pt=max(8.0, by1 - by0),
                            paragraphs=blk["lines"],
                            docpr_id=docpr_counter.next(),
                            z_order=z_off_base + z_off,
                            prefer_cjk=options.cjk_font,
                            page_w_pt=w_pt,
                            page_h_pt=h_pt,
                            max_w_pt=max_w,
                        )
                        run_el = OxmlElement("w:r")
                        run_el.append(tb)
                        ap.append(run_el)

            if hdr_active and not hdr_use_native:
                _emit_band_inplace_boxes(exact_hdr_entries, 251659000)
            if ftr_active and not ftr_use_native:
                _emit_band_inplace_boxes(exact_ftr_entries, 251659100)

    finally:
        if sched_iter is not None and hasattr(sched_iter, "close"):
            try:
                sched_iter.close()
            except Exception:
                pass
        for rem in sched_ctx.values():
            for k in ("ocr_input_img", "work_img", "rgb_img"):
                im = rem.get(k)
                if im is not None and hasattr(im, "close"):
                    try:
                        im.close()
                    except Exception:
                        pass
        sched_ctx.clear()
        if owned_ocr is not None:
            owned_ocr.close()
        plumber_pool.close()
        pdf_doc.close()

    stats.watermarks_removed = pre.meta.watermark_removed_count
    stats.elapsed_sec = round(time.perf_counter() - t0, 3)
    return doc, stats


__all__ = [
    "build_alternate_content_textbox",
    "build_anchored_image_drawing",
    "convert_exact",
]
