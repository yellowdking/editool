"""Per-page PDF preflight analyzer for InkFlow PDF.

Implements:
- Non-ASCII / space / Emoji / long-path safe loading via Python bytes stream.
- Accurate distinction between missing file, empty file, invalid/truncated PDF,
  User Password (required / wrong), Owner Password (seamless unlock), and DRM.
- Dual-channel GARBLED detection (T08):
  (1) visible_chars >= 10 and (U+FFFD + PUA + cid + control) / visible_chars > 0.03
  (2) non-standard encoding fonts missing /ToUnicode accounting for > 10% of page chars.
- Per-page classification: NATIVE / SCANNED / HYBRID_OCR (Tr=3 + >75% image) /
  GARBLED / VECTOR_TEXT (>3000 short paths without text) / BLANK.
- Geometry & complexity checks: rotation, oversized (>1584pt / 22 in),
  CropBox != MediaBox, dense vector (>3000 drawings).
"""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Any

import pymupdf

from inkflow_pdf.core.models import (
    ConvertMode,
    DocKind,
    ErrorCode,
    FilePreflight,
    PageAnalysis,
    PageType,
    PresetId,
    error_message_zh,
)

logger = logging.getLogger(__name__)

# Threshold constants from architecture blueprint (#20 / #23)
SAMPLE_PAGE_LIMIT = 20
OVERSIZED_THRESHOLD_PT = 1584.0  # 22 inches * 72 pt/in
OVERSIZED_TARGET_PT = 1500.0
DENSE_VECTOR_THRESHOLD = 3000
GARBLED_MIN_VISIBLE_CHARS = 10
GARBLED_BAD_RATIO_THRESHOLD = 0.03
MISSING_TOUNICODE_CHAR_RATIO_THRESHOLD = 0.10
HYBRID_IMAGE_COVERAGE_THRESHOLD = 0.75

# Exclude implicit bitmap decoding during text-only dictionary extraction (250x-1300x speedup on huge images)
FAST_TEXT_DICT_FLAGS: int = int(pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)

# Standard encodings that do not require an explicit /ToUnicode CMap
_STANDARD_SAFE_ENCODINGS = {
    "WinAnsiEncoding",
    "MacRomanEncoding",
    "StandardEncoding",
    "PDFDocEncoding",
    "MacExpertEncoding",
    "UniGB-UCS2-H",
    "UniGB-UCS2-V",
    "UniGB-UTF16-H",
    "UniGB-UTF16-V",
    "UniCNS-UCS2-H",
    "UniCNS-UCS2-V",
    "UniCNS-UTF16-H",
    "UniCNS-UTF16-V",
    "UniJIS-UCS2-H",
    "UniJIS-UCS2-V",
    "UniJIS-UTF16-H",
    "UniJIS-UTF16-V",
    "UniKS-UCS2-H",
    "UniKS-UCS2-V",
    "UniKS-UTF16-H",
    "UniKS-UTF16-V",
}

# Standard PDF Base-14 font prefixes (default to StandardEncoding when /Encoding is omitted)
_BASE14_PREFIXES = (
    "Courier",
    "Helvetica",
    "Times-Roman",
    "Times-Bold",
    "Times-Italic",
    "Times-BoldItalic",
    "Symbol",
    "ZapfDingbats",
)

_CID_TOKEN_RE = re.compile(r"\(cid:\d+\)")
_INVISIBLE_TR_RE = re.compile(rb"(?:^|[\s\[\(\<])3\s+Tr(?=$|[\s/\[\(\<])")
_MUPDF_FATAL_KEYWORDS = (
    "cannot find startxref",
    "broken xref",
    "premature end of file",
    "syntax error",
    "zlib error",
    "cannot repair",
    "truncated",
    "object out of range",
    "invalid xref",
)


def _is_bad_char(ch: str) -> bool:
    """Return True if character is U+FFFD, Private Use Area, non-character, or illegal control char."""
    cp = ord(ch)
    if cp == 0xFFFD:
        return True
    # Private Use Areas (BMP + Planes 15/16)
    if (
        0xE000 <= cp <= 0xF8FF
        or 0xF0000 <= cp <= 0xFFFFD
        or 0x100000 <= cp <= 0x10FFFD
    ):
        return True
    # Non-characters
    if 0xFDD0 <= cp <= 0xFDEF or cp in (0xFFFE, 0xFFFF):
        return True
    # Control chars excluding tab/newline/CR
    if (cp < 0x20 and cp not in (0x09, 0x0A, 0x0D)) or (0x7F <= cp <= 0x9F):
        return True
    return False


def _count_text_health(text: str) -> tuple[int, int]:
    """Return (visible_chars, bad_chars) for a text string, counting (cid:NNN) tokens as bad."""
    if not text:
        return 0, 0
    cid_matches = _CID_TOKEN_RE.findall(text)
    cid_bad = len(cid_matches)
    cleaned = _CID_TOKEN_RE.sub("", text) if cid_bad else text

    visible = 0
    bad = 0
    for ch in cleaned:
        if ch.isspace():
            continue
        visible += 1
        if _is_bad_char(ch):
            bad += 1

    # Each (cid:NNN) token represents one unmapped glyph
    visible += cid_bad
    bad += cid_bad
    return visible, bad


