"""Unit and Layer-1 compliance tests for cjk_fonts, exact_converter, and ooxml_sanitizer."""

from __future__ import annotations

import io
import threading
import zipfile
from pathlib import Path

import docx
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree
from PIL import Image
import pymupdf
import pytest

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertOptions,
    ConvertProgress,
    HeaderFooterMode,
    OCRMode,
    PageAnalysis,
    PageType,
)
from inkflow_pdf.engine.cjk_fonts import (
    apply_cjk_typography,
    clean_cjk_fake_spaces,
    map_pdf_font,
    strip_subset_prefix,
)
from inkflow_pdf.engine.exact_converter import (
    build_alternate_content_textbox,
    convert_exact,
)
from inkflow_pdf.engine.ir import (
    AnnotationSpec,
    FormFieldSpec,
    HeaderFooterSpec,
    LinkSpec,
    PageGeometry,
    PreprocessedDoc,
    PreprocessMeta,
    SanitizeReport,
    TocSpec,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)
from inkflow_pdf.engine.ocr.base import NullOCRBackend, OCRBackend, OCRLine, OCRPageResult
from inkflow_pdf.engine.ooxml_sanitizer import (
    REQUIRED_DOCUMENT_NSMAP,
    sanitize_and_finalize,
    sanitize_docx_bytes,
    strip_invalid_xml_chars,
)

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
V_NS = "urn:schemas-microsoft-com:vml"

W = f"{{{W_NS}}}"
WP = f"{{{WP_NS}}}"
A = f"{{{A_NS}}}"
R = f"{{{R_NS}}}"
MC = f"{{{MC_NS}}}"
WPS = f"{{{WPS_NS}}}"
V = f"{{{V_NS}}}"


class _MockOCRBackend(OCRBackend):
    def __init__(self, lines: list[OCRLine]) -> None:
        self._lines = lines
        self.calls = 0

    @property
    def name(self) -> str:
        return "mock-ocr"

    def is_available(self) -> bool:
        return True

    def available_languages(self) -> list[str]:
        return ["zh-Hans"]

    def unavailable_reason(self) -> str:
        return ""

    def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
        self.calls += 1
        w, h = image.size
        return OCRPageResult(
            lines=self._lines,
            image_width=w,
            image_height=h,
            language=lang_hint,
            backend_name=self.name,
        )


def _make_cmyk_jpeg_bytes(w: int = 40, h: int = 30) -> bytes:
    im = Image.new("CMYK", (w, h), (0, 200, 180, 10))
    buf = io.BytesIO()
    im.save(buf, format="JPEG")
    return buf.getvalue()


def _make_rgba_png_bytes(w: int = 40, h: int = 30) -> bytes:
    im = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    for x in range(10, 30):
        for y in range(8, 22):
            im.putpixel((x, y), (30, 120, 220, 255))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _load_layer1_checker():
    from tests.benchmark.verify_docx import check_layer1_opc

    return check_layer1_opc


# ---------------------------------------------------------------------------
# 1. CJK Font Mapping, Fake-Space Cleaning & Global Typography Tests
# ---------------------------------------------------------------------------


def test_cjk_subset_font_mapping_and_fake_space_cleaning() -> None:
    assert strip_subset_prefix("ABCDEE+SimSun") == "SimSun"
    assert strip_subset_prefix("XYZQWE+MicrosoftYaHei-Bold") == "MicrosoftYaHei-Bold"

    assert map_pdf_font("ABCDEE+SimSun")[1] == "SimSun"
    assert map_pdf_font("BCDEFG+SimHei")[1] == "SimHei"
    assert map_pdf_font("CDEFGH+KaiTi_GB2312")[1] == "KaiTi"
    assert map_pdf_font("DEFGHI+STFangsong-Light")[1] == "FangSong"
    assert map_pdf_font("EFGHIJ+MicrosoftYaHei-Bold")[1] == "Microsoft YaHei"
    assert map_pdf_font("FGHIJK+DengXian")[1] == "DengXian"
    assert map_pdf_font("GHIJKL+SimSun-ExtB")[1] == "SimSun-ExtB"
    assert map_pdf_font("HIJKLM+SimSun-ExtG")[1] == "SimSun-ExtG"
    assert map_pdf_font("IJKLMN+TimesNewRomanPSMT")[0] == "Times New Roman"
    assert map_pdf_font("JKLMNO+Calibri-Bold")[0] == "Calibri"
    assert map_pdf_font("KLMNOP+ArialMT")[0] == "Arial"
    assert map_pdf_font("LMNOPQ+Consolas")[0] == "Consolas"

    # Fake spaces between Chinese ideographs and punctuation are removed
    assert clean_cjk_fake_spaces("中 文 报 告") == "中文报告"
    assert clean_cjk_fake_spaces("中 文 ， 测 试 。 （ 附 录 ）") == "中文，测试。（附录）"
    assert clean_cjk_fake_spaces("生 僻 字 𠮷 与 𠀀 测 试") == "生僻字𠮷与𠀀测试"
    # Indentation, English sentences, CJK-Latin boundaries, numeric columns preserved
    assert clean_cjk_fake_spaces("\u3000\u3000第 一 条 ： 规 范") == "\u3000\u3000第一条：规范"
    assert clean_cjk_fake_spaces("Hello World from InkFlow PDF") == "Hello World from InkFlow PDF"
    assert clean_cjk_fake_spaces("使用 Python 3.15 开发 PDF 工具") == "使用 Python 3.15 开发 PDF 工具"
    assert clean_cjk_fake_spaces("12.50  34.80  99.00") == "12.50  34.80  99.00"
    assert clean_cjk_fake_spaces("项目名称    预算金额    备注") == "项目名称    预算金额    备注"


