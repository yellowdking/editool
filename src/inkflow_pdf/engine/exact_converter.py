"""Exact-layout 1:1 visual fidelity PDF-to-Word conversion engine.

Produces Word 2016 / 365 / WPS-compliant ``.docx`` documents that preserve exact
page dimensions, orientations, sections, positioned textboxes, tables, and images:
- Per-page ``w:sectPr`` sizing (clamped to <= 22 in / 31680 twips) & landscape flags.
- Positioned textboxes strictly wrapped in Word 2016/WPS ``<mc:AlternateContent>``
  (DrawingML ``<mc:Choice Requires="wps">`` + lightweight VML ``<mc:Fallback>``)
  with globally unique positive integer ``wp:docPr/@id``.
- Strict prohibition against nesting tables or floating images inside textboxes:
  tables are emitted as top-level fixed-layout ``w:tbl`` containers (``w:tblLayout
  w:type="fixed"`` + ``w:tblpPr`` positioning), and images use normative
  ``<wp:anchor>`` elements with CMYK/SMask normalized to sRGB PNG.
- Full support for scanned/garbled/forced-OCR pages via ``OCRBackend`` (with
  high-resolution page-image fallback when offline OCR is unavailable), plus
  per-page cooperative ``cancel_event`` checks and ``on_progress`` reporting.
"""

from __future__ import annotations

import gc
import inspect
import io
import logging
import re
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
from PIL import Image
import pymupdf

from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    HeaderFooterMode,
    OCRMode,
    PageAnalysis,
    PageType,
)
from inkflow_pdf.engine.cjk_fonts import (
    astral_cjk_font_for_text,
    clean_cjk_fake_spaces,
    contains_astral_cjk,
    contains_cjk,
    map_pdf_font,
    set_run_fonts,
)
from inkflow_pdf.engine.ir import (
    BBox,
    ConvertStats,
    EnhancedCell,
    EnhancedTable,
    PageGeometry,
    PreprocessedDoc,
    RasterizedRegion,
    WORD_MAX_PAGE_PT,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)
from inkflow_pdf.engine.ocr.base import OCRBackend, OCRPageResult

logger = logging.getLogger(__name__)

# Unit conversions
PT_TO_EMU = 12700
PT_TO_TWIPS = 20
WORD_MAX_TABLE_COLS = 63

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


def _rgb_int_to_hex(color_int: int) -> str | None:
    """Convert PyMuPDF integer sRGB color (0xRRGGBB) to 6-char hex string."""
    if color_int is None:
        return None
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    if r == 0 and g == 0 and b == 0:
        return None
    return f"{r:02X}{g:02X}{b:02X}"


class _DocPrCounter:
    """Monotonically increasing positive integer ID generator for ``wp:docPr/@id``."""

    def __init__(self, start: int = 1) -> None:
        self._value = max(1, int(start))

    def next(self) -> int:
        val = self._value
        self._value += 1
        return val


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

    # Keep reasonable margins so native headers/footers have room without crushing content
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


def _add_page_break_paragraph(doc: DocxDocument) -> None:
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


# ---------------------------------------------------------------------------
# Word 2016/WPS <mc:AlternateContent> Positioned Textbox Builder
# ---------------------------------------------------------------------------


