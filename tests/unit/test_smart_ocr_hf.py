"""Unit and end-to-end tests for smart OCR header/footer recognition and Word display optimization."""

from __future__ import annotations

import io
from pathlib import Path
import zipfile

import docx
from lxml import etree
from PIL import Image, ImageDraw
import pymupdf

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertOptions,
    HeaderFooterMode,
    OCRMode,
)
from inkflow_pdf.engine.cjk_fonts import load_pil_font
from inkflow_pdf.engine.ocr.base import OCRBackend, OCRLine, OCRPageResult, OCRWord
from inkflow_pdf.engine.pipeline import run_conversion
from tests.benchmark.verify_docx import check_layer1_opc

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class _SequenceMockOCR(OCRBackend):
    """Deterministic multi-page OCR backend returning pre-scripted ``OCRPageResult`` per call."""

    def __init__(self, results: list[OCRPageResult]) -> None:
        self._results = list(results)
        self._idx = 0

    @property
    def name(self) -> str:
        return "seq_mock_ocr"

    def is_available(self) -> bool:
        return True

    def unavailable_reason(self) -> str:
        return ""

    def available_languages(self) -> list[str]:
        return ["zh-Hans", "en-US"]

    def recognize(self, image: Image.Image, lang_hint: str = "auto") -> OCRPageResult:
        res = self._results[min(self._idx, len(self._results) - 1)]
        self._idx += 1
        im_w = getattr(image, "width", 0) or (image.shape[1] if hasattr(image, "shape") else res.image_width)
        im_h = getattr(image, "height", 0) or (image.shape[0] if hasattr(image, "shape") else res.image_height)
        if im_w == res.image_width and im_h == res.image_height:
            return res
        sx = float(im_w) / float(max(1, res.image_width))
        sy = float(im_h) / float(max(1, res.image_height))
        scaled_lines = [
            OCRLine(
                text=ln.text,
                bbox=(ln.bbox[0] * sx, ln.bbox[1] * sy, ln.bbox[2] * sx, ln.bbox[3] * sy),
                confidence=ln.confidence,
                words=[
                    OCRWord(
                        text=w.text,
                        bbox=(w.bbox[0] * sx, w.bbox[1] * sy, w.bbox[2] * sx, w.bbox[3] * sy),
                        confidence=w.confidence,
                    )
                    for w in ln.words
                ],
            )
            for ln in res.lines
        ]
        return OCRPageResult(lines=scaled_lines, image_width=int(im_w), image_height=int(im_h))


def _make_scanned_pdf_from_images(pdf_path: Path, images: list[Image.Image], w_pt: float = 420.0, h_pt: float = 595.0) -> None:
    pdf = pymupdf.open()
    for im in images:
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        pg = pdf.new_page(width=w_pt, height=h_pt)
        pg.insert_image(pg.rect, stream=buf.getvalue())
    pdf.save(str(pdf_path))
    pdf.close()


def _read_docx_part_texts(docx_path: Path, prefix: str) -> str:
    chunks: list[str] = []
    with zipfile.ZipFile(docx_path, "r") as zf:
        for name in sorted(zf.namelist()):
            if name.startswith(prefix) and name.endswith(".xml"):
                chunks.append(zf.read(name).decode("utf-8", errors="ignore"))
    return "\n".join(chunks)


