"""WordprocessingML paragraph, table, section, and image emission from Flowing IR."""

from __future__ import annotations

import io

from typing import Any, Callable, Sequence

from docx import Document

from docx.enum.section import WD_ORIENT, WD_SECTION

from docx.enum.text import WD_ALIGN_PARAGRAPH

from docx.oxml import OxmlElement, parse_xml

from docx.oxml.ns import nsdecls, qn

from docx.shared import Pt, RGBColor, Twips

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
    map_pdf_font,
    strip_subset_prefix,
)

from inkflow_pdf.engine.ir import (
    BBox,
    ConvertStats,
    EnhancedCell,
    EnhancedTable,
    ImageBlock,
    PageBlock,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessedDoc,
    TableBlock,
    TextSpan,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

from inkflow_pdf.engine.table_enhancer import (
    MAX_WORD_TABLE_COLS,
    _page_has_table_cues,
    clamp_table_columns,
    detect_and_enhance_tables,
    merge_cross_page_tables,
    release_pdfplumber_caches,
)

from .utils import (
    _sanitize_xml_text,
)

# ---------------------------------------------------------------------------
# Single-Document OOXML Writers (Sections, Paragraphs, Tables, Images)
# ---------------------------------------------------------------------------


def _apply_section_geometry(section: Any, geom: PageGeometry) -> None:
    """Configure Word section orientation, clamped page size, and safe margins."""
    w_tw = max(WORD_MIN_PAGE_TWIPS, min(WORD_MAX_PAGE_TWIPS, geom.width_twips))
    h_tw = max(WORD_MIN_PAGE_TWIPS, min(WORD_MAX_PAGE_TWIPS, geom.height_twips))

    section.orientation = WD_ORIENT.LANDSCAPE if w_tw > h_tw else WD_ORIENT.PORTRAIT
    section.page_width = Twips(w_tw)
    section.page_height = Twips(h_tw)

    # Ensure explicit w:orient attribute on w:pgSz for strict OOXML compliance
    pg_sz = section._sectPr.find(qn("w:pgSz"))
    if pg_sz is not None:
        pg_sz.set(qn("w:w"), str(w_tw))
        pg_sz.set(qn("w:h"), str(h_tw))
        if w_tw > h_tw:
            pg_sz.set(qn("w:orient"), "landscape")
        elif qn("w:orient") in pg_sz.attrib:
            del pg_sz.attrib[qn("w:orient")]

    max_mx = max(12.0, min(geom.width_pt * 0.20, 72.0))
    max_my = max(12.0, min(geom.height_pt * 0.15, 72.0))
    ml = max(12.0, min(geom.margin_left_pt, max_mx))
    mr = max(12.0, min(geom.margin_right_pt, max_mx))
    mt = max(12.0, min(geom.margin_top_pt, max_my))
    mb = max(12.0, min(geom.margin_bottom_pt, max_my))

    section.left_margin = Pt(ml)
    section.right_margin = Pt(mr)
    section.top_margin = Pt(mt)
    section.bottom_margin = Pt(mb)


def _needs_new_section(prev_geom: PageGeometry, curr_geom: PageGeometry) -> bool:
    if prev_geom.is_landscape != curr_geom.is_landscape:
        return True
    if abs(prev_geom.width_pt - curr_geom.width_pt) > 20.0:
        return True
    if abs(prev_geom.height_pt - curr_geom.height_pt) > 20.0:
        return True
    return False


def _set_run_cjk_fonts(
    run: Any,
    font_name: str,
    cjk_default: str = "Microsoft YaHei",
    run_text: str = "",
) -> None:
    """Set w:rFonts including w:eastAsia via unified CJK/official-doc font mapper."""
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        insert_idx = 0
        for idx, ch in enumerate(rPr):
            if ch.tag == qn("w:rStyle"):
                insert_idx = idx + 1
                break
        rPr.insert(insert_idx, rFonts)

    has_astral = contains_astral_cjk(run_text)
    ascii_font, east_asia = map_pdf_font(
        font_name,
        prefer_cjk=cjk_default or "Microsoft YaHei",
        has_astral=has_astral,
    )
    if has_astral:
        east_asia = astral_cjk_font_for_text(run_text)

    rFonts.set(qn("w:ascii"), ascii_font)
    rFonts.set(qn("w:hAnsi"), ascii_font)
    rFonts.set(qn("w:eastAsia"), east_asia)
    rFonts.set(qn("w:cs"), ascii_font)


def _set_run_shading(run: Any, fill_hex: str) -> None:
    """Attach <w:shd w:val='clear' w:color='auto' w:fill='HEX'/> in valid CT_RPr element order."""
    if not fill_hex or len(fill_hex) != 6:
        return
    rPr = run._r.get_or_add_rPr()
    old_shd = rPr.find(qn("w:shd"))
    if old_shd is not None:
        rPr.remove(old_shd)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill_hex.upper())
    # Insert before w:vertAlign / w:rtl / w:cs / w:lang if present
    after_tags = {
        qn("w:fitText"),
        qn("w:vertAlign"),
        qn("w:rtl"),
        qn("w:cs"),
        qn("w:em"),
        qn("w:lang"),
        qn("w:eastAsianLayout"),
        qn("w:oMath"),
    }
    for idx, child in enumerate(rPr):
        if child.tag in after_tags:
            rPr.insert(idx, shd)
            return
    rPr.append(shd)