def _build_styled_paragraph_elem(
    spans: list[dict[str, Any]],
    *,
    prefer_cjk: str = "",
    alignment: str = "left",
    line_spacing_pt: float | None = None,
) -> etree._Element:
    """Build a clean ``<w:p>`` element containing styled ``<w:r>`` runs (never tables/drawings)."""
    p_el = etree.Element(f"{{{NS_W}}}p")
    p_pr = etree.SubElement(p_el, f"{{{NS_W}}}pPr")

    spacing = etree.SubElement(p_pr, f"{{{NS_W}}}spacing")
    spacing.set(f"{{{NS_W}}}before", "0")
    spacing.set(f"{{{NS_W}}}after", "0")
    if line_spacing_pt and line_spacing_pt >= 6.0:
        spacing.set(f"{{{NS_W}}}line", str(max(120, int(round(line_spacing_pt * PT_TO_TWIPS)))))
        spacing.set(f"{{{NS_W}}}lineRule", "atLeast")

    if alignment in ("center", "right", "both", "justify"):
        jc = etree.SubElement(p_pr, f"{{{NS_W}}}jc")
        jc.set(f"{{{NS_W}}}val", "both" if alignment == "justify" else alignment)

    for sp in spans:
        raw_txt = _clean_xml_text(str(sp.get("text", "")))
        txt = clean_cjk_fake_spaces(raw_txt)
        if not txt:
            continue

        r_el = etree.SubElement(p_el, f"{{{NS_W}}}r")
        r_pr = etree.SubElement(r_el, f"{{{NS_W}}}rPr")

        font_hint = str(sp.get("font", "") or "")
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

        if sp.get("bold"):
            etree.SubElement(r_pr, f"{{{NS_W}}}b")
            etree.SubElement(r_pr, f"{{{NS_W}}}bCs")
        if sp.get("italic"):
            etree.SubElement(r_pr, f"{{{NS_W}}}i")
            etree.SubElement(r_pr, f"{{{NS_W}}}iCs")

        color_hex = sp.get("color_hex")
        if color_hex and re.fullmatch(r"[0-9A-Fa-f]{6}", str(color_hex)):
            col_el = etree.SubElement(r_pr, f"{{{NS_W}}}color")
            col_el.set(f"{{{NS_W}}}val", str(color_hex).upper())

        size_pt = float(sp.get("size_pt", 10.5) or 10.5)
        half_pt = max(10, min(288, int(round(size_pt * 2.0))))
        sz = etree.SubElement(r_pr, f"{{{NS_W}}}sz")
        sz.set(f"{{{NS_W}}}val", str(half_pt))
        sz_cs = etree.SubElement(r_pr, f"{{{NS_W}}}szCs")
        sz_cs.set(f"{{{NS_W}}}val", str(half_pt))

        if sp.get("underline"):
            u_el = etree.SubElement(r_pr, f"{{{NS_W}}}u")
            u_el.set(f"{{{NS_W}}}val", "single")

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
    paragraphs: list[list[dict[str, Any]]],
    docpr_id: int,
    z_order: int = 251658240,
    prefer_cjk: str = "",
    page_w_pt: float = 595.28,
    page_h_pt: float = 841.89,
) -> etree._Element:
    """Create a Word 2016 / WPS compliant ``<mc:AlternateContent>`` positioned textbox.

    ``<mc:Choice Requires="wps">`` holds DrawingML ``w:drawing/wp:anchor/wps:wsp``.
    ``<mc:Fallback>`` holds a lightweight VML ``w:pict/v:shape/v:textbox``.
    Strictly contains only ``w:p`` paragraphs — never nested tables or drawings.
    """
    # Apply small width tolerance so Windows font metric substitution avoids unintended wrap
    safe_x = max(0.0, min(x_pt, max(0.0, page_w_pt - 8.0)))
    safe_y = max(0.0, min(y_pt, max(0.0, page_h_pt - 8.0)))
    padded_w = max(12.0, w_pt + max(6.0, w_pt * 0.05))
    safe_w = min(padded_w, max(12.0, page_w_pt - safe_x))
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
    for para_spans in paragraphs:
        p_el = _build_styled_paragraph_elem(para_spans, prefer_cjk=prefer_cjk)
        if p_el.find(f"{{{NS_W}}}r") is not None:
            txbx_content.append(p_el)
            line_txt = "".join(
                clean_cjk_fake_spaces(_clean_xml_text(str(s.get("text", ""))))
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
# Normative <wp:anchor> Positioned Image Builder + sRGB Normalization
# ---------------------------------------------------------------------------


def _normalize_image_to_srgb_png(img_bytes: bytes) -> tuple[bytes, int, int] | None:
    """Decode image bytes via Pillow, convert CMYK/Alpha safely to sRGB PNG, return bytes + px size."""
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            im.load()
            w, h = im.size
            if w <= 0 or h <= 0:
                return None
            # Composite alpha/transparency onto white background to prevent black SMask corners
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                out_im = Image.alpha_composite(bg, rgba).convert("RGB")
            elif im.mode != "RGB":
                out_im = im.convert("RGB")
            else:
                out_im = im.copy()
            buf = io.BytesIO()
            out_im.save(buf, format="PNG", optimize=False)
            return buf.getvalue(), w, h
    except Exception:
        return None


def _extract_pixmap_srgb_png(
    pdf_doc: pymupdf.Document,
    xref: int,
    smask: int = 0,
) -> tuple[bytes, int, int] | None:
    """Extract PDF image xref via MuPDF Pixmap so CMYK / Decode / SMask render without inversion."""
    pix = None
    mask_pix = None
    combined = None
    try:
        pix = pymupdf.Pixmap(pdf_doc, xref)
        # Convert non-RGB (CMYK, Gray, Indexed, Lab) through MuPDF color management
        if pix.colorspace is None or pix.colorspace.n != 3:
            rgb_pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            pix = rgb_pix

        if smask and smask > 0:
            try:
                mask_pix = pymupdf.Pixmap(pdf_doc, smask)
                if mask_pix.width == pix.width and mask_pix.height == pix.height:
                    if mask_pix.colorspace is not None and mask_pix.colorspace.n != 1:
                        mask_pix = pymupdf.Pixmap(pymupdf.csGRAY, mask_pix)
                    # Strip any existing alpha before attaching external SMask
                    if pix.alpha:
                        pix = pymupdf.Pixmap(pix, 0)
                    combined = pymupdf.Pixmap(pix, mask_pix)
                    pix = combined
            except Exception:
                pass

        mode = "RGBA" if pix.alpha else "RGB"
        pil_im = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
        if pil_im.mode == "RGBA":
            bg = Image.new("RGBA", pil_im.size, (255, 255, 255, 255))
            pil_im = Image.alpha_composite(bg, pil_im).convert("RGB")
        buf = io.BytesIO()
        pil_im.save(buf, format="PNG")
        return buf.getvalue(), pil_im.width, pil_im.height
    except Exception:
        try:
            raw = pdf_doc.extract_image(xref)
            if raw and raw.get("image"):
                return _normalize_image_to_srgb_png(raw["image"])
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
    png_bytes: bytes,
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
        r_id, _ = doc.part.get_or_add_image(io.BytesIO(png_bytes))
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
    page: pymupdf.Page,
    page_idx: int,
    options: ConvertOptions,
) -> list[EnhancedTable]:
    """Detect structured tables on a page using table_enhancer (with PyMuPDF fallback)."""
    if options.enhance_tables:
        try:
            from inkflow_pdf.engine.table_enhancer import detect_and_enhance_tables

            tables = detect_and_enhance_tables(pdf_bytes, page_idx, options)
            if tables:
                return tables
        except Exception as exc:
            logger.debug("table_enhancer fallback on page %d: %s", page_idx, exc)

    # Lightweight PyMuPDF lattice fallback
    found: list[EnhancedTable] = []
    try:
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
    """Emit a top-level ``w:tbl`` with ``w:tblLayout w:type="fixed"`` and exact positioning.

    Always appended directly under ``w:body`` (never inside a textbox), strictly
    clamped to <= 63 columns, with ``w:gridSpan`` / ``w:vMerge`` preserved and
    every ``w:tc`` guaranteed to end with ``<w:p>``. Returns the trailing compact
    anchor paragraph appended after the table, or ``None`` if the table is empty.
    """
    n_rows = max(0, int(table.rows))
    n_cols = max(0, min(WORD_MAX_TABLE_COLS, int(table.cols)))
    if n_rows == 0 or n_cols == 0:
        return None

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

    # Independent page-anchored table positioning (valid ISO 29500-1 top-level container)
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

    # Borders
    borders = etree.SubElement(tbl_pr, f"{{{NS_W}}}tblBorders")
    if table.is_three_line:
        for side, val, sz in (
            ("top", "single", "12"),
            ("bottom", "single", "12"),
            ("left", "none", "0"),
            ("right", "none", "0"),
            ("insideH", "none", "0"),
            ("insideV", "none", "0"),
        ):
            b_el = etree.SubElement(borders, f"{{{NS_W}}}{side}")
            b_el.set(f"{{{NS_W}}}val", val)
            if val != "none":
                b_el.set(f"{{{NS_W}}}sz", sz)
                b_el.set(f"{{{NS_W}}}space", "0")
                b_el.set(f"{{{NS_W}}}color", "333333")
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

    # Cell padding
    cell_mar = etree.SubElement(tbl_pr, f"{{{NS_W}}}tblCellMar")
    for side, pad in (("top", "40"), ("bottom", "40"), ("left", "72"), ("right", "72")):
        m_el = etree.SubElement(cell_mar, f"{{{NS_W}}}{side}")
        m_el.set(f"{{{NS_W}}}w", pad)
        m_el.set(f"{{{NS_W}}}type", "dxa")

    # Grid columns
    tbl_grid = etree.SubElement(tbl_el, f"{{{NS_W}}}tblGrid")
    for cw in col_twips:
        gc_el = etree.SubElement(tbl_grid, f"{{{NS_W}}}gridCol")
        gc_el.set(f"{{{NS_W}}}w", str(cw))

    # Index cells by (row, col)
    cell_map: dict[tuple[int, int], EnhancedCell] = {}
    for cell in table.cells:
        if 0 <= cell.row < n_rows and 0 <= cell.col < n_cols:
            cell_map[(cell.row, cell.col)] = cell

    # Track active vertical merges: col -> remaining rows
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
        if r_i == 0 and table.has_header_row:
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
                # Match horizontal span of vMerge origin if present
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

            # Three-line table header bottom rule
            if table.is_three_line and r_i == 0:
                tc_b = etree.SubElement(tc_pr, f"{{{NS_W}}}tcBorders")
                bot = etree.SubElement(tc_b, f"{{{NS_W}}}bottom")
                bot.set(f"{{{NS_W}}}val", "single")
                bot.set(f"{{{NS_W}}}sz", "6")
                bot.set(f"{{{NS_W}}}space", "0")
                bot.set(f"{{{NS_W}}}color", "333333")

            if cell is not None and cell.bg_color:
                bg_hex = str(cell.bg_color).lstrip("#").upper()
                if re.fullmatch(r"[0-9A-Fa-f]{6}", bg_hex):
                    shd = etree.SubElement(tc_pr, f"{{{NS_W}}}shd")
                    shd.set(f"{{{NS_W}}}val", "clear")
                    shd.set(f"{{{NS_W}}}color", "auto")
                    shd.set(f"{{{NS_W}}}fill", bg_hex)

            cell_text = "" if is_v_cont else (cell.text if cell is not None else "")
            lines = cell_text.splitlines() if cell_text else [""]
            for line_str in lines:
                span_dict = {
                    "text": line_str,
                    "size_pt": cell.font_size_pt if cell is not None else 9.5,
                    "bold": bool(cell.bold) if cell is not None else (r_i == 0),
                }
                p_el = _build_styled_paragraph_elem(
                    [span_dict],
                    prefer_cjk=prefer_cjk,
                    alignment=cell.alignment if cell is not None else "left",
                )
                tc_el.append(p_el)

            # Guarantee last child of w:tc is ALWAYS <w:p>
            if len(tc_el) == 0 or tc_el[-1].tag != f"{{{NS_W}}}p":
                etree.SubElement(tc_el, f"{{{NS_W}}}p")

            c_i += cspan

    body = doc.element.body
    # Insert before trailing body sectPr if present
    sect_pr = body.find(f"{{{NS_W}}}sectPr")
    if sect_pr is not None:
        body.insert(list(body).index(sect_pr), tbl_el)
    else:
        body.append(tbl_el)

    # Always follow table with a compact anchor paragraph so adjacent tables never fuse
    return _add_zero_height_anchor_paragraph(doc)


