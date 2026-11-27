"""Flowing-layout PDF-to-Word converter for InkFlow PDF.

Core guarantees:
- Operates strictly on ONE single ``docx.Document()`` instance throughout the
  entire conversion (never copies XML across Document objects, preserving all
  OOXML relationship IDs).
- Per-page intelligent routing:
  * SCANNED / GARBLED / VECTOR_TEXT (when ocr_mode in AUTO/FORCE) or FORCE OCR:
    200-250 DPI RGB render -> cv2 deskew -> WinRT OCR -> rebuild_ocr_page -> write
    into main Document (graceful high-res image fallback with warning if OCR
    unavailable or returns empty; never produces blank pages).
  * HYBRID_OCR: uses clean existing Tr=3 text layer (skipping full-page scan
    wallpaper) under AUTO/OFF, or re-runs OCR under FORCE / garbled text.
  * NATIVE: in-memory PageIR extraction with table_enhancer bbox interception
    (zero duplicate loose-text + table output), cross-page table merging with
    w:tblHeader, XY-Cut multi-column reading order (LIS >= 0.95), rich span
    styling (bold/italic/underline/color/headings/astral CJK 𠮷/𠀀), safe sRGB
    image extraction (Alpha/SMask/CMYK white-compositing, aspect ratio lock),
    and dynamic portrait/landscape section breaks (w:sectPr).
- Single-page exception isolation: parses into in-memory PageIR before mutating
  the main Document, falling back to plain PyMuPDF extraction and finally to a
  rendered page image on error.
- Responsive cooperative cancellation (cancel_event), per-page progress emission,
  and periodic GC/cache cleanup to keep 120-page RSS growth < 100 MB.
"""

from __future__ import annotations

import gc
import io
import logging
import math
import re
import statistics
import threading
import time
from typing import Any, Callable, Sequence

import docx
from docx import Document
from docx.enum.section import WD_ORIENT, WD_SECTION
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Pt, RGBColor, Twips
from PIL import Image
import pdfplumber
import pymupdf

from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    HeaderFooterMode,
    OCRMode,
    PageAnalysis,
    PageType,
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
from inkflow_pdf.engine.ocr.base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    OCRBackend,
    OCRPageResult,
)
from inkflow_pdf.engine.ocr.layout_rebuilder import deskew_image, rebuild_ocr_page
from inkflow_pdf.engine.table_enhancer import (
    MAX_WORD_TABLE_COLS,
    _page_has_table_cues,
    clamp_table_columns,
    detect_and_enhance_tables,
    merge_cross_page_tables,
    release_pdfplumber_caches,
)

logger = logging.getLogger(__name__)

# Maximum embedded image dimension (pixels) to protect Word & RSS on T11f huge images
_MAX_EMBED_IMAGE_PX = 2400

# Illegal XML 1.0 control characters (strictly preserves valid astral Unicode like 𠮷 / 𠀀)
_ILLEGAL_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

_CJK_CLASS = (
    r"[\u3000-\u303F\u3040-\u31FF\u3400-\u4DBF\u4E00-\u9FFF"
    r"\uF900-\uFAFF\uFF00-\uFFEF\U00020000-\U000323AF]"
)
_CJK_FAKE_SPACE_RE = re.compile(rf"(?<={_CJK_CLASS})[ \t]+(?={_CJK_CLASS})")
_LIST_START_RE = re.compile(
    r"^(?:[•●▪■◆◇○►▶\-–—\*]\s+"
    r"|\d{1,3}[.、)）]\s*"
    r"|[（(]\d{1,3}[)）]\s*"
    r"|[一二三四五六七八九十]+[、.．]\s*"
    r"|[（(][一二三四五六七八九十]+[)）]\s*"
    r"|第[一二三四五六七八九十百千0-9]+[章节条款节]\s*)"
)
_HEADING_NUM_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千0-9]+[章节篇部]\b"
    r"|[一二三四五六七八九十]+[、.．]"
    r"|\d+(?:\.\d+){0,2}\s+\S)"
)
_SENTENCE_END_CHARS = set("。！？.!?:：；;…")


class FlowingCancelledError(InterruptedError):
    """Internal sentinel raised when cancel_event triggers during flowing conversion."""


# ---------------------------------------------------------------------------
# Text & Coordinate Utilities
# ---------------------------------------------------------------------------


def _sanitize_xml_text(text: str) -> str:
    if not text:
        return ""
    cleaned = text.replace("\u00a0", " ")
    cleaned = _ILLEGAL_XML_CTRL_RE.sub("", cleaned)
    cleaned = _SURROGATE_RE.sub("", cleaned)
    return cleaned


def _is_cjk_char(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    return (
        0x3000 <= cp <= 0x303F
        or 0x3040 <= cp <= 0x31FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFE30 <= cp <= 0xFE4F
        or 0xFF00 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x323AF
    )


def _has_cjk(text: str) -> bool:
    return any(_is_cjk_char(ch) for ch in text)


def _clean_cjk_spaces(text: str) -> str:
    return _CJK_FAKE_SPACE_RE.sub("", _sanitize_xml_text(text))


def _strip_subset_prefix(font_name: str) -> str:
    if not font_name:
        return ""
    name = font_name.lstrip("/")
    if "+" in name:
        prefix, rest = name.split("+", 1)
        if len(prefix) == 6 and prefix.isalpha():
            return rest
    return name


def _int_color_to_hex(color_val: Any) -> str | None:
    if color_val is None:
        return None
    try:
        ci = int(color_val) & 0xFFFFFF
        return f"{ci:06X}"
    except Exception:
        return None


def _color_luminance(color_val: Any) -> float:
    try:
        ci = int(color_val) & 0xFFFFFF
        r = (ci >> 16) & 0xFF
        g = (ci >> 8) & 0xFF
        b = ci & 0xFF
        return 0.299 * r + 0.587 * g + 0.114 * b
    except Exception:
        return 0.0


def _bbox_area(b: BBox) -> float:
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def _bbox_inter_area(a: BBox, b: BBox) -> float:
    ix0 = max(a[0], b[0])
    iy0 = max(a[1], b[1])
    ix1 = min(a[2], b[2])
    iy1 = min(a[3], b[3])
    return max(0.0, ix1 - ix0) * max(0.0, iy1 - iy0)


def _bbox_iou(a: BBox, b: BBox) -> float:
    inter = _bbox_inter_area(a, b)
    if inter <= 0.0:
        return 0.0
    union = _bbox_area(a) + _bbox_area(b) - inter
    return inter / union if union > 0.0 else 0.0


def _point_in_any_bbox(cx: float, cy: float, bboxes: Sequence[BBox], pad: float = 2.0) -> bool:
    for b in bboxes:
        if (b[0] - pad) <= cx <= (b[2] + pad) and (b[1] - pad) <= cy <= (b[3] + pad):
            return True
    return False


def _merge_two_texts(prev_text: str, next_text: str) -> str:
    """Join wrapped text lines cleanly without introducing CJK fake spaces."""
    a = prev_text.rstrip()
    b = next_text.lstrip()
    if not a:
        return b
    if not b:
        return a
    last_ch = a[-1]
    first_ch = b[0]
    if last_ch == "-" and len(a) >= 2 and a[-2].isascii() and a[-2].isalpha() and first_ch.isascii() and first_ch.islower():
        return a[:-1] + b
    if _is_cjk_char(last_ch) or _is_cjk_char(first_ch):
        return a + b
    return a + " " + b


def _normalize_title_key(text: str) -> str:
    return re.sub(r"\s+", "", text or "").strip().lower()


def _get_page_geometry(
    pre: PreprocessedDoc,
    page_index: int,
    fitz_page: pymupdf.Page | None = None,
) -> PageGeometry:
    if 0 <= page_index < len(pre.meta.page_geometries):
        return pre.meta.page_geometries[page_index]
    if fitz_page is not None:
        r = fitz_page.rect
        return PageGeometry(
            page_index=page_index,
            source_page_index=page_index,
            width_pt=float(r.width),
            height_pt=float(r.height),
            orig_width_pt=float(r.width),
            orig_height_pt=float(r.height),
        )
    return PageGeometry(page_index=page_index, source_page_index=page_index)


def _get_page_analysis(pre: PreprocessedDoc, page_index: int) -> PageAnalysis:
    if 0 <= page_index < len(pre.page_analyses):
        pa = pre.page_analyses[page_index]
        if isinstance(pa, PageAnalysis):
            return pa
    return PageAnalysis(page_index=page_index, page_type=PageType.NATIVE)


def _should_use_ocr(analysis: PageAnalysis, options: ConvertOptions) -> bool:
    """Decide whether a page should go through the offline OCR pipeline."""
    if analysis.page_type == PageType.BLANK:
        return False
    if options.ocr_mode == OCRMode.FORCE:
        return True
    if options.ocr_mode == OCRMode.OFF:
        return False
    # OCRMode.AUTO
    if analysis.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT):
        return True
    if analysis.page_type == PageType.HYBRID_OCR:
        # Use existing clean Tr=3 text layer when healthy; OCR only if garbled or sparse
        if analysis.garbled_ratio > 0.03 or analysis.visible_chars < 15:
            return True
        return False
    return False


def _should_image_fallback_directly(analysis: PageAnalysis, options: ConvertOptions) -> bool:
    """When OCR is OFF on SCANNED/GARBLED/VECTOR_TEXT, embed page image instead of garbled/empty text."""
    if options.ocr_mode != OCRMode.OFF:
        return False
    return analysis.page_type in (PageType.SCANNED, PageType.GARBLED, PageType.VECTOR_TEXT)


