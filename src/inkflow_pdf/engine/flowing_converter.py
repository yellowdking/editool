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

import dataclasses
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
    ZoneExtractPolicy,
    ZoneRect,
)
from inkflow_pdf.engine.cjk_fonts import (
    astral_cjk_font_for_text,
    clean_cjk_fake_spaces,
    contains_astral_cjk,
    map_pdf_font,
    strip_subset_prefix,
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
from inkflow_pdf.engine.book_filter import (
    BookPageRole,
    filter_and_refine_ocr_pages,
    should_skip_page_before_ocr,
)
from inkflow_pdf.engine.ocr.base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    OCRBackend,
    OCRPageResult,
)
from inkflow_pdf.engine.ocr.layout_rebuilder import (
    deskew_image,
    rebuild_ocr_page,
    rotate_rgb_cw,
)
from inkflow_pdf.engine.ocr.ocr_hub import (
    AutoFallbackOCRBackend,
    OCRHubBackend,
    resolve_ocr_backend,
)
from inkflow_pdf.engine.ocr.scheduler import (
    OCRPagePrefetchScheduler,
    ZonedOCRTaskOutput,
    ZonedOCRTaskSpec,
    recognize_zoned_page,
)
from inkflow_pdf.engine.preprocessor import (
    ExtractedBandRecord,
    detect_image_header_rule,
    extract_native_band_record,
    extract_ocr_band_record,
    resolve_page_zones,
    synthesize_header_footer_spec,
    zone_to_page_pt_bbox,
)
from inkflow_pdf.engine.table_enhancer import (
    MAX_WORD_TABLE_COLS,
    _page_has_table_cues,
    clamp_table_columns,
    detect_and_enhance_tables,
    merge_cross_page_tables,
    release_pdfplumber_caches,
)

logger = logging.getLogger(__name__)

# Embedded image smart downsampling bounds (240 DPI physical ceiling, clamped 600..2200px)
_MAX_EMBED_IMAGE_PX = 2200
_MIN_EMBED_TARGET_PX = 600
_MAX_IMAGE_DPI = 240.0
_FAST_TEXT_DICT_FLAGS = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES

# Illegal XML 1.0 control characters (strictly preserves valid astral Unicode like 𠮷 / 𠀀)
_ILLEGAL_XML_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")

_LIST_START_RE = re.compile(
    r"^("
    r"[•●▪■◆◇○►▶✓✔★☆]\s*"
    r"|[-–—\*]\s+"
    r"|[\u2460-\u2473\u3251-\u325f\u32b1-\u32bf\u2776-\u277f]\s*"
    r"|[\u2474-\u249b\u3220-\u3229\u3280-\u3289]\s*"
    r"|\d{1,3}(?:\.\d{1,3}){0,2}[.、)）]\s*"
    r"|[（(]\d{1,3}[)）]\s*"
    r"|[A-Za-z][.)）]\s+"
    r"|[（(][A-Za-z][)）]\s*"
    r"|[一二三四五六七八九十]+[、.．]\s*"
    r"|[（(][一二三四五六七八九十]+[)）]\s*"
    r")"
)
_SECTION_CLAUSE_START_RE = re.compile(r"^第[一二三四五六七八九十百千0-9]+[章节条款节篇部]\s*")
_HEADING_NUM_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千0-9]+[章节篇部]\b"
    r"|[一二三四五六七八九十]+[、.．]"
    r"|[（(][一二三四五六七八九十]+[)）]"
    r"|\d+(?:\.\d+){0,2}\s+\S)"
)
_SENTENCE_END_CHARS = set("。！？.!?:：；;…")
_ORPHAN_CLOSE_PUNCT_CHARS = set("，。、；：？！）】》」』”’〉〕〗.,;:?!)")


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
    return clean_cjk_fake_spaces(_sanitize_xml_text(text))


def _strip_subset_prefix(font_name: str) -> str:
    return strip_subset_prefix(font_name.lstrip("/")) if font_name else ""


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


def _compute_proportional_target_size(w: int, h: int, max_target_px: int) -> tuple[int, int]:
    """Compute downsampled (new_w, new_h) <= max_target_px locking aspect ratio error < 0.2%."""
    max_dim = max(w, h)
    if max_dim <= max_target_px or w <= 0 or h <= 0:
        return w, h

    orig_ar = w / float(h)
    lo = max(16, max_target_px - 10)
    hi = min(max_dim, max_target_px)
    best_pair = (max(1, int(round(w * max_target_px / float(max_dim)))), max(1, int(round(h * max_target_px / float(max_dim)))))
    best_err = abs((best_pair[0] / float(best_pair[1])) - orig_ar) / orig_ar

    for cand_max in range(hi, lo - 1, -1):
        if w >= h:
            nw = cand_max
            nh = max(1, int(round(h * (cand_max / float(w)))))
        else:
            nh = cand_max
            nw = max(1, int(round(w * (cand_max / float(h)))))
        err = abs((nw / float(nh)) - orig_ar) / orig_ar
        if err < best_err:
            best_err = err
            best_pair = (nw, nh)
            if err < 0.0005:
                break
    return best_pair


def _is_low_color_graphic(rgb_img: Image.Image) -> bool:
    """Return True if RGB image is a small/low-color chart, diagram, or UI screenshot suited for PNG."""
    w, h = rgb_img.size
    if w * h < 160_000:
        return True
    sw = min(w, 96)
    sh = min(h, 96)
    sample = rgb_img.resize((max(1, sw), max(1, sh)), Image.Resampling.BILINEAR)
    try:
        raw = sample.tobytes()
        uniq = len({raw[i : i + 3] for i in range(0, len(raw), 3)})
        return uniq <= 1024
    finally:
        sample.close()


def _pil_to_safe_rgb_bytes(
    img: Image.Image,
    *,
    prefer_jpeg: bool = False,
    force_jpeg: bool = False,
    had_alpha: bool = False,
    display_w_pt: float = 0.0,
    display_h_pt: float = 0.0,
) -> tuple[bytes, str, int, int]:
    """Composite any alpha onto pure white, downsample to <=240 DPI (600..2200px), and content-aware encode."""
    work = img
    src_has_alpha = (
        had_alpha
        or work.mode in ("RGBA", "LA", "PA")
        or (work.mode == "P" and "transparency" in work.info)
    )
    try:
        if work.mode in ("RGBA", "LA", "PA") or (work.mode == "P" and "transparency" in work.info):
            rgba = work.convert("RGBA")
            white = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            work = Image.alpha_composite(white, rgba).convert("RGB")
            rgba.close()
            white.close()
        elif work.mode != "RGB":
            work = work.convert("RGB")

        w, h = work.size
        if display_w_pt > 1.0 or display_h_pt > 1.0:
            phys_pt = max(float(display_w_pt), float(display_h_pt))
            dpi_cap = int(round((phys_pt / 72.0) * _MAX_IMAGE_DPI))
            max_cap = max(_MIN_EMBED_TARGET_PX, min(_MAX_EMBED_IMAGE_PX, dpi_cap))
        else:
            max_cap = _MAX_EMBED_IMAGE_PX

        if max(w, h) > max_cap:
            new_w, new_h = _compute_proportional_target_size(w, h, max_cap)
            resized = work.resize((new_w, new_h), Image.Resampling.LANCZOS)
            if work is not img:
                work.close()
            work = resized
            w, h = work.size

        use_jpeg = False
        if force_jpeg:
            use_jpeg = True
        elif not src_has_alpha:
            if prefer_jpeg and w * h >= 160_000:
                use_jpeg = True
            elif not _is_low_color_graphic(work):
                use_jpeg = True

        bio = io.BytesIO()
        if use_jpeg:
            work.save(bio, format="JPEG", quality=85, optimize=True, subsampling=0)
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
    dpi = max(140, min(240, int(dpi_raster or 200)))
    disp_w_pt = max(1.0, float(img_rect.width))
    disp_h_pt = max(1.0, float(img_rect.height))

    # If image has SMask, CMYK (colorspace >= 4), or standard xref stream, decode via Pixmap
    if xref > 0:
        try:
            raw_pix = pymupdf.Pixmap(fitz_doc, xref)
            try:
                is_cmyk = (raw_pix.n - raw_pix.alpha) >= 4
                if smask > 0:
                    base_rgb = (
                        pymupdf.Pixmap(pymupdf.csRGB, raw_pix)
                        if (raw_pix.n != 3 or raw_pix.alpha)
                        else raw_pix
                    )
                    mask_pix = pymupdf.Pixmap(fitz_doc, smask)
                    try:
                        if mask_pix.n > 1:
                            mask_gray = pymupdf.Pixmap(pymupdf.csGRAY, mask_pix)
                            del mask_pix
                            mask_pix = mask_gray
                        if base_rgb.width == mask_pix.width and base_rgb.height == mask_pix.height:
                            rgba_pix = pymupdf.Pixmap(base_rgb, mask_pix)
                            pil_img = _pixmap_to_pil(rgba_pix)
                            try:
                                return _pil_to_safe_rgb_bytes(
                                    pil_img,
                                    had_alpha=True,
                                    display_w_pt=disp_w_pt,
                                    display_h_pt=disp_h_pt,
                                )
                            finally:
                                pil_img.close()
                    finally:
                        del mask_pix
                        if base_rgb is not raw_pix:
                            del base_rgb
                elif is_cmyk or raw_pix.alpha or colorspace_int >= 4:
                    has_al = bool(raw_pix.alpha)
                    pil_img = _pixmap_to_pil(raw_pix)
                    try:
                        return _pil_to_safe_rgb_bytes(
                            pil_img,
                            had_alpha=has_al,
                            display_w_pt=disp_w_pt,
                            display_h_pt=disp_h_pt,
                        )
                    finally:
                        pil_img.close()
                else:
                    pil_img = _pixmap_to_pil(raw_pix)
                    try:
                        return _pil_to_safe_rgb_bytes(
                            pil_img,
                            had_alpha=False,
                            display_w_pt=disp_w_pt,
                            display_h_pt=disp_h_pt,
                        )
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
            return _pil_to_safe_rgb_bytes(
                pil_img,
                had_alpha=(smask > 0),
                display_w_pt=disp_w_pt,
                display_h_pt=disp_h_pt,
            )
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
    max_px: int = 3600,
) -> Image.Image:
    """Render page upright to RGB PIL Image via PyMuPDF (with pypdfium2 fallback)."""
    clamped_dpi = max(140, min(320, int(dpi or 300)))
    # Clamp zoom so gigantic pages don't allocate huge bitmaps or exceed OCR dimension guardrails
    cap_px = max(1000, min(4096, int(max_px or 3600)))
    max_side_pt = max(float(fitz_page.rect.width), float(fitz_page.rect.height), 1.0)
    est_px = max_side_pt * (clamped_dpi / 72.0)
    if est_px > float(cap_px):
        clamped_dpi = max(100, int(clamped_dpi * (float(cap_px) / est_px)))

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


def _rgb_float_to_hex(color: Any) -> str | None:
    if not color or not isinstance(color, (tuple, list)):
        return None
    if len(color) == 3:
        r, g, b = (int(round(max(0.0, min(1.0, float(c))) * 255)) for c in color)
        if r >= 250 and g >= 250 and b >= 250:
            return None
        return f"{r:02X}{g:02X}{b:02X}"
    if len(color) == 1:
        g = int(round(max(0.0, min(1.0, float(color[0]))) * 255))
        if g >= 250:
            return None
        return f"{g:02X}{g:02X}{g:02X}"
    return None


def _annot_target_bboxes(annot: Any, page_rect: pymupdf.Rect) -> list[BBox]:
    """Extract quadpoint bboxes (or fallback rect) for Highlight/StrikeOut/Underline annotations."""
    boxes: list[BBox] = []
    try:
        verts = getattr(annot, "vertices", None)
        if verts and len(verts) >= 4 and len(verts) % 4 == 0:
            for i in range(0, len(verts), 4):
                pts = verts[i : i + 4]
                xs = [float(p[0]) if isinstance(p, (tuple, list)) else float(p.x) for p in pts]
                ys = [float(p[1]) if isinstance(p, (tuple, list)) else float(p.y) for p in pts]
                qr = pymupdf.Rect(min(xs), min(ys), max(xs), max(ys)) & page_rect
                if not qr.is_empty:
                    boxes.append((float(qr.x0), float(qr.y0), float(qr.x1), float(qr.y1)))
    except Exception:
        boxes = []
    if not boxes:
        try:
            ar = pymupdf.Rect(annot.rect) & page_rect
            if not ar.is_empty:
                boxes.append((float(ar.x0), float(ar.y0), float(ar.x1), float(ar.y1)))
        except Exception:
            pass
    return boxes