def test_apply_cjk_typography_covers_body_table_hf_textbox_and_rare_chars() -> None:
    doc = docx.Document()
    # Body paragraph with cross-run fake spaces + astral rare chars
    p = doc.add_paragraph()
    p.add_run("中 ")
    p.add_run("文 ")
    p.add_run("测 试 ： 生僻字 𠮷 和 𠀀")

    # Table cell
    tbl = doc.add_table(rows=1, cols=2)
    tbl.cell(0, 0).text = "表 格 标 题"
    tbl.cell(0, 1).text = "12.34  56.78"

    # Header & footer
    doc.sections[0].header.paragraphs[0].text = "机 密 页 眉"
    doc.sections[0].footer.paragraphs[0].text = "第 1 页"

    # DrawingML textbox inside AlternateContent
    tb = build_alternate_content_textbox(
        x_pt=72,
        y_pt=120,
        w_pt=200,
        h_pt=40,
        paragraphs=[[{"text": "文 本 框 𠮷 𠀀", "font": "ABCDEE+SimHei", "size_pt": 12.0}]],
        docpr_id=1,
    )
    tb_p = doc.add_paragraph()
    r = OxmlElement("w:r")
    r.append(tb)
    tb_p._p.append(r)

    warnings = apply_cjk_typography(doc)
    assert isinstance(warnings, list)

    # Normal style must have all 4 font attributes
    normal_rfonts = doc.styles["Normal"].element.find(f"{W}rPr/{W}rFonts")
    assert normal_rfonts is not None
    for attr in (f"{W}ascii", f"{W}hAnsi", f"{W}eastAsia", f"{W}cs"):
        assert (normal_rfonts.get(attr) or "").strip()

    # Check >=98% (in fact 100%) explicit 4-slot w:rFonts on all CJK runs in body/tables/textbox
    cjk_total = 0
    cjk_covered = 0
    astral_extb_hits = 0
    for run in doc.element.body.iter(f"{W}r"):
        txt = "".join(t.text or "" for t in run.findall(f"{W}t"))
        if any("\u4e00" <= ch <= "\u9fff" or 0x20000 <= ord(ch) <= 0x323AF for ch in txt):
            cjk_total += 1
            rf = run.find(f"{W}rPr/{W}rFonts")
            if rf is not None and all((rf.get(f"{W}{k}") or "").strip() for k in ("ascii", "hAnsi", "eastAsia", "cs")):
                cjk_covered += 1
            if ("𠮷" in txt or "𠀀" in txt) and rf is not None and rf.get(f"{W}eastAsia") == "SimSun-ExtB":
                astral_extb_hits += 1

    assert cjk_total >= 4
    assert cjk_covered / cjk_total >= 0.98
    assert astral_extb_hits >= 2

    # Verify cross-run fake spaces were eliminated and rare chars intact
    assert "中文测试" in p.text
    assert "𠮷" in p.text and "𠀀" in p.text
    assert tbl.cell(0, 0).text == "表格标题"
    assert tbl.cell(0, 1).text == "12.34  56.78"
    assert doc.sections[0].header.paragraphs[0].text == "机密页眉"


# ---------------------------------------------------------------------------
# 2. Layer-1 Adversarial Word-Crash Sanitization Tests
# ---------------------------------------------------------------------------


def test_ooxml_sanitizer_repairs_all_layer1_word_crash_hazards(tmp_path: Path) -> None:
    doc = docx.Document()
    doc.add_paragraph("正常中文段落，包含生僻字：𠮷 与 𠀀。")

    # Hazard 1: 25-inch oversized page (36000 twips > 31680) + tiny <144 height section
    pgsz = doc.sections[0]._sectPr.find(qn("w:pgSz"))
    assert pgsz is not None
    pgsz.set(qn("w:w"), "36000")
    pgsz.set(qn("w:h"), "35000")

    # Hazard 2: 65-column table (exceeds Word 63-column hard crash limit)
    tbl_65 = etree.Element(f"{W}tbl")
    tgrid = etree.SubElement(tbl_65, f"{W}tblGrid")
    for _ in range(65):
        gc = etree.SubElement(tgrid, f"{W}gridCol")
        gc.set(f"{W}w", "150")
    tr = etree.SubElement(tbl_65, f"{W}tr")
    for col_i in range(65):
        tc = etree.SubElement(tr, f"{W}tc")
        p = etree.SubElement(tc, f"{W}p")
        r = etree.SubElement(p, f"{W}r")
        t = etree.SubElement(r, f"{W}t")
        t.text = f"C{col_i + 1}"
    body = doc.element.body
    body.insert(len(body) - 1, tbl_65)

    # Hazard 3: 0-row empty table
    empty_tbl = etree.Element(f"{W}tbl")
    etree.SubElement(empty_tbl, f"{W}tblPr")
    body.insert(len(body) - 1, empty_tbl)

    # Hazard 4: w:tc missing trailing w:p (only contains w:tcPr)
    broken_tc_tbl = etree.Element(f"{W}tbl")
    b_tr = etree.SubElement(broken_tc_tbl, f"{W}tr")
    b_tc = etree.SubElement(b_tr, f"{W}tc")
    etree.SubElement(b_tc, f"{W}tcPr")
    body.insert(len(body) - 1, broken_tc_tbl)

    # Hazard 5: Duplicate wp:docPr/@id = "7" and invalid id = "0"
    for dup_id in ("7", "7", "0"):
        p_dup = doc.add_paragraph()
        r_dup = OxmlElement("w:r")
        tb = build_alternate_content_textbox(
            x_pt=50,
            y_pt=50,
            w_pt=120,
            h_pt=30,
            paragraphs=[[{"text": f"框{dup_id}"}]],
            docpr_id=99,
        )
        dp = tb.find(f".//{WP}docPr")
        assert dp is not None
        dp.set("id", dup_id)
        r_dup.append(tb)
        p_dup._p.append(r_dup)

    # Hazard 6: Dangling r:embed drawing & dangling w:hyperlink r:id
    p_dang = doc.add_paragraph()
    hl = OxmlElement("w:hyperlink")
    hl.set(qn("r:id"), "rIdNONEXISTENT999")
    hl_r = OxmlElement("w:r")
    hl_t = OxmlElement("w:t")
    hl_t.text = "保留断链超链接文字"
    hl_r.append(hl_t)
    hl.append(hl_r)
    p_dang._p.append(hl)

    bad_draw_r = OxmlElement("w:r")
    bad_draw = etree.Element(f"{W}drawing")
    bad_blip = etree.SubElement(bad_draw, f"{A}blip")
    bad_blip.set(f"{R}embed", "rIdMISSINGIMG888")
    bad_draw_r.append(bad_draw)
    p_dang._p.append(bad_draw_r)

    # Hazard 7: Genuine CMYK JPEG image embedded in word/media/ (swap part blob directly)
    rgb_buf = io.BytesIO()
    Image.new("RGB", (40, 30), (20, 80, 160)).save(rgb_buf, format="JPEG")
    rgb_buf.seek(0)
    doc.add_picture(rgb_buf)
    cmyk_bytes = _make_cmyk_jpeg_bytes()
    for rel in doc.part.rels.values():
        if "image" in rel.reltype:
            rel.target_part._blob = cmyk_bytes

    out_path = tmp_path / "sanitized_hazards.docx"
    report = sanitize_and_finalize(doc, PreprocessMeta(), ConvertOptions(), out_path)

    assert report.ok is True
    assert report.pgsz_clamped >= 2
    assert report.tables_repaired >= 3
    assert report.docpr_ids_reindexed >= 2
    assert report.cmyk_images_converted >= 1
    assert out_path.is_file()

    # Now inject raw XML 1.0 illegal control chars + lone surrogate into ZIP bytes and run sanitize_docx_bytes
    raw_zip_bytes = out_path.read_bytes()
    mutated_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw_zip_bytes), "r") as zin, zipfile.ZipFile(
        mutated_buf, "w", zipfile.ZIP_DEFLATED
    ) as zout:
        for name in zin.namelist():
            data = zin.read(name)
            if name == "word/document.xml":
                xml_str = data.decode("utf-8")
                assert "𠮷" in xml_str and "𠀀" in xml_str
                # Inject raw NUL, VT, US, numeric entity &#x08;, and lone UTF-16 surrogate beside 𠮷/𠀀
                xml_str = xml_str.replace("𠮷", "𠮷\x00\x0b&#x08;\ud800", 1)
                xml_str = xml_str.replace("𠀀", "\x1f𠀀", 1)
                data = xml_str.encode("utf-8", errors="surrogatepass")
            zout.writestr(name, data)

    rep2 = SanitizeReport()
    cleaned_bytes = sanitize_docx_bytes(mutated_buf.getvalue(), report=rep2)
    assert rep2.invalid_xml_chars_stripped >= 5
    final_path = tmp_path / "sanitized_final.docx"
    final_path.write_bytes(cleaned_bytes)

    # Verify with QA benchmark Layer-1 zero-tolerance OPC linter!
    check_layer1_opc = _load_layer1_checker()
    l1 = check_layer1_opc(final_path)
    assert l1.passed, f"Layer 1 failed: {l1}"
    assert l1.illegal_xml_chars_count == 0
    assert l1.lone_surrogates_count == 0
    assert not l1.pgsz_violations
    assert not l1.table_violations
    assert not l1.docpr_violations
    assert not l1.dangling_rids
    assert not l1.media_violations

    # Verify document root namespaces, mc:Ignorable, rare chars, merged col65 text, and unwrapped link text
    with zipfile.ZipFile(final_path, "r") as zf:
        doc_root = etree.fromstring(zf.read("word/document.xml"))
        for prefix, uri in REQUIRED_DOCUMENT_NSMAP.items():
            assert doc_root.nsmap.get(prefix) == uri, f"Missing xmlns:{prefix}"
        assert doc_root.get(f"{MC}Ignorable") == "w14 wp14"

        full_xml_txt = "".join(t.text or "" for t in doc_root.iter(f"{W}t"))
        assert "𠮷" in full_xml_txt and "𠀀" in full_xml_txt
        assert "C65" in full_xml_txt  # Overflow column text preserved into col 63!
        assert "保留断链超链接文字" in full_xml_txt

        # Verify page size clamped <= 31680 and >= 144
        for ps in doc_root.findall(f".//{W}pgSz"):
            assert WORD_MIN_PAGE_TWIPS <= int(ps.get(f"{W}w")) <= WORD_MAX_PAGE_TWIPS
            assert WORD_MIN_PAGE_TWIPS <= int(ps.get(f"{W}h")) <= WORD_MAX_PAGE_TWIPS

        # Verify media image is now RGB (not CMYK)
        media_files = [n for n in zf.namelist() if n.startswith("word/media/")]
        assert media_files
        for mf in media_files:
            with Image.open(io.BytesIO(zf.read(mf))) as im:
                im.load()
                assert "CMYK" not in im.mode.upper()