# ---------------------------------------------------------------------------
# Safe Image Extraction (Alpha / SMask / CMYK White-Compositing & Resizing)
# ---------------------------------------------------------------------------


def _pil_to_safe_rgb_bytes(img: Image.Image, *, prefer_jpeg: bool = False) -> tuple[bytes, str, int, int]:
    """Composite any alpha onto pure white, convert CMYK/other to RGB, clamp size, encode bytes."""
    work = img
    try:
        if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
            rgba = work.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            work = Image.alpha_composite(white, rgba).convert("RGB")
        elif work.mode != "RGB":
            work = work.convert("RGB")

        w, h = work.size
        max_dim = max(w, h)
        if max_dim > _MAX_EMBED_IMAGE_PX:
            scale = _MAX_EMBED_IMAGE_PX / float(max_dim)
            new_w = max(1, int(round(w * scale)))
            new_h = max(1, int(round(h * scale)))
            work = work.resize((new_w, new_h), Image.Resampling.LANCZOS)
            w, h = work.size

        bio = io.BytesIO()
        if prefer_jpeg and w * h >= 400_000:
            work.save(bio, format="JPEG", quality=90, optimize=True)
            return bio.getvalue(), "image/jpeg", w, h
        work.save(bio, format="PNG", optimize=True)
        return bio.getvalue(), "image/png", w, h
    finally:
        if work is not img:
            try:
                work.close()
            except Exception:
                pass


def _pixmap_to_pil(pix: pymupdf.Pixmap) -> Image.Image:
    """Convert a PyMuPDF Pixmap (including CMYK/Gray/Alpha) safely to PIL Image."""
    target = pix
    created: list[pymupdf.Pixmap] = []
    try:
        # Handle CMYK (4 color components excluding alpha) -> convert to RGB via MuPDF ICC/CS
        n_color = target.n - target.alpha
        if n_color >= 4 or (target.colorspace is not None and target.colorspace.n >= 4):
            rgb = pymupdf.Pixmap(pymupdf.csRGB, target)
            created.append(rgb)
            target = rgb
        elif n_color == 1 and target.alpha == 0:
            rgb = pymupdf.Pixmap(pymupdf.csRGB, target)
            created.append(rgb)
            target = rgb

        mode = "RGBA" if target.alpha else "RGB"
        if target.n == 2 and target.alpha:
            mode = "LA"
        return Image.frombytes(mode, (target.width, target.height), target.samples)
    finally:
        for p in created:
            try:
                del p
            except Exception:
                pass


def _resolve_smask_xref(
    fitz_doc: pymupdf.Document,
    xref: int,
    info: dict[str, Any],
    xref_to_smask: dict[int, int] | None = None,
) -> int:
    """Resolve the /SMask image xref reliably (get_image_info omits smask; get_images & xref dict provide it)."""
    smask = int(info.get("smask") or 0)
    if smask > 0:
        return smask
    if xref > 0 and xref_to_smask:
        sm = xref_to_smask.get(xref, 0)
        if sm > 0:
            return sm
    if xref > 0:
        try:
            ktype, kval = fitz_doc.xref_get_key(xref, "SMask")
            if ktype == "xref":
                return int(str(kval).split()[0])
        except Exception:
            pass
    return 0


def _extract_safe_image_bytes(
    fitz_doc: pymupdf.Document,
    fitz_page: pymupdf.Page,
    info: dict[str, Any],
    img_rect: pymupdf.Rect,
    dpi_raster: int,
    xref_to_smask: dict[int, int] | None = None,
) -> tuple[bytes, str, int, int] | None:
    """Extract an embedded image as guaranteed non-CMYK, white-composited sRGB PNG/JPEG."""
    xref = int(info.get("xref") or 0)
    smask = _resolve_smask_xref(fitz_doc, xref, info, xref_to_smask)
    colorspace_int = int(info.get("colorspace") or 3)
    dpi = max(140, min(260, int(dpi_raster or 200)))

    # If image has SMask, CMYK (colorspace >= 4), or unusual properties, compose cleanly via Pixmap
    if xref > 0:
        try:
            raw_pix = pymupdf.Pixmap(fitz_doc, xref)
            try:
                is_cmyk = (raw_pix.n - raw_pix.alpha) >= 4
                if smask > 0:
                    # Convert base to RGB without alpha first, then combine with SMask
                    base_rgb = (
                        pymupdf.Pixmap(pymupdf.csRGB, raw_pix)
                        if (raw_pix.n != 3 or raw_pix.alpha)
                        else raw_pix
                    )
                    mask_pix = pymupdf.Pixmap(fitz_doc, smask)
                    try:
                        # Ensure single-channel grayscale mask matches base dimensions
                        if mask_pix.n > 1:
                            mask_gray = pymupdf.Pixmap(pymupdf.csGRAY, mask_pix)
                            del mask_pix
                            mask_pix = mask_gray
                        if base_rgb.width == mask_pix.width and base_rgb.height == mask_pix.height:
                            rgba_pix = pymupdf.Pixmap(base_rgb, mask_pix)
                            pil_img = _pixmap_to_pil(rgba_pix)
                            try:
                                return _pil_to_safe_rgb_bytes(pil_img, prefer_jpeg=False)
                            finally:
                                pil_img.close()
                    finally:
                        del mask_pix
                        if base_rgb is not raw_pix:
                            del base_rgb
                elif is_cmyk or raw_pix.alpha or colorspace_int >= 4:
                    pil_img = _pixmap_to_pil(raw_pix)
                    try:
                        return _pil_to_safe_rgb_bytes(pil_img, prefer_jpeg=False)
                    finally:
                        pil_img.close()
                else:
                    # Standard RGB / Grayscale image without SMask
                    pil_img = _pixmap_to_pil(raw_pix)
                    try:
                        ext = str(info.get("ext") or "").lower()
                        return _pil_to_safe_rgb_bytes(pil_img, prefer_jpeg=(ext in ("jpg", "jpeg")))
                    finally:
                        pil_img.close()
            finally:
                del raw_pix
        except Exception as exc:
            logger.debug("Direct xref image extraction fallback (xref=%d): %s", xref, exc)

    # Reliable visual fallback: render clipped page bbox at dpi_raster (handles ICC/CMYK/blend/SMask)
    try:
        pix = fitz_page.get_pixmap(dpi=dpi, clip=img_rect, alpha=False)
        pil_img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        try:
            return _pil_to_safe_rgb_bytes(pil_img, prefer_jpeg=False)
        finally:
            pil_img.close()
    except Exception as exc:
        logger.debug("Clipped image render failed: %s", exc)
        return None