def _extract_page_style_cues(
    fitz_page: pymupdf.Page,
    table_bboxes: Sequence[BBox],
    *,
    body_clip_bbox: BBox | None = None,
) -> tuple[
    list[tuple[float, float, float]],
    list[tuple[BBox, str]],
    list[BBox],
    list[BBox],
]:
    """Extract (horiz_strokes, highlight_fills, strikeout_boxes, underline_boxes) outside tables."""
    rect = (pymupdf.Rect(body_clip_bbox) & fitz_page.rect) if body_clip_bbox is not None else fitz_page.rect
    if rect.is_empty:
        return [], [], [], []
    page_w = max(float(rect.width), 1.0)
    horiz_strokes: list[tuple[float, float, float]] = []
    highlight_fills: list[tuple[BBox, str]] = []
    strikeout_boxes: list[BBox] = []
    underline_boxes: list[BBox] = []

    try:
        drawings = fitz_page.get_drawings()
    except Exception:
        drawings = []

    for d in drawings:
        stroke_col = d.get("color")
        fill_col = d.get("fill")
        if stroke_col is None and fill_col is None:
            continue

        # 1. Inline background highlight fills (non-white light/pastel pills & marker rectangles)
        if fill_col is not None:
            fill_hex = _rgb_float_to_hex(fill_col)
            drect = d.get("rect")
            if fill_hex and drect is not None:
                dr = pymupdf.Rect(drect) & rect
                if not dr.is_empty and 4.0 <= dr.width <= page_w * 0.92 and 5.0 <= dr.height <= 36.0:
                    cx, cy = (float(dr.x0) + float(dr.x1)) * 0.5, (float(dr.y0) + float(dr.y1)) * 0.5
                    if not _point_in_any_bbox(cx, cy, table_bboxes, pad=2.0):
                        r_v = int(fill_hex[0:2], 16)
                        g_v = int(fill_hex[2:4], 16)
                        b_v = int(fill_hex[4:6], 16)
                        lum = 0.299 * r_v + 0.587 * g_v + 0.114 * b_v
                        if lum >= 115.0:
                            highlight_fills.append(((float(dr.x0), float(dr.y0), float(dr.x1), float(dr.y1)), fill_hex))

        # 2. Thin horizontal strokes & thin filled bars (underline / strikethrough candidates)
        for item in d.get("items") or ():
            if not item:
                continue
            if item[0] == "l" and len(item) >= 3:
                p1, p2 = item[1], item[2]
                if abs(p2.y - p1.y) <= 1.8 and 5.0 <= abs(p2.x - p1.x) <= page_w * 0.90:
                    x0, x1 = min(float(p1.x), float(p2.x)), max(float(p1.x), float(p2.x))
                    y = (float(p1.y) + float(p2.y)) * 0.5
                    if not (rect.y0 <= y <= rect.y1 and x1 >= rect.x0 and x0 <= rect.x1):
                        continue
                    if not _point_in_any_bbox((x0 + x1) * 0.5, y, table_bboxes, pad=2.0):
                        horiz_strokes.append((x0, y, x1))
            elif item[0] == "re" and len(item) >= 2:
                rr = pymupdf.Rect(item[1]) & rect
                if not rr.is_empty and 0.2 <= rr.height <= 2.6 and 5.0 <= rr.width <= page_w * 0.90:
                    x0, x1 = float(rr.x0), float(rr.x1)
                    y = (float(rr.y0) + float(rr.y1)) * 0.5
                    if not _point_in_any_bbox((x0 + x1) * 0.5, y, table_bboxes, pad=2.0):
                        horiz_strokes.append((x0, y, x1))

    # 3. PDF /Highlight, /StrikeOut, /Underline annotations
    try:
        for annot in fitz_page.annots() or ():
            atype = getattr(annot, "type", None) or (-1, "")
            acode = int(atype[0]) if len(atype) >= 1 and atype[0] is not None else -1
            aname = str(atype[1] if len(atype) >= 2 else "").lower()
            tboxes = _annot_target_bboxes(annot, rect)
            if not tboxes:
                continue
            if acode == 8 or "highlight" in aname:
                cols = getattr(annot, "colors", None) or {}
                h_hex = _rgb_float_to_hex(cols.get("stroke") or cols.get("fill")) or "FFF176"
                for tb in tboxes:
                    if not _point_in_any_bbox((tb[0] + tb[2]) * 0.5, (tb[1] + tb[3]) * 0.5, table_bboxes, pad=1.0):
                        highlight_fills.append((tb, h_hex))
            elif acode == 11 or "strike" in aname:
                strikeout_boxes.extend(tboxes)
            elif acode in (9, 10) or "underline" in aname or "squiggly" in aname:
                underline_boxes.extend(tboxes)
    except Exception:
        pass

    return horiz_strokes, highlight_fills, strikeout_boxes, underline_boxes


def _span_is_underlined(
    bbox: BBox,
    underline_segs: list[tuple[float, float, float]],
) -> bool:
    if not underline_segs:
        return False
    sx0, sy0, sx1, sy1 = bbox
    sw = max(sx1 - sx0, 1.0)
    sh = max(sy1 - sy0, 4.0)
    y_min = max(sy0 + sh * 0.76, sy1 - 2.5)
    for ux0, uy, ux1 in underline_segs:
        if y_min <= uy <= (sy1 + 3.0):
            ov = max(0.0, min(sx1, ux1) - max(sx0, ux0))
            if ov / sw >= 0.68:
                return True
    return False


def _span_is_struck(
    bbox: BBox,
    horiz_segs: list[tuple[float, float, float]],
) -> bool:
    if not horiz_segs:
        return False
    sx0, sy0, sx1, sy1 = bbox
    sw = max(sx1 - sx0, 1.0)
    sh = max(sy1 - sy0, 4.0)
    y_lo = sy0 + sh * 0.24
    y_hi = min(sy0 + sh * 0.73, sy1 - 2.6)
    if y_hi < y_lo:
        return False
    for ux0, uy, ux1 in horiz_segs:
        if y_lo <= uy <= y_hi:
            ov = max(0.0, min(sx1, ux1) - max(sx0, ux0))
            if ov / sw >= 0.65:
                return True
    return False


def _span_overlaps_boxes(bbox: BBox, boxes: Sequence[BBox], min_ratio: float = 0.45) -> bool:
    if not boxes:
        return False
    s_area = max(_bbox_area(bbox), 1.0)
    for b in boxes:
        if _bbox_inter_area(bbox, b) / s_area >= min_ratio:
            return True
    return False


def _span_highlight_hex(bbox: BBox, highlight_fills: Sequence[tuple[BBox, str]]) -> str | None:
    if not highlight_fills:
        return None
    s_area = max(_bbox_area(bbox), 1.0)
    best_hex: str | None = None
    best_ratio = 0.0
    for hbox, hhex in highlight_fills:
        ratio = _bbox_inter_area(bbox, hbox) / s_area
        if ratio >= 0.45 and ratio > best_ratio:
            best_ratio = ratio
            best_hex = hhex
    return best_hex


def _extract_native_text_lines(
    fitz_page: pymupdf.Page,
    suppression_bboxes: Sequence[BBox],
    options: ConvertOptions,
    removed_wm_texts: Sequence[str],
    horiz_strokes: list[tuple[float, float, float]],
    highlight_fills: Sequence[tuple[BBox, str]] = (),
    strikeout_boxes: Sequence[BBox] = (),
    underline_boxes: Sequence[BBox] = (),
    body_clip_bbox: BBox | None = None,
) -> list[dict[str, Any]]:
    """Extract visual text lines clipped to body_clip_bbox/page.rect, excluding suppressed tables/H-F/watermarks."""
    rect = (pymupdf.Rect(body_clip_bbox) & fitz_page.rect) if body_clip_bbox is not None else fitz_page.rect
    if rect.is_empty:
        return []
    wm_set = {_normalize_title_key(w) for w in removed_wm_texts if w}
    raw_lines: list[dict[str, Any]] = []

    # Extract with page.rect (not cropped to body_clip_bbox) so spans straddling a margin
    # evaluate their full unclipped center point rather than being sliced into partial chars.
    tdict = fitz_page.get_text("dict", clip=fitz_page.rect, flags=_FAST_TEXT_DICT_FLAGS)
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
            pending_fw_spaces = 0
            for sp in line.get("spans") or []:
                raw_txt = _sanitize_xml_text(str(sp.get("text") or ""))
                if not raw_txt:
                    continue
                if not raw_txt.strip():
                    # Track leading fullwidth space-only span (\u3000+) at line start
                    if not kept_spans and "\u3000" in raw_txt:
                        pending_fw_spaces += raw_txt.count("\u3000")
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                sr = pymupdf.Rect(sb) & fitz_page.rect
                if sr.is_empty:
                    continue
                sbbox: BBox = (float(sr.x0), float(sr.y0), float(sr.x1), float(sr.y1))
                cx = (float(sb[0]) + float(sb[2])) * 0.5
                cy = (float(sb[1]) + float(sb[3])) * 0.5
                if body_clip_bbox is not None:
                    if not (body_clip_bbox[0] <= cx <= body_clip_bbox[2] and body_clip_bbox[1] <= cy <= body_clip_bbox[3]):
                        continue

                # Intercept table & header/footer text BEFORE paragraph reconstruction
                if _point_in_any_bbox(cx, cy, suppression_bboxes, pad=2.0):
                    continue

                # Defense-in-depth tiled watermark check
                if options.remove_watermarks and wm_set:
                    if _normalize_title_key(raw_txt) in wm_set and _color_luminance(sp.get("color")) >= 135.0:
                        continue

                if pending_fw_spaces > 0 and not kept_spans:
                    raw_txt = ("\u3000" * pending_fw_spaces) + raw_txt
                    pending_fw_spaces = 0

                font_name = _strip_subset_prefix(str(sp.get("font") or ""))
                flags = int(sp.get("flags", 0))
                fl = font_name.lower()
                is_bold = bool(flags & 16) or any(
                    k in fl for k in ("bold", "heavy", "black", "demi", "semibold", "msyhbd", "simhei", "fzht")
                )
                is_italic = bool(flags & 2) or any(k in fl for k in ("italic", "oblique", "slant"))
                fs = round(max(4.5, min(72.0, float(sp.get("size", 10.5) or 10.5))), 1)
                color_hex = _int_color_to_hex(sp.get("color"))
                is_under = _span_is_underlined(sbbox, horiz_strokes) or _span_overlaps_boxes(sbbox, underline_boxes, 0.45)
                is_strike = _span_is_struck(sbbox, horiz_strokes) or _span_overlaps_boxes(sbbox, strikeout_boxes, 0.45)
                bg_hex = _span_highlight_hex(sbbox, highlight_fills)

                kept_spans.append(
                    {
                        "text": _clean_cjk_spaces(raw_txt),
                        "bbox": sbbox,
                        "font_name": font_name,
                        "font_size_pt": fs,
                        "flags": flags,
                        "bold": is_bold,
                        "italic": is_italic,
                        "underline": is_under,
                        "strikethrough": is_strike,
                        "bg_color_hex": bg_hex,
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
    in_column: bool = False,
) -> list[tuple[list[dict[str, Any]], bool]]:
    """Recursive XY-Cut returning ordered (leaf_items, is_narrow_column) partitions."""
    if not items:
        return []
    if len(items) == 1 or depth >= 6:
        return [(items, in_column)]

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
                return _xy_cut_partition(
                    left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                ) + _xy_cut_partition(
                    right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                )

        # Otherwise separate into spanning vs columnar horizontal bands!
        # Group consecutive bands that don't cross a shared center gutter so aligned 2-col paragraphs stay together!
        merged_bands = _coalesce_columnar_bands(bands, page_w, strict_multi_col=strict_multi_col)
        result: list[tuple[list[dict[str, Any]], bool]] = []
        for b in merged_bands:
            if len(b) == len(items):
                result.append((b, in_column))
            else:
                result.extend(
                    _xy_cut_partition(
                        b, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=in_column
                    )
                )
        return result

    # Step 2: Single horizontal band — try vertical gutter cut!
    cut_x = _find_vertical_gutter(items, page_w, strict_multi_col=strict_multi_col)
    if cut_x is not None:
        left = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 < cut_x]
        right = [it for it in items if (it["bbox"][0] + it["bbox"][2]) * 0.5 >= cut_x]
        if left and right:
            return _xy_cut_partition(
                left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
            ) + _xy_cut_partition(
                right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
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
                        left, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                    ) + _xy_cut_partition(
                        right, page_w, strict_multi_col=strict_multi_col, depth=depth + 1, in_column=True
                    )

    return [(items, in_column)]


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
            # If band is a single left-side tail line directly continuing a full-width paragraph
            # (e.g. wrapped short final line or lone closing punctuation '：'), keep it attached!
            if (
                curr_spanning_lines
                and len(band) == 1
                and band[0]["kind"] == "line"
                and band[0]["bbox"][0] < mid_x - 14.0
                and (band[0]["bbox"][1] - max(it["bbox"][3] for it in curr_spanning_lines)) <= 18.0
            ):
                curr_spanning_lines.append(band[0])
                continue
            if curr_spanning_lines:
                grouped.append(curr_spanning_lines)
                curr_spanning_lines = []
            curr_non_spanning.extend(band)

    if curr_spanning_lines:
        grouped.append(curr_spanning_lines)
    if curr_non_spanning:
        grouped.append(curr_non_spanning)

    # Re-expand any accidentally-joined two-column lines inside non-spanning groups
    expanded_groups: list[list[dict[str, Any]]] = []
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
        expanded_groups.append(expanded)

    # Coalesce adjacent pure-line groups when NEITHER group actually contains a multi-column vertical gutter
    # (prevents single-column pages from splitting short lines / lists away from neighboring full-width lines)
    final_groups: list[list[dict[str, Any]]] = []
    for grp in expanded_groups:
        if (
            final_groups
            and all(it["kind"] == "line" for it in final_groups[-1])
            and all(it["kind"] == "line" for it in grp)
            and _find_vertical_gutter(final_groups[-1], page_w, strict_multi_col=strict_multi_col) is None
            and _find_vertical_gutter(grp, page_w, strict_multi_col=strict_multi_col) is None
        ):
            final_groups[-1].extend(grp)
        else:
            final_groups.append(grp)

    return final_groups


