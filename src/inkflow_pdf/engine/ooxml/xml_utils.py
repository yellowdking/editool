"""OOXML namespaces, fontTable cleaner, XML 1.0 control char stripper, and paragraph iterators."""

from __future__ import annotations

import logging

import re

import unicodedata

from docx.enum.text import WD_ALIGN_PARAGRAPH

from lxml import etree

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