# ---------------------------------------------------------------------------
# 3. Native Word Meta-Structure Injection Tests (Headers/Footers, TOC, Links, Forms, Annots)
# ---------------------------------------------------------------------------


def test_ooxml_sanitizer_injects_native_metadata_from_preprocess_meta(tmp_path: Path) -> None:
    doc = docx.Document()
    doc.add_paragraph("第一章 系统架构总览")
    doc.add_paragraph("1.1 核心引擎设计")
    doc.add_paragraph("请访问墨转官方网站获取完整技术文档。")
    doc.add_paragraph("已提取表单值：已核准")

    meta = PreprocessMeta(
        source_title="技术规范\x00文档",
        source_author="InkFlow Team",
        header_footer=HeaderFooterSpec(
            has_header=True,
            has_footer=True,
            header_text="墨转 PDF 技术规范",
            footer_text="第 1 页",
            header_alignment="right",
            footer_alignment="center",
            has_page_number=True,
            page_number_in_footer=True,
            page_number_prefix="第 ",
            page_number_suffix=" 页",
        ),
        toc=[
            TocSpec(level=1, title="第一章 系统架构总览", page_index=0),
            TocSpec(level=2, title="1.1 核心引擎设计", page_index=0),
        ],
        links=[
            LinkSpec(
                page_index=0,
                bbox=(0, 0, 100, 20),
                uri="https://example.com/inkflow-docs",
                anchor_text="墨转官方网站",
            ),
            LinkSpec(
                page_index=0,
                bbox=(0, 0, 100, 20),
                uri="https://example.org/unmatched-ref",
                anchor_text="外部参考链接",
            ),
        ],
        form_fields=[
            FormFieldSpec(page_index=0, name="审批状态", value="已核准"),
            FormFieldSpec(page_index=0, name="申请人", value="张三丰"),
        ],
        annotations=[
            AnnotationSpec(page_index=0, author="审阅人A", content="此处请补充安全边界说明"),
        ],
    )
    opts = ConvertOptions(hf_mode=HeaderFooterMode.NATIVE)
    out_path = tmp_path / "meta_injected.docx"
    rep = sanitize_and_finalize(doc, meta, opts, out_path)

    assert rep.ok is True
    assert rep.headers_injected == 1
    assert rep.footers_injected == 1
    assert rep.headings_applied == 2
    assert rep.hyperlinks_injected == 2
    assert rep.forms_appended == 1  # "已核准" skipped because already in body; "张三丰" appended
    assert rep.annotations_appended == 1

    check_layer1_opc = _load_layer1_checker()
    l1 = check_layer1_opc(out_path)
    assert l1.passed, f"Layer 1 failed: {l1}"

    reopened = docx.Document(str(out_path))
    assert reopened.paragraphs[0].style.name == "Heading 1"
    assert reopened.paragraphs[1].style.name == "Heading 2"
    assert "墨转 PDF 技术规范" in reopened.sections[0].header.paragraphs[0].text
    # Dynamic { PAGE } field present in footer XML
    footer_xml = etree.tostring(reopened.sections[0].footer._element, encoding="unicode")
    assert "PAGE" in footer_xml
    assert "fldChar" in footer_xml

    full_body = "\n".join(p.text for p in reopened.paragraphs)
    assert "张三丰" in full_body
    # Annotation stored as genuine native Word comment in word/comments.xml
    comments_list = list(reopened.comments)
    assert len(comments_list) == 1
    assert "此处请补充安全边界说明" in comments_list[0].text
    assert comments_list[0].author == "审阅人A"

    # External hyperlink relationships and comments.xml verified in package
    with zipfile.ZipFile(out_path, "r") as zf:
        assert "word/comments.xml" in zf.namelist()
        rels_xml = zf.read("word/_rels/document.xml.rels").decode("utf-8")
        assert "https://example.com/inkflow-docs" in rels_xml
        assert "https://example.org/unmatched-ref" in rels_xml
        assert 'TargetMode="External"' in rels_xml


