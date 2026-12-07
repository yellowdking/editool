"""Unit tests for table_enhancer, flowing_converter, and pipeline."""

from __future__ import annotations

import io
from pathlib import Path
import threading
from typing import Any
import zipfile

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.oxml.ns import qn
from lxml import etree
from PIL import Image
import pymupdf
import pytest

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertOptions,
    ConvertProgress,
    ErrorCode,
    OCRMode,
    PageAnalysis,
    PageType,
    PresetId,
    QueueItemStatus,
)
from inkflow_pdf.core.presets import apply_preset
from inkflow_pdf.engine import flowing_converter
from inkflow_pdf.engine.flowing_converter import convert_flowing
from inkflow_pdf.engine.ir import (
    EnhancedCell,
    EnhancedTable,
    PageGeometry,
    PreprocessedDoc,
    PreprocessMeta,
)
from inkflow_pdf.engine.ocr.base import NullOCRBackend, OCRBackend, OCRLine, OCRPageResult, OCRWord
from inkflow_pdf.engine.pipeline import run_conversion, run_preflight
from inkflow_pdf.engine.preprocessor import preprocess_pdf
from inkflow_pdf.engine.table_enhancer import (
    MAX_WORD_TABLE_COLS,
    clamp_table_columns,
    column_boundary_overlap,
    detect_and_enhance_tables,
    merge_cross_page_tables,
)


# ---------------------------------------------------------------------------
# Helpers for generating synthetic PDF fixtures purely with PyMuPDF + Pillow
# ---------------------------------------------------------------------------


def _cjk_font_kwargs() -> dict[str, Any]:
    """Use PyMuPDF built-in China-S CJK font for deterministic cross-machine Chinese PDFs."""
    return {"fontname": "china-s"}


def _longest_increasing_subsequence_ratio(seq: list[int]) -> float:
    if not seq:
        return 1.0
    dp: list[int] = [1] * len(seq)
    for i in range(len(seq)):
        for j in range(i):
            if seq[j] < seq[i] and dp[j] + 1 > dp[i]:
                dp[i] = dp[j] + 1
    return max(dp) / float(len(seq))


def _save_doc_bytes(doc: Document) -> bytes:
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _verify_all_tables_layer1(doc: Document) -> None:
    """Assert Layer-1 OOXML invariants on every table in doc (non-empty, <=63 cols, tc ends with w:p)."""
    for tbl in doc.tables:
        t_el = tbl._tbl
        trs = t_el.findall(qn("w:tr"))
        assert len(trs) > 0, "Table must not have 0 rows"
        for tr in trs:
            tcs = tr.findall(qn("w:tc"))
            assert len(tcs) > 0
            row_col_sum = 0
            for tc in tcs:
                tcPr = tc.find(qn("w:tcPr"))
                gs = 1
                if tcPr is not None:
                    gs_el = tcPr.find(qn("w:gridSpan"))
                    if gs_el is not None:
                        gs = int(gs_el.get(qn("w:val"), "1"))
                row_col_sum += gs
                # Final child element of w:tc MUST be w:p
                assert len(tc) > 0 and tc[-1].tag == qn("w:p"), "w:tc must end with w:p"
            assert row_col_sum <= MAX_WORD_TABLE_COLS, f"Row logical cols {row_col_sum} > 63"


