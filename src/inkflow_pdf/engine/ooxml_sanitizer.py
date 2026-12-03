"""Single-point OOXML metadata injection, CJK finalization, and Layer-1 Word-Crash sanitizer.

Every ``.docx`` emitted by InkFlow PDF (both Flowing and Exact modes) passes
through ``sanitize_and_finalize()`` before atomic commit to disk:
1. Injects native Word metadata from ``PreprocessMeta``:
   - Hidden per-page ``<w:bookmarkStart w:id="..." w:name="_page_N"/><w:bookmarkEnd w:id="..."/>``
     markers on each page's starting paragraph (with globally collision-free IDs).
   - Native ``w:hdr`` / ``w:ftr`` headers & footers with dynamic ``{ PAGE }`` fields
     (when ``options.hf_mode == HeaderFooterMode.NATIVE``).
   - ``Heading 1`` / ``Heading 2`` / ``Heading 3`` styles matched from ``meta.toc``.
   - External ``w:hyperlink`` elements + ``document.xml.rels`` relationships AND
     internal cross-page ``<w:hyperlink w:anchor="_page_N"/>`` links from ``meta.links``.
   - Per-page proximal ``word/comments.xml`` native Word review comments for
     ``meta.annotations`` (anchored by ``page_index`` & ``bbox``) and preservation blocks
     for missing ``meta.form_fields``.
2. Enforces global CJK typography & fake-space cleaning via ``apply_cjk_typography``.
3. Runs a full ZIP/OPC Layer-1 Word-Crash purification pass:
   - Complete root namespaces (``w``, ``wp``, ``a``, ``pic``, ``mc``, ``wps``, ``v``,
     ``r``, ``w14``, ``wp14``) and ``mc:Ignorable="w14 wp14"`` on ``word/document.xml``.
   - Strips all XML 1.0 illegal control characters & lone UTF-16 surrogates while
     preserving valid Astral CJK characters (``𠮷``, ``𠀀``) 100% intact.
   - Clamps every ``w:pgSz/@w:w`` and ``@w:h`` to ``[144, 31680]`` twips (0.1–22 in)
     and synchronizes ``w:orient="landscape"`` when ``w > h``.
   - Repairs every ``w:tbl``: removes 0-row tables, merges rows exceeding 63 logical
     columns down to ``<= 63`` without discarding text, clamps ``w:tblGrid``, and
     guarantees every ``w:tc`` ends with a ``<w:p>``.
   - Globally deduplicates & reindexes every ``wp:docPr/@id`` across document,
     headers, and footers to strictly unique positive integers.
   - Purges dangling internal ``.rels`` entries and dangling ``r:embed`` / ``r:id`` /
     ``r:link`` references (unwrapping broken hyperlinks cleanly to keep text).
   - Decodes every ``word/media/*`` raster image with Pillow and converts CMYK or
     non-sRGB images cleanly to sRGB PNG/JPEG.
4. Writes the sanitized package to ``output_tmp_path`` and verifies zero-exception
   reload via ``python-docx.Document(output_tmp_path)``.
"""

from __future__ import annotations

import copy
import io
import logging
from pathlib import Path
import posixpath
import re
from typing import Any
import unicodedata
import zipfile

import docx
from docx.document import Document as DocxDocument
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from docx.text.paragraph import Paragraph as DocxParagraph
from docx.text.run import Run as DocxRun
from lxml import etree
from PIL import Image

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode
from inkflow_pdf.engine.cjk_fonts import apply_cjk_typography_detailed
from inkflow_pdf.engine.ir import (
    BBox,
    HeaderFooterSpec,
    PreprocessMeta,
    SanitizeReport,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

logger = logging.getLogger(__name__)

# OOXML namespaces
NS_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_REL = "http://schemas.openxmlformats.org/package/2006/relationships"
NS_WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
NS_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS_PIC = "http://schemas.openxmlformats.org/drawingml/2006/picture"
NS_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
NS_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
NS_V = "urn:schemas-microsoft-com:vml"
NS_O = "urn:schemas-microsoft-com:office:office"
NS_W10 = "urn:schemas-microsoft-com:office:word"
NS_W14 = "http://schemas.microsoft.com/office/word/2010/wordml"
NS_WP14 = "http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

W = f"{{{NS_W}}}"
R = f"{{{NS_R}}}"
REL = f"{{{NS_REL}}}"
WP = f"{{{NS_WP}}}"
A = f"{{{NS_A}}}"
MC = f"{{{NS_MC}}}"
V = f"{{{NS_V}}}"

REQUIRED_DOCUMENT_NSMAP: dict[str, str] = {
    "w": NS_W,
    "r": NS_R,
    "wp": NS_WP,
    "a": NS_A,
    "pic": NS_PIC,
    "mc": NS_MC,
    "wps": NS_WPS,
    "v": NS_V,
    "o": NS_O,
    "w10": NS_W10,
    "w14": NS_W14,
    "wp14": NS_WP14,
}

WORD_MAX_TABLE_COLS = 63

# Illegal XML 1.0 chars (keeps \t=0x09, \n=0x0A, \r=0x0D and valid astral chars >= U+10000)
_RE_ILLEGAL_XML_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_RE_ILLEGAL_XML_ENTITY = re.compile(
    r"&#(?:0?[0-8]|1[12456789]|2[0-9]|3[01]|"
    r"x0*[0-8bBcCeEfF]|x0*1[0-9a-fA-F]|"
    r"x[dD][89a-fA-F][0-9a-fA-F]{2}|"
    r"x[fF]{3}[eEfF]);"
)
_ALLOWED_URI_SCHEMES = ("http://", "https://", "mailto:", "ftp://")

_ALIGN_MAP = {
    "left": WD_ALIGN_PARAGRAPH.LEFT,
    "center": WD_ALIGN_PARAGRAPH.CENTER,
    "right": WD_ALIGN_PARAGRAPH.RIGHT,
    "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
}

_RASTER_EXTS = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".gif", ".webp"}

# Bidirectional Windows <-> macOS CJK font fallback map for word/fontTable.xml (<w:altName>)
_CJK_FONT_ALT_NAMES: dict[str, str] = {
    "microsoft yahei": "PingFang SC",
    "微软雅黑": "PingFang SC",
    "simsun": "Songti SC",
    "宋体": "Songti SC",
    "simhei": "Heiti SC",
    "黑体": "Heiti SC",
    "kaiti": "Kaiti SC",
    "楷体": "Kaiti SC",
    "fangsong": "Kaiti SC",
    "仿宋": "Kaiti SC",
    "pingfang sc": "Microsoft YaHei",
    "songti sc": "SimSun",
    "heiti sc": "SimHei",
    "kaiti sc": "KaiTi",
}


def _lookup_cjk_alt_name(font_name: str) -> str | None:
    key = (font_name or "").strip().lower()
    return _CJK_FONT_ALT_NAMES.get(key)


def _sanitize_font_table_xml(
    font_table_root: etree._Element,
    content_roots: list[etree._Element],
) -> int:
    """Write bidirectional ``<w:altName>`` entries in ``word/fontTable.xml`` for CJK fonts."""
    updated = 0
    existing_by_lower: dict[str, etree._Element] = {}
    for font_el in font_table_root.findall(f"{W}font"):
        fname = (font_el.get(f"{W}name") or "").strip()
        if not fname:
            continue
        existing_by_lower[fname.lower()] = font_el
        alt_name = _lookup_cjk_alt_name(fname)
        if not alt_name:
            continue
        alt_el = font_el.find(f"{W}altName")
        if alt_el is None:
            alt_el = etree.Element(f"{W}altName")
            alt_el.set(f"{W}val", alt_name)
            # Per ECMA-376 CT_Font schema, w:altName must be the first child of w:font
            font_el.insert(0, alt_el)
            updated += 1
        elif not (alt_el.get(f"{W}val") or "").strip():
            alt_el.set(f"{W}val", alt_name)
            updated += 1

    # Collect CJK fonts referenced across document/styles/headers/footers and ensure entries exist
    referenced_fonts: list[str] = []
    seen_ref_lower: set[str] = set()
    for root in content_roots:
        for rf in root.findall(f".//{W}rFonts"):
            for attr in (f"{W}eastAsia", f"{W}ascii", f"{W}hAnsi", f"{W}cs"):
                val = (rf.get(attr) or "").strip()
                if val and val.lower() not in seen_ref_lower:
                    seen_ref_lower.add(val.lower())
                    referenced_fonts.append(val)

    for fname in referenced_fonts:
        low = fname.lower()
        if low in existing_by_lower:
            continue
        alt_name = _lookup_cjk_alt_name(fname)
        if not alt_name:
            continue
        font_el = etree.SubElement(font_table_root, f"{W}font")
        font_el.set(f"{W}name", fname)
        alt_el = etree.SubElement(font_el, f"{W}altName")
        alt_el.set(f"{W}val", alt_name)
        charset_el = etree.SubElement(font_el, f"{W}charset")
        charset_el.set(f"{W}val", "86")
        family_el = etree.SubElement(font_el, f"{W}family")
        family_el.set(f"{W}val", "auto")
        pitch_el = etree.SubElement(font_el, f"{W}pitch")
        pitch_el.set(f"{W}val", "variable")
        existing_by_lower[low] = font_el
        updated += 1

    return updated


def strip_invalid_xml_chars(text: str) -> tuple[str, int]:
    """Strip XML 1.0 illegal control chars, numeric entities, and lone UTF-16 surrogates.

    Valid Astral-plane characters (such as ``𠮷`` U+20BB7 and ``𠀀`` U+20000) are
    never affected.
    """
    if not text:
        return text, 0
    cleaned, n1 = _RE_ILLEGAL_XML_CHAR.subn("", text)
    cleaned, n2 = _RE_ILLEGAL_XML_ENTITY.subn("", cleaned)
    return cleaned, n1 + n2