# ---------------------------------------------------------------------------
# 4. Exact Converter Multi-Page Mixed Orientation, AlternateContent, Tables, Images & OCR Tests
# ---------------------------------------------------------------------------


def _build_mixed_test_pdf_bytes() -> tuple[bytes, list[PageGeometry], list[PageAnalysis]]:
    pdf = pymupdf.open()

    # Page 1: Portrait A4 with text, rare chars 𠮷/𠀀, a bordered 2x2 table, and an RGBA image
    p1 = pdf.new_page(width=595, height=842)
    p1.insert_text((60, 80), "Exact Mode Report Title", fontsize=16)
    p1.insert_text((60, 115), "Body paragraph with coordinates.", fontsize=11)
    # Draw bordered 2x2 table at y=180..260
    p1.draw_rect(pymupdf.Rect(60, 180, 460, 260), color=(0, 0, 0), width=1)
    p1.draw_line((60, 220), (460, 220), color=(0, 0, 0), width=1)
    p1.draw_line((260, 180), (260, 260), color=(0, 0, 0), width=1)
    p1.insert_text((75, 205), "Metric", fontsize=10)
    p1.insert_text((275, 205), "Score", fontsize=10)
    p1.insert_text((75, 245), "Precision", fontsize=10)
    p1.insert_text((275, 245), "99.5%", fontsize=10)
    # Insert RGBA image
    p1.insert_image(pymupdf.Rect(60, 300, 220, 420), stream=_make_rgba_png_bytes(160, 120))

    # Page 2: Landscape A4 with CMYK image
    p2 = pdf.new_page(width=842, height=595)
    p2.insert_text((72, 90), "Landscape Page Two Overview", fontsize=14)
    p2.insert_image(pymupdf.Rect(72, 140, 312, 320), stream=_make_cmyk_jpeg_bytes(120, 90))

    # Page 3: Oversized 25-inch x 30-inch poster page (1800 x 2160 pt -> must clamp <= 1584 pt!)
    p3 = pdf.new_page(width=1800, height=2160)
    p3.insert_text((100, 120), "Oversized Poster Page Three", fontsize=24)

    pdf_bytes = pdf.tobytes()
    pdf.close()

    geoms = [
        PageGeometry(page_index=0, source_page_index=0, width_pt=595, height_pt=842),
        PageGeometry(page_index=1, source_page_index=1, width_pt=842, height_pt=595),
        PageGeometry(page_index=2, source_page_index=2, width_pt=1800, height_pt=2160),
    ]
    analyses = [
        PageAnalysis(page_index=0, page_type=PageType.NATIVE, width_pt=595, height_pt=842),
        PageAnalysis(page_index=1, page_type=PageType.NATIVE, width_pt=842, height_pt=595),
        PageAnalysis(
            page_index=2,
            page_type=PageType.NATIVE,
            width_pt=1800,
            height_pt=2160,
            is_oversized=True,
        ),
    ]
    return pdf_bytes, geoms, analyses


def test_exact_converter_multipage_alternate_content_and_layer1_compliance(tmp_path: Path) -> None:
    pdf_bytes, geoms, analyses = _build_mixed_test_pdf_bytes()
    pre = PreprocessedDoc(
        pdf_bytes=pdf_bytes,
        meta=PreprocessMeta(original_page_count=3, selected_pages=[0, 1, 2], page_geometries=geoms),
        page_analyses=analyses,
    )
    opts = ConvertOptions(mode=ConvertMode.EXACT, enhance_tables=True, keep_images=True)
    progress_events: list[ConvertProgress] = []

    doc, stats = convert_exact(
        pre,
        opts,
        NullOCRBackend(),
        on_progress=lambda p: progress_events.append(p),
    )

    assert stats.total_pages == 3
    assert stats.converted_pages == 3
    assert stats.images_embedded >= 2
    assert len(progress_events) == 3

    out_path = tmp_path / "exact_mixed.docx"
    san = sanitize_and_finalize(doc, pre.meta, opts, out_path)
    assert san.ok is True

    # Layer 1 zero-tolerance check
    check_layer1_opc = _load_layer1_checker()
    l1 = check_layer1_opc(out_path)
    assert l1.passed, f"Layer 1 failed: {l1}"

    with zipfile.ZipFile(out_path, "r") as zf:
        root = etree.fromstring(zf.read("word/document.xml"))

        # 1. Verify <mc:AlternateContent> with DrawingML Choice + VML Fallback
        alts = root.findall(f".//{MC}AlternateContent")
        assert len(alts) >= 3
        for alt in alts:
            choice = alt.find(f"{MC}Choice")
            fb = alt.find(f"{MC}Fallback")
            assert choice is not None and choice.get("Requires") == "wps"
            assert fb is not None and fb.find(f"{W}pict/{V}shape/{V}textbox/{W}txbxContent") is not None
            txbx = choice.find(f".//{WPS}txbx/{W}txbxContent")
            assert txbx is not None
            # STRICT RULE: NEVER nest tables or drawings inside w:txbxContent!
            assert txbx.find(f".//{W}tbl") is None
            assert txbx.find(f".//{W}drawing") is None

        # 2. Verify top-level fixed-layout table exists outside textboxes
        body = root.find(f"{W}body")
        assert body is not None
        top_tables = body.findall(f"{W}tbl")
        assert len(top_tables) >= 1
        for tbl in top_tables:
            layout = tbl.find(f"{W}tblPr/{W}tblLayout")
            assert layout is not None and layout.get(f"{W}type") == "fixed"

        # 3. Verify 3 sections: Portrait -> Landscape -> Portrait (clamped <= 31680 twips!)
        from tests.benchmark.verify_docx import _extract_section_orientations

        orients, sec_errs = _extract_section_orientations(root)
        assert not sec_errs
        assert orients == ["PORTRAIT", "LANDSCAPE", "PORTRAIT"]

        # 4. Verify all wp:docPr/@id are strictly positive and globally unique
        ids = [int(dp.get("id")) for dp in root.findall(f".//{WP}docPr")]
        assert ids and all(i > 0 for i in ids)
        assert len(ids) == len(set(ids))


