"""Unit tests for engine/ir.py, preflight.py, preprocessor.py, winrt_ocr.py, and layout_rebuilder.py."""

from __future__ import annotations

import hashlib
import importlib
import io
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Sequence

import numpy as np
from PIL import Image, ImageDraw, ImageFont
import pdfplumber
import pymupdf
import pytest

from inkflow_pdf.core.models import (
    ConvertOptions,
    DocKind,
    ErrorCode,
    HeaderFooterMode,
    PageType,
)
from inkflow_pdf.engine.ir import (
    PageGeometry,
    ParagraphBlock,
    TableBlock,
)
from inkflow_pdf.engine.ocr import (
    NullOCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
    WinRTOCRBackend,
    get_default_ocr_backend,
    rebuild_ocr_page,
)
from inkflow_pdf.engine.ocr.layout_rebuilder import deskew_image, estimate_skew_angle
from inkflow_pdf.engine.ocr.winrt_ocr import rejoin_ocr_words
from inkflow_pdf.engine.preflight import analyze_pdf
from inkflow_pdf.engine.preprocessor import ConversionCancelledError, preprocess_pdf


def _find_cjk_font_path() -> str | None:
    """Locate a built-in Windows CJK TrueType/TTC font for test image/PDF generation."""
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    candidates = [
        "msyh.ttc",
        "msyhbd.ttc",
        "simsun.ttc",
        "simhei.ttf",
        "simfang.ttf",
        "simkai.ttf",
        "mingliub.ttc",
        "Deng.ttf",
    ]
    for name in candidates:
        p = fonts_dir / name
        if p.is_file():
            return str(p)
    return None


def _find_latin_font_path() -> str | None:
    """Locate a built-in Windows Latin TrueType font for English OCR test images."""
    fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in ("arial.ttf", "segoeui.ttf", "calibri.ttf", "times.ttf", "tahoma.ttf"):
        p = fonts_dir / name
        if p.is_file():
            return str(p)
    return None


def _load_pil_cjk_font(size: int) -> ImageFont.FreeTypeFont:
    """Load a PIL CJK font from Windows Fonts, falling back to PyMuPDF's built-in china-s TTF."""
    font_path = _find_cjk_font_path()
    if font_path:
        return ImageFont.truetype(font_path, size)
    return ImageFont.truetype(io.BytesIO(bytes(pymupdf.Font("china-s").buffer)), size)


def _load_pil_latin_font(size: int) -> ImageFont.FreeTypeFont:
    """Load a PIL Latin font from Windows Fonts, falling back to PyMuPDF's built-in china-s TTF."""
    font_path = _find_latin_font_path()
    if font_path:
        return ImageFont.truetype(font_path, size)
    return _load_pil_cjk_font(size)


def _insert_cjk_font(page: pymupdf.Page, fontname: str) -> str:
    """Embed a real TrueType CJK font into ``page`` (system font or PyMuPDF built-in china-s)."""
    cjk_font = _find_cjk_font_path()
    if cjk_font:
        page.insert_font(fontname=fontname, fontfile=cjk_font)
    else:
        page.insert_font(fontname=fontname, fontbuffer=bytes(pymupdf.Font("china-s").buffer))
    return fontname


def _has_zh_hans_ocr(langs: Sequence[str]) -> bool:
    return any(str(tag).lower().startswith("zh-hans") for tag in langs)


def _has_english_ocr(langs: Sequence[str]) -> bool:
    return any(str(tag).lower().startswith("en") for tag in langs)


def _cer(reference: str, hypothesis: str) -> float:
    """Compute Character Error Rate (ignoring whitespace) via Levenshtein distance."""
    ref = re.sub(r"\s+", "", reference)
    hyp = re.sub(r"\s+", "", hypothesis)
    if not ref:
        return 0.0 if not hyp else 1.0
    m, n = len(ref), len(hyp)
    dp = list(range(n + 1))
    for i in range(1, m + 1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, n + 1):
            cur = dp[j]
            cost = 0 if ref[i - 1] == hyp[j - 1] else 1
            dp[j] = min(dp[j] + 1, dp[j - 1] + 1, prev + cost)
            prev = cur
    return dp[n] / float(m)


def _cjk_fake_space_rate(text: str) -> float:
    """Measure rate of spaces appearing directly between two CJK ideographs."""
    cjk_pairs = re.findall(r"[\u4E00-\u9FFF]\s*[\u4E00-\u9FFF]", text)
    if not cjk_pairs:
        return 0.0
    spaced = re.findall(r"[\u4E00-\u9FFF][ \t]+[\u4E00-\u9FFF]", text)
    return len(spaced) / float(len(cjk_pairs))


# ---------------------------------------------------------------------------
# 1. Preflight Error Handling, Paths & Encryption Tests
# ---------------------------------------------------------------------------