# ---------------------------------------------------------------------------
# Page Content Filtering, Column-Aware Reading Order & OCR Helper
# ---------------------------------------------------------------------------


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
        return sorted(blocks, key=lambda b: (round(b["bbox"][1], 1), round(b["bbox"][0], 1)))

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

    # Detect genuine two-column band (at least 2 blocks in both left & right with vertical overlap)
    if len(left_col) >= 2 and len(right_col) >= 2:
        left_y0 = min(b["bbox"][1] for b in left_col)
        left_y1 = max(b["bbox"][3] for b in left_col)
        right_y0 = min(b["bbox"][1] for b in right_col)
        right_y1 = max(b["bbox"][3] for b in right_col)
        overlap = min(left_y1, right_y1) - max(left_y0, right_y0)
        if overlap > 40.0:
            col_top = min(left_y0, right_y0)
            col_bot = max(left_y1, right_y1)
            top_full = sorted(
                [b for b in full_span if b["bbox"][3] <= col_top + 12.0],
                key=lambda b: (b["bbox"][1], b["bbox"][0]),
            )
            bot_full = sorted(
                [b for b in full_span if b["bbox"][1] >= col_bot - 12.0],
                key=lambda b: (b["bbox"][1], b["bbox"][0]),
            )
            mid_full = [b for b in full_span if b not in top_full and b not in bot_full]
            left_sorted = sorted(left_col, key=lambda b: (b["bbox"][1], b["bbox"][0]))
            right_sorted = sorted(right_col, key=lambda b: (b["bbox"][1], b["bbox"][0]))
            mid_sorted = sorted(mid_full, key=lambda b: (b["bbox"][1], b["bbox"][0]))
            return top_full + left_sorted + right_sorted + mid_sorted + bot_full

    return sorted(blocks, key=lambda b: (round(b["bbox"][1], 1), round(b["bbox"][0], 1)))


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
        if pa is not None and pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT):
            return False, False
        return False, False
    # OCRMode.AUTO
    if pa is None:
        return False, False
    if pa.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT):
        return True, False
    if pa.page_type == PageType.HYBRID_OCR:
        if pa.garbled_ratio > 0.03 or pa.visible_chars < 15:
            return True, False
        return False, True
    return False, False