def _render_page_rgb(
    fitz_page: pymupdf.Page,
    dpi: int,
    pdf_bytes: bytes | None = None,
    page_index: int = 0,
) -> Image.Image:
    """Render page upright to RGB PIL Image via PyMuPDF (with pypdfium2 fallback)."""
    clamped_dpi = max(140, min(260, int(dpi or 220)))
    # Clamp zoom so gigantic pages don't allocate huge bitmaps
    max_side_pt = max(float(fitz_page.rect.width), float(fitz_page.rect.height), 1.0)
    est_px = max_side_pt * (clamped_dpi / 72.0)
    if est_px > 3200.0:
        clamped_dpi = max(100, int(clamped_dpi * (3200.0 / est_px)))

    try:
        pix = fitz_page.get_pixmap(dpi=clamped_dpi, alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        return img
    except Exception as exc:
        logger.debug("PyMuPDF page render fallback to pypdfium2 on p%d: %s", page_index, exc)
        if pdf_bytes is not None:
            import pypdfium2 as pdfium

            pdf_doc = pdfium.PdfDocument(pdf_bytes)
            try:
                page = pdf_doc[page_index]
                bitmap = page.render(scale=clamped_dpi / 72.0)
                return bitmap.to_pil().convert("RGB")
            finally:
                pdf_doc.close()
        raise


# ---------------------------------------------------------------------------
# Native Page Parser (In-Memory PageIR + XY-Cut Multi-Column Reading Order)
# ---------------------------------------------------------------------------


def _extract_underline_segments(
    fitz_page: pymupdf.Page,
    table_bboxes: Sequence[BBox],
) -> list[tuple[float, float, float]]:
    """Extract thin horizontal strokes (x0, y, x1) outside tables for underline style detection."""
    segs: list[tuple[float, float, float]] = []
    try:
        drawings = fitz_page.get_drawings()
    except Exception:
        return segs
    for d in drawings:
        if d.get("color") is None and d.get("fill") is None:
            continue
        for item in d.get("items") or ():
            if not item:
                continue
            if item[0] == "l" and len(item) >= 3:
                p1, p2 = item[1], item[2]
                if abs(p2.y - p1.y) <= 1.5 and 6.0 <= abs(p2.x - p1.x) <= 350.0:
                    x0, x1 = min(float(p1.x), float(p2.x)), max(float(p1.x), float(p2.x))
                    y = (float(p1.y) + float(p2.y)) * 0.5
                    if not _point_in_any_bbox((x0 + x1) * 0.5, y, table_bboxes, pad=2.0):
                        segs.append((x0, y, x1))
    return segs


def _span_is_underlined(
    bbox: BBox,
    underline_segs: list[tuple[float, float, float]],
) -> bool:
    if not underline_segs:
        return False
    sx0, sy0, sx1, sy1 = bbox
    sw = max(sx1 - sx0, 1.0)
    for ux0, uy, ux1 in underline_segs:
        if (sy1 - 2.5) <= uy <= (sy1 + 3.0):
            ov = max(0.0, min(sx1, ux1) - max(sx0, ux0))
            if ov / sw >= 0.75:
                return True
    return False


def _extract_native_text_lines(
    fitz_page: pymupdf.Page,
    suppression_bboxes: Sequence[BBox],
    options: ConvertOptions,
    removed_wm_texts: Sequence[str],
    underline_segs: list[tuple[float, float, float]],
) -> list[dict[str, Any]]:
    """Extract visual text lines clipped to page.rect, excluding suppressed tables/H-F/watermarks."""
    rect = fitz_page.rect
    wm_set = {_normalize_title_key(w) for w in removed_wm_texts if w}
    raw_lines: list[dict[str, Any]] = []

    tdict = fitz_page.get_text("dict", clip=rect)
    for blk in tdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or []:
            # Defense-in-depth diagonal watermark check
            dvec = line.get("dir", (1.0, 0.0))
            is_diag = False
            if isinstance(dvec, (list, tuple)) and len(dvec) >= 2:
                angle = abs(math.degrees(math.atan2(float(dvec[1]), float(dvec[0])))) % 180.0
                if 15.0 <= angle <= 75.0 or 105.0 <= angle <= 165.0:
                    is_diag = True
            if options.remove_watermarks and is_diag:
                continue

            kept_spans: list[dict[str, Any]] = []
            for sp in line.get("spans") or []:
                raw_txt = _sanitize_xml_text(str(sp.get("text") or ""))
                if not raw_txt or not raw_txt.strip():
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                sr = pymupdf.Rect(sb) & rect
                if sr.is_empty:
                    continue
                sbbox: BBox = (float(sr.x0), float(sr.y0), float(sr.x1), float(sr.y1))
                cx = (sbbox[0] + sbbox[2]) * 0.5
                cy = (sbbox[1] + sbbox[3]) * 0.5

                # Intercept table & header/footer text BEFORE paragraph reconstruction
                if _point_in_any_bbox(cx, cy, suppression_bboxes, pad=2.0):
                    continue

                # Defense-in-depth tiled watermark check
                if options.remove_watermarks and wm_set:
                    if _normalize_title_key(raw_txt) in wm_set and _color_luminance(sp.get("color")) >= 135.0:
                        continue

                font_name = _strip_subset_prefix(str(sp.get("font") or ""))
                flags = int(sp.get("flags", 0))
                fl = font_name.lower()
                is_bold = bool(flags & 16) or any(
                    k in fl for k in ("bold", "heavy", "black", "demi", "semibold", "msyhbd", "simhei")
                )
                is_italic = bool(flags & 2) or any(k in fl for k in ("italic", "oblique", "slant"))
                fs = round(max(5.0, min(72.0, float(sp.get("size", 10.5) or 10.5))), 1)
                color_hex = _int_color_to_hex(sp.get("color"))
                is_under = _span_is_underlined(sbbox, underline_segs)

                kept_spans.append(
                    {
                        "text": _clean_cjk_spaces(raw_txt),
                        "bbox": sbbox,
                        "font_name": font_name,
                        "font_size_pt": fs,
                        "bold": is_bold,
                        "italic": is_italic,
                        "underline": is_under,
                        "color_hex": color_hex,
                    }
                )

            if not kept_spans:
                continue

            lx0 = min(s["bbox"][0] for s in kept_spans)
            ly0 = min(s["bbox"][1] for s in kept_spans)
            lx1 = max(s["bbox"][2] for s in kept_spans)
            ly1 = max(s["bbox"][3] for s in kept_spans)
            med_fs = round(statistics.median([s["font_size_pt"] for s in kept_spans]), 1)

            raw_lines.append(
                {
                    "bbox": (lx0, ly0, lx1, ly1),
                    "spans": kept_spans,
                    "font_size_pt": med_fs,
                    "h": max(4.0, ly1 - ly0),
                }
            )

    return raw_lines


def _split_line_across_gutter(
    line: dict[str, Any],
    gutter_x: float,
    gutter_tol: float = 2.0,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """If a single PyMuPDF line accidentally merges left & right columns across a gutter, split its spans."""
    left_spans = [s for s in line["spans"] if (s["bbox"][0] + s["bbox"][2]) * 0.5 < gutter_x]
    right_spans = [s for s in line["spans"] if (s["bbox"][0] + s["bbox"][2]) * 0.5 >= gutter_x]
    if not left_spans or not right_spans:
        return None, None
    max_left_x1 = max(s["bbox"][2] for s in left_spans)
    min_right_x0 = min(s["bbox"][0] for s in right_spans)
    # Require a genuine empty gap at gutter_x (wide enough to be a column gutter)
    if (min_right_x0 - max_left_x1) < max(8.0, gutter_tol):
        return None, None

    def _make_sub(sps: list[dict[str, Any]]) -> dict[str, Any]:
        bx0 = min(s["bbox"][0] for s in sps)
        by0 = min(s["bbox"][1] for s in sps)
        bx1 = max(s["bbox"][2] for s in sps)
        by1 = max(s["bbox"][3] for s in sps)
        return {
            "bbox": (bx0, by0, bx1, by1),
            "spans": sps,
            "font_size_pt": round(statistics.median([s["font_size_pt"] for s in sps]), 1),
            "h": max(4.0, by1 - by0),
        }

    return _make_sub(left_spans), _make_sub(right_spans)


def _find_vertical_gutter(
    items: list[dict[str, Any]],
    page_w: float,
    *,
    strict_multi_col: bool = False,
) -> float | None:
    """Detect a clean vertical column gutter X-coordinate inside a horizontal band."""
    text_items = [it for it in items if it["kind"] == "line"]
    min_lines = 4 if not strict_multi_col else 2
    if len(text_items) < min_lines:
        return None

    bx0 = min(it["bbox"][0] for it in items)
    bx1 = max(it["bbox"][2] for it in items)
    bw = bx1 - bx0
    if bw < page_w * 0.48:
        return None

    # Discretize X range [bx0, bx1] at 1pt bins
    bins = max(20, int(math.ceil(bw)))
    occ = [0] * bins
    for it in items:
        ix0 = max(0, min(bins - 1, int(math.floor(it["bbox"][0] - bx0))))
        ix1 = max(ix0 + 1, min(bins, int(math.ceil(it["bbox"][2] - bx0))))
        for i in range(ix0, ix1):
            occ[i] += 1

    # Search central zone [25% .. 75%] of band width for widest zero-occupancy gutter
    z_start = int(bins * 0.25)
    z_end = int(bins * 0.75)
    min_gutter = max(8.0, page_w * 0.015)

    best_gap: tuple[int, int] | None = None
    in_gap = False
    gs = 0
    for i in range(z_start, z_end):
        if occ[i] == 0:
            if not in_gap:
                in_gap = True
                gs = i
        else:
            if in_gap:
                if (i - gs) >= min_gutter and (best_gap is None or (i - gs) > (best_gap[1] - best_gap[0])):
                    best_gap = (gs, i)
                in_gap = False
    if in_gap and (z_end - gs) >= min_gutter:
        if best_gap is None or (z_end - gs) > (best_gap[1] - best_gap[0]):
            best_gap = (gs, z_end)

    if best_gap is None:
        return None

    cut_x = bx0 + (best_gap[0] + best_gap[1]) * 0.5
    left_lines = [it for it in text_items if it["bbox"][2] <= cut_x + 1.0]
    right_lines = [it for it in text_items if it["bbox"][0] >= cut_x - 1.0]
    if len(left_lines) < 2 or len(right_lines) < 2:
        return None

    # Ensure both sides actually span vertical space (not a single left/right header row)
    left_y_span = max(it["bbox"][3] for it in left_lines) - min(it["bbox"][1] for it in left_lines)
    right_y_span = max(it["bbox"][3] for it in right_lines) - min(it["bbox"][1] for it in right_lines)
    if left_y_span < 14.0 or right_y_span < 14.0:
        return None

    return cut_x


def _split_horizontal_bands(items: list[dict[str, Any]], gap_tol: float = 1.0) -> list[list[dict[str, Any]]]:
    """Partition items into non-overlapping top-to-bottom horizontal bands."""
    if not items:
        return []
    ordered = sorted(items, key=lambda it: (it["bbox"][1], it["bbox"][0]))
    bands: list[list[dict[str, Any]]] = [[ordered[0]]]
    curr_max_y = ordered[0]["bbox"][3]

    for it in ordered[1:]:
        if it["bbox"][1] >= curr_max_y + gap_tol:
            bands.append([it])
            curr_max_y = it["bbox"][3]
        else:
            bands[-1].append(it)
            curr_max_y = max(curr_max_y, it["bbox"][3])
    return bands


def _xy_cut_partition(
    items: list[dict[str, Any]],
    page_w: float,
    *,
    strict_multi_col: bool = False,
    depth: int = 0,
) -> list[list[dict[str, Any]]]:
    """Recursive XY-Cut returning ordered leaf partitions (each a single-column reading stream)."""
    if not items:
        return []
    if len(items) == 1 or depth >= 6:
        return [items]

    # Step 1: Try horizontal band cut first (separates full-width titles/abstracts/figures from 2-col body)
    bands = _split_horizontal_bands(items, gap_tol=0.5)
    if len(bands) > 1:
        # Check if ALL consecutive bands share a common vertical gutter (e.g. two columns with aligned rows!)
        # If the whole region ALREADY has a clean vertical gutter AND >= 2 lines per side,
        # cutting vertically BEFORE horizontal bands prevents left-right-left-right row interleaving!
        whole_gutter = _find_vertical_gutter(items, page_w, strict_multi_col=strict_multi_col)
        if whole_gutter is not None:
            left = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 < whole_gutter]
            right = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 >= whole_gutter]
            if left and right:
                return _xy_cut_partition(left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1) + _xy_cut_partition(
                    right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1
                )

        # Otherwise separate into spanning vs columnar horizontal bands!
        # Group consecutive bands that don't cross a shared center gutter so aligned 2-col paragraphs stay together!
        merged_bands = _coalesce_columnar_bands(bands, page_w, strict_multi_col=strict_multi_col)
        result: list[list[dict[str, Any]]] = []
        for b in merged_bands:
            if len(b) == len(items):
                result.append(b)
            else:
                result.extend(_xy_cut_partition(b, page_w, strict_multi_col=strict_multi_col, depth=depth + 1))
        return result

    # Step 2: Single horizontal band — try vertical gutter cut!
    cut_x = _find_vertical_gutter(items, page_w, strict_multi_col=strict_multi_col)
    if cut_x is not None:
        left = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 < cut_x]
        right = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 >= cut_x]
        if left and right:
            return _xy_cut_partition(left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1) + _xy_cut_partition(
                right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1
            )

    # Step 3: Check if a few wide lines accidentally fused across a clear two-column center gutter
    text_items = [it for it in items if it["kind"] == "line"]
    if len(text_items) >= 4:
        mid_x = page_w * 0.5
        # Try splitting any PyMuPDF line that contains spans on both sides of mid_x with a wide gap
        split_any = False
        expanded: list[dict[str, Any]] = []
        for it in items:
            if it["kind"] == "line" and it["bbox"][0] < mid_x - 10.0 and it["bbox"][2] > mid_x + 10.0:
                l_sub, r_sub = _split_line_across_gutter(it["payload"], mid_x, gutter_tol=10.0)
                if l_sub is not None and r_sub is not None:
                    expanded.append({"kind": "line", "bbox": l_sub["bbox"], "payload": l_sub})
                    expanded.append({"kind": "line", "bbox": r_sub["bbox"], "payload": r_sub})
                    split_any = True
                    continue
            expanded.append(it)
        if split_any:
            cut2 = _find_vertical_gutter(expanded, page_w, strict_multi_col=strict_multi_col)
            if cut2 is not None:
                left = [it for it in expanded if (it["bbox"][0] + it["bbox"][2]) * 0.5 < cut2]
                right = [it for it in expanded if (it["bbox"][0] + it["bbox"][2]) * 0.5 >= cut2]
                if left and right:
                    return _xy_cut_partition(
                        left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1
                    ) + _xy_cut_partition(
                        right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1
                    )

    return [items]


