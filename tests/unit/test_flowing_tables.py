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

    # Insert astral CJK using Windows SimSun-ExtB with spec-compliant UTF-16BE ToUnicode CMap
    extb = Path(r"C:\Windows\Fonts\simsunb.ttf")
    if extb.exists():
        extb_font = pymupdf.Font(fontfile=str(extb))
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

            for finfo in p1.get_fonts(full=True):
                if "ExtB" in finfo[3] or "SimSun-ExtB" in finfo[3]:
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

    if extb.exists():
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

    # Page 1: Pure image (SCANNED)
    p1 = pdf.new_page(width=595, height=842)
    scan_im = Image.new("RGB", (600, 850), (255, 255, 255))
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