def _is_base14_font(basefont: str) -> bool:
    name = basefont.split("+", 1)[-1].lstrip("/")
    return any(name == p or name.startswith(p + "-") for p in _BASE14_PREFIXES)


def _normalize_font_key(name: str) -> str:
    """Normalize PDF font names across get_fonts() vs get_text('dict') / get_texttrace().

    Handles subset prefixes ('ABCDEF+Font'), whitespace, hyphens, commas, and
    style suffixes ('Regular', 'Bold', 'Italic', 'Normal', 'MT', 'PSMT').
    """
    raw = str(name or "").lstrip("/")
    if "+" in raw:
        raw = raw.split("+", 1)[1]
    cleaned = re.sub(r"[\s\-_,]+", "", raw).lower()
    for suffix in (
        "bolditalic",
        "boldoblique",
        "regular",
        "normal",
        "medium",
        "light",
        "semibold",
        "bold",
        "italic",
        "oblique",
        "psmt",
        "mt",
    ):
        if cleaned.endswith(suffix) and len(cleaned) > len(suffix) + 2:
            cleaned = cleaned[: -len(suffix)]
            break
    return cleaned


_PDF_NAME_HEX_RE = re.compile(r"(?:#([0-9A-Fa-f]{2}))+")


def _unescape_pdf_name(raw: str) -> str:
    """Strip leading '/' and decode PDF ``#XX`` hex escapes (e.g. ``/Microsoft#20YaHei``)."""
    s = str(raw or "").strip().lstrip("/")
    if "#" not in s:
        return s
    return _PDF_NAME_HEX_RE.sub(
        lambda m: bytes.fromhex(m.group(0).replace("#", "")).decode("utf-8", errors="latin1"),
        s,
    )


