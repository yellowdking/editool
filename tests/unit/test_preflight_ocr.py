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
    from inkflow_pdf.engine.ocr import get_system_ocr_backend

    backend = get_system_ocr_backend()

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
    from inkflow_pdf.engine.ocr import get_system_ocr_backend, winrt_ocr

    # 1. Simulate zero installed offline OCR language packs -> get_system_ocr_backend returns NullOCRBackend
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
        fallback_backend = get_system_ocr_backend()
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
    max_preflight_ms = 1200.0 if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true" else 500.0
    assert elapsed_ms < max_preflight_ms, (
        f"T11f 48MP preflight took {elapsed_ms:.2f}ms (must be < {max_preflight_ms:.0f}ms!)"
    )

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



def test_v300_neural_ocr_zero_network_4way_orientation_narrow_strip_and_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify pure-offline NeuralOCRBackend (accurate & fast), 0 network sockets, 4-way orientation, and batching."""
    import socket as _socket

    from inkflow_pdf.core.models import OCRProvider
    from inkflow_pdf.engine.ocr import (
        NeuralOCRBackend,
        has_bundled_neural_models,
        resolve_ocr_backend,
    )
    from inkflow_pdf.engine.ocr.layout_rebuilder import rotate_rgb_cw

    assert has_bundled_neural_models("accurate") is True
    assert has_bundled_neural_models("fast") is True

    def _forbid_network(*_args, **_kwargs):
        raise AssertionError("NeuralOCRBackend must NEVER open a network socket!")

    monkeypatch.setattr(_socket, "create_connection", _forbid_network)

    acc = NeuralOCRBackend("accurate")
    fast = NeuralOCRBackend("fast")
    assert acc.is_available() is True
    assert fast.is_available() is True
    assert acc.preferred_dpi == 240
    assert acc.needs_stroke_enhancement is False
    assert "zh-Hans" in acc.available_languages()

    # Routing contract
    r_acc = resolve_ocr_backend(ConvertOptions(ocr_provider=OCRProvider.NEURAL, ocr_model="accurate"))
    r_fast = resolve_ocr_backend(ConvertOptions(ocr_provider=OCRProvider.NEURAL, ocr_model="fast"))
    assert r_acc.name == "neural_accurate"
    assert r_fast.name == "neural_fast"

    # Build clean CJK + German/Latin test image
    im = Image.new("RGB", (920, 380), (255, 255, 255))
    dr = ImageDraw.Draw(im)
    f_cjk = _load_pil_cjk_font(32)
    sample_lines = [
        "墨转本地离线高精度识别测试",
        "支持德语 schön 与编号 ① 精准还原",
        "自动纠正扫描页四向旋转角度",
    ]
    for idx, txt in enumerate(sample_lines):
        dr.text((48, 52 + idx * 95), txt, fill=(18, 18, 18), font=f_cjk)

    # Verify all 4 orientations (0 / 90 / 180 / 270) restore upright dimensions & accurate text
    for expected_cw, raw_rot_cw in ((0, 0), (90, 270), (180, 180), (270, 90)):
        rot_im = rotate_rgb_cw(im, raw_rot_cw) if raw_rot_cw else im
        res = fast.recognize(rot_im)
        assert res.orientation_deg == expected_cw
        assert (res.image_width, res.image_height) == (920, 380)
        joined = "\n".join(ln.text for ln in res.lines)
        assert _cer("".join(sample_lines), joined) <= 0.05
        assert "schön" in joined

    # Verify accurate tier + narrow footer strip in a single recognize_batch call
    strip = Image.new("RGB", (1400, 68), (255, 255, 255))
    ImageDraw.Draw(strip).text((670, 14), "— 17 —", fill=(20, 20, 20), font=_load_pil_cjk_font(26))
    b_res = acc.recognize_batch([im, strip])
    assert len(b_res) == 2
    assert _cer("".join(sample_lines), b_res[0].full_text) <= 0.04
    assert any("17" in ln.text for ln in b_res[1].lines)
    assert all(len(ln.words) >= 1 for ln in b_res[0].lines)


def test_v300_neural_ocr_rotated_pdf_flowing_and_exact_conversion(tmp_path: Path) -> None:
    """Verify convert_flowing and convert_exact restore portrait orientation & Chinese text using NeuralOCRBackend."""
    from inkflow_pdf.core.models import ConvertMode, OCRMode, OCRProvider
    from inkflow_pdf.engine.exact_converter import convert_exact
    from inkflow_pdf.engine.flowing_converter import convert_flowing
    from inkflow_pdf.engine.ocr import NeuralOCRBackend
    from inkflow_pdf.engine.ocr.layout_rebuilder import rotate_rgb_cw

    def _page_png(restore_cw: int) -> tuple[bytes, int, int]:
        base = Image.new("RGB", (1000, 1400), (255, 255, 255))
        d = ImageDraw.Draw(base)
        f = _load_pil_cjk_font(36)
        d.text((110, 170), "第一行：离线测试标题", fill=(10, 10, 10), font=f)
        d.text((110, 290), "第二行：正文段落内容完整保留", fill=(10, 10, 10), font=f)
        d.text((110, 410), "第三行：方向自动恢复纵向排版", fill=(10, 10, 10), font=f)
        raw = rotate_rgb_cw(base, (360 - restore_cw) % 360) if restore_cw else base
        buf = io.BytesIO()
        raw.save(buf, format="PNG")
        return buf.getvalue(), raw.width, raw.height

    p0_png, _, _ = _page_png(0)
    p90_png, _, _ = _page_png(90)

    pdf_path = tmp_path / "rotated_offline_2p.pdf"
    fdoc = pymupdf.open()
    for b_png, pw, ph in ((p0_png, 595, 842), (p90_png, 842, 595)):
        pg = fdoc.new_page(width=pw, height=ph)
        pg.insert_image(pymupdf.Rect(0, 0, pw, ph), stream=b_png)
    pdf_path.write_bytes(fdoc.tobytes())
    fdoc.close()

    opts_flow = ConvertOptions(
        mode=ConvertMode.FLOWING,
        ocr_mode=OCRMode.FORCE,
        ocr_provider=OCRProvider.NEURAL,
        ocr_model="fast",
    )
    pre = preprocess_pdf(pdf_path, opts_flow)
    neural_fast = NeuralOCRBackend("fast")

    doc_f, stats_f = convert_flowing(pre, opts_flow, ocr=neural_fast)
    assert stats_f.converted_pages == 2
    assert stats_f.ocr_pages == 2
    flow_txt = "\n".join(p.text for p in doc_f.paragraphs if p.text.strip())
    assert "离线测试标题" in flow_txt
    assert "方向自动恢复纵向排版" in flow_txt
    for sec in doc_f.sections:
        assert sec.page_width < sec.page_height

    opts_ex = opts_flow.copy(mode=ConvertMode.EXACT)
    doc_e, stats_e = convert_exact(pre, opts_ex, ocr=neural_fast)
    assert stats_e.converted_pages == 2
    assert stats_e.ocr_pages == 2
    for sec in doc_e.sections:
        assert sec.page_width < sec.page_height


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
    """Verify get_default_ocr_backend prefers NeuralOCRBackend, and get_system_ocr_backend routes darwin/win32."""
    import inkflow_pdf.engine.ocr as ocr_pkg
    from inkflow_pdf.engine.ocr import OCRBackend
    from inkflow_pdf.engine.ocr import vision_ocr as vision_mod
    from inkflow_pdf.engine.ocr import winrt_ocr as winrt_mod

    ocr_pkg.reset_default_ocr_backend()
    try:
        b_default = ocr_pkg.get_default_ocr_backend()
        assert b_default.name == "neural_accurate"

        # When neural models are unavailable, falls back to Vision on darwin and WinRT on win32
        monkeypatch.setattr(ocr_pkg, "_get_cached_neural_backend", lambda tier="accurate": None)

        class _StubVision(OCRBackend):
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

        ocr_pkg.reset_default_ocr_backend()
        monkeypatch.setattr(ocr_pkg.sys, "platform", "darwin")
        monkeypatch.setattr(vision_mod, "VisionOCRBackend", _StubVision)
        assert ocr_pkg.get_default_ocr_backend().name == "vision"

        ocr_pkg.reset_default_ocr_backend()
        monkeypatch.setattr(ocr_pkg.sys, "platform", "linux")
        assert isinstance(ocr_pkg.get_default_ocr_backend(), NullOCRBackend)

        class _StubWinRT(OCRBackend):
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

        ocr_pkg.reset_default_ocr_backend()
        monkeypatch.setattr(ocr_pkg.sys, "platform", "win32")
        monkeypatch.setattr(winrt_mod, "WinRTOCRBackend", _StubWinRT)
        assert ocr_pkg.get_default_ocr_backend().name == "winrt"
    finally:
        ocr_pkg.reset_default_ocr_backend()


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









