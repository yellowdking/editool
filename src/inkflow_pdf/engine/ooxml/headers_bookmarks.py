"""Page bookmark injection and dynamic Word section header/footer generation."""

from __future__ import annotations

import re

from typing import Any

from docx.document import Document as DocxDocument

from docx.enum.text import WD_ALIGN_PARAGRAPH

from docx.oxml import OxmlElement

from docx.oxml.ns import qn

from docx.shared import Pt

from lxml import etree

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode

from inkflow_pdf.engine.ir import (
    BBox,
    HeaderFooterSpec,
    PreprocessMeta,
    SanitizeReport,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

from .xml_utils import (
    MC,
    W,
    XML_SPACE,
    _ALIGN_MAP,
    _paragraph_own_text,
    strip_invalid_xml_chars,
)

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