def _normalize_match_text(text: str) -> str:
    norm = unicodedata.normalize("NFKC", text or "")
    return re.sub(r"\s+", "", norm)


def _iter_non_fallback_paragraphs(root: etree._Element) -> list[etree._Element]:
    """Collect all ``w:p`` elements in document order, strictly skipping ``<mc:Fallback>``."""
    out: list[etree._Element] = []

    def _walk(node: etree._Element) -> None:
        if node.tag == f"{MC}Fallback":
            return
        if node.tag == f"{W}p":
            out.append(node)
        for child in node:
            if isinstance(child.tag, str):
                _walk(child)

    _walk(root)
    return out


def _paragraph_own_text(p_elem: etree._Element) -> str:
    """Return text belonging directly to ``p_elem`` (skipping nested textbox paragraphs & Fallback)."""
    parts: list[str] = []

    def _walk(node: etree._Element) -> None:
        if node.tag == f"{MC}Fallback":
            return
        if node is not p_elem and node.tag == f"{W}p":
            return
        if node.tag == f"{W}t" and node.text:
            parts.append(node.text)
        elif node.tag == f"{W}tab":
            parts.append("\t")
        elif node.tag in (f"{W}br", f"{W}cr"):
            parts.append("\n")
        for ch in node:
            if isinstance(ch.tag, str):
                _walk(ch)

    _walk(p_elem)
    return "".join(parts)


# ---------------------------------------------------------------------------
# Per-Page Paragraph Indexing & Hidden _page_N Bookmark Injection
# ---------------------------------------------------------------------------


def _has_explicit_page_break_run(p_elem: etree._Element) -> bool:
    for br in p_elem.findall(f".//{W}br"):
        if (br.get(f"{W}type") or "").lower() == "page":
            return True
    return False


def _is_pure_page_break_paragraph(p_elem: etree._Element) -> bool:
    """Return True if ``p_elem`` is an explicit page-break separator paragraph with no content."""
    if not _has_explicit_page_break_run(p_elem):
        return False
    if p_elem.find(f".//{W}drawing") is not None or p_elem.find(f".//{MC}AlternateContent") is not None:
        return False
    return not _paragraph_own_text(p_elem).strip()


def _collect_paragraphs_by_page(doc: DocxDocument) -> dict[int, list[etree._Element]]:
    """Map 0-based output page indices to their body ``<w:p>`` elements across Flowing & Exact modes."""
    by_page: dict[int, list[etree._Element]] = {}
    body = doc.element.body
    if body is None:
        return by_page

    current_page = 0
    page_has_content = False

    for child in body:
        if child.tag == f"{W}p":
            ppr = child.find(f"{W}pPr")
            has_pb_before = ppr is not None and ppr.find(f"{W}pageBreakBefore") is not None
            if has_pb_before and page_has_content:
                current_page += 1
                page_has_content = False

            if _is_pure_page_break_paragraph(child):
                # Separator break between page k and page k+1
                if not page_has_content and current_page not in by_page:
                    by_page.setdefault(current_page, []).append(child)
                current_page += 1
                page_has_content = False
                continue

            by_page.setdefault(current_page, []).append(child)
            page_has_content = True

            has_sect_break = ppr is not None and ppr.find(f"{W}sectPr") is not None
            if has_sect_break or _has_explicit_page_break_run(child):
                current_page += 1
                page_has_content = False

        elif child.tag == f"{W}tbl":
            first_tc_p = child.find(f".//{W}tc/{W}p")
            if first_tc_p is not None:
                tc_ppr = first_tc_p.find(f"{W}pPr")
                if tc_ppr is not None and tc_ppr.find(f"{W}pageBreakBefore") is not None and page_has_content:
                    current_page += 1
                    page_has_content = False
                if not by_page.get(current_page):
                    by_page.setdefault(current_page, []).append(first_tc_p)
                page_has_content = True

    if not by_page and doc.paragraphs:
        by_page[0] = [doc.paragraphs[0]._p]

    return by_page


def _allocate_bookmark_id_start(doc: DocxDocument) -> int:
    """Return a globally unique starting integer ID above any existing bookmark/comment ID."""
    max_id = 10000
    if doc.element is not None:
        for tag in (
            f"{W}bookmarkStart",
            f"{W}bookmarkEnd",
            f"{W}commentRangeStart",
            f"{W}commentRangeEnd",
        ):
            for el in doc.element.iter(tag):
                raw = el.get(f"{W}id")
                if raw is not None:
                    try:
                        max_id = max(max_id, int(raw))
                    except ValueError:
                        pass
    return max_id + 1


def _insert_bookmark_on_paragraph(p_elem: etree._Element, bm_id: int, bm_name: str) -> None:
    """Insert ``<w:bookmarkStart/><w:bookmarkEnd/>`` immediately after ``<w:pPr>`` on ``p_elem``."""
    bm_start = OxmlElement("w:bookmarkStart")
    bm_start.set(qn("w:id"), str(bm_id))
    bm_start.set(qn("w:name"), bm_name)

    bm_end = OxmlElement("w:bookmarkEnd")
    bm_end.set(qn("w:id"), str(bm_id))

    ppr = p_elem.find(f"{W}pPr")
    insert_pos = (list(p_elem).index(ppr) + 1) if ppr is not None else 0
    p_elem.insert(insert_pos, bm_start)
    p_elem.insert(insert_pos + 1, bm_end)


def _inject_page_bookmarks(
    doc: DocxDocument,
    meta: PreprocessMeta,
    page_paragraphs: dict[int, list[etree._Element]],
) -> set[str]:
    """Inject ``_page_1 .. _page_N`` hidden bookmarks at the start of every page."""
    body = doc.element.body
    if body is None:
        return set()

    existing_names: set[str] = set()
    for bm in body.iter(f"{W}bookmarkStart"):
        nm = (bm.get(f"{W}name") or "").strip()
        if nm:
            existing_names.add(nm)

    if not page_paragraphs:
        p0 = doc.paragraphs[0]._p if doc.paragraphs else doc.add_paragraph()._p
        page_paragraphs[0] = [p0]

    max_page_from_doc = (max(page_paragraphs.keys()) + 1) if page_paragraphs else 1
    meta_geom_cnt = len(getattr(meta, "page_geometries", None) or [])
    meta_sel_cnt = len(getattr(meta, "selected_pages", None) or [])
    max_internal_tgt = 0
    for link in getattr(meta, "links", None) or []:
        t_pg = getattr(link, "target_page", None) if not isinstance(link, dict) else link.get("target_page")
        if t_pg is not None:
            try:
                max_internal_tgt = max(max_internal_tgt, int(t_pg) + 1)
            except (TypeError, ValueError):
                pass
        uri = str(getattr(link, "uri", "") if not isinstance(link, dict) else link.get("uri", "")).strip()
        m_bm = re.fullmatch(r"#_page_(\d+)", uri)
        if m_bm:
            max_internal_tgt = max(max_internal_tgt, int(m_bm.group(1)))

    total_pages = max(1, max_page_from_doc, meta_geom_cnt, meta_sel_cnt, max_internal_tgt)
    next_bm_id = _allocate_bookmark_id_start(doc)
    sorted_page_keys = sorted(page_paragraphs.keys())

    for page_idx in range(total_pages):
        bm_name = f"_page_{page_idx + 1}"
        if bm_name in existing_names:
            continue

        cands = page_paragraphs.get(page_idx)
        target_p: etree._Element | None = None
        if cands:
            target_p = cands[0]
        elif sorted_page_keys:
            prev_keys = [k for k in sorted_page_keys if k < page_idx]
            if prev_keys:
                target_p = page_paragraphs[prev_keys[-1]][-1]
            else:
                target_p = page_paragraphs[sorted_page_keys[0]][0]

        if target_p is not None:
            _insert_bookmark_on_paragraph(target_p, next_bm_id, bm_name)
            next_bm_id += 1
            existing_names.add(bm_name)

    return existing_names


# ---------------------------------------------------------------------------
# Stage 1: Native Word Metadata Injection (Headers/Footers, TOC, Links, Forms, Annots)
# ---------------------------------------------------------------------------


def _append_page_number_field(p_elem: etree._Element, size_pt: float = 9.0) -> None:
    """Inject a genuine Word ``{ PAGE }`` complex field into ``p_elem``."""
    half_pt = str(max(12, int(round(size_pt * 2.0))))

    def _make_rpr() -> etree._Element:
        rpr = OxmlElement("w:rPr")
        sz = OxmlElement("w:sz")
        sz.set(qn("w:val"), half_pt)
        sz_cs = OxmlElement("w:szCs")
        sz_cs.set(qn("w:val"), half_pt)
        rpr.append(sz)
        rpr.append(sz_cs)
        return rpr

    r_begin = OxmlElement("w:r")
    r_begin.append(_make_rpr())
    fc_begin = OxmlElement("w:fldChar")
    fc_begin.set(qn("w:fldCharType"), "begin")
    r_begin.append(fc_begin)
    p_elem.append(r_begin)

    r_instr = OxmlElement("w:r")
    r_instr.append(_make_rpr())
    instr = OxmlElement("w:instrText")
    instr.set(XML_SPACE, "preserve")
    instr.text = " PAGE "
    r_instr.append(instr)
    p_elem.append(r_instr)

    r_sep = OxmlElement("w:r")
    r_sep.append(_make_rpr())
    fc_sep = OxmlElement("w:fldChar")
    fc_sep.set(qn("w:fldCharType"), "separate")
    r_sep.append(fc_sep)
    p_elem.append(r_sep)

    r_val = OxmlElement("w:r")
    r_val.append(_make_rpr())
    t_val = OxmlElement("w:t")
    t_val.text = "1"
    r_val.append(t_val)
    p_elem.append(r_val)

    r_end = OxmlElement("w:r")
    r_end.append(_make_rpr())
    fc_end = OxmlElement("w:fldChar")
    fc_end.set(qn("w:fldCharType"), "end")
    r_end.append(fc_end)
    p_elem.append(r_end)