def _find_missing_tounicode_fonts(doc: pymupdf.Document, page: pymupdf.Page) -> set[str]:
    """Identify fonts on this page lacking /ToUnicode with a non-standard encoding.

    Returns a set of normalized font identifiers (basefont, unprefixed basefont,
    normalized PS key, resource name, descendant CIDFont/FontDescriptor names)
    for matching against PyMuPDF spans & texttrace.
    """
    flagged: set[str] = set()
    try:
        fonts = page.get_fonts(full=True)
    except Exception:
        return flagged

    for font_tuple in fonts:
        if not font_tuple or len(font_tuple) < 6:
            continue
        xref = int(font_tuple[0])
        ftype = str(font_tuple[2] or "")
        basefont = _unescape_pdf_name(str(font_tuple[3] or ""))
        res_name = _unescape_pdf_name(str(font_tuple[4] or ""))
        enc_label = str(font_tuple[5] or "").lstrip("/")

        if xref <= 0:
            continue

        # Check explicit /ToUnicode entry in font dictionary
        try:
            tu_type, tu_val = doc.xref_get_key(xref, "ToUnicode")
            has_tounicode = tu_type != "null" and tu_val != "null"
        except Exception:
            has_tounicode = False

        if has_tounicode:
            continue

        # Inspect /Encoding, /Subtype, and /BaseFont directly from PDF dictionary
        try:
            enc_type, enc_val = doc.xref_get_key(xref, "Encoding")
            sub_type, sub_val = doc.xref_get_key(xref, "Subtype")
            bf_type, bf_val = doc.xref_get_key(xref, "BaseFont")
        except Exception:
            enc_type, enc_val = "null", "null"
            sub_type, sub_val = "null", "null"
            bf_type, bf_val = "null", "null"

        dict_basefont = _unescape_pdf_name(bf_val) if bf_type == "name" else ""
        subtype_name = sub_val.lstrip("/") if sub_type == "name" else ftype
        enc_name = enc_val.lstrip("/") if enc_type == "name" else enc_label

        # Determine if encoding is safely standard without /ToUnicode
        is_standard = False
        if enc_type == "name" and enc_name in _STANDARD_SAFE_ENCODINGS:
            is_standard = True
        elif enc_type == "null" and enc_label in _STANDARD_SAFE_ENCODINGS:
            is_standard = True
        elif enc_type == "null" and _is_base14_font(basefont) and subtype_name in ("Type1", ""):
            is_standard = True
        elif enc_type in ("dict", "xref"):
            # Custom /Encoding dictionary (e.g. with /Differences): inspect if it's purely standard
            # without custom /Differences remapping.
            try:
                enc_obj = doc.xref_object(xref, compressed=False)
                if "/Differences" in enc_obj:
                    is_standard = False
                else:
                    is_standard = False
                    if enc_type == "xref":
                        ref_num = int(enc_val.split()[0])
                        ref_obj = doc.xref_object(ref_num, compressed=False)
                        if "/Differences" not in ref_obj:
                            for std in ("WinAnsiEncoding", "MacRomanEncoding", "StandardEncoding"):
                                if f"/{std}" in ref_obj:
                                    is_standard = True
                                    break
            except Exception:
                is_standard = False

        # Type0 / CIDFont with Identity-H / Identity-V or custom CMap and no /ToUnicode is always risky
        if subtype_name == "Type0" and enc_name not in _STANDARD_SAFE_ENCODINGS:
            is_standard = False

        # Standard simple TrueType/Type1 with WinAnsi/MacRoman/Standard encoding is safe
        if not is_standard:
            collected_names: list[str] = [
                basefont,
                basefont.split("+", 1)[-1],
                dict_basefont,
                dict_basefont.split("+", 1)[-1],
                res_name,
            ]

            fd_xrefs: list[int] = []
            try:
                fd_type, fd_val = doc.xref_get_key(xref, "FontDescriptor")
                if fd_type != "null" and fd_val:
                    for ref_s in re.findall(r"(\d+)\s+\d+\s+R", fd_val):
                        fd_xrefs.append(int(ref_s))
            except Exception:
                pass

            try:
                desc_type, desc_val = doc.xref_get_key(xref, "DescendantFonts")
                desc_refs: list[str] = []
                if desc_type != "null" and desc_val:
                    desc_refs = re.findall(r"(\d+)\s+\d+\s+R", desc_val)
                    if desc_type == "xref" and len(desc_refs) == 1:
                        try:
                            desc_obj = doc.xref_object(int(desc_refs[0]), compressed=False)
                            nested_refs = re.findall(r"(\d+)\s+\d+\s+R", desc_obj or "")
                            if nested_refs:
                                desc_refs = nested_refs
                        except Exception:
                            pass
                for cid_s in desc_refs:
                    cid_xref = int(cid_s)
                    try:
                        c_bf_t, c_bf_v = doc.xref_get_key(cid_xref, "BaseFont")
                        if c_bf_t == "name" and c_bf_v:
                            c_bf = _unescape_pdf_name(c_bf_v)
                            collected_names.extend((c_bf, c_bf.split("+", 1)[-1]))
                        c_fd_t, c_fd_v = doc.xref_get_key(cid_xref, "FontDescriptor")
                        if c_fd_t != "null" and c_fd_v:
                            for ref_s in re.findall(r"(\d+)\s+\d+\s+R", c_fd_v):
                                fd_xrefs.append(int(ref_s))
                    except Exception:
                        continue
            except Exception:
                pass

            seen_fds: set[int] = set()
            for fd_xref in fd_xrefs:
                if fd_xref in seen_fds or fd_xref <= 0:
                    continue
                seen_fds.add(fd_xref)
                try:
                    fn_t, fn_v = doc.xref_get_key(fd_xref, "FontName")
                    if fn_t == "name" and fn_v:
                        fn = _unescape_pdf_name(fn_v)
                        collected_names.extend((fn, fn.split("+", 1)[-1]))
                    ff_t, ff_v = doc.xref_get_key(fd_xref, "FontFamily")
                    if ff_t != "null" and ff_v:
                        ff_raw = ff_v.strip()
                        if ff_raw.startswith("(") and ff_raw.endswith(")"):
                            ff_raw = ff_raw[1:-1]
                        ff = _unescape_pdf_name(ff_raw)
                        if ff:
                            collected_names.extend((ff, ff.split("+", 1)[-1]))
                except Exception:
                    continue

            for raw_key in collected_names:
                if raw_key:
                    flagged.add(raw_key)
                    flagged.add(raw_key.lower())
                    norm = _normalize_font_key(raw_key)
                    if norm:
                        flagged.add(norm)

    return flagged