def _alignment_to_wd(align: str) -> Any:
    mapping = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }
    return mapping.get(align, WD_ALIGN_PARAGRAPH.LEFT)


def _compute_printable_width_pt(geom: PageGeometry | None) -> float:
    """Return usable page content width in PDF points matching _apply_section_geometry."""
    if geom is None:
        return 451.0
    max_mx = max(12.0, min(geom.width_pt * 0.20, 72.0))
    ml = max(12.0, min(geom.margin_left_pt, max_mx))
    mr = max(12.0, min(geom.margin_right_pt, max_mx))
    return max(144.0, float(geom.width_pt) - ml - mr)


def _apply_paragraph_tab_stops(
    p: Any,
    tab_stops: Sequence[tuple[float, str, str]],
    printable_w_pt: float,
) -> None:
    """Inject OOXML ``<w:tabs><w:tab .../></w:tabs>`` into ``pPr`` in valid CT_PPr schema order."""
    if not tab_stops:
        return
    pPr = p._p.get_or_add_pPr()
    old_tabs = pPr.find(qn("w:tabs"))
    if old_tabs is not None:
        pPr.remove(old_tabs)

    tabs_el = OxmlElement("w:tabs")
    valid_aligns = {"left", "center", "right", "decimal", "bar", "clear"}
    valid_leaders = {"dot", "hyphen", "underscore", "heavy", "middleDot", "none"}

    for raw_pos, raw_align, raw_leader in tab_stops:
        pos_pt = float(raw_pos or 0.0)
        if pos_pt <= 0.0:
            pos_pt = printable_w_pt
        pos_pt = max(12.0, min(printable_w_pt, pos_pt))
        pos_twips = max(240, int(round(pos_pt * 20.0)))

        align_val = str(raw_align or "right").lower()
        if align_val not in valid_aligns:
            align_val = "right"
        leader_val = str(raw_leader or "dot").lower()
        if leader_val not in valid_leaders:
            leader_val = "dot"

        tab_el = OxmlElement("w:tab")
        tab_el.set(qn("w:val"), align_val)
        if leader_val != "none":
            tab_el.set(qn("w:leader"), leader_val)
        tab_el.set(qn("w:pos"), str(pos_twips))
        tabs_el.append(tab_el)

    if len(tabs_el) == 0:
        return

    # ECMA-376 CT_PPr order: w:tabs comes before w:spacing, w:ind, w:jc, w:outlineLvl, w:rPr, w:sectPr
    after_tags = {
        qn("w:suppressAutoHyphens"),
        qn("w:kinsoku"),
        qn("w:wordWrap"),
        qn("w:overflowPunct"),
        qn("w:topLinePunct"),
        qn("w:autoSpaceDE"),
        qn("w:autoSpaceDN"),
        qn("w:bidi"),
        qn("w:adjustRightInd"),
        qn("w:snapToGrid"),
        qn("w:spacing"),
        qn("w:ind"),
        qn("w:contextualSpacing"),
        qn("w:mirrorIndents"),
        qn("w:suppressOverlap"),
        qn("w:jc"),
        qn("w:textDirection"),
        qn("w:textAlignment"),
        qn("w:textboxTightWrap"),
        qn("w:outlineLvl"),
        qn("w:divId"),
        qn("w:cnfStyle"),
        qn("w:rPr"),
        qn("w:sectPr"),
        qn("w:pPrChange"),
    }
    for idx, child in enumerate(pPr):
        if child.tag in after_tags:
            pPr.insert(idx, tabs_el)
            return
    pPr.append(tabs_el)


