"""CJK fake-space cleaner, astral Plane-2/3 run splitter, and Word EastAsia rFonts applier."""

from __future__ import annotations

import copy

import re

from typing import Any, Iterable

from docx.document import Document

from docx.oxml import OxmlElement

from docx.oxml.ns import qn

from lxml import etree

from .aliases import (
    DEFAULT_LATIN_FONT,
    DEFAULT_SERIF_LATIN_FONT,
    XML_SPACE,
    _ASTRAL_CJK_RE,
    _KNOWN_WINDOWS_LATIN_FONTS,
    _PROTECT_SPACE_SENTINEL,
    _RE_ASCII_CLOSE_PUNCT,
    _RE_CJK_CJK_SPACE,
    _RE_CJK_PUNCT_LEFT,
    _RE_CJK_PUNCT_RIGHT,
    _RE_EXEMPT_PREFIX_SPACES,
    _RE_OPEN_PUNCT_ASCII,
    _RE_PUNCT_PUNCT,
    _RE_STANDALONE_TWO_CHAR_HEADING,
    _SPACED_TWO_CHAR_HEADINGS,
    _normalize_prefer_cjk,
    astral_cjk_font_for_text,
    contains_astral_cjk,
    contains_cjk,
    has_subset_prefix,
    is_astral_cjk,
    is_cjk_char,
    map_pdf_font,
)

def clean_cjk_fake_spaces(text: str, *, preserve_toc_spaces: bool = False) -> str:
    """Remove artificial char-by-char spacing (1-2 spaces) between CJK characters & punctuation.

    Preserves:
    - Spaces between English/Latin words (``"Hello World"``)
    - Reasonable single spaces at CJK-Latin boundaries (``"使用 Python 开发"``)
    - Tabular numeric columns (``"12.50  34.80  99.00"``)
    - Official document subtitle/sign-off column separators (tabs or >= 3 consecutive spaces)
    - TOC / tab-separated lines containing ``\\t`` (and chapter/ordinal spaces when ``preserve_toc_spaces=True``)
    - Fullwidth ideographic paragraph indents (``"\\u3000\\u3000正文"``)
    - Astral CJK characters (``𠮷``, ``𠀀``)
    """
    if not text or "\t" in text:
        return text
    if " " not in text and "\u00a0" not in text and not any("\u2002" <= c <= "\u200a" for c in text):
        return text

    result = text
    protected = False
    if preserve_toc_spaces:
        m_two = _RE_STANDALONE_TWO_CHAR_HEADING.match(text)
        if m_two and (m_two.group(1) + m_two.group(2)) in _SPACED_TWO_CHAR_HEADINGS:
            return text
        for pat in _RE_EXEMPT_PREFIX_SPACES:
            updated = pat.sub(rf"\1\2{_PROTECT_SPACE_SENTINEL}", result)
            if updated != result:
                result = updated
                protected = True

    for _ in range(3):
        updated = _RE_CJK_CJK_SPACE.sub("", result)
        updated = _RE_CJK_PUNCT_LEFT.sub("", updated)
        updated = _RE_CJK_PUNCT_RIGHT.sub("", updated)
        updated = _RE_PUNCT_PUNCT.sub("", updated)
        updated = _RE_OPEN_PUNCT_ASCII.sub("", updated)
        updated = _RE_ASCII_CLOSE_PUNCT.sub("", updated)
        if updated == result:
            break
        result = updated

    if protected:
        result = result.replace(_PROTECT_SPACE_SENTINEL, " ")
    return result


def _ensure_rpr(r_elem: etree._Element) -> etree._Element:
    rpr = r_elem.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        r_elem.insert(0, rpr)
    return rpr