def test_single_page_ocr_smart_hf_rule_footnote_shield_and_word_styling(
    tmp_path: Path, monkeypatch
) -> None:
    """1-page scanned PDF: header above rule + footnote under short rule + bottom page num."""
    img_w, img_h = 840, 1190
    im = Image.new("RGB", (img_w, img_h), (255, 255, 255))
    dr = ImageDraw.Draw(im)
    # Full-width top header rule at y=118 px (~9.9% of page height)
    dr.line([(90, 118), (750, 118)], fill=(40, 40, 40), width=2)
    # Body visual strokes so blank-page check passes
    for row_i in range(6):
        y_px = 185 + row_i * 75
        dr.rectangle([95, y_px, 735, y_px + 24], fill=(30, 30, 30))
    # Short left-aligned footnote separator rule at y=940 px (spans ~28% of printable width!)
    dr.line([(95, 940), (280, 940)], fill=(50, 50, 50), width=2)

    pdf_path = tmp_path / "single_scanned_book_p16.pdf"
    _make_scanned_pdf_from_images(pdf_path, [im])

    ocr_page = OCRPageResult(
        image_width=img_w,
        image_height=img_h,
        lines=[
            OCRLine(
                text="德法之争：伽达默尔与德里达的对话 ____    16",
                bbox=(92.0, 78.0, 748.0, 102.0),
                words=[
                    OCRWord(text="德法之争：伽达默尔与德里达的对话 ____", bbox=(92.0, 78.0, 430.0, 102.0)),
                    OCRWord(text="16", bbox=(712.0, 78.0, 748.0, 102.0)),
                ],
            ),
            OCRLine(text="解释学在二十世纪德法哲学对话中占据着核心地位。", bbox=(135.0, 182.0, 742.0, 212.0)),
            OCRLine(text="理解并非主体对客体的单向占有，而是视域融合的过程。", bbox=(95.0, 240.0, 742.0, 270.0)),
            OCRLine(text="① 译注：此处指解释学循环中的前理解结构。", bbox=(95.0, 962.0, 580.0, 986.0)),
            OCRLine(text="— 16 —", bbox=(375.0, 1095.0, 465.0, 1119.0)),
        ],
    )

    # Register mock OCR provider via modular registry for clean deterministic routing
    monkeypatch.setattr(
        "inkflow_pdf.engine.pipeline.resolve_ocr_backend",
        lambda *a, **kw: _SequenceMockOCR([ocr_page]),
    )

    # 1. Flowing + NATIVE (default): header & footer stripped from body, footnote kept, styled <w:hdr>/<w:ftr>
    out_flowing = tmp_path / "single_flowing_native.docx"
    rep_fl = run_conversion(
        pdf_path,
        out_flowing,
        ConvertOptions(mode=ConvertMode.FLOWING, hf_mode=HeaderFooterMode.NATIVE, ocr_mode=OCRMode.AUTO),
    )
    assert rep_fl.is_success
    assert check_layer1_opc(out_flowing).passed

    doc_fl = docx.Document(str(out_flowing))
    body_text = "\n".join(p.text for p in doc_fl.paragraphs)
    assert "解释学在二十世纪德法哲学对话中占据着核心地位" in body_text
    assert "① 译注：此处指解释学循环中的前理解结构。" in body_text
    assert "德法之争" not in body_text
    assert "— 16 —" not in body_text

    hdr_xml = _read_docx_part_texts(out_flowing, "word/header")
    ftr_xml = _read_docx_part_texts(out_flowing, "word/footer")
    doc_xml = _read_docx_part_texts(out_flowing, "word/document")
    assert "德法之争：伽达默尔与德里达的对话" in hdr_xml
    assert "____" not in hdr_xml  # OCR rule-line underscore noise cleaned!
    assert "<w:tab/>" in hdr_xml
    assert " PAGE " in hdr_xml
    assert 'w:color w:val="666666"' in hdr_xml or 'w:val="666666"' in hdr_xml
    assert 'w:color="BFBFBF"' in hdr_xml and 'w:sz="4"' in hdr_xml
    assert " PAGE " in ftr_xml
    assert 'w:start="16"' in doc_xml

    # 2. Exact + NATIVE: header & footer stripped from positioned textboxes and emitted to <w:hdr>/<w:ftr>
    out_exact = tmp_path / "single_exact_native.docx"
    rep_ex = run_conversion(
        pdf_path,
        out_exact,
        ConvertOptions(mode=ConvertMode.EXACT, hf_mode=HeaderFooterMode.NATIVE, ocr_mode=OCRMode.AUTO),
    )
    assert rep_ex.is_success
    assert check_layer1_opc(out_exact).passed
    ex_doc_xml = _read_docx_part_texts(out_exact, "word/document")
    ex_hdr_xml = _read_docx_part_texts(out_exact, "word/header")
    assert "解释学在二十世纪德法哲学对话中占据着核心地位" in ex_doc_xml
    assert "① 译注" in ex_doc_xml
    assert "德法之争" not in ex_doc_xml
    assert "— 16 —" not in ex_doc_xml
    assert "德法之争：伽达默尔与德里达的对话" in ex_hdr_xml

    # 3. Flowing + IGNORE: stripped from body, zero <w:hdr>/<w:ftr> injected
    out_ign = tmp_path / "single_flowing_ignore.docx"
    rep_ig = run_conversion(
        pdf_path,
        out_ign,
        ConvertOptions(mode=ConvertMode.FLOWING, hf_mode=HeaderFooterMode.IGNORE, ocr_mode=OCRMode.AUTO),
    )
    assert rep_ig.is_success
    doc_ig = docx.Document(str(out_ign))
    ig_body = "\n".join(p.text for p in doc_ig.paragraphs)
    assert "德法之争" not in ig_body and "— 16 —" not in ig_body
    assert "① 译注" in ig_body
    assert "德法之争" not in _read_docx_part_texts(out_ign, "word/header")

    # 4. Flowing + KEEP_BODY: preserved inside body
    out_keep = tmp_path / "single_flowing_keep.docx"
    rep_kp = run_conversion(
        pdf_path,
        out_keep,
        ConvertOptions(mode=ConvertMode.FLOWING, hf_mode=HeaderFooterMode.KEEP_BODY, ocr_mode=OCRMode.AUTO),
    )
    assert rep_kp.is_success
    doc_kp = docx.Document(str(out_keep))
    kp_body = "\n".join(p.text for p in doc_kp.paragraphs)
    assert "德法之争" in kp_body