def _write_paragraph_to_doc(
    doc: Document,
    block: ParagraphBlock,
    options: ConvertOptions,
    *,
    page_break_before: bool = False,
    geom: PageGeometry | None = None,
) -> None:
    if block.heading_level in (1, 2, 3):
        p = doc.add_heading("", level=block.heading_level)
    else:
        p = doc.add_paragraph()

    pf = p.paragraph_format
    if page_break_before:
        pf.page_break_before = True
    p.alignment = _alignment_to_wd(block.alignment)
    if block.space_before_pt > 0:
        pf.space_before = Pt(min(36.0, block.space_before_pt))
    if block.space_after_pt >= 0:
        pf.space_after = Pt(min(24.0, block.space_after_pt))
    if block.line_spacing > 0:
        pf.line_spacing = max(1.0, min(2.5, block.line_spacing))

    # TOC & explicit paragraph tab stops (<w:tabs><w:tab w:val="right" w:leader="dot" w:pos="..."/></w:tabs>)
    printable_w_pt = _compute_printable_width_pt(geom)
    raw_tabs: list[tuple[float, str, str]] = list(getattr(block, "tab_stops", None) or [])
    if not raw_tabs:
        right_pt = float(getattr(block, "tab_stop_right_pt", 0.0) or 0.0)
        leader = str(getattr(block, "tab_leader", "") or "")
        if right_pt > 0.0:
            raw_tabs.append((right_pt, "right", leader or "dot"))
        elif getattr(block, "is_toc_entry", False):
            raw_tabs.append((printable_w_pt, "right", leader or "dot"))
    if raw_tabs:
        _apply_paragraph_tab_stops(p, raw_tabs, printable_w_pt)

    hanging_pt = float(getattr(block, "hanging_indent_pt", 0.0) or 0.0)
    eff_left_indent = float(block.left_indent_pt or 0.0)
    if getattr(block, "is_toc_subtitle", False) and eff_left_indent <= 0.0:
        eff_left_indent = round(max(18.0, float(block.font_size_pt or 10.5) * 2.2), 1)

    if hanging_pt > 0 and block.alignment in ("left", "justify"):
        hang_clamped = min(72.0, hanging_pt)
        left_clamped = max(hang_clamped, min(144.0, eff_left_indent))
        pPr = p._p.get_or_add_pPr()
        ind = pPr.find(qn("w:ind"))
        if ind is None:
            ind = OxmlElement("w:ind")
            pPr.append(ind)
        for attr in ("w:firstLine", "w:firstLineChars"):
            if qn(attr) in ind.attrib:
                del ind.attrib[qn(attr)]
        ind.set(qn("w:left"), str(int(round(left_clamped * 20.0))))
        ind.set(qn("w:hanging"), str(int(round(hang_clamped * 20.0))))
    else:
        if block.first_line_indent_pt > 0 and block.alignment in ("left", "justify"):
            pf.first_line_indent = Pt(min(72.0, block.first_line_indent_pt))
        if eff_left_indent > 0:
            pf.left_indent = Pt(min(144.0, eff_left_indent))

    spans = block.spans or [
        TextSpan(
            text=block.text,
            font_size_pt=block.font_size_pt,
            bold=block.bold,
            italic=block.italic,
            color_hex=block.color_hex,
        )
    ]

    cjk_default = options.cjk_font or "Microsoft YaHei"
    for sp in spans:
        txt = _sanitize_xml_text(sp.text)
        if not txt:
            continue
        run = p.add_run(txt)
        run.bold = bool(sp.bold)
        run.italic = bool(sp.italic)
        run.underline = bool(sp.underline)
        if getattr(sp, "strikethrough", False):
            run.font.strike = True
        if sp.font_size_pt > 0:
            run.font.size = Pt(max(6.0, min(72.0, sp.font_size_pt)))
        if sp.color_hex and len(sp.color_hex) == 6:
            try:
                run.font.color.rgb = RGBColor.from_string(sp.color_hex)
            except Exception:
                pass
        if getattr(sp, "superscript", False):
            run.font.superscript = True
        elif getattr(sp, "subscript", False):
            run.font.subscript = True
        bg_hex = getattr(sp, "bg_color_hex", None)
        if bg_hex and len(bg_hex) == 6:
            _set_run_shading(run, bg_hex)
        _set_run_cjk_fonts(run, sp.font_name, cjk_default=cjk_default, run_text=txt)