def _coalesce_columnar_bands(
    bands: list[list[dict[str, Any]]],
    page_w: float,
    *,
    strict_multi_col: bool = False,
) -> list[list[dict[str, Any]]]:
    """Merge consecutive horizontal bands that belong to the same multi-column section.

    Critical for T02 (two-column papers whose left & right lines share the exact same Y baseline):
    without coalescing, horizontal banding would slice each row into its own band and read
    Left-Row1 -> Right-Row1 -> Left-Row2 -> Right-Row2 (destroying reading order LIS!).
    By coalescing consecutive non-spanning bands, the entire two-column body stays one block
    and gets cleanly cut vertically into Left-Column (top-to-bottom) then Right-Column!
    """
    if len(bands) <= 1:
        return bands

    # Estimate page center gutter candidate from all non-spanning items
    mid_x = page_w * 0.5

    def _band_is_spanning(band: list[dict[str, Any]]) -> bool:
        # Check if any item in this band crosses the center zone cleanly without a wide internal gap
        for it in band:
            x0, _, x1, _ = it["bbox"]
            if x0 < mid_x - 14.0 and x1 > mid_x + 14.0:
                if it["kind"] == "line":
                    l_sub, r_sub = _split_line_across_gutter(it["payload"], mid_x, gutter_tol=10.0)
                    if l_sub is not None and r_sub is not None:
                        continue
                return True
        return False

    grouped: list[list[dict[str, Any]]] = []
    curr_non_spanning: list[dict[str, Any]] = []
    curr_spanning_lines: list[dict[str, Any]] = []

    for band in bands:
        if _band_is_spanning(band):
            if curr_non_spanning:
                grouped.append(curr_non_spanning)
                curr_non_spanning = []
            # Coalesce consecutive full-width text-line bands (e.g. multi-line abstracts/paragraphs)
            if all(it["kind"] == "line" for it in band):
                curr_spanning_lines.extend(band)
            else:
                if curr_spanning_lines:
                    grouped.append(curr_spanning_lines)
                    curr_spanning_lines = []
                grouped.append(band)
        else:
            if curr_spanning_lines:
                grouped.append(curr_spanning_lines)
                curr_spanning_lines = []
            curr_non_spanning.extend(band)

    if curr_spanning_lines:
        grouped.append(curr_spanning_lines)
    if curr_non_spanning:
        grouped.append(curr_non_spanning)

    # Re-expand any accidentally-joined two-column lines inside non-spanning groups
    final_groups: list[list[dict[str, Any]]] = []
    for grp in grouped:
        expanded: list[dict[str, Any]] = []
        for it in grp:
            if it["kind"] == "line" and it["bbox"][0] < mid_x - 14.0 and it["bbox"][2] > mid_x + 14.0:
                l_sub, r_sub = _split_line_across_gutter(it["payload"], mid_x, gutter_tol=10.0)
                if l_sub is not None and r_sub is not None:
                    expanded.append({"kind": "line", "bbox": l_sub["bbox"], "payload": l_sub})
                    expanded.append({"kind": "line", "bbox": r_sub["bbox"], "payload": r_sub})
                    continue
            expanded.append(it)
        final_groups.append(expanded)

    return final_groups


