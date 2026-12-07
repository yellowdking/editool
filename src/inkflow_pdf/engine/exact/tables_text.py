"""Fixed-layout table builder, style cue matcher, and PDF line span extractor."""

from __future__ import annotations

import re

import statistics

from typing import Any, Callable

from docx.document import Document as DocxDocument

from lxml import etree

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

from .primitives import (
    NS_W,
    WORD_MAX_TABLE_COLS,
    _LazyExactPlumberPool,
    _add_zero_height_anchor_paragraph,
    _clean_xml_text,
    _float_rgb_to_hex,
    _pt_to_twips,
    _rgb_int_to_hex,
    logger,
)
from .shapes_media import (
    _build_styled_paragraph_elem,
)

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