def test_exact_converter_ocr_fallback_and_cancel(tmp_path: Path) -> None:
    pdf = pymupdf.open()
    for i in range(3):
        pg = pdf.new_page(width=595, height=842)
        pg.insert_image(pymupdf.Rect(50, 50, 545, 792), stream=_make_rgba_png_bytes(100, 140))
    pdf_bytes = pdf.tobytes()
    pdf.close()

    geoms = [PageGeometry(page_index=i, source_page_index=i) for i in range(3)]
    analyses = [PageAnalysis(page_index=i, page_type=PageType.SCANNED) for i in range(3)]
    pre = PreprocessedDoc(
        pdf_bytes=pdf_bytes,
        meta=PreprocessMeta(original_page_count=3, selected_pages=[0, 1, 2], page_geometries=geoms),
        page_analyses=analyses,
    )

    # 1. Mock OCR creates editable positioned textboxes
    mock_ocr = _MockOCRBackend(
        lines=[OCRLine(text="扫描件中文识别内容", bbox=(100.0, 120.0, 400.0, 160.0))]
    )
    opts = ConvertOptions(mode=ConvertMode.EXACT, ocr_mode=OCRMode.AUTO)
    doc_ocr, stats_ocr = convert_exact(pre, opts, mock_ocr)
    assert stats_ocr.ocr_pages == 3
    assert mock_ocr.calls == 3
    out_ocr = tmp_path / "exact_ocr.docx"
    rep_ocr = sanitize_and_finalize(doc_ocr, pre.meta, opts, out_ocr)
    assert rep_ocr.ok
    assert _load_layer1_checker()(out_ocr).passed

    # 2. NullOCRBackend gracefully embeds full-page high-res images (no empty pages)
    doc_fb, stats_fb = convert_exact(pre, opts, NullOCRBackend())
    assert stats_fb.fallback_pages == 3
    assert stats_fb.images_embedded == 3
    assert stats_fb.warnings
    out_fb = tmp_path / "exact_fallback.docx"
    rep_fb = sanitize_and_finalize(doc_fb, pre.meta, opts, out_fb)
    assert rep_fb.ok
    assert _load_layer1_checker()(out_fb).passed

    # 3. Cooperative cancel stops immediately
    cancel_ev = threading.Event()
    cancel_ev.set()
    _, stats_cancel = convert_exact(pre, opts, mock_ocr, cancel_event=cancel_ev)
    assert stats_cancel.converted_pages == 0


def test_strip_invalid_xml_chars_preserves_astral_cjk() -> None:
    sample = "测试\x00\x07\x0b\x0c\x1f&#x08;\ud800正常\t\n\r生僻字𠮷𠀀"
    cleaned, cnt = strip_invalid_xml_chars(sample)
    assert cnt == 7
    assert cleaned == "测试正常\t\n\r生僻字𠮷𠀀"


def test_ooxml_sanitizer_page_bookmarks_internal_links_and_per_page_annotations(tmp_path: Path) -> None:
    """Verify _page_N bookmarks, internal #_page_N jumps, and per-page proximal comment mounting."""
    doc = docx.Document()
    # Page 1
    doc.add_paragraph("目录：点击跳转到第三页结论")
    doc.add_paragraph("第一页正文内容段落。")
    doc.add_page_break()
    # Page 2
    doc.add_paragraph("第二页技术架构详述。")
    doc.add_page_break()
    # Page 3
    doc.add_paragraph("第三章 最终验收结论")
    doc.add_paragraph("第三页底部总结段落。")

    meta = PreprocessMeta(
        original_page_count=3,
        selected_pages=[0, 1, 2],
        page_geometries=[
            PageGeometry(page_index=0, source_page_index=0, width_pt=595, height_pt=842),
            PageGeometry(page_index=1, source_page_index=1, width_pt=595, height_pt=842),
            PageGeometry(page_index=2, source_page_index=2, width_pt=595, height_pt=842),
        ],
        links=[
            LinkSpec(
                page_index=0,
                bbox=(60, 60, 260, 80),
                uri="",
                anchor_text="点击跳转到第三页结论",
                link_type="internal",
                target_page=2,
            ),
        ],
        annotations=[
            AnnotationSpec(
                page_index=0,
                author="审阅甲",
                content="第一页目录批注说明",
                bbox=(400, 100, 520, 130),
            ),
            AnnotationSpec(
                page_index=2,
                author="审阅丙",
                content="第三页结论批注核验",
                bbox=(400, 720, 520, 760),
            ),
        ],
    )

    out_path = tmp_path / "bookmarks_and_page_annots.docx"
    rep = sanitize_and_finalize(doc, meta, ConvertOptions(), out_path)
    assert rep.ok is True
    assert rep.hyperlinks_injected == 1
    assert rep.annotations_appended == 2

    check_layer1_opc = _load_layer1_checker()
    l1 = check_layer1_opc(out_path)
    assert l1.passed, f"Layer 1 failed: {l1}"

    with zipfile.ZipFile(out_path, "r") as zf:
        root = etree.fromstring(zf.read("word/document.xml"))
        body = root.find(f"{W}body")
        assert body is not None

        # 1. Verify _page_1, _page_2, _page_3 bookmarks with unique IDs and matching bookmarkEnd
        bm_starts = root.findall(f".//{W}bookmarkStart")
        bm_ends = root.findall(f".//{W}bookmarkEnd")
        bm_names = {b.get(f"{W}name") for b in bm_starts}
        assert {"_page_1", "_page_2", "_page_3"}.issubset(bm_names)
        start_ids = [b.get(f"{W}id") for b in bm_starts]
        end_ids = [b.get(f"{W}id") for b in bm_ends]
        assert len(start_ids) == len(set(start_ids))
        assert set(start_ids) == set(end_ids)

        # 2. Verify internal hyperlink uses w:anchor="_page_3" without dangling r:id
        int_links = [
            hl for hl in root.findall(f".//{W}hyperlink") if hl.get(f"{W}anchor") == "_page_3"
        ]
        assert len(int_links) == 1
        assert int_links[0].get(f"{R}id") is None
        hl_txt = "".join(t.text or "" for t in int_links[0].findall(f".//{W}t"))
        assert hl_txt == "点击跳转到第三页结论"

        # 3. Verify Comment 0 sits on Page 1 (before _page_2) and Comment 1 sits on Page 3 (at/after _page_3)!
        body_children = list(body)
        idx_bm_p2 = next(
            i for i, el in enumerate(body_children)
            if any(b.get(f"{W}name") == "_page_2" for b in el.findall(f".//{W}bookmarkStart"))
        )
        idx_bm_p3 = next(
            i for i, el in enumerate(body_children)
            if any(b.get(f"{W}name") == "_page_3" for b in el.findall(f".//{W}bookmarkStart"))
        )

        comment_child_positions: dict[str, int] = {}
        for i, el in enumerate(body_children):
            for cref in el.findall(f".//{W}commentReference"):
                cid = cref.get(f"{W}id")
                if cid is not None:
                    comment_child_positions[cid] = i

        comments_root = etree.fromstring(zf.read("word/comments.xml"))
        cid_by_text: dict[str, str] = {}
        for c_el in comments_root.findall(f".//{W}comment"):
            cid = c_el.get(f"{W}id", "")
            ctxt = "".join(t.text or "" for t in c_el.findall(f".//{W}t"))
            cid_by_text[ctxt] = cid

        c1_id = cid_by_text["第一页目录批注说明"]
        c3_id = cid_by_text["第三页结论批注核验"]
        assert comment_child_positions[c1_id] < idx_bm_p2, "Page 1 comment must stay on Page 1"
        assert comment_child_positions[c3_id] >= idx_bm_p3, "Page 3 comment must mount on Page 3"