def _write_table_to_doc(
    doc: Document,
    block: TableBlock,
    geom: PageGeometry,
    options: ConvertOptions,
    *,
    page_break_before: bool = False,
) -> None:
    """Write a TableBlock cleanly into the single Document with gridSpan, vMerge, and tblHeader."""
    n_rows = int(block.rows)
    n_cols = int(block.cols)
    if n_rows <= 0 or n_cols <= 0:
        return

    # Enforce Word 63-column hard limit defensively
    if n_cols > MAX_WORD_TABLE_COLS:
        et = clamp_table_columns(
            EnhancedTable(
                page_index=geom.page_index,
                bbox=block.bbox,
                rows=n_rows,
                cols=n_cols,
                cells=list(block.cells),
                col_widths_pt=list(block.col_widths_pt),
                has_borders=block.has_borders,
                is_three_line=block.is_three_line,
                has_header_row=block.has_header_row,
                header_rows=getattr(block, "header_rows", 1),
                has_inside_h=getattr(block, "has_inside_h", False),
            ),
            MAX_WORD_TABLE_COLS,
        )
        n_rows, n_cols = et.rows, et.cols
        cells_list = et.cells
        col_widths_pt = et.col_widths_pt
    else:
        cells_list = list(block.cells)
        col_widths_pt = list(block.col_widths_pt)

    # Compute printable content width in twips
    printable_w_pt = max(144.0, geom.width_pt - min(geom.margin_left_pt, 72.0) - min(geom.margin_right_pt, 72.0))
    if len(col_widths_pt) != n_cols or sum(col_widths_pt) <= 0:
        col_widths_pt = [printable_w_pt / n_cols] * n_cols
    total_w_pt = sum(col_widths_pt)
    if total_w_pt > printable_w_pt:
        scale = printable_w_pt / total_w_pt
        col_widths_pt = [max(10.0, w * scale) for w in col_widths_pt]
        total_w_pt = sum(col_widths_pt)

    col_twips = [max(240, int(round(w * 20.0))) for w in col_widths_pt]
    total_twips = sum(col_twips)

    # Build owner lookup: (r, c) -> (anchor_row, anchor_col, row_span, col_span, EnhancedCell)
    owner: list[list[tuple[int, int, int, int, EnhancedCell] | None]] = [
        [None] * n_cols for _ in range(n_rows)
    ]

    if cells_list:
        for cell in sorted(cells_list, key=lambda c: (c.row, c.col)):
            if cell.is_merged_continuation:
                continue
            r0 = max(0, min(n_rows - 1, int(cell.row)))
            c0 = max(0, min(n_cols - 1, int(cell.col)))
            if owner[r0][c0] is not None:
                continue
            rs = max(1, min(int(cell.row_span), n_rows - r0))
            cs = max(1, min(int(cell.col_span), n_cols - c0))
            # Prevent span overlap
            actual_cs = 0
            for dc in range(cs):
                if owner[r0][c0 + dc] is not None:
                    break
                actual_cs += 1
            actual_cs = max(1, actual_cs)
            actual_rs = 1
            for dr in range(1, rs):
                if any(owner[r0 + dr][c0 + dc] is not None for dc in range(actual_cs)):
                    break
                actual_rs += 1
            entry = (r0, c0, actual_rs, actual_cs, cell)
            for dr in range(actual_rs):
                for dc in range(actual_cs):
                    owner[r0 + dr][c0 + dc] = entry
    elif block.grid:
        for r in range(min(n_rows, len(block.grid))):
            row_vals = block.grid[r]
            for c in range(min(n_cols, len(row_vals))):
                cell = EnhancedCell(row=r, col=c, text=str(row_vals[c] or ""), bold=(r == 0 and block.has_header_row))
                owner[r][c] = (r, c, 1, 1, cell)

    # Create a 1x1 shell table in the main Document and construct clean OOXML grid/rows directly
    tbl_obj = doc.add_table(rows=1, cols=1)
    tbl = tbl_obj._tbl

    # Remove default tblGrid and tr
    for child in list(tbl):
        if child.tag in (qn("w:tblGrid"), qn("w:tr")):
            tbl.remove(child)

    # Configure tblPr (width, fixed layout, borders, cell margins)
    tblPr = tbl.find(qn("w:tblPr"))
    if tblPr is None:
        tblPr = OxmlElement("w:tblPr")
        tbl.insert(0, tblPr)
    for tag in ("w:tblW", "w:tblLayout", "w:tblBorders", "w:tblCellMar"):
        old = tblPr.find(qn(tag))
        if old is not None:
            tblPr.remove(old)

    tblW = OxmlElement("w:tblW")
    tblW.set(qn("w:w"), str(total_twips))
    tblW.set(qn("w:type"), "dxa")
    tblPr.append(tblW)

    tblLayout = OxmlElement("w:tblLayout")
    tblLayout.set(qn("w:type"), "fixed")
    tblPr.append(tblLayout)

    has_inside_h = bool(getattr(block, "has_inside_h", False))
    has_cell_shading = any(bool(c.bg_color) for c in cells_list)
    hdr_rows = (
        max(1, min(n_rows, int(getattr(block, "header_rows", 1) or 1)))
        if (block.has_header_row or block.is_three_line or has_inside_h)
        else 0
    )

    if block.is_three_line:
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
            '<w:bottom w:val="single" w:sz="12" w:space="0" w:color="000000"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            "</w:tblBorders>"
        )
    elif has_inside_h:
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="8" w:space="0" w:color="333333"/>'
            '<w:bottom w:val="single" w:sz="8" w:space="0" w:color="333333"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            "</w:tblBorders>"
        )
    elif block.has_borders:
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="888888"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="888888"/>'
            '<w:left w:val="single" w:sz="4" w:space="0" w:color="888888"/>'
            '<w:right w:val="single" w:sz="4" w:space="0" w:color="888888"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="888888"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="888888"/>'
            "</w:tblBorders>"
        )
    elif has_cell_shading:
        # Modern shaded / zebra-striped borderless report: hide all gridlines and rely purely on fill shading
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            "</w:tblBorders>"
        )
    else:
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E5E5E5"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            "</w:tblBorders>"
        )
    tblPr.append(parse_xml(borders_xml))

    tblCellMar = parse_xml(
        f'<w:tblCellMar {nsdecls("w")}>'
        '<w:top w:w="60" w:type="dxa"/>'
        '<w:bottom w:w="60" w:type="dxa"/>'
        '<w:left w:w="90" w:type="dxa"/>'
        '<w:right w:w="90" w:type="dxa"/>'
        "</w:tblCellMar>"
    )
    tblPr.append(tblCellMar)

    # Build tblGrid
    tblGrid = OxmlElement("w:tblGrid")
    for w_tw in col_twips:
        gc_el = OxmlElement("w:gridCol")
        gc_el.set(qn("w:w"), str(w_tw))
        tblGrid.append(gc_el)
    tbl.append(tblGrid)

    cjk_font = options.cjk_font or "Microsoft YaHei"
    first_cell_pb_applied = False

    # Build every row strictly honoring sum(gridSpan) == n_cols and trailing w:p in every w:tc
    for r in range(n_rows):
        tr = OxmlElement("w:tr")
        trPr = OxmlElement("w:trPr")
        trPr.append(OxmlElement("w:cantSplit"))
        if r < hdr_rows:
            trPr.append(OxmlElement("w:tblHeader"))
        tr.append(trPr)

        c = 0
        while c < n_cols:
            ent = owner[r][c]
            if ent is None:
                r0, rs, cs = r, 1, 1
                is_vmerge_cont = False
                is_vmerge_start = False
                cell_data = EnhancedCell(row=r, col=c, text="")
            else:
                r0, c0, rs, cs, cell_data = ent
                is_vmerge_start = (r == r0 and rs > 1)
                is_vmerge_cont = (r > r0)

            cell_w_tw = sum(col_twips[c : min(n_cols, c + cs)])
            tc = OxmlElement("w:tc")
            tcPr = OxmlElement("w:tcPr")

            tcW = OxmlElement("w:tcW")
            tcW.set(qn("w:w"), str(cell_w_tw))
            tcW.set(qn("w:type"), "dxa")
            tcPr.append(tcW)

            if cs > 1:
                gs_el = OxmlElement("w:gridSpan")
                gs_el.set(qn("w:val"), str(cs))
                tcPr.append(gs_el)

            if is_vmerge_start:
                vm_el = OxmlElement("w:vMerge")
                vm_el.set(qn("w:val"), "restart")
                tcPr.append(vm_el)
            elif is_vmerge_cont:
                vm_el = OxmlElement("w:vMerge")
                tcPr.append(vm_el)

            # Three-line / horizontal-line table header bottom separator rule (supports multi-row headers!)
            if block.is_three_line and hdr_rows > 0:
                if r == hdr_rows - 1:
                    tcPr.append(
                        parse_xml(
                            f'<w:tcBorders {nsdecls("w")}>'
                            '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
                            "</w:tcBorders>"
                        )
                    )
                elif r < hdr_rows - 1 and cs > 1 and (r0 + rs - 1) < hdr_rows - 1:
                    tcPr.append(
                        parse_xml(
                            f'<w:tcBorders {nsdecls("w")}>'
                            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
                            "</w:tcBorders>"
                        )
                    )
            elif has_inside_h and hdr_rows > 0 and r == hdr_rows - 1:
                tcPr.append(
                    parse_xml(
                        f'<w:tcBorders {nsdecls("w")}>'
                        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="555555"/>'
                        "</w:tcBorders>"
                    )
                )

            if cell_data.bg_color and len(cell_data.bg_color) == 6:
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:color"), "auto")
                shd.set(qn("w:fill"), cell_data.bg_color)
                tcPr.append(shd)

            vAlign = OxmlElement("w:vAlign")
            vAlign.set(qn("w:val"), "center")
            tcPr.append(vAlign)
            tc.append(tcPr)

            # Populate paragraphs (at least one w:p guaranteed as final element of w:tc!)
            text_lines = (
                [""]
                if is_vmerge_cont
                else (_sanitize_xml_text(cell_data.text).split("\n") or [""])
            )
            align_val = cell_data.alignment if cell_data.alignment in ("left", "center", "right") else "left"
            fs_half_pt = str(int(round(max(6.0, min(28.0, cell_data.font_size_pt or 10.0)) * 2)))
            cell_font_hint = getattr(cell_data, "font_name", "") or ""
            cell_color_hex = getattr(cell_data, "color_hex", None)

            for line_i, line_txt in enumerate(text_lines):
                p_el = OxmlElement("w:p")
                pPr = OxmlElement("w:pPr")
                if page_break_before and not first_cell_pb_applied and r == 0 and c == 0 and line_i == 0:
                    pPr.append(OxmlElement("w:pageBreakBefore"))
                    first_cell_pb_applied = True
                sp_el = OxmlElement("w:spacing")
                sp_el.set(qn("w:before"), "20")
                sp_el.set(qn("w:after"), "20")
                pPr.append(sp_el)
                jc = OxmlElement("w:jc")
                jc.set(qn("w:val"), align_val)
                pPr.append(jc)
                p_el.append(pPr)

                if line_txt:
                    has_astral = contains_astral_cjk(line_txt)
                    lat_f, ea_f = map_pdf_font(cell_font_hint, prefer_cjk=cjk_font, has_astral=has_astral)
                    if has_astral:
                        ea_f = astral_cjk_font_for_text(line_txt)

                    r_el = OxmlElement("w:r")
                    rPr = OxmlElement("w:rPr")
                    rFonts = OxmlElement("w:rFonts")
                    rFonts.set(qn("w:ascii"), lat_f)
                    rFonts.set(qn("w:hAnsi"), lat_f)
                    rFonts.set(qn("w:eastAsia"), ea_f)
                    rFonts.set(qn("w:cs"), lat_f)
                    rPr.append(rFonts)
                    if cell_data.bold or (r < hdr_rows and block.has_header_row):
                        rPr.append(OxmlElement("w:b"))
                    if cell_color_hex and len(cell_color_hex) == 6:
                        col_el = OxmlElement("w:color")
                        col_el.set(qn("w:val"), cell_color_hex.upper())
                        rPr.append(col_el)
                    sz = OxmlElement("w:sz")
                    sz.set(qn("w:val"), fs_half_pt)
                    szCs = OxmlElement("w:szCs")
                    szCs.set(qn("w:val"), fs_half_pt)
                    rPr.append(sz)
                    rPr.append(szCs)
                    r_el.append(rPr)

                    t_el = OxmlElement("w:t")
                    t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                    t_el.text = line_txt
                    r_el.append(t_el)
                    p_el.append(r_el)

                tc.append(p_el)

            tr.append(tc)
            c += cs

        tbl.append(tr)