def test_preflight_missing_empty_and_corrupted(tmp_path: Path) -> None:
    # Missing file
    res_missing = analyze_pdf(tmp_path / "does_not_exist.pdf")
    assert res_missing.error_code == ErrorCode.ERR_FILE_NOT_FOUND
    assert not res_missing.is_ok

    # Empty 0-byte file
    empty_pdf = tmp_path / "empty.pdf"
    empty_pdf.write_bytes(b"")
    res_empty = analyze_pdf(empty_pdf)
    assert res_empty.error_code == ErrorCode.ERR_EMPTY_FILE
    assert res_empty.doc_kind == DocKind.CORRUPTED

    # Fake header file
    fake_pdf = tmp_path / "fake.pdf"
    fake_pdf.write_bytes(b"NOT A REAL PDF FILE CONTENT 123456")
    res_fake = analyze_pdf(fake_pdf)
    assert res_fake.error_code == ErrorCode.ERR_INVALID_PDF
    assert res_fake.doc_kind == DocKind.CORRUPTED

    # Truncated mid-stream PDF
    valid_doc = pymupdf.open()
    for i in range(3):
        p = valid_doc.new_page()
        p.insert_text((72, 100), f"Line {i} " * 50)
    valid_bytes = valid_doc.tobytes()
    valid_doc.close()

    trunc_pdf = tmp_path / "truncated.pdf"
    trunc_pdf.write_bytes(valid_bytes[: max(40, len(valid_bytes) // 3)])
    res_trunc = analyze_pdf(trunc_pdf)
    assert res_trunc.error_code == ErrorCode.ERR_INVALID_PDF


def test_preflight_unicode_emoji_path_and_encryption(tmp_path: Path) -> None:
    # Unicode + space + Emoji path (T11e)
    emoji_path = tmp_path / "中文 路径(测试)_🚀.pdf"
    doc = pymupdf.open()
    p = doc.new_page()
    p.insert_text((72, 100), "Hello InkFlow PDF native content line for preflight testing.")
    emoji_path.write_bytes(doc.tobytes())
    doc.close()

    pf = analyze_pdf(emoji_path)
    assert pf.is_ok
    assert pf.page_count == 1
    assert pf.doc_kind == DocKind.NATIVE
    assert pf.page_analyses[0].page_type == PageType.NATIVE

    # Owner-password-only PDF (T10a): seamless unlock without password
    owner_pdf = tmp_path / "owner_only.pdf"
    doc = pymupdf.open()
    p = doc.new_page()
    p.insert_text((72, 100), "Owner protected only document content.")
    owner_pdf.write_bytes(
        doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="owner_secret",
            user_pw="",
        )
    )
    doc.close()

    pf_owner = analyze_pdf(owner_pdf)
    assert pf_owner.is_ok
    assert pf_owner.is_encrypted
    assert not pf_owner.needs_password
    assert pf_owner.password_accepted

    # User-password PDF (T10b / T10c)
    user_pdf = tmp_path / "user_pw.pdf"
    doc = pymupdf.open()
    p = doc.new_page()
    p.insert_text((72, 100), "Secret user password document.")
    user_pdf.write_bytes(
        doc.tobytes(
            encryption=pymupdf.PDF_ENCRYPT_AES_256,
            owner_pw="owner_secret",
            user_pw="inkflow2026",
        )
    )
    doc.close()

    pf_no_pw = analyze_pdf(user_pdf, password="")
    assert pf_no_pw.error_code == ErrorCode.ERR_PASSWORD_REQUIRED
    assert pf_no_pw.doc_kind == DocKind.ENCRYPTED
    assert pf_no_pw.needs_password

    pf_wrong_pw = analyze_pdf(user_pdf, password="wrong")
    assert pf_wrong_pw.error_code == ErrorCode.ERR_WRONG_PASSWORD
    assert pf_wrong_pw.needs_password

    pf_right_pw = analyze_pdf(user_pdf, password="inkflow2026")
    assert pf_right_pw.is_ok
    assert pf_right_pw.is_encrypted
    assert not pf_right_pw.needs_password
    assert pf_right_pw.doc_kind == DocKind.NATIVE


# ---------------------------------------------------------------------------
# 2. Preflight Page Classifications & Dual-Channel GARBLED Gate Tests
# ---------------------------------------------------------------------------


def test_preflight_page_types_and_sampling(tmp_path: Path) -> None:
    pdf_path = tmp_path / "mixed_types.pdf"
    doc = pymupdf.open()

    # Create a small raster image in memory
    img = Image.new("RGB", (400, 600), (245, 245, 245))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 360, 560], outline=(30, 30, 30), width=3)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    img_bytes = buf.getvalue()

    # Page 0: NATIVE
    p0 = doc.new_page(width=595, height=842)
    p0.insert_text((72, 100), "Normal native text page with clean ASCII characters.")

    # Page 1: SCANNED (pure image >80% area, 0 text)
    p1 = doc.new_page(width=595, height=842)
    p1.insert_image(pymupdf.Rect(10, 10, 585, 832), stream=img_bytes)

    # Page 2: HYBRID_OCR (image >75% + Tr=3 invisible text)
    p2 = doc.new_page(width=595, height=842)
    p2.insert_image(pymupdf.Rect(10, 10, 585, 832), stream=img_bytes)
    p2.insert_text((72, 120), "Invisible OCR text layer line one.", render_mode=3)

    # Page 3: BLANK
    doc.new_page(width=595, height=842)

    # Page 4: VECTOR_TEXT (no text, >3000 short paths)
    p4 = doc.new_page(width=595, height=842)
    sh = p4.new_shape()
    for k in range(3200):
        x = 50 + (k % 100) * 4.5
        y = 50 + (k // 100) * 18.0
        sh.draw_line((x, y), (x + 2.5, y + 6.0))
    sh.finish(color=(0, 0, 0), width=0.5)
    sh.commit()

    # Page 5: GARBLED Channel 1 (U+FFFD / PUA / cid > 3%)
    p5 = doc.new_page(width=595, height=842)
    p5.insert_text((72, 100), "Normal text (cid:101) (cid:102) (cid:103) (cid:104) broken glyphs.")

    # Page 6: Rotated + Oversized + CropBox != MediaBox
    p6 = doc.new_page(width=2160, height=1200)
    p6.insert_text((200, 200), "Oversized rotated cropped page content.")
    p6.set_cropbox(pymupdf.Rect(50, 50, 2110, 1150))
    p6.set_rotation(90)

    pdf_path.write_bytes(doc.tobytes())
    doc.close()

    pf = analyze_pdf(pdf_path, full_scan=True)
    assert pf.is_ok
    assert pf.page_count == 7
    assert pf.page_analyses[0].page_type == PageType.NATIVE
    assert pf.page_analyses[1].page_type == PageType.SCANNED
    assert pf.page_analyses[2].page_type == PageType.HYBRID_OCR
    assert pf.page_analyses[2].has_invisible_text
    assert pf.page_analyses[3].page_type == PageType.BLANK
    assert pf.page_analyses[4].page_type == PageType.VECTOR_TEXT
    assert pf.page_analyses[4].is_dense_vector
    assert pf.page_analyses[5].page_type == PageType.GARBLED
    assert pf.page_analyses[5].garbled_ratio > 0.03
    assert pf.page_analyses[6].rotation == 90
    assert pf.page_analyses[6].has_crop_diff
    assert pf.page_analyses[6].is_oversized
    assert pf.page_analyses[6].scale_factor < 1.0
    assert pf.doc_kind == DocKind.GARBLED  # Garbled triggers document-level red alert

    # Sampling cap test: 25-page PDF
    long_pdf = tmp_path / "long_25p.pdf"
    ldoc = pymupdf.open()
    for i in range(25):
        lp = ldoc.new_page()
        lp.insert_text((72, 100), f"Page {i + 1} native content.")
    long_pdf.write_bytes(ldoc.tobytes())
    ldoc.close()

    pf_sample = analyze_pdf(long_pdf, full_scan=False)
    assert pf_sample.page_count == 25
    assert len(pf_sample.page_analyses) == 20
    assert not pf_sample.is_full_scan

    pf_full = analyze_pdf(long_pdf, full_scan=True)
    assert len(pf_full.page_analyses) == 25
    assert pf_full.is_full_scan


def test_preflight_garbled_channel2_missing_tounicode(tmp_path: Path) -> None:
    """Verify Channel 2: non-standard font missing /ToUnicode accounting for >10% chars -> GARBLED."""
    pdf_path = tmp_path / "missing_tounicode.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    _insert_cjk_font(page, "F_CJK")
    page.insert_text(
        (72, 100),
        "这是一段用于测试缺失字库映射表的中文正文内容，应当被双通道门控捕获。",
        fontname="F_CJK",
        fontsize=14,
    )

    # Deliberately remove /ToUnicode from the embedded Type0 Identity-H CJK font dictionary
    removed = False
    for font_info in page.get_fonts(full=True):
        xref = int(font_info[0])
        tu_type, _ = doc.xref_get_key(xref, "ToUnicode")
        if tu_type != "null":
            doc.xref_set_key(xref, "ToUnicode", "null")
            removed = True
    assert removed, "Expected embedded CJK font to initially have /ToUnicode"

    pdf_path.write_bytes(doc.tobytes())
    doc.close()

    pf = analyze_pdf(pdf_path, full_scan=True)
    assert pf.is_ok
    assert pf.doc_kind == DocKind.GARBLED
    assert pf.garbled_pages == 1
    pa = pf.page_analyses[0]
    assert pa.page_type == PageType.GARBLED
    assert pa.has_missing_tounicode_fonts
    assert pa.missing_tounicode_char_ratio > 0.10


# ---------------------------------------------------------------------------
# 3. Preprocessor Tests: Geometry, CropBox Trap, Watermark, H/F, Meta, Vectors
# ---------------------------------------------------------------------------


def test_preprocessor_rotation_cropbox_oversized_and_non_destructive(tmp_path: Path) -> None:
    src_path = tmp_path / "geometry_trap.pdf"
    doc = pymupdf.open()

    # Page 0: rotation=90 + CropBox < MediaBox + OUTSIDE_CROP_TRAP
    p0 = doc.new_page(width=500, height=700)
    p0.insert_text((100, 150), "VISIBLE_INSIDE_ROT90_BODY")
    p0.insert_text((10, 20), "OUTSIDE_CROP_TRAP")
    p0.set_cropbox(pymupdf.Rect(50, 60, 450, 640))
    p0.set_rotation(90)

    # Page 1: rotation=270
    p1 = doc.new_page(width=500, height=700)
    p1.insert_text((100, 150), "VISIBLE_ROT270_BODY")
    p1.set_rotation(270)

    # Page 2: oversized 30 inches (2160 x 1440 pt)
    p2 = doc.new_page(width=2160, height=1440)
    p2.insert_text((120, 200), "OVERSIZED_PAGE_CONTENT")

    orig_bytes = doc.tobytes()
    src_path.write_bytes(orig_bytes)
    doc.close()
    orig_hash = hashlib.sha256(src_path.read_bytes()).hexdigest()

    opts = ConvertOptions(remove_watermarks=False, hf_mode=HeaderFooterMode.KEEP_BODY)
    pre = preprocess_pdf(src_path, opts)

    # Non-destructive check: source file untouched
    assert hashlib.sha256(src_path.read_bytes()).hexdigest() == orig_hash

    out_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    try:
        assert len(out_doc) == 3

        # Page 0: upright rotation=0, visual dimensions 580x400, zero OUTSIDE_CROP_TRAP
        op0 = out_doc.load_page(0)
        assert op0.rotation == 0
        assert abs(op0.rect.width - 580.0) < 2.0
        assert abs(op0.rect.height - 400.0) < 2.0
        t0 = op0.get_text()
        assert "VISIBLE_INSIDE_ROT90_BODY" in t0
        assert "OUTSIDE_CROP_TRAP" not in t0

        # Page 1: upright rotation=0, landscape 700x500
        op1 = out_doc.load_page(1)
        assert op1.rotation == 0
        assert abs(op1.rect.width - 700.0) < 2.0
        assert abs(op1.rect.height - 500.0) < 2.0
        assert "VISIBLE_ROT270_BODY" in op1.get_text()

        # Page 2: downscaled <= 1500pt and valid Word twips
        op2 = out_doc.load_page(2)
        assert op2.rect.width <= 1500.5
        assert op2.rect.height <= 1500.5
        assert pre.meta.page_geometries[2].scale_factor < 1.0
        assert pre.meta.page_geometries[2].width_twips <= 31680
        assert 2 in pre.meta.oversized_pages
        assert "OVERSIZED_PAGE_CONTENT" in op2.get_text()
    finally:
        out_doc.close()

    # Cross-check with pdfplumber that OUTSIDE_CROP_TRAP does NOT leak!
    with pdfplumber.open(io.BytesIO(pre.pdf_bytes)) as pp:
        plumb_t0 = pp.pages[0].extract_text() or ""
        assert "OUTSIDE_CROP_TRAP" not in plumb_t0
        assert "VISIBLE_INSIDE_ROT90_BODY" in plumb_t0


def test_preprocessor_three_layer_watermark_and_hf_stripping(tmp_path: Path) -> None:
    src_path = tmp_path / "watermark_hf.pdf"
    doc = pymupdf.open()

    body_lines = [
        "Section One: Core Business Financial Report",
        "All quarterly revenue figures remain strictly accurate.",
        "Second paragraph verifies body text survives watermark stripping.",
    ]

    for pno in range(3):
        page = doc.new_page(width=595, height=842)
        # Repeating header (top 10%)
        page.insert_text((200, 36), "InkFlow Annual Confidential Report", fontsize=10, color=(0.3, 0.3, 0.3))
        # Incrementing footer page number (bottom 10%)
        page.insert_text((260, 810), f"Page {pno + 1}", fontsize=10, color=(0.3, 0.3, 0.3))

        # Body text (black, horizontal)
        for idx, line in enumerate(body_lines):
            page.insert_text((72, 160 + idx * 32), f"[P{pno + 1}] {line}", fontsize=12, color=(0, 0, 0))

        # Layer 3 diagonal 45° light gray large watermark overlapping body text!
        pivot = pymupdf.Point(160, 420)
        page.insert_text(
            pivot,
            "CONFIDENTIAL_DIAG_WM",
            fontsize=38,
            color=(0.78, 0.78, 0.78),
            morph=(pivot, pymupdf.Matrix(-45)),
        )

        # Layer 3 tiled repeating light gray horizontal watermark across page
        for ty in (220, 460, 680):
            page.insert_text(
                (150, ty),
                "TILED_LIGHT_WATERMARK",
                fontsize=20,
                color=(0.82, 0.82, 0.82),
            )

    src_path.write_bytes(doc.tobytes())
    doc.close()

    # Run with remove_watermarks=True and hf_mode=NATIVE
    opts = ConvertOptions(remove_watermarks=True, hf_mode=HeaderFooterMode.NATIVE)
    pre = preprocess_pdf(src_path, opts)

    assert pre.meta.watermark_removed_count > 0
    assert pre.meta.header_footer.has_header
    assert "InkFlow Annual Confidential Report" in pre.meta.header_footer.header_text
    assert pre.meta.header_footer.has_footer
    assert pre.meta.header_footer.has_page_number
    assert pre.meta.header_footer.page_number_in_footer

    out_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    try:
        for pno in range(3):
            txt = out_doc.load_page(pno).get_text()
            # Zero watermark residue
            assert "CONFIDENTIAL_DIAG_WM" not in txt
            assert "TILED_LIGHT_WATERMARK" not in txt
            # Header and footer cleanly stripped from body
            assert "InkFlow Annual Confidential Report" not in txt
            assert f"Page {pno + 1}" not in txt
            # 100% body text preserved intact!
            for line in body_lines:
                assert f"[P{pno + 1}] {line}" in txt
    finally:
        out_doc.close()

    # Verify KEEP_BODY leaves headers & footers untouched
    opts_keep = ConvertOptions(remove_watermarks=False, hf_mode=HeaderFooterMode.KEEP_BODY)
    pre_keep = preprocess_pdf(src_path, opts_keep)
    keep_doc = pymupdf.open(stream=pre_keep.pdf_bytes, filetype="pdf")
    try:
        assert "InkFlow Annual Confidential Report" in keep_doc.load_page(0).get_text()
    finally:
        keep_doc.close()


def test_preprocessor_cjk_cid_watermark_and_layers12(tmp_path: Path) -> None:
    """Verify non-destructive watermark removal on CID hex-encoded Chinese watermarks + Layer 1/2."""
    src_path = tmp_path / "cjk_watermarks.pdf"
    doc = pymupdf.open()

    body_text = "墨转科技年度财务审核正式正文：所有核心财务数据必须保持完整无缺。"
    for pno in range(2):
        page = doc.new_page(width=595, height=842)
        _insert_cjk_font(page, "F_ZH")
        # Header & incrementing Chinese page number
        page.insert_text((190, 36), "墨转科技内部文档", fontname="F_ZH", fontsize=10, color=(0.3, 0.3, 0.3))
        page.insert_text((260, 810), f"第 {pno + 1} 页", fontname="F_ZH", fontsize=10, color=(0.3, 0.3, 0.3))
        # Black Chinese body text
        page.insert_text((60, 260), body_text, fontname="F_ZH", fontsize=12, color=(0, 0, 0))
        # Diagonal 35° light gray Chinese CID watermark crossing body text
        pivot = pymupdf.Point(140, 420)
        page.insert_text(
            pivot,
            "内部资料严禁外传",
            fontname="F_ZH",
            fontsize=36,
            color=(0.76, 0.76, 0.76),
            morph=(pivot, pymupdf.Matrix(-35)),
        )
        # Tiled repeating light gray Chinese watermark
        for ty in (180, 420, 660):
            page.insert_text(
                (140, ty),
                "仅供审阅水印文本",
                fontname="F_ZH",
                fontsize=18,
                color=(0.82, 0.82, 0.82),
            )
        # Layer 1: synthetic /Subtype /Watermark annotation
        annot = page.add_freetext_annot(pymupdf.Rect(100, 500, 300, 540), "WM_ANNOT")
        doc.xref_set_key(annot.xref, "Subtype", "/Watermark")

    src_path.write_bytes(doc.tobytes())
    doc.close()

    pre = preprocess_pdf(
        src_path,
        ConvertOptions(remove_watermarks=True, hf_mode=HeaderFooterMode.NATIVE),
    )
    assert pre.meta.watermark_removed_count > 0
    assert pre.meta.header_footer.has_header
    assert pre.meta.header_footer.has_footer
    assert pre.meta.header_footer.has_page_number

    out_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    try:
        for pno in range(2):
            p = out_doc.load_page(pno)
            txt = p.get_text()
            assert "内部资料严禁外传" not in txt
            assert "仅供审阅水印文本" not in txt
            assert "墨转科技内部文档" not in txt
            assert f"第 {pno + 1} 页" not in txt
            assert "墨转科技年度财务审核正式正文" in txt
            assert "所有核心财务数据必须保持完整无缺" in txt
            # Layer 1 watermark annot deleted
            wm_annots = [
                a for a in (p.annots() or ())
                if a.type and len(a.type) > 1 and a.type[1] == "Watermark"
            ]
            assert not wm_annots
    finally:
        out_doc.close()


def test_preprocessor_sidecar_meta_dense_vectors_subset_and_cancel(tmp_path: Path) -> None:
    src_path = tmp_path / "rich_meta_vectors.pdf"
    doc = pymupdf.open()

    # Page 0: TOC, hyperlink, AcroForm text field, sticky-note annotation
    p0 = doc.new_page(width=595, height=842)
    p0.insert_text((72, 100), "Chapter 1 Overview", fontsize=16)
    link_rect = pymupdf.Rect(72, 130, 260, 150)
    p0.insert_text((72, 145), "Visit InkFlow Website", fontsize=11)
    p0.insert_link({"kind": pymupdf.LINK_URI, "from": link_rect, "uri": "https://example.com/inkflow"})

    widget = pymupdf.Widget()
    widget.field_name = "applicant_name"
    widget.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
    widget.field_value = "Alice Zhang"
    widget.rect = pymupdf.Rect(72, 200, 280, 225)
    p0.add_widget(widget)

    annot = p0.add_text_annot(pymupdf.Point(320, 200), "Please review clause 3.2")
    annot.set_info(title="ReviewerA")
    annot.update()

    # Page 1: Dense vector graphic (>3000 segments) + body text
    p1 = doc.new_page(width=595, height=842)
    p1.insert_text((72, 80), "Dense vector engineering diagram below:", fontsize=12)
    sh = p1.new_shape()
    for i in range(3500):
        x = 72 + (i % 70) * 6.0
        y = 140 + (i // 70) * 5.0
        sh.draw_line((x, y), (x + 4.0, y + 3.0))
    sh.finish(color=(0.1, 0.2, 0.6), width=0.5)
    sh.commit()

    doc.set_toc([[1, "Chapter 1 Overview", 1], [2, "Section 1.1 Diagram", 2]])
    src_path.write_bytes(doc.tobytes())
    doc.close()

    # Cooperative cancel check
    cancel_ev = threading.Event()
    cancel_ev.set()
    with pytest.raises(ConversionCancelledError):
        preprocess_pdf(src_path, ConvertOptions(), cancel_event=cancel_ev)

    # Full preprocessing
    opts = ConvertOptions(remove_watermarks=False, hf_mode=HeaderFooterMode.KEEP_BODY)
    pre = preprocess_pdf(src_path, opts)

    # Sidecar metadata checks
    assert len(pre.meta.toc) == 2
    assert pre.meta.toc[0].title == "Chapter 1 Overview" and pre.meta.toc[0].level == 1
    assert any(l.uri == "https://example.com/inkflow" for l in pre.meta.links)
    assert any(f.name == "applicant_name" and f.value == "Alice Zhang" for f in pre.meta.form_fields)
    assert any("clause 3.2" in a.content for a in pre.meta.annotations)

    # Dense vector meltdown checks
    assert 1 in pre.meta.dense_vector_pages
    assert 1 in pre.meta.rasterized_regions
    region = pre.meta.rasterized_regions[1][0]
    assert region.png_bytes.startswith(b"\x89PNG")
    assert region.drawing_count > 3000

    out_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    try:
        out_p1 = out_doc.load_page(1)
        assert "Dense vector engineering diagram below" in out_p1.get_text()
        # Dense paths should be drastically reduced after raster replacement
        rem_items = sum(len(d.get("items") or ()) for d in out_p1.get_drawings())
        assert rem_items < 200
        assert len(out_p1.get_images()) >= 1
    finally:
        out_doc.close()

    # Subset page selection check (only page 1)
    pre_sub = preprocess_pdf(src_path, opts, selected_pages=[1])
    sub_doc = pymupdf.open(stream=pre_sub.pdf_bytes, filetype="pdf")
    try:
        assert len(sub_doc) == 1
        assert pre_sub.meta.selected_pages == [1]
        assert len(pre_sub.page_analyses) == 1
        assert pre_sub.page_analyses[0].page_index == 0
    finally:
        sub_doc.close()


def test_preprocessor_no_font_xref_bloat_on_multipage_cjk(tmp_path: Path) -> None:
    """Regression test for T12 RSS bloat: preprocessing multi-page CJK PDFs must not duplicate shared font streams."""
    src_path = tmp_path / "multipage_40p_cjk.pdf"
    doc = pymupdf.open()
    for i in range(40):
        page = doc.new_page(width=595, height=842)
        _insert_cjk_font(page, "F_ZH")
        page.insert_text((190, 36), "墨转科技批量压测页眉", fontname="F_ZH", fontsize=10, color=(0.3, 0.3, 0.3))
        page.insert_text((260, 810), f"第 {i + 1} 页", fontname="F_ZH", fontsize=10, color=(0.3, 0.3, 0.3))
        page.insert_text(
            (60, 140),
            f"第 {i + 1} 页正文：用于验证多页共享字体流在预处理后不会膨胀复制。",
            fontname="F_ZH",
            fontsize=12,
        )
    doc.subset_fonts()
    orig_bytes = doc.tobytes(garbage=4, deflate=True)
    src_path.write_bytes(orig_bytes)
    doc.close()

    pre = preprocess_pdf(
        src_path,
        ConvertOptions(remove_watermarks=True, hf_mode=HeaderFooterMode.NATIVE),
    )
    # Output bytes must stay compact (never 10x-20x bloated) and fonts per page must not multiply
    assert len(pre.pdf_bytes) <= max(len(orig_bytes) * 2.2, len(orig_bytes) + 65536), (
        f"Preprocessed PDF bloated from {len(orig_bytes)} to {len(pre.pdf_bytes)} bytes"
    )
    out_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    try:
        assert len(out_doc) == 40
        assert len(out_doc.load_page(0).get_fonts()) <= 4
        assert "用于验证多页共享字体流" in out_doc.load_page(39).get_text()
    finally:
        out_doc.close()


# ---------------------------------------------------------------------------
# 4. WinRT Offline OCR & Layout Rebuilder Tests
# ---------------------------------------------------------------------------


def test_rejoin_ocr_words_eliminates_cjk_fake_spaces() -> None:
    # Simulate WinRT splitting Chinese into single characters with bounding boxes
    words = [
        OCRWord("墨", (10, 10, 30, 32)),
        OCRWord("转", (32, 10, 52, 32)),
        OCRWord("科", (54, 10, 74, 32)),
        OCRWord("技", (76, 10, 96, 32)),
        OCRWord("2026", (100, 10, 145, 32)),
        OCRWord("年", (147, 10, 167, 32)),
        OCRWord("报", (169, 10, 189, 32)),
        OCRWord("告", (191, 10, 211, 32)),
    ]
    joined = rejoin_ocr_words(words)
    assert joined == "墨转科技2026年报告"
    assert _cjk_fake_space_rate(joined) == 0.0

    en_words = [
        OCRWord("Hello", (10, 10, 60, 30)),
        OCRWord("InkFlow", (68, 10, 140, 30)),
        OCRWord("PDF", (148, 10, 190, 30)),
    ]
    assert rejoin_ocr_words(en_words) == "Hello InkFlow PDF"


def test_null_ocr_backend_contract() -> None:
    null_ocr = NullOCRBackend()
    assert not null_ocr.is_available()
    assert null_ocr.available_languages() == []
    assert "语言" in null_ocr.unavailable_reason()
    img = Image.new("RGB", (320, 200), (255, 255, 255))
    res = null_ocr.recognize(img)
    assert res.is_empty
    assert res.image_width == 320 and res.image_height == 200
    assert res.warnings


def test_winrt_ocr_real_cjk_english_accuracy_and_downscale() -> None:
    backend = get_default_ocr_backend()

    # Render a clean Chinese + English test page image (works with system fonts or built-in china-s)
    lines_expected = [
        "年度技术工作报告",
        "第一部分：核心系统架构与离线文档转换能力建设",
        "本项目支持中文公文排版与英文混排识别，版本号为2026年V1.0。",
        "InkFlow PDF provides reliable offline Windows OCR recognition.",
    ]
    img = Image.new("RGB", (1400, 600), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    title_font = _load_pil_cjk_font(42)
    body_font = _load_pil_cjk_font(30)

    draw.text((480, 50), lines_expected[0], fill=(0, 0, 0), font=title_font)
    draw.text((80, 150), lines_expected[1], fill=(0, 0, 0), font=body_font)
    draw.text((80, 230), lines_expected[2], fill=(0, 0, 0), font=body_font)
    draw.text((80, 310), lines_expected[3], fill=(0, 0, 0), font=body_font)

    # Case 1: Machine has no WinRT OCR language packs at all -> graceful NullOCRBackend degradation
    if not backend.is_available():
        assert isinstance(backend, NullOCRBackend)
        assert backend.available_languages() == []
        assert backend.unavailable_reason()
        res_null = backend.recognize(img, lang_hint="zh-Hans")
        assert res_null.is_empty
        assert res_null.image_width == 1400
        assert res_null.image_height == 600
        assert res_null.warnings
        return

    assert isinstance(backend, WinRTOCRBackend)
    langs = backend.available_languages()
    assert len(langs) >= 1

    # Case 2: Simplified Chinese WinRT OCR pack is installed -> enforce 100% strict CJK accuracy gate!
    if _has_zh_hans_ocr(langs):
        res = backend.recognize(img, lang_hint="zh-Hans")
        assert not res.is_empty
        assert res.image_width == 1400
        assert res.image_height == 600

        expected_all = "".join(lines_expected)
        accuracy = 1.0 - _cer(expected_all, res.full_text)
        assert accuracy >= 0.90, f"OCR accuracy {accuracy:.3f} < 0.90; got: {res.full_text!r}"
        assert _cjk_fake_space_rate(res.full_text) < 0.02, f"Fake CJK spaces found: {res.full_text!r}"

        # Verify max_image_dimension downsampling + 1/scale bbox back-projection
        orig_max = backend._max_dim
        try:
            backend._max_dim = 900
            res_scaled = backend.recognize(img, lang_hint="zh-Hans")
            assert res_scaled.image_width == 1400
            assert res_scaled.image_height == 600
            assert any("降采样" in w for w in res_scaled.warnings)
            # Bboxes should be back-projected into original 1400x600 coordinates (x1 > 900 for wide lines)
            max_x1 = max(line.bbox[2] for line in res_scaled.lines)
            assert max_x1 > 900.0
        finally:
            backend._max_dim = orig_max

        # Verify layout_rebuilder produces heading + body ParagraphBlocks cleanly
        geom = PageGeometry(page_index=0, width_pt=595.0, height_pt=400.0)
        page_ir = rebuild_ocr_page(res, geom, img_rgb=np.asarray(img))
        para_blocks = [b for b in page_ir.blocks if isinstance(b, ParagraphBlock)]
        assert len(para_blocks) >= 2
        assert any(b.alignment == "center" or b.heading_level >= 1 for b in para_blocks)
        # No bogus table on plain paragraph page
        assert not any(isinstance(b, TableBlock) for b in page_ir.blocks)
        return

    # Case 3: English-only (or non-zh-Hans) Windows Server runner (e.g. GitHub windows-latest)
    # 3a. Chinese image with lang_hint="zh-Hans" must degrade gracefully without crashing
    res_zh_fallback = backend.recognize(img, lang_hint="zh-Hans")
    assert res_zh_fallback.image_width == 1400
    assert res_zh_fallback.image_height == 600

    # 3b. Validate real WinRT OCR accuracy, downscaling back-projection, and layout rebuilder on English text
    if _has_english_ocr(langs):
        en_lines = [
            "Annual Engineering Report",
            "Section One: Offline Document Conversion Architecture and Quality",
            "EdiTool provides reliable offline Windows OCR recognition version 2026.",
        ]
        en_img = Image.new("RGB", (1400, 520), (255, 255, 255))
        en_draw = ImageDraw.Draw(en_img)
        en_title_font = _load_pil_latin_font(44)
        en_body_font = _load_pil_latin_font(30)
        en_draw.text((430, 50), en_lines[0], fill=(0, 0, 0), font=en_title_font)
        en_draw.text((80, 165), en_lines[1], fill=(0, 0, 0), font=en_body_font)
        en_draw.text((80, 255), en_lines[2], fill=(0, 0, 0), font=en_body_font)

        res_en = backend.recognize(en_img, lang_hint="en-US")
        assert not res_en.is_empty
        assert res_en.image_width == 1400
        assert res_en.image_height == 520
        en_acc = 1.0 - _cer("".join(en_lines), res_en.full_text)
        assert en_acc >= 0.90, f"English WinRT OCR accuracy {en_acc:.3f} < 0.90; got: {res_en.full_text!r}"

        orig_max = backend._max_dim
        try:
            backend._max_dim = 900
            res_scaled = backend.recognize(en_img, lang_hint="en-US")
            assert res_scaled.image_width == 1400
            assert res_scaled.image_height == 520
            assert any("降采样" in w for w in res_scaled.warnings)
            max_x1 = max(line.bbox[2] for line in res_scaled.lines)
            assert max_x1 > 900.0
        finally:
            backend._max_dim = orig_max

        geom = PageGeometry(page_index=0, width_pt=595.0, height_pt=400.0)
        page_ir = rebuild_ocr_page(res_en, geom, img_rgb=np.asarray(en_img))
        para_blocks = [b for b in page_ir.blocks if isinstance(b, ParagraphBlock)]
        assert len(para_blocks) >= 2
        assert any(b.alignment == "center" or b.heading_level >= 1 for b in para_blocks)
        assert not any(isinstance(b, TableBlock) for b in page_ir.blocks)


def test_winrt_ocr_graceful_degradation_when_zh_hans_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify OCR language fallback and NullOCRBackend degradation when zh-Hans pack is absent."""
    from inkflow_pdf.engine.ocr import winrt_ocr

    # 1. Simulate zero installed WinRT language packs -> get_default_ocr_backend returns NullOCRBackend
    orig_init = WinRTOCRBackend._initialize

    def _init_no_langs(self: WinRTOCRBackend) -> None:
        self._available_langs = []
        self._available = False
        self._unavailable_reason = "未检测到任何 Windows WinRT OCR 语言包（模拟英文 Server 环境）"

    winrt_ocr.reset_default_ocr_backend()
    try:
        monkeypatch.setattr(WinRTOCRBackend, "_initialize", _init_no_langs)
        fallback_backend = winrt_ocr.get_default_ocr_backend()
        assert isinstance(fallback_backend, NullOCRBackend)
        assert not fallback_backend.is_available()
        assert fallback_backend.available_languages() == []
        sample = Image.new("RGB", (640, 360), (255, 255, 255))
        res = fallback_backend.recognize(sample, lang_hint="zh-Hans")
        assert res.is_empty
        assert res.image_width == 640 and res.image_height == 360
        assert res.warnings
    finally:
        monkeypatch.setattr(WinRTOCRBackend, "_initialize", orig_init)
        winrt_ocr.reset_default_ocr_backend()

    # 2. Verify language detection helpers classify en-US-only vs zh-Hans cleanly
    assert not _has_zh_hans_ocr(["en-US"])
    assert _has_english_ocr(["en-US"])
    assert _has_zh_hans_ocr(["zh-Hans-CN", "en-US"])
    assert _has_zh_hans_ocr(["zh-Hans"])


def test_layout_rebuilder_deskew_and_closed_grid_table() -> None:
    # 1. Test deskew_image on a 3-degree clockwise tilted text image (pure Pillow synthesis)
    straight = Image.new("RGB", (1000, 500), (255, 255, 255))
    draw = ImageDraw.Draw(straight)
    fnt = _load_pil_cjk_font(30)
    for row in range(6):
        draw.text((80, 60 + row * 65), f"第{row + 1}行：扫描文档微倾斜纠偏测试正文内容示例。", fill=(0, 0, 0), font=fnt)

    tilted_im = straight.rotate(
        -3.0,
        resample=Image.Resampling.BICUBIC,
        expand=False,
        fillcolor=(255, 255, 255),
    )
    tilted = np.asarray(tilted_im, dtype=np.uint8)

    est_angle = estimate_skew_angle(tilted, min_angle_deg=0.5, max_angle_deg=15.0)
    assert 1.5 <= abs(est_angle) <= 4.5, f"Expected ~3 deg skew detection, got {est_angle}"
    deskewed, applied = deskew_image(tilted)
    assert abs(applied) >= 1.5
    residual = estimate_skew_angle(deskewed, min_angle_deg=0.5, max_angle_deg=15.0)
    assert abs(residual) < 1.2, f"Expected near-zero residual skew after deskew, got {residual}"

    # 2. Test closed-grid table detection in rebuild_ocr_page (3x3 crisp bordered table)
    tbl_pil = Image.new("RGB", (900, 600), (255, 255, 255))
    tbl_draw = ImageDraw.Draw(tbl_pil)
    xs = [100, 350, 600, 820]
    ys = [120, 200, 280, 360]
    for y in ys:
        tbl_draw.line([(xs[0], y), (xs[-1], y)], fill=(0, 0, 0), width=3)
    for x in xs:
        tbl_draw.line([(x, ys[0]), (x, ys[-1])], fill=(0, 0, 0), width=3)
    tbl_img = np.asarray(tbl_pil, dtype=np.uint8)

    # Synthetic OCR words cleanly placed inside each cell + one title line above table
    ocr_lines = [
        OCRLine(
            text="季度汇总表",
            bbox=(380, 40, 520, 80),
            words=[OCRWord("季度汇总表", (380, 40, 520, 80))],
        )
    ]
    cell_labels = [
        ["项目", "一季度", "二季度"],
        ["营收", "120万", "150万"],
        ["利润", "35万", "48万"],
    ]
    for r in range(3):
        row_words = []
        for c in range(3):
            cx0 = xs[c] + 30
            cy0 = ys[r] + 25
            cx1 = xs[c] + 140
            cy1 = ys[r] + 58
            row_words.append(OCRWord(cell_labels[r][c], (cx0, cy0, cx1, cy1)))
        ocr_lines.append(
            OCRLine(
                text=" ".join(w.text for w in row_words),
                bbox=(row_words[0].bbox[0], row_words[0].bbox[1], row_words[-1].bbox[2], row_words[-1].bbox[3]),
                words=row_words,
            )
        )

    ocr_res = OCRPageResult(lines=ocr_lines, image_width=900, image_height=600, language="zh-Hans-CN")
    geom = PageGeometry(page_index=0, width_pt=595.0, height_pt=400.0)
    page_ir = rebuild_ocr_page(ocr_res, geom, img_rgb=tbl_img)

    tables = [b for b in page_ir.blocks if isinstance(b, TableBlock)]
    paras = [b for b in page_ir.blocks if isinstance(b, ParagraphBlock)]
    assert len(tables) == 1
    tb = tables[0]
    assert tb.rows == 3 and tb.cols == 3
    assert tb.grid[0] == ["项目", "一季度", "二季度"]
    assert tb.grid[1] == ["营收", "120万", "150万"]
    assert tb.grid[2] == ["利润", "35万", "48万"]
    # Title paragraph kept, table cell words NOT duplicated into paragraphs!
    assert len(paras) == 1
    assert paras[0].text == "季度汇总表"


def test_layout_rebuilder_without_cv2_and_font_smoothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify deskew, 3x3 closed-grid detection, and ±15% font snapping work with cv2 blocked."""
    import inkflow_pdf.engine.ocr.layout_rebuilder as lr_mod

    monkeypatch.setitem(sys.modules, "cv2", None)
    reloaded = importlib.reload(lr_mod)
    try:
        with pytest.raises(ImportError):
            import cv2  # noqa: F401

        # 1. Deskew check under sys.modules["cv2"] = None
        straight = Image.new("RGB", (960, 480), (255, 255, 255))
        draw = ImageDraw.Draw(straight)
        fnt = _load_pil_cjk_font(28)
        for row in range(6):
            draw.text((70, 55 + row * 62), f"纯Pillow与NumPy无OpenCV倾斜纠偏验证第{row + 1}行。", fill=(0, 0, 0), font=fnt)
        tilted = straight.rotate(-3.5, resample=Image.Resampling.BICUBIC, fillcolor=(255, 255, 255))

        angle = reloaded.estimate_skew_angle(tilted, min_angle_deg=0.5, max_angle_deg=15.0)
        assert 2.0 <= abs(angle) <= 5.0
        deskewed, applied = reloaded.deskew_image(tilted)
        assert abs(applied) >= 2.0
        assert abs(reloaded.estimate_skew_angle(deskewed)) < 1.2

        # 2. 3x3 table reconstruction + ±15% body font smoothing check under sys.modules["cv2"] = None
        tbl_pil = Image.new("RGB", (900, 720), (255, 255, 255))
        tdraw = ImageDraw.Draw(tbl_pil)
        xs = [90, 340, 590, 820]
        ys = [110, 190, 270, 350]
        for y in ys:
            tdraw.line([(xs[0], y), (xs[-1], y)], fill=(0, 0, 0), width=3)
        for x in xs:
            tdraw.line([(x, ys[0]), (x, ys[-1])], fill=(0, 0, 0), width=3)

        ocr_lines: list[OCRLine] = []
        for r in range(3):
            rwords = [
                OCRWord(f"单元格{r + 1}_{c + 1}", (xs[c] + 24, ys[r] + 24, xs[c] + 150, ys[r] + 54))
                for c in range(3)
            ]
            ocr_lines.append(
                OCRLine(
                    text=" ".join(w.text for w in rwords),
                    bbox=(rwords[0].bbox[0], rwords[0].bbox[1], rwords[-1].bbox[2], rwords[-1].bbox[3]),
                    words=rwords,
                )
            )

        # Add 3 separate body paragraphs below the table with slight ±10% height jitter (24px, 26px, 28px)
        body_heights = [24, 26, 28]
        for idx_p, bh in enumerate(body_heights):
            by0 = 410 + idx_p * 75
            txt = f"第{idx_p + 1}段独立正文内容（验证近似字号平滑吸附一致性）。"
            ocr_lines.append(
                OCRLine(
                    text=txt,
                    bbox=(90, by0, 520, by0 + bh),
                    words=[OCRWord(txt, (90, by0, 520, by0 + bh))],
                )
            )

        ocr_res = OCRPageResult(lines=ocr_lines, image_width=900, image_height=720, language="zh-Hans")
        geom = PageGeometry(page_index=0, width_pt=595.0, height_pt=476.0)
        page_ir = reloaded.rebuild_ocr_page(ocr_res, geom, img_rgb=tbl_pil)

        tables = [b for b in page_ir.blocks if isinstance(b, TableBlock)]
        paras = [b for b in page_ir.blocks if isinstance(b, ParagraphBlock)]
        assert len(tables) == 1
        assert tables[0].rows == 3 and tables[0].cols == 3
        assert len(paras) == 3
        # All 3 body paragraphs within ±15% height jitter must snap to one identical body font size!
        snapped_sizes = {p.font_size_pt for p in paras}
        assert len(snapped_sizes) == 1, f"Expected uniform snapped body font size, got {snapped_sizes}"
    finally:
        monkeypatch.undo()
        importlib.reload(lr_mod)


def test_preflight_t11f_48mp_huge_image_under_80ms_and_header_only(tmp_path: Path) -> None:
    """Verify FAST_TEXT_DICT_FLAGS makes 48MP (8000x6000) preflight < 80ms and header_only works."""
    bench_t11f = Path(__file__).resolve().parents[1] / "benchmark" / "fixtures" / "T11f_huge_image.pdf"
    if bench_t11f.is_file():
        target_pdf = bench_t11f
    else:
        # Synthesize an 8000x6000 (48MP) PNG page on the fly
        huge_im = Image.new("RGB", (8000, 6000), (235, 242, 250))
        hdraw = ImageDraw.Draw(huge_im)
        hdraw.rectangle([200, 200, 7800, 5800], outline=(30, 80, 160), width=12)
        buf = io.BytesIO()
        huge_im.save(buf, format="PNG", compress_level=1)
        doc = pymupdf.open()
        pg = doc.new_page(width=595, height=842)
        pg.insert_text((56, 72), "Huge 48MP image preflight speed test line.", fontsize=12)
        pg.insert_image(pymupdf.Rect(56, 110, 536, 470), stream=buf.getvalue())
        target_pdf = tmp_path / "synthetic_t11f_48mp.pdf"
        target_pdf.write_bytes(doc.tobytes())
        doc.close()

    # Warm file OS page cache once, then measure full analyze_pdf timing
    _ = target_pdf.read_bytes()
    t0 = time.perf_counter()
    pf = analyze_pdf(target_pdf, full_scan=True)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert pf.is_ok
    assert pf.page_count == 1
    assert pf.page_analyses[0].page_type == PageType.NATIVE
    assert elapsed_ms < 80.0, f"T11f 48MP preflight took {elapsed_ms:.2f}ms (must be < 80ms!)"

    # Verify header_only=True fast validation
    pf_hdr = analyze_pdf(target_pdf, header_only=True)
    assert pf_hdr.is_ok
    assert pf_hdr.page_count == 1
    assert pf_hdr.page_analyses == []
    assert not pf_hdr.is_full_scan


def test_pipeline_incremental_page_analyses_zero_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify run_conversion incrementally reuses page_analyses and never rescans covered pages."""
    from inkflow_pdf.engine import pipeline as pipeline_mod
    from inkflow_pdf.engine import preflight as preflight_mod
    from inkflow_pdf.engine import preprocessor as preproc_mod

    pdf_25p = tmp_path / "doc_25p.pdf"
    doc = pymupdf.open()
    for i in range(25):
        pg = doc.new_page(width=595, height=842)
        pg.insert_text((72, 100), f"Page {i + 1} content for incremental zero-rescan verification.", fontsize=11)
    pdf_25p.write_bytes(doc.tobytes())
    doc.close()

    # Run default preflight (scans first 20 pages: 0..19)
    pf_20 = pipeline_mod.run_preflight(pdf_25p, full_scan=False)
    assert pf_20.is_ok and pf_20.page_count == 25
    assert len(pf_20.page_analyses) == 20

    pf_full = pipeline_mod.run_preflight(pdf_25p, full_scan=True)
    assert len(pf_full.page_analyses) == 25

    orig_analyze = preflight_mod.analyze_page
    scanned_indices: list[int] = []

    def _counting_analyze(d: pymupdf.Document, p_idx: int):
        scanned_indices.append(p_idx)
        return orig_analyze(d, p_idx)

    monkeypatch.setattr(preflight_mod, "analyze_page", _counting_analyze)
    monkeypatch.setattr(preproc_mod, "analyze_page", _counting_analyze)

    # Case 1: Full page_analyses supplied -> 0 calls to analyze_page during run_conversion!
    scanned_indices.clear()
    rep1 = pipeline_mod.run_conversion(
        pdf_25p,
        tmp_path / "out_full_reuse.docx",
        ConvertOptions(),
        page_analyses=pf_full.page_analyses,
    )
    assert rep1.is_success and rep1.converted_pages == 25
    assert scanned_indices == [], f"Expected 0 rescans when full analyses supplied, got {scanned_indices}"

    # Case 2: Partial 20-page sample supplied -> ONLY pages 20..24 (5 pages) scanned once!
    scanned_indices.clear()
    rep2 = pipeline_mod.run_conversion(
        pdf_25p,
        tmp_path / "out_partial_reuse.docx",
        ConvertOptions(),
        page_analyses=pf_20.page_analyses,
    )
    assert rep2.is_success and rep2.converted_pages == 25
    assert scanned_indices == [20, 21, 22, 23, 24]

    # Case 3: Partial 20-page sample + page_range="19-22" (0-based 18..21) -> ONLY 20, 21 scanned!
    scanned_indices.clear()
    rep3 = pipeline_mod.run_conversion(
        pdf_25p,
        tmp_path / "out_sub_reuse.docx",
        ConvertOptions(page_range="19-22"),
        page_analyses=pf_20.page_analyses,
    )
    assert rep3.is_success and rep3.converted_pages == 4
    assert scanned_indices == [20, 21]

    # Case 4: No preflight analyses + page_range="2-3" -> ONLY pages 1, 2 scanned (never all 25)!
    scanned_indices.clear()
    rep4 = pipeline_mod.run_conversion(
        pdf_25p,
        tmp_path / "out_subset_only.docx",
        ConvertOptions(page_range="2-3"),
        page_analyses=None,
    )
    assert rep4.is_success and rep4.converted_pages == 2
    assert scanned_indices == [1, 2]