def set_run_fonts(
    r_elem: etree._Element,
    latin_font: str,
    cjk_font: str,
    cs_font: str | None = None,
) -> None:
    """Write explicit ``w:ascii``, ``w:hAnsi``, ``w:eastAsia``, ``w:cs`` onto a ``w:r``."""
    rpr = _ensure_rpr(r_elem)
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        # Per OOXML CT_RPr order, w:rFonts must come immediately after w:rStyle (if any)
        insert_idx = 0
        for idx, child in enumerate(rpr):
            if child.tag == qn("w:rStyle"):
                insert_idx = idx + 1
                break
        rpr.insert(insert_idx, rfonts)

    for theme_attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        attr_q = qn(theme_attr)
        if attr_q in rfonts.attrib:
            del rfonts.attrib[attr_q]

    rfonts.set(qn("w:ascii"), latin_font)
    rfonts.set(qn("w:hAnsi"), latin_font)
    rfonts.set(qn("w:eastAsia"), cjk_font)
    rfonts.set(qn("w:cs"), cs_font or latin_font)


def _set_rfonts_on_rpr(
    rpr: etree._Element,
    latin_font: str,
    cjk_font: str,
    cs_font: str | None = None,
) -> None:
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        insert_idx = 0
        for idx, child in enumerate(rpr):
            if child.tag == qn("w:rStyle"):
                insert_idx = idx + 1
                break
        rpr.insert(insert_idx, rfonts)

    for theme_attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        attr_q = qn(theme_attr)
        if attr_q in rfonts.attrib:
            del rfonts.attrib[attr_q]

    rfonts.set(qn("w:ascii"), latin_font)
    rfonts.set(qn("w:hAnsi"), latin_font)
    rfonts.set(qn("w:eastAsia"), cjk_font)
    rfonts.set(qn("w:cs"), cs_font or latin_font)


def _reset_styles_cjk_defaults(doc: Document, latin_font: str, cjk_font: str) -> None:
    """Reset Normal style, docDefaults, and Heading 1-3 styles with full 4-slot w:rFonts."""
    styles_elem = doc.styles.element

    # 1. docDefaults / rPrDefault / rPr
    doc_defaults = styles_elem.find(qn("w:docDefaults"))
    if doc_defaults is None:
        doc_defaults = OxmlElement("w:docDefaults")
        styles_elem.insert(0, doc_defaults)
    rpr_default = doc_defaults.find(qn("w:rPrDefault"))
    if rpr_default is None:
        rpr_default = OxmlElement("w:rPrDefault")
        doc_defaults.insert(0, rpr_default)
    default_rpr = rpr_default.find(qn("w:rPr"))
    if default_rpr is None:
        default_rpr = OxmlElement("w:rPr")
        rpr_default.append(default_rpr)
    _set_rfonts_on_rpr(default_rpr, latin_font, cjk_font)

    # 2. Normal style
    try:
        normal_style = doc.styles["Normal"]
        normal_rpr = normal_style.element.find(qn("w:rPr"))
        if normal_rpr is None:
            normal_rpr = OxmlElement("w:rPr")
            normal_style.element.append(normal_rpr)
        _set_rfonts_on_rpr(normal_rpr, latin_font, cjk_font)
    except KeyError:
        pass

    # 3. Heading 1-3 styles (ensure eastAsia is explicitly set so headings render cleanly)
    heading_cjk = "SimHei" if cjk_font == "SimSun" else cjk_font
    for h_name in ("Heading 1", "Heading 2", "Heading 3"):
        try:
            h_style = doc.styles[h_name]
            h_rpr = h_style.element.find(qn("w:rPr"))
            if h_rpr is None:
                h_rpr = OxmlElement("w:rPr")
                h_style.element.append(h_rpr)
            _set_rfonts_on_rpr(h_rpr, latin_font, heading_cjk)
        except KeyError:
            continue


def _ensure_xml_space_preserve(t_elem: etree._Element) -> None:
    text = t_elem.text or ""
    if text and (text[0].isspace() or text[-1].isspace()):
        t_elem.set(XML_SPACE, "preserve")


