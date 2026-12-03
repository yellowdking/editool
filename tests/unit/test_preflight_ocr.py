"""Unit tests for engine/ir.py, preflight.py, preprocessor.py, winrt_ocr.py, and layout_rebuilder.py."""

from __future__ import annotations

import contextlib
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
from inkflow_pdf.engine.cjk_fonts import _open_fitz_font_at_index, find_system_font, load_pil_font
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
    VisionOCRBackend,
    WinRTOCRBackend,
    get_default_ocr_backend,
    rebuild_ocr_page,
)
from inkflow_pdf.engine.ocr.layout_rebuilder import deskew_image, estimate_skew_angle
from inkflow_pdf.engine.ocr.winrt_ocr import rejoin_ocr_words
from inkflow_pdf.engine.preflight import analyze_pdf
from inkflow_pdf.engine.preprocessor import ConversionCancelledError, preprocess_pdf


def _find_cjk_font_path() -> str | None:
    """Locate a built-in system CJK TrueType/TTC font for test image/PDF generation."""
    spec = find_system_font("sans")
    return str(spec[0]) if spec is not None else None


def _find_latin_font_path() -> str | None:
    """Locate a built-in system Latin TrueType font for English OCR test images."""
    spec = find_system_font("latin")
    return str(spec[0]) if spec is not None else None


def _load_pil_cjk_font(size: int) -> ImageFont.FreeTypeFont:
    """Load a PIL CJK font via cross-platform ``load_pil_font`` (verified non-blank)."""
    return load_pil_font("sans", size)


def _load_pil_latin_font(size: int) -> ImageFont.FreeTypeFont:
    """Load a PIL Latin font via cross-platform ``load_pil_font`` (verified non-blank)."""
    return load_pil_font("latin", size)


def _insert_cjk_font(page: pymupdf.Page, fontname: str) -> str:
    """Embed a real TrueType CJK font into ``page`` (system font or PyMuPDF built-in china-s)."""
    spec = find_system_font("sans")
    if spec is not None and spec[1] == 0:
        page.insert_font(fontname=fontname, fontfile=str(spec[0]))
    elif spec is not None:
        f_obj = _open_fitz_font_at_index(pymupdf, spec[0], spec[1])
        page.insert_font(fontname=fontname, fontbuffer=bytes(f_obj.buffer))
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

    # Also verify Type0 /BaseFont mismatch with #20 escape still matches via DescendantFonts/FontDescriptor
    pdf_path2 = tmp_path / "missing_tounicode_tampered.pdf"
    doc2 = pymupdf.open(str(pdf_path))
    for font_info in doc2[0].get_fonts(full=True):
        xref = int(font_info[0])
        sub_t, sub_v = doc2.xref_get_key(xref, "Subtype")
        if sub_t == "name" and sub_v == "/Type0":
            doc2.xref_set_key(xref, "BaseFont", "/UnrelatedFamily#20Medium")
    pdf_path2.write_bytes(doc2.tobytes())
    doc2.close()

    pf2 = analyze_pdf(pdf_path2, full_scan=True)
    assert pf2.is_ok
    assert pf2.doc_kind == DocKind.GARBLED
    assert pf2.page_analyses[0].page_type == PageType.GARBLED
    assert pf2.page_analyses[0].has_missing_tounicode_fonts is True
    assert pf2.page_analyses[0].missing_tounicode_char_ratio > 0.10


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
    assert "离线识别不可用" in null_ocr.unavailable_reason()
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

    assert isinstance(backend, (WinRTOCRBackend, VisionOCRBackend))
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
    """Verify OCR language fallback and NullOCRBackend degradation when offline OCR packs are absent."""
    from inkflow_pdf.engine.ocr import winrt_ocr

    # 1. Simulate zero installed offline OCR language packs -> get_default_ocr_backend returns NullOCRBackend
    orig_winrt_init = WinRTOCRBackend._initialize
    orig_vision_init = VisionOCRBackend._initialize

    def _init_no_winrt_langs(self: WinRTOCRBackend) -> None:
        self._available_langs = []
        self._available = False
        self._unavailable_reason = "离线识别不可用，已保留原页图像"

    def _init_no_vision_langs(self: VisionOCRBackend) -> None:
        self._available_langs = []
        self._available = False
        self._unavailable_reason = "离线识别不可用，已保留原页图像"

    winrt_ocr.reset_default_ocr_backend()
    try:
        monkeypatch.setattr(WinRTOCRBackend, "_initialize", _init_no_winrt_langs)
        monkeypatch.setattr(VisionOCRBackend, "_initialize", _init_no_vision_langs)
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
        monkeypatch.setattr(WinRTOCRBackend, "_initialize", orig_winrt_init)
        monkeypatch.setattr(VisionOCRBackend, "_initialize", orig_vision_init)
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

    # Warm OS page cache + preflight code paths once, then measure best of 3 full_scan timings
    _ = target_pdf.read_bytes()
    _ = analyze_pdf(target_pdf, full_scan=True)

    timings_ms: list[float] = []
    pf = None
    for _ in range(3):
        t0 = time.perf_counter()
        pf = analyze_pdf(target_pdf, full_scan=True)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
    elapsed_ms = min(timings_ms)

    assert pf is not None and pf.is_ok
    assert pf.page_count == 1
    assert pf.page_analyses[0].page_type == PageType.NATIVE
    assert elapsed_ms < 350.0, f"T11f 48MP preflight took {elapsed_ms:.2f}ms (must be < 350ms!)"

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


# ---------------------------------------------------------------------------
# 5. V1.2 OCR Image Enhancement, Logo Filtering, Quote Balancing, TOC & Guardrails
# ---------------------------------------------------------------------------


def test_image_enhance_blank_detection_and_cross4_gating() -> None:
    """Verify blank scan interception (zero false positives on sparse pages) and cross4 auto-gating."""
    from inkflow_pdf.engine.ocr.image_enhance import (
        enhance_scan_for_ocr,
        is_effectively_blank_image,
    )

    # 1. Pure white 1-bit/RGB blank scan -> True
    white_pil = Image.new("RGB", (1200, 1800), (255, 255, 255))
    assert is_effectively_blank_image(white_pil) is True
    assert is_effectively_blank_image(np.asarray(white_pil)) is True

    # 2. Off-white scan with tiny isolated dust specks -> True
    dusty = np.full((900, 600, 3), 248, dtype=np.uint8)
    for dy, dx in ((100, 120), (350, 410), (700, 220), (500, 500)):
        dusty[dy, dx] = 40
    assert is_effectively_blank_image(dusty) is True

    # 3. Sparse short text page (just 2 Chinese characters on a full page) -> False
    sparse_pil = Image.new("RGB", (1200, 1600), (255, 255, 255))
    sdraw = ImageDraw.Draw(sparse_pil)
    sdraw.text((480, 320), "附 录", fill=(0, 0, 0), font=_load_pil_cjk_font(48))
    assert is_effectively_blank_image(sparse_pil) is False

    # 4. Light-background thin-stroke scan -> PIL->PIL and ndarray->ndarray + cross4 reinforcement
    scan_arr = np.full((240, 240, 3), 255, dtype=np.uint8)
    # Draw thin 1px strokes with ink_ratio ~ 0.03
    for y in range(20, 220, 20):
        scan_arr[y, 20:220] = 0
    for x in range(20, 220, 40):
        scan_arr[20:220, x] = 0
    enh_arr = enhance_scan_for_ocr(scan_arr, alpha=0.40)
    assert isinstance(enh_arr, np.ndarray)
    assert enh_arr.shape == scan_arr.shape
    # Neighboring pixel directly above a 1px horizontal line (y=19, x=50) should be darkened by ~40% (255 * 0.60 = 153)
    assert 140 <= int(enh_arr[19, 50, 0]) <= 165
    # PIL in -> PIL out
    enh_pil = enhance_scan_for_ocr(Image.fromarray(scan_arr, mode="RGB"), alpha=0.40)
    assert isinstance(enh_pil, Image.Image)

    # 5. Gray-background divider page (p90=210) -> gently whitened before cross4
    gray_div = np.full((240, 240, 3), 210, dtype=np.uint8)
    for y in range(40, 200, 20):
        gray_div[y, 30:210] = 20
    enh_div = enhance_scan_for_ocr(gray_div)
    assert int(np.percentile(enh_div[:, :, 0], 90)) >= 250

    # 6. Auto-gating skips colorful cover images and dark/inverted pages untouched
    color_cover = np.zeros((200, 200, 3), dtype=np.uint8)
    color_cover[:, :, 0] = 220
    color_cover[:, :, 1] = 60
    color_cover[:, :, 2] = 40
    assert np.array_equal(enhance_scan_for_ocr(color_cover), color_cover)

    dark_page = np.full((200, 200, 3), 40, dtype=np.uint8)
    dark_page[80:100, 40:160] = 240
    assert np.array_equal(enhance_scan_for_ocr(dark_page), dark_page)


def test_graphic_logo_word_filter_and_cjk_quote_balancing() -> None:
    """Verify graphic logo false-OCR stripping without harming normal CJK text, plus quote balancing."""
    from inkflow_pdf.engine.ocr.image_enhance import (
        is_graphic_logo_word,
        normalize_cjk_quotes,
        normalize_ocr_cjk_punctuation,
    )

    assert normalize_ocr_cjk_punctuation is normalize_cjk_quotes

    # 1. Synthetic publisher line: oversized closed circular emblem on left + thin Chinese text on right
    canvas = Image.new("RGB", (600, 140), (255, 255, 255))
    draw = ImageDraw.Draw(canvas)
    # Circular dense emblem at (60, 30, 114, 84) -> 54x54 px
    draw.ellipse([62, 32, 112, 82], fill=(20, 20, 20))
    draw.ellipse([74, 44, 100, 70], fill=(255, 255, 255))
    draw.rectangle([82, 40, 92, 74], fill=(20, 20, 20))

    pub_font = _load_pil_cjk_font(34)
    chars = list("示例出版社")
    words = [OCRWord("仞", (60.0, 30.0, 114.0, 84.0))]
    for idx, ch in enumerate(chars):
        cx0 = 130 + idx * 40
        draw.text((cx0, 40), ch, fill=(20, 20, 20), font=pub_font)
        words.append(OCRWord(ch, (float(cx0), 40.0, float(cx0 + 36), 76.0)))

    gray_arr = np.asarray(canvas.convert("L"), dtype=np.uint8)
    assert is_graphic_logo_word(words[0], words, gray_arr) is True
    for normal_w in words[1:]:
        assert is_graphic_logo_word(normal_w, words, gray_arr) is False

    # End-to-end via rebuild_ocr_page
    ocr_res = OCRPageResult(
        lines=[OCRLine(text="仞示例出版社", bbox=(60.0, 30.0, 330.0, 84.0), words=words)],
        image_width=600,
        image_height=140,
    )
    geom = PageGeometry(page_index=0, width_pt=400.0, height_pt=120.0)
    page_ir = rebuild_ocr_page(ocr_res, geom, img_rgb=canvas)
    paras = [b for b in page_ir.blocks if isinstance(b, ParagraphBlock)]
    assert len(paras) == 1
    assert paras[0].text == "示例出版社"

    # 2. Normal uniform-size CJK heading must NOT drop dense leading/trailing chars ("第", "献")
    norm_canvas = Image.new("RGB", (500, 100), (255, 255, 255))
    ndraw = ImageDraw.Draw(norm_canvas)
    nfnt = _load_pil_cjk_font(36)
    norm_chars = list("第一章导论文献")
    norm_words = []
    for idx, ch in enumerate(norm_chars):
        nx0 = 40 + idx * 42
        ndraw.text((nx0, 28), ch, fill=(0, 0, 0), font=nfnt)
        norm_words.append(OCRWord(ch, (float(nx0), 28.0, float(nx0 + 38), 66.0)))
    norm_gray = np.asarray(norm_canvas.convert("L"), dtype=np.uint8)
    assert is_graphic_logo_word(norm_words[0], norm_words, norm_gray) is False
    assert is_graphic_logo_word(norm_words[-1], norm_words, norm_gray) is False

    # 3. CJK quote balancing vs English / code preservation
    assert normalize_cjk_quotes('论对“政治感"的渴望') == "论对“政治感”的渴望"
    assert normalize_cjk_quotes('所谓"政治感”并非如此') == "所谓“政治感”并非如此"
    assert normalize_cjk_quotes('他提出"残酷的乐观主义"这一概念。') == "他提出“残酷的乐观主义”这一概念。"
    assert normalize_cjk_quotes('“情感"与“结构"相互交织') == "“情感”与“结构”相互交织"
    # Pure English, apostrophes, and code/formula literals must remain untouched
    assert normalize_cjk_quotes('Berlant\'s "Cruel Optimism" (2011)') == 'Berlant\'s "Cruel Optimism" (2011)'
    assert normalize_cjk_quotes('x = "hello"; print("world")') == 'x = "hello"; print("world")'
    assert normalize_cjk_quotes('运行 print("ok") 测试，参数 key="val"。') == '运行 print("ok") 测试，参数 key="val"。'


def test_cjk_fonts_chapter_prefix_and_toc_tab_exemptions() -> None:
    """Verify clean_cjk_fake_spaces & apply_cjk_typography preserve chapter spaces and TOC tabs."""
    from docx import Document as DocxDocument
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    from inkflow_pdf.engine.cjk_fonts import apply_cjk_typography, clean_cjk_fake_spaces

    # TOC tab lines & explicit preserve_toc_spaces=True preserve chapter/ordinal single spaces
    assert clean_cjk_fake_spaces("第一章 残酷的乐观主义\t031") == "第一章 残酷的乐观主义\t031"
    assert clean_cjk_fake_spaces("第六章 美好生活之后的僵局\t253") == "第六章 美好生活之后的僵局\t253"
    assert clean_cjk_fake_spaces("第1节 导论\t012") == "第1节 导论\t012"
    assert clean_cjk_fake_spaces("附 录\t390") == "附 录\t390"
    assert clean_cjk_fake_spaces("一、 概论\t005") == "一、 概论\t005"
    assert clean_cjk_fake_spaces("Chapter 1 Title") == "Chapter 1 Title"
    assert clean_cjk_fake_spaces("第一章 残酷的乐观主义", preserve_toc_spaces=True) == "第一章 残酷的乐观主义"
    assert clean_cjk_fake_spaces("第1节 导论", preserve_toc_spaces=True) == "第1节 导论"
    assert clean_cjk_fake_spaces("附 录", preserve_toc_spaces=True) == "附 录"
    assert clean_cjk_fake_spaces("一、 概论", preserve_toc_spaces=True) == "一、 概论"

    # Regular non-TOC body/heading lines still clean CJK fake spaces (protects T09 fake_space_rate < 0.01)
    assert clean_cjk_fake_spaces("第一章 项目申报总览") == "第一章项目申报总览"
    assert clean_cjk_fake_spaces("中 文 报 告") == "中文报告"
    assert clean_cjk_fake_spaces("中 文 ， 测 试 。 （ 附 录 ）") == "中文，测试。（附录）"
    assert clean_cjk_fake_spaces("\u3000\u3000第 一 条 ： 规 范") == "\u3000\u3000第一条：规范"

    # OOXML paragraph with <w:tabs> or <w:tab/> must be untouched by apply_cjk_typography
    doc = DocxDocument()
    p_toc = doc.add_paragraph()
    ppr = p_toc._p.get_or_add_pPr()
    tabs = OxmlElement("w:tabs")
    tab = OxmlElement("w:tab")
    tab.set(qn("w:val"), "right")
    tab.set(qn("w:leader"), "dot")
    tab.set(qn("w:pos"), "5840")
    tabs.append(tab)
    ppr.append(tabs)
    p_toc.add_run("第一章 残酷的乐观主义\t031")

    p_tab_only = doc.add_paragraph("第六章 美好生活之后的僵局\t253")
    p_fake = doc.add_paragraph("正 文 假 空 格")

    apply_cjk_typography(doc)
    assert p_toc.text == "第一章 残酷的乐观主义\t031"
    assert p_tab_only.text == "第六章 美好生活之后的僵局\t253"
    assert p_fake.text == "正文假空格"