def _merge_same_row_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Merge text line fragments (including shifted superscripts/subscripts) on the same visual line."""
    if len(lines) <= 1:
        return lines
    ordered = sorted(lines, key=lambda l: (l["bbox"][1], l["bbox"][0]))
    merged: list[dict[str, Any]] = [ordered[0]]
    for ln in ordered[1:]:
        prev = merged[-1]
        py0, py1 = prev["bbox"][1], prev["bbox"][3]
        cy0, cy1 = ln["bbox"][1], ln["bbox"][3]
        ov = min(py1, cy1) - max(py0, cy0)
        min_h = max(1.0, min(prev["h"], ln["h"]))
        max_h = max(prev["h"], ln["h"], 4.0)
        min_fs = min(prev["font_size_pt"], ln["font_size_pt"])
        max_fs = max(prev["font_size_pt"], ln["font_size_pt"], 1.0)

        # Allow smaller superscript/subscript fragments shifted slightly up/down to join their host line
        is_script_companion = (
            min_fs <= max_fs * 0.80
            and ov >= -1.5
            and abs(((py0 + py1) * 0.5) - ((cy0 + cy1) * 0.5)) <= max_h * 0.62
            and not any(
                min(a["bbox"][2], b["bbox"][2]) - max(a["bbox"][0], b["bbox"][0]) > 2.5
                for a in prev["spans"]
                for b in ln["spans"]
            )
        )
        if (ov / min_h >= 0.52) or is_script_companion:
            comb_spans = sorted(prev["spans"] + ln["spans"], key=lambda s: s["bbox"][0])
            bx0 = min(prev["bbox"][0], ln["bbox"][0])
            by0 = min(py0, cy0)
            bx1 = max(prev["bbox"][2], ln["bbox"][2])
            by1 = max(py1, cy1)
            prev["spans"] = comb_spans
            prev["bbox"] = (bx0, by0, bx1, by1)
            prev["h"] = max(4.0, by1 - by0)
            prev["font_size_pt"] = round(
                max(s["font_size_pt"] for s in comb_spans)
                if is_script_companion
                else statistics.median([s["font_size_pt"] for s in comb_spans]),
                1,
            )
        else:
            merged.append(ln)
    return merged


def _build_line_text_and_spans(line: dict[str, Any]) -> tuple[str, list[TextSpan], int]:
    """Convert raw PyMuPDF line spans into clean styled TextSpan list, full string, and leading \\u3000 count."""
    spans_raw = sorted(line["spans"], key=lambda s: s["bbox"][0])
    out_spans: list[TextSpan] = []
    parts: list[str] = []
    prev_x1: float | None = None
    prev_ch = ""
    prev_fs = 10.5
    prev_was_script = False
    prev_had_wide_trail = 0
    leading_fw_spaces = 0

    # Determine dominant baseline & font size on this line for superscript/subscript detection
    max_line_fs = max((float(s["font_size_pt"]) for s in spans_raw), default=10.5)
    base_candidates = [s for s in spans_raw if float(s["font_size_pt"]) >= max_line_fs * 0.82] or spans_raw
    base_fs = float(statistics.median([float(s["font_size_pt"]) for s in base_candidates]))
    base_y0 = float(statistics.median([float(s["bbox"][1]) for s in base_candidates]))
    base_y1 = float(statistics.median([float(s["bbox"][3]) for s in base_candidates]))
    base_cy = (base_y0 + base_y1) * 0.5
    base_h = max(6.0, base_y1 - base_y0)

    for sp in spans_raw:
        txt = sp["text"]
        if not txt:
            continue

        # Capture leading \u3000 fullwidth indent on the very first text span before stripping
        if not parts:
            m_fw = re.match(r"^[ \t]*(\u3000+)", txt)
            if m_fw:
                leading_fw_spaces += len(m_fw.group(1))
                txt = txt[m_fw.end() :]

        m_lead_sp = re.match(r"^([ ]+)", txt)
        m_trail_sp = re.search(r"([ ]+)$", txt)
        lead_sp_cnt = len(m_lead_sp.group(1)) if m_lead_sp else 0
        trail_sp_cnt = len(m_trail_sp.group(1)) if m_trail_sp else 0

        stripped = txt.strip(" \t\r\n\u3000")
        if not stripped:
            continue
        bx0, by0, bx1, by1 = sp["bbox"]
        fs = float(sp["font_size_pt"])
        sp_flags = int(sp.get("flags", 0))
        scy = (by0 + by1) * 0.5

        # Detect separate-glyph superscript / subscript (e.g. m², H₂O, 10⁻⁵, 文献[1])
        is_sup = False
        is_sub = False
        if len(spans_raw) >= 2 and len(stripped) <= 12 and (
            fs <= base_fs * 0.80 or (bool(sp_flags & 1) and fs < base_fs * 0.94)
        ):
            if scy <= base_cy - base_h * 0.10 or by1 <= base_y1 - base_h * 0.14 or (bool(sp_flags & 1) and scy <= base_cy):
                is_sup = True
            elif scy >= base_cy + base_h * 0.10 or (by1 >= base_y1 + base_h * 0.06 and by0 >= base_y0 + base_h * 0.18):
                is_sub = True

        # Compensate font size so Word vertAlign doesn't shrink an already-small PDF glyph twice
        emit_fs = round(min(base_fs, max(fs, fs / 0.62)), 1) if (is_sup or is_sub) else fs

        prefix_space = ""
        if parts and prev_x1 is not None:
            gap = bx0 - prev_x1
            curr_ch = stripped[0]
            boundary_spaces = prev_had_wide_trail + lead_sp_cnt
            if "\t" in txt[: max(1, lead_sp_cnt + 1)]:
                prefix_space = "\t"
            elif boundary_spaces >= 3:
                prefix_space = " " * min(12, boundary_spaces)
            elif (is_sup or is_sub or prev_was_script) and gap <= base_fs * 0.45:
                prefix_space = ""
            elif _is_cjk_char(prev_ch) and _is_cjk_char(curr_ch):
                max_f = max(prev_fs, emit_fs)
                if gap >= max_f * 1.45:
                    n_col_sp = max(3, min(12, int(round(gap / max(3.5, max_f * 0.45)))))
                    prefix_space = " " * n_col_sp
            elif _is_cjk_char(prev_ch) or _is_cjk_char(curr_ch):
                max_f = max(prev_fs, emit_fs)
                if gap >= max_f * 1.65:
                    n_col_sp = max(3, min(12, int(round(gap / max(3.5, max_f * 0.45)))))
                    prefix_space = " " * n_col_sp
                elif gap > max_f * 0.75:
                    prefix_space = " "
            else:
                if gap > max(prev_fs, emit_fs) * 0.16 or lead_sp_cnt >= 1:
                    prefix_space = " "

        piece = prefix_space + stripped
        parts.append(piece)

        is_strike = bool(sp.get("strikethrough", False))
        bg_hex = sp.get("bg_color_hex")

        # Coalesce adjacent spans ONLY when all character & rich style attributes match
        if (
            out_spans
            and out_spans[-1].bold == sp["bold"]
            and out_spans[-1].italic == sp["italic"]
            and out_spans[-1].underline == sp["underline"]
            and out_spans[-1].strikethrough == is_strike
            and out_spans[-1].superscript == is_sup
            and out_spans[-1].subscript == is_sub
            and out_spans[-1].bg_color_hex == bg_hex
            and out_spans[-1].color_hex == sp["color_hex"]
            and abs(out_spans[-1].font_size_pt - emit_fs) < 0.2
            and out_spans[-1].font_name == sp["font_name"]
        ):
            out_spans[-1].text += piece
        else:
            out_spans.append(
                TextSpan(
                    text=piece,
                    font_name=sp["font_name"],
                    font_size_pt=emit_fs,
                    bold=sp["bold"],
                    italic=sp["italic"],
                    underline=sp["underline"],
                    color_hex=sp["color_hex"],
                    bbox=sp["bbox"],
                    superscript=is_sup,
                    subscript=is_sub,
                    strikethrough=is_strike,
                    bg_color_hex=bg_hex,
                )
            )
        prev_x1 = bx1
        prev_ch = stripped[-1]
        prev_fs = emit_fs
        prev_was_script = is_sup or is_sub
        prev_had_wide_trail = trail_sp_cnt

    return "".join(parts), out_spans, leading_fw_spaces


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
        txt, tspans, fw_spaces = _build_line_text_and_spans(ln)
        if not txt.strip():
            continue
        bx0, by0, bx1, by1 = ln["bbox"]
        lw = max(1.0, bx1 - bx0)
        line_fs = float(ln["font_size_pt"])
        fw_indent_pt = round(fw_spaces * line_fs, 1) if fw_spaces > 0 else 0.0

        tot_chars = max(1, sum(len(s.text.strip()) for s in tspans))
        bold_chars = sum(len(s.text.strip()) for s in tspans if s.bold)
        italic_chars = sum(len(s.text.strip()) for s in tspans if s.italic)
        is_bold = (bold_chars / tot_chars) >= 0.65
        is_italic = (italic_chars / tot_chars) >= 0.65

        # Alignment inference relative to page / column body bounds
        align = "left"
        col_center = (region_left + region_right) * 0.5
        page_center = page_w * 0.5
        line_center = (bx0 + bx1) * 0.5
        left_gap = bx0 - region_left
        right_gap = region_right - bx1
        if lw < col_w * 0.86 and fw_spaces == 0:
            center_ref = page_center if is_full_width_col else col_center
            centered_to_ref = abs(line_center - center_ref) <= max(12.0, col_w * 0.06)
            balanced_margins = abs(left_gap - right_gap) <= max(14.0, col_w * 0.06)
            if (centered_to_ref or balanced_margins) and left_gap >= max(12.0, col_w * 0.05) and right_gap >= max(12.0, col_w * 0.05):
                align = "center"
            elif abs(bx1 - region_right) <= max(12.0, col_w * 0.05) and bx0 > col_center:
                align = "right"

        m_list = _LIST_START_RE.match(txt.lstrip()) if align == "left" and fw_spaces == 0 else None
        list_marker = m_list.group(1) if m_list else ""

        enriched.append(
            {
                "text": txt,
                "spans": tspans,
                "bbox": (bx0, by0, bx1, by1),
                "h": ln["h"],
                "fs": line_fs,
                "bold": is_bold,
                "italic": is_italic,
                "align": align,
                "fw_indent_pt": fw_indent_pt,
                "list_marker": list_marker,
            }
        )

    if not enriched:
        return []

    # Group visual lines into logical paragraphs (preserving hanging list continuations & trailing punctuation)
    groups: list[list[dict[str, Any]]] = [[enriched[0]]]
    for curr in enriched[1:]:
        prev = groups[-1][-1]
        grp_head = groups[-1][0]
        v_gap = curr["bbox"][1] - prev["bbox"][3]
        prev_h = max(prev["h"], prev["fs"], 8.0)

        curr_stripped = curr["text"].strip()
        is_orphan_close_punct = bool(
            curr_stripped
            and (
                curr_stripped[0] in _ORPHAN_CLOSE_PUNCT_CHARS
                or all(ch in _ORPHAN_CLOSE_PUNCT_CHARS for ch in curr_stripped)
            )
        )

        same_fs = abs(curr["fs"] - prev["fs"]) <= 1.3 or is_orphan_close_punct
        same_align = (curr["align"] == prev["align"]) or is_orphan_close_punct
        heading_like_prev = (
            prev["fs"] >= body_fs * 1.18
            or (prev["bold"] and not curr["bold"] and len(prev["text"]) <= 60)
            or (_normalize_title_key(prev["text"]) in toc_map)
        )
        heading_like_curr = (
            (curr["fs"] >= body_fs * 1.18 and not is_orphan_close_punct)
            or (_normalize_title_key(curr["text"]) in toc_map)
        )

        list_start = bool(curr["list_marker"]) or bool(_SECTION_CLAUSE_START_RE.match(curr_stripped))

        eff_curr_x0 = curr["bbox"][0] + curr["fw_indent_pt"]
        eff_prev_x0 = prev["bbox"][0] + prev["fw_indent_pt"]

        # Check if current group started as a list item and curr is its hanging-indented continuation line!
        in_hanging_list = (
            bool(grp_head["list_marker"])
            and not list_start
            and not heading_like_curr
            and not heading_like_prev
            and curr["fw_indent_pt"] == 0.0
            and (grp_head["bbox"][0] - 3.0) <= curr["bbox"][0] <= (grp_head["bbox"][0] + max(prev["fs"] * 3.4, 38.0))
            and not (
                prev["text"].rstrip()[-1:] in ("。", "！", "？", ".", "!", "?")
                and (region_right - prev["bbox"][2]) > max(col_w * 0.14, prev["fs"] * 2.2)
            )
        )

        indented_start = (
            not in_hanging_list
            and not is_orphan_close_punct
            and curr["align"] == "left"
            and (eff_curr_x0 - region_left) >= max(body_fs * 1.2, 12.0)
            and (eff_curr_x0 - eff_prev_x0) >= max(body_fs * 0.8, 8.0)
        )

        prev_ends_sent = bool(prev["text"].rstrip() and prev["text"].rstrip()[-1] in _SENTENCE_END_CHARS)
        prev_short_and_done = (
            not is_orphan_close_punct
            and prev["align"] == "left"
            and (region_right - prev["bbox"][2]) > max(col_w * 0.18, body_fs * 3.0)
            and (prev_ends_sent or len(prev["text"]) <= 35)
        )
        prev_very_short = (
            not is_orphan_close_punct
            and prev["align"] == "left"
            and (region_right - prev["bbox"][2]) > max(col_w * 0.35, body_fs * 6.0)
        )

        # Allow official-document 1.5x-1.8x line spacing (e.g. 16pt FangSong on 28pt pitch -> v_gap ~12pt)
        max_v_gap = max(prev_h * (1.05 if not prev_ends_sent else 0.78), prev["fs"] * (1.08 if not prev_ends_sent else 0.82), 8.0)
        if is_orphan_close_punct:
            max_v_gap = max(prev_h * 1.55, prev["fs"] * 1.65, 18.0)

        can_merge = (
            same_fs
            and same_align
            and (curr["align"] == "left" or is_orphan_close_punct)
            and not heading_like_prev
            and not heading_like_curr
            and not indented_start
            and not list_start
            and not prev_short_and_done
            and not prev_very_short
            and (-prev_h * 0.30 <= v_gap <= max_v_gap)
        )

        if can_merge:
            groups[-1].append(curr)
        else:
            groups.append([curr])

    paragraphs: list[ParagraphBlock] = []
    prev_grp_y1: float | None = None

    for grp in groups:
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
                        superscript=first_sp.superscript,
                        subscript=first_sp.subscript,
                        strikethrough=first_sp.strikethrough,
                        bg_color_hex=first_sp.bg_color_hex,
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

        # Justify multi-line body paragraphs whose non-final wrapped lines align to the right margin
        if align == "left" and heading_level == 0 and len(grp) >= 2:
            non_final = grp[:-1]
            if all((region_right - it["bbox"][2]) <= max(avg_fs * 2.3, col_w * 0.085) for it in non_final):
                if (max(it["bbox"][2] for it in non_final) - min(it["bbox"][2] for it in non_final)) <= max(avg_fs * 1.6, 18.0):
                    align = "justify"

        # Compute hanging list indents vs standard first-line indent
        first_indent = 0.0
        left_indent = 0.0
        hanging_indent = 0.0
        marker = grp[0]["list_marker"]
        is_list_para = (
            bool(marker)
            and heading_level == 0
            and align in ("left", "justify")
            and not (is_bold and len(grp) == 1 and avg_fs > body_fs * 1.08 and not full_text.rstrip().endswith(("。", "；", ";", ".")))
        )

        if is_list_para:
            marker_x_off = max(0.0, grp[0]["bbox"][0] - region_left)
            if len(grp) >= 2 and grp[1]["bbox"][0] > grp[0]["bbox"][0] + 3.0:
                hang_pt = min(avg_fs * 3.5, grp[1]["bbox"][0] - grp[0]["bbox"][0])
            else:
                em_units = sum(1.0 if _is_cjk_char(c) else 0.55 for c in marker)
                hang_pt = max(avg_fs * 1.25, min(avg_fs * 2.8, em_units * avg_fs))
            hanging_indent = round(hang_pt, 1)
            left_indent = round(marker_x_off + hang_pt, 1)
        elif align in ("left", "justify") and heading_level == 0:
            geom_delta = max(0.0, grp[0]["bbox"][0] - region_left)
            fw_pt = float(grp[0].get("fw_indent_pt", 0.0))
            raw_delta = fw_pt if (fw_pt > 0.0 and geom_delta < avg_fs * 0.8) else geom_delta
            if avg_fs * 1.6 <= raw_delta <= avg_fs * 2.45:
                first_indent = round(avg_fs * 2.0, 1)
            elif avg_fs * 1.15 <= raw_delta <= avg_fs * 4.0:
                first_indent = round(raw_delta, 1)

        # Restore line spacing & inter-paragraph spacing from measured PDF metrics
        line_sp = 1.15
        if len(grp) >= 2:
            steps = [
                ((grp[i]["bbox"][1] + grp[i]["bbox"][3]) * 0.5) - ((grp[i - 1]["bbox"][1] + grp[i - 1]["bbox"][3]) * 0.5)
                for i in range(1, len(grp))
            ]
            valid_steps = [s for s in steps if s > avg_fs * 0.8]
            if valid_steps:
                med_step = statistics.median(valid_steps)
                line_sp = round(max(1.08, min(2.0, med_step / max(6.0, avg_fs * 1.15))), 2)

        if heading_level == 1:
            sp_before = 8.0
        elif heading_level in (2, 3):
            sp_before = 5.0
        elif prev_grp_y1 is not None:
            inter_gap = max(0.0, by0 - prev_grp_y1)
            extra_gap = inter_gap - max(3.0, avg_fs * 0.42)
            sp_before = round(min(18.0, extra_gap * 0.75), 1) if extra_gap >= 3.0 else 0.0
        else:
            sp_before = 0.0

        sp_after = 6.0 if heading_level else (2.5 if is_list_para else 4.0)
        prev_grp_y1 = by1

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
                space_before_pt=sp_before,
                space_after_pt=sp_after,
                line_spacing=line_sp,
                first_line_indent_pt=first_indent,
                left_indent_pt=left_indent,
                hanging_indent_pt=hanging_indent,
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
    *,
    body_clip_bbox: BBox | None = None,
) -> list[ImageBlock]:
    """Extract all visible non-duplicate images safely as sRGB PNG/JPEG with exact visual dimensions."""
    if not options.keep_images:
        return []

    rect = fitz_page.rect
    page_area = max(float(rect.width * rect.height), 1.0)
    skip_full_bg = analysis.page_type == PageType.HYBRID_OCR
    blocks: list[ImageBlock] = []
    seen_bboxes: list[BBox] = []

    def _outside_body_zone(ib: BBox) -> bool:
        if body_clip_bbox is None:
            return False
        inter = _bbox_inter_area(ib, body_clip_bbox)
        if inter <= 0.0:
            return True
        area = max(_bbox_area(ib), 1.0)
        icx_v = (ib[0] + ib[2]) * 0.5
        icy_v = (ib[1] + ib[3]) * 0.5
        in_center = body_clip_bbox[0] <= icx_v <= body_clip_bbox[2] and body_clip_bbox[1] <= icy_v <= body_clip_bbox[3]
        if area < page_area * 0.15 and not in_center and (inter / area) < 0.25:
            return True
        return False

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

        if _outside_body_zone(ibbox):
            continue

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
        if _outside_body_zone(rr.bbox):
            continue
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
        header_rows=et.header_rows,
        has_inside_h=et.has_inside_h,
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

    src_pno = int(getattr(geom, "source_page_index", page_index))
    r_body, r_hdr, r_ftr = resolve_page_zones(
        getattr(options, "zones", None),
        src_pno,
        is_landscape=bool(geom.is_landscape),
    )
    pt_body = zone_to_page_pt_bbox(r_body, fitz_page.rect)
    pt_hdr = zone_to_page_pt_bbox(r_hdr, fitz_page.rect)
    pt_ftr = zone_to_page_pt_bbox(r_ftr, fitz_page.rect)

    # Build text suppression bboxes: ALL tables (active + continued_from_prev) + stripped H/F
    suppression_bboxes: list[BBox] = [t.bbox for t in page_tables]
    if pt_body is None and options.hf_mode != HeaderFooterMode.KEEP_BODY:
        suppression_bboxes.extend(pre.meta.header_footer.header_bboxes_by_page.get(page_index, []))
        suppression_bboxes.extend(pre.meta.header_footer.footer_bboxes_by_page.get(page_index, []))

    horiz_strokes, highlight_fills, strike_boxes, under_boxes = _extract_page_style_cues(
        fitz_page, [t.bbox for t in page_tables], body_clip_bbox=pt_body
    )
    text_lines = _extract_native_text_lines(
        fitz_page,
        suppression_bboxes,
        options,
        pre.meta.removed_watermark_texts,
        horiz_strokes,
        highlight_fills=highlight_fills,
        strikeout_boxes=strike_boxes,
        underline_boxes=under_boxes,
        body_clip_bbox=pt_body,
    )
    img_blocks = _extract_native_images(
        fitz_doc,
        fitz_page,
        page_index,
        pre,
        options,
        analysis,
        [t.bbox for t in page_tables],
        body_clip_bbox=pt_body,
    )

    hdr_rec = (
        extract_native_band_record(
            fitz_page,
            pt_hdr,
            page_index=page_index,
            source_page_index=src_pno,
            is_header=True,
        )
        if pt_hdr is not None
        else None
    )
    ftr_rec = (
        extract_native_band_record(
            fitz_page,
            pt_ftr,
            page_index=page_index,
            source_page_index=src_pno,
            is_header=False,
        )
        if pt_ftr is not None
        else None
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

    # Compute page-wide body left/right bounds so full-width header/title partitions recognize centering accurately
    default_left = min(72.0, max(24.0, float(geom.margin_left_pt)))
    default_right = max(default_left + 120.0, page_w - min(72.0, max(24.0, float(geom.margin_right_pt))))
    all_x0_vals = [l["bbox"][0] for l in text_lines] + [t.bbox[0] for t in active_tables]
    all_x1_vals = [l["bbox"][2] for l in text_lines] + [t.bbox[2] for t in active_tables]
    if all_x0_vals and all_x1_vals and (max(all_x1_vals) - min(all_x0_vals)) >= page_w * 0.55:
        page_body_left = min(all_x0_vals)
        page_body_right = max(all_x1_vals)
    elif all_x0_vals and all_x1_vals:
        page_body_left = min(min(all_x0_vals), default_left)
        page_body_right = max(max(all_x1_vals), default_right)
    else:
        page_body_left, page_body_right = default_left, default_right

    partitions = _xy_cut_partition(
        layout_items,
        page_w,
        strict_multi_col=options.multi_column_strict,
    )

    ordered_blocks: list[PageBlock] = []
    for part, is_narrow_col in partitions:
        part.sort(key=lambda it: (it["bbox"][1], it["bbox"][0]))
        part_lines = [it["payload"] for it in part if it["kind"] == "line"]
        if is_narrow_col and part_lines:
            p_left = min(l["bbox"][0] for l in part_lines)
            p_right = max(l["bbox"][2] for l in part_lines)
        elif part_lines:
            p_left = min(page_body_left, min(l["bbox"][0] for l in part_lines))
            p_right = max(page_body_right, max(l["bbox"][2] for l in part_lines))
        else:
            p_left, p_right = page_body_left, page_body_right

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

    page_ir = PageIR(
        page_index=page_index,
        geometry=geom,
        blocks=ordered_blocks,
        source_kind="native",
        header_text=hdr_rec.text if hdr_rec is not None else "",
        footer_text=ftr_rec.text if ftr_rec is not None else "",
        has_page_header=(bool(hdr_rec.text.strip()) if hdr_rec is not None else True),
    )
    if hdr_rec is not None:
        setattr(page_ir, "_zone_hdr_rec", hdr_rec)
    if ftr_rec is not None:
        setattr(page_ir, "_zone_ftr_rec", ftr_rec)
    return page_ir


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
    """Render entire page as a compact high-res sRGB JPEG ImageBlock (never outputs an empty page)."""
    pil_img = _render_page_rgb(fitz_page, dpi=dpi, pdf_bytes=pdf_bytes, page_index=page_index)
    try:
        img_bytes, mime, w_px, h_px = _pil_to_safe_rgb_bytes(
            pil_img,
            force_jpeg=True,
            display_w_pt=geom.width_pt,
            display_h_pt=geom.height_pt,
        )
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


def _is_blank_scan_image(img_rgb: Any) -> bool:
    """Safe wrapper calling image_enhance.is_effectively_blank_image with defensive fallback."""
    if img_rgb is None:
        return False
    try:
        from inkflow_pdf.engine.ocr.image_enhance import is_effectively_blank_image

        return bool(is_effectively_blank_image(img_rgb))
    except Exception:
        from inkflow_pdf.engine.book_filter import _is_effectively_blank_fallback

        return bool(_is_effectively_blank_fallback(img_rgb))


def _enhance_scan_image(img_rgb: Any) -> Any:
    """Safe wrapper calling image_enhance.enhance_scan_for_ocr with defensive fallback."""
    if img_rgb is None:
        return img_rgb
    try:
        from inkflow_pdf.engine.ocr.image_enhance import enhance_scan_for_ocr

        return enhance_scan_for_ocr(img_rgb)
    except Exception:
        return img_rgb


def _ocr_long_edge_guardrail(ocr: OCRBackend | None) -> int:
    """Return dynamic long-edge pixel cap from ocr.max_image_dimension (default 3600, up to 4096)."""
    raw_dim = 0
    if ocr is not None:
        raw_dim = int(
            getattr(ocr, "max_image_dimension", 0)
            or getattr(ocr, "_max_dim", 0)
            or 0
        )
    if raw_dim <= 0:
        return 3600
    return max(1200, min(raw_dim, 4096))


def _make_image_fallback_from_pil(
    pil_img: Image.Image,
    page_index: int,
    geom: PageGeometry,
    warning_msg: str,
    *,
    skew_angle: float = 0.0,
    extra_warnings: Sequence[str] = (),
) -> PageIR:
    """Encode an already-rendered PIL RGB page image into a compact fallback PageIR."""
    img_bytes, mime, w_px, h_px = _pil_to_safe_rgb_bytes(
        pil_img,
        force_jpeg=True,
        display_w_pt=geom.width_pt,
        display_h_pt=geom.height_pt,
    )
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
    warns = list(extra_warnings)
    if warning_msg:
        warns.append(warning_msg)
    return PageIR(
        page_index=page_index,
        geometry=geom,
        blocks=[ib],
        source_kind="image_fallback",
        skew_angle_deg=skew_angle,
        warnings=warns,
    )


def _rotate_page_geometry_cw(geom: PageGeometry, cw_deg: int) -> PageGeometry:
    """Return a copy of ``geom`` rotated clockwise by 90, 180, or 270 degrees."""
    deg = int(cw_deg) % 360
    if deg == 90:
        return dataclasses.replace(
            geom,
            width_pt=geom.height_pt,
            height_pt=geom.width_pt,
            margin_top_pt=geom.margin_left_pt,
            margin_right_pt=geom.margin_top_pt,
            margin_bottom_pt=geom.margin_right_pt,
            margin_left_pt=geom.margin_bottom_pt,
        )
    if deg == 180:
        return dataclasses.replace(
            geom,
            margin_top_pt=geom.margin_bottom_pt,
            margin_bottom_pt=geom.margin_top_pt,
            margin_left_pt=geom.margin_right_pt,
            margin_right_pt=geom.margin_left_pt,
        )
    if deg == 270:
        return dataclasses.replace(
            geom,
            width_pt=geom.height_pt,
            height_pt=geom.width_pt,
            margin_top_pt=geom.margin_right_pt,
            margin_right_pt=geom.margin_bottom_pt,
            margin_bottom_pt=geom.margin_left_pt,
            margin_left_pt=geom.margin_top_pt,
        )
    return geom


class _PrecheckShortCircuit(Exception):
    """Internal signal carrying a pre-OCR skipped/blank PageIR out of scheduler prepare."""

    def __init__(self, page_ir: PageIR) -> None:
        super().__init__(page_ir.source_kind)
        self.page_ir = page_ir


def _finalize_ocr_output_to_ir(
    *,
    page_index: int,
    role_page_index: int,
    geom: PageGeometry,
    analysis: PageAnalysis,
    options: ConvertOptions,
    ocr: OCRBackend,
    pil_img: Image.Image,
    deskewed_rgb: Any,
    skew_angle: float,
    r_hdr: ZoneRect | None,
    r_ftr: ZoneRect | None,
    has_rule_hint: bool,
    body_result: OCRPageResult,
    header_result: OCRPageResult | None,
    footer_result: OCRPageResult | None,
) -> tuple[PageIR, bool]:
    """Convert OCR results (body + optional header/footer) into a structured ``PageIR``."""
    if body_result.is_empty:
        warn = f"第 {page_index + 1} 页离线 OCR 未识别到有效文字，已嵌入高清页面图像保留内容。"
        return (
            _make_image_fallback_from_pil(
                pil_img,
                page_index,
                geom,
                warn,
                skew_angle=skew_angle,
                extra_warnings=body_result.warnings,
            ),
            False,
        )

    eff_rgb = deskewed_rgb
    eff_geom = geom
    orient_deg = int(getattr(body_result, "orientation_deg", 0) or 0)
    if orient_deg in (90, 180, 270):
        eff_rgb = rotate_rgb_cw(deskewed_rgb, orient_deg)
        eff_geom = _rotate_page_geometry_cw(geom, orient_deg)

    page_ir = rebuild_ocr_page(
        body_result,
        eff_geom,
        img_rgb=eff_rgb,
        known_skew_angle=skew_angle,
    )
    if abs(skew_angle) >= 0.5:
        page_ir.skew_angle_deg = skew_angle
    if analysis.page_type == PageType.GARBLED:
        page_ir.warnings.append(
            f"第 {page_index + 1} 页检测到编码异常/缺 /ToUnicode，已自动使用离线 OCR（{ocr.name}）重建文本。"
        )

    page_rect_pt = pymupdf.Rect(0.0, 0.0, eff_geom.width_pt, eff_geom.height_pt)
    if r_hdr is not None:
        pt_hdr = zone_to_page_pt_bbox(r_hdr, page_rect_pt)
        hdr_rec = extract_ocr_band_record(
            header_result,
            pt_hdr,
            eff_geom.width_pt,
            eff_geom.height_pt,
            page_index=page_index,
            source_page_index=role_page_index,
            has_rule=has_rule_hint,
        )
        page_ir.header_text = hdr_rec.text
        page_ir.has_page_header = bool(hdr_rec.text.strip())
        setattr(page_ir, "_zone_hdr_rec", hdr_rec)

    if r_ftr is not None:
        pt_ftr = zone_to_page_pt_bbox(r_ftr, page_rect_pt)
        ftr_rec = extract_ocr_band_record(
            footer_result,
            pt_ftr,
            eff_geom.width_pt,
            eff_geom.height_pt,
            page_index=page_index,
            source_page_index=role_page_index,
            has_rule=False,
        )
        page_ir.footer_text = ftr_rec.text
        setattr(page_ir, "_zone_ftr_rec", ftr_rec)

    return page_ir, True


def _process_ocr_page_to_ir(
    fitz_page: pymupdf.Page,
    page_index: int,
    geom: PageGeometry,
    analysis: PageAnalysis,
    options: ConvertOptions,
    ocr: OCRBackend | None,
    pdf_bytes: bytes,
    *,
    total_pages: int = 1,
    median_w: float = 0.0,
    median_h: float = 0.0,
    toc_titles: Sequence[str] = (),
    role_page_index: int | None = None,
) -> tuple[PageIR, bool]:
    """Run Pass-A blank/cover gate + deskew + enhance + offline OCR -> rebuild_ocr_page.

    Returns ``(PageIR, used_ocr)``. Blank scanned pages always return
    ``source_kind="blank_scan"`` with zero embedded blank JPEG (regardless of ``body_only``).
    """
    raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
    if raw_opt_dpi == 300 and ocr is not None:
        eff_ocr_dpi = int(getattr(ocr, "preferred_dpi", 300) or 300)
    else:
        eff_ocr_dpi = raw_opt_dpi
    dpi = max(150, min(320, eff_ocr_dpi))
    max_px = _ocr_long_edge_guardrail(ocr)
    eff_role_idx = page_index if role_page_index is None else int(role_page_index)

    # Zero-cost geometry & bookmark Pass A pre-check (skips giant dust jackets without rendering!)
    if getattr(options, "body_only", False):
        skip_fast, role_fast = should_skip_page_before_ocr(
            page_index=eff_role_idx,
            total_pages=total_pages,
            geom=geom,
            median_w=median_w,
            median_h=median_h,
            img_rgb=None,
            toc_titles=toc_titles,
            options=options,
        )
        if skip_fast:
            return (
                PageIR(
                    page_index=page_index,
                    geometry=geom,
                    blocks=[],
                    source_kind="skipped_pre_ocr",
                    page_role=role_fast.value,
                    book_role=role_fast.value,
                ),
                False,
            )

    ocr_available = ocr is not None and ocr.is_available()
    render_dpi = dpi if ocr_available else max(140, min(260, int(options.dpi_raster or 200)))
    pil_img = _render_page_rgb(
        fitz_page,
        dpi=render_dpi,
        pdf_bytes=pdf_bytes,
        page_index=page_index,
        max_px=max_px,
    )
    try:
        # Global blank scan interception (regardless of body_only: never embed blank white JPEG!)
        if _is_blank_scan_image(pil_img):
            return (
                PageIR(
                    page_index=page_index,
                    geometry=geom,
                    blocks=[],
                    source_kind="blank_scan",
                    page_role=BookPageRole.BLANK.value,
                    book_role=BookPageRole.BLANK.value,
                ),
                False,
            )

        # Pass A visual cover / back-cover interception under body_only=True
        if getattr(options, "body_only", False):
            skip_vis, role_vis = should_skip_page_before_ocr(
                page_index=eff_role_idx,
                total_pages=total_pages,
                geom=geom,
                median_w=median_w,
                median_h=median_h,
                img_rgb=pil_img,
                toc_titles=toc_titles,
                options=options,
            )
            if skip_vis:
                return (
                    PageIR(
                        page_index=page_index,
                        geometry=geom,
                        blocks=[],
                        source_kind="skipped_pre_ocr",
                        page_role=role_vis.value,
                        book_role=role_vis.value,
                    ),
                    False,
                )

        if not ocr_available:
            reason = (
                ocr.unavailable_reason()
                if ocr is not None and ocr.unavailable_reason()
                else DEFAULT_OCR_UNAVAILABLE_GUIDE
            )
            warn = f"第 {page_index + 1} 页跳过 OCR（{reason}），已嵌入高清页面图像。"
            return _make_image_fallback_from_pil(pil_img, page_index, geom, warn), False

        assert ocr is not None
        deskewed_rgb, skew_angle = deskew_image(pil_img, min_angle_deg=0.5, max_angle_deg=15.0)
        if getattr(ocr, "needs_stroke_enhancement", False):
            ocr_input_rgb = _enhance_scan_image(deskewed_rgb)
        else:
            ocr_input_rgb = deskewed_rgb

        r_body, r_hdr, r_ftr = resolve_page_zones(
            getattr(options, "zones", None),
            int(getattr(geom, "source_page_index", page_index)),
            is_landscape=bool(geom.is_landscape),
        )
        has_rule_hint = detect_image_header_rule(deskewed_rgb, r_hdr) if r_hdr is not None else False

        if r_body is not None:
            body_res, hdr_res, ftr_res = recognize_zoned_page(
                ocr,
                ocr_input_rgb,
                r_body,
                r_hdr,
                r_ftr,
                lang_hint=options.ocr_lang,
            )
        else:
            body_res = _invoke_ocr(ocr, ocr_input_rgb, options.ocr_lang)
            hdr_res, ftr_res = None, None

        return _finalize_ocr_output_to_ir(
            page_index=page_index,
            role_page_index=eff_role_idx,
            geom=geom,
            analysis=analysis,
            options=options,
            ocr=ocr,
            pil_img=pil_img,
            deskewed_rgb=deskewed_rgb,
            skew_angle=skew_angle,
            r_hdr=r_hdr,
            r_ftr=r_ftr,
            has_rule_hint=has_rule_hint,
            body_result=body_res,
            header_result=hdr_res,
            footer_result=ftr_res,
        )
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


def _set_run_cjk_fonts(
    run: Any,
    font_name: str,
    cjk_default: str = "Microsoft YaHei",
    run_text: str = "",
) -> None:
    """Set w:rFonts including w:eastAsia via unified CJK/official-doc font mapper."""
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        insert_idx = 0
        for idx, ch in enumerate(rPr):
            if ch.tag == qn("w:rStyle"):
                insert_idx = idx + 1
                break
        rPr.insert(insert_idx, rFonts)

    has_astral = contains_astral_cjk(run_text)
    ascii_font, east_asia = map_pdf_font(
        font_name,
        prefer_cjk=cjk_default or "Microsoft YaHei",
        has_astral=has_astral,
    )
    if has_astral:
        east_asia = astral_cjk_font_for_text(run_text)

    rFonts.set(qn("w:ascii"), ascii_font)
    rFonts.set(qn("w:hAnsi"), ascii_font)
    rFonts.set(qn("w:eastAsia"), east_asia)
    rFonts.set(qn("w:cs"), ascii_font)


def _set_run_shading(run: Any, fill_hex: str) -> None:
    """Attach <w:shd w:val='clear' w:color='auto' w:fill='HEX'/> in valid CT_RPr element order."""
    if not fill_hex or len(fill_hex) != 6:
        return
    rPr = run._r.get_or_add_rPr()
    old_shd = rPr.find(qn("w:shd"))
    if old_shd is not None:
        rPr.remove(old_shd)
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill_hex.upper())
    # Insert before w:vertAlign / w:rtl / w:cs / w:lang if present
    after_tags = {
        qn("w:fitText"),
        qn("w:vertAlign"),
        qn("w:rtl"),
        qn("w:cs"),
        qn("w:em"),
        qn("w:lang"),
        qn("w:eastAsianLayout"),
        qn("w:oMath"),
    }
    for idx, child in enumerate(rPr):
        if child.tag in after_tags:
            rPr.insert(idx, shd)
            return
    rPr.append(shd)


def _alignment_to_wd(align: str) -> Any:
    mapping = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }
    return mapping.get(align, WD_ALIGN_PARAGRAPH.LEFT)


def _compute_printable_width_pt(geom: PageGeometry | None) -> float:
    """Return usable page content width in PDF points matching _apply_section_geometry."""
    if geom is None:
        return 451.0
    max_mx = max(12.0, min(geom.width_pt * 0.20, 72.0))
    ml = max(12.0, min(geom.margin_left_pt, max_mx))
    mr = max(12.0, min(geom.margin_right_pt, max_mx))
    return max(144.0, float(geom.width_pt) - ml - mr)


def _apply_paragraph_tab_stops(
    p: Any,
    tab_stops: Sequence[tuple[float, str, str]],
    printable_w_pt: float,
) -> None:
    """Inject OOXML ``<w:tabs><w:tab .../></w:tabs>`` into ``pPr`` in valid CT_PPr schema order."""
    if not tab_stops:
        return
    pPr = p._p.get_or_add_pPr()
    old_tabs = pPr.find(qn("w:tabs"))
    if old_tabs is not None:
        pPr.remove(old_tabs)

    tabs_el = OxmlElement("w:tabs")
    valid_aligns = {"left", "center", "right", "decimal", "bar", "clear"}
    valid_leaders = {"dot", "hyphen", "underscore", "heavy", "middleDot", "none"}

    for raw_pos, raw_align, raw_leader in tab_stops:
        pos_pt = float(raw_pos or 0.0)
        if pos_pt <= 0.0:
            pos_pt = printable_w_pt
        pos_pt = max(12.0, min(printable_w_pt, pos_pt))
        pos_twips = max(240, int(round(pos_pt * 20.0)))

        align_val = str(raw_align or "right").lower()
        if align_val not in valid_aligns:
            align_val = "right"
        leader_val = str(raw_leader or "dot").lower()
        if leader_val not in valid_leaders:
            leader_val = "dot"

        tab_el = OxmlElement("w:tab")
        tab_el.set(qn("w:val"), align_val)
        if leader_val != "none":
            tab_el.set(qn("w:leader"), leader_val)
        tab_el.set(qn("w:pos"), str(pos_twips))
        tabs_el.append(tab_el)

    if len(tabs_el) == 0:
        return

    # ECMA-376 CT_PPr order: w:tabs comes before w:spacing, w:ind, w:jc, w:outlineLvl, w:rPr, w:sectPr
    after_tags = {
        qn("w:suppressAutoHyphens"),
        qn("w:kinsoku"),
        qn("w:wordWrap"),
        qn("w:overflowPunct"),
        qn("w:topLinePunct"),
        qn("w:autoSpaceDE"),
        qn("w:autoSpaceDN"),
        qn("w:bidi"),
        qn("w:adjustRightInd"),
        qn("w:snapToGrid"),
        qn("w:spacing"),
        qn("w:ind"),
        qn("w:contextualSpacing"),
        qn("w:mirrorIndents"),
        qn("w:suppressOverlap"),
        qn("w:jc"),
        qn("w:textDirection"),
        qn("w:textAlignment"),
        qn("w:textboxTightWrap"),
        qn("w:outlineLvl"),
        qn("w:divId"),
        qn("w:cnfStyle"),
        qn("w:rPr"),
        qn("w:sectPr"),
        qn("w:pPrChange"),
    }
    for idx, child in enumerate(pPr):
        if child.tag in after_tags:
            pPr.insert(idx, tabs_el)
            return
    pPr.append(tabs_el)


def _write_paragraph_to_doc(
    doc: Document,
    block: ParagraphBlock,
    options: ConvertOptions,
    *,
    page_break_before: bool = False,
    geom: PageGeometry | None = None,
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

    # TOC & explicit paragraph tab stops (<w:tabs><w:tab w:val="right" w:leader="dot" w:pos="..."/></w:tabs>)
    printable_w_pt = _compute_printable_width_pt(geom)
    raw_tabs: list[tuple[float, str, str]] = list(getattr(block, "tab_stops", None) or [])
    if not raw_tabs:
        right_pt = float(getattr(block, "tab_stop_right_pt", 0.0) or 0.0)
        leader = str(getattr(block, "tab_leader", "") or "")
        if right_pt > 0.0:
            raw_tabs.append((right_pt, "right", leader or "dot"))
        elif getattr(block, "is_toc_entry", False):
            raw_tabs.append((printable_w_pt, "right", leader or "dot"))
    if raw_tabs:
        _apply_paragraph_tab_stops(p, raw_tabs, printable_w_pt)

    hanging_pt = float(getattr(block, "hanging_indent_pt", 0.0) or 0.0)
    eff_left_indent = float(block.left_indent_pt or 0.0)
    if getattr(block, "is_toc_subtitle", False) and eff_left_indent <= 0.0:
        eff_left_indent = round(max(18.0, float(block.font_size_pt or 10.5) * 2.2), 1)

    if hanging_pt > 0 and block.alignment in ("left", "justify"):
        hang_clamped = min(72.0, hanging_pt)
        left_clamped = max(hang_clamped, min(144.0, eff_left_indent))
        pPr = p._p.get_or_add_pPr()
        ind = pPr.find(qn("w:ind"))
        if ind is None:
            ind = OxmlElement("w:ind")
            pPr.append(ind)
        for attr in ("w:firstLine", "w:firstLineChars"):
            if qn(attr) in ind.attrib:
                del ind.attrib[qn(attr)]
        ind.set(qn("w:left"), str(int(round(left_clamped * 20.0))))
        ind.set(qn("w:hanging"), str(int(round(hang_clamped * 20.0))))
    else:
        if block.first_line_indent_pt > 0 and block.alignment in ("left", "justify"):
            pf.first_line_indent = Pt(min(72.0, block.first_line_indent_pt))
        if eff_left_indent > 0:
            pf.left_indent = Pt(min(144.0, eff_left_indent))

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
        if getattr(sp, "strikethrough", False):
            run.font.strike = True
        if sp.font_size_pt > 0:
            run.font.size = Pt(max(6.0, min(72.0, sp.font_size_pt)))
        if sp.color_hex and len(sp.color_hex) == 6:
            try:
                run.font.color.rgb = RGBColor.from_string(sp.color_hex)
            except Exception:
                pass
        if getattr(sp, "superscript", False):
            run.font.superscript = True
        elif getattr(sp, "subscript", False):
            run.font.subscript = True
        bg_hex = getattr(sp, "bg_color_hex", None)
        if bg_hex and len(bg_hex) == 6:
            _set_run_shading(run, bg_hex)
        _set_run_cjk_fonts(run, sp.font_name, cjk_default=cjk_default, run_text=txt)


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
                header_rows=getattr(block, "header_rows", 1),
                has_inside_h=getattr(block, "has_inside_h", False),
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

    has_inside_h = bool(getattr(block, "has_inside_h", False))
    has_cell_shading = any(bool(c.bg_color) for c in cells_list)
    hdr_rows = (
        max(1, min(n_rows, int(getattr(block, "header_rows", 1) or 1)))
        if (block.has_header_row or block.is_three_line or has_inside_h)
        else 0
    )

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
    elif has_inside_h:
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="8" w:space="0" w:color="333333"/>'
            '<w:bottom w:val="single" w:sz="8" w:space="0" w:color="333333"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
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
    elif has_cell_shading:
        # Modern shaded / zebra-striped borderless report: hide all gridlines and rely purely on fill shading
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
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
        if r < hdr_rows:
            trPr.append(OxmlElement("w:tblHeader"))
        tr.append(trPr)

        c = 0
        while c < n_cols:
            ent = owner[r][c]
            if ent is None:
                r0, rs, cs = r, 1, 1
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

            # Three-line / horizontal-line table header bottom separator rule (supports multi-row headers!)
            if block.is_three_line and hdr_rows > 0:
                if r == hdr_rows - 1:
                    tcPr.append(
                        parse_xml(
                            f'<w:tcBorders {nsdecls("w")}>'
                            '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
                            "</w:tcBorders>"
                        )
                    )
                elif r < hdr_rows - 1 and cs > 1 and (r0 + rs - 1) < hdr_rows - 1:
                    tcPr.append(
                        parse_xml(
                            f'<w:tcBorders {nsdecls("w")}>'
                            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
                            "</w:tcBorders>"
                        )
                    )
            elif has_inside_h and hdr_rows > 0 and r == hdr_rows - 1:
                tcPr.append(
                    parse_xml(
                        f'<w:tcBorders {nsdecls("w")}>'
                        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="555555"/>'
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
            cell_font_hint = getattr(cell_data, "font_name", "") or ""
            cell_color_hex = getattr(cell_data, "color_hex", None)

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
                    has_astral = contains_astral_cjk(line_txt)
                    lat_f, ea_f = map_pdf_font(cell_font_hint, prefer_cjk=cjk_font, has_astral=has_astral)
                    if has_astral:
                        ea_f = astral_cjk_font_for_text(line_txt)

                    r_el = OxmlElement("w:r")
                    rPr = OxmlElement("w:rPr")
                    rFonts = OxmlElement("w:rFonts")
                    rFonts.set(qn("w:ascii"), lat_f)
                    rFonts.set(qn("w:hAnsi"), lat_f)
                    rFonts.set(qn("w:eastAsia"), ea_f)
                    rFonts.set(qn("w:cs"), lat_f)
                    rPr.append(rFonts)
                    if cell_data.bold or (r < hdr_rows and block.has_header_row):
                        rPr.append(OxmlElement("w:b"))
                    if cell_color_hex and len(cell_color_hex) == 6:
                        col_el = OxmlElement("w:color")
                        col_el.set(qn("w:val"), cell_color_hex.upper())
                        rPr.append(col_el)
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

    # Strictly proportional scaling to guarantee aspect ratio error < 0.2%
    scale = min(1.0, printable_w / disp_w, printable_h / disp_h)
    final_w = disp_w * scale
    final_h = disp_h * scale
    if min(final_w, final_h) < 8.0:
        up = 8.0 / max(0.1, min(final_w, final_h))
        final_w *= up
        final_h *= up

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
            _write_paragraph_to_doc(
                doc,
                block,
                options,
                page_break_before=pending_pb,
                geom=page_ir.geometry,
            )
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
            tdict = page.get_text("dict", clip=page.rect, flags=_FAST_TEXT_DICT_FLAGS)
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
        tdict = fitz_page.get_text("dict", clip=fitz_page.rect, flags=_FAST_TEXT_DICT_FLAGS)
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
    *,
    ocr_backend: OCRBackend | None = None,
) -> tuple[Document, ConvertStats]:
    """Convert a PreprocessedDoc into an editable flowing Word Document.

    Operates strictly on a single ``docx.Document()`` instance to guarantee
    intact OOXML relationship IDs across mixed native, complex-table, and OCR pages.
    """
    t0 = time.perf_counter()
    doc = Document()
    stats = ConvertStats(watermarks_removed=pre.meta.watermark_removed_count)
    eff_ocr: OCRBackend | None = ocr_backend if ocr_backend is not None else ocr
    owned_ocr: OCRBackend | None = None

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
                geom_p = _get_page_geometry(pre, pno, fitz_page)
                r_body_p, _, _ = resolve_page_zones(
                    getattr(options, "zones", None),
                    int(getattr(geom_p, "source_page_index", pno)),
                    is_landscape=bool(geom_p.is_landscape),
                )
                pt_body_p = zone_to_page_pt_bbox(r_body_p, fitz_page.rect)
                try:
                    found = detect_and_enhance_tables(
                        pre.pdf_bytes,
                        pno,
                        options,
                        fitz_doc=fitz_doc,
                        plumber_factory=plumber_pool.get,
                        clip_bbox=pt_body_p,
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

        # Compute document-wide median page dimensions & TOC bookmarks for Pass A/B filtering
        all_w: list[float] = []
        all_h: list[float] = []
        if pre.meta.page_geometries:
            for g in pre.meta.page_geometries:
                if g.width_pt > 1.0 and g.height_pt > 1.0:
                    all_w.append(float(g.width_pt))
                    all_h.append(float(g.height_pt))
        else:
            for idx in range(total_pages):
                r = fitz_doc.load_page(idx).rect
                all_w.append(float(r.width))
                all_h.append(float(r.height))
        median_w = float(statistics.median(all_w)) if all_w else 595.28
        median_h = float(statistics.median(all_h)) if all_h else 841.89

        toc_titles_by_page: dict[int, list[str]] = {}
        for toc_item in getattr(pre.meta, "toc", None) or []:
            t_str = str(getattr(toc_item, "title", "") or "").strip()
            t_pidx = int(getattr(toc_item, "page_index", -1))
            if t_str and t_pidx >= 0:
                toc_titles_by_page.setdefault(t_pidx, []).append(t_str)

        body_only = bool(getattr(options, "body_only", False))
        orig_total_pages = max(
            total_pages, int(getattr(pre.meta, "original_page_count", 0) or 0)
        )
        is_subset_doc = orig_total_pages > total_pages
        ocr_candidate_count = sum(
            1 for pno in range(total_pages) if _should_use_ocr(_get_page_analysis(pre, pno), options)
        )
        if eff_ocr is None and ocr_candidate_count > 0:
            eff_ocr = resolve_ocr_backend(options, cancel_event=cancel_event)
            if isinstance(eff_ocr, (OCRHubBackend, AutoFallbackOCRBackend)):
                owned_ocr = eff_ocr
        # Use lightweight text-only PageIR buffering when body_only=True or multi-page OCR book
        # (pure native docs with body_only=False keep the zero-overhead direct streaming path for T12 RSS)
        use_book_buffer = body_only or (ocr_candidate_count >= 2)

        def _starts_with_table_cont(pno_i: int) -> bool:
            ptbls = tables_by_page.get(pno_i, [])
            return (
                bool(ptbls)
                and ptbls[0].continued_from_prev
                and (
                    page_text_bounds.get(pno_i, (None, None))[0] is None
                    or (page_text_bounds[pno_i][0] or 0) > ptbls[0].bbox[3]
                )
            )

        def _sync_zones_hf_meta(kept_pages_seq: Sequence[PageIR]) -> None:
            zones_cfg = getattr(options, "zones", None)
            if not (zones_cfg and zones_cfg.enabled):
                return
            has_hdr_sep = zones_cfg.header_policy == ZoneExtractPolicy.SEPARATE
            has_ftr_sep = zones_cfg.footer_policy == ZoneExtractPolicy.SEPARATE
            if not has_hdr_sep and not has_ftr_sep:
                return
            hdr_recs: list[ExtractedBandRecord] = []
            ftr_recs: list[ExtractedBandRecord] = []
            first_has_hdr = True
            for out_pos, p_ir in enumerate(kept_pages_seq):
                if out_pos == 0 and not getattr(p_ir, "has_page_header", True):
                    first_has_hdr = False
                h_rec = getattr(p_ir, "_zone_hdr_rec", None)
                if isinstance(h_rec, ExtractedBandRecord):
                    hdr_recs.append(dataclasses.replace(h_rec, page_index=out_pos))
                f_rec = getattr(p_ir, "_zone_ftr_rec", None)
                if isinstance(f_rec, ExtractedBandRecord):
                    ftr_recs.append(dataclasses.replace(f_rec, page_index=out_pos))
            pre.meta.header_footer = synthesize_header_footer_spec(
                hdr_recs,
                ftr_recs,
                has_header_policy=has_hdr_sep,
                has_footer_policy=has_ftr_sep,
                first_page_has_header=first_has_hdr,
            )

        if use_book_buffer:
            # Phase 2 (Buffered Book Path): lightweight PageIR collection -> Pass B refinement -> single Document write
            buffered_pages: list[PageIR] = []

            # Set up concurrent OCRPagePrefetchScheduler when >= 2 OCR pages exist
            ocr_pnos = [
                pno
                for pno in range(total_pages)
                if _should_use_ocr(_get_page_analysis(pre, pno), options)
            ]
            use_scheduler = (
                len(ocr_pnos) >= 2 and eff_ocr is not None and eff_ocr.is_available()
            )
            sched_iter: Any = None
            sched_pno_set: set[int] = set()
            sched_ctx: dict[int, dict[str, Any]] = {}
            fitz_lock = threading.Lock()

            if use_scheduler:
                assert eff_ocr is not None
                raw_opt_dpi = int(getattr(options, "dpi_ocr", 300) or 300)
                eff_ocr_dpi = (
                    int(getattr(eff_ocr, "preferred_dpi", 300) or 300)
                    if raw_opt_dpi == 300
                    else raw_opt_dpi
                )
                sched_dpi = max(150, min(320, eff_ocr_dpi))
                sched_max_px = _ocr_long_edge_guardrail(eff_ocr)
                task_factories: list[Any] = []

                for ocr_pno in ocr_pnos:
                    g_o = _get_page_geometry(pre, ocr_pno)
                    role_o = int(getattr(g_o, "source_page_index", ocr_pno)) if is_subset_doc else ocr_pno
                    tocs_o = toc_titles_by_page.get(ocr_pno, [])
                    if body_only:
                        skip_fast, role_fast = should_skip_page_before_ocr(
                            page_index=role_o,
                            total_pages=orig_total_pages,
                            geom=g_o,
                            median_w=median_w,
                            median_h=median_h,
                            img_rgb=None,
                            toc_titles=tocs_o,
                            options=options,
                        )
                        if skip_fast:
                            sched_ctx[ocr_pno] = {
                                "pre_ir": PageIR(
                                    page_index=ocr_pno,
                                    geometry=g_o,
                                    blocks=[],
                                    source_kind="skipped_pre_ocr",
                                    page_role=role_fast.value,
                                    book_role=role_fast.value,
                                )
                            }
                            continue

                    sched_pno_set.add(ocr_pno)

                    def _make_factory(
                        p_idx: int = ocr_pno,
                        p_geom: PageGeometry = g_o,
                        p_role: int = role_o,
                        p_tocs: list[str] = tocs_o,
                    ) -> Any:
                        def _prepare() -> ZonedOCRTaskSpec:
                            with fitz_lock:
                                fp = fitz_doc.load_page(p_idx)
                                p_geom_local = _get_page_geometry(pre, p_idx, fp)
                                pil_im = _render_page_rgb(
                                    fp,
                                    dpi=sched_dpi,
                                    pdf_bytes=pre.pdf_bytes,
                                    page_index=p_idx,
                                    max_px=sched_max_px,
                                )
                            if _is_blank_scan_image(pil_im):
                                pil_im.close()
                                raise _PrecheckShortCircuit(
                                    PageIR(
                                        page_index=p_idx,
                                        geometry=p_geom_local,
                                        blocks=[],
                                        source_kind="blank_scan",
                                        page_role=BookPageRole.BLANK.value,
                                        book_role=BookPageRole.BLANK.value,
                                    )
                                )
                            if body_only:
                                skip_v, role_v = should_skip_page_before_ocr(
                                    page_index=p_role,
                                    total_pages=orig_total_pages,
                                    geom=p_geom_local,
                                    median_w=median_w,
                                    median_h=median_h,
                                    img_rgb=pil_im,
                                    toc_titles=p_tocs,
                                    options=options,
                                )
                                if skip_v:
                                    pil_im.close()
                                    raise _PrecheckShortCircuit(
                                        PageIR(
                                            page_index=p_idx,
                                            geometry=p_geom_local,
                                            blocks=[],
                                            source_kind="skipped_pre_ocr",
                                            page_role=role_v.value,
                                            book_role=role_v.value,
                                        )
                                    )

                            deskewed_rgb, skew_ang = deskew_image(pil_im, min_angle_deg=0.5, max_angle_deg=15.0)
                            ocr_in = (
                                _enhance_scan_image(deskewed_rgb)
                                if getattr(eff_ocr, "needs_stroke_enhancement", False)
                                else deskewed_rgb
                            )
                            r_b, r_h, r_f = resolve_page_zones(
                                getattr(options, "zones", None),
                                int(getattr(p_geom_local, "source_page_index", p_idx)),
                                is_landscape=bool(p_geom_local.is_landscape),
                            )
                            h_rule = detect_image_header_rule(deskewed_rgb, r_h) if r_h is not None else False
                            sched_ctx[p_idx] = {
                                "pil_img": pil_im,
                                "deskewed_rgb": deskewed_rgb,
                                "skew_angle": skew_ang,
                                "geom": p_geom_local,
                                "r_hdr": r_h,
                                "r_ftr": r_f,
                                "has_rule": h_rule,
                                "role": p_role,
                            }
                            return ZonedOCRTaskSpec(
                                page_index=p_idx,
                                image=ocr_in,
                                lang_hint=options.ocr_lang,
                                body_rect=r_b,
                                header_rect=r_h,
                                footer_rect=r_f,
                                has_header_rule_hint=h_rule,
                            )

                        return _prepare

                    task_factories.append(_make_factory())

                if task_factories:
                    scheduler = OCRPagePrefetchScheduler(
                        eff_ocr,
                        task_factories,
                        cancel_event=cancel_event,
                    )
                    sched_iter = iter(scheduler.iter_results())

            try:
                for pno in range(total_pages):
                    _check_cancel()
                    with fitz_lock:
                        fitz_page = fitz_doc.load_page(pno)
                        geom = _get_page_geometry(pre, pno, fitz_page)
                    role_pno = (
                        int(getattr(geom, "source_page_index", pno)) if is_subset_doc else pno
                    )
                    analysis = _get_page_analysis(pre, pno)
                    page_tables = tables_by_page.get(pno, [])
                    p_toc_titles = toc_titles_by_page.get(pno, [])

                    try:
                        if analysis.page_type == PageType.BLANK:
                            stats.blank_pages += 1
                            if body_only:
                                stats.skipped_non_body_pages += 1
                            else:
                                stats.converted_pages += 1
                            _emit(
                                pno + 1,
                                total_pages,
                                (pno + 1) / total_pages * 90.0,
                                "flowing",
                                f"第 {pno + 1}/{total_pages} 页（空白页）",
                            )
                            continue

                        if _should_use_ocr(analysis, options):
                            if use_scheduler and pno in sched_ctx and "pre_ir" in sched_ctx[pno]:
                                page_ir = sched_ctx.pop(pno)["pre_ir"]
                            elif use_scheduler and pno in sched_pno_set and sched_iter is not None:
                                out: ZonedOCRTaskOutput = next(sched_iter)
                                ctx = sched_ctx.pop(pno, {})
                                pil_im_ctx = ctx.get("pil_img")
                                try:
                                    if isinstance(out.error, _PrecheckShortCircuit):
                                        page_ir = out.error.page_ir
                                    elif out.error is not None:
                                        raise out.error
                                    else:
                                        assert eff_ocr is not None
                                        assert pil_im_ctx is not None
                                        page_ir, _used = _finalize_ocr_output_to_ir(
                                            page_index=pno,
                                            role_page_index=int(ctx.get("role", role_pno)),
                                            geom=ctx.get("geom", geom),
                                            analysis=analysis,
                                            options=options,
                                            ocr=eff_ocr,
                                            pil_img=pil_im_ctx,
                                            deskewed_rgb=ctx["deskewed_rgb"],
                                            skew_angle=float(ctx.get("skew_angle", 0.0)),
                                            r_hdr=ctx.get("r_hdr"),
                                            r_ftr=ctx.get("r_ftr"),
                                            has_rule_hint=bool(ctx.get("has_rule", False)),
                                            body_result=out.body_result,
                                            header_result=out.header_result,
                                            footer_result=out.footer_result,
                                        )
                                finally:
                                    if pil_im_ctx is not None:
                                        try:
                                            pil_im_ctx.close()
                                        except Exception:
                                            pass
                            else:
                                page_ir, _used_ocr = _process_ocr_page_to_ir(
                                    fitz_page,
                                    pno,
                                    geom,
                                    analysis,
                                    options,
                                    eff_ocr,
                                    pre.pdf_bytes,
                                    total_pages=orig_total_pages,
                                    median_w=median_w,
                                    median_h=median_h,
                                    toc_titles=p_toc_titles,
                                    role_page_index=role_pno,
                                )
                            if page_ir.source_kind == "blank_scan":
                                stats.blank_pages += 1
                                if body_only:
                                    stats.skipped_non_body_pages += 1
                                else:
                                    stats.converted_pages += 1
                            elif page_ir.source_kind == "skipped_pre_ocr":
                                stats.skipped_non_body_pages += 1
                            else:
                                buffered_pages.append(page_ir)

                        elif _should_image_fallback_directly(analysis, options):
                            if body_only:
                                skip_pre, _ = should_skip_page_before_ocr(
                                    page_index=role_pno,
                                    total_pages=orig_total_pages,
                                    geom=geom,
                                    median_w=median_w,
                                    median_h=median_h,
                                    img_rgb=None,
                                    toc_titles=p_toc_titles,
                                    options=options,
                                )
                                if skip_pre:
                                    stats.skipped_non_body_pages += 1
                                    continue
                            warn = (
                                f"第 {pno + 1} 页为{'乱码/缺字库' if analysis.page_type == PageType.GARBLED else '扫描/转曲'}页"
                                "且已关闭 OCR，已降级保留高清页面图像。"
                            )
                            pil_fb = _render_page_rgb(
                                fitz_page, dpi=options.dpi_raster, pdf_bytes=pre.pdf_bytes, page_index=pno
                            )
                            try:
                                if _is_blank_scan_image(pil_fb):
                                    stats.blank_pages += 1
                                    if body_only:
                                        stats.skipped_non_body_pages += 1
                                    else:
                                        stats.converted_pages += 1
                                    continue
                                if body_only:
                                    skip_vis, _ = should_skip_page_before_ocr(
                                        page_index=role_pno,
                                        total_pages=orig_total_pages,
                                        geom=geom,
                                        median_w=median_w,
                                        median_h=median_h,
                                        img_rgb=pil_fb,
                                        toc_titles=p_toc_titles,
                                        options=options,
                                    )
                                    if skip_vis:
                                        stats.skipped_non_body_pages += 1
                                        continue
                                buffered_pages.append(_make_image_fallback_from_pil(pil_fb, pno, geom, warn))
                            finally:
                                pil_fb.close()

                        else:
                            # NATIVE (or clean HYBRID_OCR) page under body_only / mixed book mode
                            if body_only:
                                skip_pre, _ = should_skip_page_before_ocr(
                                    page_index=role_pno,
                                    total_pages=orig_total_pages,
                                    geom=geom,
                                    median_w=median_w,
                                    median_h=median_h,
                                    img_rgb=None,
                                    toc_titles=p_toc_titles,
                                    options=options,
                                )
                                if skip_pre:
                                    stats.skipped_non_body_pages += 1
                                    continue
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
                            buffered_pages.append(page_ir)

                    except FlowingCancelledError:
                        raise
                    except Exception as page_exc:
                        logger.warning("Page %d conversion failed, falling back to page image: %s", pno + 1, page_exc)
                        try:
                            fb_warn = f"第 {pno + 1} 页转换异常（{page_exc}），已自动降级为高清页图嵌入。"
                            with fitz_lock:
                                fp_fb = fitz_doc.load_page(pno)
                                fb_ir = _make_image_fallback_ir(
                                    fp_fb, pno, geom, options.dpi_raster, pre.pdf_bytes, fb_warn
                                )
                            buffered_pages.append(fb_ir)
                        except Exception as fatal_exc:
                            stats.page_errors[pno] = str(fatal_exc)
                            stats.warnings.append(f"第 {pno + 1} 页降级嵌入失败: {fatal_exc}")

                    _emit(
                        pno + 1,
                        total_pages,
                        (pno + 1) / total_pages * 90.0,
                        "flowing",
                        f"已完成第 {pno + 1}/{total_pages} 页",
                    )

                    if (pno + 1) % 15 == 0:
                        pymupdf.TOOLS.store_shrink(100)
                        gc.collect()
            finally:
                if sched_iter is not None and hasattr(sched_iter, "close"):
                    try:
                        sched_iter.close()
                    except Exception:
                        pass
                for rem_ctx in sched_ctx.values():
                    rem_pil = rem_ctx.get("pil_img")
                    if rem_pil is not None:
                        try:
                            rem_pil.close()
                        except Exception:
                            pass
                sched_ctx.clear()

            _check_cancel()
            refined_pages, pass_b_skipped = filter_and_refine_ocr_pages(buffered_pages, pre.meta, options)
            stats.skipped_non_body_pages += pass_b_skipped
            buffered_pages.clear()
            _sync_zones_hf_meta(refined_pages)

            prev_geom = None
            prev_emitted = False
            section_initialized = False

            for page_ir in refined_pages:
                _check_cancel()
                if page_ir.source_kind == "ocr":
                    stats.ocr_pages += 1
                elif page_ir.source_kind == "image_fallback":
                    stats.fallback_pages += 1
                elif page_ir.source_kind == "native":
                    stats.native_pages += 1
                stats.warnings.extend(page_ir.warnings)
                stats.converted_pages += 1

                if not page_ir.blocks:
                    continue

                need_pb = False
                if not section_initialized:
                    _apply_section_geometry(doc.sections[0], page_ir.geometry)
                    section_initialized = True
                else:
                    assert prev_geom is not None
                    if _needs_new_section(prev_geom, page_ir.geometry):
                        new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                        _apply_section_geometry(new_sec, page_ir.geometry)
                        need_pb = False
                    else:
                        suppress_pb = bool(getattr(page_ir, "_suppress_page_break", False))
                        need_pb = prev_emitted and not suppress_pb and not _starts_with_table_cont(page_ir.page_index)

                prev_geom = page_ir.geometry
                emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                prev_emitted = prev_emitted or emitted

            refined_pages.clear()
            _emit(total_pages, total_pages, 100.0, "flowing", f"已完成全部 {total_pages} 页")

        else:
            # Phase 2 (Direct Streaming Path): zero-buffer per-page conversion for native / single-OCR docs
            prev_geom = None
            prev_emitted = False
            section_initialized = False
            first_page_geom: PageGeometry | None = None
            stream_hf_stubs: list[PageIR] = []

            def _record_stream_hf(page_ir: PageIR) -> None:
                zones_cfg = getattr(options, "zones", None)
                if not (zones_cfg and zones_cfg.enabled):
                    return
                if (
                    zones_cfg.header_policy == ZoneExtractPolicy.SEPARATE
                    or zones_cfg.footer_policy == ZoneExtractPolicy.SEPARATE
                ):
                    stub = PageIR(
                        page_index=page_ir.page_index,
                        geometry=page_ir.geometry,
                        has_page_header=getattr(page_ir, "has_page_header", True),
                    )
                    if hasattr(page_ir, "_zone_hdr_rec"):
                        setattr(stub, "_zone_hdr_rec", getattr(page_ir, "_zone_hdr_rec"))
                    if hasattr(page_ir, "_zone_ftr_rec"):
                        setattr(stub, "_zone_ftr_rec", getattr(page_ir, "_zone_ftr_rec"))
                    stream_hf_stubs.append(stub)

            def _commit_streaming_page(page_ir: PageIR, pno_i: int) -> None:
                nonlocal prev_geom, prev_emitted, section_initialized
                _record_stream_hf(page_ir)
                if not page_ir.blocks:
                    return
                need_pb = False
                if not section_initialized:
                    _apply_section_geometry(doc.sections[0], page_ir.geometry)
                    section_initialized = True
                else:
                    assert prev_geom is not None
                    if _needs_new_section(prev_geom, page_ir.geometry):
                        new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                        _apply_section_geometry(new_sec, page_ir.geometry)
                        need_pb = False
                    else:
                        need_pb = prev_emitted and not _starts_with_table_cont(pno_i)
                prev_geom = page_ir.geometry
                emitted = _write_page_ir_to_doc(
                    doc,
                    page_ir,
                    options,
                    stats,
                    need_page_break_before=need_pb,
                )
                prev_emitted = prev_emitted or emitted

            for pno in range(total_pages):
                _check_cancel()
                fitz_page = fitz_doc.load_page(pno)
                geom = _get_page_geometry(pre, pno, fitz_page)
                if first_page_geom is None:
                    first_page_geom = geom
                analysis = _get_page_analysis(pre, pno)
                page_tables = tables_by_page.get(pno, [])

                # Route by PageType & OCR policy, isolating every single-page exception
                try:
                    if analysis.page_type == PageType.BLANK:
                        stats.blank_pages += 1
                        stats.converted_pages += 1
                        _emit(pno + 1, total_pages, (pno + 1) / total_pages * 100.0, "flowing", f"第 {pno + 1}/{total_pages} 页（空白页）")
                        continue

                    if _should_use_ocr(analysis, options):
                        role_pno_s = (
                            int(getattr(geom, "source_page_index", pno)) if is_subset_doc else pno
                        )
                        page_ir, used_ocr = _process_ocr_page_to_ir(
                            fitz_page,
                            pno,
                            geom,
                            analysis,
                            options,
                            eff_ocr,
                            pre.pdf_bytes,
                            total_pages=orig_total_pages,
                            median_w=median_w,
                            median_h=median_h,
                            toc_titles=toc_titles_by_page.get(pno, []),
                            role_page_index=role_pno_s,
                        )
                        if page_ir.source_kind == "blank_scan":
                            stats.blank_pages += 1
                            stats.converted_pages += 1
                        else:
                            _commit_streaming_page(page_ir, pno)
                            if used_ocr:
                                stats.ocr_pages += 1
                            else:
                                stats.fallback_pages += 1
                            stats.warnings.extend(page_ir.warnings)
                            stats.converted_pages += 1

                    elif _should_image_fallback_directly(analysis, options):
                        warn = (
                            f"第 {pno + 1} 页为{'乱码/缺字库' if analysis.page_type == PageType.GARBLED else '扫描/转曲'}页"
                            "且已关闭 OCR，已降级保留高清页面图像。"
                        )
                        pil_fb = _render_page_rgb(
                            fitz_page, dpi=options.dpi_raster, pdf_bytes=pre.pdf_bytes, page_index=pno
                        )
                        try:
                            if _is_blank_scan_image(pil_fb):
                                stats.blank_pages += 1
                                stats.converted_pages += 1
                            else:
                                page_ir = _make_image_fallback_from_pil(pil_fb, pno, geom, warn)
                                _commit_streaming_page(page_ir, pno)
                                stats.fallback_pages += 1
                                stats.warnings.extend(page_ir.warnings)
                                stats.converted_pages += 1
                        finally:
                            pil_fb.close()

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

                        _commit_streaming_page(page_ir, pno)
                        stats.native_pages += 1
                        stats.warnings.extend(page_ir.warnings)
                        stats.converted_pages += 1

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
                        _commit_streaming_page(fb_ir, pno)
                        stats.fallback_pages += 1
                        stats.warnings.append(fb_warn)
                        stats.converted_pages += 1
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

            if not section_initialized and first_page_geom is not None:
                _apply_section_geometry(doc.sections[0], first_page_geom)
            if stream_hf_stubs:
                _sync_zones_hf_meta(stream_hf_stubs)
                stream_hf_stubs.clear()

        # Ensure non-empty body so Word always opens cleanly even on all-blank PDFs
        if not prev_emitted and len(doc.paragraphs) == 0 and len(doc.tables) == 0:
            doc.add_paragraph("")

        stats.elapsed_sec = round(time.perf_counter() - t0, 3)
        return doc, stats
    finally:
        if owned_ocr is not None:
            owned_ocr.close()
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