def _clean_paragraph_fake_spaces(p_elem: etree._Element) -> int:
    """Clean intra-run and adjacent cross-run CJK fake spaces inside a single ``w:p``."""
    # Exempt TOC / tab-stop paragraphs containing explicit w:tabs or w:tab elements
    ppr = p_elem.find(qn("w:pPr"))
    if ppr is not None and ppr.find(qn("w:tabs")) is not None:
        return 0
    if p_elem.find(f".//{qn('w:tab')}") is not None:
        return 0

    cleaned_count = 0
    # Only operate on direct runs (and runs directly inside w:hyperlink), never descending into nested txbxContent
    text_runs: list[etree._Element] = []
    for child in p_elem:
        if child.tag == qn("w:r"):
            text_runs.append(child)
        elif child.tag == qn("w:hyperlink"):
            for hchild in child:
                if hchild.tag == qn("w:r"):
                    text_runs.append(hchild)

    # Pass 1: intra-run cleaning
    for r_elem in text_runs:
        for t_elem in r_elem.findall(qn("w:t")):
            old = t_elem.text
            if not old:
                continue
            new = clean_cjk_fake_spaces(old)
            if new != old:
                cleaned_count += max(1, len(old) - len(new))
                t_elem.text = new
                _ensure_xml_space_preserve(t_elem)

    # Pass 2: cross-run boundary cleaning for adjacent sibling text runs inside the same container
    def _clean_sibling_runs(container: etree._Element) -> int:
        local_cleaned = 0
        children = list(container)
        prev_t: etree._Element | None = None
        for node in children:
            if node.tag != qn("w:r"):
                prev_t = None
                continue
            # If run contains break/tab/drawing/pict/field, break adjacency
            has_non_text = any(
                c.tag
                in (
                    qn("w:br"),
                    qn("w:tab"),
                    qn("w:cr"),
                    qn("w:drawing"),
                    qn("w:pict"),
                    qn("w:fldChar"),
                    qn("w:instrText"),
                )
                or c.tag.endswith("}AlternateContent")
                for c in node
            )
            t_nodes = node.findall(qn("w:t"))
            if has_non_text or not t_nodes:
                prev_t = None
                continue

            first_t = t_nodes[0]
            last_t = t_nodes[-1]
            if prev_t is not None and prev_t.text and first_t.text:
                a = prev_t.text
                b = first_t.text
                m_tail_all = re.search(r"([ \u00A0\u2002-\u200A]+)$", a)
                m_head_all = re.match(r"^([ \u00A0\u2002-\u200A]+)", b)
                tail_sp = m_tail_all.group(1) if m_tail_all else ""
                head_sp = m_head_all.group(1) if m_head_all else ""
                total_sp = len(tail_sp) + len(head_sp)
                a_core = a[: len(a) - len(tail_sp)] if tail_sp else a
                b_core = b[len(head_sp) :] if head_sp else b
                if (
                    1 <= total_sp <= 2
                    and a_core
                    and b_core
                    and "\t" not in a[-min(len(a), total_sp + 1) :]
                    and "\t" not in b[: min(len(b), total_sp + 1)]
                    and is_cjk_char(a_core[-1])
                    and is_cjk_char(b_core[0])
                ):
                    if tail_sp:
                        prev_t.text = a_core
                        _ensure_xml_space_preserve(prev_t)
                    if head_sp:
                        first_t.text = b_core
                        _ensure_xml_space_preserve(first_t)
                    local_cleaned += total_sp
            prev_t = last_t

        # Case C: lone 1-2 space run sandwiched between two CJK runs
        children = list(container)
        for i in range(1, len(children) - 1):
            mid = children[i]
            if mid.tag != qn("w:r"):
                continue
            mid_ts = mid.findall(qn("w:t"))
            if len(mid_ts) != 1 or len(list(mid)) > 2:
                continue
            mid_text = mid_ts[0].text or ""
            if not re.fullmatch(r"[ \u00A0\u2002-\u200A]{1,2}", mid_text):
                continue
            left = children[i - 1]
            right = children[i + 1]
            if left.tag != qn("w:r") or right.tag != qn("w:r"):
                continue
            left_ts = left.findall(qn("w:t"))
            right_ts = right.findall(qn("w:t"))
            if not left_ts or not right_ts:
                continue
            lt = left_ts[-1].text or ""
            rt = right_ts[0].text or ""
            if lt and rt and is_cjk_char(lt[-1]) and is_cjk_char(rt[0]):
                mid_ts[0].text = ""
                local_cleaned += len(mid_text)

        return local_cleaned

    cleaned_count += _clean_sibling_runs(p_elem)
    for hl in p_elem.findall(qn("w:hyperlink")):
        cleaned_count += _clean_sibling_runs(hl)
    return cleaned_count