def _insert_ppr_element(
    p_elem: etree._Element,
    new_el: etree._Element,
    after_tags: set[str],
) -> None:
    """Insert a child element into ``<w:pPr>`` respecting ECMA-376 CT_PPr schema order."""
    ppr = p_elem.find(f"{W}pPr")
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        p_elem.insert(0, ppr)
    for old in list(ppr.findall(new_el.tag)):
        ppr.remove(old)
    for idx, ch in enumerate(ppr):
        if ch.tag in after_tags:
            ppr.insert(idx, new_el)
            return
    ppr.append(new_el)


def _attach_hf_right_tab(p_elem: etree._Element, printable_twips: int) -> None:
    tabs_el = OxmlElement("w:tabs")
    tab_el = OxmlElement("w:tab")
    tab_el.set(qn("w:val"), "right")
    tab_el.set(qn("w:pos"), str(max(1440, int(printable_twips))))
    tabs_el.append(tab_el)
    after_tabs = {
        f"{W}suppressAutoHyphens",
        f"{W}kinsoku",
        f"{W}wordWrap",
        f"{W}overflowPunct",
        f"{W}topLinePunct",
        f"{W}autoSpaceDE",
        f"{W}autoSpaceDN",
        f"{W}bidi",
        f"{W}adjustRightInd",
        f"{W}snapToGrid",
        f"{W}spacing",
        f"{W}ind",
        f"{W}contextualSpacing",
        f"{W}mirrorIndents",
        f"{W}suppressOverlap",
        f"{W}jc",
        f"{W}textDirection",
        f"{W}textAlignment",
        f"{W}textboxTightWrap",
        f"{W}outlineLvl",
        f"{W}divId",
        f"{W}cnfStyle",
        f"{W}rPr",
        f"{W}sectPr",
        f"{W}pPrChange",
    }
    _insert_ppr_element(p_elem, tabs_el, after_tabs)


def _attach_hf_bottom_border(p_elem: etree._Element) -> None:
    pbdr = OxmlElement("w:pBdr")
    bot = OxmlElement("w:bottom")
    bot.set(qn("w:val"), "single")
    bot.set(qn("w:sz"), "6")
    bot.set(qn("w:space"), "4")
    bot.set(qn("w:color"), "444444")
    pbdr.append(bot)
    after_pbdr = {
        f"{W}shd",
        f"{W}tabs",
        f"{W}suppressAutoHyphens",
        f"{W}kinsoku",
        f"{W}wordWrap",
        f"{W}overflowPunct",
        f"{W}topLinePunct",
        f"{W}autoSpaceDE",
        f"{W}autoSpaceDN",
        f"{W}bidi",
        f"{W}adjustRightInd",
        f"{W}snapToGrid",
        f"{W}spacing",
        f"{W}ind",
        f"{W}contextualSpacing",
        f"{W}mirrorIndents",
        f"{W}suppressOverlap",
        f"{W}jc",
        f"{W}textDirection",
        f"{W}textAlignment",
        f"{W}textboxTightWrap",
        f"{W}outlineLvl",
        f"{W}divId",
        f"{W}cnfStyle",
        f"{W}rPr",
        f"{W}sectPr",
        f"{W}pPrChange",
    }
    _insert_ppr_element(p_elem, pbdr, after_pbdr)


def _set_section_pgnum_start(section: Any, start_num: int) -> None:
    """Set ``<w:pgNumType w:start="..."/>`` on ``section._sectPr`` in CT_SectPr order."""
    sect_pr = section._sectPr
    for old in list(sect_pr.findall(f"{W}pgNumType")):
        sect_pr.remove(old)
    pg_num = OxmlElement("w:pgNumType")
    pg_num.set(qn("w:start"), str(max(1, int(start_num))))
    after_tags = {
        f"{W}cols",
        f"{W}formProt",
        f"{W}vAlign",
        f"{W}noEndnote",
        f"{W}titlePg",
        f"{W}textDirection",
        f"{W}bidi",
        f"{W}rtlGutter",
        f"{W}docGrid",
        f"{W}printerSettings",
        f"{W}sectPrChange",
    }
    for idx, ch in enumerate(sect_pr):
        if ch.tag in after_tags:
            sect_pr.insert(idx, pg_num)
            return
    sect_pr.append(pg_num)


def _emit_hf_segment(p: Any, segment: str, *, size_pt: float = 9.0) -> bool:
    """Emit ``segment`` replacing ``{PAGE}`` tokens with native Word ``{ PAGE }`` fields.

    Returns True if a ``{ PAGE }`` field was emitted.
    """
    if not segment:
        return False
    emitted_field = False
    parts = re.split(r"(\{PAGE\})", segment)
    for part in parts:
        if not part:
            continue
        if part == "{PAGE}":
            _append_page_number_field(p._p, size_pt=size_pt)
            emitted_field = True
        else:
            run = p.add_run(part)
            run.font.size = Pt(size_pt)
    return emitted_field


def _populate_hf_container(
    container: Any,
    text: str,
    alignment: str,
    *,
    include_page_field: bool,
    prefix: str = "",
    suffix: str = "",
    left_text: str = "",
    right_text: str = "",
    printable_twips: int = 9026,
    bottom_border: bool = False,
) -> bool:
    """Populate a python-docx header/footer container cleanly with optional ``{ PAGE }`` field & tab."""
    clean_text, _ = strip_invalid_xml_chars((text or "").strip())
    clean_left, _ = strip_invalid_xml_chars((left_text or "").strip())
    clean_right, _ = strip_invalid_xml_chars((right_text or "").strip())
    clean_pre, _ = strip_invalid_xml_chars(prefix or "")
    clean_suf, _ = strip_invalid_xml_chars(suffix or "")

    has_tab_pair = bool(clean_left or clean_right or ("\t" in clean_text))
    if not clean_text and not clean_left and not clean_right and not include_page_field:
        return False

    container.is_linked_to_previous = False
    p = container.paragraphs[0] if container.paragraphs else container.add_paragraph()
    for child in list(p._p):
        if child.tag != f"{W}pPr":
            p._p.remove(child)

    def _add_hf_run(s: str) -> None:
        if not s:
            return
        run = p.add_run(s)
        run.font.size = Pt(9.0)

    if has_tab_pair:
        p.alignment = WD_ALIGN_PARAGRAPH.LEFT
        _attach_hf_right_tab(p._p, printable_twips)
        if not clean_left and not clean_right and "\t" in clean_text:
            l_part, r_part = clean_text.split("\t", 1)
            clean_left, clean_right = l_part.strip(), r_part.strip()
        emitted_page = False
        if clean_left:
            emitted_page = _emit_hf_segment(p, clean_left, size_pt=9.0) or emitted_page
        tab_run = p.add_run("\t")
        tab_run.font.size = Pt(9.0)
        if clean_right:
            emitted_page = _emit_hf_segment(p, clean_right, size_pt=9.0) or emitted_page
        if include_page_field and not emitted_page:
            if clean_right:
                _add_hf_run("  ")
            if clean_pre:
                _add_hf_run(clean_pre)
            _append_page_number_field(p._p, size_pt=9.0)
            if clean_suf:
                _add_hf_run(clean_suf)
    else:
        p.alignment = _ALIGN_MAP.get((alignment or "center").lower(), WD_ALIGN_PARAGRAPH.CENTER)
        if "{PAGE}" in clean_text:
            _emit_hf_segment(p, clean_text, size_pt=9.0)
        elif include_page_field:
            if clean_text and not (clean_pre or clean_suf):
                m_num = re.search(r"(.*?)(?:\b\d+\b)(.*)", clean_text)
                if m_num:
                    _add_hf_run(m_num.group(1))
                    _append_page_number_field(p._p, size_pt=9.0)
                    _add_hf_run(m_num.group(2))
                    if bottom_border:
                        _attach_hf_bottom_border(p._p)
                    return True
            if clean_text:
                _add_hf_run(clean_text + "  ")
            if clean_pre:
                _add_hf_run(clean_pre)
            _append_page_number_field(p._p, size_pt=9.0)
            if clean_suf:
                _add_hf_run(clean_suf)
        else:
            _add_hf_run(clean_text)

    if bottom_border:
        _attach_hf_bottom_border(p._p)

    return True


def _resolve_header_footer_spec(meta: PreprocessMeta) -> HeaderFooterSpec:
    """Read frozen ``meta.header_footer`` with defensive compatibility for mock ``headers``/``footers``."""
    hf = getattr(meta, "header_footer", None)
    if isinstance(hf, HeaderFooterSpec) and (
        hf.has_header or hf.has_footer or hf.has_page_number
    ):
        return hf

    fallback = HeaderFooterSpec()
    raw_headers = getattr(meta, "headers", None)
    if isinstance(raw_headers, str) and raw_headers.strip():
        fallback.has_header = True
        fallback.header_text = raw_headers.strip()
    elif isinstance(raw_headers, (list, tuple)) and raw_headers:
        first_h = str(raw_headers[0] or "").strip()
        if first_h:
            fallback.has_header = True
            fallback.header_text = first_h

    raw_footers = getattr(meta, "footers", None)
    if isinstance(raw_footers, str) and raw_footers.strip():
        fallback.has_footer = True
        fallback.footer_text = raw_footers.strip()
    elif isinstance(raw_footers, (list, tuple)) and raw_footers:
        first_f = str(raw_footers[0] or "").strip()
        if first_f:
            fallback.has_footer = True
            fallback.footer_text = first_f
            if re.search(r"(?:页|page|\d+)", first_f, re.IGNORECASE):
                fallback.has_page_number = True
                fallback.page_number_in_footer = True
    return fallback