def _compute_image_coverage(page: pymupdf.Page) -> float:
    """Compute fraction [0.0, 1.0] of the visible page rect covered by embedded images.

    Uses ``page.get_images()`` + ``page.get_image_rects(xref)`` to avoid ``get_image_info(xrefs=True)``
    decompressing/hashing multi-megapixel streams (reduces 48MP T11f from 516ms to 0.1ms).
    """
    rect = page.rect
    page_w = float(rect.width)
    page_h = float(rect.height)
    if page_w <= 0.0 or page_h <= 0.0:
        return 0.0

    bboxes: list[pymupdf.Rect] = []
    try:
        seen_xrefs: set[int] = set()
        for img_tuple in page.get_images(full=True) or ():
            xref = int(img_tuple[0]) if img_tuple else 0
            if xref <= 0:
                continue
            w_px = int(img_tuple[2] or 0) if len(img_tuple) > 2 else 0
            h_px = int(img_tuple[3] or 0) if len(img_tuple) > 3 else 0
            if w_px * h_px > 2_000_000:
                # Fast CTM-only lookup (<6ms even on 48MP images; avoids display-list decode)
                ir_fast = page.get_image_bbox(img_tuple)
                if not ir_fast.is_infinite and not ir_fast.is_empty:
                    bboxes.append(pymupdf.Rect(ir_fast))
                    continue
            if xref in seen_xrefs:
                continue
            seen_xrefs.add(xref)
            for ir in page.get_image_rects(xref):
                bboxes.append(pymupdf.Rect(ir))
    except Exception:
        bboxes = []

    if not bboxes:
        # Fallback for inline BI..EI images that have no XObject xref (disable hashes/xrefs!)
        try:
            for info in page.get_image_info(hashes=False, xrefs=False) or ():
                bb = info.get("bbox")
                if bb and len(bb) == 4:
                    bboxes.append(pymupdf.Rect(bb))
        except Exception:
            return 0.0

    if not bboxes:
        return 0.0

    # Use a lightweight 50x50 occupancy grid to handle overlapping image tiles accurately
    grid_n = 50
    covered = bytearray(grid_n * grid_n)
    x0_p, y0_p = float(rect.x0), float(rect.y0)

    for raw_r in bboxes:
        r = raw_r & rect
        if r.is_empty or r.width <= 0.5 or r.height <= 0.5:
            continue
        gx0 = max(0, min(grid_n - 1, int((r.x0 - x0_p) / page_w * grid_n)))
        gx1 = max(0, min(grid_n, int((r.x1 - x0_p) / page_w * grid_n + 0.999)))
        gy0 = max(0, min(grid_n - 1, int((r.y0 - y0_p) / page_h * grid_n)))
        gy1 = max(0, min(grid_n, int((r.y1 - y0_p) / page_h * grid_n + 0.999)))
        for gy in range(gy0, gy1):
            row_off = gy * grid_n
            for gx in range(gx0, gx1):
                covered[row_off + gx] = 1

    return round(sum(covered) / float(grid_n * grid_n), 4)


def _detect_invisible_text(doc: pymupdf.Document, page: pymupdf.Page, texttrace: list[dict[str, Any]]) -> bool:
    """Detect Tr=3 invisible text layer (typical of dual-layer OCR PDFs like T07-P3)."""
    # Channel A: PyMuPDF texttrace directly reports render_mode == 3 as type == 3
    invis_chars = 0
    for item in texttrace:
        if item.get("type") == 3:
            chars = item.get("chars") or ()
            invis_chars += sum(1 for c in chars if c and c[0] > 0x20)
    if invis_chars >= 3:
        return True

    # Channel B: Raw PDF content stream / Form XObjects containing '3 Tr'
    try:
        stream = page.read_contents() or b""
        if _INVISIBLE_TR_RE.search(stream):
            return True
    except Exception:
        pass

    try:
        for xobj in page.get_xobjects():
            xref = int(xobj[0])
            if xref > 0:
                xstream = doc.xref_stream(xref) or b""
                if _INVISIBLE_TR_RE.search(xstream):
                    return True
    except Exception:
        pass

    return False


def _count_effective_drawings(page: pymupdf.Page) -> int:
    """Count vector paths / segments on page (catches both separate paths and compound shapes)."""
    try:
        drawings = page.get_drawings()
    except Exception:
        return 0
    if not drawings:
        return 0
    total_items = sum(len(d.get("items") or ()) for d in drawings)
    return max(len(drawings), total_items)