def _extract_existing_font_hint(r_elem: etree._Element) -> tuple[str, str]:
    """Return ``(existing_latin, existing_cjk)`` raw font names from ``w:rPr/w:rFonts``."""
    rpr = r_elem.find(qn("w:rPr"))
    if rpr is None:
        return "", ""
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        return "", ""
    ea = rfonts.get(qn("w:eastAsia")) or ""
    asc = rfonts.get(qn("w:ascii")) or ""
    hansi = rfonts.get(qn("w:hAnsi")) or ""
    cs = rfonts.get(qn("w:cs")) or ""
    return asc or hansi or cs, ea or asc or hansi or cs


def _split_astral_run(
    r_elem: etree._Element,
    latin_font: str,
    bmp_cjk_font: str,
) -> int:
    """Split a simple text ``w:r`` containing mixed BMP and Astral CJK into styled sibling runs."""
    parent = r_elem.getparent()
    if parent is None:
        return 0
    # Only split runs whose non-rPr children are purely w:t elements
    non_rpr = [c for c in r_elem if c.tag != qn("w:rPr")]
    if not non_rpr or any(c.tag != qn("w:t") for c in non_rpr):
        return 0
    full_text = "".join(c.text or "" for c in non_rpr)
    parts = [p for p in _ASTRAL_CJK_RE.split(full_text) if p]
    if len(parts) <= 1:
        return 0

    base_rpr = r_elem.find(qn("w:rPr"))
    insert_pos = list(parent).index(r_elem)
    fixed = 0

    for offset, segment in enumerate(parts):
        new_r = OxmlElement("w:r")
        if base_rpr is not None:
            new_r.append(copy.deepcopy(base_rpr))
        t_el = OxmlElement("w:t")
        t_el.text = segment
        _ensure_xml_space_preserve(t_el)
        new_r.append(t_el)

        seg_cjk = astral_cjk_font_for_text(segment) if contains_astral_cjk(segment) else bmp_cjk_font
        set_run_fonts(new_r, latin_font, seg_cjk)
        parent.insert(insert_pos + offset, new_r)
        fixed += 1

    parent.remove(r_elem)
    return fixed


def _iter_all_root_elements(doc: Document) -> Iterable[etree._Element]:
    """Yield main body plus every unique header/footer XML root attached to sections."""
    seen: set[int] = set()

    body = doc.element.body
    if body is not None:
        seen.add(id(body))
        yield body

    for section in doc.sections:
        for attr in (
            "header",
            "first_page_header",
            "even_page_header",
            "footer",
            "first_page_footer",
            "even_page_footer",
        ):
            hf = getattr(section, attr, None)
            if hf is None:
                continue
            try:
                if getattr(hf, "is_linked_to_previous", True):
                    # Skip linked proxies pointing to an already-visited header/footer
                    # except when it's section 0 or has its own distinct element.
                    pass
                elem = hf._element
            except Exception:
                continue
            if elem is not None and id(elem) not in seen:
                seen.add(id(elem))
                yield elem