def _inject_headers_footers(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
    report: SanitizeReport,
) -> None:
    if options.hf_mode != HeaderFooterMode.NATIVE or not doc.sections:
        return
    hf = _resolve_header_footer_spec(meta)
    sec0 = doc.sections[0]

    if getattr(hf, "odd_even_different", False):
        doc.settings.odd_and_even_pages_header_footer = True
    if getattr(hf, "different_first_page", False):
        sec0.different_first_page_header_footer = True
    page_num_start = getattr(hf, "page_num_start", None)
    if page_num_start is not None and int(page_num_start) >= 1:
        _set_section_pgnum_start(sec0, int(page_num_start))

    w_tw = int(sec0.page_width.twips) if sec0.page_width else 11906
    ml_tw = int(sec0.left_margin.twips) if sec0.left_margin else 1440
    mr_tw = int(sec0.right_margin.twips) if sec0.right_margin else 1440
    printable_twips = max(1440, w_tw - ml_tw - mr_tw)
    has_rule = bool(getattr(hf, "has_header_rule", False))

    if hf.has_header or (hf.has_page_number and hf.page_number_in_header):
        if _populate_hf_container(
            sec0.header,
            hf.header_text,
            hf.header_alignment,
            include_page_field=bool(hf.has_page_number and hf.page_number_in_header),
            prefix=hf.page_number_prefix if hf.page_number_in_header else "",
            suffix=hf.page_number_suffix if hf.page_number_in_header else "",
            left_text=getattr(hf, "header_left", ""),
            right_text=getattr(hf, "header_right", ""),
            printable_twips=printable_twips,
            bottom_border=has_rule,
        ):
            report.headers_injected += 1

        if getattr(hf, "odd_even_different", False) and (
            getattr(hf, "even_header_text", "")
            or getattr(hf, "even_header_left", "")
            or getattr(hf, "even_header_right", "")
        ):
            _populate_hf_container(
                sec0.even_page_header,
                getattr(hf, "even_header_text", ""),
                hf.header_alignment,
                include_page_field=bool(hf.has_page_number and hf.page_number_in_header),
                prefix=hf.page_number_prefix if hf.page_number_in_header else "",
                suffix=hf.page_number_suffix if hf.page_number_in_header else "",
                left_text=getattr(hf, "even_header_left", ""),
                right_text=getattr(hf, "even_header_right", ""),
                printable_twips=printable_twips,
                bottom_border=has_rule,
            )

    if hf.has_footer or (hf.has_page_number and hf.page_number_in_footer):
        if _populate_hf_container(
            sec0.footer,
            hf.footer_text,
            hf.footer_alignment,
            include_page_field=bool(hf.has_page_number and hf.page_number_in_footer),
            prefix=hf.page_number_prefix if hf.page_number_in_footer else "",
            suffix=hf.page_number_suffix if hf.page_number_in_footer else "",
            left_text=getattr(hf, "footer_left", ""),
            right_text=getattr(hf, "footer_right", ""),
            printable_twips=printable_twips,
            bottom_border=False,
        ):
            report.footers_injected += 1

        if getattr(hf, "different_first_page", False):
            _populate_hf_container(
                sec0.first_page_footer,
                hf.footer_text,
                hf.footer_alignment,
                include_page_field=bool(hf.has_page_number and hf.page_number_in_footer),
                prefix=hf.page_number_prefix if hf.page_number_in_footer else "",
                suffix=hf.page_number_suffix if hf.page_number_in_footer else "",
                left_text=getattr(hf, "footer_left", ""),
                right_text=getattr(hf, "footer_right", ""),
                printable_twips=printable_twips,
                bottom_border=False,
            )

        if getattr(hf, "odd_even_different", False) and (
            getattr(hf, "even_footer_text", "")
            or getattr(hf, "even_footer_left", "")
            or getattr(hf, "even_footer_right", "")
        ):
            _populate_hf_container(
                sec0.even_page_footer,
                getattr(hf, "even_footer_text", ""),
                hf.footer_alignment,
                include_page_field=bool(hf.has_page_number and hf.page_number_in_footer),
                prefix=hf.page_number_prefix if hf.page_number_in_footer else "",
                suffix=hf.page_number_suffix if hf.page_number_in_footer else "",
                left_text=getattr(hf, "even_footer_left", ""),
                right_text=getattr(hf, "even_footer_right", ""),
                printable_twips=printable_twips,
                bottom_border=False,
            )


def _apply_heading_style_to_p(doc: DocxDocument, p_elem: etree._Element, level: int) -> None:
    lvl = max(1, min(3, int(level)))
    style_name = f"Heading {lvl}"
    style_id = f"Heading{lvl}"
    try:
        st = doc.styles[style_name]
        if getattr(st, "style_id", None):
            style_id = str(st.style_id)
    except KeyError:
        pass

    ppr = p_elem.find(f"{W}pPr")
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        p_elem.insert(0, ppr)

    pstyle = ppr.find(f"{W}pStyle")
    if pstyle is None:
        pstyle = OxmlElement("w:pStyle")
        ppr.insert(0, pstyle)
    pstyle.set(qn("w:val"), style_id)

    outline = ppr.find(f"{W}outlineLvl")
    if outline is None:
        outline = OxmlElement("w:outlineLvl")
        ppr.append(outline)
    outline.set(qn("w:val"), str(lvl - 1))


def _inject_toc_headings(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
    report: SanitizeReport,
) -> None:
    if not options.keep_toc:
        return
    toc_items = list(getattr(meta, "toc", None) or getattr(meta, "toc_items", None) or [])
    if not toc_items:
        return

    body = doc.element.body
    if body is None:
        return

    paragraphs = _iter_non_fallback_paragraphs(body)
    para_infos: list[tuple[etree._Element, str]] = []
    for p_el in paragraphs:
        anc = p_el.getparent()
        in_table = False
        while anc is not None and anc is not body:
            if anc.tag == f"{W}tc":
                in_table = True
                break
            anc = anc.getparent()
        if in_table:
            continue
        norm = _normalize_match_text(_paragraph_own_text(p_el))
        if norm:
            para_infos.append((p_el, norm))

    matched_p_ids: set[int] = set()
    for item in toc_items:
        raw_title = getattr(item, "title", "") if not isinstance(item, dict) else item.get("title", "")
        raw_level = getattr(item, "level", 1) if not isinstance(item, dict) else item.get("level", 1)
        norm_title = _normalize_match_text(str(raw_title or ""))
        if not norm_title:
            continue

        target_p: etree._Element | None = None
        for p_el, norm_p in para_infos:
            if id(p_el) in matched_p_ids:
                continue
            if norm_p == norm_title:
                target_p = p_el
                break

        if target_p is None and len(norm_title) >= 3:
            for p_el, norm_p in para_infos:
                if id(p_el) in matched_p_ids:
                    continue
                if len(norm_p) > max(90, len(norm_title) + 16):
                    continue
                if norm_title in norm_p and (len(norm_title) / len(norm_p)) >= 0.65:
                    target_p = p_el
                    break
                if norm_p in norm_title and len(norm_p) >= 4 and (len(norm_p) / len(norm_title)) >= 0.75:
                    target_p = p_el
                    break

        if target_p is not None:
            _apply_heading_style_to_p(doc, target_p, int(raw_level or 1))
            matched_p_ids.add(id(target_p))
            report.headings_applied += 1


def _style_hyperlink_run(r_elem: etree._Element) -> None:
    rpr = r_elem.find(f"{W}rPr")
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        r_elem.insert(0, rpr)
    col = rpr.find(f"{W}color")
    if col is None:
        col = OxmlElement("w:color")
        rpr.append(col)
    col.set(qn("w:val"), "0563C1")

    u_el = rpr.find(f"{W}u")
    if u_el is None:
        u_el = OxmlElement("w:u")
        rpr.append(u_el)
    u_el.set(qn("w:val"), "single")


def _build_hyperlink_elem(
    doc: DocxDocument,
    *,
    uri: str = "",
    internal_anchor: str = "",
) -> etree._Element:
    hl = OxmlElement("w:hyperlink")
    if internal_anchor:
        hl.set(qn("w:anchor"), internal_anchor)
    else:
        r_id = doc.part.relate_to(uri, RT.HYPERLINK, is_external=True)
        hl.set(qn("r:id"), r_id)
    hl.set(qn("w:history"), "1")
    return hl


def _wrap_anchor_in_paragraph_hyperlink(
    doc: DocxDocument,
    p_elem: etree._Element,
    anchor: str,
    uri: str = "",
    *,
    internal_anchor: str = "",
) -> bool:
    """Wrap matching ``anchor`` text inside ``p_elem`` with external or internal ``w:hyperlink``."""
    if not anchor or (not uri and not internal_anchor):
        return False
    direct_runs = [ch for ch in p_elem if ch.tag == f"{W}r"]
    if not direct_runs:
        return False

    # Case A: Single run contains the exact anchor substring -> split run cleanly
    for r_el in direct_runs:
        t_nodes = r_el.findall(f"{W}t")
        if len(t_nodes) != 1 or len([c for c in r_el if c.tag != f"{W}rPr"]) != 1:
            continue
        txt = t_nodes[0].text or ""
        idx = txt.find(anchor)
        if idx < 0:
            continue

        before = txt[:idx]
        mid = txt[idx : idx + len(anchor)]
        after = txt[idx + len(anchor) :]

        base_rpr = r_el.find(f"{W}rPr")
        pos = list(p_elem).index(r_el)
        p_elem.remove(r_el)

        def _make_run(seg: str) -> etree._Element:
            nr = OxmlElement("w:r")
            if base_rpr is not None:
                nr.append(copy.deepcopy(base_rpr))
            nt = OxmlElement("w:t")
            nt.text = seg
            if seg and (seg[0].isspace() or seg[-1].isspace()):
                nt.set(XML_SPACE, "preserve")
            nr.append(nt)
            return nr

        cursor = pos
        if before:
            p_elem.insert(cursor, _make_run(before))
            cursor += 1

        hl = _build_hyperlink_elem(doc, uri=uri, internal_anchor=internal_anchor)
        mid_r = _make_run(mid)
        _style_hyperlink_run(mid_r)
        hl.append(mid_r)
        p_elem.insert(cursor, hl)
        cursor += 1

        if after:
            p_elem.insert(cursor, _make_run(after))
        return True

    # Case B: Anchor spans across consecutive direct runs
    norm_anchor = _normalize_match_text(anchor)
    run_texts = ["".join(t.text or "" for t in r.findall(f"{W}t")) for r in direct_runs]
    combined = "".join(run_texts)
    if norm_anchor and norm_anchor in _normalize_match_text(combined):
        best_span: tuple[int, int] | None = None
        for i in range(len(direct_runs)):
            acc = ""
            for j in range(i, len(direct_runs)):
                acc += _normalize_match_text(run_texts[j])
                if norm_anchor in acc:
                    if best_span is None or (j - i) < (best_span[1] - best_span[0]):
                        best_span = (i, j)
                    break
        if best_span is not None:
            i0, i1 = best_span
            target_runs = direct_runs[i0 : i1 + 1]
            parent_children = list(p_elem)
            first_pos = parent_children.index(target_runs[0])
            hl = _build_hyperlink_elem(doc, uri=uri, internal_anchor=internal_anchor)
            for tr in target_runs:
                p_elem.remove(tr)
                _style_hyperlink_run(tr)
                hl.append(tr)
            p_elem.insert(first_pos, hl)
            return True

    return False