def test_exact_converter_rich_styles_column_split_and_smart_jpeg_compression(tmp_path: Path) -> None:
    """Verify Exact mode superscript/subscript/highlight/strike, wide-gap split, cell vAlign/color, & smart JPEG."""
    import numpy as np
    from inkflow_pdf.engine.exact_converter import _append_fixed_layout_table
    from inkflow_pdf.engine.ir import EnhancedCell, EnhancedTable

    pdf = pymupdf.open()
    p1 = pdf.new_page(width=595, height=842)

    # 1. Superscript ("m" 12pt + raised "2" 7pt) & Subscript ("H" 12pt + lowered "2" 7pt + "O" 12pt)
    p1.insert_text((60, 80), "Area m", fontsize=12)
    p1.insert_text((103, 74), "2", fontsize=7)
    p1.insert_text((140, 80), "Formula H", fontsize=12)
    p1.insert_text((200, 84), "2", fontsize=7)
    p1.insert_text((206, 80), "O", fontsize=12)

    # 2. Inline highlight background box + PDF /Highlight annot + horizontal strikethrough line
    p1.draw_rect(pymupdf.Rect(58, 108, 175, 126), fill=(1.0, 0.95, 0.60), width=0)
    p1.insert_text((60, 121), "HighlightedCode", fontsize=11)

    p1.insert_text((210, 121), "StrikethroughOldTerm", fontsize=11)
    # Mid-height horizontal strikeout line across "StrikethroughOldTerm"
    p1.draw_line((208, 117), (335, 117), color=(0.1, 0.1, 0.1), width=1.0)

    # 3. Same-line wide-gap two-column text (> 2.0 * font_size gap) -> must split into 2 textboxes!
    p1.insert_text((60, 165), "PartyA_LeftColumn", fontsize=11)
    p1.insert_text((330, 165), "PartyB_RightColumn", fontsize=11)

    # 4. Large 3000x2000 continuous-tone photo -> must downsample <= 2200px & encode as JPEG!
    rng = np.random.default_rng(42)
    photo_arr = rng.integers(30, 230, size=(2000, 3000, 3), dtype=np.uint8)
    photo_buf = io.BytesIO()
    Image.fromarray(photo_arr, mode="RGB").save(photo_buf, format="PNG")
    p1.insert_image(pymupdf.Rect(60, 210, 420, 450), stream=photo_buf.getvalue())

    # Page 2: Scanned noisy page (fallback when OCR unavailable -> must compress to JPEG!)
    p2 = pdf.new_page(width=595, height=842)
    scan_arr = rng.integers(180, 255, size=(1600, 1200, 3), dtype=np.uint8)
    scan_buf = io.BytesIO()
    Image.fromarray(scan_arr, mode="RGB").save(scan_buf, format="PNG")
    raw_scan_png_size = len(scan_buf.getvalue())
    p2.insert_image(pymupdf.Rect(0, 0, 595, 842), stream=scan_buf.getvalue())

    pdf_bytes = pdf.tobytes()
    pdf.close()

    pre = PreprocessedDoc(
        pdf_bytes=pdf_bytes,
        meta=PreprocessMeta(
            original_page_count=2,
            selected_pages=[0, 1],
            page_geometries=[
                PageGeometry(page_index=0, source_page_index=0, width_pt=595, height_pt=842),
                PageGeometry(page_index=1, source_page_index=1, width_pt=595, height_pt=842),
            ],
        ),
        page_analyses=[
            PageAnalysis(page_index=0, page_type=PageType.NATIVE, width_pt=595, height_pt=842),
            PageAnalysis(page_index=1, page_type=PageType.SCANNED, width_pt=595, height_pt=842),
        ],
    )
    opts = ConvertOptions(mode=ConvertMode.EXACT, ocr_mode=OCRMode.AUTO, keep_images=True)
    doc, stats = convert_exact(pre, opts, NullOCRBackend())
    assert stats.converted_pages == 2

    # Also append an EnhancedTable exercising vAlign="center", color_hex, header_rows=2, has_inside_h=True
    custom_cell_0 = EnhancedCell(row=0, col=0, text="指标名称", bold=True)
    custom_cell_1 = EnhancedCell(row=1, col=0, text="-12.5%", bold=False)
    setattr(custom_cell_1, "color_hex", "CC0000")
    custom_tbl = EnhancedTable(
        page_index=0,
        bbox=(60, 480, 360, 560),
        rows=2,
        cols=1,
        cells=[custom_cell_0, custom_cell_1],
        col_widths_pt=[300.0],
        has_borders=False,
        is_three_line=False,
        has_header_row=True,
    )
    setattr(custom_tbl, "header_rows", 1)
    setattr(custom_tbl, "has_inside_h", True)
    _append_fixed_layout_table(doc, custom_tbl, prefer_cjk="Microsoft YaHei")

    out_path = tmp_path / "exact_v11_rich.docx"
    rep = sanitize_and_finalize(doc, pre.meta, opts, out_path)
    assert rep.ok is True
    assert _load_layer1_checker()(out_path).passed

    # DOCX with both 3000x2000 photo + 1600x1200 scan fallback must be compact (< 30% of combined raw PNGs!)
    total_raw_png_bytes = len(photo_buf.getvalue()) + raw_scan_png_size
    assert out_path.stat().st_size < total_raw_png_bytes * 0.25
    assert out_path.stat().st_size < raw_scan_png_size * 0.45

    with zipfile.ZipFile(out_path, "r") as zf:
        root = etree.fromstring(zf.read("word/document.xml"))

        # Verify superscript & subscript w:vertAlign + compensated base size (>= 22 half-pt, not tiny 14!)
        vert_aligns = {va.get(f"{W}val") for va in root.findall(f".//{W}vertAlign")}
        assert "superscript" in vert_aligns
        assert "subscript" in vert_aligns
        for r_el in root.findall(f".//{W}r"):
            va = r_el.find(f"{W}rPr/{W}vertAlign")
            if va is not None:
                sz_el = r_el.find(f"{W}rPr/{W}sz")
                assert sz_el is not None and int(sz_el.get(f"{W}val", "0")) >= 20

        # Verify inline highlight w:shd & strikethrough w:strike
        run_shds = [
            s.get(f"{W}fill") for s in root.findall(f".//{W}rPr/{W}shd") if s.get(f"{W}fill")
        ]
        assert run_shds, "Expected inline w:rPr/w:shd highlight shading"
        assert root.findall(f".//{W}rPr/{W}strike"), "Expected w:rPr/w:strike element"

        # Verify PartyA_LeftColumn and PartyB_RightColumn were split into separate positioned textboxes
        party_boxes_x: dict[str, int] = {}
        for choice in root.findall(f".//{MC}Choice"):
            txt = "".join(t.text or "" for t in choice.findall(f".//{W}t"))
            pos_x = choice.find(f".//{WP}positionH/{WP}posOffset")
            if pos_x is not None and pos_x.text:
                if "PartyA_LeftColumn" in txt:
                    assert "PartyB_RightColumn" not in txt, "Wide-gap columns must NOT glue into one box!"
                    party_boxes_x["A"] = int(pos_x.text)
                if "PartyB_RightColumn" in txt:
                    party_boxes_x["B"] = int(pos_x.text)
        assert "A" in party_boxes_x and "B" in party_boxes_x
        assert (party_boxes_x["B"] - party_boxes_x["A"]) > int(200 * 12700)

        # Verify table cell vAlign="center", red color_hex="CC0000", and insideH border
        tbl_el = root.find(f".//{W}body/{W}tbl")
        assert tbl_el is not None
        assert tbl_el.find(f".//{W}tcPr/{W}vAlign[@{W}val='center']") is not None
        assert tbl_el.find(f".//{W}rPr/{W}color[@{W}val='CC0000']") is not None
        inside_h = tbl_el.find(f"{W}tblPr/{W}tblBorders/{W}insideH")
        assert inside_h is not None and inside_h.get(f"{W}val") == "single"

        # Verify embedded media downsampled <= 2200px, aspect ratio error < 0.2%, and encoded as JPEG
        media_names = [n for n in zf.namelist() if n.startswith("word/media/")]
        assert len(media_names) >= 2
        assert any(n.lower().endswith((".jpg", ".jpeg")) for n in media_names)
        for mn in media_names:
            with Image.open(io.BytesIO(zf.read(mn))) as im:
                w_px, h_px = im.size
                assert max(w_px, h_px) <= 2200
                if w_px > h_px:
                    # 3000x2000 -> 1.5000 aspect ratio
                    ar_err = abs((w_px / h_px) - 1.5) / 1.5
                    assert ar_err < 0.002, f"Aspect ratio error {ar_err:.4%} >= 0.2%"