def analyze_page(doc: pymupdf.Document, page_index: int) -> PageAnalysis:
    """Analyze a single PDF page and classify its type, geometry, and health metrics."""
    page = doc.load_page(page_index)
    rect = page.rect
    mb = page.mediabox
    cb = page.cropbox
    rotation = int(page.rotation) % 360

    width_pt = round(float(rect.width), 2)
    height_pt = round(float(rect.height), 2)
    has_crop_diff = (
        abs(float(cb.x0) - float(mb.x0)) > 1.0
        or abs(float(cb.y0) - float(mb.y0)) > 1.0
        or abs(float(cb.x1) - float(mb.x1)) > 1.0
        or abs(float(cb.y1) - float(mb.y1)) > 1.0
    )
    is_oversized = width_pt > OVERSIZED_THRESHOLD_PT or height_pt > OVERSIZED_THRESHOLD_PT
    scale_factor = (
        round(min(OVERSIZED_TARGET_PT / width_pt, OVERSIZED_TARGET_PT / height_pt), 4)
        if is_oversized and width_pt > 0 and height_pt > 0
        else 1.0
    )

    # Extract text clipped to visible page rect (CropBox) without decoding embedded images
    try:
        text_dict = page.get_text("dict", clip=rect, flags=FAST_TEXT_DICT_FLAGS)
    except Exception:
        text_dict = {"blocks": []}

    try:
        texttrace = page.get_texttrace()
    except Exception:
        texttrace = []

    flagged_fonts = _find_missing_tounicode_fonts(doc, page)

    total_chars = 0
    visible_chars = 0
    bad_chars = 0
    missing_tu_chars = 0

    for block in text_dict.get("blocks") or []:
        if block.get("type") != 0:
            continue
        for line in block.get("lines") or []:
            for span in line.get("spans") or []:
                s_text = str(span.get("text") or "")
                if not s_text:
                    continue
                total_chars += len(s_text)
                vis, bad = _count_text_health(s_text)
                visible_chars += vis
                bad_chars += bad

                if flagged_fonts and vis > 0:
                    s_font = str(span.get("font") or "").lstrip("/")
                    s_font_unprefixed = s_font.split("+", 1)[-1]
                    s_font_norm = _normalize_font_key(s_font)
                    if (
                        s_font in flagged_fonts
                        or s_font.lower() in flagged_fonts
                        or s_font_unprefixed in flagged_fonts
                        or s_font_unprefixed.lower() in flagged_fonts
                        or s_font_norm in flagged_fonts
                    ):
                        missing_tu_chars += vis

    # Cross-check texttrace: MuPDF preserves U+FFFD (65533) for unmapped glyphs even when
    # get_text("dict") falls back to raw glyph IDs, and provides exact span font names.
    if texttrace:
        trace_total_vis = 0
        trace_flagged_vis = 0
        trace_bad_vis = 0
        for item in texttrace:
            chars = item.get("chars") or ()
            if not chars:
                continue
            item_font = str(item.get("font") or "").lstrip("/")
            item_font_unp = item_font.split("+", 1)[-1]
            item_font_norm = _normalize_font_key(item_font)
            is_flagged = bool(flagged_fonts) and (
                item_font in flagged_fonts
                or item_font.lower() in flagged_fonts
                or item_font_unp in flagged_fonts
                or item_font_unp.lower() in flagged_fonts
                or item_font_norm in flagged_fonts
            )
            for ch_tuple in chars:
                if not ch_tuple:
                    continue
                cp = int(ch_tuple[0])
                if cp in (0x09, 0x0A, 0x0D, 0x20):
                    continue
                trace_total_vis += 1
                if is_flagged:
                    trace_flagged_vis += 1
                if cp == 0xFFFD or (0 <= cp <= 0x10FFFF and _is_bad_char(chr(cp))):
                    trace_bad_vis += 1

        if trace_total_vis > 0:
            if visible_chars == 0 and trace_total_vis >= 5:
                visible_chars = trace_total_vis
            if trace_bad_vis > bad_chars:
                bad_chars = min(max(visible_chars, trace_total_vis), trace_bad_vis)
            if trace_flagged_vis > missing_tu_chars:
                missing_tu_chars = min(max(visible_chars, trace_total_vis), trace_flagged_vis)

    garbled_ratio = round(bad_chars / float(visible_chars), 4) if visible_chars > 0 else 0.0
    missing_tu_ratio = (
        round(missing_tu_chars / float(visible_chars), 4) if visible_chars > 0 else 0.0
    )
    has_missing_tu_fonts = bool(flagged_fonts) and missing_tu_chars > 0

    image_coverage = _compute_image_coverage(page)
    has_invisible_text = _detect_invisible_text(doc, page, texttrace)
    drawing_count = _count_effective_drawings(page)
    is_dense_vector = drawing_count > DENSE_VECTOR_THRESHOLD

    # Classification priority (strictly adheres to #20 & #23)
    notes: list[str] = []
    channel1_garbled = (
        visible_chars >= GARBLED_MIN_VISIBLE_CHARS
        and garbled_ratio > GARBLED_BAD_RATIO_THRESHOLD
    )
    channel2_garbled = (
        has_missing_tu_fonts
        and missing_tu_ratio > MISSING_TOUNICODE_CHAR_RATIO_THRESHOLD
    )

    if channel1_garbled or channel2_garbled:
        page_type = PageType.GARBLED
        if channel1_garbled:
            notes.append(f"乱码/异常字符占比 {garbled_ratio:.1%}")
        if channel2_garbled:
            notes.append(f"缺失 /ToUnicode 字体字符占比 {missing_tu_ratio:.1%}")
    elif image_coverage > HYBRID_IMAGE_COVERAGE_THRESHOLD and has_invisible_text and visible_chars > 0:
        page_type = PageType.HYBRID_OCR
        notes.append("检测到双层 PDF（Tr=3 隐形文字层 + 大图背景）")
    elif (visible_chars < 15 and image_coverage >= 0.40) or (
        visible_chars < 30 and image_coverage > HYBRID_IMAGE_COVERAGE_THRESHOLD and not has_invisible_text
    ):
        page_type = PageType.SCANNED
        notes.append(f"疑似扫描图片页（图像覆盖率 {image_coverage:.0%}）")
    elif visible_chars < 10 and is_dense_vector and image_coverage < 0.40:
        page_type = PageType.VECTOR_TEXT
        notes.append(f"疑似转曲/密集矢量页（路径数 {drawing_count}）")
    elif visible_chars == 0 and image_coverage < 0.01 and drawing_count < 5:
        page_type = PageType.BLANK
    else:
        page_type = PageType.NATIVE

    if rotation != 0:
        notes.append(f"页面旋转 {rotation}°")
    if has_crop_diff:
        notes.append("CropBox 与 MediaBox 不一致，将严格裁切")
    if is_oversized:
        notes.append(f"超大页 ({width_pt:.0f}x{height_pt:.0f}pt)，将等比缩放至 ≤1500pt")
    if is_dense_vector and page_type != PageType.VECTOR_TEXT:
        notes.append(f"密集矢量区（路径数 {drawing_count}），将启用安全光栅化熔断")

    return PageAnalysis(
        page_index=page_index,
        page_type=page_type,
        width_pt=width_pt,
        height_pt=height_pt,
        rotation=rotation,
        has_crop_diff=has_crop_diff,
        is_oversized=is_oversized,
        scale_factor=scale_factor,
        char_count=total_chars,
        visible_chars=visible_chars,
        garbled_ratio=garbled_ratio,
        has_missing_tounicode_fonts=has_missing_tu_fonts,
        missing_tounicode_char_ratio=missing_tu_ratio,
        image_coverage=image_coverage,
        has_invisible_text=has_invisible_text,
        drawing_count=drawing_count,
        is_dense_vector=is_dense_vector,
        notes=notes,
    )