def test_two_page_alternating_odd_even_headers_and_cross_page_merge(
    tmp_path: Path, monkeypatch
) -> None:
    """2-page selection (p.16 even + p.17 odd) with 0% text overlap headers & cross-page sentence."""
    img_w, img_h = 840, 1190
    imgs: list[Image.Image] = []
    for _ in range(2):
        im = Image.new("RGB", (img_w, img_h), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        for k in range(5):
            for col_x in range(100, 720, 28):
                dr.rectangle([col_x, 200 + k * 80, col_x + 16, 218 + k * 80], fill=(25, 25, 25))
        imgs.append(im)

    pdf_path = tmp_path / "odd_even_2p_scan.pdf"
    _make_scanned_pdf_from_images(pdf_path, imgs)

    # Even page 16: header="德法之争" (no rule, no top pnum, h=25px vs body h=28px -> relies on locked band!)
    p16 = OCRPageResult(
        image_width=img_w,
        image_height=img_h,
        lines=[
            OCRLine(text="德法之争", bbox=(365.0, 96.0, 475.0, 121.0)),
            OCRLine(text="伽达默尔在巴黎会晤中提出文本理解始终依赖于对话双方的", bbox=(140.0, 195.0, 742.0, 223.0)),
            OCRLine(text="① 参见1981年巴黎歌德学院演讲记录。", bbox=(95.0, 975.0, 520.0, 998.0)),
            OCRLine(text="16", bbox=(405.0, 1098.0, 435.0, 1122.0)),
        ],
    )
    # Odd page 17: header="文本与解释" (0% overlap with "德法之争", same locked top band y=96..121!)
    p17 = OCRPageResult(
        image_width=img_w,
        image_height=img_h,
        lines=[
            OCRLine(text="文本与解释", bbox=(355.0, 97.0, 485.0, 122.0)),
            OCRLine(text="善意预设，而德里达则从延异角度对这一连续性提出了追问。", bbox=(95.0, 195.0, 735.0, 223.0)),
            OCRLine(text="这一分歧构成了当代欧陆哲学极具代表性的思想交锋。", bbox=(140.0, 255.0, 735.0, 283.0)),
            OCRLine(text="17", bbox=(405.0, 1098.0, 435.0, 1122.0)),
        ],
    )

    monkeypatch.setattr(
        "inkflow_pdf.engine.pipeline.resolve_ocr_backend",
        lambda *a, **kw: _SequenceMockOCR([p16, p17]),
    )

    out_docx = tmp_path / "odd_even_2p_out.docx"
    rep = run_conversion(pdf_path, out_docx, ConvertOptions(mode=ConvertMode.FLOWING))
    assert rep.is_success
    assert check_layer1_opc(out_docx).passed

    doc_out = docx.Document(str(out_docx))
    paras = [p.text for p in doc_out.paragraphs if p.text.strip()]
    joined = "\n".join(paras)

    # Zero header/footer leaked into body
    assert "德法之争" not in joined
    assert "文本与解释" not in joined
    assert "\n16\n" not in f"\n{joined}\n"
    assert "\n17\n" not in f"\n{joined}\n"

    # Cross-page sentence seamlessly joined across p16 -> p17, and footnote ① placed after it!
    assert any(
        "对话双方的善意预设，而德里达则从延异角度" in p for p in paras
    ), f"Expected merged cross-page sentence, got: {paras}"
    assert any(p.startswith("① 参见1981年") for p in paras)

    # Both odd and even headers synthesized into native Word <w:hdr> with exact p.16=even / p.17=odd parity!
    assert "德法之争" in doc_out.sections[0].even_page_header.paragraphs[0].text
    assert "文本与解释" in doc_out.sections[0].header.paragraphs[0].text
    hdr_xml = _read_docx_part_texts(out_docx, "word/header")
    settings_xml = _read_docx_part_texts(out_docx, "word/settings")
    doc_xml = _read_docx_part_texts(out_docx, "word/document")
    assert "德法之争" in hdr_xml
    assert "文本与解释" in hdr_xml
    assert "evenAndOddHeaders" in settings_xml
    assert 'w:start="16"' in doc_xml


def test_large_document_title_and_numbered_heading_never_misclassified_as_header(
    tmp_path: Path, monkeypatch
) -> None:
    """Guardrail: large document title or numbered section heading on top of page stays in body."""
    img_w, img_h = 840, 1190
    im = Image.new("RGB", (img_w, img_h), (255, 255, 255))
    dr = ImageDraw.Draw(im)
    dr.rectangle([120, 100, 680, 150], fill=(20, 20, 20))
    dr.rectangle([100, 220, 720, 250], fill=(20, 20, 20))

    pdf_path = tmp_path / "title_not_header.pdf"
    _make_scanned_pdf_from_images(pdf_path, [im])

    ocr_page = OCRPageResult(
        image_width=img_w,
        image_height=img_h,
        lines=[
            OCRLine(text="1. 核心架构与技术方案总览", bbox=(95.0, 98.0, 560.0, 142.0)),  # h=44px > body 28px
            OCRLine(text="本节介绍本地离线文档转换引擎的整体模块化架构设计。", bbox=(95.0, 210.0, 735.0, 238.0)),
            OCRLine(text="各子模块通过统一注册中心按需装配并独立演进。", bbox=(95.0, 262.0, 700.0, 290.0)),
        ],
    )
    monkeypatch.setattr(
        "inkflow_pdf.engine.pipeline.resolve_ocr_backend",
        lambda *a, **kw: _SequenceMockOCR([ocr_page]),
    )

    out_docx = tmp_path / "title_not_header.docx"
    rep = run_conversion(pdf_path, out_docx, ConvertOptions(mode=ConvertMode.FLOWING))
    assert rep.is_success
    doc_out = docx.Document(str(out_docx))
    body = "\n".join(p.text for p in doc_out.paragraphs)
    assert "1. 核心架构与技术方案总览" in body
    assert "核心架构与技术方案总览" not in _read_docx_part_texts(out_docx, "word/header")


def test_real_offline_neural_ocr_book_pages_smart_hf_end_to_end(tmp_path: Path) -> None:
    """Real offline PP-OCRv6 neural recognition on rendered 2-page scanned book PDF."""
    font_hdr = load_pil_font("sans", 22)
    font_body = load_pil_font("sans", 30)
    font_fn = load_pil_font("sans", 22)

    images: list[Image.Image] = []
    headers = [("同济文化丛书", "16"), ("17", "对话与解释")]
    bodies = [
        [
            "在现代哲学语境中，文本解释始终面临着传统与创新的张力。",
            "每一次阅读都是与文本重新展开的深度对话与意义生成。",
        ],
        [
            "不同思想传统之间的交锋为我们打开了更为广阔的思考空间。",
            "保持开放的诠释姿态有助于理解多元文本背后的深层逻辑。",
        ],
    ]

    for idx in range(2):
        im = Image.new("RGB", (1240, 1754), (255, 255, 255))
        dr = ImageDraw.Draw(im)
        h_left, h_right = headers[idx]
        dr.text((130, 115), h_left, fill=(45, 45, 45), font=font_hdr)
        dr.text((1040, 115), h_right, fill=(45, 45, 45), font=font_hdr)
        dr.line([(130, 156), (1110, 156)], fill=(60, 60, 60), width=2)

        y_cur = 250
        for line in bodies[idx]:
            dr.text((130, y_cur), line, fill=(15, 15, 15), font=font_body)
            y_cur += 72

        if idx == 0:
            dr.line([(130, 1430), (410, 1430)], fill=(70, 70, 70), width=2)
            dr.text((130, 1452), "① 注释：参见导论第三节关于视域融合的说明。", fill=(30, 30, 30), font=font_fn)

        dr.text((590, 1605), f"— {16 + idx} —", fill=(45, 45, 45), font=font_hdr)
        images.append(im)

    pdf_path = tmp_path / "real_neural_book_hf.pdf"
    _make_scanned_pdf_from_images(pdf_path, images)

    out_docx = tmp_path / "real_neural_book_hf.docx"
    rep = run_conversion(
        pdf_path,
        out_docx,
        ConvertOptions(mode=ConvertMode.FLOWING, hf_mode=HeaderFooterMode.NATIVE, ocr_model="fast"),
    )
    assert rep.is_success
    assert check_layer1_opc(out_docx).passed

    doc_out = docx.Document(str(out_docx))
    body_txt = "\n".join(p.text for p in doc_out.paragraphs)
    assert "文本解释" in body_txt
    assert "深层逻辑" in body_txt
    assert "视域融合" in body_txt
    assert "同济文化丛书" not in body_txt
    assert "对话与解释" not in body_txt

    hdr_xml = _read_docx_part_texts(out_docx, "word/header")
    ftr_xml = _read_docx_part_texts(out_docx, "word/footer")
    assert "同济文化丛书" in hdr_xml or "对话与解释" in hdr_xml
    assert 'w:color="BFBFBF"' in hdr_xml
    assert " PAGE " in ftr_xml or " PAGE " in hdr_xml