def _existing_hyperlink_uris(doc: DocxDocument) -> set[str]:
    uris: set[str] = set()
    body = doc.element.body
    if body is None:
        return uris
    rels = doc.part.rels
    for hl in body.iter(f"{W}hyperlink"):
        rid = hl.get(f"{R}id")
        if rid and rid in rels:
            rel = rels[rid]
            if getattr(rel, "is_external", False) and getattr(rel, "target_ref", ""):
                uris.add(str(rel.target_ref))
    return uris


def _paragraphs_for_source_page(
    page_idx: int,
    page_paragraphs: dict[int, list[etree._Element]],
    all_paragraphs: list[etree._Element],
) -> list[etree._Element]:
    """Return non-fallback paragraphs prioritized on ``page_idx`` first, then remaining document."""
    roots_on_page = page_paragraphs.get(page_idx, [])
    prioritized: list[etree._Element] = []
    seen_ids: set[int] = set()
    for p_root in roots_on_page:
        for p_el in _iter_non_fallback_paragraphs(p_root):
            if id(p_el) not in seen_ids:
                seen_ids.add(id(p_el))
                prioritized.append(p_el)
    for p_el in all_paragraphs:
        if id(p_el) not in seen_ids:
            prioritized.append(p_el)
    return prioritized


def _inject_hyperlinks(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
    report: SanitizeReport,
    *,
    page_paragraphs: dict[int, list[etree._Element]] | None = None,
    active_bookmarks: set[str] | None = None,
) -> None:
    if not options.keep_hyperlinks or not meta.links:
        return
    body = doc.element.body
    if body is None:
        return

    page_map = page_paragraphs if page_paragraphs is not None else {}
    bookmarks = active_bookmarks if active_bookmarks is not None else set()
    existing_uris = _existing_hyperlink_uris(doc)
    all_paragraphs = _iter_non_fallback_paragraphs(body)
    unmatched_external: list[tuple[str, str]] = []
    seen_ext_targets: set[str] = set()
    seen_int_keys: set[tuple[int, str, str]] = set()

    for link in meta.links:
        ltype = str(
            getattr(link, "link_type", "uri") if not isinstance(link, dict) else link.get("link_type", "uri")
        ).strip().lower()
        uri = str(getattr(link, "uri", "") if not isinstance(link, dict) else link.get("uri", "")).strip()
        anchor = str(
            getattr(link, "anchor_text", "") if not isinstance(link, dict) else link.get("anchor_text", "")
        ).strip()
        src_page = int(
            getattr(link, "page_index", 0) if not isinstance(link, dict) else link.get("page_index", 0)
        )
        tgt_page = (
            getattr(link, "target_page", None) if not isinstance(link, dict) else link.get("target_page", None)
        )

        # ---- Branch 1: Internal bookmark jump (#_page_N) ----
        if ltype == "internal" or uri.startswith("#"):
            bm_target = ""
            if uri.startswith("#") and len(uri) > 1:
                bm_target, _ = strip_invalid_xml_chars(uri[1:].strip())
            elif tgt_page is not None:
                try:
                    t_idx = int(tgt_page)
                    if t_idx >= 0:
                        bm_target = f"_page_{t_idx + 1}"
                except (TypeError, ValueError):
                    bm_target = ""

            anchor_clean, _ = strip_invalid_xml_chars(anchor)
            if not bm_target or not anchor_clean:
                continue
            if bookmarks and bm_target not in bookmarks:
                continue

            int_key = (src_page, anchor_clean, bm_target)
            if int_key in seen_int_keys:
                continue

            search_ps = _paragraphs_for_source_page(src_page, page_map, all_paragraphs)
            injected_int = False
            for p_el in search_ps:
                if _wrap_anchor_in_paragraph_hyperlink(
                    doc, p_el, anchor_clean, internal_anchor=bm_target
                ):
                    injected_int = True
                    break

            if injected_int:
                seen_int_keys.add(int_key)
                report.hyperlinks_injected += 1
            elif src_page in page_map and page_map[src_page]:
                # Fallback when synthetic PreprocessMeta link anchor isn't yet in page text
                seen_int_keys.add(int_key)
                host_p = doc.add_paragraph()
                hl = _build_hyperlink_elem(doc, internal_anchor=bm_target)
                r_el = OxmlElement("w:r")
                _style_hyperlink_run(r_el)
                t_el = OxmlElement("w:t")
                t_el.text = anchor_clean
                if anchor_clean[0].isspace() or anchor_clean[-1].isspace():
                    t_el.set(XML_SPACE, "preserve")
                r_el.append(t_el)
                hl.append(r_el)
                host_p._p.append(hl)
                # Place right after the last element on src_page so it stays on its own page
                last_src_p = page_map[src_page][-1]
                parent = last_src_p.getparent()
                if parent is body:
                    body.remove(host_p._p)
                    body.insert(list(body).index(last_src_p) + 1, host_p._p)
                    page_map[src_page].append(host_p._p)
                report.hyperlinks_injected += 1
            continue

        # ---- Branch 2: External URI hyperlink ----
        if ltype != "uri" or not uri:
            continue
        if not uri.lower().startswith(_ALLOWED_URI_SCHEMES):
            continue
        if uri in existing_uris or uri in seen_ext_targets:
            continue

        uri_clean, _ = strip_invalid_xml_chars(uri)
        anchor_clean, _ = strip_invalid_xml_chars(anchor)
        candidates = [c for c in (anchor_clean, uri_clean) if c]
        search_ps = _paragraphs_for_source_page(src_page, page_map, all_paragraphs)

        injected = False
        for cand in candidates:
            for p_el in search_ps:
                if _wrap_anchor_in_paragraph_hyperlink(doc, p_el, cand, uri=uri_clean):
                    injected = True
                    break
            if injected:
                break

        if injected:
            seen_ext_targets.add(uri_clean)
            existing_uris.add(uri_clean)
            report.hyperlinks_injected += 1
        else:
            seen_ext_targets.add(uri_clean)
            unmatched_external.append((anchor_clean or uri_clean, uri_clean))

    if unmatched_external:
        hdr_p = doc.add_paragraph()
        hdr_r = hdr_p.add_run("参考超链接")
        hdr_r.bold = True
        hdr_r.font.size = Pt(10.5)
        for label, uri_clean in unmatched_external:
            p = doc.add_paragraph()
            hl = _build_hyperlink_elem(doc, uri=uri_clean)
            r_el = OxmlElement("w:r")
            _style_hyperlink_run(r_el)
            t_el = OxmlElement("w:t")
            t_el.text = label
            if label and (label[0].isspace() or label[-1].isspace()):
                t_el.set(XML_SPACE, "preserve")
            r_el.append(t_el)
            hl.append(r_el)
            p._p.append(hl)
            report.hyperlinks_injected += 1


def _select_proximal_run_for_annotation(
    doc: DocxDocument,
    page_idx: int,
    bbox: BBox,
    page_paragraphs: dict[int, list[etree._Element]],
    meta: PreprocessMeta,
    fallback_order_idx: int = 0,
) -> tuple[DocxRun, etree._Element]:
    """Select (or create) a ``DocxRun`` on the paragraph nearest to ``(page_idx, bbox)``."""
    cands = page_paragraphs.get(page_idx)
    if not cands:
        sorted_keys = sorted(page_paragraphs.keys())
        if sorted_keys:
            nearest_k = min(sorted_keys, key=lambda k: abs(k - page_idx))
            cands = page_paragraphs[nearest_k]
    if not cands:
        p_new = doc.paragraphs[0] if doc.paragraphs else doc.add_paragraph()
        cands = [p_new._p]
        page_paragraphs[0] = cands

    geoms = getattr(meta, "page_geometries", None) or []
    page_h = float(geoms[page_idx].height_pt) if 0 <= page_idx < len(geoms) and geoms[page_idx].height_pt > 0 else 842.0
    has_y = bool(bbox and len(bbox) == 4 and (float(bbox[1]) > 0.0 or float(bbox[3]) > 0.0))
    ay = (float(bbox[1]) + float(bbox[3])) * 0.5 if has_y else -1.0

    # Filter out empty pure-break paragraphs when real content paragraphs exist on the page
    non_empty_cands = [
        p_el
        for p_el in cands
        if p_el.find(f"{W}r") is not None and not _is_pure_page_break_paragraph(p_el)
    ]
    pool = non_empty_cands if non_empty_cands else cands

    if len(pool) > 1:
        if ay >= 0.0:
            rel = max(0.0, min(1.0, ay / max(1.0, page_h)))
            p_pos = int(round(rel * (len(pool) - 1)))
        else:
            p_pos = min(fallback_order_idx, len(pool) - 1)
        target_p_el = pool[p_pos]
    else:
        target_p_el = pool[0]

    # Pick closest direct <w:r> child (in Exact mode, <wp:positionV>/<wp:posOffset> gives exact Y!)
    direct_runs = [
        ch
        for ch in target_p_el
        if ch.tag == f"{W}r" and ch.find(f"{W}commentReference") is None
    ]
    chosen_r_el: etree._Element | None = None
    if direct_runs:
        if ay >= 0.0 and len(direct_runs) > 1:
            best_dist = float("inf")
            for r_el in direct_runs:
                pos_v_off = r_el.find(f".//{WP}positionV/{WP}posOffset")
                if pos_v_off is not None and pos_v_off.text:
                    try:
                        ry_pt = int(pos_v_off.text) / 12700.0
                        dist = abs(ry_pt - ay)
                        if dist < best_dist:
                            best_dist = dist
                            chosen_r_el = r_el
                    except ValueError:
                        pass
        if chosen_r_el is None:
            chosen_r_el = direct_runs[min(fallback_order_idx, len(direct_runs) - 1)]

    p_proxy = DocxParagraph(target_p_el, doc._body)
    if chosen_r_el is None:
        return p_proxy.add_run(""), target_p_el
    return DocxRun(chosen_r_el, p_proxy), target_p_el