def _error_preflight(
    pdf_path: str,
    file_size: int,
    error_code: ErrorCode,
    doc_kind: DocKind = DocKind.CORRUPTED,
    *,
    page_count: int = 0,
    is_encrypted: bool = False,
    needs_password: bool = False,
    password_accepted: bool = False,
    detail: str = "",
) -> FilePreflight:
    msg = error_message_zh(error_code)
    if detail:
        msg = f"{msg}（{detail}）"
    return FilePreflight(
        file_path=pdf_path,
        file_size=file_size,
        page_count=page_count,
        doc_kind=doc_kind,
        error_code=error_code,
        error_message=msg,
        is_encrypted=is_encrypted,
        needs_password=needs_password,
        password_accepted=password_accepted,
        warnings=[msg],
    )


def build_preflight_warnings(
    analyses: list[PageAnalysis],
    *,
    rotated_override: int | None = None,
) -> list[str]:
    """Build user-facing Chinese diagnostic warnings from a list of ``PageAnalysis`` records."""
    scanned_pages = sum(1 for a in analyses if a.page_type == PageType.SCANNED)
    garbled_pages = sum(1 for a in analyses if a.page_type == PageType.GARBLED)
    hybrid_ocr_pages = sum(1 for a in analyses if a.page_type == PageType.HYBRID_OCR)
    vector_text_pages = sum(1 for a in analyses if a.page_type == PageType.VECTOR_TEXT)
    rotated_pages = (
        rotated_override
        if rotated_override is not None
        else sum(1 for a in analyses if a.rotation != 0)
    )
    oversized_pages = sum(1 for a in analyses if a.is_oversized)
    dense_vector_pages = sum(1 for a in analyses if a.is_dense_vector)

    warnings: list[str] = []
    if garbled_pages > 0:
        warnings.append(
            f"检测到 {garbled_pages} 页存在缺字库映射(/ToUnicode)或乱码风险，建议启用离线 OCR 识别。"
        )
    if scanned_pages > 0:
        warnings.append(f"检测到 {scanned_pages} 页扫描纯图页，转换时将自动启用离线 OCR。")
    if vector_text_pages > 0:
        warnings.append(f"检测到 {vector_text_pages} 页转曲/纯矢量页，建议启用离线 OCR。")
    if hybrid_ocr_pages > 0:
        warnings.append(f"检测到 {hybrid_ocr_pages} 页双层 OCR 混合页。")
    if oversized_pages > 0:
        warnings.append(f"检测到 {oversized_pages} 页超大尺寸页面（>22 英寸），转换时将自动等比缩放适配 Word。")
    if dense_vector_pages > 0:
        warnings.append(f"检测到 {dense_vector_pages} 页密集矢量图形（>3000 路径），将自动熔断光栅化防卡死。")
    if rotated_pages > 0:
        warnings.append(f"检测到 {rotated_pages} 页旋转页面，转换前将自动正向烘焙。")
    return warnings


def _detect_looks_like_book(
    page_count: int,
    analyses: list[PageAnalysis],
    toc_entries: list[Any],
) -> bool:
    """Heuristically detect whether a PDF looks like a multi-chapter / scanned book.

    Zero extra image decoding: uses only page_count, sampled PageAnalysis geometry/types,
    and the lightweight PDF outline already read by ``analyze_pdf``.
    """
    if page_count < 40 or not analyses:
        return False

    portrait_book_pages = sum(
        1
        for a in analyses
        if a.width_pt > 0.0 and 1.15 <= (a.height_pt / a.width_pt) <= 1.75
    )
    portrait_ratio = portrait_book_pages / float(len(analyses))
    if portrait_ratio < 0.65:
        return False

    non_blank = [a for a in analyses if a.page_type != PageType.BLANK]
    scan_like = sum(
        1
        for a in non_blank
        if a.page_type
        in (PageType.SCANNED, PageType.HYBRID_OCR, PageType.GARBLED, PageType.VECTOR_TEXT)
    )
    scan_ratio = (scan_like / float(len(non_blank))) if non_blank else 0.0

    top_level_toc = sum(
        1
        for entry in toc_entries
        if isinstance(entry, (list, tuple)) and entry and entry[0] == 1
    )
    has_multi_chapter_toc = len(toc_entries) >= 5 or top_level_toc >= 4

    return scan_ratio >= 0.50 or has_multi_chapter_toc