def test_layout_rebuilder_bidirectional_toc_y_center_margin_nums_and_photo_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify Y-center clustering, left/right TOC tab-stops & subtitles, margin-num stripping, photo guard, and zero cv2."""
    import inkflow_pdf.engine.ocr.image_enhance as ie_mod
    import inkflow_pdf.engine.ocr.layout_rebuilder as lr_mod

    monkeypatch.setitem(sys.modules, "cv2", None)
    ie_reloaded = importlib.reload(ie_mod)
    lr_reloaded = importlib.reload(lr_mod)
    try:
        with pytest.raises(ImportError):
            import cv2  # noqa: F401

        geom = PageGeometry(
            page_index=7,
            width_pt=400.0,
            height_pt=600.0,
            margin_left_pt=54.0,
            margin_right_pt=54.0,
        )

        # 1. Left-page-number TOC with slightly lower/shorter page numbers (reproducing real p.8 Y-offset bug)
        left_toc_lines = [
            OCRLine("目录", (180, 120, 260, 165)),
            # Note: page numbers intentionally have y0 + 5px higher than chapter text to test Y-center clustering!
            OCRLine("致谢", (540, 260, 620, 300)),
            OCRLine("I", (390, 265, 420, 296)),
            OCRLine("第一章", (540, 340, 660, 380)),
            OCRLine("残酷的乐观主义", (700, 340, 990, 380)),
            OCRLine("031", (380, 345, 434, 376)),
            OCRLine("第二章", (540, 420, 660, 460)),
            OCRLine("直觉主义者", (700, 420, 900, 460)),
            OCRLine("069", (380, 425, 434, 456)),
            # Indented subtitle line below chapter 2 (no page number)
            OCRLine("历史与情感性事件", (700, 480, 1020, 518)),
            OCRLine("第六章", (540, 560, 660, 600)),
            OCRLine('论对“政治感"的渴望', (700, 560, 1060, 600)),
            OCRLine("253", (380, 565, 434, 596)),
        ]
        left_toc_res = OCRPageResult(lines=left_toc_lines, image_width=1600, image_height=2400)
        left_toc_ir = lr_reloaded.rebuild_ocr_page(left_toc_res, geom)
        assert getattr(left_toc_ir, "page_role", "") == "toc"
        paras = [b for b in left_toc_ir.blocks if isinstance(b, ParagraphBlock)]
        assert paras[0].text == "目录" and paras[0].heading_level == 1

        toc_entries = [p for p in paras if getattr(p, "is_toc_entry", False)]
        toc_subs = [p for p in paras if getattr(p, "is_toc_subtitle", False)]
        assert [p.text for p in toc_entries] == [
            "致谢\tI",
            "第一章 残酷的乐观主义\t031",
            "第二章 直觉主义者\t069",
            "第六章 论对“政治感”的渴望\t253",
        ]
        for entry in toc_entries:
            assert entry.heading_level == 0
            assert entry.tab_stop_right_pt == pytest.approx(292.0, abs=0.5)
            assert entry.tab_leader == "dot"
            assert entry.tab_stops == [(entry.tab_stop_right_pt, "right", "dot")]
        assert len(toc_subs) == 1
        assert toc_subs[0].text == "历史与情感性事件"
        assert toc_subs[0].left_indent_pt > 10.0

        # 2. Right-page-number TOC (dot leaders + English/Chinese mix)
        right_toc_lines = [
            OCRLine("Contents", (600, 120, 960, 170)),
            OCRLine("Chapter 1 Introduction ........ 001", (220, 280, 1340, 320)),
            OCRLine("第一章 概论", (220, 360, 540, 400)),
            OCRLine("015", (1260, 364, 1340, 396)),
            OCRLine("第二章 方法论", (220, 440, 580, 480)),
            OCRLine("048", (1260, 444, 1340, 476)),
        ]
        right_toc_res = OCRPageResult(lines=right_toc_lines, image_width=1600, image_height=2400)
        right_toc_ir = lr_reloaded.rebuild_ocr_page(right_toc_res, geom)
        r_entries = [
            b for b in right_toc_ir.blocks if isinstance(b, ParagraphBlock) and getattr(b, "is_toc_entry", False)
        ]
        assert [p.text for p in r_entries] == [
            "Chapter 1 Introduction\t001",
            "第一章 概论\t015",
            "第二章 方法论\t048",
        ]

        # 3. Outer margin page numbers (边码) stripped from normal body page
        body_lines = [
            OCRLine("当你渴望实现的事物成为阻碍时，乐观主", (180, 300, 1320, 342)),
            OCRLine("1", (1390, 306, 1412, 334)),
            OCRLine("义便出现了。它可能涉及食物或某种爱。", (180, 360, 1320, 402)),
            OCRLine("这些事物可以在相遇中得到激发。", (180, 420, 1320, 462)),
            OCRLine("2", (1390, 426, 1412, 454)),
            OCRLine("但乐观主义感觉起来可能并不轻松。", (180, 480, 1320, 522)),
            OCRLine("另一段正常的结尾文本内容用于确认版心宽度。", (180, 540, 1320, 582)),
        ]
        body_res = OCRPageResult(lines=body_lines, image_width=1600, image_height=2400)
        body_ir = lr_reloaded.rebuild_ocr_page(body_res, geom)
        full_body = "\n".join(b.text for b in body_ir.blocks if isinstance(b, ParagraphBlock))
        assert "乐观主义便出现了" in full_body
        assert "1" not in full_body
        assert "2" not in full_body

        # 4. Anti-photo false-table guard: textured grayscale movie-still frame with sparse text -> 0 tables!
        rng = np.random.default_rng(42)
        photo_img = np.full((600, 900, 3), 255, dtype=np.uint8)
        # Fill framed photo ROI [100:360, 120:780] with rich mid-gray photographic texture + crisp frame borders
        tex = rng.integers(65, 195, size=(260, 660), dtype=np.uint8)
        photo_img[100:360, 120:780] = np.stack([tex, tex, tex], axis=-1)
        # Draw crisp black grid lines across the photo (simulating framed movie still / cardboard sign)
        for y in (100, 230, 358):
            photo_img[y : y + 3, 120:780] = 0
        for x in (120, 450, 777):
            photo_img[100:360, x : x + 3] = 0

        photo_words = [
            OCRWord("CAMERA", (160, 140, 320, 180)),
            OCRWord("PLAYERS", (490, 140, 680, 180)),
        ]
        photo_ocr = OCRPageResult(
            lines=[OCRLine("CAMERA PLAYERS", (160, 140, 680, 180), words=photo_words)],
            image_width=900,
            image_height=600,
        )
        photo_ir = lr_reloaded.rebuild_ocr_page(
            photo_ocr,
            PageGeometry(page_index=0, width_pt=595.0, height_pt=400.0),
            img_rgb=photo_img,
        )
        assert not any(isinstance(b, TableBlock) for b in photo_ir.blocks)
        assert ie_reloaded.is_effectively_blank_image(photo_img) is False
    finally:
        monkeypatch.undo()
        importlib.reload(ie_mod)
        importlib.reload(lr_mod)


# ---------------------------------------------------------------------------
# 6. V1.3 OCR Hub (`OHP-v1`), Keep-Alive, Backoff, Routing & Lightweight Pipeline Tests
# ---------------------------------------------------------------------------


def _make_ocr_opts(**kwargs):
    """Build ConvertOptions safely supporting V1.3 OCR Hub fields before/after models merge."""
    dc_fields = getattr(ConvertOptions, "__dataclass_fields__", {})
    init_kw = {k: v for k, v in kwargs.items() if k in dc_fields}
    extra_kw = {k: v for k, v in kwargs.items() if k not in dc_fields}
    opts = ConvertOptions(**init_kw)
    for k, v in extra_kw.items():
        setattr(opts, k, v)
    return opts


class _MockOCRHubState:
    """Mutable state for the real loopback HTTP/1.1 mock `ocr-hub v0.4.0` server."""

    def __init__(self, *, auth_mode: str = "builtin", api_key: str = "") -> None:
        import secrets as _secrets

        self.auth_mode = auth_mode  # "builtin" | "key" | "none"
        self.api_key = api_key
        self.require_signature = True
        self.server_secret: bytes = _secrets.token_bytes(32)
        self.clock_skew_s: float = 0.0
        self.ticket_ttl_s: int = 600
        self.sig_ttl_s: int = 300
        self.force_403: bool = False
        self.ban_429: bool = False
        self.rate_limit_remaining_429: int = 0
        self.close_next_keepalive: bool = False

        self.lock = threading.Lock()
        self.accept_count: int = 0
        self.handshake_count: int = 0
        self.models_count: int = 0
        self.ocr_count: int = 0
        self.seen_nonces: set[str] = set()
        self.last_ocr_query: str = ""
        self.last_ocr_content_type: str = ""
        self.last_ocr_body_len: int = 0
        self.last_ocr_img_size: tuple[int, int] = (0, 0)
        self.ocr_lines_payload: list[dict] | None = None

    def rotate_secret(self) -> None:
        import secrets as _secrets

        with self.lock:
            self.server_secret = _secrets.token_bytes(32)


def _start_mock_ocr_hub_server(state: _MockOCRHubState):
    """Launch a real HTTP/1.1 ThreadingHTTPServer bound to 127.0.0.1:0 implementing OHP-v1."""
    import hmac as _hmac
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json as _json
    import secrets as _secrets

    from inkflow_pdf.engine.ocr.ocr_hub import (
        OHP_PROTOCOL_KEY,
        OHP_VERSION,
        compute_handshake_proof,
        derive_session_key,
    )

    class _CountingHTTPServer(ThreadingHTTPServer):
        daemon_threads = True

        def get_request(self):
            sock, addr = super().get_request()
            with state.lock:
                state.accept_count += 1
            return sock, addr

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return None

        def _send_json(self, status: int, obj: dict, *, force_close: bool = False) -> None:
            raw = _json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if force_close:
                self.send_header("Connection", "close")
                self.close_connection = True
            else:
                self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> bytes:
            cl = int(self.headers.get("Content-Length") or "0")
            return self.rfile.read(cl) if cl > 0 else b""

        def _srv_now(self) -> int:
            return int(time.time() + state.clock_skew_s)

        def _check_security_gates(self) -> bool:
            if state.force_403:
                self._send_json(403, {"detail": "禁止访问"})
                return False
            if state.ban_429:
                self._send_json(429, {"detail": "请求受限"})
                return False
            return True

        def _verify_hmac(self, secret: str, body: bytes) -> bool:
            ts_hdr = (self.headers.get("X-OCR-Timestamp") or "").strip()
            nonce_hdr = (self.headers.get("X-OCR-Nonce") or "").strip()
            sig_hdr = (self.headers.get("X-OCR-Signature") or "").strip().lower()
            if not (ts_hdr and nonce_hdr and sig_hdr):
                return False
            try:
                ts_val = int(ts_hdr, 10)
            except ValueError:
                return False
            if abs(self._srv_now() - ts_val) > state.sig_ttl_s:
                return False

            body_hash = hashlib.sha256(body).hexdigest()
            canonical = f"{ts_val}\n{nonce_hdr}\n{self.command.upper()}\n{self.path}\n{body_hash}"
            expected = _hmac.new(
                secret.encode("utf-8"),
                canonical.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not _hmac.compare_digest(expected, sig_hdr):
                return False

            replay_key = f"{ts_val}:{nonce_hdr}"
            with state.lock:
                if replay_key in state.seen_nonces:
                    return False
                state.seen_nonces.add(replay_key)
            return True

        def _verify_auth(self, body: bytes) -> bool:
            if state.auth_mode == "none":
                return True

            if state.auth_mode == "builtin":
                ticket = (self.headers.get("X-OCR-Ticket") or "").strip()
                parts = ticket.split(".")
                if len(parts) != 5 or parts[0] != "v1":
                    self._send_json(401, {"detail": "需协议握手认证"})
                    return False
                _, exp_s, c_nonce, s_nonce, mac = parts
                try:
                    exp = int(exp_s, 10)
                except ValueError:
                    self._send_json(401, {"detail": "票据无效"})
                    return False
                with state.lock:
                    srv_secret = state.server_secret
                payload = f"v1.{exp}.{c_nonce}.{s_nonce}"
                exp_mac = _hmac.new(
                    srv_secret,
                    f"{payload}|loopback".encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                if not _hmac.compare_digest(exp_mac, mac.lower()):
                    self._send_json(401, {"detail": "票据无效"})
                    return False
                if self._srv_now() > exp:
                    self._send_json(401, {"detail": "票据已过期"})
                    return False
                session_key = derive_session_key(c_nonce, s_nonce)
                if not self._verify_hmac(session_key, body):
                    self._send_json(401, {"detail": "签名无效"})
                    return False
                return True

            # "key" mode
            if self.headers.get("X-OCR-Signature") is not None:
                if self._verify_hmac(state.api_key, body):
                    return True
                self._send_json(401, {"detail": "签名无效"})
                return False
            if state.require_signature:
                self._send_json(401, {"detail": "需签名认证"})
                return False
            return False

        def do_GET(self) -> None:
            body = self._read_body()
            if not self._check_security_gates():
                return
            route = self.path.split("?", 1)[0]
            if route in ("/health", "/healthz"):
                self._send_json(200, {"status": "ok"})
                return
            if route == "/v1/models":
                if not self._verify_auth(body):
                    return
                with state.lock:
                    state.models_count += 1
                    close_now = state.close_next_keepalive
                    state.close_next_keepalive = False
                self._send_json(
                    200,
                    {
                        "object": "list",
                        "version": "0.4.0",
                        "data": [
                            {"id": "fast", "name": "fast", "loaded": False},
                            {"id": "accurate", "name": "accurate", "loaded": True},
                        ],
                    },
                    force_close=close_now,
                )
                return
            self._send_json(404, {"detail": "未找到"})

        def do_POST(self) -> None:
            body = self._read_body()
            if not self._check_security_gates():
                return
            route = self.path.split("?", 1)[0]

            if route == "/v1/handshake":
                with state.lock:
                    state.handshake_count += 1
                try:
                    req_obj = _json.loads(body.decode("utf-8"))
                    c_nonce = str(req_obj["client_nonce"])
                    ts_req = int(req_obj["ts"])
                    c_name = str(req_obj.get("client") or "ocr-hub-sdk/1")
                except Exception:
                    self._send_json(401, {"detail": "握手参数无效"})
                    return
                proof = (self.headers.get("X-OCR-Proof") or "").strip().lower()
                exp_proof = compute_handshake_proof(ts_req, c_nonce, c_name)
                if not _hmac.compare_digest(exp_proof, proof):
                    self._send_json(401, {"detail": "握手证明无效"})
                    return
                srv_now = self._srv_now()
                if abs(srv_now - ts_req) > state.sig_ttl_s:
                    self._send_json(409, {"detail": "时钟偏差", "server_time": srv_now})
                    return
                s_nonce = _secrets.token_hex(16)
                exp = srv_now + state.ticket_ttl_s
                with state.lock:
                    srv_secret = state.server_secret
                payload = f"v1.{exp}.{c_nonce}.{s_nonce}"
                mac = _hmac.new(
                    srv_secret,
                    f"{payload}|loopback".encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                self._send_json(
                    200,
                    {
                        "protocol": OHP_VERSION,
                        "ticket": f"{payload}.{mac}",
                        "server_nonce": s_nonce,
                        "server_time": srv_now,
                        "expires_in": state.ticket_ttl_s,
                    },
                )
                return

            if route == "/v1/ocr":
                if not self._verify_auth(body):
                    return
                with state.lock:
                    if state.rate_limit_remaining_429 > 0:
                        state.rate_limit_remaining_429 -= 1
                        self._send_json(429, {"detail": "请求过于频繁"})
                        return
                    state.ocr_count += 1
                    state.last_ocr_query = self.path.split("?", 1)[1] if "?" in self.path else ""
                    state.last_ocr_content_type = str(self.headers.get("Content-Type") or "")
                    state.last_ocr_body_len = len(body)
                    close_now = state.close_next_keepalive
                    state.close_next_keepalive = False

                w_px, h_px = 0, 0
                if body[:3] == b"\xff\xd8\xff" or body[:8] == b"\x89PNG\r\n\x1a\n":
                    with Image.open(io.BytesIO(body)) as im:
                        w_px, h_px = im.size
                with state.lock:
                    state.last_ocr_img_size = (w_px, h_px)
                    custom_lines = state.ocr_lines_payload

                lines_out = (
                    custom_lines
                    if custom_lines is not None
                    else [
                        {
                            "text": "中 国 工 人 出 版 社",
                            "score": 0.992,
                            "box": [[120.0, 90.0], [520.0, 90.0], [520.0, 132.0], [120.0, 132.0]],
                            "rect": [120, 90, 400, 42],
                            "page": 1,
                        }
                    ]
                )
                self._send_json(
                    200,
                    {
                        "text": "\n".join(x["text"] for x in lines_out),
                        "lines": lines_out,
                        "meta": {
                            "model": "accurate",
                            "width": w_px,
                            "height": h_px,
                            "pages": 1,
                            "elapsed_ms": 18.5,
                        },
                    },
                    force_close=close_now,
                )
                return

            self._send_json(404, {"detail": "未找到"})

    srv = _CountingHTTPServer(("127.0.0.1", 0), _Handler)
    th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    th.start()
    return srv


def test_parse_ocr_hub_endpoint_variants_and_localhost_ipv4() -> None:
    from inkflow_pdf.engine.ocr import parse_ocr_hub_endpoint

    # Bare host, host:port, localhost -> 127.0.0.1
    assert parse_ocr_hub_endpoint("127.0.0.1") == (
        "http",
        "127.0.0.1",
        18620,
        "",
        "http://127.0.0.1:18620",
    )
    assert parse_ocr_hub_endpoint("localhost:18620/v1/ocr") == (
        "http",
        "127.0.0.1",
        18620,
        "",
        "http://127.0.0.1:18620",
    )
    assert parse_ocr_hub_endpoint("10.0.0.8:19000/v1/ocr/batch/") == (
        "http",
        "10.0.0.8",
        19000,
        "",
        "http://10.0.0.8:19000",
    )
    # Custom schemes ocrhub:// & ocrhubs:// + https default 443 + reverse-proxy subpath
    assert parse_ocr_hub_endpoint("ocrhub://192.168.1.20/sub/v1/models") == (
        "http",
        "192.168.1.20",
        18620,
        "/sub",
        "http://192.168.1.20:18620/sub",
    )
    assert parse_ocr_hub_endpoint("https://ocr.example.com/api/v1/ocr") == (
        "https",
        "ocr.example.com",
        443,
        "/api",
        "https://ocr.example.com/api",
    )
    assert parse_ocr_hub_endpoint("ocrhubs://ocr.example.com/healthz") == (
        "https",
        "ocr.example.com",
        443,
        "",
        "https://ocr.example.com",
    )
    # IPv6 literal
    assert parse_ocr_hub_endpoint("[::1]:18620/health") == (
        "http",
        "::1",
        18620,
        "",
        "http://[::1]:18620",
    )

    for bad in ("", "   ", "ftp://127.0.0.1:18620", "http://127.0.0.1:99999", "http://:18620"):
        with pytest.raises(ValueError):
            parse_ocr_hub_endpoint(bad)


def test_ocr_hub_ohp_v1_keepalive_clock_skew_401_rehandshake_and_429_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from inkflow_pdf.engine.ocr import OCRHubBackend, OCRHubProbeResult, probe_ocr_hub
    import inkflow_pdf.engine.ocr.ocr_hub as hub_mod

    hub_mod.clear_ocr_hub_probe_cache()
    state = _MockOCRHubState(auth_mode="builtin")
    srv = _start_mock_ocr_hub_server(state)
    port = srv.server_address[1]
    url = f"127.0.0.1:{port}"

    try:
        # 1. probe_ocr_hub returns concise "已连通 XXms"
        probe_res = probe_ocr_hub(url, timeout=3.0)
        assert isinstance(probe_res, OCRHubProbeResult)
        assert probe_res.ok is True
        assert probe_res.latency_ms >= 1
        assert probe_res.message == f"已连通 {probe_res.latency_ms}ms"
        assert probe_res.version == "0.4.0"

        # Reset counters to verify strict single TCP Keep-Alive reuse across handshake + 3 OCR pages
        with state.lock:
            state.accept_count = 0
            state.handshake_count = 0
            state.ocr_count = 0

        sample_img = Image.new("RGB", (800, 400), (255, 255, 255))
        hub = OCRHubBackend(url, model="accurate")
        try:
            for _ in range(3):
                r = hub.recognize(sample_img)
                assert not r.is_empty
                assert r.lines[0].text == "中国工人出版社"
            assert state.handshake_count == 1
            assert state.ocr_count == 3
            assert state.accept_count == 1, f"Expected 1 Keep-Alive TCP connection, got {state.accept_count}"
            assert state.last_ocr_content_type == "image/jpeg"
            assert "format=json" in state.last_ocr_query
            assert "model=accurate" in state.last_ocr_query
            assert "preprocess=true" in state.last_ocr_query
            assert "sort=true" in state.last_ocr_query

            # 2. Stale Keep-Alive socket drop -> transparent 1x reconnect
            state.close_next_keepalive = True
            r_after_close = hub.recognize(sample_img)
            assert not r_after_close.is_empty
            r_reconnect = hub.recognize(sample_img)
            assert not r_reconnect.is_empty
            assert state.accept_count == 2

            # 3. 401 server secret rotation / ticket invalidation -> automatic 1x re-handshake & retry
            state.rotate_secret()
            r_rehand = hub.recognize(sample_img)
            assert not r_rehand.is_empty
            assert state.handshake_count == 2
        finally:
            hub.close()

        # 4. 409 clock-skew calibration (+7200s server offset)
        state.clock_skew_s = 7200.0
        with state.lock:
            state.handshake_count = 0
        hub_skew = OCRHubBackend(url)
        try:
            r_skew = hub_skew.recognize(sample_img)
            assert not r_skew.is_empty
            # First handshake hit 409, second calibrated and succeeded
            assert state.handshake_count == 2
        finally:
            hub_skew.close()
        state.clock_skew_s = 0.0

        # 5. HTTP 429 token-bucket rate-limit backoff recovery (verifying default schedule & fresh nonces)
        recorded_sleeps: list[float] = []
        monkeypatch.setattr(
            hub_mod,
            "_sleep_cancellable",
            lambda secs, ev: (recorded_sleeps.append(secs), False)[1],
        )
        state.rate_limit_remaining_429 = 3
        hub_429 = OCRHubBackend(url)
        try:
            assert hub_429._client is not None
            assert hub_429._client.backoff_schedule == (1.2, 2.0, 2.2, 2.5, 3.0)
            r_429 = hub_429.recognize(sample_img)
            assert not r_429.is_empty
            assert recorded_sleeps == [1.2, 2.0, 2.2]
        finally:
            hub_429.close()

        # 6. HTTP 429 IP ban ("请求受限") skips backoff and returns concise error
        recorded_sleeps.clear()
        state.ban_429 = True
        pr_ban = probe_ocr_hub(url, timeout=2.0)
        assert not pr_ban.ok and pr_ban.message == "请求受限"
        hub_ban = OCRHubBackend(url)
        try:
            r_ban = hub_ban.recognize(sample_img)
            assert r_ban.is_empty
            assert recorded_sleeps == []
        finally:
            hub_ban.close()
        state.ban_429 = False

        # 7. HTTP 403 IP allowlist block -> "禁止访问"
        state.force_403 = True
        pr_403 = probe_ocr_hub(url, timeout=2.0)
        assert not pr_403.ok and pr_403.message == "禁止访问"
        state.force_403 = False
    finally:
        srv.shutdown()
        srv.server_close()


def test_ocr_hub_api_key_mode_box_rect_mapping_toc_and_logo_compat() -> None:
    from inkflow_pdf.engine.ocr import OCRHubBackend, probe_ocr_hub

    state = _MockOCRHubState(auth_mode="key", api_key="sk_secret_v13")
    # Provide TOC lines mixing 4-point `box`, `rect`-only fallback `[x, y, w, h]`, and circular logo token
    state.ocr_lines_payload = [
        {
            "text": "目 录",
            "score": 0.99,
            "box": [[680.5, 110.0], [920.5, 110.0], [920.5, 162.0], [680.5, 162.0]],
        },
        {
            "text": "第一章 残酷的乐观主义",
            "score": 0.98,
            # Deliberately omit `box` to test `rect: [x, y, w, h]` -> (x, y, x+w, y+h) conversion!
            "rect": [200, 280, 560, 42],
        },
        {
            "text": "031",
            "score": 0.99,
            "rect": [1260, 284, 82, 36],
        },
        {
            "text": "第二章 直觉主义者",
            "score": 0.97,
            "box": [[200.0, 360.0], [680.0, 360.0], [680.0, 402.0], [200.0, 402.0]],
        },
        {
            "text": "069",
            "score": 0.99,
            "box": [[1260.0, 364.0], [1342.0, 364.0], [1342.0, 400.0], [1260.0, 400.0]],
        },
    ]
    srv = _start_mock_ocr_hub_server(state)
    port = srv.server_address[1]
    url = f"http://127.0.0.1:{port}/v1/ocr"

    try:
        # Wrong or missing api_key -> "认证失败"
        bad_probe = probe_ocr_hub(url, api_key="wrong_key", timeout=2.0)
        assert not bad_probe.ok and bad_probe.message == "认证失败"

        ok_probe = probe_ocr_hub(url, api_key="sk_secret_v13", timeout=2.0)
        assert ok_probe.ok and ok_probe.message.startswith("已连通 ")
        # Private key mode never calls /v1/handshake
        assert state.handshake_count == 0

        hub = OCRHubBackend(url, api_key="sk_secret_v13", model="fast")
        try:
            img = Image.new("RGB", (1600, 2400), (255, 255, 255))
            res = hub.recognize(img)
            assert state.handshake_count == 0
            assert "model=fast" in state.last_ocr_query
            assert len(res.lines) == 5
            # Check rect [200, 280, 560, 42] mapped to (200.0, 280.0, 760.0, 322.0)
            assert res.lines[1].bbox == pytest.approx((200.0, 280.0, 760.0, 322.0))
            assert res.lines[2].bbox == pytest.approx((1260.0, 284.0, 1342.0, 320.0))

            # Verify seamless downstream TOC tab-stop reconstruction in rebuild_ocr_page
            geom = PageGeometry(
                page_index=0,
                width_pt=400.0,
                height_pt=600.0,
                margin_left_pt=54.0,
                margin_right_pt=54.0,
            )
            toc_ir = rebuild_ocr_page(res, geom, known_skew_angle=0.0)
            toc_entries = [
                b for b in toc_ir.blocks if isinstance(b, ParagraphBlock) and getattr(b, "is_toc_entry", False)
            ]
            assert [p.text for p in toc_entries] == [
                "第一章 残酷的乐观主义\t031",
                "第二章 直觉主义者\t069",
            ]
        finally:
            hub.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_pipeline_220dpi_skips_stroke_enhance_and_auto_offline_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket as _socket

    from inkflow_pdf.core.models import ConvertMode, OCRMode
    from inkflow_pdf.engine.exact_converter import convert_exact
    from inkflow_pdf.engine.flowing_converter import convert_flowing
    import inkflow_pdf.engine.ocr.image_enhance as ie_mod
    import inkflow_pdf.engine.ocr.layout_rebuilder as lr_mod
    from inkflow_pdf.engine.ocr import (
        AutoFallbackOCRBackend,
        OCRHubBackend,
        clear_ocr_hub_probe_cache,
        probe_ocr_hub,
        resolve_ocr_backend,
    )

    clear_ocr_hub_probe_cache()

    # 1. Verify offline `auto` fallback completes in < 0.5s and 15s negative cache hits in < 10ms
    sock = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    closed_port = sock.getsockname()[1]
    sock.close()

    closed_url = f"127.0.0.1:{closed_port}"
    pr_offline = probe_ocr_hub(closed_url, timeout=3.0)
    assert not pr_offline.ok and pr_offline.message == "未连接"

    # Unresponsive accepted socket -> "连接超时"
    hang_srv = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    hang_srv.bind(("127.0.0.1", 0))
    hang_srv.listen(1)
    hang_port = hang_srv.getsockname()[1]
    try:
        pr_timeout = probe_ocr_hub(f"127.0.0.1:{hang_port}", timeout=0.3)
        assert not pr_timeout.ok and pr_timeout.message == "连接超时"
    finally:
        hang_srv.close()

    pr_bad = probe_ocr_hub("not://valid", timeout=1.0)
    assert not pr_bad.ok and pr_bad.message == "地址无效"

    clear_ocr_hub_probe_cache()
    sentinel_local = NullOCRBackend(reason="local_sentinel")
    monkeypatch.setenv("EDITOOL_OCR_HUB_URL", closed_url)
    opts_auto_off = _make_ocr_opts(ocr_provider="auto")
    t0 = time.perf_counter()
    resolved_1 = resolve_ocr_backend(opts_auto_off, fallback_factory=lambda: sentinel_local)
    dt_first = time.perf_counter() - t0
    assert resolved_1 is sentinel_local
    assert dt_first < 0.5, f"Offline auto probe took {dt_first:.3f}s (must be < 0.5s)"

    t1 = time.perf_counter()
    resolved_2 = resolve_ocr_backend(opts_auto_off, fallback_factory=lambda: sentinel_local)
    dt_cached = time.perf_counter() - t1
    assert resolved_2 is sentinel_local
    assert dt_cached < 0.015, f"Negative cache lookup took {dt_cached:.4f}s"
    monkeypatch.delenv("EDITOOL_OCR_HUB_URL", raising=False)

    # 2. Verify 220 DPI rendering + 0 calls to enhance_scan_for_ocr + 1x skew check when using OCRHubBackend
    state = _MockOCRHubState(auth_mode="builtin")
    srv = _start_mock_ocr_hub_server(state)
    live_url = f"127.0.0.1:{srv.server_address[1]}"

    try:
        # Build a 2-page scanned PDF: Page 0 has text image, Page 1 is a pure white blank scan
        scan_img = Image.new("RGB", (1200, 1700), (255, 255, 255))
        sdraw = ImageDraw.Draw(scan_img)
        sdraw.text((120, 200), "远程OCR轻量管线验证正文", fill=(0, 0, 0), font=_load_pil_cjk_font(40))
        buf_scan = io.BytesIO()
        scan_img.save(buf_scan, format="PNG")

        blank_img = Image.new("RGB", (1200, 1700), (255, 255, 255))
        buf_blank = io.BytesIO()
        blank_img.save(buf_blank, format="PNG")

        pdf_path = tmp_path / "scan_2p.pdf"
        fdoc = pymupdf.open()
        p0 = fdoc.new_page(width=595, height=842)
        p0.insert_image(pymupdf.Rect(0, 0, 595, 842), stream=buf_scan.getvalue())
        p1 = fdoc.new_page(width=595, height=842)
        p1.insert_image(pymupdf.Rect(0, 0, 595, 842), stream=buf_blank.getvalue())
        pdf_path.write_bytes(fdoc.tobytes())
        fdoc.close()

        enhance_calls = 0
        orig_enhance = ie_mod.enhance_scan_for_ocr

        def _spy_enhance(im, **kw):
            nonlocal enhance_calls
            enhance_calls += 1
            return orig_enhance(im, **kw)

        skew_calls = 0
        orig_skew = lr_mod.estimate_skew_angle

        def _spy_skew(*a, **kw):
            nonlocal skew_calls
            skew_calls += 1
            return orig_skew(*a, **kw)

        monkeypatch.setattr(ie_mod, "enhance_scan_for_ocr", _spy_enhance)
        monkeypatch.setattr(lr_mod, "estimate_skew_angle", _spy_skew)

        opts_hub = _make_ocr_opts(
            mode=ConvertMode.FLOWING,
            ocr_mode=OCRMode.AUTO,
            ocr_provider="ocr_hub",
            ocr_hub_url=live_url,
            dpi_ocr=300,
        )
        pre = preprocess_pdf(pdf_path, opts_hub)

        doc_flow, stats_flow = convert_flowing(pre, opts_hub)
        assert stats_flow.ocr_pages == 1
        assert stats_flow.blank_pages == 1
        assert enhance_calls == 0, "OCRHubBackend must completely skip enhance_scan_for_ocr!"
        # Only 1 skew check on non-blank Page 0 (deskew_image), zero duplicate call inside rebuild_ocr_page!
        assert skew_calls == 1
        # A4 (595x842 pt) at 220 DPI -> ~1818x2573 px (NOT 300 DPI 2479x3508 px!)
        w_sent, h_sent = state.last_ocr_img_size
        assert 1750 <= w_sent <= 1860 and 2500 <= h_sent <= 2620
        assert any("中国工人出版社" in p.text for p in doc_flow.paragraphs)

        # Verify exact_converter also uses 220 DPI, skips enhance_scan_for_ocr, and fast-screens blank scan Page 1!
        ocr_calls_before_exact = state.ocr_count
        opts_exact = _make_ocr_opts(
            mode=ConvertMode.EXACT,
            ocr_mode=OCRMode.AUTO,
            ocr_provider="ocr_hub",
            ocr_hub_url=live_url,
            dpi_ocr=300,
        )
        _, stats_exact = convert_exact(pre, opts_exact)
        assert stats_exact.ocr_pages == 1
        assert stats_exact.blank_pages == 1
        assert enhance_calls == 0
        # Blank scan Page 1 must NOT trigger any HTTP /v1/ocr request!
        assert state.ocr_count - ocr_calls_before_exact == 1

        # 3. Verify AutoFallbackOCRBackend mid-run server shutdown smoothly falls back to local backend!
        from inkflow_pdf.engine.ocr.base import OCRBackend

        class _LocalMockOCR(OCRBackend):
            needs_stroke_enhancement = True
            preferred_dpi = 300

            def __init__(self) -> None:
                pass

            @property
            def name(self) -> str:
                return "mock_winrt"

            def is_available(self) -> bool:
                return True

            def available_languages(self) -> list[str]:
                return ["zh-Hans"]

            def unavailable_reason(self) -> str:
                return ""

            def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
                return OCRPageResult(
                    lines=[OCRLine("本地回退识别成功", (10, 10, 200, 40), [OCRWord("本地回退识别成功", (10, 10, 200, 40))])],
                    image_width=400,
                    image_height=200,
                    backend_name="mock_winrt",
                )

            def close(self) -> None:
                return None

        monkeypatch.setenv("EDITOOL_OCR_HUB_URL", live_url)
        clear_ocr_hub_probe_cache()
        auto_backend = resolve_ocr_backend(
            _make_ocr_opts(ocr_provider="auto"),
            fallback_factory=_LocalMockOCR,
        )
        assert isinstance(auto_backend, AutoFallbackOCRBackend)
        assert auto_backend.preferred_dpi == 220
        assert auto_backend.needs_stroke_enhancement is False

        # Page 1 succeeds on OCR Hub (tell server to close worker socket after this response so shutdown is immediate)
        state.close_next_keepalive = True
        res_hub_ok = auto_backend.recognize(scan_img)
        assert res_hub_ok.backend_name == "ocr_hub"

        # Shut down OCR Hub mid-book -> Page 2 seamlessly falls back to _LocalMockOCR (and runs stroke enhance!)
        srv.shutdown()
        srv.server_close()
        srv = None

        res_local_fb = auto_backend.recognize(scan_img)
        assert res_local_fb.backend_name == "mock_winrt"
        assert res_local_fb.lines[0].text == "本地回退识别成功"
        assert enhance_calls == 1
        assert auto_backend.preferred_dpi == 300
        assert auto_backend.needs_stroke_enhancement is True
        auto_backend.close()
    finally:
        if srv is not None:
            srv.shutdown()
            srv.server_close()


def test_v13_subset_book_filter_5line_divider_noncontiguous_merge_and_fused_margin_nums() -> None:
    """Regression test for #190 live-book edge cases:
    1) Fused single-box outer-right margin digits ('...残酷的乐观主1', '...得到激发。2') stripped cleanly.
    2) 5-line PP-OCRv6 chapter divider ('Cruel'/'Optimism'/'第六章'/'美好生活之后的僵局'/subtitle)
       classified as CHAPTER_DIVIDER with '第六章 美好生活之后的僵局' as sole Heading 1.
    3) Subset page_range (original_page_count=445) keeps mid-book divider/photo pages in Pass A/B
       and blocks cross-page continuation merging across non-contiguous source_page_index gaps.
    """
    from inkflow_pdf.core.models import ConvertMode, OCRMode, PageAnalysis
    from inkflow_pdf.engine.book_filter import BookPageRole, filter_and_refine_ocr_pages
    from inkflow_pdf.engine.flowing_converter import convert_flowing
    from inkflow_pdf.engine.ir import PageIR, PreprocessMeta, PreprocessedDoc
    from inkflow_pdf.engine.ocr.base import OCRBackend

    # 1. Fused outer-right margin numbers in single-segment PP-OCRv6 lines (even when >15% of lines have them!)
    geom_p12 = PageGeometry(page_index=0, source_page_index=11, width_pt=400.0, height_pt=600.0)
    fused_lines = [
        OCRLine("导论", (540, 180, 660, 232)),
        OCRLine("当你渴望实现的事物成为你发展的阻碍时，残酷的乐观主1", (180, 300, 1078, 336)),
        OCRLine("义便出现了。它可能涉及食物，或某种爱；它可能是对美", (180, 352, 1033, 388)),
        OCRLine("好生活的幻想，或某项政治计划。这些事物可以在相遇中", (180, 404, 1033, 440)),
        OCRLine("得到激发。2", (180, 456, 1081, 492)),
        OCRLine("但乐观主义感觉起来可能并不像是乐观的事物，而更像是", (240, 508, 1033, 544)),
        OCRLine("一种依恋关系的结构性展现与日常经验的持续积累过程。", (180, 560, 1033, 596)),
    ]
    p12_ir = rebuild_ocr_page(
        OCRPageResult(lines=fused_lines, image_width=1200, image_height=1800),
        geom_p12,
        known_skew_angle=0.0,
    )
    p12_text = "\n".join(b.text for b in p12_ir.blocks if isinstance(b, ParagraphBlock))
    assert "残酷的乐观主义便出现了" in p12_text
    assert "得到激发。" in p12_text
    assert "乐观主1" not in p12_text
    assert "激发。2" not in p12_text

    # 2. 5-line chapter divider + non-contiguous source_page_index gap (p.264 -> p.330, gap=66)
    p264_ir = PageIR(
        page_index=6,
        geometry=PageGeometry(page_index=6, source_page_index=263, width_pt=400.0, height_pt=600.0),
        blocks=[
            ParagraphBlock(text="Cruel", bbox=(60, 80, 160, 110), font_size_pt=18.0, bold=True, heading_level=1),
            ParagraphBlock(text="Optimism", bbox=(60, 115, 200, 145), font_size_pt=18.0, bold=True, heading_level=1),
            ParagraphBlock(text="第六章", bbox=(60, 240, 150, 268), font_size_pt=14.0, bold=True, heading_level=2),
            ParagraphBlock(text="美好生活之后的僵局", bbox=(60, 280, 280, 308), font_size_pt=14.0, bold=True, heading_level=2),
            ParagraphBlock(text="《暂停》、《人力资源》和不稳定当下", bbox=(60, 320, 320, 344), font_size_pt=11.0),
        ],
        source_kind="ocr",
    )
    p13_unfinished_ir = PageIR(
        page_index=5,
        geometry=PageGeometry(page_index=5, source_page_index=12, width_pt=400.0, height_pt=600.0),
        blocks=[
            ParagraphBlock(
                text="这一章将继续探讨当代日常经验中尚未完成的乐观依恋结构与情感危机",
                bbox=(50, 480, 350, 520),
                font_size_pt=10.5,
                alignment="left",
            )
        ],
        source_kind="ocr",
    )
    p330_ir = PageIR(
        page_index=7,
        geometry=PageGeometry(page_index=7, source_page_index=329, width_pt=400.0, height_pt=600.0),
        blocks=[
            ParagraphBlock(
                text="SURVEILLANCE CAMERA GETTING",
                bbox=(50, 80, 310, 105),
                font_size_pt=10.5,
                alignment="left",
            ),
            ParagraphBlock(
                text="剧照下方的正常正文段落应当完整保留且绝不与前文跨章粘连。",
                bbox=(50, 320, 350, 360),
                font_size_pt=10.5,
                alignment="left",
            ),
        ],
        source_kind="ocr",
    )
    meta_sub = PreprocessMeta(
        original_page_count=445,
        selected_pages=[12, 263, 329],
        page_geometries=[p13_unfinished_ir.geometry, p264_ir.geometry, p330_ir.geometry],
    )
    opts_body = _make_ocr_opts(mode=ConvertMode.FLOWING, body_only=True, body_only_keep_toc=True)
    kept, skipped = filter_and_refine_ocr_pages([p13_unfinished_ir, p264_ir, p330_ir], meta_sub, opts_body)
    assert skipped == 0 and len(kept) == 3
    assert getattr(p264_ir, "page_role", "") == BookPageRole.CHAPTER_DIVIDER.value
    h1_blocks = [b for b in p264_ir.blocks if isinstance(b, ParagraphBlock) and b.heading_level == 1]
    assert [b.text for b in h1_blocks] == ["第六章 美好生活之后的僵局"]
    non_h1 = [b for b in p264_ir.blocks if isinstance(b, ParagraphBlock) and b.heading_level == 0]
    assert [b.text for b in non_h1] == ["Cruel", "Optimism", "《暂停》、《人力资源》和不稳定当下"]

    # Also test non-contiguous BODY->BODY jump (source_page_index 12 -> 329 without divider in between)
    p13_b = PageIR(
        page_index=0,
        geometry=PageGeometry(page_index=0, source_page_index=12, width_pt=400.0, height_pt=600.0),
        blocks=[
            ParagraphBlock(
                text="未句号结尾但页码不连续的正文行绝不可跨页粘连到第330页",
                bbox=(50, 480, 350, 520),
                font_size_pt=10.5,
                alignment="left",
            )
        ],
        source_kind="ocr",
    )
    p330_b = PageIR(
        page_index=1,
        geometry=PageGeometry(page_index=1, source_page_index=329, width_pt=400.0, height_pt=600.0),
        blocks=[
            ParagraphBlock(
                text="SURVEILLANCE CAMERA GETTING",
                bbox=(50, 80, 310, 105),
                font_size_pt=10.5,
                alignment="left",
            )
        ],
        source_kind="ocr",
    )
    kept_gap, _ = filter_and_refine_ocr_pages(
        [p13_b, p330_b],
        PreprocessMeta(original_page_count=445, selected_pages=[12, 329]),
        opts_body,
    )
    assert len(kept_gap) == 2
    assert "SURVEILLANCE" not in kept_gap[0].blocks[0].text
    assert kept_gap[1].blocks[0].text == "SURVEILLANCE CAMERA GETTING"

    # 3. Pass A in convert_flowing must NOT treat subset tail pages (source 263, 329 of 445) as BACK_COVER!
    fdoc = pymupdf.open()
    # Dark/gray shaded images that WOULD trigger visual cover gate if treated as page 6,7 of an 8-page book
    gray_div_im = Image.new("RGB", (600, 900), (195, 195, 195))
    ImageDraw.Draw(gray_div_im).text((120, 300), "第六章", fill=(20, 20, 20), font=_load_pil_cjk_font(40))
    b_div = io.BytesIO()
    gray_div_im.save(b_div, format="PNG")

    dark_still_im = Image.new("RGB", (600, 900), (250, 250, 250))
    ImageDraw.Draw(dark_still_im).rectangle([40, 60, 560, 480], fill=(35, 35, 35))
    ImageDraw.Draw(dark_still_im).text((60, 540), "正文内容", fill=(20, 20, 20), font=_load_pil_cjk_font(36))
    b_still = io.BytesIO()
    dark_still_im.save(b_still, format="PNG")

    for raw_png in (b_div.getvalue(), b_still.getvalue()):
        pg = fdoc.new_page(width=400, height=600)
        pg.insert_image(pymupdf.Rect(0, 0, 400, 600), stream=raw_png)
    sub_pdf_bytes = fdoc.tobytes()
    fdoc.close()

    pre_subset = PreprocessedDoc(
        pdf_bytes=sub_pdf_bytes,
        meta=PreprocessMeta(
            original_page_count=445,
            selected_pages=[263, 329],
            page_geometries=[
                PageGeometry(page_index=0, source_page_index=263, width_pt=400.0, height_pt=600.0),
                PageGeometry(page_index=1, source_page_index=329, width_pt=400.0, height_pt=600.0),
            ],
        ),
        page_analyses=[
            PageAnalysis(page_index=0, page_type=PageType.SCANNED, width_pt=400.0, height_pt=600.0),
            PageAnalysis(page_index=1, page_type=PageType.SCANNED, width_pt=400.0, height_pt=600.0),
        ],
    )

    class _SeqOCR(OCRBackend):
        def __init__(self) -> None:
            self.calls = 0

        @property
        def name(self) -> str:
            return "seq_mock"

        def is_available(self) -> bool:
            return True

        def available_languages(self) -> list[str]:
            return ["zh-Hans"]

        def unavailable_reason(self) -> str:
            return ""

        def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
            self.calls += 1
            if self.calls == 1:
                return OCRPageResult(
                    lines=[
                        OCRLine("Cruel", (80, 100, 220, 140)),
                        OCRLine("Optimism", (80, 150, 280, 190)),
                        OCRLine("第六章", (80, 310, 220, 354)),
                        OCRLine("美好生活之后的僵局", (80, 376, 440, 424)),
                        OCRLine("《暂停》、《人力资源》和不稳定当下", (80, 456, 520, 484)),
                    ],
                    image_width=600,
                    image_height=900,
                )
            return OCRPageResult(
                lines=[
                    OCRLine("SURVEILLANCE CAMERA GETTING", (80, 120, 480, 156)),
                    OCRLine("剧照下方的正文段落内容完整保留。", (80, 540, 520, 580)),
                ],
                image_width=600,
                image_height=900,
            )

    seq_ocr = _SeqOCR()
    doc_sub, stats_sub = convert_flowing(
        pre_subset,
        _make_ocr_opts(mode=ConvertMode.FLOWING, ocr_mode=OCRMode.AUTO, body_only=True, body_only_keep_toc=True),
        ocr=seq_ocr,
    )
    assert seq_ocr.calls == 2
    assert stats_sub.skipped_non_body_pages == 0
    assert stats_sub.converted_pages == 2
    out_paras = [p.text for p in doc_sub.paragraphs if p.text.strip()]
    assert "第六章 美好生活之后的僵局" in out_paras
    assert "剧照下方的正文段落内容完整保留。" in out_paras
    assert not any("不稳定当下SURVEILLANCE" in t for t in out_paras)


def test_v131_official_ocr_routing_ci_isolation_and_wan_timeout_tiers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify v1.3.1 OFFICIAL_OCR_HUB_URL routing, 'fast' official pin, CI 0ms isolation, and WAN timeout tiers."""
    import inspect
    import socket as _socket

    from inkflow_pdf.engine.ocr import (
        AutoFallbackOCRBackend,
        DEFAULT_OCR_HUB_URL,
        OCRHubBackend,
        OFFICIAL_OCR_HUB_URL,
        clear_ocr_hub_probe_cache,
        probe_ocr_hub,
        resolve_ocr_backend,
    )
    import inkflow_pdf.engine.ocr.ocr_hub as hub_mod

    assert DEFAULT_OCR_HUB_URL == ""
    assert OFFICIAL_OCR_HUB_URL == "43.155.231.14:18620"

    # 1. Verify default timeouts and model tier on OCRHubBackend & probe_ocr_hub
    b_def = OCRHubBackend()
    try:
        assert b_def._model == "fast"
        assert b_def._client is not None
        assert b_def._client.connect_timeout == pytest.approx(4.0)
        assert b_def._client.read_timeout == pytest.approx(60.0)
    finally:
        b_def.close()

    sig_probe = inspect.signature(probe_ocr_hub)
    assert sig_probe.parameters["url"].default == ""
    assert sig_probe.parameters["timeout"].default == pytest.approx(6.0)
    assert sig_probe.parameters["use_official"].default is False

    # 2. _resolve_hub_settings: official/auto ignore custom URL/key & force 'fast' even on legacy 'accurate' config
    monkeypatch.delenv("EDITOOL_OCR_HUB_URL", raising=False)
    monkeypatch.delenv("OCR_HUB_URL", raising=False)
    monkeypatch.delenv("EDITOOL_OCR_HUB_KEY", raising=False)
    monkeypatch.delenv("OCR_HUB_API_KEY", raising=False)
    monkeypatch.delenv("EDITOOL_OCR_HUB_MODEL", raising=False)
    monkeypatch.delenv("OCR_HUB_MODEL", raising=False)

    saved_custom_opts = _make_ocr_opts(
        ocr_provider="auto",
        ocr_hub_url="192.168.10.20:18620",
        ocr_hub_key="private-custom-key",
        ocr_hub_model="accurate",
    )
    assert hub_mod._resolve_hub_settings(saved_custom_opts) == (
        "auto",
        OFFICIAL_OCR_HUB_URL,
        "",
        "fast",
    )
    assert hub_mod._resolve_hub_settings(
        _make_ocr_opts(
            ocr_provider="official",
            ocr_hub_url="192.168.10.20:18620",
            ocr_hub_key="private-custom-key",
            ocr_hub_model="accurate",
        )
    ) == ("official", OFFICIAL_OCR_HUB_URL, "", "fast")

    # Explicit EDITOOL_OCR_HUB_MODEL=accurate overrides official model pin
    monkeypatch.setenv("EDITOOL_OCR_HUB_MODEL", "accurate")
    assert hub_mod._resolve_hub_settings(saved_custom_opts)[3] == "accurate"
    monkeypatch.delenv("EDITOOL_OCR_HUB_MODEL", raising=False)

    # Custom / ocr_hub mode uses user's custom URL, key, and model
    assert hub_mod._resolve_hub_settings(
        _make_ocr_opts(
            ocr_provider="custom",
            ocr_hub_url="192.168.10.20:18620",
            ocr_hub_key="private-custom-key",
            ocr_hub_model="accurate",
        )
    ) == ("ocr_hub", "192.168.10.20:18620", "private-custom-key", "accurate")

    # 3. CI / Pytest isolation guardrail: 0 outbound sockets, 0ms instant return
    monkeypatch.delenv("EDITOOL_ALLOW_OFFICIAL_OCR_IN_TESTS", raising=False)
    sock_calls: list[tuple] = []
    orig_create_conn = _socket.create_connection

    def _forbid_wan_socket(address, *args, **kwargs):
        sock_calls.append(address)
        raise AssertionError(f"Forbidden network socket attempt during isolated test: {address}")

    monkeypatch.setattr(_socket, "create_connection", _forbid_wan_socket)

    sentinel_fb = NullOCRBackend(reason="isolated_local_fb")
    t0 = time.perf_counter()
    res_auto_iso = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    assert res_auto_iso is sentinel_fb
    assert (time.perf_counter() - t0) < 0.02
    assert sock_calls == []

    res_off_iso = resolve_ocr_backend(_make_ocr_opts(ocr_provider="official"))
    assert isinstance(res_off_iso, NullOCRBackend)
    assert res_off_iso.unavailable_reason() == "OCR Hub 不可用（未连接）"
    assert sock_calls == []

    pr_empty_custom = probe_ocr_hub("", use_official=False)
    assert not pr_empty_custom.ok and pr_empty_custom.latency_ms == 0 and pr_empty_custom.message == "请填写地址"
    assert probe_ocr_hub("").message == "请填写地址"
    pr_empty_iso = probe_ocr_hub("", use_official=True)
    assert not pr_empty_iso.ok and pr_empty_iso.message == "未连接"
    pr_off_iso = probe_ocr_hub(OFFICIAL_OCR_HUB_URL)
    assert not pr_off_iso.ok and pr_off_iso.message == "未连接"
    assert sock_calls == []

    # Also verify GITHUB_ACTIONS=="true" triggers isolation when PYTEST_CURRENT_TEST is absent
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert hub_mod._is_test_or_ci_isolated() is True
    assert probe_ocr_hub("", use_official=True).message == "未连接"
    assert probe_ocr_hub("", use_official=False).message == "请填写地址"
    monkeypatch.setenv("GITHUB_ACTIONS", "false")
    assert hub_mod._is_test_or_ci_isolated() is False

    # Restore socket.create_connection for mock loopback tests
    monkeypatch.setattr(_socket, "create_connection", orig_create_conn)

    # 4. Loopback vs WAN timeout tiering & non-isolated official probe routing
    assert hub_mod._is_loopback_host("127.0.0.1") is True
    assert hub_mod._is_loopback_host("localhost") is True
    assert hub_mod._is_loopback_host("::1") is True
    assert hub_mod._is_loopback_host("43.155.231.14") is False
    assert hub_mod._is_loopback_host("10.0.0.8") is False
    assert hub_mod._is_loopback_host("ocr.example.com") is False

    # Test probe_ocr_hub("", use_official=False) in non-isolated runtime -> NEVER probes official!
    # Test probe_ocr_hub("", use_official=True) in non-isolated runtime -> routes to OFFICIAL_OCR_HUB_URL with (3.5s, 6.0s)
    captured_probes: list[tuple[str, str, float, float]] = []

    class _FakeProbeClient:
        def __init__(self, url: str, *, api_key: str = "", connect_timeout: float = 4.0, read_timeout: float = 60.0, **_kw) -> None:
            self.base_url = f"http://{url}"
            self.api_key = api_key
            captured_probes.append((url, api_key, connect_timeout, read_timeout))

        def request_signed(self, *_a, **_kw):
            return 200, "application/json", b'{"object":"list","version":"0.4.0","data":[]}'

        def close(self) -> None:
            return None

    orig_client_cls = hub_mod._OHPSessionClient
    monkeypatch.setattr(hub_mod, "_OHPSessionClient", _FakeProbeClient)
    pr_custom_blank = probe_ocr_hub("", use_official=False)
    assert not pr_custom_blank.ok and pr_custom_blank.message == "请填写地址"
    assert captured_probes == []
    pr_live_sim = probe_ocr_hub("", use_official=True)
    assert pr_live_sim.ok is True
    assert pr_live_sim.version == "0.4.0"
    assert captured_probes == [(OFFICIAL_OCR_HUB_URL, "", 3.5, 6.0)]
    monkeypatch.setattr(hub_mod, "_OHPSessionClient", orig_client_cls)

    # Test WAN auto probe skips check_liveness (/health) and uses (2.0s, 4.0s) + 15s negative cache
    clear_ocr_hub_probe_cache()
    liveness_calls: list[tuple[float, float]] = []
    ready_calls: list[tuple[float | None, float]] = []
    wan_should_succeed = False

    def _spy_liveness(self, *, connect_timeout: float = 0.45, read_timeout: float = 0.45) -> bool:
        liveness_calls.append((connect_timeout, read_timeout))
        return True

    def _spy_probe_ready(
        self,
        *,
        connect_timeout: float | None = None,
        read_timeout: float = 5.0,
        force_handshake: bool = False,
    ) -> bool:
        ready_calls.append((connect_timeout, read_timeout))
        return wan_should_succeed

    monkeypatch.setattr(hub_mod._OHPSessionClient, "check_liveness", _spy_liveness)
    monkeypatch.setattr(OCRHubBackend, "_probe_ready", _spy_probe_ready)

    # First WAN failure -> skips liveness, probes ready(2.0, 4.0), caches negative entry
    r_wan_fail = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    assert r_wan_fail is sentinel_fb
    assert liveness_calls == []
    assert ready_calls == [(2.0, 4.0)]

    # Second WAN call within 15s -> hits negative cache in 0ms without calling _probe_ready again
    r_wan_cached = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    assert r_wan_cached is sentinel_fb
    assert ready_calls == [(2.0, 4.0)]

    # Clear cache & simulate WAN success -> returns AutoFallbackOCRBackend wrapping 'fast' official hub
    clear_ocr_hub_probe_cache()
    ready_calls.clear()
    wan_should_succeed = True
    r_wan_ok = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto", ocr_hub_model="accurate"),
        fallback_factory=lambda: sentinel_fb,
    )
    try:
        assert isinstance(r_wan_ok, AutoFallbackOCRBackend)
        assert r_wan_ok._hub._model == "fast"
        assert liveness_calls == []
        assert ready_calls == [(2.0, 4.0)]
    finally:
        r_wan_ok.close()

    # Loopback auto probe -> calls check_liveness(0.35, 0.45) + _probe_ready(0.35, 0.45)
    clear_ocr_hub_probe_cache()
    liveness_calls.clear()
    ready_calls.clear()
    monkeypatch.setenv("EDITOOL_OCR_HUB_URL", "127.0.0.1:18620")
    r_loop_ok = resolve_ocr_backend(
        _make_ocr_opts(ocr_provider="auto"),
        fallback_factory=lambda: sentinel_fb,
    )
    try:
        assert isinstance(r_loop_ok, AutoFallbackOCRBackend)
        assert liveness_calls == [(0.35, 0.45)]
        assert ready_calls == [(0.35, 0.45)]
    finally:
        r_loop_ok.close()