def _append_missing_forms_and_annotations(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
    report: SanitizeReport,
    *,
    page_paragraphs: dict[int, list[etree._Element]] | None = None,
) -> None:
    body = doc.element.body
    if body is None:
        return

    page_map = page_paragraphs if page_paragraphs is not None else _collect_paragraphs_by_page(doc)

    existing_parts = [
        _paragraph_own_text(p_el) for p_el in _iter_non_fallback_paragraphs(body)
    ]
    norm_existing = _normalize_match_text("\n".join(existing_parts))

    # 1. Missing AcroForm field values (skip redundant internal boolean checkbox flags)
    if options.keep_form_values and meta.form_fields:
        missing_forms: list[tuple[int, str, str]] = []
        seen_vals: set[str] = set()
        _bool_vals = {"yes", "no", "on", "off", "true", "false", "1", "0"}
        for ff in meta.form_fields:
            f_page = int(
                getattr(ff, "page_index", 0) if not isinstance(ff, dict) else ff.get("page_index", 0)
            )
            name = str(getattr(ff, "name", "") if not isinstance(ff, dict) else ff.get("name", "")).strip()
            val = str(getattr(ff, "value", "") if not isinstance(ff, dict) else ff.get("value", "")).strip()
            ftype = str(
                getattr(ff, "field_type", "text")
                if not isinstance(ff, dict)
                else ff.get("field_type", "text")
            ).strip().lower()
            val, _ = strip_invalid_xml_chars(val)
            name, _ = strip_invalid_xml_chars(name)
            if not val:
                continue
            if ftype == "checkbox" and val.lower() in _bool_vals:
                continue
            norm_val = _normalize_match_text(val)
            if not norm_val or norm_val in norm_existing or norm_val in seen_vals:
                continue
            seen_vals.add(norm_val)
            missing_forms.append((f_page, name, val))

        for f_page, fname, fval in missing_forms:
            p_item = doc.add_paragraph()
            line = f"{fname}：{fval}" if fname else fval
            r_item = p_item.add_run(line)
            r_item.font.size = Pt(10.0)
            # Keep form field on its corresponding page when possible
            if f_page in page_map and page_map[f_page]:
                last_p = page_map[f_page][-1]
                if last_p.getparent() is body and last_p is not p_item._p:
                    ppr_last = last_p.find(f"{W}pPr")
                    has_end_break = (
                        (ppr_last is not None and ppr_last.find(f"{W}sectPr") is not None)
                        or _has_explicit_page_break_run(last_p)
                    )
                    if not has_end_break:
                        body.remove(p_item._p)
                        body.insert(list(body).index(last_p) + 1, p_item._p)
                        page_map[f_page].append(p_item._p)
            report.forms_appended += 1
            norm_existing += _normalize_match_text(line)

    # 2. Missing PDF annotations / comments -> mount on corresponding page's proximal paragraph!
    if options.keep_annotations and meta.annotations:
        missing_annots: list[tuple[int, str, str, BBox]] = []
        seen_annots: set[str] = set()
        for ann in meta.annotations:
            page_i = int(getattr(ann, "page_index", 0) if not isinstance(ann, dict) else ann.get("page_index", 0))
            author = str(getattr(ann, "author", "") if not isinstance(ann, dict) else ann.get("author", "")).strip()
            content = str(getattr(ann, "content", "") if not isinstance(ann, dict) else ann.get("content", "")).strip()
            raw_bb = getattr(ann, "bbox", (0.0, 0.0, 0.0, 0.0)) if not isinstance(ann, dict) else ann.get("bbox", (0.0, 0.0, 0.0, 0.0))
            bb: BBox = (
                (float(raw_bb[0]), float(raw_bb[1]), float(raw_bb[2]), float(raw_bb[3]))
                if isinstance(raw_bb, (tuple, list)) and len(raw_bb) == 4
                else (0.0, 0.0, 0.0, 0.0)
            )
            author, _ = strip_invalid_xml_chars(author)
            content, _ = strip_invalid_xml_chars(content)
            if not content:
                continue
            norm_c = _normalize_match_text(content)
            if not norm_c or norm_c in norm_existing or norm_c in seen_annots:
                continue
            seen_annots.add(norm_c)
            missing_annots.append((page_i, author, content, bb))

        if missing_annots:
            can_native_comment = hasattr(doc, "add_comment")
            per_page_counter: dict[int, int] = {}

            for page_i, author, content, bb in missing_annots:
                local_idx = per_page_counter.get(page_i, 0)
                per_page_counter[page_i] = local_idx + 1

                if can_native_comment:
                    try:
                        target_run, _ = _select_proximal_run_for_annotation(
                            doc, page_i, bb, page_map, meta, fallback_order_idx=local_idx
                        )
                        doc.add_comment(
                            runs=[target_run],
                            text=content,
                            author=author or "PDF批注",
                        )
                        report.annotations_appended += 1
                        continue
                    except Exception as exc:
                        logger.debug("Native add_comment fallback to paragraph: %s", exc)

                p_item = doc.add_paragraph()
                prefix = f"[第 {page_i + 1} 页" + (f" · {author}] " if author else "] ")
                r_item = p_item.add_run(prefix + content)
                r_item.font.size = Pt(9.5)
                if page_i in page_map and page_map[page_i]:
                    last_p = page_map[page_i][-1]
                    if last_p.getparent() is body and last_p is not p_item._p:
                        body.remove(p_item._p)
                        body.insert(list(body).index(last_p) + 1, p_item._p)
                        page_map[page_i].append(p_item._p)
                report.annotations_appended += 1


def _preclean_doc_xml_text_nodes(doc: DocxDocument, report: SanitizeReport) -> None:
    """Strip illegal XML 1.0 chars from in-memory text nodes prior to ZIP serialization."""
    roots: list[etree._Element] = []
    if doc.element is not None:
        roots.append(doc.element)
    for sec in doc.sections:
        for attr in (
            "header",
            "footer",
            "first_page_header",
            "first_page_footer",
            "even_page_header",
            "even_page_footer",
        ):
            hf = getattr(sec, attr, None)
            if hf is not None and getattr(hf, "_element", None) is not None:
                roots.append(hf._element)

    for root in roots:
        for el in root.iter():
            if el.text:
                cleaned, cnt = strip_invalid_xml_chars(el.text)
                if cnt:
                    el.text = cleaned
                    report.invalid_xml_chars_stripped += cnt
            if el.tail:
                cleaned, cnt = strip_invalid_xml_chars(el.tail)
                if cnt:
                    el.tail = cleaned
                    report.invalid_xml_chars_stripped += cnt


# ---------------------------------------------------------------------------
# Stage 4: Layer-1 Full ZIP/OPC Word-Crash Sanitization & Auto-Repair
# ---------------------------------------------------------------------------


def _resolve_rels_path(part_name: str) -> str:
    if "/" not in part_name:
        return f"_rels/{part_name}.rels"
    directory, base = part_name.rsplit("/", 1)
    return f"{directory}/_rels/{base}.rels"