def apply_cjk_typography_detailed(
    doc: Document,
    default_cjk_font: str = "",
) -> tuple[list[str], int, int]:
    """Apply full CJK typography enforcement and return ``(warnings, cjk_runs_fixed, fake_spaces_cleaned)``."""
    warnings: list[str] = []
    cjk_runs_fixed = 0
    fake_spaces_cleaned = 0

    preferred_cjk = _normalize_prefer_cjk(default_cjk_font)
    default_latin = (
        DEFAULT_SERIF_LATIN_FONT
        if preferred_cjk in ("SimSun", "FangSong", "KaiTi")
        else DEFAULT_LATIN_FONT
    )

    _reset_styles_cjk_defaults(doc, default_latin, preferred_cjk)

    for root in _iter_all_root_elements(doc):
        # 1. Clean fake spaces in EVERY w:p (body, tables, headers, footers, w:txbxContent)
        for p_elem in root.iter(qn("w:p")):
            fake_spaces_cleaned += _clean_paragraph_fake_spaces(p_elem)

        # 2. Enforce 4-slot w:rFonts on every run containing CJK or subset/unmapped fonts.
        # Snapshot list because astral splitting may replace a run with sibling runs.
        all_runs = list(root.iter(qn("w:r")))
        for r_elem in all_runs:
            if r_elem.getparent() is None:
                continue
            t_nodes = r_elem.findall(qn("w:t"))
            run_text = "".join(t.text or "" for t in t_nodes)

            raw_latin, raw_cjk = _extract_existing_font_hint(r_elem)
            has_cjk = contains_cjk(run_text)
            has_astral = contains_astral_cjk(run_text)

            if has_cjk:
                hint = raw_cjk or raw_latin
                mapped_latin, mapped_cjk = map_pdf_font(
                    hint,
                    prefer_cjk=preferred_cjk,
                    has_astral=False,
                )
                # Preserve explicit Latin font when distinct & valid
                if raw_latin and not contains_cjk(raw_latin):
                    lat_only, _ = map_pdf_font(raw_latin, prefer_cjk=preferred_cjk)
                    if lat_only in _KNOWN_WINDOWS_LATIN_FONTS:
                        mapped_latin = lat_only

                if has_astral:
                    # Check if run is purely astral or mixed BMP + astral
                    if all(is_astral_cjk(c) or c.isspace() for c in run_text):
                        set_run_fonts(
                            r_elem,
                            mapped_latin,
                            astral_cjk_font_for_text(run_text),
                        )
                        cjk_runs_fixed += 1
                    else:
                        split_cnt = _split_astral_run(r_elem, mapped_latin, mapped_cjk)
                        if split_cnt > 0:
                            cjk_runs_fixed += split_cnt
                        else:
                            set_run_fonts(
                                r_elem,
                                mapped_latin,
                                astral_cjk_font_for_text(run_text),
                            )
                            cjk_runs_fixed += 1
                else:
                    set_run_fonts(r_elem, mapped_latin, mapped_cjk)
                    cjk_runs_fixed += 1
            elif has_subset_prefix(raw_latin) or has_subset_prefix(raw_cjk):
                mapped_latin, mapped_cjk = map_pdf_font(
                    raw_latin or raw_cjk,
                    prefer_cjk=preferred_cjk,
                )
                set_run_fonts(r_elem, mapped_latin, mapped_cjk)

    return warnings, cjk_runs_fixed, fake_spaces_cleaned


def apply_cjk_typography(
    doc: Document,
    default_cjk_font: str = "",
) -> list[str]:
    """Reset Normal style and enforce CJK ``w:rFonts`` & fake-space cleaning across ``doc``.

    Returns a list of non-fatal typography warnings (empty when all clean).
    """
    warnings, _, _ = apply_cjk_typography_detailed(doc, default_cjk_font=default_cjk_font)
    return warnings