def _write_image_to_doc(
    doc: Document,
    block: ImageBlock,
    geom: PageGeometry,
    *,
    page_break_before: bool = False,
) -> bool:
    """Embed an ImageBlock cleanly into the single Document preserving exact aspect ratio."""
    if not block.image_bytes:
        return False

    printable_w = max(72.0, geom.width_pt - min(geom.margin_left_pt, 72.0) - min(geom.margin_right_pt, 72.0))
    printable_h = max(72.0, geom.height_pt - min(geom.margin_top_pt, 72.0) - min(geom.margin_bottom_pt, 72.0) - 12.0)

    disp_w = float(block.width_pt or 0.0)
    disp_h = float(block.height_pt or 0.0)
    if (disp_w <= 1.0 or disp_h <= 1.0) and block.width_px > 0 and block.height_px > 0:
        disp_w = float(block.width_px) * 72.0 / 200.0
        disp_h = float(block.height_px) * 72.0 / 200.0
    if disp_w <= 1.0 or disp_h <= 1.0:
        disp_w, disp_h = printable_w * 0.8, printable_h * 0.5

    # Strictly proportional scaling to guarantee aspect ratio error < 0.2%
    scale = min(1.0, printable_w / disp_w, printable_h / disp_h)
    final_w = disp_w * scale
    final_h = disp_h * scale
    if min(final_w, final_h) < 8.0:
        up = 8.0 / max(0.1, min(final_w, final_h))
        final_w *= up
        final_h *= up

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(4)
    if page_break_before:
        p.paragraph_format.page_break_before = True

    run = p.add_run()
    bio = io.BytesIO(block.image_bytes)
    try:
        run.add_picture(bio, width=Pt(final_w), height=Pt(final_h))
        return True
    finally:
        bio.close()


def _write_page_ir_to_doc(
    doc: Document,
    page_ir: PageIR,
    options: ConvertOptions,
    stats: ConvertStats,
    *,
    need_page_break_before: bool = False,
) -> bool:
    """Write all blocks of a PageIR into the single main Document. Returns True if anything emitted."""
    emitted_any = False
    pending_pb = need_page_break_before

    for block in page_ir.blocks:
        if isinstance(block, ParagraphBlock):
            _write_paragraph_to_doc(
                doc,
                block,
                options,
                page_break_before=pending_pb,
                geom=page_ir.geometry,
            )
            pending_pb = False
            emitted_any = True
        elif isinstance(block, TableBlock):
            _write_table_to_doc(doc, block, page_ir.geometry, options, page_break_before=pending_pb)
            stats.tables_detected += 1
            pending_pb = False
            emitted_any = True
        elif isinstance(block, ImageBlock):
            if _write_image_to_doc(doc, block, page_ir.geometry, page_break_before=pending_pb):
                stats.images_embedded += 1
                pending_pb = False
                emitted_any = True

    return emitted_any