def _resolve_rel_target(rels_path: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    if rels_path == "_rels/.rels":
        base_dir = ""
    else:
        rels_dir = posixpath.dirname(rels_path)
        base_dir = posixpath.dirname(rels_dir)
    joined = posixpath.join(base_dir, target) if base_dir else target
    return posixpath.normpath(joined).lstrip("/")


def _ensure_document_root_namespaces(root: etree._Element) -> etree._Element:
    """Rebuild ``<w:document>`` root with complete required namespaces and ``mc:Ignorable="w14 wp14"``."""
    merged_nsmap: dict[str | None, str] = dict(root.nsmap)
    for prefix, uri in REQUIRED_DOCUMENT_NSMAP.items():
        merged_nsmap[prefix] = uri

    new_root = etree.Element(root.tag, nsmap=merged_nsmap)
    for k, v in root.attrib.items():
        new_root.set(k, v)
    new_root.set(f"{MC}Ignorable", "w14 wp14")
    for child in list(root):
        new_root.append(child)
    return new_root


def _clamp_section_pgsz(root: etree._Element, report: SanitizeReport) -> None:
    """Clamp every ``w:pgSz/@w:w`` and ``@w:h`` into ``[144, 31680]`` twips and fix ``w:orient``."""
    for pgsz in root.findall(f".//{W}pgSz"):
        w_val: int | None = None
        h_val: int | None = None
        for attr, default_twips in ((f"{W}w", 11906), (f"{W}h", 16838)):
            raw = pgsz.get(attr)
            clamped_needed = False
            try:
                val = int(raw) if raw is not None else default_twips
                if raw is None:
                    clamped_needed = True
            except ValueError:
                val = default_twips
                clamped_needed = True

            clamped = max(WORD_MIN_PAGE_TWIPS, min(WORD_MAX_PAGE_TWIPS, val))
            if clamped != val or clamped_needed:
                pgsz.set(attr, str(clamped))
                report.pgsz_clamped += 1
            if attr == f"{W}w":
                w_val = clamped
            else:
                h_val = clamped

        if w_val is not None and h_val is not None:
            if w_val > h_val:
                if (pgsz.get(f"{W}orient") or "").lower() != "landscape":
                    pgsz.set(f"{W}orient", "landscape")
            else:
                if f"{W}orient" in pgsz.attrib and pgsz.get(f"{W}orient") == "landscape":
                    del pgsz.attrib[f"{W}orient"]

        sect_pr = pgsz.getparent()
        if sect_pr is not None and w_val is not None and h_val is not None:
            pgmar = sect_pr.find(f"{W}pgMar")
            if pgmar is not None:
                for a1, a2, limit in (
                    (f"{W}left", f"{W}right", w_val),
                    (f"{W}top", f"{W}bottom", h_val),
                ):
                    try:
                        m1 = max(0, int(pgmar.get(a1, "0")))
                        m2 = max(0, int(pgmar.get(a2, "0")))
                    except ValueError:
                        continue
                    max_sum = max(0, limit - 288)
                    if m1 + m2 > max_sum and (m1 + m2) > 0:
                        scale = max_sum / float(m1 + m2)
                        pgmar.set(a1, str(int(m1 * scale)))
                        pgmar.set(a2, str(int(m2 * scale)))


def _cell_grid_span(tc: etree._Element) -> int:
    tc_pr = tc.find(f"{W}tcPr")
    if tc_pr is None:
        return 1
    gs = tc_pr.find(f"{W}gridSpan")
    if gs is None:
        return 1
    try:
        return max(1, int(gs.get(f"{W}val", "1")))
    except ValueError:
        return 1


def _set_cell_grid_span(tc: etree._Element, span: int) -> None:
    tc_pr = tc.find(f"{W}tcPr")
    if tc_pr is None:
        if span <= 1:
            return
        tc_pr = etree.Element(f"{W}tcPr")
        tc.insert(0, tc_pr)
    gs = tc_pr.find(f"{W}gridSpan")
    if span <= 1:
        if gs is not None:
            tc_pr.remove(gs)
        return
    if gs is None:
        gs = etree.SubElement(tc_pr, f"{W}gridSpan")
    gs.set(f"{W}val", str(span))


def _repair_tables(root: etree._Element, report: SanitizeReport) -> None:
    """Repair all ``w:tbl`` elements bottom-up: no 0-row tables, <=63 cols, every ``w:tc`` ends with ``w:p``."""
    for tbl in reversed(list(root.iter(f"{W}tbl"))):
        repaired_this_tbl = False

        for tr in list(tbl.findall(f"{W}tr")):
            if not tr.findall(f"{W}tc"):
                tbl.remove(tr)
                repaired_this_tbl = True

        rows = tbl.findall(f"{W}tr")
        if not rows:
            parent = tbl.getparent()
            if parent is not None:
                parent.remove(tbl)
            report.tables_repaired += 1
            continue

        for tr in rows:
            cells = tr.findall(f"{W}tc")
            used = 0
            last_kept_tc: etree._Element | None = None
            overflow_cells: list[etree._Element] = []

            for tc in cells:
                span = _cell_grid_span(tc)
                if used >= WORD_MAX_TABLE_COLS:
                    overflow_cells.append(tc)
                elif used + span > WORD_MAX_TABLE_COLS:
                    allowed = WORD_MAX_TABLE_COLS - used
                    _set_cell_grid_span(tc, allowed)
                    used = WORD_MAX_TABLE_COLS
                    last_kept_tc = tc
                    repaired_this_tbl = True
                else:
                    used += span
                    last_kept_tc = tc

            if overflow_cells and last_kept_tc is not None:
                repaired_this_tbl = True
                for extra_tc in overflow_cells:
                    for p_el in list(extra_tc.findall(f"{W}p")):
                        if _paragraph_own_text(p_el).strip():
                            extra_tc.remove(p_el)
                            last_kept_tc.append(p_el)
                    tr.remove(extra_tc)

        tbl_grid = tbl.find(f"{W}tblGrid")
        if tbl_grid is not None:
            gcols = tbl_grid.findall(f"{W}gridCol")
            if len(gcols) > WORD_MAX_TABLE_COLS:
                repaired_this_tbl = True
                extra_w = 0
                for gc_el in gcols[WORD_MAX_TABLE_COLS:]:
                    try:
                        extra_w += int(gc_el.get(f"{W}w", "0"))
                    except ValueError:
                        pass
                    tbl_grid.remove(gc_el)
                last_gc = gcols[WORD_MAX_TABLE_COLS - 1]
                try:
                    base_w = int(last_gc.get(f"{W}w", "0"))
                    if base_w + extra_w > 0:
                        last_gc.set(f"{W}w", str(base_w + extra_w))
                except ValueError:
                    pass

        for tr in tbl.findall(f"{W}tr"):
            for tc in tr.findall(f"{W}tc"):
                elem_children = [ch for ch in tc if isinstance(ch.tag, str)]
                if not elem_children or elem_children[-1].tag != f"{W}p":
                    etree.SubElement(tc, f"{W}p")
                    repaired_this_tbl = True

        if repaired_this_tbl:
            report.tables_repaired += 1


def _reindex_docpr_ids_global(
    content_roots: list[etree._Element],
    report: SanitizeReport,
) -> None:
    """Guarantee every ``wp:docPr/@id`` across document/headers/footers is a unique positive int."""
    seen: set[int] = set()
    all_docprs: list[etree._Element] = []
    for root in content_roots:
        all_docprs.extend(root.findall(f".//{WP}docPr"))

    used_valid: set[int] = set()
    for dp in all_docprs:
        raw = dp.get("id")
        try:
            val = int(raw) if raw is not None else -1
        except ValueError:
            val = -1
        if val > 0:
            used_valid.add(val)

    next_free = 1

    def _alloc_id() -> int:
        nonlocal next_free
        while next_free in used_valid or next_free in seen:
            next_free += 1
        val = next_free
        next_free += 1
        return val

    for dp in all_docprs:
        raw = dp.get("id")
        try:
            val = int(raw) if raw is not None else -1
        except ValueError:
            val = -1
        if val <= 0 or val in seen:
            new_id = _alloc_id()
            dp.set("id", str(new_id))
            if not (dp.get("name") or "").strip():
                dp.set("name", f"Object {new_id}")
            seen.add(new_id)
            report.docpr_ids_reindexed += 1
        else:
            seen.add(val)
            if not (dp.get("name") or "").strip():
                dp.set("name", f"Object {val}")


def _remove_enclosing_drawing_or_pict(el: etree._Element) -> bool:
    """Remove the nearest enclosing ``mc:AlternateContent``, ``w:drawing``, or ``w:pict``."""
    cur: etree._Element | None = el
    target: etree._Element | None = None
    while cur is not None:
        if cur.tag in (f"{MC}AlternateContent", f"{W}drawing", f"{W}pict"):
            target = cur
            if cur.tag == f"{MC}AlternateContent":
                break
        cur = cur.getparent()
    if target is not None and target.getparent() is not None:
        target.getparent().remove(target)
        return True
    return False


def _clean_dangling_rids_in_part(
    part_name: str,
    root: etree._Element,
    valid_rids: set[str],
    report: SanitizeReport,
) -> None:
    """Remove or unwrap any dangling ``r:embed``, ``r:link``, or ``r:id`` reference."""
    removed_nodes: set[int] = set()
    for el in list(root.iter()):
        if not isinstance(el.tag, str) or id(el) in removed_nodes or el.getparent() is None:
            continue
        for attr in (f"{R}embed", f"{R}link", f"{R}id"):
            rid = el.get(attr)
            if rid is None or rid in valid_rids:
                continue

            if el.tag == f"{W}hyperlink":
                parent = el.getparent()
                if parent is not None:
                    idx = list(parent).index(el)
                    for child in list(el):
                        el.remove(child)
                        parent.insert(idx, child)
                        idx += 1
                    parent.remove(el)
                    removed_nodes.add(id(el))
                    report.warnings.append(
                        f"已清理悬空超链接关系 {part_name} ({rid}) 并保留原文字"
                    )
                break
            if el.tag in (f"{W}headerReference", f"{W}footerReference"):
                parent = el.getparent()
                if parent is not None:
                    parent.remove(el)
                    removed_nodes.add(id(el))
                    report.warnings.append(f"已清理悬空页眉/页脚引用 {part_name} ({rid})")
                break
            if el.tag in (f"{A}blip", f"{V}imagedata"):
                if _remove_enclosing_drawing_or_pict(el):
                    removed_nodes.add(id(el))
                    report.warnings.append(f"已移除断链图片引用 {part_name} ({rid})")
                    break

            del el.attrib[attr]
            report.warnings.append(
                f"已清理悬空关系属性 {part_name} <{el.tag.split('}')[-1]}> ({rid})"
            )


def _sanitize_media_bytes(
    name: str,
    raw_bytes: bytes,
    report: SanitizeReport,
) -> bytes:
    """Ensure every raster media entry is Pillow-decodable and non-CMYK sRGB."""
    ext = Path(name).suffix.lower()
    if ext not in _RASTER_EXTS:
        return raw_bytes

    def _fallback_1x1() -> bytes:
        im = Image.new("RGB", (1, 1), (255, 255, 255))
        buf = io.BytesIO()
        fmt = "JPEG" if ext in (".jpg", ".jpeg") else "PNG"
        im.save(buf, format=fmt)
        return buf.getvalue()

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            w_px, h_px = img.size
            if w_px <= 0 or h_px <= 0:
                report.warnings.append(f"替换无效零尺寸图片: {name}")
                return _fallback_1x1()

            orig_mode = (img.mode or "").upper()
            needs_convert = (
                "CMYK" in orig_mode
                or orig_mode not in ("RGB", "RGBA", "L", "1")
                or (ext in (".jpg", ".jpeg") and orig_mode not in ("RGB", "L"))
            )
            if not needs_convert:
                return raw_bytes

            if ext in (".jpg", ".jpeg"):
                if orig_mode in ("RGBA", "LA", "PA"):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    out_im = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    out_im = img.convert("RGB")
                buf = io.BytesIO()
                out_im.save(buf, format="JPEG", quality=92, subsampling=0)
            else:
                if orig_mode in ("RGBA", "LA", "PA"):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    out_im = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    out_im = img.convert("RGB")
                buf = io.BytesIO()
                fmt = (
                    "PNG"
                    if ext == ".png"
                    else ("BMP" if ext == ".bmp" else ("TIFF" if ext in (".tif", ".tiff") else "PNG"))
                )
                out_im.save(buf, format=fmt)

            report.cmyk_images_converted += 1
            return buf.getvalue()
    except Exception as exc:
        report.warnings.append(f"媒体图片解码失败已安全替换 ({name}): {exc}")
        return _fallback_1x1()


def sanitize_docx_bytes(
    raw_docx_bytes: bytes,
    report: SanitizeReport | None = None,
) -> bytes:
    """Execute full Layer-1 ZIP/OPC Word-Crash sanitization on raw ``.docx`` bytes."""
    rep = report if report is not None else SanitizeReport()
    entries: dict[str, bytes] = {}
    ordered_names: list[str] = []

    with zipfile.ZipFile(io.BytesIO(raw_docx_bytes), "r") as zin:
        for info in zin.infolist():
            ordered_names.append(info.filename)
            entries[info.filename] = zin.read(info.filename)

    all_entry_names = set(entries.keys())

    # 1. Decode & strip illegal XML 1.0 chars / lone surrogates across all .xml & .rels
    parsed_xml: dict[str, etree._Element] = {}
    strict_parser = etree.XMLParser(recover=False, huge_tree=True)
    recover_parser = etree.XMLParser(recover=True, huge_tree=True)

    for name in ordered_names:
        if not (name.endswith(".xml") or name.endswith(".rels")):
            continue
        raw = entries[name]
        try:
            text = raw.decode("utf-8", errors="surrogatepass")
        except Exception:
            text = raw.decode("utf-8", errors="replace")

        cleaned_text, stripped_cnt = strip_invalid_xml_chars(text)
        if stripped_cnt:
            rep.invalid_xml_chars_stripped += stripped_cnt
        cleaned_bytes = cleaned_text.encode("utf-8", errors="ignore")

        try:
            parsed_xml[name] = etree.fromstring(cleaned_bytes, parser=strict_parser)
        except etree.XMLSyntaxError as exc:
            rep.warnings.append(f"修复异常 XML 语法 ({name}): {exc}")
            recovered = etree.fromstring(cleaned_bytes, parser=recover_parser)
            if recovered is not None:
                parsed_xml[name] = recovered

    # 2. Sanitize media images (CMYK / abnormal modes -> sRGB, verify Pillow decode)
    for name in ordered_names:
        if name.startswith("word/media/") and not name.endswith("/"):
            entries[name] = _sanitize_media_bytes(name, entries[name], rep)

    # 3. Validate all .rels files and purge internal relationships pointing to missing files
    valid_rids_by_rels: dict[str, set[str]] = {}
    for name, rels_root in parsed_xml.items():
        if not name.endswith(".rels"):
            continue
        valid_ids: set[str] = set()
        for rel_el in list(rels_root.findall(f"{REL}Relationship")):
            rid = (rel_el.get("Id") or "").strip()
            target = rel_el.get("Target", "")
            tmode = rel_el.get("TargetMode", "Internal")
            if not rid:
                rels_root.remove(rel_el)
                rep.warnings.append(f"移除无 Id 关系项: {name}")
                continue
            if tmode != "External":
                target_clean = target.split("#", 1)[0]
                if target_clean:
                    resolved = _resolve_rel_target(name, target_clean)
                    if resolved not in all_entry_names:
                        rels_root.remove(rel_el)
                        rep.warnings.append(f"移除缺失目标内部关系 {name} ({rid} -> {resolved})")
                        continue
            valid_ids.add(rid)
        valid_rids_by_rels[name] = valid_ids

    # 4. Enforce word/document.xml root namespaces + mc:Ignorable="w14 wp14"
    if "word/document.xml" in parsed_xml:
        parsed_xml["word/document.xml"] = _ensure_document_root_namespaces(
            parsed_xml["word/document.xml"]
        )

    # 5. Repair page sizes, tables, docPr IDs, and dangling rIds across content parts
    content_part_names = [
        n
        for n in ordered_names
        if n in parsed_xml
        and (n == "word/document.xml" or re.fullmatch(r"word/(header|footer)\d*\.xml", n))
    ]
    for part_name in content_part_names:
        root = parsed_xml[part_name]
        if part_name == "word/document.xml":
            _clamp_section_pgsz(root, rep)
        _repair_tables(root, rep)
        rels_path = _resolve_rels_path(part_name)
        valid_rids = valid_rids_by_rels.get(rels_path, set())
        _clean_dangling_rids_in_part(part_name, root, valid_rids, rep)

    _reindex_docpr_ids_global([parsed_xml[n] for n in content_part_names], rep)

    # 5b. Enforce bidirectional Windows <-> macOS <w:altName> entries in word/fontTable.xml
    if "word/fontTable.xml" in parsed_xml:
        font_ref_roots = [parsed_xml[n] for n in content_part_names]
        if "word/styles.xml" in parsed_xml:
            font_ref_roots.append(parsed_xml["word/styles.xml"])
        _sanitize_font_table_xml(parsed_xml["word/fontTable.xml"], font_ref_roots)

    # 6. Reserialize modified XML parts and write clean ZIP archive
    for name, root in parsed_xml.items():
        entries[name] = etree.tostring(
            root,
            xml_declaration=True,
            encoding="UTF-8",
            standalone=True,
        )

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name in ordered_names:
            zout.writestr(name, entries[name])
    return out_buf.getvalue()


# ---------------------------------------------------------------------------
# Main Public Entry Point
# ---------------------------------------------------------------------------


def sanitize_and_finalize(
    doc: DocxDocument,
    meta: PreprocessMeta | None,
    options: ConvertOptions | None,
    output_tmp_path: Path | str,
) -> SanitizeReport:
    """Inject native metadata, enforce CJK typography, sanitize OOXML Layer-1, and save to disk."""
    report = SanitizeReport(ok=False, output_path=str(output_tmp_path))
    eff_meta = meta if meta is not None else PreprocessMeta()
    eff_opts = options if options is not None else ConvertOptions()
    out_path = Path(output_tmp_path)

    try:
        # 1. Core document properties
        if eff_meta.source_title:
            clean_title, cnt = strip_invalid_xml_chars(eff_meta.source_title)
            report.invalid_xml_chars_stripped += cnt
            if clean_title.strip():
                doc.core_properties.title = clean_title.strip()[:255]
        if eff_meta.source_author:
            clean_author, cnt = strip_invalid_xml_chars(eff_meta.source_author)
            report.invalid_xml_chars_stripped += cnt
            if clean_author.strip():
                doc.core_properties.author = clean_author.strip()[:255]

        # 2. Index pages, inject _page_N bookmarks, and inject native Word meta-structures
        page_paragraphs = _collect_paragraphs_by_page(doc)
        active_bookmarks = _inject_page_bookmarks(doc, eff_meta, page_paragraphs)
        _inject_headers_footers(doc, eff_meta, eff_opts, report)
        _inject_toc_headings(doc, eff_meta, eff_opts, report)
        _inject_hyperlinks(
            doc,
            eff_meta,
            eff_opts,
            report,
            page_paragraphs=page_paragraphs,
            active_bookmarks=active_bookmarks,
        )
        _append_missing_forms_and_annotations(
            doc,
            eff_meta,
            eff_opts,
            report,
            page_paragraphs=page_paragraphs,
        )

        # 3. Global CJK typography enforcement (covers body, tables, headers/footers, textboxes)
        cjk_warnings, runs_fixed, spaces_cleaned = apply_cjk_typography_detailed(
            doc,
            default_cjk_font=eff_opts.cjk_font,
        )
        report.cjk_runs_fixed += runs_fixed
        report.fake_spaces_cleaned += spaces_cleaned
        report.warnings.extend(cjk_warnings)

        # 4. Pre-clean illegal XML text nodes and serialize to memory
        _preclean_doc_xml_text_nodes(doc, report)
        raw_buf = io.BytesIO()
        doc.save(raw_buf)

        # 5. Run full Layer-1 ZIP/OPC sanitization pass
        sanitized_bytes = sanitize_docx_bytes(raw_buf.getvalue(), report=report)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(sanitized_bytes)

        # 6. Final reload self-check via python-docx
        reopened = docx.Document(str(out_path))
        _ = len(reopened.paragraphs)
        _ = len(reopened.tables)
        _ = len(reopened.sections)

        report.ok = True
        return report

    except Exception as exc:
        logger.exception("OOXML sanitization failed for %s", out_path)
        report.ok = False
        report.errors.append(f"OOXML 净化或自检失败: {exc}")
        return report


__all__ = [
    "REQUIRED_DOCUMENT_NSMAP",
    "sanitize_and_finalize",
    "sanitize_docx_bytes",
    "strip_invalid_xml_chars",
]