def test_v15_exact_native_and_ocr_zones_separate_font_and_headers(tmp_path: Path, monkeypatch):
    import pymupdf
    from PIL import ImageDraw
    from inkflow_pdf.core.models import (
        ConvertMode,
        ConvertOptions,
        HeaderFooterMode,
        OCRMode,
        RecognitionZones,
        ZoneExtractPolicy,
        ZoneRect,
    )
    from inkflow_pdf.engine.ocr.base import OCRLine, OCRPageResult
    from inkflow_pdf.engine.pipeline import run_conversion

    def _cjk_kw() -> dict[str, str]:
        return {"fontname": "china-ss"}

    # (A) Native 3-page PDF: 8.5pt header, 14pt body, outside margin note
    nat_pdf = tmp_path / "exact_native_zones.pdf"
    nd = pymupdf.open()
    for i in range(3):
        pg = nd.new_page(width=420.0, height=595.0)
        pg.insert_text((45.0, 32.0), "企业架构规范", fontsize=8.5, **_cjk_kw())
        pg.insert_text((345.0, 32.0), str(i + 1), fontsize=8.5, **_cjk_kw())
        pg.insert_text((50.0, 140.0), f"第{i + 1}页大号正文段落标题", fontsize=14.0, **_cjk_kw())
        pg.insert_text((5.0, 260.0), "框外装订批注", fontsize=8.0, **_cjk_kw())
        pg.insert_text((195.0, 566.0), f"第 {i + 1} 页", fontsize=8.0, **_cjk_kw())
    nd.save(str(nat_pdf))
    nd.close()

    zones_sep = RecognitionZones(
        enabled=True,
        body=ZoneRect(x0=0.09, y0=0.11, x1=0.92, y1=0.89),
        header=ZoneRect(x0=0.09, y0=0.02, x1=0.92, y1=0.09),
        footer=ZoneRect(x0=0.09, y0=0.91, x1=0.92, y1=0.98),
        header_policy=ZoneExtractPolicy.SEPARATE,
        footer_policy=ZoneExtractPolicy.SEPARATE,
    )

    # A1. Repeating header/footer + NATIVE mode -> emitted to word/header*.xml & word/footer*.xml
    out_nat_native = tmp_path / "exact_zones_native_hf.docx"
    rep_nn = run_conversion(
        nat_pdf,
        out_nat_native,
        ConvertOptions(
            mode=ConvertMode.EXACT,
            hf_mode=HeaderFooterMode.NATIVE,
            zones=zones_sep,
        ),
    )
    assert rep_nn.is_success
    assert _load_layer1_checker()(out_nat_native).passed
    with zipfile.ZipFile(out_nat_native, "r") as zf:
        doc_xml = zf.read("word/document.xml").decode("utf-8", errors="ignore")
        assert "大号正文段落标题" in doc_xml
        assert "框外装订批注" not in doc_xml
        assert "企业架构规范" not in doc_xml
        hdr_xmls = "\n".join(
            zf.read(n).decode("utf-8", errors="ignore")
            for n in zf.namelist()
            if n.startswith("word/header") and n.endswith(".xml")
        )
        assert "企业架构规范" in hdr_xmls

    # A2. Non-NATIVE (KEEP_BODY) -> in-place <mc:AlternateContent> boxes preserving small 8.5pt font size
    out_nat_inplace = tmp_path / "exact_zones_inplace_hf.docx"
    rep_ni = run_conversion(
        nat_pdf,
        out_nat_inplace,
        ConvertOptions(
            mode=ConvertMode.EXACT,
            hf_mode=HeaderFooterMode.KEEP_BODY,
            zones=zones_sep,
        ),
    )
    assert rep_ni.is_success
    assert _load_layer1_checker()(out_nat_inplace).passed
    with zipfile.ZipFile(out_nat_inplace, "r") as zf:
        root_ni = etree.fromstring(zf.read("word/document.xml"))
        hdr_sz: list[int] = []
        body_sz: list[int] = []
        for choice in root_ni.findall(f".//{MC}Choice"):
            txt = "".join(t.text or "" for t in choice.findall(f".//{W}t"))
            sz_el = choice.find(f".//{W}rPr/{W}sz")
            if sz_el is None:
                continue
            val = int(sz_el.get(f"{W}val", "0"))
            if "企业架构规范" in txt:
                hdr_sz.append(val)
            if "大号正文段落标题" in txt:
                body_sz.append(val)
        assert hdr_sz and body_sz
        assert max(hdr_sz) <= 20  # <= 10pt, NOT snapped up to 14pt!
        assert min(body_sz) >= 26  # >= 13pt

    # (B) OCR 2-page exact PDF via OCRPagePrefetchScheduler with unique headers -> in-place small box
    ocr_pdf = tmp_path / "exact_ocr_zones.pdf"
    od = pymupdf.open()
    for _ in range(2):
        im = Image.new("RGB", (840, 1190), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        dr.rectangle([80, 180, 720, 420], fill=(20, 20, 20))
        dr.rectangle([80, 40, 320, 62], fill=(20, 20, 20))
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        pg = od.new_page(width=420.0, height=595.0)
        pg.insert_image(pg.rect, stream=buf.getvalue())
    od.save(str(ocr_pdf))
    od.close()

    class _ExactZonedMockOCR(_MockOCRBackend):
        def __init__(self) -> None:
            self.batch_calls = 0
            self._h_idx = 0

        def recognize_batch(self, images, lang_hint="zh-Hans"):
            self.batch_calls += 1
            outs = []
            for img in images:
                iw, ih = img.size
                if ih > 400:
                    outs.append(
                        OCRPageResult(
                            lines=[OCRLine(text="精确扫描大字正文段落", bbox=(40.0, 80.0, 520.0, 164.0), confidence=0.98)],
                            image_width=iw,
                            image_height=ih,
                            backend_name="exact_zoned_mock",
                        )
                    )
                else:
                    tag = ["特刊甲篇", "附录乙篇"][self._h_idx % 2]
                    self._h_idx += 1
                    outs.append(
                        OCRPageResult(
                            lines=[OCRLine(text=tag, bbox=(20.0, 10.0, 180.0, 30.0), confidence=0.98)],
                            image_width=iw,
                            image_height=ih,
                            backend_name="exact_zoned_mock",
                        )
                    )
            return outs

    z_hdr_only = RecognitionZones(
        enabled=True,
        body=ZoneRect(x0=0.06, y0=0.12, x1=0.94, y1=0.92),
        header=ZoneRect(x0=0.06, y0=0.02, x1=0.94, y1=0.09),
        header_policy=ZoneExtractPolicy.SEPARATE,
        footer_policy=ZoneExtractPolicy.IGNORE,
    )
    ocr_mock = _ExactZonedMockOCR()
    monkeypatch.setattr("inkflow_pdf.engine.pipeline.resolve_ocr_backend", lambda *a, **kw: ocr_mock)
    out_ocr = tmp_path / "exact_ocr_zones.docx"
    rep_ocr = run_conversion(
        ocr_pdf,
        out_ocr,
        ConvertOptions(
            mode=ConvertMode.EXACT,
            ocr_mode=OCRMode.FORCE,
            hf_mode=HeaderFooterMode.NATIVE,
            zones=z_hdr_only,
        ),
    )
    assert rep_ocr.is_success
    assert ocr_mock.batch_calls >= 1
    assert _load_layer1_checker()(out_ocr).passed
    with zipfile.ZipFile(out_ocr, "r") as zf:
        root_ocr = etree.fromstring(zf.read("word/document.xml"))
        h_sizes: list[int] = []
        b_sizes: list[int] = []
        for choice in root_ocr.findall(f".//{MC}Choice"):
            txt = "".join(t.text or "" for t in choice.findall(f".//{W}t"))
            sz_el = choice.find(f".//{W}rPr/{W}sz")
            if sz_el is None:
                continue
            val = int(sz_el.get(f"{W}val", "0"))
            if "特刊甲篇" in txt or "附录乙篇" in txt:
                h_sizes.append(val)
            if "精确扫描大字正文段落" in txt:
                b_sizes.append(val)
        assert h_sizes and b_sizes
        assert max(h_sizes) <= 22
        assert min(b_sizes) >= 26


def test_v15_pipeline_single_cjk_typography_call(tmp_path: Path, monkeypatch):
    import pymupdf
    import inkflow_pdf.engine.cjk_fonts as cjk_fonts
    import inkflow_pdf.engine.ooxml_sanitizer as ooxml_san
    from inkflow_pdf.core.models import ConvertOptions, RecognitionZones, ZoneRect
    from inkflow_pdf.engine.pipeline import run_conversion

    pdf_path = tmp_path / "pipeline_cjk_once.pdf"
    pd = pymupdf.open()
    pg = pd.new_page(width=420.0, height=595.0)
    pg.insert_text((50.0, 120.0), "流水线端到端字体规范验证文本。", fontsize=11.0, fontname="china-ss")
    pd.save(str(pdf_path))
    pd.close()

    call_count = 0
    orig_detailed = cjk_fonts.apply_cjk_typography_detailed

    def _spy_detailed(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return orig_detailed(*args, **kwargs)

    monkeypatch.setattr(cjk_fonts, "apply_cjk_typography_detailed", _spy_detailed)
    monkeypatch.setattr(ooxml_san, "apply_cjk_typography_detailed", _spy_detailed)

    out_docx = tmp_path / "pipeline_cjk_once.docx"
    rep = run_conversion(
        pdf_path,
        out_docx,
        ConvertOptions(zones=RecognitionZones(enabled=True, body=ZoneRect(0.05, 0.08, 0.95, 0.92))),
    )
    assert rep.is_success
    assert _load_layer1_checker()(out_docx).passed
    assert call_count == 1