def analyze_pdf(
    pdf_path: str | Path,
    password: str = "",
    full_scan: bool = False,
    header_only: bool = False,
) -> FilePreflight:
    """Inspect a PDF file safely in memory and return structured document & page diagnostics."""
    path_str = str(pdf_path)
    path_obj = Path(pdf_path)

    if not path_obj.exists() or not path_obj.is_file():
        return _error_preflight(path_str, 0, ErrorCode.ERR_FILE_NOT_FOUND)

    try:
        raw_bytes = path_obj.read_bytes()
    except OSError as exc:
        return _error_preflight(path_str, 0, ErrorCode.ERR_INVALID_PDF, detail=str(exc))

    file_size = len(raw_bytes)
    if file_size == 0:
        return _error_preflight(path_str, 0, ErrorCode.ERR_EMPTY_FILE)

    # Fast structural check: valid PDF must contain %PDF- signature near header
    if b"%PDF-" not in raw_bytes[:1024]:
        return _error_preflight(path_str, file_size, ErrorCode.ERR_INVALID_PDF, detail="缺少 PDF 文件头")

    pymupdf.TOOLS.reset_mupdf_warnings()
    doc: pymupdf.Document | None = None
    try:
        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
    except Exception as exc:
        low = str(exc).lower()
        if any(k in low for k in ("drm", "unsupported crypt", "public-key", "pubsec", "security handler")):
            return _error_preflight(
                path_str,
                file_size,
                ErrorCode.ERR_UNSUPPORTED_DRM,
                doc_kind=DocKind.ENCRYPTED,
                is_encrypted=True,
                needs_password=True,
                detail=str(exc),
            )
        return _error_preflight(path_str, file_size, ErrorCode.ERR_INVALID_PDF, detail=str(exc))

    try:
        open_warnings = (pymupdf.TOOLS.mupdf_warnings() or "").lower()
        tail_chunk = raw_bytes[-4096:] if len(raw_bytes) > 4096 else raw_bytes
        has_eof_marker = b"%%EOF" in tail_chunk

        if not doc.is_pdf or doc.page_count <= 0:
            return _error_preflight(path_str, file_size, ErrorCode.ERR_INVALID_PDF, detail="无有效页面")

        # Detect severely truncated PDFs that MuPDF silently attempted to repair
        if not has_eof_marker and any(kw in open_warnings for kw in _MUPDF_FATAL_KEYWORDS):
            return _error_preflight(
                path_str, file_size, ErrorCode.ERR_INVALID_PDF, detail="PDF 数据流被截断或交叉引用损坏"
            )

        page_count = int(doc.page_count)
        has_encrypt_trailer = False
        try:
            enc_k, _ = doc.xref_get_key(-1, "Encrypt")
            has_encrypt_trailer = enc_k != "null"
        except Exception:
            pass
        is_encrypted = bool(
            doc.is_encrypted
            or (doc.metadata or {}).get("encryption")
            or has_encrypt_trailer
        )

        # Encryption handling: Owner-only opens seamlessly (needs_pass == False)
        if doc.needs_pass:
            if not password:
                # Some PDFs report needs_pass until empty string auth is checked
                if doc.authenticate("") == 0:
                    return _error_preflight(
                        path_str,
                        file_size,
                        ErrorCode.ERR_PASSWORD_REQUIRED,
                        doc_kind=DocKind.ENCRYPTED,
                        page_count=page_count,
                        is_encrypted=True,
                        needs_password=True,
                        password_accepted=False,
                    )
            else:
                if doc.authenticate(password) == 0:
                    return _error_preflight(
                        path_str,
                        file_size,
                        ErrorCode.ERR_WRONG_PASSWORD,
                        doc_kind=DocKind.ENCRYPTED,
                        page_count=page_count,
                        is_encrypted=True,
                        needs_password=True,
                        password_accepted=False,
                    )

        # Fast header-only check (validates header, xref/EOF, encryption, password, and page_count)
        if header_only:
            if not has_eof_marker:
                try:
                    pymupdf.TOOLS.reset_mupdf_warnings()
                    _ = doc.load_page(0).read_contents()
                    p0_warn = (pymupdf.TOOLS.mupdf_warnings() or "").lower()
                    if any(kw in p0_warn for kw in _MUPDF_FATAL_KEYWORDS):
                        return _error_preflight(
                            path_str, file_size, ErrorCode.ERR_INVALID_PDF, detail="页面内容流损坏或截断"
                        )
                except Exception as exc:
                    return _error_preflight(
                        path_str, file_size, ErrorCode.ERR_INVALID_PDF, detail=f"第 1 页解析失败: {exc}"
                    )
            return FilePreflight(
                file_path=path_str,
                file_size=file_size,
                page_count=page_count,
                doc_kind=DocKind.NATIVE,
                error_code=ErrorCode.OK,
                error_message="",
                is_encrypted=is_encrypted,
                needs_password=False,
                password_accepted=True,
                is_full_scan=False,
            )

        # Scan pages (first 20 unless full_scan=True)
        scan_count = page_count if full_scan else min(page_count, SAMPLE_PAGE_LIMIT)
        analyses: list[PageAnalysis] = []
        has_forms = False
        has_annotations = False

        # Quick catalog check for AcroForm
        try:
            af_type, _ = doc.xref_get_key(doc.pdf_catalog(), "AcroForm")
            if af_type != "null":
                has_forms = True
        except Exception:
            pass

        for idx in range(scan_count):
            try:
                pymupdf.TOOLS.reset_mupdf_warnings()
                pa = analyze_page(doc, idx)
                page_warn = (pymupdf.TOOLS.mupdf_warnings() or "").lower()
                if not has_eof_marker and any(kw in page_warn for kw in _MUPDF_FATAL_KEYWORDS):
                    return _error_preflight(
                        path_str, file_size, ErrorCode.ERR_INVALID_PDF, detail="页面内容流损坏或截断"
                    )
                analyses.append(pa)

                page = doc.load_page(idx)
                if not has_forms:
                    try:
                        if any(True for _ in (page.widgets() or ())):
                            has_forms = True
                    except Exception:
                        pass
                if not has_annotations:
                    try:
                        for annot in page.annots() or ():
                            subtype = annot.type[1] if annot.type and len(annot.type) > 1 else ""
                            if subtype not in ("Link", "Widget", "Watermark"):
                                has_annotations = True
                                break
                    except Exception:
                        pass
            except Exception as exc:
                return _error_preflight(
                    path_str,
                    file_size,
                    ErrorCode.ERR_INVALID_PDF,
                    detail=f"第 {idx + 1} 页解析失败: {exc}",
                )

        # Check TOC presence
        try:
            toc_entries = doc.get_toc(simple=True) or []
            has_toc = bool(toc_entries)
        except Exception:
            toc_entries = []
            has_toc = False

        # Aggregate counts
        scanned_pages = sum(1 for a in analyses if a.page_type == PageType.SCANNED)
        garbled_pages = sum(1 for a in analyses if a.page_type == PageType.GARBLED)
        native_pages = sum(1 for a in analyses if a.page_type == PageType.NATIVE)
        hybrid_ocr_pages = sum(1 for a in analyses if a.page_type == PageType.HYBRID_OCR)
        vector_text_pages = sum(1 for a in analyses if a.page_type == PageType.VECTOR_TEXT)
        blank_pages = sum(1 for a in analyses if a.page_type == PageType.BLANK)
        rotated_pages = sum(1 for a in analyses if a.rotation != 0)
        oversized_pages = sum(1 for a in analyses if a.is_oversized)
        dense_vector_pages = sum(1 for a in analyses if a.is_dense_vector)
        looks_like_book = _detect_looks_like_book(page_count, analyses, toc_entries)

        # Document-level classification
        non_blank = len(analyses) - blank_pages
        if garbled_pages > 0:
            doc_kind = DocKind.GARBLED
        elif non_blank > 0 and (scanned_pages + vector_text_pages) == non_blank:
            doc_kind = DocKind.SCANNED
        elif (scanned_pages + hybrid_ocr_pages + vector_text_pages) > 0 and (
            native_pages > 0 or hybrid_ocr_pages > 0
        ):
            doc_kind = DocKind.HYBRID
        elif scanned_pages > 0:
            doc_kind = DocKind.SCANNED
        else:
            doc_kind = DocKind.NATIVE

        recommended_preset = (
            PresetId.SCAN
            if doc_kind in (DocKind.SCANNED, DocKind.GARBLED)
            else PresetId.GENERAL
        )

        warnings = build_preflight_warnings(analyses)

        return FilePreflight(
            file_path=path_str,
            file_size=file_size,
            page_count=page_count,
            doc_kind=doc_kind,
            error_code=ErrorCode.OK,
            error_message="",
            is_encrypted=is_encrypted,
            needs_password=False,
            password_accepted=True,
            is_full_scan=bool(full_scan or scan_count >= page_count),
            scanned_pages=scanned_pages,
            garbled_pages=garbled_pages,
            native_pages=native_pages,
            hybrid_ocr_pages=hybrid_ocr_pages,
            vector_text_pages=vector_text_pages,
            blank_pages=blank_pages,
            rotated_pages=rotated_pages,
            oversized_pages=oversized_pages,
            dense_vector_pages=dense_vector_pages,
            has_toc=has_toc,
            has_forms=has_forms,
            has_annotations=has_annotations,
            looks_like_book=looks_like_book,
            recommended_preset=recommended_preset,
            recommended_mode=ConvertMode.FLOWING,
            warnings=warnings,
            page_analyses=analyses,
        )
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