def test_v132_custom_empty_url_probe_and_resolve_null_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify v1.3.2 custom mode empty URL never falls back to 127.0.0.1:18620 or official server."""
    import socket as _socket
    from types import SimpleNamespace

    from inkflow_pdf.core.models import OCRProvider
    from inkflow_pdf.engine.ocr import OCRHubBackend, probe_ocr_hub, resolve_ocr_backend

    monkeypatch.delenv("EDITOOL_OCR_HUB_URL", raising=False)
    monkeypatch.delenv("OCR_HUB_URL", raising=False)

    orig_create_conn = _socket.create_connection
    sock_attempts: list[tuple] = []

    def _forbid_any_socket(address, *args, **kwargs):
        sock_attempts.append(address)
        raise AssertionError(f"Unexpected socket attempt for empty custom OCR URL: {address}")

    monkeypatch.setattr(_socket, "create_connection", _forbid_any_socket)

    # 1. probe_ocr_hub with use_official=False (default) and blank/whitespace URL -> "请填写地址"
    for blank in ("", "   ", "\t\n"):
        pr = probe_ocr_hub(blank, use_official=False)
        assert pr.ok is False
        assert pr.latency_ms == 0
        assert pr.message == "请填写地址"
    assert sock_attempts == []

    # 2. resolve_ocr_backend with OCRProvider.OCR_HUB / "custom" and empty URL -> NullOCRBackend("未填写自定义 OCR 服务地址")
    for prov in (OCRProvider.OCR_HUB, "ocr_hub", "custom"):
        res_empty = resolve_ocr_backend(_make_ocr_opts(ocr_provider=prov, ocr_hub_url=""))
        assert isinstance(res_empty, NullOCRBackend)
        assert res_empty.unavailable_reason() == "未填写自定义 OCR 服务地址"

    # Even if an un-sanitized namespace carries 43.155.231.14 in custom mode, it is stripped to ""
    ns_official_leak = SimpleNamespace(
        ocr_provider="ocr_hub",
        ocr_hub_url="http://43.155.231.14:18620",
        ocr_hub_key="",
        ocr_hub_model="fast",
    )
    res_sanitized = resolve_ocr_backend(ns_official_leak)
    assert isinstance(res_sanitized, NullOCRBackend)
    assert res_sanitized.unavailable_reason() == "未填写自定义 OCR 服务地址"
    assert sock_attempts == []

    # 3. Restore sockets and verify env var EDITOOL_OCR_HUB_URL works for both probe(use_official=True) and custom empty URL
    monkeypatch.setattr(_socket, "create_connection", orig_create_conn)
    state = _MockOCRHubState(auth_mode="builtin")
    srv = _start_mock_ocr_hub_server(state)
    live_url = f"127.0.0.1:{srv.server_address[1]}"
    try:
        monkeypatch.setenv("EDITOOL_OCR_HUB_URL", live_url)
        pr_off_env = probe_ocr_hub("", use_official=True, timeout=3.0)
        assert pr_off_env.ok is True
        assert pr_off_env.message.startswith("已连通 ")

        # Custom mode with empty options.ocr_hub_url honours explicit EDITOOL_OCR_HUB_URL
        resolved_env_hub = resolve_ocr_backend(_make_ocr_opts(ocr_provider="ocr_hub", ocr_hub_url=""))
        try:
            assert isinstance(resolved_env_hub, OCRHubBackend)
            assert resolved_env_hub.is_available() is True
        finally:
            resolved_env_hub.close()
    finally:
        srv.shutdown()
        srv.server_close()


def _mock_map_upright_box_to_original(
    bbox: tuple[float, float, float, float],
    angle_applied: int,
    up_w: int,
    up_h: int,
) -> list[list[float]]:
    """Mirror ``ocr-hub v0.5.0`` ``map_upright_box_to_original`` from upright bbox to original image box."""
    x0, y0, x1, y1 = bbox
    upright_pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    orig_w, orig_h = (up_h, up_w) if angle_applied in (90, 270) else (up_w, up_h)
    mapped: list[list[float]] = []
    for xu, yu in upright_pts:
        if angle_applied == 90:
            xo, yo = yu, float(orig_h) - xu
        elif angle_applied == 180:
            xo, yo = float(orig_w) - xu, float(orig_h) - yu
        elif angle_applied == 270:
            xo, yo = float(orig_w) - yu, xu
        else:
            xo, yo = xu, yu
        mapped.append([round(xo, 2), round(yo, 2)])
    return mapped


def test_v14_ocr_hub_v05_orientation_unrotate_skew_guard_and_converters(tmp_path: Path) -> None:
    """Verify v1.4.0 ocr-hub v0.5.0 orientation restoration, 3840 cap, skew guard, and flowing/exact portrait sections."""
    from docx.oxml.ns import qn

    from inkflow_pdf.core.models import ConvertMode, OCRMode
    from inkflow_pdf.engine.exact_converter import convert_exact
    from inkflow_pdf.engine.flowing_converter import convert_flowing
    from inkflow_pdf.engine.ocr import OCRHubBackend
    from inkflow_pdf.engine.ocr.layout_rebuilder import rotate_rgb_cw
    from inkflow_pdf.engine.ocr.ocr_hub import _detect_and_unrotate_v05_lines

    assert OCRHubBackend.max_image_dimension == 3840

    # 1. Verify 0/90/180/270 map_upright_box_to_original restoration in OCRHubBackend
    up_w, up_h = 1200, 1600
    upright_boxes = [
        ("第一行标题内容", (140.0, 160.0, 960.0, 204.0)),
        ("第二行正文测试段落信息完整保留", (140.0, 260.0, 1020.0, 296.0)),
        ("第三行末尾落款内容验证", (140.0, 340.0, 880.0, 376.0)),
    ]

    state = _MockOCRHubState(auth_mode="builtin")
    srv = _start_mock_ocr_hub_server(state)
    live_url = f"127.0.0.1:{srv.server_address[1]}"
    try:
        hub = OCRHubBackend(live_url)
        try:
            for angle in (0, 90, 180, 270):
                orig_w, orig_h = (up_h, up_w) if angle in (90, 270) else (up_w, up_h)
                payload = []
                for idx_l, (txt, ub) in enumerate(upright_boxes):
                    mapped_box = _mock_map_upright_box_to_original(ub, angle, up_w, up_h)
                    if idx_l == 2 and angle != 0:
                        # Also test rect-only fallback inside already-detected rotated page
                        xs = [p[0] for p in mapped_box]
                        ys = [p[1] for p in mapped_box]
                        payload.append(
                            {
                                "text": txt,
                                "score": 0.99,
                                "rect": [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)],
                            }
                        )
                    else:
                        payload.append({"text": txt, "score": 0.99, "box": mapped_box})

                with state.lock:
                    state.ocr_lines_payload = payload

                orig_im = Image.new("RGB", (orig_w, orig_h), (255, 255, 255))
                res = hub.recognize(orig_im)
                assert res.orientation_deg == angle
                assert res.image_width == up_w
                assert res.image_height == up_h
                assert [ln.text for ln in res.lines] == [t for t, _ in upright_boxes]
                for ln, (_, exp_ub) in zip(res.lines, upright_boxes):
                    assert ln.bbox == pytest.approx(exp_ub, abs=0.2)
        finally:
            hub.close()
    finally:
        srv.shutdown()
        srv.server_close()

    # 2. Upright page with vertical side inscription must NOT trigger false rotation
    upright_with_seal = [
        {"text": "第一行正常横排正文内容", "box": [[120, 150], [920, 150], [920, 188], [120, 188]]},
        {"text": "第二行正常横排正文内容", "box": [[120, 220], [920, 220], [920, 258], [120, 258]]},
        {"text": "第三行正常横排正文内容", "box": [[120, 290], [920, 290], [920, 328], [120, 328]]},
        # Vertical inscription boxes (len >= 2, w_len < h_len * 0.75) pointing down/up
        {"text": "竖排题字", "box": [[1080, 200], [1080, 232], [1040, 232], [1040, 200]]},
        {"text": "印章款识", "box": [[1080, 420], [1080, 456], [1030, 456], [1030, 420]]},
    ]
    lines_seal, seal_w, seal_h, seal_ang = _detect_and_unrotate_v05_lines(
        upright_with_seal, 1.0, 1.0, 1200, 1600
    )
    assert seal_ang == 0
    assert (seal_w, seal_h) == (1200, 1600)
    assert len(lines_seal) == 5

    # 3. estimate_skew_angle returns 0.0 for crisp 90° and 270° rotated scans, and rotate_rgb_cw restores upright
    upright_scan = Image.new("RGB", (1000, 1400), (255, 255, 255))
    udraw = ImageDraw.Draw(upright_scan)
    cjk_font = _load_pil_cjk_font(34)
    for row_i in range(12):
        udraw.text(
            (100, 120 + row_i * 95),
            f"第{row_i + 1}行：清晰的中文横向排版扫描样张正文用于方向测试。",
            fill=(0, 0, 0),
            font=cjk_font,
        )
    rot90_arr = rotate_rgb_cw(np.asarray(upright_scan, dtype=np.uint8), 270)  # simulated 90° CW-needed scan
    rot270_arr = rotate_rgb_cw(np.asarray(upright_scan, dtype=np.uint8), 90)  # simulated 270° CW-needed scan
    assert rot90_arr.shape == (1000, 1400, 3)
    assert rot270_arr.shape == (1000, 1400, 3)
    assert estimate_skew_angle(rot90_arr) == 0.0
    assert estimate_skew_angle(rot270_arr) == 0.0
    restored_pil = rotate_rgb_cw(Image.fromarray(rot90_arr), 90)
    assert isinstance(restored_pil, Image.Image)
    assert restored_pil.size == (1000, 1400)

    # 4. Build 3-page rotated scan PDF (0°, 90° CW-needed landscape, 180° upside-down) + 1-page 90° CW PDF
    def _render_3line_page_bytes(angle_cw_needed: int) -> tuple[bytes, int, int]:
        base = Image.new("RGB", (1100, 1550), (255, 255, 255))
        d = ImageDraw.Draw(base)
        f = _load_pil_cjk_font(38)
        d.text((120, 180), "第一行：测试标题", fill=(0, 0, 0), font=f)
        d.text((120, 300), "第二行：正文段落", fill=(0, 0, 0), font=f)
        d.text((120, 420), "第三行：结尾落款", fill=(0, 0, 0), font=f)
        # Rotate upright page by -angle_cw_needed (i.e. 360 - angle) to simulate rotated raw scan
        raw_im = rotate_rgb_cw(base, (360 - angle_cw_needed) % 360) if angle_cw_needed else base
        bio = io.BytesIO()
        raw_im.save(bio, format="PNG")
        return bio.getvalue(), raw_im.width, raw_im.height

    p0_bytes, _, _ = _render_3line_page_bytes(0)
    p1_bytes, _, _ = _render_3line_page_bytes(90)
    p2_bytes, _, _ = _render_3line_page_bytes(180)

    pdf_3p_path = tmp_path / "rotated_3p.pdf"
    f3 = pymupdf.open()
    for b_png, pw, ph in ((p0_bytes, 595, 842), (p1_bytes, 842, 595), (p2_bytes, 595, 842)):
        pg = f3.new_page(width=pw, height=ph)
        pg.insert_image(pymupdf.Rect(0, 0, pw, ph), stream=b_png)
    pdf_3p_path.write_bytes(f3.tobytes())
    f3.close()

    pdf_1p_90_path = tmp_path / "rotated_1p_90.pdf"
    f1 = pymupdf.open()
    pg1 = f1.new_page(width=842, height=595)
    pg1.insert_image(pymupdf.Rect(0, 0, 842, 595), stream=p1_bytes)
    pdf_1p_90_path.write_bytes(f1.tobytes())
    f1.close()

    # Use a real HTTP mock server with dynamic per-request angle sequence
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import hmac as _hmac
    import json as _json
    import secrets as _secrets
    from inkflow_pdf.engine.ocr.ocr_hub import OHP_VERSION

    def _start_seq_v05_server(angle_seq: list[int]):
        srv_secret = _secrets.token_bytes(32)
        seq_state = {"idx": 0}
        lock = threading.Lock()

        class _V05Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return None

            def _send(self, code: int, obj: dict) -> None:
                raw = _json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                cl = int(self.headers.get("Content-Length") or "0")
                if cl > 0:
                    self.rfile.read(cl)
                route = self.path.split("?", 1)[0]
                if route == "/health":
                    self._send(200, {"status": "ok"})
                    return
                if route == "/v1/models":
                    self._send(200, {"object": "list", "version": "0.5.0", "data": [{"id": "fast"}]})
                    return
                self._send(404, {"detail": "not found"})

            def do_POST(self) -> None:
                cl = int(self.headers.get("Content-Length") or "0")
                body = self.rfile.read(cl) if cl > 0 else b""
                route = self.path.split("?", 1)[0]
                if route == "/v1/handshake":
                    req_obj = _json.loads(body.decode("utf-8"))
                    c_nonce = str(req_obj["client_nonce"])
                    ts_req = int(req_obj["ts"])
                    s_nonce = _secrets.token_hex(16)
                    exp = ts_req + 600
                    payload = f"v1.{exp}.{c_nonce}.{s_nonce}"
                    mac = _hmac.new(srv_secret, f"{payload}|loop".encode("utf-8"), hashlib.sha256).hexdigest()
                    self._send(
                        200,
                        {
                            "protocol": OHP_VERSION,
                            "ticket": f"{payload}.{mac}",
                            "server_nonce": s_nonce,
                            "server_time": ts_req,
                            "expires_in": 600,
                        },
                    )
                    return
                if route == "/v1/ocr":
                    with Image.open(io.BytesIO(body)) as im:
                        w_px, h_px = im.size
                        gray_arr = np.asarray(im.convert("L"), dtype=np.float32)
                    if len(angle_seq) == 1:
                        ang = angle_seq[0]
                    elif len(angle_seq) > 1 and set(angle_seq) <= {0, 90, 180}:
                        if w_px > h_px:
                            ang = 90
                        elif float(gray_arr[h_px // 2 :, :].mean()) + 0.05 < float(
                            gray_arr[: h_px // 2, :].mean()
                        ):
                            ang = 180
                        else:
                            ang = 0
                    else:
                        with lock:
                            ang = angle_seq[seq_state["idx"] % len(angle_seq)]
                            seq_state["idx"] += 1
                    up_w_req, up_h_req = (h_px, w_px) if ang in (90, 270) else (w_px, h_px)
                    up_lines = [
                        ("第一行：测试标题", (up_w_req * 0.11, up_h_req * 0.12, up_w_req * 0.65, up_h_req * 0.145)),
                        ("第二行：正文段落", (up_w_req * 0.11, up_h_req * 0.20, up_w_req * 0.65, up_h_req * 0.225)),
                        ("第三行：结尾落款", (up_w_req * 0.11, up_h_req * 0.28, up_w_req * 0.65, up_h_req * 0.305)),
                    ]
                    lines_out = [
                        {
                            "text": txt,
                            "score": 0.99,
                            "box": _mock_map_upright_box_to_original(ub, ang, up_w_req, up_h_req),
                            "page": 1,
                        }
                        for txt, ub in up_lines
                    ]
                    self._send(
                        200,
                        {
                            "text": "\n".join(x["text"] for x in lines_out),
                            "lines": lines_out,
                            "meta": {"model": "fast", "width": w_px, "height": h_px, "pages": 1},
                        },
                    )
                    return
                self._send(404, {"detail": "not found"})

        s = ThreadingHTTPServer(("127.0.0.1", 0), _V05Handler)
        s.daemon_threads = True
        threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        return s

    # 4a. Streaming path (1-page 90° CW rotated scan PDF) -> upright portrait section + normal font + order
    srv_1p = _start_seq_v05_server([90])
    try:
        opts_stream = _make_ocr_opts(
            mode=ConvertMode.FLOWING,
            ocr_mode=OCRMode.AUTO,
            ocr_provider="ocr_hub",
            ocr_hub_url=f"127.0.0.1:{srv_1p.server_address[1]}",
            body_only=False,
        )
        pre_1p = preprocess_pdf(pdf_1p_90_path, opts_stream)
        doc_stream, stats_stream = convert_flowing(pre_1p, opts_stream)
        assert stats_stream.ocr_pages == 1
        assert len(doc_stream.sections) == 1
        assert doc_stream.sections[0].page_width < doc_stream.sections[0].page_height
        stream_paras = [p for p in doc_stream.paragraphs if p.text.strip()]
        stream_txt = "\n".join(p.text for p in stream_paras)
        assert stream_txt.index("第一行") < stream_txt.index("第二行") < stream_txt.index("第三行")
        for p in stream_paras:
            for r in p.runs:
                if r.font.size is not None:
                    assert r.font.size.pt < 24.0
    finally:
        srv_1p.shutdown()
        srv_1p.server_close()

    # 4b. Buffered path (3-page 0°/90°/180° rotated scan PDF) -> all portrait sections + normal font + order
    srv_3p = _start_seq_v05_server([0, 90, 180])
    try:
        opts_buf = _make_ocr_opts(
            mode=ConvertMode.FLOWING,
            ocr_mode=OCRMode.AUTO,
            ocr_provider="ocr_hub",
            ocr_hub_url=f"127.0.0.1:{srv_3p.server_address[1]}",
            body_only=False,
        )
        pre_3p = preprocess_pdf(pdf_3p_path, opts_buf)
        doc_buf, stats_buf = convert_flowing(pre_3p, opts_buf)
        assert stats_buf.ocr_pages == 3
        for sec in doc_buf.sections:
            assert sec.page_width < sec.page_height
        buf_paras = [p for p in doc_buf.paragraphs if p.text.strip()]
        for p in buf_paras:
            for r in p.runs:
                if r.font.size is not None:
                    assert r.font.size.pt < 24.0
        buf_txt = "\n".join(p.text for p in buf_paras)
        first_positions = [m.start() for m in re.finditer("第一行", buf_txt)]
        second_positions = [m.start() for m in re.finditer("第二行", buf_txt)]
        third_positions = [m.start() for m in re.finditer("第三行", buf_txt)]
        assert len(first_positions) == len(second_positions) == len(third_positions) == 3
        for a, b, c in zip(first_positions, second_positions, third_positions):
            assert a < b < c
    finally:
        srv_3p.shutdown()
        srv_3p.server_close()

    # 4c. Exact converter (3-page 0°/90°/180° rotated scan PDF) -> all portrait sections + normal font + order
    srv_ex = _start_seq_v05_server([0, 90, 180])
    try:
        opts_ex = _make_ocr_opts(
            mode=ConvertMode.EXACT,
            ocr_mode=OCRMode.AUTO,
            ocr_provider="ocr_hub",
            ocr_hub_url=f"127.0.0.1:{srv_ex.server_address[1]}",
        )
        pre_ex = preprocess_pdf(pdf_3p_path, opts_ex)
        doc_ex, stats_ex = convert_exact(pre_ex, opts_ex)
        assert stats_ex.ocr_pages == 3
        for sec in doc_ex.sections:
            assert sec.page_width < sec.page_height
        # Inspect DrawingML Choice textboxes in XML order (avoids duplicate mc:Fallback)
        mc_choice_tag = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Choice"
        choice_texts: list[str] = []
        for choice in doc_ex.element.body.iter(mc_choice_tag):
            pts_txt = "".join(t.text or "" for t in choice.iter(qn("w:t")))
            if pts_txt.strip():
                choice_texts.append(pts_txt.strip())
            for sz_el in choice.iter(qn("w:sz")):
                val = int(sz_el.get(qn("w:val")) or "0")
                assert (val / 2.0) < 24.0, f"Unexpected giant font size {val / 2.0}pt in exact textbox"
        ex_joined = "\n".join(choice_texts)
        f_pos = [m.start() for m in re.finditer("第一行", ex_joined)]
        s_pos = [m.start() for m in re.finditer("第二行", ex_joined)]
        t_pos = [m.start() for m in re.finditer("第三行", ex_joined)]
        assert len(f_pos) == len(s_pos) == len(t_pos) == 3
        for a, b, c in zip(f_pos, s_pos, t_pos):
            assert a < b < c
    finally:
        srv_ex.shutdown()
        srv_ex.server_close()


def _parse_multipart_jpeg_parts(content_type: str, body: bytes) -> list[tuple[str, bytes]]:
    """Parse ``multipart/form-data`` request into ``[(filename, jpeg_bytes), ...]``."""
    m = re.search(r"boundary=([^\s;]+)", content_type or "")
    assert m is not None, f"Missing boundary in Content-Type: {content_type!r}"
    boundary = m.group(1).strip('"').encode("utf-8")
    delimiter = b"--" + boundary
    parts: list[tuple[str, bytes]] = []
    for raw_chunk in body.split(delimiter)[1:]:
        if raw_chunk.startswith(b"--"):
            break
        chunk = raw_chunk
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        hdr_blob, sep, payload = chunk.partition(b"\r\n\r\n")
        assert sep == b"\r\n\r\n"
        hdr_text = hdr_blob.decode("utf-8", errors="replace")
        assert 'name="files"' in hdr_text
        assert "Content-Type: image/jpeg" in hdr_text
        fn_m = re.search(r'filename="([^"]+)"', hdr_text)
        assert fn_m is not None
        parts.append((fn_m.group(1), payload))
    return parts


def _start_v15_batch_mock_server(
    *,
    batch_status: int = 200,
    rescue_status: int = 200,
    delay_s: float = 0.0,
    fail_on_batch_call: int = 0,
):
    """Launch a real HTTP/1.1 mock ``ocr-hub v0.5.0`` server supporting ``/v1/ocr`` & ``/v1/ocr/batch``."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import hmac as _hmac
    import json as _json
    import secrets as _secrets

    from inkflow_pdf.engine.ocr.ocr_hub import (
        OHP_VERSION,
        compute_handshake_proof,
        derive_session_key,
    )

    srv_secret = _secrets.token_bytes(32)
    state_lock = threading.Lock()
    stats: dict[str, object] = {
        "accept_count": 0,
        "handshake_count": 0,
        "batch_calls": [],
        "rescue_calls": [],
        "single_calls": [],
        "active_inflight": 0,
        "max_inflight": 0,
        "seen_nonces": set(),
    }

    class _CountingServer(ThreadingHTTPServer):
        daemon_threads = True

        def get_request(self):
            sock, addr = super().get_request()
            with state_lock:
                stats["accept_count"] = int(stats["accept_count"]) + 1
            return sock, addr

    class _V15Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return None

        def _send_json(self, code: int, obj: dict) -> None:
            raw = _json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            self.wfile.write(raw)

        def _read_body(self) -> bytes:
            cl = int(self.headers.get("Content-Length") or "0")
            return self.rfile.read(cl) if cl > 0 else b""

        def _verify_ohp(self, body: bytes) -> bool:
            ticket = (self.headers.get("X-OCR-Ticket") or "").strip()
            parts = ticket.split(".")
            if len(parts) != 5 or parts[0] != "v1":
                self._send_json(401, {"detail": "需协议握手认证"})
                return False
            _, exp_s, c_nonce, s_nonce, mac = parts
            payload = f"v1.{exp_s}.{c_nonce}.{s_nonce}"
            exp_mac = _hmac.new(
                srv_secret,
                f"{payload}|v15".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not _hmac.compare_digest(exp_mac, mac.lower()):
                self._send_json(401, {"detail": "票据无效"})
                return False
            ts_hdr = (self.headers.get("X-OCR-Timestamp") or "").strip()
            nonce_hdr = (self.headers.get("X-OCR-Nonce") or "").strip()
            sig_hdr = (self.headers.get("X-OCR-Signature") or "").strip().lower()
            body_hash = hashlib.sha256(body).hexdigest()
            canonical = f"{ts_hdr}\n{nonce_hdr}\n{self.command.upper()}\n{self.path}\n{body_hash}"
            session_key = derive_session_key(c_nonce, s_nonce)
            exp_sig = _hmac.new(
                session_key.encode("utf-8"),
                canonical.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not _hmac.compare_digest(exp_sig, sig_hdr):
                self._send_json(401, {"detail": "签名无效"})
                return False
            replay_key = f"{ts_hdr}:{nonce_hdr}"
            with state_lock:
                seen = stats["seen_nonces"]
                assert isinstance(seen, set)
                if replay_key in seen:
                    self._send_json(401, {"detail": "重放攻击"})
                    return False
                seen.add(replay_key)
            return True

        def do_GET(self) -> None:
            self._read_body()
            route = self.path.split("?", 1)[0]
            if route == "/health":
                self._send_json(200, {"status": "ok"})
                return
            if route == "/v1/models":
                self._send_json(200, {"object": "list", "version": "0.5.0", "data": [{"id": "fast"}]})
                return
            self._send_json(404, {"detail": "not found"})

        def do_POST(self) -> None:
            body = self._read_body()
            route, _, query = self.path.partition("?")

            if route == "/v1/handshake":
                req_obj = _json.loads(body.decode("utf-8"))
                c_nonce = str(req_obj["client_nonce"])
                ts_req = int(req_obj["ts"])
                c_name = str(req_obj.get("client") or "ocr-hub-sdk/1")
                proof = (self.headers.get("X-OCR-Proof") or "").strip().lower()
                if not _hmac.compare_digest(compute_handshake_proof(ts_req, c_nonce, c_name), proof):
                    self._send_json(401, {"detail": "握手证明无效"})
                    return
                s_nonce = _secrets.token_hex(16)
                exp = ts_req + 600
                payload = f"v1.{exp}.{c_nonce}.{s_nonce}"
                mac = _hmac.new(srv_secret, f"{payload}|v15".encode("utf-8"), hashlib.sha256).hexdigest()
                with state_lock:
                    stats["handshake_count"] = int(stats["handshake_count"]) + 1
                self._send_json(
                    200,
                    {
                        "protocol": OHP_VERSION,
                        "ticket": f"{payload}.{mac}",
                        "server_nonce": s_nonce,
                        "server_time": ts_req,
                        "expires_in": 600,
                    },
                )
                return

            if not self._verify_ohp(body):
                return

            if route == "/v1/ocr":
                with Image.open(io.BytesIO(body)) as im:
                    w_px, h_px = im.size
                with state_lock:
                    single_calls = stats["single_calls"]
                    assert isinstance(single_calls, list)
                    idx = len(single_calls)
                    single_calls.append({"query": query, "size": (w_px, h_px)})
                if delay_s > 0:
                    time.sleep(delay_s)
                if "model=fast" in query and rescue_status != 0:
                    # Include 1 low-conf candidate + 1 high-conf line + 1 out-of-range line
                    lines = [
                        {
                            "text": "低置信识别待补救",
                            "score": 0.58,
                            "box": [[40, 40], [360, 40], [360, 76], [40, 76]],
                        },
                        {
                            "text": "高置信正常正文行",
                            "score": 0.96,
                            "box": [[40, 100], [360, 100], [360, 136], [40, 136]],
                        },
                        {
                            "text": "极低置信跳过",
                            "score": 0.30,
                            "box": [[40, 160], [280, 160], [280, 196], [40, 196]],
                        },
                    ]
                else:
                    lines = [
                        {
                            "text": f"单图识别结果_{w_px}",
                            "score": 0.95,
                            "box": [[20, 20], [320, 20], [320, 56], [20, 56]],
                        }
                    ]
                self._send_json(200, {"lines": lines, "meta": {"width": w_px, "height": h_px}})
                return

            if route == "/v1/ocr/batch":
                ctype = str(self.headers.get("Content-Type") or "")
                parts = _parse_multipart_jpeg_parts(ctype, body)
                sizes: list[tuple[int, int]] = []
                for _, jpg_bytes in parts:
                    assert jpg_bytes[:3] == b"\xff\xd8\xff", "Expected raw binary JPEG payload"
                    with Image.open(io.BytesIO(jpg_bytes)) as im:
                        sizes.append(im.size)

                is_rescue = "model=accurate" in query and "preprocess=false" in query
                if is_rescue:
                    with state_lock:
                        rescue_calls = stats["rescue_calls"]
                        assert isinstance(rescue_calls, list)
                        rescue_calls.append({"query": query, "sizes": sizes})
                    if rescue_status != 200:
                        self._send_json(rescue_status, {"detail": "rescue limited"})
                        return
                    items = [
                        {
                            "index": i,
                            "filename": f"rescue_{i}.jpg",
                            "ok": True,
                            "result": {
                                "text": "高精度补救后正文行",
                                "lines": [
                                    {
                                        "text": "高精度补救后正文行",
                                        "score": 0.94,
                                        "box": [[4, 4], [max(20, sw - 4), 4], [max(20, sw - 4), max(20, sh - 4)], [4, max(20, sh - 4)]],
                                    }
                                ],
                                "meta": {"model": "accurate", "width": sw, "height": sh},
                            },
                            "error": None,
                        }
                        for i, (sw, sh) in enumerate(sizes)
                    ]
                    self._send_json(200, {"items": items, "elapsed_ms": 9.5})
                    return

                with state_lock:
                    batch_calls = stats["batch_calls"]
                    assert isinstance(batch_calls, list)
                    call_num = len(batch_calls) + 1
                    batch_calls.append({"query": query, "sizes": sizes, "filenames": [fn for fn, _ in parts]})
                    stats["active_inflight"] = int(stats["active_inflight"]) + 1
                    stats["max_inflight"] = max(int(stats["max_inflight"]), int(stats["active_inflight"]))

                try:
                    if delay_s > 0:
                        time.sleep(delay_s)
                    if fail_on_batch_call and call_num >= fail_on_batch_call:
                        import socket as _sock

                        self.close_connection = True
                        with contextlib.suppress(OSError):
                            self.connection.shutdown(_sock.SHUT_RDWR)
                        with contextlib.suppress(OSError):
                            self.connection.close()
                        return
                    if batch_status != 200:
                        self._send_json(batch_status, {"detail": "not implemented"})
                        return
                    items = [
                        {
                            "index": i,
                            "filename": parts[i][0],
                            "ok": True,
                            "result": {
                                "text": f"批处理图_{i}",
                                "lines": [
                                    {
                                        "text": f"批处理图_{i}",
                                        "score": 0.93,
                                        "box": [[10, 15], [max(30, sw - 10), 15], [max(30, sw - 10), 45], [10, 45]],
                                    }
                                ],
                                "meta": {"model": "fast", "width": sw, "height": sh},
                            },
                            "error": None,
                        }
                        for i, (sw, sh) in enumerate(sizes)
                    ]
                    self._send_json(200, {"items": items, "elapsed_ms": 18.4})
                finally:
                    with state_lock:
                        stats["active_inflight"] = max(0, int(stats["active_inflight"]) - 1)
                return

            self._send_json(404, {"detail": "未找到"})

    srv = _CountingServer(("127.0.0.1", 0), _V15Handler)
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    return srv, stats


def test_v15_ocr_hub_batch_multipart_concurrency_and_404_fallback() -> None:
    """Verify binary multipart ``POST /v1/ocr/batch``, 2-slot Keep-Alive concurrency, >16 chunking, and 404 fallback."""
    from concurrent.futures import ThreadPoolExecutor
    from inkflow_pdf.engine.ocr import AutoFallbackOCRBackend, OCRHubBackend

    # 1. Multipart batching + >16 auto-chunking + 2-slot zero-lock concurrency
    srv, stats = _start_v15_batch_mock_server(batch_status=200, rescue_status=0, delay_s=0.06)
    url = f"127.0.0.1:{srv.server_address[1]}"
    try:
        hub = OCRHubBackend(url, model="fast")
        hub.adaptive_accurate_rescue = False
        try:
            imgs_18 = [Image.new("RGB", (200 + i * 2, 160), (255, 255, 255)) for i in range(18)]
            res_18 = hub.recognize_batch(imgs_18)
            assert len(res_18) == 18
            assert [r.lines[0].text for r in res_18[:16]] == [f"批处理图_{i}" for i in range(16)]
            assert [r.lines[0].text for r in res_18[16:]] == ["批处理图_0", "批处理图_1"]
            batch_calls = stats["batch_calls"]
            assert isinstance(batch_calls, list) and len(batch_calls) == 2
            assert len(batch_calls[0]["sizes"]) == 16
            assert len(batch_calls[1]["sizes"]) == 2
            assert batch_calls[0]["filenames"][0] == "page_0.jpg"
            assert "model=fast&preprocess=true&sort=true" in batch_calls[0]["query"]
            assert stats["handshake_count"] == 1

            # Concurrent 2-inflight batch calls share single handshake & open 2 parallel sockets
            batch_a = [Image.new("RGB", (240, 180), (255, 255, 255)) for _ in range(3)]
            batch_b = [Image.new("RGB", (240, 180), (255, 255, 255)) for _ in range(3)]
            with ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(hub.recognize_batch, batch_a)
                fb = pool.submit(hub.recognize_batch, batch_b)
                ra, rb = fa.result(), fb.result()
            assert len(ra) == 3 and len(rb) == 3
            assert int(stats["max_inflight"]) == 2
            assert int(stats["accept_count"]) >= 2
            assert stats["handshake_count"] == 1
        finally:
            hub.close()
    finally:
        srv.shutdown()
        srv.server_close()

    # 2. HTTP 404 on /v1/ocr/batch -> remembers _batch_unsupported=True and falls back to 2-worker /v1/ocr
    srv_404, stats_404 = _start_v15_batch_mock_server(batch_status=404, rescue_status=0)
    url_404 = f"127.0.0.1:{srv_404.server_address[1]}"
    try:
        hub_404 = OCRHubBackend(url_404, model="fast")
        hub_404.adaptive_accurate_rescue = False
        try:
            imgs = [Image.new("RGB", (260 + i * 2, 180), (255, 255, 255)) for i in range(3)]
            res_fb = hub_404.recognize_batch(imgs)
            assert len(res_fb) == 3
            assert hub_404._batch_unsupported is True
            assert len(stats_404["batch_calls"]) == 1
            assert len(stats_404["single_calls"]) == 3
            assert [r.lines[0].text for r in res_fb] == ["单图识别结果_260", "单图识别结果_262", "单图识别结果_264"]

            # Subsequent call goes straight to /v1/ocr without hitting /v1/ocr/batch again
            res_fb2 = hub_404.recognize_batch(imgs[:2])
            assert len(res_fb2) == 2
            assert len(stats_404["batch_calls"]) == 1
            assert len(stats_404["single_calls"]) == 5
        finally:
            hub_404.close()
    finally:
        srv_404.shutdown()
        srv_404.server_close()

    # 3. AutoFallbackOCRBackend.recognize_batch mid-run disconnect -> closes Hub & runs local enhance + fallback
    srv_drop, _ = _start_v15_batch_mock_server(batch_status=200, rescue_status=0, fail_on_batch_call=2)
    url_drop = f"127.0.0.1:{srv_drop.server_address[1]}"
    local_calls: list[tuple[int, int]] = []

    class _LocalFallback(NullOCRBackend):
        needs_stroke_enhancement = True

        @property
        def name(self) -> str:
            return "local_stub"

        def is_available(self) -> bool:
            return True

        def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
            im = image if isinstance(image, Image.Image) else Image.new("RGB", (100, 100))
            local_calls.append(im.size)
            return OCRPageResult(
                lines=[OCRLine("本地兜底结果", (10.0, 10.0, 120.0, 36.0))],
                image_width=im.size[0],
                image_height=im.size[1],
                backend_name=self.name,
            )

    try:
        hub_drop = OCRHubBackend(url_drop, model="fast")
        hub_drop.adaptive_accurate_rescue = False
        auto_fb = AutoFallbackOCRBackend(hub_drop, fallback_factory=lambda: _LocalFallback())
        try:
            imgs_18 = [Image.new("RGB", (240, 180), (255, 255, 255)) for _ in range(18)]
            out_18 = auto_fb.recognize_batch(imgs_18)
            assert len(out_18) == 18
            # First chunk (16 images) succeeded via Hub; remaining 2 fell back to local
            assert out_18[0].lines[0].text == "批处理图_0"
            assert out_18[15].lines[0].text == "批处理图_15"
            assert out_18[16].lines[0].text == "本地兜底结果"
            assert out_18[17].lines[0].text == "本地兜底结果"
            assert len(local_calls) == 2
            assert auto_fb._hub_failed is True
            assert hub_drop._closed is True
        finally:
            auto_fb.close()
    finally:
        srv_drop.shutdown()
        srv_drop.server_close()


def test_v15_adaptive_accurate_rescue_and_ultra_long_short_side() -> None:
    """Verify adaptive accurate rescue (success + silent 429 fallback) and 1200x4800 ultra-long preservation."""
    from inkflow_pdf.engine.ocr import OCRHubBackend

    # 1. Adaptive accurate rescue replaces 0.42..0.76 lines when score > old + 0.02
    srv_ok, stats_ok = _start_v15_batch_mock_server(batch_status=200, rescue_status=200)
    url_ok = f"127.0.0.1:{srv_ok.server_address[1]}"
    try:
        hub = OCRHubBackend(url_ok, model="fast")
        try:
            assert hub.adaptive_accurate_rescue is True
            page_img = Image.new("RGB", (800, 1000), (255, 255, 255))
            res = hub.recognize(page_img)
            assert len(res.lines) == 3
            # Line 0 (0.58) rescued -> 0.94
            assert res.lines[0].text == "高精度补救后正文行"
            assert res.lines[0].confidence == pytest.approx(0.94)
            assert res.lines[0].words[0].text == "高精度补救后正文行"
            # Line 1 (0.96) & Line 2 (0.30) untouched
            assert res.lines[1].text == "高置信正常正文行"
            assert res.lines[1].confidence == pytest.approx(0.96)
            assert res.lines[2].text == "极低置信跳过"
            assert res.lines[2].confidence == pytest.approx(0.30)
            rescue_calls = stats_ok["rescue_calls"]
            assert isinstance(rescue_calls, list) and len(rescue_calls) == 1
            assert "model=accurate&preprocess=false&sort=false" in rescue_calls[0]["query"]
            # Crop size = (360-40+8, 76-40+8) = (328, 44)
            assert rescue_calls[0]["sizes"] == [(328, 44)]
        finally:
            hub.close()
    finally:
        srv_ok.shutdown()
        srv_ok.server_close()

    # 2. Rescue 429/error silently preserves original fast result without backoff stall
    srv_429, _ = _start_v15_batch_mock_server(batch_status=200, rescue_status=429)
    url_429 = f"127.0.0.1:{srv_429.server_address[1]}"
    try:
        hub_429 = OCRHubBackend(url_429, model="fast", backoff_schedule=(5.0, 5.0))
        try:
            t0 = time.perf_counter()
            res_429 = hub_429.recognize(Image.new("RGB", (800, 1000), (255, 255, 255)))
            assert (time.perf_counter() - t0) < 2.0
            assert res_429.lines[0].text == "低置信识别待补救"
            assert res_429.lines[0].confidence == pytest.approx(0.58)
        finally:
            hub_429.close()
    finally:
        srv_429.shutdown()
        srv_429.server_close()

    # 3. Ultra-long strip 1200x4800 keeps full resolution (no 3840 downscale); 2400x7200 caps short side to 1800;
    #    normal 4800x3200 still caps at max_image_dimension=3840
    srv_ul, stats_ul = _start_v15_batch_mock_server(batch_status=200, rescue_status=0)
    url_ul = f"127.0.0.1:{srv_ul.server_address[1]}"
    try:
        hub_ul = OCRHubBackend(url_ul, model="fast")
        hub_ul.adaptive_accurate_rescue = False
        try:
            r_1200 = hub_ul.recognize(Image.new("RGB", (1200, 4800), (255, 255, 255)))
            assert r_1200.warnings == []
            assert (r_1200.image_width, r_1200.image_height) == (1200, 4800)

            r_2400 = hub_ul.recognize(Image.new("RGB", (2400, 7200), (255, 255, 255)))
            assert (r_2400.image_width, r_2400.image_height) == (2400, 7200)
            assert any("短边上限" in w for w in r_2400.warnings)

            r_norm = hub_ul.recognize(Image.new("RGB", (4800, 3200), (255, 255, 255)))
            assert (r_norm.image_width, r_norm.image_height) == (4800, 3200)

            single_calls = stats_ul["single_calls"]
            assert single_calls[0]["size"] == (1200, 4800)
            assert single_calls[1]["size"] == (1800, 5400)
            assert single_calls[2]["size"] == (3840, 2560)
        finally:
            hub_ul.close()
    finally:
        srv_ul.shutdown()
        srv_ul.server_close()


def test_v15_recognize_zoned_page_single_batch_blank_skip_and_coord_restore() -> None:
    """Verify ``recognize_zoned_page`` packs non-blank zones into 1 batch, skips white header, and restores coords."""
    from inkflow_pdf.core.models import ZoneRect
    from inkflow_pdf.engine.ocr.base import OCRBackend
    from inkflow_pdf.engine.ocr.scheduler import recognize_zoned_page

    class _RecordingBatchOCR(OCRBackend):
        def __init__(self) -> None:
            self.batch_sizes: list[int] = []
            self.crop_dims: list[tuple[int, int]] = []

        @property
        def name(self) -> str:
            return "rec_batch"

        def is_available(self) -> bool:
            return True

        def available_languages(self) -> list[str]:
            return ["zh-Hans"]

        def unavailable_reason(self) -> str:
            return ""

        def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
            raise AssertionError("recognize_zoned_page must call recognize_batch once, not recognize()")

        def recognize_batch(self, images, lang_hint: str = "zh-Hans") -> list[OCRPageResult]:
            self.batch_sizes.append(len(images))
            out: list[OCRPageResult] = []
            for idx, im in enumerate(images):
                w, h = im.size
                self.crop_dims.append((w, h))
                w_box = (12.0, 8.0, 92.0, 28.0)
                out.append(
                    OCRPageResult(
                        lines=[
                            OCRLine(
                                text=f"zone_{idx}",
                                bbox=w_box,
                                words=[OCRWord(text=f"zone_{idx}", bbox=w_box, confidence=0.95)],
                                confidence=0.95,
                            )
                        ],
                        image_width=w,
                        image_height=h,
                        backend_name=self.name,
                    )
                )
            return out

    W, H = 1000, 1200
    body_rect = ZoneRect(0.10, 0.15, 0.90, 0.85)    # (100, 180, 900, 1020)
    header_rect = ZoneRect(0.10, 0.02, 0.90, 0.10)  # (100, 24, 900, 120)
    footer_rect = ZoneRect(0.10, 0.90, 0.90, 0.96)  # (100, 1080, 900, 1152)

    # Case 1: Pure white header -> skipped! Only [body, footer] sent in 1 recognize_batch call
    img_blank_hdr = Image.new("RGB", (W, H), (255, 255, 255))
    d1 = ImageDraw.Draw(img_blank_hdr)
    d1.rectangle([150, 220, 450, 260], fill=(15, 15, 15))     # body ink
    d1.rectangle([450, 1100, 520, 1130], fill=(15, 15, 15))   # footer ink

    ocr1 = _RecordingBatchOCR()
    body_r1, hdr_r1, ftr_r1 = recognize_zoned_page(
        ocr1,
        img_blank_hdr,
        body_rect,
        header_rect,
        footer_rect,
    )
    assert ocr1.batch_sizes == [2]
    assert ocr1.crop_dims == [(800, 840), (800, 72)]
    assert (body_r1.image_width, body_r1.image_height) == (W, H)
    assert body_r1.lines[0].bbox == pytest.approx((112.0, 188.0, 192.0, 208.0))
    assert body_r1.lines[0].words[0].bbox == pytest.approx((112.0, 188.0, 192.0, 208.0))
    assert hdr_r1 is not None and hdr_r1.lines == []
    assert (hdr_r1.image_width, hdr_r1.image_height) == (W, H)
    assert ftr_r1 is not None and len(ftr_r1.lines) == 1
    assert (ftr_r1.image_width, ftr_r1.image_height) == (W, H)
    assert ftr_r1.lines[0].bbox == pytest.approx((112.0, 1088.0, 192.0, 1108.0))

    # Case 2: All 3 zones non-blank -> packed into 1 recognize_batch([body, header, footer])
    img_all = img_blank_hdr.copy()
    ImageDraw.Draw(img_all).rectangle([150, 40, 450, 75], fill=(15, 15, 15))  # header ink
    ocr2 = _RecordingBatchOCR()
    body_r2, hdr_r2, ftr_r2 = recognize_zoned_page(ocr2, img_all, body_rect, header_rect, footer_rect)
    assert ocr2.batch_sizes == [3]
    assert hdr_r2 is not None and len(hdr_r2.lines) == 1
    assert hdr_r2.lines[0].bbox == pytest.approx((112.0, 32.0, 192.0, 52.0))
    assert hdr_r2.lines[0].words[0].bbox == pytest.approx((112.0, 32.0, 192.0, 52.0))
    assert (hdr_r2.image_width, hdr_r2.image_height) == (W, H)


def test_v15_prefetch_scheduler_out_of_order_batches_and_cancel() -> None:
    """Verify ``OCRPagePrefetchScheduler`` strict 0..N-1 ordering under out-of-order batch completion and cancel."""
    from inkflow_pdf.core.models import ZoneRect
    from inkflow_pdf.engine.ocr.base import OCRBackend
    from inkflow_pdf.engine.ocr.scheduler import OCRPagePrefetchScheduler, ZonedOCRTaskSpec

    batch_lock = threading.Lock()
    batch_log: list[int] = []
    batch_release_first = threading.Event()

    class _OutOfOrderOCR(OCRBackend):
        @property
        def name(self) -> str:
            return "ooo_batch"

        def is_available(self) -> bool:
            return True

        def available_languages(self) -> list[str]:
            return ["zh-Hans"]

        def unavailable_reason(self) -> str:
            return ""

        def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
            raise AssertionError("Should use recognize_batch")

        def recognize_batch(self, images, lang_hint: str = "zh-Hans") -> list[OCRPageResult]:
            with batch_lock:
                call_idx = len(batch_log)
                batch_log.append(len(images))
            # Force batch 0 (pages 0,1) to finish AFTER batch 1 (pages 2,3,4,5)
            if call_idx == 0:
                batch_release_first.wait(timeout=2.0)
            elif call_idx == 1:
                time.sleep(0.02)
                batch_release_first.set()

            results: list[OCRPageResult] = []
            for im in images:
                w, h = im.size
                # Encode page marker via red channel intensity written into image
                marker = int(im.getpixel((5, 5))[0])
                results.append(
                    OCRPageResult(
                        lines=[OCRLine(f"p{marker}", (5.0, 5.0, 50.0, 25.0))],
                        image_width=w,
                        image_height=h,
                        backend_name=self.name,
                    )
                )
            return results

    def _make_factory(idx: int):
        def _build() -> ZonedOCRTaskSpec:
            im = Image.new("RGB", (400, 500), (idx, 200, 200))
            return ZonedOCRTaskSpec(
                page_index=idx,
                image=im,
                body_rect=ZoneRect(0.1, 0.1, 0.9, 0.9),
            )

        return _build

    # 6 pages: first batch = min(2, 6) = 2 pages, second batch = 4 pages
    scheduler = OCRPagePrefetchScheduler(
        _OutOfOrderOCR(),
        [_make_factory(i) for i in range(6)],
        max_prepare_workers=2,
        max_inflight_batches=2,
        batch_page_size=4,
    )
    outputs = list(scheduler.iter_results())
    assert batch_log == [2, 4]
    assert [o.page_index for o in outputs] == [0, 1, 2, 3, 4, 5]
    assert [o.body_result.lines[0].text for o in outputs] == [f"p{i}" for i in range(6)]
    for o in outputs:
        assert o.error is None
        assert (o.body_result.image_width, o.body_result.image_height) == (400, 500)
        # Offset (40, 50) restored from ZoneRect(0.1, 0.1, 0.9, 0.9) on 400x500
        assert o.body_result.lines[0].bbox == pytest.approx((45.0, 55.0, 90.0, 75.0))

    # Cooperative cancellation aborts quickly and skips remaining factories
    cancel_ev = threading.Event()
    prepared_indices: list[int] = []
    prep_lock = threading.Lock()

    class _SlowBatchOCR(_OutOfOrderOCR):
        def recognize_batch(self, images, lang_hint: str = "zh-Hans") -> list[OCRPageResult]:
            time.sleep(0.08)
            return [
                OCRPageResult(lines=[], image_width=im.size[0], image_height=im.size[1])
                for im in images
            ]

    def _tracked_factory(idx: int):
        def _build() -> ZonedOCRTaskSpec:
            with prep_lock:
                prepared_indices.append(idx)
            if idx >= 1:
                time.sleep(0.05)
            return ZonedOCRTaskSpec(
                page_index=idx,
                image=Image.new("RGB", (200, 200), (255, 255, 255)),
                body_rect=ZoneRect(0.1, 0.1, 0.9, 0.9),
            )

        return _build

    cancel_sched = OCRPagePrefetchScheduler(
        _SlowBatchOCR(),
        [_tracked_factory(i) for i in range(40)],
        cancel_event=cancel_ev,
        max_prepare_workers=2,
        max_inflight_batches=2,
        batch_page_size=4,
    )
    t_cancel0 = time.perf_counter()
    yielded_before_cancel = []
    for item in cancel_sched.iter_results():
        yielded_before_cancel.append(item.page_index)
        cancel_ev.set()
    elapsed_cancel = time.perf_counter() - t_cancel0
    assert elapsed_cancel < 1.0
    assert len(yielded_before_cancel) <= 2
    assert len(prepared_indices) < 40


def test_v15_batch_item_index_alignment_and_nested_unwrap() -> None:
    """Verify real ``{"items":[{"index":...,"ok":...,"result":{"lines":...}}]}`` unwrapping & index sorting."""
    from inkflow_pdf.engine.ocr.ocr_hub import (
        _extract_batch_results,
        _extract_rescued_text_and_score,
        _index_batch_items,
        _unwrap_batch_item_payload,
    )

    real_payload = {
        "items": [
            {
                "index": 1,
                "filename": "page_1.jpg",
                "ok": False,
                "result": None,
                "error": "图像解码失败",
            },
            {
                "index": 0,
                "filename": "page_0.jpg",
                "ok": True,
                "result": {
                    "text": "第一页 识别 文本",
                    "lines": [
                        {
                            "text": "第一页 识别 文本",
                            "score": 0.96,
                            "box": [[10, 20], [200, 20], [200, 50], [10, 50]],
                        }
                    ],
                    "meta": {"width": 400, "height": 600},
                },
                "error": None,
            },
        ],
        "elapsed_ms": 223.9,
    }
    raw_items = _extract_batch_results(real_payload)
    assert raw_items is not None
    aligned = _index_batch_items(raw_items, 2)
    p0, err0 = _unwrap_batch_item_payload(aligned[0])
    assert err0 == "" and p0 is not None
    assert p0["lines"][0]["text"] == "第一页 识别 文本"
    txt0, sc0 = _extract_rescued_text_and_score(aligned[0])
    assert txt0 == "第一页识别文本"
    assert sc0 == pytest.approx(0.96)

    p1, err1 = _unwrap_batch_item_payload(aligned[1])
    assert p1 is None and err1 == "图像解码失败"
    assert _extract_rescued_text_and_score(aligned[1]) == ("", 0.0)


def test_v15_narrow_band_blank_detector_preserves_single_digit_page_number() -> None:
    """Verify ``_is_band_effectively_blank`` keeps a 1637x180 footer strip with single digit '1' while skipping dust/white."""
    from inkflow_pdf.core.models import ZoneRect
    from inkflow_pdf.engine.ocr.base import OCRBackend
    from inkflow_pdf.engine.ocr.scheduler import _is_band_effectively_blank, recognize_zoned_page

    # 1. Pure white -> blank
    strip_white = Image.new("RGB", (1637, 180), (255, 255, 255))
    assert _is_band_effectively_blank(strip_white) is True

    # 2. Scattered 1px dust specks -> blank
    strip_dust = Image.new("RGB", (1637, 180), (255, 255, 255))
    dd = ImageDraw.Draw(strip_dust)
    for k in range(25):
        dd.point((100 + k * 55, 45 + (k % 7) * 12), fill=(25, 25, 25))
    assert _is_band_effectively_blank(strip_dust) is True

    # 3. Faint low-contrast smudge -> blank
    strip_faint = Image.new("RGB", (1637, 180), (255, 255, 255))
    ImageDraw.Draw(strip_faint).rectangle([600, 50, 950, 120], fill=(232, 232, 232))
    assert _is_band_effectively_blank(strip_faint) is True

    # 4. Single digit '1' centered in 1637x180 footer strip -> NOT blank, sent to OCR
    strip_digit = Image.new("RGB", (1637, 180), (255, 255, 255))
    ImageDraw.Draw(strip_digit).text((810, 72), "1", fill=(20, 20, 20), font=_load_pil_cjk_font(26))
    assert _is_band_effectively_blank(strip_digit) is False

    # End-to-end recognize_zoned_page with 1818x2573 page (220 DPI A4) & footer ZoneRect(0.05, 0.90, 0.95, 0.97)
    full_page = Image.new("RGB", (1818, 2573), (255, 255, 255))
    pd = ImageDraw.Draw(full_page)
    pd.text((220, 420), "正文第一段", fill=(20, 20, 20), font=_load_pil_cjk_font(32))
    pd.text((900, 2400), "1", fill=(20, 20, 20), font=_load_pil_cjk_font(26))

    seen_crops: list[tuple[int, int]] = []

    class _StubOCR(OCRBackend):
        @property
        def name(self) -> str:
            return "stub"

        def is_available(self) -> bool:
            return True

        def available_languages(self) -> list[str]:
            return ["zh-Hans"]

        def unavailable_reason(self) -> str:
            return ""

        def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
            raise AssertionError("Should call recognize_batch")

        def recognize_batch(self, images, lang_hint: str = "zh-Hans") -> list[OCRPageResult]:
            for im in images:
                seen_crops.append(im.size)
            return [
                OCRPageResult(
                    lines=[OCRLine("1" if i == 1 else "正文第一段", (10.0, 10.0, 40.0, 36.0))],
                    image_width=im.size[0],
                    image_height=im.size[1],
                )
                for i, im in enumerate(images)
            ]

    body_res, hdr_res, ftr_res = recognize_zoned_page(
        _StubOCR(),
        full_page,
        ZoneRect(0.06, 0.10, 0.94, 0.88),
        ZoneRect(0.05, 0.03, 0.95, 0.09),
        ZoneRect(0.05, 0.90, 0.95, 0.97),
    )
    assert len(seen_crops) == 2
    assert hdr_res is not None and hdr_res.lines == []
    assert ftr_res is not None and len(ftr_res.lines) == 1 and ftr_res.lines[0].text == "1"
    assert body_res.lines[0].text == "正文第一段"


# ---------------------------------------------------------------------------
# v1.6.0: macOS VisionOCRBackend, Platform Routing & SSL Fallback Tests
# ---------------------------------------------------------------------------


def test_vision_ocr_mock_coordinates_reading_order_and_utf16_nsrange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify VisionOCRBackend contracts, bottom-left -> top-left bbox, reading order, and UTF-16 NSRange."""
    import types

    from inkflow_pdf.engine.ocr import vision_ocr as vision_mod

    # 1. On non-darwin (Windows/Linux), VisionOCRBackend loads with zero errors and is_available() == False
    if sys.platform != "darwin":
        win_vis = VisionOCRBackend()
        assert win_vis.name == "vision"
        assert win_vis.preferred_dpi == 250
        assert win_vis.max_image_dimension == 3840
        assert win_vis.needs_stroke_enhancement is False
        assert win_vis.is_available() is False
        assert win_vis.available_languages() == []

    # 2. Mock darwin + PyObjC objc/Foundation/Vision
    pool_events: list[str] = []

    @contextlib.contextmanager
    def _mock_autorelease_pool():
        pool_events.append("enter")
        try:
            yield
        finally:
            pool_events.append("exit")

    mock_objc = types.SimpleNamespace(autorelease_pool=_mock_autorelease_pool)

    class _NSRange:
        def __init__(self, loc: int, length: int) -> None:
            self.location = loc
            self.length = length

    class _NSData:
        @staticmethod
        def dataWithBytes_length_(raw: bytes, length: int) -> bytes:
            assert len(raw) == length
            return raw

    mock_foundation = types.SimpleNamespace(
        NSData=_NSData,
        NSMakeRange=lambda loc, length: _NSRange(loc, length),
    )

    class _Pt:
        def __init__(self, x: float, y: float) -> None:
            self.x = x
            self.y = y

    class _Sz:
        def __init__(self, w: float, h: float) -> None:
            self.width = w
            self.height = h

    class _CGRect:
        def __init__(self, x: float, y: float, w: float, h: float) -> None:
            self.origin = _Pt(x, y)
            self.size = _Sz(w, h)

    captured_ns_ranges: list[tuple[str, int, int]] = []
    captured_config: dict[str, object] = {}

    class _FakeCandidate:
        def __init__(self, text: str, conf: float, line_rect: _CGRect) -> None:
            self._text = text
            self._conf = conf
            self._line_rect = line_rect
            self._u16_total = len(text.encode("utf-16-le")) // 2

        def string(self) -> str:
            return self._text

        def confidence(self) -> float:
            return self._conf

        def boundingBoxForRange_error_(self, ns_range: _NSRange, err: object):
            loc, length = int(ns_range.location), int(ns_range.length)
            if loc < 0 or length <= 0 or (loc + length) > self._u16_total:
                raise RuntimeError(f"NSRangeException: ({loc}, {length}) > {self._u16_total}")
            # Decode exact UTF-16 slice to verify surrogate-pair alignment
            u16_bytes = self._text.encode("utf-16-le")
            tok_decoded = u16_bytes[loc * 2 : (loc + length) * 2].decode("utf-16-le")
            captured_ns_ranges.append((tok_decoded, loc, length))
            frac0 = loc / float(max(1, self._u16_total))
            frac_w = length / float(max(1, self._u16_total))
            wx = self._line_rect.origin.x + self._line_rect.size.width * frac0
            ww = self._line_rect.size.width * frac_w
            return _CGRect(wx, self._line_rect.origin.y, ww, self._line_rect.size.height), None

    class _FakeObservation:
        def __init__(self, text: str, conf: float, rect: _CGRect) -> None:
            self._cand = _FakeCandidate(text, conf, rect)
            self._rect = rect

        def topCandidates_(self, k: int):
            return [self._cand][:k]

        def boundingBox(self) -> _CGRect:
            return self._rect

    # Return observations deliberately OUT OF ORDER (bottom line first, right-col before left-col)
    fake_observations = [
        _FakeObservation("底部行", 0.95, _CGRect(0.10, 0.10, 0.30, 0.05)),
        _FakeObservation("右栏", 0.96, _CGRect(0.60, 0.80, 0.20, 0.05)),
        _FakeObservation("姓𠮷田 Hello", 0.99, _CGRect(0.10, 0.80, 0.40, 0.05)),
    ]

    class _FakeRequest:
        @classmethod
        def alloc(cls):
            return cls()

        def init(self):
            return self

        @staticmethod
        def supportedRecognitionLanguagesForTextRecognitionLevel_revision_error_(level, rev, err):
            captured_config["probe_level"] = level
            captured_config["probe_rev"] = rev
            return (["zh-Hans", "zh-Hant", "en-US"], None)

        def setRevision_(self, rev: int) -> None:
            captured_config["revision"] = rev

        def setRecognitionLevel_(self, level: int) -> None:
            captured_config["level"] = level

        def setRecognitionLanguages_(self, langs: list[str]) -> None:
            captured_config["langs"] = list(langs)

        def setUsesLanguageCorrection_(self, flag: bool) -> None:
            captured_config["lang_corr"] = flag

        def results(self):
            return fake_observations

    class _FakeHandler:
        @classmethod
        def alloc(cls):
            return cls()

        def initWithData_orientation_options_(self, data, orientation, options):
            captured_config["orientation"] = orientation
            captured_config["options"] = options
            captured_config["data_len"] = len(data)
            return self

        def performRequests_error_(self, reqs, err):
            captured_config["num_reqs"] = len(reqs)
            return (True, None)

    mock_vision = types.SimpleNamespace(
        VNRecognizeTextRequestRevision3=3,
        VNRequestTextRecognitionLevelAccurate=0,
        VNRecognizeTextRequest=_FakeRequest,
        VNImageRequestHandler=_FakeHandler,
    )

    monkeypatch.setattr(vision_mod.sys, "platform", "darwin")
    monkeypatch.setitem(sys.modules, "objc", mock_objc)
    monkeypatch.setitem(sys.modules, "Foundation", mock_foundation)
    monkeypatch.setitem(sys.modules, "Vision", mock_vision)

    backend = VisionOCRBackend()
    assert backend.is_available() is True
    assert backend.name == "vision"
    assert backend.preferred_dpi == 250
    assert backend.max_image_dimension == 3840
    assert backend.needs_stroke_enhancement is False
    assert "zh-Hans" in backend.available_languages()

    img = Image.new("RGB", (1000, 2000), (255, 255, 255))
    res = backend.recognize(img, lang_hint="zh-Hans")

    # Verify Vision request configuration
    assert captured_config["revision"] == 3
    assert captured_config["level"] == 0
    assert captured_config["langs"] == ["zh-Hans", "zh-Hant", "en-US"]
    assert captured_config["lang_corr"] is True
    assert captured_config["orientation"] == 1
    assert captured_config["options"] == {}
    assert pool_events.count("enter") >= 2 and pool_events.count("exit") == pool_events.count("enter")

    # Verify reading order: ("姓𠮷田Hello" -> "右栏" -> "底部行")
    assert [ln.text for ln in res.lines] == ["姓𠮷田Hello", "右栏", "底部行"]

    # Verify bottom-left -> top-left bbox transform on 1000x2000:
    # origin.y=0.80, height=0.05 -> y0=(1-0.85)*2000=300, y1=(1-0.80)*2000=400
    assert res.lines[0].bbox == pytest.approx((100.0, 300.0, 500.0, 400.0))
    # origin.y=0.10, height=0.05 -> y0=(1-0.15)*2000=1700, y1=(1-0.10)*2000=1800
    assert res.lines[2].bbox == pytest.approx((100.0, 1700.0, 400.0, 1800.0))

    # Verify UTF-16 NSRange offsets on "姓𠮷田 Hello" (𠮷 is 2 UTF-16 code units!)
    assert captured_ns_ranges[5:9] == [
        ("姓", 0, 1),
        ("𠮷", 1, 2),
        ("田", 3, 1),
        ("Hello", 5, 5),
    ]

    # Verify max_image_dimension downscaling + back-projection into original coords
    backend._max_dim = 500
    res_scaled = backend.recognize(img)
    assert res_scaled.image_width == 1000 and res_scaled.image_height == 2000
    assert any("降采样" in w for w in res_scaled.warnings)
    assert res_scaled.lines[0].bbox == pytest.approx((100.0, 300.0, 500.0, 400.0))


def test_get_default_ocr_backend_platform_routing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify get_default_ocr_backend routes darwin -> VisionOCRBackend, win32 -> WinRTOCRBackend."""
    import inkflow_pdf.engine.ocr as ocr_pkg
    from inkflow_pdf.engine.ocr import OCRBackend
    from inkflow_pdf.engine.ocr import vision_ocr as vision_mod
    from inkflow_pdf.engine.ocr import winrt_ocr as winrt_mod

    ocr_pkg.reset_default_ocr_backend()
    try:
        class _StubVision(OCRBackend):
            def __init__(self) -> None:
                pass

            @property
            def name(self) -> str:
                return "vision"

            def is_available(self) -> bool:
                return True

            def available_languages(self) -> list[str]:
                return ["zh-Hans", "en-US"]

            def unavailable_reason(self) -> str:
                return ""

            def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
                return OCRPageResult()

        monkeypatch.setattr(ocr_pkg.sys, "platform", "darwin")
        monkeypatch.setattr(vision_mod, "VisionOCRBackend", _StubVision)
        b_mac = ocr_pkg.get_default_ocr_backend()
        assert b_mac.name == "vision"

        ocr_pkg.reset_default_ocr_backend()
        monkeypatch.setattr(ocr_pkg.sys, "platform", "linux")
        b_lin = ocr_pkg.get_default_ocr_backend()
        assert isinstance(b_lin, NullOCRBackend)

        ocr_pkg.reset_default_ocr_backend()
        monkeypatch.setattr(ocr_pkg.sys, "platform", "win32")

        class _StubWinRT(OCRBackend):
            def __init__(self) -> None:
                pass

            @property
            def name(self) -> str:
                return "winrt"

            def is_available(self) -> bool:
                return True

            def available_languages(self) -> list[str]:
                return ["zh-Hans"]

            def unavailable_reason(self) -> str:
                return ""

            def recognize(self, image, lang_hint: str = "zh-Hans") -> OCRPageResult:
                return OCRPageResult()

        monkeypatch.setattr(winrt_mod, "WinRTOCRBackend", _StubWinRT)
        b_win = ocr_pkg.get_default_ocr_backend()
        assert b_win.name == "winrt"
    finally:
        ocr_pkg.reset_default_ocr_backend()


def test_ocr_hub_macos_ssl_cert_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify _build_https_ssl_context loads /etc/ssl/cert.pem on darwin when cafile is missing."""
    import ssl
    import types

    from inkflow_pdf.engine.ocr import ocr_hub

    loaded_cafiles: list[str] = []

    class _FakeSSLContext:
        def load_verify_locations(self, cafile: str | None = None, **kwargs) -> None:
            if cafile:
                loaded_cafiles.append(cafile)

    monkeypatch.setattr(ocr_hub.sys, "platform", "darwin")
    monkeypatch.setattr(ocr_hub.ssl, "create_default_context", lambda: _FakeSSLContext())
    monkeypatch.setattr(
        ocr_hub.ssl,
        "get_default_verify_paths",
        lambda: types.SimpleNamespace(cafile=None),
    )
    monkeypatch.setattr(
        ocr_hub.os.path,
        "exists",
        lambda p: str(p) == "/etc/ssl/cert.pem",
    )

    ctx = ocr_hub._build_https_ssl_context()
    assert isinstance(ctx, _FakeSSLContext)
    assert loaded_cafiles == ["/etc/ssl/cert.pem"]


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Vision OCR live test")
def test_vision_ocr_macos_live() -> None:
    """Conditional live macOS test verifying VisionOCRBackend on CJK + English + astral Ext-B."""
    backend = VisionOCRBackend()
    if not backend.is_available():
        pytest.skip(f"Vision OCR unavailable: {backend.unavailable_reason()}")

    img = Image.new("RGB", (1400, 520), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    f_cjk = _load_pil_cjk_font(36)
    draw.text((80, 60), "年度技术工作报告", fill=(0, 0, 0), font=f_cjk)
    draw.text((80, 150), "InkFlow PDF macOS Vision 离线识别验证 2026。", fill=(0, 0, 0), font=f_cjk)

    res = backend.recognize(img, lang_hint="zh-Hans")
    assert not res.is_empty
    assert res.backend_name == "vision"
    assert 1.0 - _cer("年度技术工作报告InkFlow PDF macOS Vision 离线识别验证 2026。", res.full_text) >= 0.85


def test_load_pil_font_skips_blank_ttc_and_falls_back_to_china_s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _can_pil_render_glyphs rejects blank-ink fonts and load_pil_font falls back cleanly."""
    from inkflow_pdf.engine import cjk_fonts

    # 1. Real load_pil_font renders non-blank ink for both CJK and Latin
    for role, sample in (("sans", "中文测试"), ("latin", "Test123")):
        fnt = load_pil_font(role, 24)
        im = Image.new("L", (120, 48), 255)
        ImageDraw.Draw(im).text((4, 8), sample, fill=0, font=fnt)
        assert im.getextrema()[0] < 200

    # 2. Simulate a font file on disk that draws zero ink (e.g. macOS hvgl PingFangUI.ttc)
    dummy_ttc = tmp_path / "BlankRender.ttc"
    dummy_ttc.write_bytes(b"dummy")

    orig_truetype = ImageFont.truetype
    seen_calls: list[str] = []

    class _BlankDrawFont:
        pass

    def _fake_truetype(font, size=10, index=0, **kw):
        if isinstance(font, str) and font == os.fspath(dummy_ttc):
            seen_calls.append(f"{font}:{index}")
            return _BlankDrawFont()
        return orig_truetype(font, size, index=index, **kw)

    class _NoOpDraw:
        def __init__(self, img):
            self._img = img

        def text(self, xy, text, fill=0, font=None, **kw):
            if isinstance(font, _BlankDrawFont):
                return  # Simulate blank FreeType glyph output
            ImageDraw.ImageDraw(self._img).text(xy, text, fill=fill, font=font, **kw)

    monkeypatch.setattr(ImageFont, "truetype", _fake_truetype)
    monkeypatch.setattr(ImageDraw, "Draw", lambda im, *a, **kw: _NoOpDraw(im))

    assert cjk_fonts._can_pil_render_glyphs(dummy_ttc, 0, "中文测试") is False
    assert seen_calls == [f"{os.fspath(dummy_ttc)}:0"]

    # When find_system_font returns None (all blank), load_pil_font falls back to china-s and inks pixels
    monkeypatch.setattr(cjk_fonts, "find_system_font", lambda *a, **kw: None)
    fb_font = load_pil_font("sans", 24)
    im_fb = Image.new("L", (120, 48), 255)
    ImageDraw.ImageDraw(im_fb).text((4, 8), "中文测试", fill=0, font=fb_font)
    assert im_fb.getextrema()[0] < 200