class _MockOCRBackend(OCRBackend):
    def __init__(self, lines: list[OCRLine]) -> None:
        self._lines = lines

    @property
    def name(self) -> str:
        return "mock-ocr"

    def is_available(self) -> bool:
        return True

    def available_languages(self) -> list[str]:
        return ["zh-Hans", "en-US"]

    def unavailable_reason(self) -> str:
        return ""

    def recognize(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        if hasattr(image, "size") and isinstance(image.size, tuple) and len(image.size) == 2:
            w, h = image.size
        elif hasattr(image, "shape") and len(image.shape) >= 2:
            h, w = image.shape[:2]
        else:
            w, h = 1000, 1400
        return OCRPageResult(
            lines=self._lines,
            image_width=int(w),
            image_height=int(h),
            language="zh-Hans",
            backend_name=self.name,
        )


# ---------------------------------------------------------------------------
# 1. Bordered Table with Merged Cells (gridSpan / vMerge) & Multi-line Text
# ---------------------------------------------------------------------------


def test_bordered_merged_cell_table_gridspan_vmerge(tmp_path: Path) -> None:
    pdf_path = tmp_path / "bordered_merged.pdf"
    pdf = pymupdf.open()
    page = pdf.new_page(width=595, height=842)

    # Introductory paragraph above table
    page.insert_text((60, 65), "表1：季度汇总与合并单元格测试", fontsize=12, **_cjk_font_kwargs())

    # Draw a 3-col x 4-row bordered table:
    # - Row 0: col 0 ("分类"), cols 1-2 merged ("财务数据汇总", col_span=2)
    # - Rows 1-2 col 0 merged vertically ("华东大区", row_span=2)
    # - Row 1 col 2 has nested multi-line text ("第一行说明\n第二行详情")
    xs = [60.0, 180.0, 340.0, 520.0]
    ys = [100.0, 130.0, 175.0, 210.0, 245.0]
    shape = page.new_shape()

    # Outer border
    shape.draw_rect(pymupdf.Rect(xs[0], ys[0], xs[3], ys[4]))
    # Horizontal inner lines:
    # y=130 full width
    shape.draw_line((xs[0], ys[1]), (xs[3], ys[1]))
    # y=175 only across cols 1..2 (so col 0 is vertically merged across rows 1-2!)
    shape.draw_line((xs[1], ys[2]), (xs[3], ys[2]))
    # y=210 full width
    shape.draw_line((xs[0], ys[3]), (xs[3], ys[3]))
    # Vertical inner lines:
    # x=180 full height
    shape.draw_line((xs[1], ys[0]), (xs[1], ys[4]))
    # x=340 from y=130 to bottom (omitted in row 0 so cols 1-2 merge horizontally!)
    shape.draw_line((xs[2], ys[1]), (xs[2], ys[4]))
    shape.finish(color=(0, 0, 0), width=1.0)
    shape.commit()

    # Insert cell text
    page.insert_text((90, 120), "分类", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((310, 120), "财务数据汇总", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((90, 175), "华东大区", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((200, 156), "营收指标", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((355, 148), "第一行说明", fontsize=9.5, **_cjk_font_kwargs())
    page.insert_text((355, 165), "第二行详情", fontsize=9.5, **_cjk_font_kwargs())
    page.insert_text((200, 198), "利润指标", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((355, 198), "320万元", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((90, 232), "总计", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((200, 232), "全部达标", fontsize=10, **_cjk_font_kwargs())
    page.insert_text((355, 232), "980万元", fontsize=10, **_cjk_font_kwargs())

    # Trailing body paragraph
    page.insert_text((60, 290), "以上表格数据经复核无误。", fontsize=11, **_cjk_font_kwargs())
    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions(enhance_tables=True, merge_cross_page_tables=True)
    raw_bytes = pdf_path.read_bytes()
    tables = detect_and_enhance_tables(raw_bytes, 0, opts)
    assert len(tables) == 1
    tb = tables[0]
    assert tb.rows == 4
    assert tb.cols == 3

    anchors = {(c.row, c.col): c for c in tb.cells if not c.is_merged_continuation}
    assert anchors[(0, 1)].col_span == 2
    assert "财务数据汇总" in anchors[(0, 1)].text
    assert anchors[(1, 0)].row_span == 2
    assert "华东大区" in anchors[(1, 0)].text
    # Nested multi-line text kept in ONE cell, not split into extra rows
    assert "第一行说明" in anchors[(1, 2)].text and "第二行详情" in anchors[(1, 2)].text

    # Convert flowing and verify XML gridSpan / vMerge & zero body duplication
    pre = preprocess_pdf(pdf_path, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())
    _verify_all_tables_layer1(doc)
    assert stats.tables_detected == 1
    assert len(doc.tables) == 1

    xml_str = etree.tostring(doc.tables[0]._tbl, encoding="unicode")
    assert 'gridSpan w:val="2"' in xml_str or 'w:gridSpan w:val="2"' in xml_str
    assert 'vMerge w:val="restart"' in xml_str or 'w:vMerge w:val="restart"' in xml_str
    assert "vMerge/>" in xml_str or "vMerge " in xml_str

    # Zero duplicate loose-text leakage into paragraphs
    para_text = "\n".join(p.text for p in doc.paragraphs)
    assert "表1：季度汇总" in para_text
    assert "以上表格数据经复核无误" in para_text
    assert "财务数据汇总" not in para_text
    assert "320万元" not in para_text
    assert "第一行说明" not in para_text


# ---------------------------------------------------------------------------
# 2. Three-Line Academic Table (三线表) Zero-Duplication Interception
# ---------------------------------------------------------------------------


def test_three_line_table_zero_duplication(tmp_path: Path) -> None:
    pdf_path = tmp_path / "three_line.pdf"
    pdf = pymupdf.open()
    page = pdf.new_page(width=595, height=842)

    page.insert_text((60, 70), "一、实验结果三线表分析", fontsize=13, **_cjk_font_kwargs())

    # Draw authentic three-line table (ONLY 3 horizontal rules, ZERO vertical lines!)
    shape = page.new_shape()
    shape.draw_line((60, 100), (530, 100))  # Top thick rule
    shape.finish(color=(0, 0, 0), width=1.5)
    shape.draw_line((60, 128), (530, 128))  # Header divider rule
    shape.finish(color=(0, 0, 0), width=0.8)
    shape.draw_line((60, 218), (530, 218))  # Bottom thick rule
    shape.finish(color=(0, 0, 0), width=1.5)
    shape.commit()

    col_xs = [70, 195, 325, 445]
    rows_data = [
        ("模型名称", "准确率", "召回率", "耗时"),
        ("基准模型A", "91.2%", "89.5%", "120ms"),
        ("优化模型B", "96.8%", "95.4%", "85ms"),
        ("最终方案C", "98.9%", "98.2%", "42ms"),
    ]
    ys = [118, 152, 180, 208]
    for y, rdata in zip(ys, rows_data):
        for x, val in zip(col_xs, rdata):
            page.insert_text((x, y), val, fontsize=10, **_cjk_font_kwargs())

    page.insert_text((60, 260), "结果表明最终方案在精度与速度上均明显领先。", fontsize=11, **_cjk_font_kwargs())
    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions(enhance_tables=True)
    tables = detect_and_enhance_tables(pdf_path.read_bytes(), 0, opts)
    assert len(tables) == 1
    tb = tables[0]
    assert tb.is_three_line is True
    assert tb.has_borders is False
    assert tb.rows == 4
    assert tb.cols == 4

    pre = preprocess_pdf(pdf_path, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())
    _verify_all_tables_layer1(doc)
    assert stats.tables_detected == 1
    assert len(doc.tables) == 1

    # Verify table holds all values and has w:tblHeader
    tbl_xml = etree.tostring(doc.tables[0]._tbl, encoding="unicode")
    assert "tblHeader" in tbl_xml
    for rdata in rows_data:
        for val in rdata:
            assert val in tbl_xml

    # Verify ZERO table text leaked into loose body paragraphs
    body_text = "\n".join(p.text for p in doc.paragraphs)
    assert "实验结果三线表分析" in body_text
    assert "最终方案在精度与速度上均明显领先" in body_text
    assert "基准模型A" not in body_text
    assert "98.9%" not in body_text


# ---------------------------------------------------------------------------
# 3. Cross-Page Table Merging (>= 85% Column Overlap + w:tblHeader + Zero Dup)
# ---------------------------------------------------------------------------


def test_cross_page_table_merge_and_no_duplicate_on_page2(tmp_path: Path) -> None:
    pdf_path = tmp_path / "cross_page_table.pdf"
    pdf = pymupdf.open()

    def _draw_grid(page: pymupdf.Page, xs: list[float], ys: list[float], data: list[tuple[str, str, str]]) -> None:
        shape = page.new_shape()
        for y in ys:
            shape.draw_line((xs[0], y), (xs[-1], y))
        for x in xs:
            shape.draw_line((x, ys[0]), (x, ys[-1]))
        shape.finish(color=(0, 0, 0), width=0.9)
        shape.commit()
        for r_i, row_vals in enumerate(data):
            text_y = ys[r_i] + 20.0
            for c_i, val in enumerate(row_vals):
                page.insert_text((xs[c_i] + 10.0, text_y), val, fontsize=10, **_cjk_font_kwargs())

    xs = [60.0, 200.0, 360.0, 520.0]

    # Page 1: intro + table sitting at the bottom of the page
    p1 = pdf.new_page(width=595, height=842)
    p1.insert_text((60, 80), "跨页明细清单如下：", fontsize=12, **_cjk_font_kwargs())
    ys1 = [660.0, 690.0, 720.0, 750.0, 780.0]
    data1 = [
        ("编号", "项目名称", "预算金额"),
        ("001", "核心引擎研发", "120万"),
        ("002", "表格识别增强", "85万"),
        ("003", "离线OCR适配", "60万"),
    ]
    _draw_grid(p1, xs, ys1, data1)

    # Page 2: continuation table at very top (with repeated header!) + footer paragraph
    p2 = pdf.new_page(width=595, height=842)
    xs2 = [61.0, 200.5, 359.0, 520.0]  # Slightly shifted within tolerance (>95% overlap)
    ys2 = [60.0, 90.0, 120.0, 150.0]
    data2 = [
        ("编号", "项目名称", "预算金额"),  # Repeated header row -> should be deduplicated!
        ("004", "安全净化校验", "55万"),
        ("005", "端到端验收", "40万"),
    ]
    _draw_grid(p2, xs2, ys2, data2)
    p2.insert_text((60, 210), "跨页表格后续总结段落。", fontsize=11, **_cjk_font_kwargs())

    pdf.save(str(pdf_path))
    pdf.close()

    assert column_boundary_overlap(xs, xs2) >= 0.85

    opts = ConvertOptions(enhance_tables=True, merge_cross_page_tables=True)
    pre = preprocess_pdf(pdf_path, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())
    _verify_all_tables_layer1(doc)

    # Merged into ONE single logical Word table with 6 rows (1 header + 5 unique data rows)
    assert stats.tables_merged == 1
    assert stats.tables_detected == 1
    assert len(doc.tables) == 1
    merged_tbl = doc.tables[0]
    assert len(merged_tbl.rows) == 6

    tbl_xml = etree.tostring(merged_tbl._tbl, encoding="unicode")
    assert "tblHeader" in tbl_xml
    for expected in ("001", "002", "003", "004", "005", "端到端验收"):
        assert expected in tbl_xml

    # Page 2 continuation table rows MUST NOT leak into body paragraphs
    para_text = "\n".join(p.text for p in doc.paragraphs)
    assert "跨页明细清单如下" in para_text
    assert "跨页表格后续总结段落" in para_text
    assert "安全净化校验" not in para_text
    assert "端到端验收" not in para_text


# ---------------------------------------------------------------------------
# 4. Word 63-Column Hard Limit Enforcement
# ---------------------------------------------------------------------------


def test_word_63_column_hard_limit() -> None:
    n_cols = 68
    n_rows = 3
    bounds = [10.0]
    widths: list[float] = []
    for c in range(n_cols):
        w = 1.5 if c % 5 == 0 else 8.0
        widths.append(w)
        bounds.append(round(bounds[-1] + w, 2))

    cells: list[EnhancedCell] = []
    for r in range(n_rows):
        for c in range(n_cols):
            txt = "" if (c % 5 == 0) else f"R{r}C{c}"
            cells.append(EnhancedCell(row=r, col=c, text=txt))

    wide_table = EnhancedTable(
        page_index=0,
        bbox=(bounds[0], 50.0, bounds[-1], 140.0),
        rows=n_rows,
        cols=n_cols,
        cells=cells,
        col_widths_pt=widths,
        col_boundaries_pt=bounds,
        has_header_row=True,
    )
    clamped = clamp_table_columns(wide_table, MAX_WORD_TABLE_COLS)
    assert clamped.cols == MAX_WORD_TABLE_COLS
    assert len(clamped.col_widths_pt) == MAX_WORD_TABLE_COLS
    assert len(clamped.col_boundaries_pt) == MAX_WORD_TABLE_COLS + 1

    # Verify non-empty data survived column coalescing
    all_text = " ".join(c.text for c in clamped.cells if not c.is_merged_continuation)
    assert "R0C1" in all_text
    assert "R2C67" in all_text


# ---------------------------------------------------------------------------
# 5. Two-Column Academic Paper Reading Order (T02 LIS >= 0.95)
# ---------------------------------------------------------------------------


def test_two_column_academic_reading_order_lis(tmp_path: Path) -> None:
    pdf_path = tmp_path / "two_column_paper.pdf"
    pdf = pymupdf.open()
    page = pdf.new_page(width=595, height=842)

    # Full-width Title & Abstract at top
    page.insert_text((130, 65), "00_基于XY切分的双栏论文阅读顺序还原研究", fontsize=15, **_cjk_font_kwargs())
    page.insert_text(
        (60, 100),
        "01_摘要：本文提出一种面向双栏学术论文的精确版面分割与流式重排算法，可稳定维持阅读顺序。",
        fontsize=10,
        **_cjk_font_kwargs(),
    )

    # Left column (x: 55..275) and Right column (x: 320..540) at IDENTICAL Y baselines!
    left_items = [
        "02_左栏第一段内容用于验证左侧先读。",
        "03_左栏第二段紧随其后保持连贯语义。",
        "04_左栏第三段讨论版面投影与栏沟识别。",
        "05_左栏第四段分析跨行合段与缩进特征。",
        "06_左栏第五段展示核心基准测试结果。",
        "07_左栏第六段作为左栏末尾结束本列。",
    ]
    right_items = [
        "08_右栏第一段应当在左栏全部结束后读取。",
        "09_右栏第二段继续阐述实验对比与消融。",
        "10_右栏第三段说明中文字体与标点排版。",
        "11_右栏第四段验证高密度文档内存控制。",
        "12_右栏第五段总结工业级交付的鲁棒性。",
        "13_右栏第六段构成双栏主体的最终段落。",
    ]

    for idx, (lt, rt) in enumerate(zip(left_items, right_items)):
        y = 155 + idx * 42
        page.insert_text((55, y), lt, fontsize=10, **_cjk_font_kwargs())
        page.insert_text((320, y), rt, fontsize=10, **_cjk_font_kwargs())

    # Full-width footer note below columns
    page.insert_text(
        (60, 440),
        "14_结论：跨双栏通栏结论段落位于两栏下方，应在最后出现。",
        fontsize=10,
        **_cjk_font_kwargs(),
    )

    pdf.save(str(pdf_path))
    pdf.close()

    opts = apply_preset(PresetId.ACADEMIC)
    # Guard check: 2-column prose MUST NOT be falsely flagged as a borderless table!
    assert detect_and_enhance_tables(pdf_path.read_bytes(), 0, opts) == []

    pre = preprocess_pdf(pdf_path, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())
    assert len(doc.tables) == 0

    full_paras = [p.text for p in doc.paragraphs if p.text.strip()]
    observed_order: list[int] = []
    for p_txt in full_paras:
        for k in range(15):
            token = f"{k:02d}_"
            if token in p_txt and k not in observed_order:
                observed_order.append(k)

    assert len(observed_order) == 15
    lis_ratio = _longest_increasing_subsequence_ratio(observed_order)
    assert lis_ratio >= 0.95, f"Reading order broken: {observed_order} (LIS={lis_ratio:.3f})"
    assert observed_order == list(range(15))


# ---------------------------------------------------------------------------
# 6. Mixed Orientation Sections (T05), Styles, & Astral CJK 𠮷/𠀀 (T01)
# ---------------------------------------------------------------------------


def test_mixed_orientation_sections_astral_cjk_and_styles(tmp_path: Path) -> None:
    pdf_path = tmp_path / "mixed_orient_styles.pdf"
    pdf = pymupdf.open()

    # Page 1: Portrait A4 with Title, colored/styled text, and Astral CJK (𠮷 / 𠀀)
    p1 = pdf.new_page(width=595, height=842)
    p1.insert_text((180, 75), "年度技术报告", fontsize=20, **_cjk_font_kwargs())
    p1.insert_text((60, 125), "Bold Red Accent Line", fontsize=12, fontname="hebo", color=(0.75, 0.0, 0.0))
    p1.insert_text((60, 155), "Italic Emphasis Sample", fontsize=11, fontname="heit", color=(0.0, 0.0, 0.0))

    # Insert astral CJK using cross-platform Ext-B font (SimSun-ExtB on Windows, Songti.ttc on macOS)
    from inkflow_pdf.engine.cjk_fonts import _open_fitz_font_at_index, find_system_font

    extb_spec = find_system_font("simsun_extb", require_ext_b=True)
    has_extb = False
    if extb_spec is not None:
        extb_font = _open_fitz_font_at_index(pymupdf, extb_spec[0], extb_spec[1])
        if extb_font.has_glyph(ord("𠮷")) > 0 and extb_font.has_glyph(ord("𠀀")) > 0:
            has_extb = True
            tw = pymupdf.TextWriter(p1.rect)
            tw.append((60, 190), "𠮷𠀀", font=extb_font, fontsize=12)
            tw.write_text(p1)
            # Patch PyMuPDF's 5-hex-digit ToUnicode into ISO-32000 UTF-16BE surrogate pairs
            bf_entries = []
            for ch in ("𠮷", "𠀀"):
                gid = extb_font.has_glyph(ord(ch))
                if gid > 0:
                    bf_entries.append(f"<{gid:04X}> <{ch.encode('utf-16-be').hex().upper()}>")
            if bf_entries:
                cmap = (
                    "/CIDInit /ProcSet findresource begin\n12 dict begin\nbegincmap\n"
                    "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
                    "/CMapName /Adobe-Identity-UCS def\n/CMapType 2 def\n"
                    "1 begincodespacerange\n<0000> <FFFF>\nendcodespacerange\n"
                    f"{len(bf_entries)} beginbfchar\n" + "\n".join(bf_entries) + "\nendbfchar\n"
                    "endcmap\nCMapName currentdict /CMap defineresource pop\nend\nend\n"
                ).encode("ascii")
                import re as _re

                extb_compact = (extb_font.name or "").replace(" ", "")
                for finfo in p1.get_fonts(full=True):
                    bf_cmp = finfo[3].replace(" ", "")
                    if (
                        "ExtB" in finfo[3]
                        or "SimSun-ExtB" in finfo[3]
                        or "Songti" in finfo[3]
                        or (extb_compact and extb_compact in bf_cmp)
                    ):
                        obj = pdf.xref_object(finfo[0])
                        m = _re.search(r"/ToUnicode\s+(\d+)\s+0\s+R", obj)
                        if m:
                            pdf.update_stream(int(m.group(1)), cmap)

    # Page 2: Landscape A4
    p2 = pdf.new_page(width=842, height=595)
    p2.insert_text((80, 100), "第二页横向宽幅页面正文内容。", fontsize=12, **_cjk_font_kwargs())

    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions()
    pre = preprocess_pdf(pdf_path, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())

    assert stats.converted_pages == 2
    assert len(doc.sections) == 2
    assert doc.sections[0].orientation == WD_ORIENT.PORTRAIT
    assert doc.sections[1].orientation == WD_ORIENT.LANDSCAPE
    assert doc.sections[1].page_width > doc.sections[1].page_height

    # Verify bold, italic, and red color preserved
    has_bold_red = False
    has_italic = False
    for p in doc.paragraphs:
        for r in p.runs:
            if "Bold Red" in r.text and r.bold and r.font.color and str(r.font.color.rgb) == "BF0000":
                has_bold_red = True
            if "Italic Emphasis" in r.text and r.italic:
                has_italic = True
    assert has_bold_red
    assert has_italic

    if has_extb:
        all_txt = "\n".join(p.text for p in doc.paragraphs)
        assert "𠮷" in all_txt and "𠀀" in all_txt

    # Round-trip save & reload via python-docx
    raw_docx = _save_doc_bytes(doc)
    reloaded = Document(io.BytesIO(raw_docx))
    assert len(reloaded.sections) == 2


# ---------------------------------------------------------------------------
# 7. Alpha/SMask & CMYK Images (T04: No Black Background, No CMYK in DOCX)
# ---------------------------------------------------------------------------


def test_alpha_smask_cmyk_images_safe_rgb_and_aspect_ratio(tmp_path: Path) -> None:
    pdf_path = tmp_path / "images_t04.pdf"
    pdf = pymupdf.open()
    page = pdf.new_page(width=595, height=842)
    page.insert_text((60, 50), "图文混排与色彩空间安全测试", fontsize=12, **_cjk_font_kwargs())

    # 1. RGBA transparent image (red circle on transparent background -> must composite onto WHITE!)
    rgba_img = Image.new("RGBA", (200, 100), (0, 0, 0, 0))
    for y in range(25, 75):
        for x in range(50, 150):
            rgba_img.putpixel((x, y), (220, 40, 40, 255))
    rgba_buf = io.BytesIO()
    rgba_img.save(rgba_buf, format="PNG")
    page.insert_image(pymupdf.Rect(60, 80, 260, 180), stream=rgba_buf.getvalue())

    # 2. CMYK JPEG image -> must be converted to sRGB in output .docx!
    cmyk_img = Image.new("CMYK", (160, 120), (0, 180, 200, 0))
    cmyk_buf = io.BytesIO()
    cmyk_img.save(cmyk_buf, format="JPEG")
    page.insert_image(pymupdf.Rect(60, 220, 220, 340), stream=cmyk_buf.getvalue())

    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions(keep_images=True)
    pre = preprocess_pdf(pdf_path, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())
    assert stats.images_embedded == 2

    raw_docx = _save_doc_bytes(doc)
    with zipfile.ZipFile(io.BytesIO(raw_docx), "r") as zf:
        media_files = [n for n in zf.namelist() if n.startswith("word/media/")]
        assert len(media_files) == 2
        white_corner_found = False
        for mf in media_files:
            with Image.open(io.BytesIO(zf.read(mf))) as pil_im:
                assert pil_im.mode != "CMYK", f"CMYK image leaked into DOCX: {mf}"
                rgb_im = pil_im.convert("RGB")
                # Check corner pixel of the 2:1 RGBA image is bright white (not black!)
                if abs((rgb_im.width / float(rgb_im.height)) - 2.0) < 0.1:
                    r, g, b = rgb_im.getpixel((2, 2))
                    assert r > 240 and g > 240 and b > 240, f"Transparent background turned dark: {(r,g,b)}"
                    white_corner_found = True
        assert white_corner_found


# ---------------------------------------------------------------------------
# 8. OCR Routing, NullOCR Fallback, & Single-Page Exception Isolation
# ---------------------------------------------------------------------------


def test_ocr_routing_fallback_and_exception_isolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pdf_path = tmp_path / "scanned_and_native.pdf"
    pdf = pymupdf.open()

    # Page 1: Pure image (SCANNED) with simulated dark text bars (non-blank scan)
    p1 = pdf.new_page(width=595, height=842)
    scan_im = Image.new("RGB", (600, 850), (255, 255, 255))
    s_px = scan_im.load()
    for ry in range(120, 420, 48):
        for y in range(ry, ry + 14):
            for x in range(60, 520):
                s_px[x, y] = (24, 24, 24)
    sb = io.BytesIO()
    scan_im.save(sb, format="PNG")
    p1.insert_image(p1.rect, stream=sb.getvalue())

    # Page 2: Native text
    p2 = pdf.new_page(width=595, height=842)
    p2.insert_text((60, 100), "第二页原生正文内容完整保留。", fontsize=12, **_cjk_font_kwargs())

    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions(ocr_mode=OCRMode.AUTO)
    pre = preprocess_pdf(pdf_path, opts)
    assert pre.page_analyses[0].page_type == PageType.SCANNED
    assert pre.page_analyses[1].page_type == PageType.NATIVE

    # (A) With mock OCR backend -> page 1 becomes editable OCR text
    mock_ocr = _MockOCRBackend(
        lines=[
            OCRLine(
                text="扫描页离线识别正文段落",
                bbox=(100.0, 120.0, 500.0, 160.0),
                words=[OCRWord(text="扫描页离线识别正文段落", bbox=(100.0, 120.0, 500.0, 160.0))],
            )
        ]
    )
    doc_ocr, stats_ocr = convert_flowing(pre, opts, mock_ocr)
    assert stats_ocr.ocr_pages == 1
    assert stats_ocr.native_pages == 1
    txt_ocr = "\n".join(p.text for p in doc_ocr.paragraphs)
    assert "扫描页离线识别正文段落" in txt_ocr
    assert "第二页原生正文内容完整保留" in txt_ocr

    # (B) With NullOCRBackend -> page 1 embeds crisp image with warning, never blank
    doc_fb, stats_fb = convert_flowing(pre, opts, NullOCRBackend())
    assert stats_fb.ocr_pages == 0
    assert stats_fb.fallback_pages == 1
    assert stats_fb.images_embedded >= 1
    assert any("OCR" in w for w in stats_fb.warnings)

    # (C) Single-page exception isolation: force native parser error on page 2 only
    orig_parse = flowing_converter._parse_native_page_to_ir

    def _boom_on_p1(*args: Any, **kwargs: Any) -> Any:
        page_index = args[2]
        if page_index == 1:
            raise RuntimeError("Simulated native parse crash")
        return orig_parse(*args, **kwargs)

    monkeypatch.setattr(flowing_converter, "_parse_native_page_to_ir", _boom_on_p1)
    doc_iso, stats_iso = convert_flowing(pre, opts, mock_ocr)
    assert stats_iso.converted_pages == 2
    assert any("降级" in w for w in stats_iso.warnings)
    iso_txt = "\n".join(p.text for p in doc_iso.paragraphs)
    assert "扫描页离线识别正文段落" in iso_txt
    assert "第二页原生正文内容完整保留" in iso_txt


# ---------------------------------------------------------------------------
# 9. Pipeline End-to-End: Emoji Path, Errors, Encryption, Page Range, Cancel
# ---------------------------------------------------------------------------


def test_pipeline_end_to_end_and_error_handling(tmp_path: Path) -> None:
    # (A) Unicode / Space / Emoji path conversion + progress callbacks + atomic save
    emoji_pdf = tmp_path / "中文 路径(测试)_🚀.pdf"
    pdf = pymupdf.open()
    for i in range(4):
        p = pdf.new_page(width=595, height=842)
        p.insert_text((60, 100), f"第 {i + 1} 页测试正文内容。", fontsize=12, **_cjk_font_kwargs())
    pdf.save(str(emoji_pdf))
    pdf.close()

    out_docx = tmp_path / "输出 报告_🚀.docx"
    progress_events: list[ConvertProgress] = []
    report = run_conversion(
        emoji_pdf,
        out_docx,
        ConvertOptions(page_range="2-3"),
        task_id="t-emoji",
        on_progress=progress_events.append,
    )
    assert report.is_success
    assert report.task_id == "t-emoji"
    assert report.total_pages == 2
    assert report.converted_pages == 2
    assert out_docx.exists() and report.output_size_bytes > 0
    assert not list(tmp_path.glob("~inkflow_*.tmp"))
    assert len(progress_events) >= 3
    assert progress_events[-1].percent == 100.0

    loaded = Document(str(out_docx))
    joined = "\n".join(p.text for p in loaded.paragraphs)
    assert "第 2 页" in joined and "第 3 页" in joined
    assert "第 1 页" not in joined and "第 4 页" not in joined

    # (B) Encrypted PDF: missing password -> wrong password -> correct password
    enc_pdf = tmp_path / "encrypted.pdf"
    pdf = pymupdf.open()
    p = pdf.new_page()
    p.insert_text((60, 100), "Encrypted Secret Content", fontsize=12)
    pdf.save(
        str(enc_pdf),
        encryption=pymupdf.PDF_ENCRYPT_AES_256,
        user_pw="open123",
        owner_pw="owner456",
    )
    pdf.close()

    pf_locked = run_preflight(enc_pdf)
    assert pf_locked.error_code == ErrorCode.ERR_PASSWORD_REQUIRED

    rep_req = run_conversion(enc_pdf, tmp_path / "enc_out.docx", ConvertOptions())
    assert rep_req.error_code == ErrorCode.ERR_PASSWORD_REQUIRED
    assert rep_req.status == QueueItemStatus.FAILED

    rep_wrong = run_conversion(enc_pdf, tmp_path / "enc_out.docx", ConvertOptions(), password="wrong")
    assert rep_wrong.error_code == ErrorCode.ERR_WRONG_PASSWORD

    rep_ok = run_conversion(enc_pdf, tmp_path / "enc_ok.docx", ConvertOptions(), password="open123")
    assert rep_ok.is_success
    assert "Encrypted Secret Content" in "\n".join(p.text for p in Document(str(tmp_path / "enc_ok.docx")).paragraphs)

    # (C) Missing, empty, corrupted files
    assert run_conversion(tmp_path / "nope.pdf", tmp_path / "a.docx").error_code == ErrorCode.ERR_FILE_NOT_FOUND

    empty_pdf = tmp_path / "empty.pdf"
    empty_pdf.write_bytes(b"")
    assert run_conversion(empty_pdf, tmp_path / "b.docx").error_code == ErrorCode.ERR_EMPTY_FILE

    bad_pdf = tmp_path / "corrupt.pdf"
    bad_pdf.write_bytes(b"NOT A VALID PDF FILE AT ALL")
    assert run_conversion(bad_pdf, tmp_path / "c.docx").error_code == ErrorCode.ERR_INVALID_PDF

    # (D) Cooperative cancellation mid-conversion leaves ZERO .tmp files
    cancel_ev = threading.Event()
    big_pdf = tmp_path / "cancel_test.pdf"
    pdf = pymupdf.open()
    for i in range(12):
        p = pdf.new_page()
        p.insert_text((60, 100), f"Cancel test page {i + 1}", fontsize=11)
    pdf.save(str(big_pdf))
    pdf.close()

    def _cancel_at_page_3(prog: ConvertProgress) -> None:
        if prog.current_page >= 3:
            cancel_ev.set()

    cancel_out = tmp_path / "cancelled.docx"
    rep_cancel = run_conversion(
        big_pdf,
        cancel_out,
        ConvertOptions(),
        on_progress=_cancel_at_page_3,
        cancel_event=cancel_ev,
    )
    assert rep_cancel.status == QueueItemStatus.CANCELLED
    assert rep_cancel.error_code == ErrorCode.ERR_CANCELLED
    assert not cancel_out.exists()
    assert not list(tmp_path.glob("~inkflow_*.tmp"))


# ---------------------------------------------------------------------------
# 10. V1.1 Official CJK Font Aliases & >=3 Column-Space Preservation
# ---------------------------------------------------------------------------


def test_v11_cjk_official_fonts_and_fake_space_3plus_preservation() -> None:
    from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces, map_pdf_font

    # Founder (方正) / Sinotype (华文) / SourceHan (思源) / HarmonyOS (鸿蒙) mappings
    assert map_pdf_font("ABCDEE+FZFSJW--GB1-0")[1] == "FangSong"
    assert map_pdf_font("STFangsong")[1] == "FangSong"
    assert map_pdf_font("STFANGSO")[1] == "FangSong"
    assert map_pdf_font("BCDEFG+FZKTK--GBK1-0")[1] == "KaiTi"
    assert map_pdf_font("STKaiti")[1] == "KaiTi"
    assert map_pdf_font("CDEFGH+FZHTJW--GB1-0")[1] == "SimHei"
    assert map_pdf_font("STHeiti")[1] == "SimHei"
    assert map_pdf_font("STXihei")[1] == "SimHei"
    assert map_pdf_font("DEFGHI+FZSSJW--GB1-0")[1] == "SimSun"
    assert map_pdf_font("EFGHIJ+FZXBSJW--GB1-0")[1] == "SimSun"
    assert map_pdf_font("STSong")[1] == "SimSun"
    assert map_pdf_font("STZhongsong")[1] == "SimSun"
    assert map_pdf_font("STZHONGS")[1] == "SimSun"
    assert map_pdf_font("SourceHanSansSC-Regular")[1] == "Microsoft YaHei"
    assert map_pdf_font("SourceHanSerifSC-Bold")[1] == "SimSun"
    assert map_pdf_font("HarmonyOS_Sans_SC_Medium")[1] == "Microsoft YaHei"

    # 1-2 fake spaces between CJK ideographs/punctuation are cleaned
    assert clean_cjk_fake_spaces("公  文 ， 格  式  测 试 。") == "公文，格式测试。"
    # >=3 consecutive spaces and \t used in official subtitles/sign-offs are strictly preserved
    assert (
        clean_cjk_fake_spaces("墨研字〔2026〕18号   签发人：王五")
        == "墨研字〔2026〕18号   签发人：王五"
    )
    assert (
        clean_cjk_fake_spaces("墨研字〔2026〕18号    签发日期：2026年11月")
        == "墨研字〔2026〕18号    签发日期：2026年11月"
    )
    assert clean_cjk_fake_spaces("主送机关\t抄送机关") == "主送机关\t抄送机关"


# ---------------------------------------------------------------------------
# 11. V1.1 Official Doc Centering, \u3000 Indent, Justify, Orphan Punct & Hanging Lists
# ---------------------------------------------------------------------------


def test_v11_official_doc_centering_u3000_indent_justify_and_hanging_lists(tmp_path: Path) -> None:
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from tests.benchmark.verify_docx import check_layer1_opc

    pdf_path = tmp_path / "official_doc_v11.pdf"
    pdf = pymupdf.open()
    page = pdf.new_page(width=595, height=842)
    f_cjk = pymupdf.Font("china-s")

    margin = 56.0
    content_w = 595.0 - 2 * margin  # 483pt

    # 1. Centered red official header & 4-space subtitle separated by red rule
    title_txt = "关于全面提升文档流式转换排版质量的通告"
    tw = pymupdf.TextWriter(page.rect)
    t_w = f_cjk.text_length(title_txt, fontsize=18)
    tw.append((margin + (content_w - t_w) / 2.0, 74.0), title_txt, font=f_cjk, fontsize=18)
    tw.write_text(page, color=(0.78, 0.08, 0.08))

    sub_txt = "墨办发〔2026〕42号    签发人：李明"
    tw_sub = pymupdf.TextWriter(page.rect)
    s_w = f_cjk.text_length(sub_txt, fontsize=10.5)
    tw_sub.append((margin + (content_w - s_w) / 2.0, 98.0), sub_txt, font=f_cjk, fontsize=10.5)
    tw_sub.write_text(page, color=(0.30, 0.30, 0.30))

    page.draw_line((margin, 108.0), (595.0 - margin, 108.0), color=(0.78, 0.08, 0.08), width=1.5)

    # 2. Fullwidth \u3000\u3000 first-line indent + multi-line flush-right justify + wrapped lone colon '：'
    tw_body = pymupdf.TextWriter(page.rect)
    # Build two full-width lines reaching ~x=538 plus a wrapped lone colon '：' on line 3
    line1 = "\u3000\u3000各级研发部门应当严格落实版面几何还原标准，全面保障公文标题居中与首行缩进准确无误，现将要求明确如下"
    # Trim/pad line1 & line2 so both non-final lines reach within ~10pt of 539.0
    while f_cjk.text_length(line1, fontsize=11.0) > content_w:
        line1 = line1[:-1]
    line2 = "各模块负责人须在版本发布前完成静态合规校验与端到端回归测试，严禁任何排版退化问题流入正式生产环境"
    while f_cjk.text_length(line2, fontsize=11.0) > content_w:
        line2 = line2[:-1]
    tw_body.append((margin, 138.0), line1, font=f_cjk, fontsize=11.0)
    tw_body.append((margin, 158.0), line2, font=f_cjk, fontsize=11.0)
    tw_body.append((margin, 178.0), "：", font=f_cjk, fontsize=11.0)
    tw_body.write_text(page, color=(0.1, 0.1, 0.1))

    # 3. Hanging-indent lists: 2-line "1. " item, circled "①", parenthesized "⑴", tight "•项目"
    tw_list = pymupdf.TextWriter(page.rect)
    l1_a = "1. 多行悬挂列表第一行内容延伸至页边用于验证续行不会因左缩进右移而被误拆分为两段，"
    while f_cjk.text_length(l1_a, fontsize=10.5) > content_w - 12.0:
        l1_a = l1_a[:-1]
    l1_b = "第二行与首行正文对齐并合并为完整单条列表且生成原生悬挂缩进。"
    tw_list.append((margin + 12.0, 212.0), l1_a, font=f_cjk, fontsize=10.5)
    tw_list.append((margin + 28.0, 230.0), l1_b, font=f_cjk, fontsize=10.5)
    tw_list.append((margin + 12.0, 254.0), "①带圈数字列表项完整保留原序号且写入悬挂缩进。", font=f_cjk, fontsize=10.5)
    tw_list.append((margin + 12.0, 276.0), "⑴括号数字列表项完整保留原序号且不附加自动编号。", font=f_cjk, fontsize=10.5)
    tw_list.append((margin + 12.0, 298.0), "•紧邻无空格项目符号独立成段不与上文粘连。", font=f_cjk, fontsize=10.5)
    tw_list.write_text(page, color=(0.1, 0.1, 0.1))

    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions()
    pre = preprocess_pdf(pdf_path, opts)
    doc, _ = convert_flowing(pre, opts, NullOCRBackend())

    out_docx = tmp_path / "official_doc_v11.docx"
    doc.save(str(out_docx))
    assert check_layer1_opc(out_docx).passed

    paras = [p for p in doc.paragraphs if p.text.strip()]
    # Verify centered header & subtitle + preserved 4 spaces
    p_title = next(p for p in paras if "通告" in p.text)
    p_sub = next(p for p in paras if "墨办发" in p.text)
    assert p_title.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert p_sub.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert "42号    签发人" in p_sub.text
    assert p_sub.paragraph_format.first_line_indent in (None, 0)

    # Verify \u3000\u3000 converted to firstLine indent (no raw \u3000 left), justified, and lone '：' merged!
    assert not any(p.text.strip() == "：" for p in paras), "Orphan colon must merge into preceding paragraph!"
    p_body = next(p for p in paras if "各级研发部门" in p.text)
    assert "\u3000" not in p_body.text
    assert p_body.text.endswith("：")
    assert p_body.alignment == WD_ALIGN_PARAGRAPH.JUSTIFY
    assert p_body.paragraph_format.first_line_indent is not None
    assert p_body.paragraph_format.first_line_indent.pt >= 18.0

    # Verify 2-line hanging list stayed ONE paragraph and all list markers have w:hanging & zero w:numPr
    p_l1 = next(p for p in paras if p.text.startswith("1."))
    assert "第二行与首行正文对齐" in p_l1.text
    for prefix in ("1.", "①", "⑴", "•紧邻"):
        lp = next(p for p in paras if p.text.startswith(prefix))
        p_xml = etree.tostring(lp._p, encoding="unicode")
        assert "w:hanging=" in p_xml, f"Missing w:hanging on list {prefix}: {p_xml}"
        assert "numPr" not in p_xml, f"Forbidden w:numPr found on list {prefix}"


# ---------------------------------------------------------------------------
# 12. V1.1 Character Rich Styles: Superscript/Subscript, Highlight/Shading & Strikethrough
# ---------------------------------------------------------------------------


def test_v11_rich_char_styles_scripts_highlight_and_strikethrough(tmp_path: Path) -> None:
    from tests.benchmark.verify_docx import check_layer1_opc

    pdf_path = tmp_path / "rich_char_styles.pdf"
    pdf = pymupdf.open()
    page = pdf.new_page(width=595, height=842)
    f_cjk = pymupdf.Font("china-s")

    # 1. Separate-glyph superscript & subscript: "面积 100 m²，水分子 H₂O，文献[1]"
    tw = pymupdf.TextWriter(page.rect)
    tw.append((60.0, 90.0), "实验面积 100 m", font=f_cjk, fontsize=12.0)
    tw.append((146.0, 84.5), "2", font=f_cjk, fontsize=7.0)  # Superscript 2
    tw.append((154.0, 90.0), "，溶剂 H", font=f_cjk, fontsize=12.0)
    tw.append((203.0, 93.0), "2", font=f_cjk, fontsize=7.0)  # Subscript 2
    tw.append((209.0, 90.0), "O，参见文献", font=f_cjk, fontsize=12.0)
    tw.append((276.0, 84.5), "[1]", font=f_cjk, fontsize=7.0)  # Superscript [1]
    tw.write_text(page, color=(0.05, 0.05, 0.05))

    # 2. Inline background highlight fill rectangle + PDF /Highlight annotation
    page.draw_rect(pymupdf.Rect(58.0, 126.0, 136.0, 144.0), fill=(1.0, 0.95, 0.55), width=0)
    tw2 = pymupdf.TextWriter(page.rect)
    tw2.append((60.0, 140.0), "行内底色胶囊", font=f_cjk, fontsize=12.0)
    tw2.append((150.0, 140.0), "与标准批注高亮文本", font=f_cjk, fontsize=12.0)
    tw2.write_text(page, color=(0.05, 0.05, 0.05))
    hl_annot = page.add_highlight_annot(pymupdf.Rect(150.0, 126.0, 262.0, 144.0))
    hl_annot.set_colors(stroke=(0.65, 0.95, 0.70))
    hl_annot.update()

    # 3. Mid-glyph horizontal strikethrough stroke + PDF /StrikeOut annotation
    tw3 = pymupdf.TextWriter(page.rect)
    tw3.append((60.0, 185.0), "已废止旧条款", font=f_cjk, fontsize=12.0)
    tw3.append((150.0, 185.0), "正常保留条款", font=f_cjk, fontsize=12.0)
    tw3.append((240.0, 185.0), "批注删除词条", font=f_cjk, fontsize=12.0)
    tw3.write_text(page, color=(0.05, 0.05, 0.05))
    # Draw horizontal strike line right through the middle of "已废止旧条款" (bbox ~ y=172..186 -> mid y=179.5)
    page.draw_line((59.0, 179.5), (134.0, 179.5), color=(0.1, 0.1, 0.1), width=0.9)
    so_annot = page.add_strikeout_annot(pymupdf.Rect(240.0, 172.0, 315.0, 187.0))
    so_annot.update()

    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions()
    pre = preprocess_pdf(pdf_path, opts)
    doc, _ = convert_flowing(pre, opts, NullOCRBackend())

    out_docx = tmp_path / "rich_char_styles.docx"
    doc.save(str(out_docx))
    assert check_layer1_opc(out_docx).passed

    # Check superscript & subscript runs + font size compensation (not shrunk twice)
    sup_texts = [r.text for p in doc.paragraphs for r in p.runs if r.font.superscript]
    sub_texts = [r.text for p in doc.paragraphs for r in p.runs if r.font.subscript]
    assert any("2" in t for t in sup_texts)
    assert any("[1]" in t for t in sup_texts)
    assert any("2" in t for t in sub_texts)
    for p in doc.paragraphs:
        for r in p.runs:
            if r.font.superscript or r.font.subscript:
                assert r.font.size is not None and r.font.size.pt >= 10.0

    # Check inline shading (<w:shd w:fill="..."/>) on both vector rect & /Highlight annot
    shaded_texts: list[str] = []
    for p in doc.paragraphs:
        for r in p.runs:
            shd = r._r.find(qn("w:rPr"))
            shd_el = shd.find(qn("w:shd")) if shd is not None else None
            if shd_el is not None and shd_el.get(qn("w:fill")):
                shaded_texts.append(r.text)
    shaded_joined = "".join(shaded_texts)
    assert "行内底色胶囊" in shaded_joined
    assert "批注高亮文本" in shaded_joined

    # Check strikethrough (<w:strike/>) on both vector line & /StrikeOut annot, but NOT on normal text
    struck_texts = "".join(r.text for p in doc.paragraphs for r in p.runs if r.font.strike)
    unstruck_texts = "".join(r.text for p in doc.paragraphs for r in p.runs if not r.font.strike)
    assert "已废止旧条款" in struck_texts
    assert "批注删除词条" in struck_texts
    assert "正常保留条款" in unstruck_texts


# ---------------------------------------------------------------------------
# 13. V1.1 Tables: Dual-Header 3-Line vs Modern H-Line vs Zebra Borderless & Red Ink
# ---------------------------------------------------------------------------


def test_v11_tables_dual_header_three_line_vs_hline_vs_zebra_and_red_cells(tmp_path: Path) -> None:
    from tests.benchmark.verify_docx import check_layer1_opc

    pdf_path = tmp_path / "tables_v11_fidelity.pdf"
    pdf = pymupdf.open()
    f_cjk = pymupdf.Font("china-s")

    # ---- Page 1: (A) Dual-header classic 3-line table + (B) Modern horizontal-line table with red/green cells ----
    p1 = pdf.new_page(width=595, height=842)
    p1.insert_text((60, 55), "表A：双行复合表头学术三线表", fontsize=12, fontname="china-s")

    # 3 full-width rules only: y=75 (top), y=125 (below 2-row header), y=215 (bottom)
    p1.draw_line((60, 75), (530, 75), color=(0, 0, 0), width=1.5)
    p1.draw_line((210, 100), (530, 100), color=(0, 0, 0), width=0.6)  # Partial cmidrule under spanned header
    p1.draw_line((60, 125), (530, 125), color=(0, 0, 0), width=0.8)
    p1.draw_line((60, 215), (530, 215), color=(0, 0, 0), width=1.5)

    # Header row 0 & row 1
    p1.insert_text((75, 95), "实验组别", fontsize=10, fontname="china-s")
    p1.insert_text((315, 93), "双阶段精度与速度指标", fontsize=10, fontname="china-s")
    p1.insert_text((235, 118), "Q1准确率", fontsize=9.5, fontname="china-s")
    p1.insert_text((405, 118), "Q2准确率", fontsize=9.5, fontname="china-s")
    # 3 data rows
    for idx, (gname, v1, v2) in enumerate(
        [("基线组A", "91.0%", "92.4%"), ("增强组B", "96.5%", "97.8%"), ("终版组C", "99.1%", "99.4%")]
    ):
        ry = 148 + idx * 26
        p1.insert_text((75, ry), gname, fontsize=10, fontname="china-s")
        p1.insert_text((240, ry), v1, fontsize=10, fontname="china-s")
        p1.insert_text((410, ry), v2, fontsize=10, fontname="china-s")

    # Table B: Separated by a section heading ("二、...") rather than "表B：" to verify _split_rule_group_by_prose!
    p1.insert_text((60, 260), "二、现代纯横线财务损益报表（含红字负数与绿字增长）", fontsize=12, fontname="china-s")
    hline_ys = [285.0, 313.0, 341.0, 369.0, 397.0, 425.0]
    for hy in hline_ys:
        p1.draw_line((60, hy), (530, hy), color=(0.35, 0.35, 0.35), width=0.7)

    b_rows = [
        (("科目名称", (0.1, 0.1, 0.1)), ("本期金额", (0.1, 0.1, 0.1)), ("同比变动", (0.1, 0.1, 0.1))),
        (("主营收入", (0.1, 0.1, 0.1)), ("1,280万", (0.1, 0.1, 0.1)), ("+18.4%", (0.08, 0.55, 0.20))),
        (("研发投入", (0.1, 0.1, 0.1)), ("420万", (0.1, 0.1, 0.1)), ("-12.5%", (0.82, 0.10, 0.10))),
        (("运营成本", (0.1, 0.1, 0.1)), ("310万", (0.1, 0.1, 0.1)), ("-6.2%", (0.82, 0.10, 0.10))),
        (("净利润额", (0.1, 0.1, 0.1)), ("550万", (0.1, 0.1, 0.1)), ("+24.0%", (0.08, 0.55, 0.20))),
    ]
    b_xs = [75.0, 245.0, 415.0]
    for r_i, r_cells in enumerate(b_rows):
        ty = hline_ys[r_i] + 19.0
        for c_i, (txt, col_rgb) in enumerate(r_cells):
            tw_b = pymupdf.TextWriter(p1.rect)
            tw_b.append((b_xs[c_i], ty), txt, font=f_cjk, fontsize=10.0)
            tw_b.write_text(p1, color=col_rgb)

    # ---- Page 2: (C) Borderless Zebra-Striped Modern Table (ZERO strokes, pure fill bands) ----
    p2 = pdf.new_page(width=595, height=842)
    p2.insert_text((60, 60), "表C：纯色块无框线斑马纹现代报表", fontsize=12, fontname="china-s")

    z_ys = [85.0, 115.0, 145.0, 175.0, 205.0, 235.0]
    # Header fill (#DDE7F5) + alternating zebra fills (#F3F6FA on rows 2 & 4)
    p2.draw_rect(pymupdf.Rect(60, z_ys[0], 530, z_ys[1]), fill=(0.87, 0.91, 0.96), width=0)
    p2.draw_rect(pymupdf.Rect(60, z_ys[2], 530, z_ys[3]), fill=(0.95, 0.96, 0.98), width=0)
    p2.draw_rect(pymupdf.Rect(60, z_ys[4], 530, z_ys[5]), fill=(0.95, 0.96, 0.98), width=0)

    z_rows = [
        ("区域编码", "节点城市", "可用率", "延迟均值"),
        ("CN-EAST", "上海节点", "99.99%", "11ms"),
        ("CN-NORTH", "北京节点", "99.98%", "14ms"),
        ("CN-SOUTH", "深圳节点", "99.99%", "12ms"),
        ("CN-WEST", "成都节点", "99.97%", "19ms"),
    ]
    z_xs = [72.0, 200.0, 335.0, 445.0]
    for r_i, r_vals in enumerate(z_rows):
        ty = z_ys[r_i] + 20.0
        for c_i, val in enumerate(r_vals):
            p2.insert_text((z_xs[c_i], ty), val, fontsize=10.0, fontname="china-s")

    pdf.save(str(pdf_path))
    pdf.close()

    opts = ConvertOptions(enhance_tables=True)
    raw_bytes = pdf_path.read_bytes()
    p1_tables = detect_and_enhance_tables(raw_bytes, 0, opts)
    p2_tables = detect_and_enhance_tables(raw_bytes, 1, opts)

    assert len(p1_tables) == 2
    tb_a, tb_b = p1_tables[0], p1_tables[1]
    assert tb_a.is_three_line is True and tb_a.has_inside_h is False
    assert tb_a.header_rows == 2

    assert tb_b.is_three_line is False and tb_b.has_inside_h is True
    b_colors = {c.text: c.color_hex for c in tb_b.cells if not c.is_merged_continuation and c.color_hex}
    assert "-12.5%" in b_colors and b_colors["-12.5%"] == "D11A1A"
    assert "+18.4%" in b_colors and b_colors["+18.4%"] == "148C33"

    assert len(p2_tables) == 1
    tb_c = p2_tables[0]
    assert tb_c.has_borders is False and tb_c.is_three_line is False and tb_c.has_inside_h is False
    row_bgs = {r: [c.bg_color for c in tb_c.cells if c.row == r] for r in range(tb_c.rows)}
    assert all(bg is not None for bg in row_bgs[0])  # Header shaded
    assert all(bg is None for bg in row_bgs[1])  # Odd row white
    assert all(bg is not None for bg in row_bgs[2])  # Even row zebra shaded

    # Full conversion & OOXML verification
    pre = preprocess_pdf(pdf_path, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())
    _verify_all_tables_layer1(doc)
    out_docx = tmp_path / "tables_v11_fidelity.docx"
    doc.save(str(out_docx))
    assert check_layer1_opc(out_docx).passed
    assert stats.tables_detected == 3
    para_blob = "\n".join(p.text for p in doc.paragraphs)
    assert "二、现代纯横线财务损益报表" in para_blob

    # Table A: 2 w:tblHeader rows, insideH="none"
    tbl_a_el = doc.tables[0]._tbl
    hdr_flags_a = [tr.find(f"{qn('w:trPr')}/{qn('w:tblHeader')}") is not None for tr in tbl_a_el.findall(qn("w:tr"))]
    assert hdr_flags_a[:2] == [True, True] and not any(hdr_flags_a[2:])
    assert tbl_a_el.find(f"{qn('w:tblPr')}/{qn('w:tblBorders')}/{qn('w:insideH')}").get(qn("w:val")) == "none"

    # Table B: insideH="single", insideV="none", red & green w:color preserved
    tbl_b_el = doc.tables[1]._tbl
    assert tbl_b_el.find(f"{qn('w:tblPr')}/{qn('w:tblBorders')}/{qn('w:insideH')}").get(qn("w:val")) == "single"
    assert tbl_b_el.find(f"{qn('w:tblPr')}/{qn('w:tblBorders')}/{qn('w:insideV')}").get(qn("w:val")) == "none"
    xml_b = etree.tostring(tbl_b_el, encoding="unicode")
    assert "D11A1A" in xml_b and "148C33" in xml_b

    # Table C: borderless zebra table hides all gridlines (val="none") while preserving w:shd
    tbl_c_el = doc.tables[2]._tbl
    borders_c = tbl_c_el.find(f"{qn('w:tblPr')}/{qn('w:tblBorders')}")
    for slot in ("top", "bottom", "left", "right", "insideH", "insideV"):
        assert borders_c.find(qn(f"w:{slot}")).get(qn("w:val")) == "none"
    assert "w:shd" in etree.tostring(tbl_c_el, encoding="unicode")


# ---------------------------------------------------------------------------
# 14. V1.1 Smart Image Downsampling (<0.2% AR Error), Scan Compression & Zero cv2
# ---------------------------------------------------------------------------


def test_v11_smart_image_downsampling_and_scanned_fallback_compression(tmp_path: Path) -> None:
    import random
    import sys
    from tests.benchmark.verify_docx import check_layer1_opc

    # 1. Large 3000x2000 continuous-tone photo placed in 360x240pt (5x3.33in -> 240 DPI = 1200x800px)
    rng = random.Random(202611)
    # Generate noisy photographic gradient quickly from random 300x200 upscaled + pixel grain
    small_photo = Image.new("RGB", (300, 200))
    s_px = small_photo.load()
    for y in range(200):
        for x in range(300):
            s_px[x, y] = (
                (x * 210 // 300 + rng.randint(0, 40)) % 256,
                (y * 190 // 200 + rng.randint(0, 45)) % 256,
                ((x + y) * 120 // 500 + rng.randint(0, 50)) % 256,
            )
    big_photo = small_photo.resize((3000, 2000), Image.Resampling.BICUBIC)
    photo_png_buf = io.BytesIO()
    big_photo.save(photo_png_buf, format="PNG")
    raw_photo_png_bytes = photo_png_buf.getvalue()

    photo_pdf = tmp_path / "photo_downsample.pdf"
    pdf = pymupdf.open()
    pg = pdf.new_page(width=595, height=842)
    pg.insert_text((60, 60), "高分辨率实拍大图智能降采样测试", fontsize=12, fontname="china-s")
    pg.insert_image(pymupdf.Rect(60, 90, 420, 330), stream=raw_photo_png_bytes)  # 360x240pt (AR=1.5000)
    pdf.save(str(photo_pdf))
    pdf.close()

    opts = ConvertOptions(keep_images=True)
    pre = preprocess_pdf(photo_pdf, opts)
    doc, stats = convert_flowing(pre, opts, NullOCRBackend())
    assert stats.images_embedded == 1
    photo_docx = tmp_path / "photo_downsample.docx"
    doc.save(str(photo_docx))
    assert check_layer1_opc(photo_docx).passed

    with zipfile.ZipFile(photo_docx, "r") as zf:
        medias = [n for n in zf.namelist() if n.startswith("word/media/")]
        assert len(medias) == 1
        with Image.open(io.BytesIO(zf.read(medias[0]))) as out_im:
            assert out_im.format == "JPEG"
            w_out, h_out = out_im.size
            assert 600 <= max(w_out, h_out) <= 1210
            ar_err = abs((w_out / float(h_out)) - 1.5) / 1.5
            assert ar_err < 0.002, f"Aspect ratio error {ar_err:.5f} >= 0.2%"

    # 2. Scanned page image-fallback size reduction >= 70% vs lossless PNG
    import numpy as np

    np_rng = np.random.default_rng(202611)
    # Realistic 2000x1500 grayscale-tinted paper scan with mild sensor grain (PNG ~3.5 MB vs JPEG q=85 ~450 KB)
    grain = np_rng.integers(228, 252, size=(1500, 2000, 1), dtype=np.uint8)
    paper_arr = np.repeat(grain, 3, axis=2)
    # Add dark simulated text bars
    for row_y in range(180, 1320, 65):
        paper_arr[row_y : row_y + 18, 180:1820, :] = 28
    scan_noise = Image.fromarray(paper_arr, mode="RGB")
    scan_png_buf = io.BytesIO()
    scan_noise.save(scan_png_buf, format="PNG")
    raw_scan_png_size = len(scan_png_buf.getvalue())

    scan_pdf = tmp_path / "noisy_scan.pdf"
    pdf2 = pymupdf.open()
    spg = pdf2.new_page(width=842, height=595)
    spg.insert_image(spg.rect, stream=scan_png_buf.getvalue())
    pdf2.save(str(scan_pdf))
    pdf2.close()

    pre_scan = preprocess_pdf(scan_pdf, ConvertOptions(ocr_mode=OCRMode.AUTO))
    doc_scan, stats_scan = convert_flowing(pre_scan, ConvertOptions(ocr_mode=OCRMode.AUTO), NullOCRBackend())
    assert stats_scan.fallback_pages == 1
    scan_docx = tmp_path / "noisy_scan.docx"
    doc_scan.save(str(scan_docx))
    assert check_layer1_opc(scan_docx).passed
    assert scan_docx.stat().st_size < raw_scan_png_size * 0.30, (
        f"Expected >70% size drop: docx={scan_docx.stat().st_size} vs raw_png={raw_scan_png_size}"
    )

    # 3. Verify zero cv2 import in flowing/table/cjk/ir/book_filter modules
    for mod_name in (
        "inkflow_pdf.engine.ir",
        "inkflow_pdf.engine.cjk_fonts",
        "inkflow_pdf.engine.table_enhancer",
        "inkflow_pdf.engine.flowing_converter",
        "inkflow_pdf.engine.book_filter",
    ):
        mod = sys.modules[mod_name]
        assert "cv2" not in mod.__dict__


# ---------------------------------------------------------------------------
# 15. V1.2 BookPageRole Filtering (Pass A Pre-OCR & Pass B State Machine)
# ---------------------------------------------------------------------------


def _make_ocr_para(
    text: str,
    *,
    x0: float = 54.0,
    y0: float = 100.0,
    x1: float = 350.0,
    y1: float = 116.0,
    fs: float = 10.5,
    align: str = "left",
    heading_level: int = 0,
    first_line_indent_pt: float = 0.0,
    left_indent_pt: float = 0.0,
    is_toc_entry: bool = False,
    is_toc_subtitle: bool = False,
    is_footnote: bool = False,
    tab_stops: list[tuple[float, str, str]] | None = None,
) -> Any:
    from inkflow_pdf.engine.ir import ParagraphBlock, TextSpan

    return ParagraphBlock(
        text=text,
        bbox=(x0, y0, x1, y1),
        spans=[TextSpan(text=text, font_size_pt=fs)],
        font_size_pt=fs,
        alignment=align,
        heading_level=heading_level,
        first_line_indent_pt=first_line_indent_pt,
        left_indent_pt=left_indent_pt,
        is_toc_entry=is_toc_entry,
        is_toc_subtitle=is_toc_subtitle,
        is_footnote=is_footnote,
        tab_stops=list(tab_stops or []),
    )


def test_v12_book_filter_pass_a_cover_spine_blank() -> None:
    import numpy as np

    from inkflow_pdf.engine.book_filter import (
        BookPageRole,
        classify_pre_ocr_role,
        should_skip_page_before_ocr,
    )

    body_geom = PageGeometry(page_index=0, width_pt=405.0, height_pt=595.0)
    spine_geom = PageGeometry(page_index=11, width_pt=60.0, height_pt=594.0)
    jacket_geom = PageGeometry(page_index=12, width_pt=596.0, height_pt=1460.0)

    # 1. Pure white blank image -> BLANK (always skipped even when body_only=False!)
    white_img = np.full((300, 200, 3), 255, dtype=np.uint8)
    assert classify_pre_ocr_role(2, 13, body_geom, white_img, median_geom=body_geom) == BookPageRole.BLANK
    skip_default, role_default = should_skip_page_before_ocr(
        2, 13, body_geom, 405.0, 595.0, white_img, [], ConvertOptions(body_only=False)
    )
    assert skip_default is True and role_default == BookPageRole.BLANK

    # 2. Abnormal-size spine & unfolded dust jacket -> SPINE_JACKET
    assert classify_pre_ocr_role(11, 13, spine_geom, None, median_geom=(405.0, 595.0)) == BookPageRole.SPINE_JACKET
    assert classify_pre_ocr_role(12, 13, jacket_geom, None, median_geom=(405.0, 595.0)) == BookPageRole.SPINE_JACKET

    # Under body_only=False, spine is NOT skipped; under body_only=True, spine IS skipped
    assert should_skip_page_before_ocr(
        11, 13, spine_geom, 405.0, 595.0, None, [], ConvertOptions(body_only=False)
    )[0] is False
    skip_spine, role_spine = should_skip_page_before_ocr(
        11, 13, spine_geom, 405.0, 595.0, None, [], ConvertOptions(body_only=True)
    )
    assert skip_spine is True and role_spine == BookPageRole.SPINE_JACKET

    # 3. High-saturation color cover & back cover in first/last 3 pages
    color_cover = np.full((300, 200, 3), (35, 110, 195), dtype=np.uint8)
    assert classify_pre_ocr_role(0, 13, body_geom, color_cover, median_geom=body_geom) == BookPageRole.COVER
    assert classify_pre_ocr_role(12, 13, body_geom, color_cover, median_geom=body_geom) == BookPageRole.BACK_COVER

    # 4. Normal white-paper body text page on p.1 is NOT flagged as cover
    text_page = np.full((300, 200, 3), 252, dtype=np.uint8)
    for ry in range(30, 270, 22):
        text_page[ry : ry + 4, 25:175, :] = 30
    assert classify_pre_ocr_role(0, 13, body_geom, text_page, median_geom=body_geom) is None

    # 5. Bookmark cue for cover / back cover
    assert classify_pre_ocr_role(0, 13, body_geom, None, toc_title="外封面", median_geom=body_geom) == BookPageRole.COVER
    assert classify_pre_ocr_role(12, 13, body_geom, None, toc_title="内封底", median_geom=body_geom) == BookPageRole.BACK_COVER


def test_v12_book_filter_pass_b_roles_toc_switch_and_body_only_false() -> None:
    from inkflow_pdf.engine.book_filter import BookPageRole, filter_and_refine_ocr_pages
    from inkflow_pdf.engine.ir import PageIR, TocSpec

    def _geom(idx: int) -> PageGeometry:
        return PageGeometry(page_index=idx, width_pt=405.0, height_pt=595.0, margin_left_pt=48.0, margin_right_pt=48.0)

    def _build_book_pages() -> list[PageIR]:
        return [
            # p0: Title page (before TOC/body)
            PageIR(
                page_index=0,
                geometry=_geom(0),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("通用理论导论", y0=140, y1=164, fs=18.0, align="center"),
                    _make_ocr_para("[美] 某学者 著  张明 译", y0=200, y1=214, fs=11.0, align="center"),
                    _make_ocr_para("某科学出版社", y0=500, y1=514, fs=11.0, align="center"),
                ],
            ),
            # p1: TOC page
            PageIR(
                page_index=1,
                geometry=_geom(1),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("目 录", y0=60, y1=80, fs=15.0, align="center", heading_level=1),
                    _make_ocr_para("第一章 核心概念\t001", y0=120, y1=134, is_toc_entry=True),
                    _make_ocr_para("第二章 方法分析\t045", y0=145, y1=159, is_toc_entry=True),
                ],
            ),
            # p2: Front matter p1 (Acknowledgments + Roman I)
            PageIR(
                page_index=2,
                geometry=_geom(2),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("致 谢", y0=70, y1=88, fs=14.0, align="center"),
                    _make_ocr_para("本书得以完成要感谢许多同行与机构在研究期间给予的慷慨支持和宝贵建议。", y0=130, y1=180),
                    _make_ocr_para("I", y0=540, y1=552, fs=9.0, align="center"),
                ],
            ),
            # p3: Front matter p2 continuation (Roman II, no heading)
            PageIR(
                page_index=3,
                geometry=_geom(3),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("同时也要感谢家人在漫长写作过程中的理解与陪伴，谨以此书献给所有读者。", y0=80, y1=140),
                    _make_ocr_para("II", y0=540, y1=552, fs=9.0, align="center"),
                ],
            ),
            # p4: Chapter divider (kept & normalized to Heading 1!)
            PageIR(
                page_index=4,
                geometry=_geom(4),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("第一章", y0=200, y1=224, fs=18.0, align="center"),
                    _make_ocr_para("核心概念与理论框架", y0=240, y1=262, fs=16.0, align="center"),
                ],
            ),
            # p5: Body page 1 (Arabic 001)
            PageIR(
                page_index=5,
                geometry=_geom(5),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("本章从历史语境出发系统梳理核心概念的演变脉络，分析制度变迁与日常经验之间的张力。", y0=90, y1=160),
                    _make_ocr_para("001", y0=540, y1=552, fs=9.0, align="center"),
                ],
            ),
            # p6: Notes / References (kept by default!)
            PageIR(
                page_index=6,
                geometry=_geom(6),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("参考文献", y0=70, y1=88, fs=14.0, align="center"),
                    _make_ocr_para("Smith, J. (2018). Structural Analysis of Modern Texts. Academic Press.", y0=120, y1=150),
                ],
            ),
            # p7: Copyright / CIP page (skipped!)
            PageIR(
                page_index=7,
                geometry=_geom(7),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("图书在版编目（CIP）数据", y0=90, y1=104),
                    _make_ocr_para("ISBN 978-7-0000-0000-0", y0=120, y1=134),
                    _make_ocr_para("出版发行：某出版社  责任编辑：李华", y0=150, y1=164),
                    _make_ocr_para("开本：880×1230  印张：14.5  定价：68.00元", y0=180, y1=194),
                    _make_ocr_para("版权所有 翻印必究", y0=210, y1=224),
                ],
            ),
            # p8: Back matter (Afterword in last 15%, skipped!)
            PageIR(
                page_index=8,
                geometry=_geom(8),
                source_kind="ocr",
                blocks=[
                    _make_ocr_para("译后记", y0=70, y1=88, fs=14.0, align="center"),
                    _make_ocr_para("在翻译本书的过程中，译者反复斟酌专业术语的中文表达，力求忠实通顺。", y0=120, y1=170),
                ],
            ),
        ]

    meta = PreprocessMeta(toc=[TocSpec(level=1, title="第一章 核心概念与理论框架", page_index=4)])

    # (A) body_only=False -> ZERO pages skipped!
    kept_default, skip_default = filter_and_refine_ocr_pages(_build_book_pages(), meta, ConvertOptions(body_only=False))
    assert skip_default == 0
    assert len(kept_default) == 9

    # (B) body_only=True, body_only_keep_toc=False -> keeps ONLY chapter divider (p4), body (p5), notes/refs (p6)
    kept_body, skip_body = filter_and_refine_ocr_pages(
        _build_book_pages(), meta, ConvertOptions(body_only=True, body_only_keep_toc=False)
    )
    assert skip_body == 6
    assert [p.page_index for p in kept_body] == [4, 5, 6]
    assert kept_body[0].page_role == BookPageRole.CHAPTER_DIVIDER.value
    # Chapter divider merged cleanly into Heading 1
    assert len(kept_body[0].blocks) == 1
    assert kept_body[0].blocks[0].heading_level == 1
    assert "第一章 核心概念与理论框架" in kept_body[0].blocks[0].text
    assert kept_body[1].page_role == BookPageRole.BODY.value
    assert kept_body[2].page_role == BookPageRole.NOTES_REFS.value

    # (C) body_only=True, body_only_keep_toc=True -> also preserves TOC (p1)
    kept_with_toc, skip_with_toc = filter_and_refine_ocr_pages(
        _build_book_pages(), meta, ConvertOptions(body_only=True, body_only_keep_toc=True)
    )
    assert skip_with_toc == 5
    assert [p.page_index for p in kept_with_toc] == [1, 4, 5, 6]
    assert kept_with_toc[0].page_role == BookPageRole.TOC.value


# ---------------------------------------------------------------------------
# 16. V1.2 Blank Scanned Page Zero-JPEG Interception
# ---------------------------------------------------------------------------


def test_v12_blank_scanned_page_never_embeds_white_jpeg(tmp_path: Path) -> None:
    pdf_path = tmp_path / "blank_and_text_scan.pdf"
    pdf = pymupdf.open()

    # Page 1: Pure white 1-bit/RGB blank scan page
    p1 = pdf.new_page(width=405, height=595)
    blank_buf = io.BytesIO()
    Image.new("RGB", (500, 720), (255, 255, 255)).save(blank_buf, format="PNG")
    p1.insert_image(p1.rect, stream=blank_buf.getvalue())

    # Page 2: Non-blank scanned page with dark simulated text bars
    p2 = pdf.new_page(width=405, height=595)
    txt_im = Image.new("RGB", (500, 720), (255, 255, 255))
    tpx = txt_im.load()
    for ry in range(100, 500, 44):
        for y in range(ry, ry + 12):
            for x in range(50, 440):
                tpx[x, y] = (20, 20, 20)
    txt_buf = io.BytesIO()
    txt_im.save(txt_buf, format="PNG")
    p2.insert_image(p2.rect, stream=txt_buf.getvalue())

    pdf.save(str(pdf_path))
    pdf.close()

    mock_ocr = _MockOCRBackend(
        lines=[
            OCRLine(
                text="第二页有效正文内容完整保留。",
                bbox=(60.0, 100.0, 420.0, 140.0),
                words=[OCRWord(text="第二页有效正文内容完整保留。", bbox=(60.0, 100.0, 420.0, 140.0))],
            )
        ]
    )

    # (A) Default body_only=False: blank scan page still emits ZERO fallback JPEG!
    opts_default = ConvertOptions(ocr_mode=OCRMode.AUTO, body_only=False)
    pre = preprocess_pdf(pdf_path, opts_default)
    doc_def, stats_def = convert_flowing(pre, opts_default, mock_ocr)
    assert stats_def.blank_pages == 1
    assert stats_def.ocr_pages == 1
    assert stats_def.fallback_pages == 0
    assert stats_def.images_embedded == 0
    assert stats_def.skipped_non_body_pages == 0
    with zipfile.ZipFile(io.BytesIO(_save_doc_bytes(doc_def)), "r") as zf:
        assert not [n for n in zf.namelist() if n.startswith("word/media/")]

    # (B) Even with NullOCRBackend, blank scan page emits ZERO blank JPEG (only real page 2 falls back)
    doc_null, stats_null = convert_flowing(pre, opts_default, NullOCRBackend())
    assert stats_null.blank_pages == 1
    assert stats_null.fallback_pages == 1
    assert stats_null.images_embedded == 1

    # (C) body_only=True counts blank scan page in skipped_non_body_pages
    opts_body = ConvertOptions(ocr_mode=OCRMode.AUTO, body_only=True)
    doc_body, stats_body = convert_flowing(pre, opts_body, mock_ocr)
    assert stats_body.blank_pages == 1
    assert stats_body.skipped_non_body_pages == 1
    assert stats_body.images_embedded == 0
    assert "第二页有效正文内容完整保留" in "\n".join(p.text for p in doc_body.paragraphs)


# ---------------------------------------------------------------------------
# 17. V1.2 OCR Cross-Page Header/Footer Stripping & Cross-Page Continuation + Footnote Deferral
# ---------------------------------------------------------------------------


def test_v12_ocr_cross_page_hf_stripping_and_continuation_with_footnote_deferral() -> None:
    from inkflow_pdf.core.models import HeaderFooterMode
    from inkflow_pdf.engine.book_filter import filter_and_refine_ocr_pages
    from inkflow_pdf.engine.ir import PageIR

    g0 = PageGeometry(page_index=0, width_pt=405.0, height_pt=595.0, margin_left_pt=45.0, margin_right_pt=45.0)
    g1 = PageGeometry(page_index=1, width_pt=405.0, height_pt=595.0, margin_left_pt=45.0, margin_right_pt=45.0)
    g2 = PageGeometry(page_index=2, width_pt=405.0, height_pt=595.0, margin_left_pt=45.0, margin_right_pt=45.0)

    pages = [
        PageIR(
            page_index=0,
            geometry=g0,
            source_kind="ocr",
            blocks=[
                _make_ocr_para("这是一段跨页未完结的自然段上半部分，用于验证在页底没有句末终止标点且", x0=45, y0=90, x1=355, y1=140, fs=10.5),
                # Page-bottom footnote (must NOT wedge inside the merged sentence!)
                _make_ocr_para("① 译注：此处术语在原文中具有多重语境含义，详见导论讨论。", x0=45, y0=470, x1=340, y1=490, fs=8.5),
                # Running footer with book title + page number
                _make_ocr_para("002 现代情感结构研究", x0=45, y0=548, x1=220, y1=560, fs=8.5),
            ],
        ),
        PageIR(
            page_index=1,
            geometry=g1,
            source_kind="ocr",
            blocks=[
                # Unindented continuation of page 0's sentence
                _make_ocr_para("下一页首行没有首行缩进时，能够被无缝拼接为完整的一段正文。", x0=45, y0=85, x1=350, y1=120, fs=10.5, first_line_indent_pt=0.0),
                # New indented paragraph (must stay separate)
                _make_ocr_para("接下来是一个带首行缩进的新段落，应当独立成段保存。", x0=45, y0=135, x1=340, y1=165, fs=10.5, first_line_indent_pt=21.0),
                # Odd-page running footer with slight OCR typo (Jaccard >= 0.65)
                _make_ocr_para("003 现代情感结〗构研究", x0=45, y0=548, x1=225, y1=560, fs=8.5),
            ],
        ),
        PageIR(
            page_index=2,
            geometry=g2,
            source_kind="ocr",
            blocks=[
                # Indented paragraph after finished sentence -> must NOT merge into page 1
                _make_ocr_para("第三页的独立新段落保留自身段落边界。", x0=45, y0=85, x1=340, y1=115, fs=10.5, first_line_indent_pt=21.0),
                _make_ocr_para("004 现代情感结构研究", x0=45, y0=548, x1=220, y1=560, fs=8.5),
            ],
        ),
    ]

    meta = PreprocessMeta()
    opts = ConvertOptions(hf_mode=HeaderFooterMode.NATIVE, body_only=False)
    refined, skipped = filter_and_refine_ocr_pages(pages, meta, opts)

    assert skipped == 0
    assert len(refined) == 3

    # 1. All 3 running footers (including the noisy OCR typo one) were stripped from body blocks
    all_texts = [b.text for p in refined for b in p.blocks]
    assert not any("现代情感结构研究" in t or "现代情感结〗构研究" in t for t in all_texts)
    # Native H/F metadata was backfilled for Stage-6 Word footer injection
    assert meta.header_footer.has_footer is True
    assert meta.header_footer.has_page_number is True
    assert meta.header_footer.page_number_in_footer is True

    # 2. Cross-page sentence merged seamlessly AND footnote stayed AFTER the completed sentence!
    p0_texts = [b.text for b in refined[0].blocks]
    assert len(p0_texts) == 2
    assert p0_texts[0].startswith("这是一段跨页未完结的自然段上半部分")
    assert p0_texts[0].endswith("能够被无缝拼接为完整的一段正文。")
    assert p0_texts[1].startswith("① 译注：")
    assert refined[0].blocks[1].is_footnote is True
    assert getattr(refined[1], "_suppress_page_break", False) is True

    # 3. Remaining paragraphs on page 1 and page 2 preserved intact
    assert [b.text for b in refined[1].blocks] == ["接下来是一个带首行缩进的新段落，应当独立成段保存。"]
    assert [b.text for b in refined[2].blocks] == ["第三页的独立新段落保留自身段落边界。"]


# ---------------------------------------------------------------------------
# 18. V1.2 TOC Right-Aligned Dot-Leader Tab Stops OOXML & Pipeline Skipped Summary
# ---------------------------------------------------------------------------


def test_v12_toc_tab_stops_ooxml_and_pipeline_skipped_non_body_report(tmp_path: Path) -> None:
    from tests.benchmark.verify_docx import check_layer1_opc
    from inkflow_pdf.engine.flowing_converter import _write_page_ir_to_doc
    from inkflow_pdf.engine.ir import ConvertStats, PageIR

    # (A) TOC right-aligned dot-leader <w:tabs><w:tab w:val="right" w:leader="dot" w:pos="..."/></w:tabs> + <w:tab/>
    geom = PageGeometry(page_index=0, width_pt=405.0, height_pt=595.0, margin_left_pt=45.0, margin_right_pt=45.0)
    toc_ir = PageIR(
        page_index=0,
        geometry=geom,
        source_kind="ocr",
        blocks=[
            _make_ocr_para("目 录", y0=60, y1=80, fs=15.0, align="center", heading_level=1),
            _make_ocr_para(
                "第一章 理论起点\t001",
                y0=110,
                y1=124,
                fs=10.5,
                is_toc_entry=True,
                tab_stops=[(315.0, "right", "dot")],
            ),
            _make_ocr_para(
                "历史与情感性事件",
                y0=130,
                y1=142,
                fs=9.5,
                is_toc_subtitle=True,
                left_indent_pt=24.0,
            ),
            _make_ocr_para(
                "第二章 实证分析\t045",
                y0=155,
                y1=169,
                fs=10.5,
                is_toc_entry=True,  # Auto-computes printable width right dot tab when tab_stops empty
            ),
        ],
    )

    doc = Document()
    stats = ConvertStats()
    _write_page_ir_to_doc(doc, toc_ir, ConvertOptions(), stats)
    out_toc = tmp_path / "toc_tabs_v12.docx"
    doc.save(str(out_toc))
    assert check_layer1_opc(out_toc).passed

    reloaded = Document(str(out_toc))
    p_ch1 = next(p for p in reloaded.paragraphs if "第一章 理论起点" in p.text)
    p_sub = next(p for p in reloaded.paragraphs if "历史与情感性事件" in p.text)
    p_ch2 = next(p for p in reloaded.paragraphs if "第二章 实证分析" in p.text)

    # Original \t preserved in text and emitted as <w:tab/>
    assert "\t001" in p_ch1.text
    assert "\t045" in p_ch2.text

    xml_ch1 = etree.tostring(p_ch1._p, encoding="unicode")
    xml_ch2 = etree.tostring(p_ch2._p, encoding="unicode")
    assert 'w:val="right"' in xml_ch1 and 'w:leader="dot"' in xml_ch1 and "<w:tab/>" in xml_ch1
    assert 'w:pos="6300"' in xml_ch1  # 315.0 pt * 20 twips/pt
    assert 'w:val="right"' in xml_ch2 and 'w:leader="dot"' in xml_ch2 and "<w:tab/>" in xml_ch2

    # Subtitle left indent cleanly applied
    assert p_sub.paragraph_format.left_indent is not None
    assert abs(p_sub.paragraph_format.left_indent.pt - 24.0) < 0.5

    # (B) End-to-end pipeline.run_conversion propagates skipped_non_body_pages & info notice
    book_pdf = tmp_path / "mini_book_body_only.pdf"
    pdf = pymupdf.open()
    # p1: Spine (narrow 60pt width -> Pass A SPINE_JACKET)
    p_spine = pdf.new_page(width=60, height=595)
    p_spine.insert_text((10, 100), "书脊", fontsize=10, **_cjk_font_kwargs())
    # p2: Copyright / CIP page -> Pass B COPYRIGHT
    p_cip = pdf.new_page(width=405, height=595)
    p_cip.insert_text((45, 100), "图书在版编目（CIP）数据", fontsize=10, **_cjk_font_kwargs())
    p_cip.insert_text((45, 125), "ISBN 978-7-0000-1234-5", fontsize=10, **_cjk_font_kwargs())
    p_cip.insert_text((45, 150), "出版发行：通用出版社  责任编辑：王明", fontsize=10, **_cjk_font_kwargs())
    p_cip.insert_text((45, 175), "印张：12.5  定价：59.00元  版权所有 翻印必究", fontsize=10, **_cjk_font_kwargs())
    # p3..p6: Body pages
    for i in range(4):
        pb = pdf.new_page(width=405, height=595)
        pb.insert_text((45, 90), f"第{i + 1}章 正文核心论述内容完整保留，用于验证专注正文模式精准输出。", fontsize=11, **_cjk_font_kwargs())
    pdf.save(str(book_pdf))
    pdf.close()

    out_body = tmp_path / "mini_book_body_only.docx"
    rep = run_conversion(book_pdf, out_body, ConvertOptions(body_only=True))
    assert rep.is_success
    assert rep.skipped_non_body_pages == 2
    assert any("专注正文模式已自动跳过 2 页" in w for w in rep.warnings)
    assert check_layer1_opc(out_body).passed

    body_doc = Document(str(out_body))
    joined_body = "\n".join(p.text for p in body_doc.paragraphs)
    assert "正文核心论述内容完整保留" in joined_body
    assert "ISBN" not in joined_body
    # Abnormal spine section was never created!
    assert len(body_doc.sections) == 1


# ---------------------------------------------------------------------------
# v1.5.0: RecognitionZones double-valley auto-suggest, odd/even mirroring,
#         Word native <w:hdr>/<w:ftr>, and zoned OCR scheduler tests
# ---------------------------------------------------------------------------


def test_v15_suggest_recognition_zones_preserves_footnotes_and_mirroring(tmp_path: Path):
    import time
    from inkflow_pdf.core.models import ZoneExtractPolicy, ZoneRect
    from inkflow_pdf.engine.preprocessor import resolve_page_zones, suggest_recognition_zones

    pdf_path = tmp_path / "book_footnotes_mirror.pdf"
    doc = pymupdf.open()
    w, h = 420.0, 595.0
    for idx in range(4):
        page = doc.new_page(width=w, height=h)
        # Asymmetric binding margins: even idx x0=72..372, odd idx x0=48..348
        bx0 = 72.0 if idx % 2 == 0 else 48.0
        bx1 = bx0 + 300.0
        # Top running header (~y=24..34)
        page.insert_text((bx0, 32.0), f"导论与工程实践 · 第{idx + 1}节", fontsize=8.5, **_cjk_font_kwargs())
        # Dense multi-paragraph body wrapped strictly inside [bx0, bx1]
        page.insert_textbox(
            pymupdf.Rect(bx0, 78.0, bx1, 462.0),
            (
                f"第{idx + 1}页正文内容详细说明实验条件与统计分布，"
                "保证版心左右边界在奇偶页之间呈现严格镜像对称排版。" * 9
            ),
            fontsize=10.5,
            **_cjk_font_kwargs(),
        )
        # Multi-line bottom footnotes on pages 1 & 2 (y=486..528, height ~42pt > 0.045*H)
        if idx in (1, 2):
            page.draw_line(pymupdf.Point(bx0, 476.0), pymupdf.Point(bx0 + 110.0, 476.0), width=0.6)
            page.insert_text((bx0, 492.0), "① 参见国家标准第 3.2 条。", fontsize=8.5, **_cjk_font_kwargs())
            page.insert_text((bx0, 508.0), "② 仅适用于稳态传导条件。", fontsize=8.5, **_cjk_font_kwargs())
            page.insert_text((bx0, 524.0), "③ 数据来源于实验室报告。", fontsize=8.5, **_cjk_font_kwargs())
        # Bottom standalone single-line page number (y=558..568, >= 0.85*H)
        page.insert_text((bx0 + 140.0, 566.0), f"{idx + 1}", fontsize=9.0, **_cjk_font_kwargs())
    doc.save(str(pdf_path))
    doc.close()

    t0 = time.perf_counter()
    zones = suggest_recognition_zones(pdf_path)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert zones.enabled is True
    assert zones.header_policy == ZoneExtractPolicy.IGNORE
    assert zones.footer_policy == ZoneExtractPolicy.IGNORE
    assert zones.mirror_even_pages is True
    assert zones.header is not None and zones.header.y1 < zones.body.y0
    assert zones.footer is not None and zones.footer.y0 >= 0.88
    # Multi-line footnote ends at y=524 (~0.881) and MUST stay inside body!
    assert zones.body.y1 > (520.0 / h), f"body.y1={zones.body.y1:.3f} clipped footnotes!"
    assert elapsed_ms < 2000.0

    # Parity mirroring check + landscape exemption
    _, hdr_even, ftr_even = resolve_page_zones(zones, 0, is_landscape=False)
    rb_odd, _, _ = resolve_page_zones(zones, 1, is_landscape=False)
    assert hdr_even is None and ftr_even is None  # IGNORE policies return None
    assert abs((zones.body.x0 + rb_odd.x1) - 1.0) < 1e-4
    rb_land, _, _ = resolve_page_zones(zones, 1, is_landscape=True)
    assert rb_land == zones.body

    # Also verify scanned PDF path with dark binding border on left edge
    scan_pdf = tmp_path / "scanned_border.pdf"
    src_doc = pymupdf.open(str(pdf_path))
    s_doc = pymupdf.open()
    for pg in src_doc:
        pix = pg.get_pixmap(dpi=100, alpha=False)
        from PIL import Image, ImageDraw
        im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        dr = ImageDraw.Draw(im)
        # Simulate thick dark binding artifact on left 3%
        dr.rectangle([0, 0, max(2, int(im.width * 0.025)), im.height], fill=(10, 10, 10))
        import io
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        new_pg = s_doc.new_page(width=w, height=h)
        new_pg.insert_image(new_pg.rect, stream=buf.getvalue())
    src_doc.close()
    s_doc.save(str(scan_pdf))
    s_doc.close()

    scan_zones = suggest_recognition_zones(scan_pdf)
    assert scan_zones.enabled is True
    assert scan_zones.body.x0 >= 0.03
    assert scan_zones.body.y1 > (515.0 / h)


def test_v15_flowing_native_zones_ignore_and_separate_odd_even_headers(tmp_path: Path):
    import zipfile
    from tests.benchmark.verify_docx import check_layer1_opc
    from inkflow_pdf.core.models import HeaderFooterMode, RecognitionZones, ZoneExtractPolicy, ZoneRect

    pdf_path = tmp_path / "flowing_zones_book.pdf"
    doc = pymupdf.open()
    w, h = 420.0, 595.0
    for idx in range(4):
        pg = doc.new_page(width=w, height=h)
        # Page 0: title/opener page WITHOUT header; pages 1..3 have alternating headers + bottom rule
        if idx > 0:
            # Word page num: page 1(even)=2, page 2(odd)=3, page 3(even)=4
            left_hdr = "第二章 实验分析" if (idx + 1) % 2 == 0 else "机器学习专著"
            pg.insert_text((45.0, 32.0), left_hdr, fontsize=8.5, **_cjk_font_kwargs())
            pg.insert_text((350.0, 32.0), str(idx + 1), fontsize=8.5, **_cjk_font_kwargs())
            pg.draw_line(pymupdf.Point(45.0, 42.0), pymupdf.Point(375.0, 42.0), width=0.6)

        # Outside-zone binding noise on left edge (x=6..18)
        pg.insert_text((6.0, 260.0), "外侧装订批注", fontsize=8.0, **_cjk_font_kwargs())

        # Body content: headings that legacy heuristic must NOT strip + cross-page paragraph
        if idx == 0:
            pg.insert_text((50.0, 95.0), "1 概述", fontsize=13.0, **_cjk_font_kwargs())
            pg.insert_text(
                (50.0, 125.0),
                "第一页正文内容保持完整边界，不因裁剪而丢失。",
                fontsize=10.5,
                **_cjk_font_kwargs(),
            )
        elif idx == 1:
            pg.insert_text((50.0, 95.0), "2025 核心指标", fontsize=11.0, **_cjk_font_kwargs())
            pg.insert_text((50.0, 125.0), "第二页补充说明实验参数与边界条件。", fontsize=10.5, **_cjk_font_kwargs())
        else:
            pg.insert_text(
                (50.0, 95.0),
                f"第{idx + 1}页正文详细记录系统运行与实验对比数据。",
                fontsize=10.5,
                **_cjk_font_kwargs(),
            )

        # Footer at bottom
        pg.insert_text((195.0, 566.0), f"第 {idx + 1} 页", fontsize=8.5, **_cjk_font_kwargs())

    doc.save(str(pdf_path))
    doc.close()

    # (A) IGNORE mode: headers/footers/binding marks excluded, headings preserved, cross-page prose merged
    z_ignore = RecognitionZones(
        enabled=True,
        body=ZoneRect(x0=0.09, y0=0.11, x1=0.92, y1=0.89),
        header=ZoneRect(x0=0.09, y0=0.02, x1=0.92, y1=0.09),
        footer=ZoneRect(x0=0.09, y0=0.91, x1=0.92, y1=0.98),
        header_policy=ZoneExtractPolicy.IGNORE,
        footer_policy=ZoneExtractPolicy.IGNORE,
    )
    out_ign = tmp_path / "flowing_zones_ignore.docx"
    rep_ign = run_conversion(
        pdf_path,
        out_ign,
        ConvertOptions(hf_mode=HeaderFooterMode.NATIVE, zones=z_ignore),
    )
    assert rep_ign.is_success
    assert check_layer1_opc(out_ign).passed
    doc_ign = Document(str(out_ign))
    body_text_ign = "\n".join(p.text for p in doc_ign.paragraphs)
    assert "1 概述" in body_text_ign
    assert "2025 核心指标" in body_text_ign
    assert "第一页正文内容保持完整边界，不因裁剪而丢失。" in body_text_ign
    assert "第二章 实验分析" not in body_text_ign
    assert "机器学习专著" not in body_text_ign
    assert "外侧装订批注" not in body_text_ign

    # (B) SEPARATE mode: odd/even headers, right-aligned tab, header bottom rule, PAGE field, titlePg
    z_sep = RecognitionZones(
        enabled=True,
        body=ZoneRect(x0=0.09, y0=0.11, x1=0.92, y1=0.89),
        header=ZoneRect(x0=0.09, y0=0.02, x1=0.92, y1=0.09),
        footer=ZoneRect(x0=0.09, y0=0.91, x1=0.92, y1=0.98),
        header_policy=ZoneExtractPolicy.SEPARATE,
        footer_policy=ZoneExtractPolicy.SEPARATE,
    )
    out_sep = tmp_path / "flowing_zones_sep.docx"
    rep_sep = run_conversion(
        pdf_path,
        out_sep,
        ConvertOptions(hf_mode=HeaderFooterMode.NATIVE, zones=z_sep),
    )
    assert rep_sep.is_success
    assert check_layer1_opc(out_sep).passed

    with zipfile.ZipFile(out_sep, "r") as zf:
        settings_xml = zf.read("word/settings.xml").decode("utf-8", errors="ignore")
        doc_xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
        assert "evenAndOddHeaders" in settings_xml
        assert "titlePg" in doc_xml
        hdr_xmls = [
            zf.read(n).decode("utf-8", errors="ignore")
            for n in zf.namelist()
            if n.startswith("word/header") and n.endswith(".xml")
        ]
        ftr_xmls = [
            zf.read(n).decode("utf-8", errors="ignore")
            for n in zf.namelist()
            if n.startswith("word/footer") and n.endswith(".xml")
        ]
        assert hdr_xmls and ftr_xmls
        all_hdr = "\n".join(hdr_xmls)
        all_ftr = "\n".join(ftr_xmls)
        assert "第二章" in all_hdr and "实验分析" in all_hdr
        assert "机器学习专著" in all_hdr
        assert 'w:val="right"' in all_hdr
        assert "<w:bottom" in all_hdr
        assert "PAGE" in all_hdr
        assert "PAGE" in all_ftr


def test_v15_flowing_ocr_zoned_scheduler_and_footer_page_num(tmp_path: Path, monkeypatch):
    import zipfile
    from PIL import Image, ImageDraw
    from tests.benchmark.verify_docx import check_layer1_opc
    from inkflow_pdf.core.models import (
        HeaderFooterMode,
        OCRMode,
        RecognitionZones,
        ZoneExtractPolicy,
        ZoneRect,
    )
    from inkflow_pdf.engine.ocr.base import OCRLine, OCRPageResult

    pdf_path = tmp_path / "flowing_ocr_zoned.pdf"
    doc = pymupdf.open()
    w_pt, h_pt = 420.0, 595.0
    for _ in range(3):
        im = Image.new("RGB", (840, 1190), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        dr.rectangle([80, 180, 720, 420], fill=(20, 20, 20))
        dr.rectangle([80, 40, 720, 70], fill=(20, 20, 20))
        dr.rectangle([380, 1100, 460, 1130], fill=(20, 20, 20))
        import io
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        pg = doc.new_page(width=w_pt, height=h_pt)
        pg.insert_image(pg.rect, stream=buf.getvalue())
    doc.save(str(pdf_path))
    doc.close()

    class _ZonedMockOCR(_MockOCRBackend):
        def __init__(self) -> None:
            self.batch_calls = 0
            self.seen_crop_heights: list[int] = []
            self._body_seq = 0
            self._hdr_seq = 0
            self._ftr_seq = 0

        def recognize_batch(self, images, lang_hint="zh-Hans"):
            self.batch_calls += 1
            outs = []
            for img in images:
                iw, ih = img.size
                self.seen_crop_heights.append(ih)
                if ih > 400:
                    idx = self._body_seq
                    self._body_seq += 1
                    if idx == 0:
                        lines = [
                            OCRLine(
                                text="1 概述",
                                bbox=(80.0, 40.0, 240.0, 68.0),
                                confidence=0.98,
                            ),
                            OCRLine(
                                text="这是一段跨页未完结的正文句子以便无缝",
                                bbox=(80.0, 820.0, float(iw - 80), 848.0),
                                confidence=0.98,
                            ),
                        ]
                    elif idx == 1:
                        lines = [
                            OCRLine(
                                text="续接上一页的未完自然段。",
                                bbox=(80.0, 40.0, 380.0, 68.0),
                                confidence=0.98,
                            ),
                            OCRLine(
                                text="2025 核心指标",
                                bbox=(80.0, 100.0, 280.0, 128.0),
                                confidence=0.98,
                            ),
                        ]
                    else:
                        lines = [
                            OCRLine(
                                text="第3页扫描正文内容，保证分段结构完整。",
                                bbox=(80.0, 100.0, float(iw - 80), 124.0),
                                confidence=0.98,
                            ),
                        ]
                    outs.append(OCRPageResult(lines=lines, image_width=iw, image_height=ih, backend_name="zoned_mock"))
                elif ih <= 400 and self._hdr_seq <= self._ftr_seq:
                    self._hdr_seq += 1
                    outs.append(
                        OCRPageResult(
                            lines=[
                                OCRLine(text="工程研究白皮书", bbox=(10.0, 10.0, 220.0, 30.0), confidence=0.98),
                                OCRLine(text="内部资料", bbox=(float(iw - 140), 10.0, float(iw - 10), 30.0), confidence=0.98),
                            ],
                            image_width=iw,
                            image_height=ih,
                            backend_name="zoned_mock",
                        )
                    )
                else:
                    pnum = 5 + self._ftr_seq
                    self._ftr_seq += 1
                    outs.append(
                        OCRPageResult(
                            lines=[
                                OCRLine(text=str(pnum), bbox=(iw * 0.45, 10.0, iw * 0.55, 32.0), confidence=0.98),
                            ],
                            image_width=iw,
                            image_height=ih,
                            backend_name="zoned_mock",
                        )
                    )
            return outs

    backend = _ZonedMockOCR()
    z_sep = RecognitionZones(
        enabled=True,
        body=ZoneRect(x0=0.06, y0=0.12, x1=0.94, y1=0.88),
        header=ZoneRect(x0=0.06, y0=0.02, x1=0.94, y1=0.09),
        footer=ZoneRect(x0=0.06, y0=0.90, x1=0.94, y1=0.97),
        header_policy=ZoneExtractPolicy.SEPARATE,
        footer_policy=ZoneExtractPolicy.SEPARATE,
    )
    out_docx = tmp_path / "flowing_ocr_zoned.docx"
    monkeypatch.setattr("inkflow_pdf.engine.pipeline.resolve_ocr_backend", lambda *a, **kw: backend)
    rep = run_conversion(
        pdf_path,
        out_docx,
        ConvertOptions(ocr_mode=OCRMode.FORCE, hf_mode=HeaderFooterMode.NATIVE, zones=z_sep),
    )
    assert rep.is_success
    assert backend.batch_calls >= 1
    assert check_layer1_opc(out_docx).passed

    doc_out = Document(str(out_docx))
    joined = "\n".join(p.text for p in doc_out.paragraphs)
    assert "1 概述" in joined
    assert "2025 核心指标" in joined
    assert "这是一段跨页未完结的正文句子以便无缝续接上一页的未完自然段。" in joined
    assert "工程研究白皮书" not in joined

    with zipfile.ZipFile(out_docx, "r") as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
        assert 'pgNumType' in doc_xml and 'w:start="5"' in doc_xml
        ftr_xmls = "\n".join(
            zf.read(n).decode("utf-8", errors="ignore")
            for n in zf.namelist()
            if n.startswith("word/footer") and n.endswith(".xml")
        )
        assert "PAGE" in ftr_xmls


def test_font_table_bidirectional_alt_name_and_find_system_font(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify word/fontTable.xml bidirectional <w:altName> and cross-platform find_system_font."""
    from tests.benchmark.verify_docx import check_layer1_opc
    from inkflow_pdf.engine import cjk_fonts
    from inkflow_pdf.engine.cjk_fonts import find_system_font
    from inkflow_pdf.engine.ooxml_sanitizer import NS_W as W_NS, sanitize_docx_bytes

    # 1. Verify bidirectional <w:altName> injection into word/fontTable.xml
    doc = Document()
    font_pairs = [
        ("微软雅黑", "PingFang SC"),
        ("Microsoft YaHei", "PingFang SC"),
        ("宋体", "Songti SC"),
        ("SimSun", "Songti SC"),
        ("黑体", "Heiti SC"),
        ("SimHei", "Heiti SC"),
        ("楷体", "Kaiti SC"),
        ("仿宋", "Kaiti SC"),
        ("KaiTi", "Kaiti SC"),
        ("FangSong", "Kaiti SC"),
        ("PingFang SC", "Microsoft YaHei"),
        ("Songti SC", "SimSun"),
        ("Heiti SC", "SimHei"),
        ("Kaiti SC", "KaiTi"),
    ]
    for fname, _ in font_pairs:
        p = doc.add_paragraph()
        r = p.add_run("中文交叉字体测试")
        rpr = r._r.get_or_add_rPr()
        rf = etree.SubElement(rpr, qn("w:rFonts"))
        rf.set(qn("w:eastAsia"), fname)

    raw_bytes = _save_doc_bytes(doc)
    sanitized_bytes = sanitize_docx_bytes(raw_bytes)
    out_docx = tmp_path / "font_table_altname.docx"
    out_docx.write_bytes(sanitized_bytes)
    assert check_layer1_opc(out_docx).passed
    reloaded = Document(str(out_docx))
    assert len(reloaded.paragraphs) == len(font_pairs)

    with zipfile.ZipFile(io.BytesIO(sanitized_bytes), "r") as zf:
        ft_root = etree.fromstring(zf.read("word/fontTable.xml"))

    alt_by_name: dict[str, tuple[str, int]] = {}
    for font_el in ft_root.findall(f"{{{W_NS}}}font"):
        nm = font_el.get(f"{{{W_NS}}}name") or ""
        alt_el = font_el.find(f"{{{W_NS}}}altName")
        if alt_el is not None:
            alt_by_name[nm] = (alt_el.get(f"{{{W_NS}}}val") or "", list(font_el).index(alt_el))

    for fname, expected_alt in font_pairs:
        assert fname in alt_by_name, f"Missing fontTable entry for {fname!r}"
        assert alt_by_name[fname][0] == expected_alt
        # Per ECMA-376 CT_Font, w:altName must be the first child of w:font
        assert alt_by_name[fname][1] == 0

    # 2. Verify real find_system_font on current platform
    sans_spec = find_system_font("sans")
    assert sans_spec is not None and sans_spec[0].is_file() and sans_spec[1] >= 0
    extb_spec = find_system_font("simsun_extb", require_ext_b=True)
    if extb_spec is not None:
        assert extb_spec[0].is_file()

    # 3. Mock macOS Sonoma/Sequoia .ttc selection: PingFangUI.ttc (Sequoia) + Songti.ttc (Ext-B)
    sequoia_pf = Path(
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc"
    )
    songti_ttc = Path("/System/Library/Fonts/Supplemental/Songti.ttc")

    class _FakeFitzFont:
        def __init__(self, fontfile: str = "", fontindex: int = 0) -> None:
            p = Path(fontfile)
            if p == sequoia_pf:
                faces = [
                    ("PingFangHK-Ultralight", False),
                    ("PingFangTC-Regular", False),
                    ("PingFangSC-Ultralight", False),
                    ("PingFangSC-Regular", False),
                    ("PingFangSC-Semibold", False),
                ]
                if fontindex >= len(faces):
                    raise IndexError("end of ttc")
                self.name, self._extb = faces[fontindex]
            elif p == songti_ttc:
                faces = [
                    ("Songti TC Regular", False),
                    ("Songti SC Light", True),
                    ("Songti SC Regular", True),
                ]
                if fontindex >= len(faces):
                    raise IndexError("end of ttc")
                self.name, self._extb = faces[fontindex]
            else:
                raise FileNotFoundError(fontfile)

        def has_glyph(self, cp: int) -> int:
            if cp == 0x20BB7:
                return 123 if self._extb else 0
            if cp == 0x4E2D:
                return 100
            return 0

    import pymupdf as real_fitz

    monkeypatch.setattr(cjk_fonts.sys, "platform", "darwin")
    monkeypatch.setattr(real_fitz, "Font", _FakeFitzFont)
    monkeypatch.setattr(cjk_fonts, "_can_pil_render_glyphs", lambda *_a, **_kw: True)

    # When only Sequoia Reserved/PingFangUI.ttc is present, lock PingFangSC-Regular (idx 3)
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: str(self).replace("\\", "/") == str(sequoia_pf).replace("\\", "/"),
    )
    mac_pf = find_system_font("sans")
    assert mac_pf is not None
    assert mac_pf[0].name == "PingFangUI.ttc"
    assert mac_pf[1] == 3  # PingFangSC-Regular!

    # When Supplemental/Songti.ttc is also present, prefer FreeType-safe Songti.ttc over PingFangUI.ttc
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: str(self).replace("\\", "/") in {str(sequoia_pf).replace("\\", "/"), str(songti_ttc).replace("\\", "/")},
    )
    mac_sans = find_system_font("sans")
    assert mac_sans is not None
    assert mac_sans[0].name == "Songti.ttc"
    assert mac_sans[1] == 2  # Songti SC Regular!

    mac_extb = find_system_font("serif", require_ext_b=True)
    assert mac_extb is not None
    assert mac_extb[0].name == "Songti.ttc"
    assert mac_extb[1] == 2  # Songti SC Regular with Ext-B glyph!