def _merge_same_row_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge text line fragments that lie on the exact same horizontal visual line within a single column."""
    if len(lines) <= 1:
        return lines
    ordered = sorted(lines, key=lambda l: (l["bbox"][1], l["bbox"][0]))
    merged: list[dict[str, Any]] = [ordered[0]]
    for ln in ordered[1:]:
        prev = merged[-1]
        py0, py1 = prev["bbox"][1], prev["bbox"][3]
        cy0, cy1 = ln["bbox"][1], ln["bbox"][3]
        ov = max(0.0, min(py1, cy1) - max(py0, cy0))
        min_h = max(1.0, min(prev["h"], ln["h"]))
        if ov / min_h >= 0.55:
            comb_spans = sorted(prev["spans"] + ln["spans"], key=lambda s: s["bbox"][0])
            bx0 = min(prev["bbox"][0], ln["bbox"][0])
            by0 = min(py0, cy0)
            bx1 = max(prev["bbox"][2], ln["bbox"][2])
            by1 = max(py1, cy1)
            prev["spans"] = comb_spans
            prev["bbox"] = (bx0, by0, bx1, by1)
            prev["h"] = max(4.0, by1 - by0)
            prev["font_size_pt"] = round(statistics.median([s["font_size_pt"] for s in comb_spans]), 1)
        else:
            merged.append(ln)
    return merged


def _build_line_text_and_spans(line: dict[str, Any]) -> tuple[str, list[TextSpan]]:
    """Convert raw PyMuPDF line spans into clean styled TextSpan list and concatenated string."""
    spans_raw = sorted(line["spans"], key=lambda s: s["bbox"][0])
    out_spans: list[TextSpan] = []
    parts: list[str] = []
    prev_x1: float | None = None
    prev_ch = ""
    prev_fs = 10.5

    for sp in spans_raw:
        txt = sp["text"]
        if not txt:
            continue
        stripped = txt.strip()
        if not stripped:
            continue
        bx0, by0, bx1, by1 = sp["bbox"]
        fs = sp["font_size_pt"]

        prefix_space = ""
        if parts and prev_x1 is not None:
            gap = bx0 - prev_x1
            curr_ch = stripped[0]
            if _is_cjk_char(prev_ch) and _is_cjk_char(curr_ch):
                if gap > max(prev_fs, fs) * 1.65:
                    prefix_space = " "
            elif _is_cjk_char(prev_ch) or _is_cjk_char(curr_ch):
                if gap > max(prev_fs, fs) * 0.75:
                    prefix_space = " "
            else:
                if gap > max(prev_fs, fs) * 0.16 or txt.startswith(" "):
                    prefix_space = " "

        piece = prefix_space + stripped
        parts.append(piece)

        # Coalesce adjacent spans with identical styling for cleaner OOXML
        if (
            out_spans
            and out_spans[-1].bold == sp["bold"]
            and out_spans[-1].italic == sp["italic"]
            and out_spans[-1].underline == sp["underline"]
            and out_spans[-1].color_hex == sp["color_hex"]
            and abs(out_spans[-1].font_size_pt - fs) < 0.2
            and out_spans[-1].font_name == sp["font_name"]
        ):
            out_spans[-1].text += piece
        else:
            out_spans.append(
                TextSpan(
                    text=piece,
                    font_name=sp["font_name"],
                    font_size_pt=fs,
                    bold=sp["bold"],
                    italic=sp["italic"],
                    underline=sp["underline"],
                    color_hex=sp["color_hex"],
                    bbox=sp["bbox"],
                )
            )
        prev_x1 = bx1
        prev_ch = stripped[-1]
        prev_fs = fs

    return "".join(parts), out_spans


def _lines_to_paragraphs(
    raw_lines: list[dict[str, Any]],
    region_left: float,
    region_right: float,
    page_w: float,
    body_fs: float,
    toc_map: dict[str, int],
) -> list[ParagraphBlock]:
    """Cluster ordered single-column visual lines into richly styled ParagraphBlocks."""
    if not raw_lines:
        return []

    lines = _merge_same_row_lines(raw_lines)
    col_w = max(region_right - region_left, 40.0)
    is_full_width_col = col_w >= page_w * 0.55

    enriched: list[dict[str, Any]] = []
    for ln in lines:
        txt, tspans = _build_line_text_and_spans(ln)
        if not txt.strip():
            continue
        bx0, by0, bx1, by1 = ln["bbox"]
        lw = max(1.0, bx1 - bx0)
        tot_chars = max(1, sum(len(s.text.strip()) for s in tspans))
        bold_chars = sum(len(s.text.strip()) for s in tspans if s.bold)
        italic_chars = sum(len(s.text.strip()) for s in tspans if s.italic)
        is_bold = (bold_chars / tot_chars) >= 0.65
        is_italic = (italic_chars / tot_chars) >= 0.65

        # Alignment inference relative to column / page
        align = "left"
        col_center = (region_left + region_right) * 0.5
        page_center = page_w * 0.5
        line_center = (bx0 + bx1) * 0.5
        if lw < col_w * 0.80:
            center_ref = page_center if is_full_width_col else col_center
            if abs(line_center - center_ref) <= max(10.0, col_w * 0.06) and (bx0 - region_left) > max(12.0, col_w * 0.06):
                align = "center"
            elif abs(bx1 - region_right) <= max(10.0, col_w * 0.05) and bx0 > col_center:
                align = "right"

        enriched.append(
            {
                "text": txt,
                "spans": tspans,
                "bbox": (bx0, by0, bx1, by1),
                "h": ln["h"],
                "fs": ln["font_size_pt"],
                "bold": is_bold,
                "italic": is_italic,
                "align": align,
            }
        )

    if not enriched:
        return []

    # Group visual lines into logical paragraphs
    groups: list[list[dict[str, Any]]] = [[enriched[0]]]
    for curr in enriched[1:]:
        prev = groups[-1][-1]
        v_gap = curr["bbox"][1] - prev["bbox"][3]
        prev_h = max(prev["h"], prev["fs"], 8.0)

        same_fs = abs(curr["fs"] - prev["fs"]) <= 1.2 and (0.85 <= curr["fs"] / max(prev["fs"], 1.0) <= 1.18)
        same_align = curr["align"] == prev["align"]
        heading_like_prev = (
            prev["fs"] >= body_fs * 1.18
            or (prev["bold"] and not curr["bold"] and len(prev["text"]) <= 60)
            or (_normalize_title_key(prev["text"]) in toc_map)
        )
        heading_like_curr = (
            curr["fs"] >= body_fs * 1.18
            or (_normalize_title_key(curr["text"]) in toc_map)
        )
        indented_start = (
            curr["align"] == "left"
            and (curr["bbox"][0] - region_left) >= max(body_fs * 1.2, 12.0)
            and (curr["bbox"][0] - prev["bbox"][0]) >= max(body_fs * 0.8, 8.0)
        )
        list_start = bool(_LIST_START_RE.match(curr["text"].lstrip()))
        prev_short_and_done = (
            prev["align"] == "left"
            and (region_right - prev["bbox"][2]) > max(col_w * 0.18, body_fs * 3.0)
            and (prev["text"].rstrip()[-1] in _SENTENCE_END_CHARS or len(prev["text"]) <= 35)
        )
        prev_very_short = (
            prev["align"] == "left"
            and (region_right - prev["bbox"][2]) > max(col_w * 0.35, body_fs * 6.0)
        )

        can_merge = (
            same_fs
            and same_align
            and curr["align"] == "left"
            and not heading_like_prev
            and not heading_like_curr
            and not indented_start
            and not list_start
            and not prev_short_and_done
            and not prev_very_short
            and (-prev_h * 0.25 <= v_gap <= max(prev_h * 0.72, 7.5))
        )

        if can_merge:
            groups[-1].append(curr)
        else:
            groups.append([curr])

    paragraphs: list[ParagraphBlock] = []
    for grp in groups:
        # Merge text & spans across wrapped lines in this paragraph
        full_text = grp[0]["text"]
        merged_spans: list[TextSpan] = list(grp[0]["spans"])

        for ln in grp[1:]:
            prev_last = full_text.rstrip()[-1] if full_text.rstrip() else ""
            curr_first = ln["text"].lstrip()[0] if ln["text"].lstrip() else ""
            need_space = (
                bool(prev_last)
                and bool(curr_first)
                and not (_is_cjk_char(prev_last) or _is_cjk_char(curr_first))
                and not (prev_last == "-" and curr_first.isascii() and curr_first.islower())
            )
            full_text = _merge_two_texts(full_text, ln["text"])
            if ln["spans"]:
                first_sp = ln["spans"][0]
                if need_space and not first_sp.text.startswith(" "):
                    first_sp = TextSpan(
                        text=" " + first_sp.text,
                        font_name=first_sp.font_name,
                        font_size_pt=first_sp.font_size_pt,
                        bold=first_sp.bold,
                        italic=first_sp.italic,
                        underline=first_sp.underline,
                        color_hex=first_sp.color_hex,
                        bbox=first_sp.bbox,
                    )
                elif prev_last == "-" and curr_first.isascii() and curr_first.islower() and merged_spans:
                    merged_spans[-1].text = merged_spans[-1].text.rstrip("-")
                merged_spans.append(first_sp)
                merged_spans.extend(ln["spans"][1:])

        bx0 = min(item["bbox"][0] for item in grp)
        by0 = min(item["bbox"][1] for item in grp)
        bx1 = max(item["bbox"][2] for item in grp)
        by1 = max(item["bbox"][3] for item in grp)
        avg_fs = round(statistics.median([item["fs"] for item in grp]), 1)
        align = grp[0]["align"]
        is_bold = grp[0]["bold"] and all(item["bold"] for item in grp)
        is_italic = grp[0]["italic"] and all(item["italic"] for item in grp)

        # Heading detection: TOC exact match first, then clear typographic hierarchy
        norm_key = _normalize_title_key(full_text)
        heading_level = toc_map.get(norm_key, 0)
        if heading_level == 0 and len(grp) <= 2 and 1 <= len(full_text) <= 80:
            ends_sentence = full_text.rstrip().endswith(("。", "！", "？", ".", ";", "；"))
            if not ends_sentence:
                if avg_fs >= max(body_fs * 1.45, 16.0):
                    heading_level = 1
                elif avg_fs >= max(body_fs * 1.22, 13.0) and (is_bold or align == "center"):
                    heading_level = 2
                elif avg_fs >= body_fs * 1.12 and is_bold and _HEADING_NUM_RE.match(full_text.strip()):
                    heading_level = 3

        first_indent = 0.0
        if align == "left" and heading_level == 0:
            delta = grp[0]["bbox"][0] - region_left
            if avg_fs * 1.2 <= delta <= avg_fs * 3.8:
                first_indent = round(delta, 1)

        paragraphs.append(
            ParagraphBlock(
                text=full_text,
                bbox=(bx0, by0, bx1, by1),
                spans=merged_spans,
                font_size_pt=avg_fs,
                bold=is_bold,
                italic=is_italic,
                alignment=align,
                heading_level=heading_level,
                space_before_pt=8.0 if heading_level == 1 else (5.0 if heading_level else 0.0),
                space_after_pt=6.0 if heading_level else 4.0,
                line_spacing=1.15,
                first_line_indent_pt=first_indent,
            )
        )

    return paragraphs


def _extract_native_images(
    fitz_doc: pymupdf.Document,
    fitz_page: pymupdf.Page,
    page_index: int,
    pre: PreprocessedDoc,
    options: ConvertOptions,
    analysis: PageAnalysis,
    table_bboxes: Sequence[BBox],
) -> list[ImageBlock]:
    """Extract all visible non-duplicate images safely as sRGB PNG/JPEG with exact visual dimensions."""
    if not options.keep_images:
        return []

    rect = fitz_page.rect
    page_area = max(float(rect.width * rect.height), 1.0)
    skip_full_bg = analysis.page_type == PageType.HYBRID_OCR
    blocks: list[ImageBlock] = []
    seen_bboxes: list[BBox] = []

    try:
        img_infos = fitz_page.get_image_info(xrefs=True) or []
    except Exception:
        img_infos = []

    xref_to_smask: dict[int, int] = {}
    try:
        for img_tuple in fitz_page.get_images(full=True) or ():
            if len(img_tuple) >= 2 and int(img_tuple[0]) > 0 and int(img_tuple[1]) > 0:
                xref_to_smask[int(img_tuple[0])] = int(img_tuple[1])
    except Exception:
        pass

    for info in img_infos:
        raw_bb = info.get("bbox")
        if not raw_bb or len(raw_bb) != 4:
            continue
        ir = pymupdf.Rect(raw_bb) & rect
        if ir.is_empty or ir.width < 6.0 or ir.height < 6.0:
            continue
        ibbox: BBox = (round(float(ir.x0), 2), round(float(ir.y0), 2), round(float(ir.x1), 2), round(float(ir.y1), 2))

        # On HYBRID_OCR pages with clean Tr=3 text, skip full-page scan wallpaper
        if skip_full_bg and (_bbox_area(ibbox) / page_area) >= 0.65:
            continue

        # Skip duplicate image overlays at identical bbox
        if any(_bbox_iou(ibbox, sb) >= 0.85 for sb in seen_bboxes):
            continue

        # Skip images wholly enclosed inside a detected table (e.g. cell background fills)
        icx = (ibbox[0] + ibbox[2]) * 0.5
        icy = (ibbox[1] + ibbox[3]) * 0.5
        if _point_in_any_bbox(icx, icy, table_bboxes, pad=1.0) and _bbox_area(ibbox) < page_area * 0.25:
            continue

        extracted = _extract_safe_image_bytes(
            fitz_doc, fitz_page, info, ir, options.dpi_raster, xref_to_smask=xref_to_smask
        )
        if extracted is None:
            continue
        img_bytes, mime, w_px, h_px = extracted
        seen_bboxes.append(ibbox)
        blocks.append(
            ImageBlock(
                bbox=ibbox,
                image_bytes=img_bytes,
                mime_type=mime,
                width_pt=round(float(ir.width), 2),
                height_pt=round(float(ir.height), 2),
                width_px=w_px,
                height_px=h_px,
            )
        )

    # Ensure any preprocessor-rasterized dense vector regions that weren't in get_image_info are included
    for rr in pre.meta.rasterized_regions.get(page_index, []):
        if any(_bbox_iou(rr.bbox, sb) >= 0.60 for sb in seen_bboxes):
            continue
        w_pt = max(10.0, rr.bbox[2] - rr.bbox[0])
        h_pt = max(10.0, rr.bbox[3] - rr.bbox[1])
        seen_bboxes.append(rr.bbox)
        blocks.append(
            ImageBlock(
                bbox=rr.bbox,
                image_bytes=rr.png_bytes,
                mime_type="image/png",
                width_pt=round(w_pt, 2),
                height_pt=round(h_pt, 2),
                width_px=rr.width_px,
                height_px=rr.height_px,
            )
        )

    return blocks


def _enhanced_to_table_block(et: EnhancedTable) -> TableBlock:
    """Wrap an EnhancedTable into a TableBlock (preserving EnhancedCell spans & metadata)."""
    tb = TableBlock(
        bbox=et.bbox,
        rows=et.rows,
        cols=et.cols,
        cells=et.cells,
        col_widths_pt=list(et.col_widths_pt),
        has_borders=et.has_borders,
        is_three_line=et.is_three_line,
        has_header_row=et.has_header_row,
    )
    return tb


def _parse_native_page_to_ir(
    fitz_doc: pymupdf.Document,
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
    analysis: PageAnalysis,
    pre: PreprocessedDoc,
    options: ConvertOptions,
    page_tables: list[EnhancedTable],
    body_fs: float,
) -> PageIR:
    """Parse a native PDF page completely in memory into an ordered PageIR."""
    page_w = max(float(fitz_page.rect.width), 1.0)

    # Build text suppression bboxes: ALL tables (active + continued_from_prev) + stripped H/F
    suppression_bboxes: list[BBox] = [t.bbox for t in page_tables]
    if options.hf_mode != HeaderFooterMode.KEEP_BODY:
        suppression_bboxes.extend(pre.meta.header_footer.header_bboxes_by_page.get(page_index, []))
        suppression_bboxes.extend(pre.meta.header_footer.footer_bboxes_by_page.get(page_index, []))

    underline_segs = _extract_underline_segments(fitz_page, [t.bbox for t in page_tables])
    text_lines = _extract_native_text_lines(
        fitz_page,
        suppression_bboxes,
        options,
        pre.meta.removed_watermark_texts,
        underline_segs,
    )
    img_blocks = _extract_native_images(
        fitz_doc,
        fitz_page,
        page_index,
        pre,
        options,
        analysis,
        [t.bbox for t in page_tables],
    )

    # Active tables to emit on this page (skip continued_from_prev — already merged into prior page!)
    active_tables = [t for t in page_tables if not t.continued_from_prev]

    # Build page-level TOC title -> level lookup
    toc_map: dict[str, int] = {}
    for toc in pre.meta.toc:
        if toc.page_index == page_index and 1 <= toc.level <= 3:
            key = _normalize_title_key(toc.title)
            if key:
                toc_map[key] = toc.level

    # Combine all page elements for XY-Cut reading-order partitioning
    layout_items: list[dict[str, Any]] = []
    for ln in text_lines:
        layout_items.append({"kind": "line", "bbox": ln["bbox"], "payload": ln})
    for tb in active_tables:
        layout_items.append({"kind": "table", "bbox": tb.bbox, "payload": tb})
    for ib in img_blocks:
        layout_items.append({"kind": "image", "bbox": ib.bbox, "payload": ib})

    partitions = _xy_cut_partition(
        layout_items,
        page_w,
        strict_multi_col=options.multi_column_strict,
    )

    ordered_blocks: list[PageBlock] = []
    for part in partitions:
        part.sort(key=lambda it: (it["bbox"][1], it["bbox"][0]))
        part_lines = [it["payload"] for it in part if it["kind"] == "line"]
        if part_lines:
            p_left = min(l["bbox"][0] for l in part_lines)
            p_right = max(l["bbox"][2] for l in part_lines)
        else:
            p_left, p_right = geom.margin_left_pt, max(geom.margin_left_pt + 100.0, page_w - geom.margin_right_pt)

        # Flush contiguous runs of text lines between tables/images to preserve exact vertical interleaving
        pending_lines: list[dict[str, Any]] = []
        for it in part:
            if it["kind"] == "line":
                pending_lines.append(it["payload"])
            else:
                if pending_lines:
                    ordered_blocks.extend(
                        _lines_to_paragraphs(pending_lines, p_left, p_right, page_w, body_fs, toc_map)
                    )
                    pending_lines = []
                if it["kind"] == "table":
                    ordered_blocks.append(_enhanced_to_table_block(it["payload"]))
                elif it["kind"] == "image":
                    ordered_blocks.append(it["payload"])

        if pending_lines:
            ordered_blocks.extend(
                _lines_to_paragraphs(pending_lines, p_left, p_right, page_w, body_fs, toc_map)
            )

    return PageIR(
        page_index=page_index,
        geometry=geom,
        blocks=ordered_blocks,
        source_kind="native",
    )


def _parse_plain_fallback_to_ir(
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
) -> PageIR:
    """Minimal exception-safe PyMuPDF plain paragraph extraction fallback."""
    blocks: list[PageBlock] = []
    raw_text = _sanitize_xml_text(fitz_page.get_text("text", clip=fitz_page.rect) or "")
    y = geom.margin_top_pt
    for para_str in re.split(r"\n{2,}", raw_text):
        cleaned = _clean_cjk_spaces(re.sub(r"[ \t]*\n[ \t]*", "", para_str).strip())
        if not cleaned:
            continue
        blocks.append(
            ParagraphBlock(
                text=cleaned,
                bbox=(geom.margin_left_pt, y, max(geom.margin_left_pt + 100.0, geom.width_pt - geom.margin_right_pt), y + 14.0),
                spans=[TextSpan(text=cleaned, font_size_pt=10.5)],
                font_size_pt=10.5,
            )
        )
        y += 18.0
    return PageIR(page_index=page_index, geometry=geom, blocks=blocks, source_kind="native")


def _make_image_fallback_ir(
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
    dpi: int,
    pdf_bytes: bytes,
    warning_msg: str,
) -> PageIR:
    """Render entire page as a crisp sRGB PNG ImageBlock (never outputs an empty page)."""
    pil_img = _render_page_rgb(fitz_page, dpi=dpi, pdf_bytes=pdf_bytes, page_index=page_index)
    try:
        img_bytes, mime, w_px, h_px = _pil_to_safe_rgb_bytes(pil_img, prefer_jpeg=False)
    finally:
        pil_img.close()

    ib = ImageBlock(
        bbox=(0.0, 0.0, geom.width_pt, geom.height_pt),
        image_bytes=img_bytes,
        mime_type=mime,
        width_pt=geom.width_pt,
        height_pt=geom.height_pt,
        width_px=w_px,
        height_px=h_px,
        alt_text=f"Page {page_index + 1}",
    )
    return PageIR(
        page_index=page_index,
        geometry=geom,
        blocks=[ib],
        source_kind="image_fallback",
        warnings=[warning_msg] if warning_msg else [],
    )


# ---------------------------------------------------------------------------
# OCR Page Pipeline
# ---------------------------------------------------------------------------


def _invoke_ocr(ocr: OCRBackend, image: Any, lang_hint: str) -> OCRPageResult:
    """Invoke OCRBackend.recognize (supporting recognize_page alias on custom mocks)."""
    if hasattr(ocr, "recognize") and callable(ocr.recognize):
        return ocr.recognize(image, lang_hint=lang_hint)
    if hasattr(ocr, "recognize_page") and callable(ocr.recognize_page):
        return ocr.recognize_page(image, lang_hint=lang_hint)  # type: ignore[attr-defined]
    raise AttributeError(f"OCR backend {type(ocr).__name__} lacks recognize()")


def _process_ocr_page_to_ir(
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
    analysis: PageAnalysis,
    options: ConvertOptions,
    ocr: OCRBackend | None,
    pdf_bytes: bytes,
) -> tuple[PageIR, bool]:
    """Run deskew + offline OCR -> rebuild_ocr_page. Returns (PageIR, used_ocr)."""
    dpi = max(180, min(260, int(options.dpi_ocr or 220)))

    if ocr is None or not ocr.is_available():
        reason = (
            ocr.unavailable_reason()
            if ocr is not None and ocr.unavailable_reason()
            else DEFAULT_OCR_UNAVAILABLE_GUIDE
        )
        warn = f"第 {page_index + 1} 页跳过 OCR（{reason}），已嵌入高清页面图像。"
        return _make_image_fallback_ir(fitz_page, page_index, geom, options.dpi_raster, pdf_bytes, warn), False

    pil_img = _render_page_rgb(fitz_page, dpi=dpi, pdf_bytes=pdf_bytes, page_index=page_index)
    try:
        deskewed_rgb, skew_angle = deskew_image(pil_img, min_angle_deg=0.5, max_angle_deg=15.0)
        ocr_result = _invoke_ocr(ocr, deskewed_rgb, options.ocr_lang)
        if abs(skew_angle) >= 0.5 and abs(ocr_result.angle_deg) < 0.5:
            # Image is already deskewed; record angle in PageIR only (not double-derotating coords)
            pass

        if ocr_result.is_empty:
            warn = f"第 {page_index + 1} 页离线 OCR 未识别到有效文字，已嵌入高清页面图像保留内容。"
            img_bytes, mime, w_px, h_px = _pil_to_safe_rgb_bytes(pil_img, prefer_jpeg=False)
            ib = ImageBlock(
                bbox=(0.0, 0.0, geom.width_pt, geom.height_pt),
                image_bytes=img_bytes,
                mime_type=mime,
                width_pt=geom.width_pt,
                height_pt=geom.height_pt,
                width_px=w_px,
                height_px=h_px,
                alt_text=f"Page {page_index + 1}",
            )
            return (
                PageIR(
                    page_index=page_index,
                    geometry=geom,
                    blocks=[ib],
                    source_kind="image_fallback",
                    skew_angle_deg=skew_angle,
                    warnings=list(ocr_result.warnings) + [warn],
                ),
                False,
            )

        page_ir = rebuild_ocr_page(ocr_result, geom, img_rgb=deskewed_rgb)
        if abs(skew_angle) >= 0.5:
            page_ir.skew_angle_deg = skew_angle
        if analysis.page_type == PageType.GARBLED:
            page_ir.warnings.append(
                f"第 {page_index + 1} 页检测到编码异常/缺 /ToUnicode，已自动使用离线 OCR（{ocr.name}）重建文本。"
            )
        return page_ir, True
    finally:
        try:
            pil_img.close()
        except Exception:
            pass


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


def _set_run_cjk_fonts(run: Any, font_name: str, cjk_default: str = "Microsoft YaHei") -> None:
    """Set w:rFonts including w:eastAsia so CJK typography is clean even prior to sanitizer."""
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)

    clean = _strip_subset_prefix(font_name)
    low = clean.lower()
    if any(k in low for k in ("simsun", "song", "宋体", "nsimsun", "stsong")):
        east_asia = "SimSun"
        ascii_font = "Times New Roman"
    elif any(k in low for k in ("simhei", "hei", "黑体", "stheiti")):
        east_asia = "SimHei"
        ascii_font = "Arial"
    elif any(k in low for k in ("kaiti", "kai", "楷体", "stkaiti")):
        east_asia = "KaiTi"
        ascii_font = "Times New Roman"
    elif any(k in low for k in ("fangsong", "仿宋", "stfangsong")):
        east_asia = "FangSong"
        ascii_font = "Times New Roman"
    elif any(k in low for k in ("dengxian", "等线")):
        east_asia = "DengXian"
        ascii_font = "Calibri"
    elif any(k in low for k in ("yahei", "微软雅黑", "msyh")):
        east_asia = "Microsoft YaHei"
        ascii_font = "Calibri"
    elif any(k in low for k in ("consolas", "courier", "mono")):
        east_asia = cjk_default or "Microsoft YaHei"
        ascii_font = "Consolas"
    elif any(k in low for k in ("times", "serif")):
        east_asia = cjk_default or "SimSun"
        ascii_font = "Times New Roman"
    elif any(k in low for k in ("arial", "helvetica", "calibri", "sans")):
        east_asia = cjk_default or "Microsoft YaHei"
        ascii_font = "Calibri"
    else:
        east_asia = cjk_default or "Microsoft YaHei"
        ascii_font = "Calibri"

    rFonts.set(qn("w:ascii"), ascii_font)
    rFonts.set(qn("w:hAnsi"), ascii_font)
    rFonts.set(qn("w:eastAsia"), east_asia)
    rFonts.set(qn("w:cs"), ascii_font)


def _alignment_to_wd(align: str) -> Any:
    mapping = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }
    return mapping.get(align, WD_ALIGN_PARAGRAPH.LEFT)


def _write_paragraph_to_doc(
    doc: Document,
    block: ParagraphBlock,
    options: ConvertOptions,
    *,
    page_break_before: bool = False,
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
    if block.first_line_indent_pt > 0 and block.alignment == "left":
        pf.first_line_indent = Pt(min(72.0, block.first_line_indent_pt))
    if block.left_indent_pt > 0:
        pf.left_indent = Pt(min(144.0, block.left_indent_pt))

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
        if sp.font_size_pt > 0:
            run.font.size = Pt(max(6.0, min(72.0, sp.font_size_pt)))
        if sp.color_hex and len(sp.color_hex) == 6:
            try:
                run.font.color.rgb = RGBColor.from_string(sp.color_hex)
            except Exception:
                pass
        _set_run_cjk_fonts(run, sp.font_name, cjk_default=cjk_default)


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
        if r == 0 and (block.has_header_row or block.is_three_line):
            trPr.append(OxmlElement("w:tblHeader"))
        tr.append(trPr)

        c = 0
        while c < n_cols:
            ent = owner[r][c]
            if ent is None:
                cs = 1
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

            # Three-line table header bottom separator rule (mid-rule under row 0)
            if block.is_three_line and r == 0:
                tcPr.append(
                    parse_xml(
                        f'<w:tcBorders {nsdecls("w")}>'
                        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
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
                    r_el = OxmlElement("w:r")
                    rPr = OxmlElement("w:rPr")
                    rFonts = OxmlElement("w:rFonts")
                    rFonts.set(qn("w:ascii"), "Calibri")
                    rFonts.set(qn("w:hAnsi"), "Calibri")
                    rFonts.set(qn("w:eastAsia"), cjk_font)
                    rFonts.set(qn("w:cs"), "Calibri")
                    rPr.append(rFonts)
                    if cell_data.bold or (r == 0 and block.has_header_row):
                        rPr.append(OxmlElement("w:b"))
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

    # Strictly proportional scaling to guarantee aspect ratio error <= 1%
    scale = min(1.0, printable_w / disp_w, printable_h / disp_h)
    final_w = max(8.0, disp_w * scale)
    final_h = max(8.0, disp_h * scale)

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
            _write_paragraph_to_doc(doc, block, options, page_break_before=pending_pb)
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


# ---------------------------------------------------------------------------
# Document Body Font Size Calibration
# ---------------------------------------------------------------------------


def _estimate_document_body_font_size(fitz_doc: pymupdf.Document) -> float:
    """Sample up to 15 pages to estimate median body font size for consistent heading detection."""
    sample_sizes: list[float] = []
    limit = min(fitz_doc.page_count, 15)
    for idx in range(limit):
        try:
            page = fitz_doc.load_page(idx)
            tdict = page.get_text("dict", clip=page.rect)
            for blk in tdict.get("blocks") or []:
                if blk.get("type") != 0:
                    continue
                for line in blk.get("lines") or []:
                    for sp in line.get("spans") or []:
                        txt = str(sp.get("text") or "").strip()
                        if len(txt) >= 3:
                            sz = float(sp.get("size", 0.0) or 0.0)
                            if 6.0 <= sz <= 24.0:
                                sample_sizes.append(round(sz, 1))
        except Exception:
            continue
        if len(sample_sizes) >= 400:
            break
    if not sample_sizes:
        return 10.5
    return float(statistics.median(sample_sizes))


def _compute_non_table_text_y_bounds(
    fitz_page: pymupdf.Page,
    tables: Sequence[EnhancedTable],
    hf_bboxes: Sequence[BBox],
) -> tuple[float | None, float | None]:
    """Return (min_y, max_y) of body text outside tables and headers/footers on this page."""
    suppress = [t.bbox for t in tables] + list(hf_bboxes)
    min_y: float | None = None
    max_y: float | None = None
    try:
        tdict = fitz_page.get_text("dict", clip=fitz_page.rect)
    except Exception:
        return None, None
    for blk in tdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or []:
            for sp in line.get("spans") or []:
                if not str(sp.get("text") or "").strip():
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                cx = (float(sb[0]) + float(sb[2])) * 0.5
                cy = (float(sb[1]) + float(sb[3])) * 0.5
                if _point_in_any_bbox(cx, cy, suppress, pad=2.0):
                    continue
                if min_y is None or float(sb[1]) < min_y:
                    min_y = float(sb[1])
                if max_y is None or float(sb[3]) > max_y:
                    max_y = float(sb[3])
    return min_y, max_y


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


class _LazyPlumberPool:
    """Lazily opens pdfplumber only when actually needed and recycles it every N pages to cap RSS."""

    def __init__(self, pdf_bytes: bytes, recycle_every: int = 12) -> None:
        self._pdf_bytes = pdf_bytes
        self._recycle_every = max(4, int(recycle_every))
        self._doc: Any = None
        self._failed = False
        self._uses = 0

    def get(self) -> Any | None:
        if self._failed:
            return None
        if self._doc is not None and self._uses >= self._recycle_every:
            self.close()
        if self._doc is None:
            try:
                self._doc = pdfplumber.open(io.BytesIO(self._pdf_bytes))
                self._uses = 0
            except Exception as exc:
                logger.debug("Lazy pdfplumber open failed: %s", exc)
                self._failed = True
                return None
        self._uses += 1
        return self._doc

    def close(self) -> None:
        if self._doc is not None:
            release_pdfplumber_caches(self._doc)
            try:
                self._doc.close()
            except Exception:
                pass
            self._doc = None
            self._uses = 0
            gc.collect()


def convert_flowing(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr: OCRBackend | None = None,
    on_progress: Callable[[ConvertProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[Document, ConvertStats]:
    """Convert a PreprocessedDoc into an editable flowing Word Document.

    Operates strictly on a single ``docx.Document()`` instance to guarantee
    intact OOXML relationship IDs across mixed native, complex-table, and OCR pages.
    """
    t0 = time.perf_counter()
    doc = Document()
    stats = ConvertStats(watermarks_removed=pre.meta.watermark_removed_count)

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise FlowingCancelledError("流式转换已被用户取消")

    def _emit(page_num: int, total: int, pct: float, stage: str, msg: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                ConvertProgress(
                    task_id="",
                    current_page=page_num,
                    total_pages=total,
                    percent=round(pct, 1),
                    stage=stage,
                    message=msg,
                    elapsed_sec=round(time.perf_counter() - t0, 3),
                )
            )
        except Exception:
            pass

    fitz_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    plumber_pool = _LazyPlumberPool(pre.pdf_bytes, recycle_every=12)

    try:
        total_pages = int(fitz_doc.page_count)
        stats.total_pages = total_pages
        if total_pages == 0:
            stats.elapsed_sec = round(time.perf_counter() - t0, 3)
            return doc, stats

        body_fs = _estimate_document_body_font_size(fitz_doc)

        # Phase 1: Lightweight table pre-pass across native pages (enables cross-page merging!)
        tables_by_page: dict[int, list[EnhancedTable]] = {}
        page_text_bounds: dict[int, tuple[float | None, float | None]] = {}

        if options.enhance_tables:
            for pno in range(total_pages):
                _check_cancel()
                analysis = _get_page_analysis(pre, pno)
                if (
                    analysis.page_type == PageType.BLANK
                    or _should_use_ocr(analysis, options)
                    or _should_image_fallback_directly(analysis, options)
                ):
                    continue

                fitz_page = fitz_doc.load_page(pno)
                try:
                    found = detect_and_enhance_tables(
                        pre.pdf_bytes,
                        pno,
                        options,
                        fitz_doc=fitz_doc,
                        plumber_factory=plumber_pool.get,
                    )
                except Exception as exc:
                    logger.debug("Table detection error on p%d: %s", pno, exc)
                    found = []

                if found:
                    tables_by_page[pno] = found
                    hf_bb: list[BBox] = []
                    if options.hf_mode != HeaderFooterMode.KEEP_BODY:
                        hf_bb.extend(pre.meta.header_footer.header_bboxes_by_page.get(pno, []))
                        hf_bb.extend(pre.meta.header_footer.footer_bboxes_by_page.get(pno, []))
                    page_text_bounds[pno] = _compute_non_table_text_y_bounds(fitz_page, found, hf_bb)

                if (pno + 1) % 20 == 0:
                    pymupdf.TOOLS.store_shrink(100)
                    gc.collect()

            # Release pdfplumber immediately after table pre-pass to free memory before page writing
            plumber_pool.close()

            if tables_by_page and options.merge_cross_page_tables:
                tables_by_page, merged_cnt = merge_cross_page_tables(
                    tables_by_page,
                    pre.meta.page_geometries,
                    enabled=True,
                    page_text_bounds=page_text_bounds,
                )
                stats.tables_merged = merged_cnt

        # Phase 2: Sequential per-page conversion writing into ONE single Document
        prev_geom: PageGeometry | None = None
        prev_emitted = False

        for pno in range(total_pages):
            _check_cancel()
            fitz_page = fitz_doc.load_page(pno)
            geom = _get_page_geometry(pre, pno, fitz_page)
            analysis = _get_page_analysis(pre, pno)
            page_tables = tables_by_page.get(pno, [])

            # Configure section geometry (first page uses sections[0]; geometry change adds section break)
            need_pb = False
            if pno == 0:
                _apply_section_geometry(doc.sections[0], geom)
            else:
                assert prev_geom is not None
                if _needs_new_section(prev_geom, geom):
                    new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                    _apply_section_geometry(new_sec, geom)
                    need_pb = False
                else:
                    # Skip hard page break if page starts immediately with a merged table continuation
                    starts_with_cont = (
                        bool(page_tables)
                        and page_tables[0].continued_from_prev
                        and (page_text_bounds.get(pno, (None, None))[0] is None or (page_text_bounds[pno][0] or 0) > page_tables[0].bbox[3])
                    )
                    need_pb = prev_emitted and not starts_with_cont

            prev_geom = geom

            # Route by PageType & OCR policy, isolating every single-page exception
            try:
                if analysis.page_type == PageType.BLANK:
                    stats.blank_pages += 1
                    stats.converted_pages += 1
                    _emit(pno + 1, total_pages, (pno + 1) / total_pages * 100.0, "flowing", f"第 {pno + 1}/{total_pages} 页（空白页）")
                    continue

                if _should_use_ocr(analysis, options):
                    page_ir, used_ocr = _process_ocr_page_to_ir(
                        fitz_page, pno, geom, analysis, options, ocr, pre.pdf_bytes
                    )
                    emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                    if used_ocr:
                        stats.ocr_pages += 1
                    else:
                        stats.fallback_pages += 1
                    stats.warnings.extend(page_ir.warnings)
                    stats.converted_pages += 1
                    prev_emitted = prev_emitted or emitted

                elif _should_image_fallback_directly(analysis, options):
                    warn = (
                        f"第 {pno + 1} 页为{'乱码/缺字库' if analysis.page_type == PageType.GARBLED else '扫描/转曲'}页"
                        "且已关闭 OCR，已降级保留高清页面图像。"
                    )
                    page_ir = _make_image_fallback_ir(
                        fitz_page, pno, geom, options.dpi_raster, pre.pdf_bytes, warn
                    )
                    emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                    stats.fallback_pages += 1
                    stats.warnings.extend(page_ir.warnings)
                    stats.converted_pages += 1
                    prev_emitted = prev_emitted or emitted

                else:
                    # NATIVE (or clean HYBRID_OCR) page: parse in memory first so failures never pollute doc
                    try:
                        page_ir = _parse_native_page_to_ir(
                            fitz_doc,
                            fitz_page,
                            pno,
                            geom,
                            analysis,
                            pre,
                            options,
                            page_tables,
                            body_fs,
                        )
                    except Exception as parse_exc:
                        logger.warning("Native parse failed on p%d, degrading to plain text: %s", pno, parse_exc)
                        stats.warnings.append(f"第 {pno + 1} 页版面解析异常（{parse_exc}），已降级为纯文本直出。")
                        page_ir = _parse_plain_fallback_to_ir(fitz_page, pno, geom)

                    emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                    stats.native_pages += 1
                    stats.warnings.extend(page_ir.warnings)
                    stats.converted_pages += 1
                    prev_emitted = prev_emitted or emitted

            except FlowingCancelledError:
                raise
            except Exception as page_exc:
                # Last-resort isolation: render page as image so main Document stays valid and complete
                logger.warning("Page %d conversion failed, falling back to page image: %s", pno + 1, page_exc)
                try:
                    fb_warn = f"第 {pno + 1} 页转换异常（{page_exc}），已自动降级为高清页图嵌入。"
                    fb_ir = _make_image_fallback_ir(
                        fitz_page, pno, geom, options.dpi_raster, pre.pdf_bytes, fb_warn
                    )
                    emitted = _write_page_ir_to_doc(doc, fb_ir, options, stats, need_page_break_before=need_pb)
                    stats.fallback_pages += 1
                    stats.warnings.append(fb_warn)
                    stats.converted_pages += 1
                    prev_emitted = prev_emitted or emitted
                except Exception as fatal_exc:
                    stats.page_errors[pno] = str(fatal_exc)
                    stats.warnings.append(f"第 {pno + 1} 页降级嵌入失败: {fatal_exc}")

            _emit(
                pno + 1,
                total_pages,
                (pno + 1) / total_pages * 100.0,
                "flowing",
                f"已完成第 {pno + 1}/{total_pages} 页",
            )

            # Periodic memory cleanup for large documents (T12 120-page RSS < 100MB delta)
            if (pno + 1) % 15 == 0:
                pymupdf.TOOLS.store_shrink(100)
                gc.collect()

        # Ensure non-empty body so Word always opens cleanly even on all-blank PDFs
        if not prev_emitted and len(doc.paragraphs) == 0 and len(doc.tables) == 0:
            doc.add_paragraph("")

        stats.elapsed_sec = round(time.perf_counter() - t0, 3)
        return doc, stats
    finally:
        plumber_pool.close()
        try:
            fitz_doc.close()
        except Exception:
            pass
        pymupdf.TOOLS.store_shrink(100)
        gc.collect()


__all__ = [
    "FlowingCancelledError",
    "convert_flowing",
]