def _render_page_rgb(page: pymupdf.Page, dpi: int) -> Image.Image:
    safe_dpi = max(120, min(300, int(dpi)))
    # Clamp rendered pixel dimensions so giant pages don't OOM
    rect = page.rect
    max_side_pt = max(rect.width, rect.height, 1.0)
    est_px = max_side_pt * (safe_dpi / 72.0)
    if est_px > 3200.0:
        safe_dpi = max(72, int(round(3200.0 * 72.0 / max_side_pt)))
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
) -> bool:
    img = _render_page_rgb(page, dpi=dpi)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return _attach_anchored_image(
        doc,
        anchor_p,
        buf.getvalue(),
        x_pt=0.0,
        y_pt=0.0,
        w_pt=eff_w_pt,
        h_pt=eff_h_pt,
        docpr_counter=docpr_counter,
        behind_doc=True,
        z_order=251657216,
        name=f"PageFallback_{page_idx + 1}",
    )


# ---------------------------------------------------------------------------
# Main Public Entry Point
# ---------------------------------------------------------------------------


def convert_exact(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr: OCRBackend | None,
    on_progress: Callable[..., Any] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[DocxDocument, ConvertStats]:
    """Convert a ``PreprocessedDoc`` to a 1:1 visual-fidelity Word ``Document``."""
    t0 = time.perf_counter()
    doc = docx.Document()
    stats = ConvertStats()
    docpr_counter = _DocPrCounter(start=1)
    ocr_unavailable_warned = False

    pdf_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    try:
        total_pages = len(pdf_doc)
        stats.total_pages = total_pages
        if total_pages == 0:
            stats.elapsed_sec = round(time.perf_counter() - t0, 3)
            return doc, stats

        # Map page analyses by position or page_index
        analyses_by_idx: dict[int, PageAnalysis] = {}
        for pos, pa in enumerate(pre.page_analyses or []):
            analyses_by_idx[pos] = pa

        geom_list = pre.meta.page_geometries or []
        hf_spec = pre.meta.header_footer
        prev_section_sig: tuple[int, int, bool] | None = None

        for page_idx in range(total_pages):
            if cancel_event is not None and cancel_event.is_set():
                stats.warnings.append("转换已取消")
                break

            page = pdf_doc[page_idx]
            pa = analyses_by_idx.get(page_idx)
            geom = geom_list[page_idx] if page_idx < len(geom_list) else None

            raw_w_pt = float(geom.width_pt) if geom is not None and geom.width_pt > 0 else float(page.rect.width)
            raw_h_pt = float(geom.height_pt) if geom is not None and geom.height_pt > 0 else float(page.rect.height)

            # Enforce <= 22 in (1584 pt) with proportional coordinate scaling if oversized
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
            sec_sig = (eff_w_twips, eff_h_twips, eff_land)

            if page_idx == 0:
                prev_section_sig = _configure_section_geometry(
                    doc.sections[0], eff_w_pt, eff_h_pt, geom
                )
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
                else:
                    _add_page_break_paragraph(doc)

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
                    if use_ocr and ocr is not None and ocr.is_available():
                        rgb_img = _render_page_rgb(page, dpi=options.dpi_ocr)
                        work_img = rgb_img
                        try:
                            from inkflow_pdf.engine.ocr.layout_rebuilder import deskew_image

                            deskewed_arr, angle = deskew_image(rgb_img)
                            if abs(angle) >= 0.5 and hasattr(deskewed_arr, "shape"):
                                work_img = Image.fromarray(deskewed_arr)
                        except Exception:
                            pass

                        ocr_res = _invoke_ocr_backend(ocr, work_img, options.ocr_lang)
                        if ocr_res.warnings:
                            stats.warnings.extend(ocr_res.warnings)

                        if not ocr_res.is_empty:
                            img_w = max(1, ocr_res.image_width or work_img.width)
                            img_h = max(1, ocr_res.image_height or work_img.height)
                            sx = eff_w_pt / float(img_w)
                            sy = eff_h_pt / float(img_h)

                            ocr_blocks: list[dict[str, Any]] = []
                            for line in ocr_res.lines:
                                txt = clean_cjk_fake_spaces(_clean_xml_text(line.text.strip()))
                                if not txt:
                                    continue
                                lx0 = max(0.0, line.bbox[0] * sx)
                                ly0 = max(0.0, line.bbox[1] * sy)
                                lx1 = min(eff_w_pt, line.bbox[2] * sx)
                                ly1 = min(eff_h_pt, line.bbox[3] * sy)
                                h_pt = max(8.0, ly1 - ly0)
                                est_fs = max(7.0, min(48.0, round(h_pt * 0.78, 1)))
                                ocr_blocks.append(
                                    {
                                        "bbox": (lx0, ly0, lx1, ly1),
                                        "lines": [[{"text": txt, "size_pt": est_fs}]],
                                    }
                                )

                            for b_i, blk in enumerate(
                                _sort_blocks_reading_order(ocr_blocks, eff_w_pt)
                            ):
                                bx0, by0, bx1, by1 = blk["bbox"]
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
                                )
                                run_el = OxmlElement("w:r")
                                run_el.append(tb)
                                anchor_p.append(run_el)

                            stats.ocr_pages += 1
                            stats.converted_pages += 1
                        else:
                            # OCR returned empty -> preserve visual fidelity via high-res page image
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
                            stats.warnings.append(
                                f"第 {page_idx + 1} 页 OCR 未检出文字，已保留高清页面图像。"
                            )
                        del rgb_img, work_img
                    else:
                        if use_ocr and not ocr_unavailable_warned:
                            reason = (
                                ocr.unavailable_reason()
                                if ocr is not None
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
                raster_bboxes: list[BBox] = []
                if options.keep_images:
                    for reg in pre.meta.rasterized_regions.get(page_idx, []):
                        norm = _normalize_image_to_srgb_png(reg.png_bytes)
                        if norm is None:
                            continue
                        png_b, _, _ = norm
                        rx0, ry0, rx1, ry1 = reg.bbox
                        ok = _attach_anchored_image(
                            doc,
                            anchor_p,
                            png_b,
                            x_pt=rx0 * coord_scale,
                            y_pt=ry0 * coord_scale,
                            w_pt=(rx1 - rx0) * coord_scale,
                            h_pt=(ry1 - ry0) * coord_scale,
                            docpr_counter=docpr_counter,
                            behind_doc=True,
                            z_order=251656192,
                            name=f"VectorRegion_P{page_idx + 1}",
                        )
                        if ok:
                            stats.images_embedded += 1
                            raster_bboxes.append(reg.bbox)

                # 3b. Extract and position PDF images (CMYK/SMask normalized to sRGB PNG)
                if options.keep_images and not is_hybrid_reuse:
                    smask_by_xref: dict[int, int] = {}
                    for img_tuple in page.get_images(full=True):
                        if len(img_tuple) >= 2:
                            smask_by_xref[int(img_tuple[0])] = int(img_tuple[1])

                    seen_img_keys: set[tuple[int, int, int, int, int]] = set()
                    page_area = max(1.0, page.rect.width * page.rect.height)
                    for info in page.get_image_info(xrefs=True):
                        xref = int(info.get("xref", 0) or 0)
                        ib = info.get("bbox")
                        if not ib or len(ib) != 4:
                            continue
                        ix0, iy0, ix1, iy1 = [float(v) for v in ib]
                        # Clip to visible page rect
                        cx0 = max(page.rect.x0, ix0)
                        cy0 = max(page.rect.y0, iy0)
                        cx1 = min(page.rect.x1, ix1)
                        cy1 = min(page.rect.y1, iy1)
                        iw, ih = cx1 - cx0, cy1 - cy0
                        if iw < 4.0 or ih < 4.0:
                            continue
                        # Skip images already covered by a rasterized dense-vector region
                        if any(_bbox_mostly_covered((cx0, cy0, cx1, cy1), rb) for rb in raster_bboxes):
                            continue
                        key = (xref, int(round(cx0)), int(round(cy0)), int(round(cx1)), int(round(cy1)))
                        if key in seen_img_keys:
                            continue
                        seen_img_keys.add(key)

                        extracted: tuple[bytes, int, int] | None = None
                        if xref > 0:
                            extracted = _extract_pixmap_srgb_png(
                                pdf_doc, xref, smask=smask_by_xref.get(xref, 0)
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
                                b_io = io.BytesIO()
                                pil_c.save(b_io, format="PNG")
                                extracted = (b_io.getvalue(), pil_c.width, pil_c.height)
                            except Exception:
                                extracted = None
                        if extracted is None:
                            continue

                        png_bytes, _, _ = extracted
                        behind = (iw * ih) / page_area > 0.65
                        ok = _attach_anchored_image(
                            doc,
                            anchor_p,
                            png_bytes,
                            x_pt=(cx0 - page.rect.x0) * coord_scale,
                            y_pt=(cy0 - page.rect.y0) * coord_scale,
                            w_pt=iw * coord_scale,
                            h_pt=ih * coord_scale,
                            docpr_counter=docpr_counter,
                            behind_doc=behind,
                            z_order=251657216,
                            name=f"Image_P{page_idx + 1}_{xref}",
                        )
                        if ok:
                            stats.images_embedded += 1

                # 3c. Detect tables on this page (sorted top-to-bottom for reading-order interleaving)
                page_tables = sorted(
                    _detect_page_tables_for_exact(pre.pdf_bytes, page, page_idx, options),
                    key=lambda t: (t.bbox[1], t.bbox[0]),
                )
                valid_tables = [t for t in page_tables if t.rows > 0 and t.cols > 0]
                table_bboxes: list[BBox] = [t.bbox for t in valid_tables]

                # 3d. Extract native text blocks strictly clipped to page.rect (zero outside-crop leakage)
                hf_exclude_bboxes: list[BBox] = []
                if options.hf_mode in (HeaderFooterMode.NATIVE, HeaderFooterMode.IGNORE):
                    hf_exclude_bboxes.extend(hf_spec.header_bboxes_by_page.get(page_idx, []))
                    hf_exclude_bboxes.extend(hf_spec.footer_bboxes_by_page.get(page_idx, []))

                text_flags = (
                    pymupdf.TEXT_PRESERVE_WHITESPACE
                    | pymupdf.TEXT_PRESERVE_LIGATURES
                    | pymupdf.TEXT_MEDIABOX_CLIP
                )
                text_dict = page.get_text("dict", clip=page.rect, flags=text_flags)
                raw_blocks = text_dict.get("blocks", [])

                positioned_blocks: list[dict[str, Any]] = []
                for blk in raw_blocks:
                    if blk.get("type", 0) != 0:
                        continue
                    lines_out: list[list[dict[str, Any]]] = []
                    lx0_min, ly0_min = float("inf"), float("inf")
                    lx1_max, ly1_max = 0.0, 0.0

                    for line in blk.get("lines", []):
                        lb = line.get("bbox")
                        if not lb or len(lb) != 4:
                            continue
                        lb_tuple: BBox = (float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3]))
                        # Filter out text inside emitted Word tables or stripped headers/footers
                        if table_bboxes and _bbox_center_in_any(lb_tuple, table_bboxes, pad=1.5):
                            continue
                        if hf_exclude_bboxes and _bbox_center_in_any(lb_tuple, hf_exclude_bboxes, pad=2.0):
                            continue

                        line_spans: list[dict[str, Any]] = []
                        for sp in line.get("spans", []):
                            raw_t = _clean_xml_text(str(sp.get("text", "")))
                            if not raw_t:
                                continue
                            flags = int(sp.get("flags", 0) or 0)
                            font_name = str(sp.get("font", "") or "")
                            is_bold = bool(flags & 16) or ("bold" in font_name.lower())
                            is_italic = bool(flags & 2) or (
                                "italic" in font_name.lower() or "oblique" in font_name.lower()
                            )
                            size_pt = max(5.0, float(sp.get("size", 10.5) or 10.5) * coord_scale)
                            color_hex = _rgb_int_to_hex(sp.get("color"))
                            line_spans.append(
                                {
                                    "text": raw_t,
                                    "font": font_name,
                                    "size_pt": size_pt,
                                    "bold": is_bold,
                                    "italic": is_italic,
                                    "color_hex": color_hex,
                                }
                            )
                        if line_spans and any(s["text"].strip() for s in line_spans):
                            lines_out.append(line_spans)
                            lx0_min = min(lx0_min, lb_tuple[0])
                            ly0_min = min(ly0_min, lb_tuple[1])
                            lx1_max = max(lx1_max, lb_tuple[2])
                            ly1_max = max(ly1_max, lb_tuple[3])

                    if lines_out and lx1_max > lx0_min and ly1_max > ly0_min:
                        positioned_blocks.append(
                            {
                                "bbox": (
                                    (lx0_min - page.rect.x0) * coord_scale,
                                    (ly0_min - page.rect.y0) * coord_scale,
                                    (lx1_max - page.rect.x0) * coord_scale,
                                    (ly1_max - page.rect.y0) * coord_scale,
                                ),
                                "lines": lines_out,
                            }
                        )

                ordered_blocks = _sort_blocks_reading_order(positioned_blocks, eff_w_pt)

                def _emit_tb_into(target_p: etree._Element, blk: dict[str, Any], idx_z: int) -> None:
                    bx0, by0, bx1, by1 = blk["bbox"]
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
                    )
                    run_el = OxmlElement("w:r")
                    run_el.append(alt_tb)
                    target_p.append(run_el)

                # 3e. Interleave textboxes and top-level fixed-layout tables in Y reading order
                # so both exact page visual coordinates AND XML text extraction order align 1:1.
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
                gc.collect()

            _emit_progress(
                on_progress,
                page_idx + 1,
                total_pages,
                "exact",
                f"已完成第 {page_idx + 1}/{total_pages} 页",
            )

    finally:
        pdf_doc.close()

    stats.watermarks_removed = pre.meta.watermark_removed_count
    stats.elapsed_sec = round(time.perf_counter() - t0, 3)
    return doc, stats


__all__ = [
    "build_alternate_content_textbox",
    "build_anchored_image_drawing",
    "convert_exact",
]
