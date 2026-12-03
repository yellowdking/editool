"""Universal book page role filtering, OCR header/footer stripping, and cross-page refinement.

Pure Python + Pillow + NumPy implementation (strictly zero OpenCV / cv2 runtime dependency).
All heuristics are 100% generic across Chinese and English books (never hardcoding any
specific book title, author, or publisher name).

Two-pass architecture:
- Pass A (Pre-OCR, zero/low cost):
  * ``classify_pre_ocr_role`` / ``should_skip_page_before_ocr``
  * Globally intercepts blank scanned pages (regardless of ``body_only``).
  * Under ``body_only=True``, intercepts abnormal-dimension spines/dust-jackets and
    high-saturation/high-ink covers & back covers before invoking OCR.
- Pass B (Post-OCR, document-wide state machine):
  * ``filter_and_refine_ocr_pages``
  * Under ``body_only=True``, classifies and filters non-body pages (``COPYRIGHT``,
    ``TITLE_PAGE``, ``FRONT_MATTER``, ``BACK_MATTER``, and ``TOC`` unless
    ``body_only_keep_toc=True``), while keeping ``CHAPTER_DIVIDER`` (normalized to
    ``Heading 1``), ``BODY``, and ``NOTES_REFS``.
  * Strips repeating OCR running headers/footers and page numbers (and backfills
    ``meta.header_footer`` when ``hf_mode == HeaderFooterMode.NATIVE``).
  * Merges broken cross-page OCR prose paragraphs while deferring page-bottom
    footnotes so footnotes never wedge into the middle of a sentence.
"""

from __future__ import annotations

from collections import Counter
from enum import Enum
import re
import statistics
from typing import Any, Sequence

import numpy as np
from PIL import Image

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode
from inkflow_pdf.engine.ir import (
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessMeta,
    TextSpan,
)


class BookPageRole(str, Enum):
    """Semantic structural role of a book page."""

    COVER = "cover"
    BACK_COVER = "back_cover"
    SPINE_JACKET = "spine_jacket"
    BLANK = "blank"
    TITLE_PAGE = "title_page"
    COPYRIGHT = "copyright"
    TOC = "toc"
    FRONT_MATTER = "front_matter"
    CHAPTER_DIVIDER = "chapter_divider"
    BODY = "body"
    NOTES_REFS = "notes_refs"
    BACK_MATTER = "back_matter"


# ---------------------------------------------------------------------------
# Generic Lexical & Structural Patterns (No Hardcoded Book / Publisher Names)
# ---------------------------------------------------------------------------

_SPINE_JACKET_TOC_RE = re.compile(
    r"(?:书脊|护封|封套|腰封|勒口|环衬|spine|dust\s*jacket|jacket|endpaper|book\s*flap)",
    re.IGNORECASE,
)
_BACK_COVER_TOC_RE = re.compile(
    r"^(?:外?封底|内封底|后封面|封三|封四|back\s*cover|inside\s*back\s*cover|rear\s*cover)$",
    re.IGNORECASE,
)
_COVER_TOC_RE = re.compile(
    r"^(?:外?封面|内封面|前封面|封一|封二|封面图|cover|front\s*cover|inside\s*front\s*cover)$",
    re.IGNORECASE,
)
_COPYRIGHT_TOC_RE = re.compile(
    r"(?:版权页|版权信息|版权|copyright|colophon)",
    re.IGNORECASE,
)
_TITLE_PAGE_TOC_RE = re.compile(
    r"^(?:扉页|书名页|内封|主书名页|副书名页|title\s*page|half\s*title)$",
    re.IGNORECASE,
)
_TOC_HEADING_RE = re.compile(
    r"^(?:总?目录|目\s*次|contents|table\s*of\s*contents)$",
    re.IGNORECASE,
)

# Copyright / CIP page independent feature groups (score >= 3 triggers COPYRIGHT)
_COPYRIGHT_KEYWORD_GROUPS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:isbn|issn|标准书号|统一书号|书号)", re.IGNORECASE),
    re.compile(r"(?:图书在版编目|在版编目|\bcip\b|cataloging[- ]in[- ]publication|library\s*of\s*congress)", re.IGNORECASE),
    re.compile(r"(?:出版发行|出版社出版|published\s+by|出版者)", re.IGNORECASE),
    re.compile(r"(?:责任编辑|策划编辑|特约编辑|文字编辑|装帧设计|封面设计|责任印制|责任校对|监制)"),
    re.compile(r"(?:印张|开本)"),
    re.compile(r"(?:字数|千字)"),
    re.compile(r"(?:定价|书价)"),
    re.compile(r"(?:版次|印次|第\d+版|第\d+次印刷|first\s+edition|first\s+published)", re.IGNORECASE),
    re.compile(r"(?:版权所有|翻印必究|侵权必究|copyright|all\s+rights\s+reserved|©)", re.IGNORECASE),
    re.compile(r"(?:印刷厂|印刷有限公司|印务|装订|经销|新华书店|发行部)"),
    re.compile(r"(?:社址|邮编|邮政编码|客服电话|发行电话|举报电话|质量监督)"),
)

_PUBLISHER_CUE_RE = re.compile(
    r"(?:出版社|出版公司|出版集团|印书馆|书局|出版中心|press|publishing|publishers)",
    re.IGNORECASE,
)
_AUTHOR_TRANSLATOR_CUE_RE = re.compile(
    r"(?:[\[（(][美英法德日俄意西澳加韩荷瑞挪奥比中港台][\]）)]"
    r"|[著译编校辑]\s*$"
    r"|编著|主编|副主编|编译|译注|审校"
    r"|translated\s+by|edited\s+by|by\s+[A-Z][a-z]+)",
    re.IGNORECASE,
)

_FRONT_MATTER_HEADING_RE = re.compile(
    r"^(?:致谢|鸣谢|谢辞|感谢|前言|序|序言|自序|代序|总序|再版序|新版序|中文版序|"
    r"译者序|译序|译前言|推荐序|导读|译者导读|献辞|献词|题献|凡例|体例说明|出版说明|"
    r"编者按|内容简介|内容提要|作者简介|译者简介|文前|前记|"
    r"acknowledgments?|acknowledgements?|preface|foreword|dedication|"
    r"translator['’]?s?\s*(?:note|preface)|editor['’]?s?\s*note|about\s+the\s+author)$",
    re.IGNORECASE,
)

_BODY_START_HEADING_RE = re.compile(
    r"^(?:导论|绪论|引言|引论|总论|正文|"
    r"第[一1][章节篇部卷回编]|"
    r"chapter\s*(?:1|i|one)\b|part\s*(?:1|i|one)\b|introduction|prologue)",
    re.IGNORECASE,
)

_CHAPTER_PREFIX_ONLY_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千万零〇0-9]{1,5}[章节篇部卷回编]|"
    r"(?:chapter|part|section|book)\s*(?:[0-9]{1,3}|[ivxlcdm]{1,6}|one|two|three|four|five|six|seven|eight|nine|ten))$",
    re.IGNORECASE,
)

_CHAPTER_HEADING_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千万零〇0-9]{1,5}[章节篇部卷回编]\b|"
    r"第[一二三四五六七八九十百千万零〇0-9]{1,5}[章节篇部卷回编]|"
    r"(?:chapter|part|section|book)\s*(?:[0-9]{1,3}|[ivxlcdm]{1,6})\b|"
    r"(?:导论|绪论|引言|引论|结语|结论|尾声|总论|introduction|conclusion|epilogue)(?:$|[:：\s]))",
    re.IGNORECASE,
)

_NOTES_REFS_HEADING_RE = re.compile(
    r"^(?:注释|尾注|脚注|参考文献|参考书目|引用文献|征引文献|文献目录|索引|术语表|"
    r"附录(?:[A-Z0-9一二三四五六七八九十]*)?|"
    r"notes|endnotes|references|bibliography|works\s*cited|index|glossary|appendix(?:\s*[A-Z0-9]+)?)$",
    re.IGNORECASE,
)

_BACK_MATTER_HEADING_RE = re.compile(
    r"^(?:后记|跋|译后记|编后记|译者后记|作者后记|出版后记|致谢|鸣谢|版权说明|"
    r"延伸阅读|书目推荐|相关书目|封底文字|作者简介|译者简介|"
    r"afterword|postscript|colophon|acknowledgments?|acknowledgements?|about\s+the\s+author)$",
    re.IGNORECASE,
)

_ROMAN_NUM_RE = re.compile(r"^[IVXLCDM]{1,6}$|^[ivxlcdm]{1,6}$")
_ARABIC_NUM_RE = re.compile(r"^\d{1,4}$")
_STANDALONE_PAGE_NUM_RE = re.compile(
    r"^\s*(?:[-—–·•~]\s*)?"
    r"(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6}|第\s*\d{1,4}\s*页|page\s*\d{1,4}(?:\s*/\s*\d{1,4})?)"
    r"\s*(?:[-—–·•~]\s*)?$",
    re.IGNORECASE,
)
_COMPOSITE_LEADING_NUM_RE = re.compile(
    r"^\s*(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})(?:\s+|(?<=0\d{2})(?=[\u4e00-\u9fff]))(?P<label>.+?)\s*$"
)
_COMPOSITE_TRAILING_NUM_RE = re.compile(
    r"^\s*(?P<label>.+?)(?:\s+|(?=0\d{2}$))(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s*$"
)
_TOC_ENTRY_LINE_RE = re.compile(
    r"(?:\t\s*(?:\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s*$"
    r"|(?:[.·…]{2,}|\s{2,})\s*(?:\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s*$"
    r"|^\s*(?:\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s{2,}\S+)"
)
_FOOTNOTE_START_RE = re.compile(
    r"^(?:[\u2460-\u2473\u3251-\u325f\u32b1-\u32bf\u2776-\u277f]"
    r"|\[\d{1,3}\]\s*\S"
    r"|(?:译注|原注|编者注|作者注|注\s*\d*|Note\s*\d*)[：:\s])",
    re.IGNORECASE,
)
_LIST_OR_CLAUSE_START_RE = re.compile(
    r"^(?:[•●▪■◆◇○►▶✓✔★☆]\s*"
    r"|[-–—\*]\s+"
    r"|[\u2460-\u2473\u2474-\u249b\u3220-\u3229]\s*"
    r"|\d{1,3}(?:\.\d{1,3}){0,2}[.、)）]\s*"
    r"|[（(]\d{1,3}[)）]\s*"
    r"|[一二三四五六七八九十]+[、.．]\s*"
    r"|[（(][一二三四五六七八九十]+[)）]\s*"
    r"|第[一二三四五六七八九十百千0-9]+[章节条款篇部])"
)
_SENTENCE_END_PUNCT = set("。！？.!?;；…")
_CLOSING_WRAPPER_PUNCT = set("”’\"'）】》」』)>")


# ---------------------------------------------------------------------------
# Image Helpers (Pure Pillow + NumPy, Zero cv2)
# ---------------------------------------------------------------------------


def _to_rgb_ndarray(img_rgb: Any) -> np.ndarray | None:
    if img_rgb is None:
        return None
    if isinstance(img_rgb, Image.Image) or (hasattr(img_rgb, "convert") and hasattr(img_rgb, "size")):
        return np.asarray(img_rgb.convert("RGB"), dtype=np.uint8)
    arr = np.asarray(img_rgb)
    if arr.size == 0:
        return None
    if arr.ndim == 2:
        g = arr.astype(np.uint8)
        return np.stack([g, g, g], axis=-1)
    if arr.ndim == 3 and arr.shape[2] >= 3:
        return arr[:, :, :3].astype(np.uint8)
    return None


def _is_effectively_blank_fallback(img_rgb: Any) -> bool:
    """Pure NumPy fallback blank-scan detector (matches image_enhance contract)."""
    arr = _to_rgb_ndarray(img_rgb)
    if arr is None or arr.size == 0:
        return False
    h, w = arr.shape[:2]
    if h < 4 or w < 4:
        return True
    scale = min(1.0, 300.0 / float(max(h, w)))
    if scale < 1.0:
        sw = max(4, int(round(w * scale)))
        sh = max(4, int(round(h * scale)))
        gray_im = Image.fromarray(arr, mode="RGB").resize((sw, sh), Image.Resampling.BILINEAR).convert("L")
        gray = np.asarray(gray_im, dtype=np.uint8)
    else:
        gray = np.asarray(Image.fromarray(arr, mode="RGB").convert("L"), dtype=np.uint8)

    gh, gw = gray.shape[:2]
    by = max(0, int(gh * 0.03))
    bx = max(0, int(gw * 0.03))
    inner = gray[by : max(by + 1, gh - by), bx : max(bx + 1, gw - bx)]
    if inner.size == 0:
        inner = gray

    dark_ratio = float(np.mean(inner < 210))
    if dark_ratio < 0.0005:
        return True
    p02, p98 = np.percentile(inner, [2, 98])
    return dark_ratio < 0.0015 and float(p98 - p02) < 25.0


def _check_blank_image(img_rgb: Any) -> bool:
    """Call image_enhance.is_effectively_blank_image when available, else pure NumPy fallback."""
    if img_rgb is None:
        return False
    try:
        from inkflow_pdf.engine.ocr.image_enhance import is_effectively_blank_image

        arr = _to_rgb_ndarray(img_rgb)
        if arr is None:
            return False
        return bool(is_effectively_blank_image(arr))
    except Exception:
        return _is_effectively_blank_fallback(img_rgb)


def _compute_visual_cover_metrics(img_rgb: Any) -> tuple[float, float, float, float]:
    """Return (rgb_sat_mean, ink_ratio, dark_bg_ratio, p90_gray) on a fast <=240px downsample."""
    arr = _to_rgb_ndarray(img_rgb)
    if arr is None or arr.size == 0:
        return 0.0, 0.0, 0.0, 255.0
    h, w = arr.shape[:2]
    scale = min(1.0, 240.0 / float(max(h, w, 1)))
    if scale < 1.0:
        sw = max(4, int(round(w * scale)))
        sh = max(4, int(round(h * scale)))
        small = np.asarray(
            Image.fromarray(arr, mode="RGB").resize((sw, sh), Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
    else:
        small = arr

    r = small[:, :, 0].astype(np.float32)
    g = small[:, :, 1].astype(np.float32)
    b = small[:, :, 2].astype(np.float32)
    sat = np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)
    rgb_sat = float(np.mean(sat))

    gray = 0.299 * r + 0.587 * g + 0.114 * b
    ink_ratio = float(np.mean(gray < 180.0))
    dark_bg_ratio = float(np.mean(gray < 120.0))
    p90 = float(np.percentile(gray, 90))
    return rgb_sat, ink_ratio, dark_bg_ratio, p90


# ---------------------------------------------------------------------------
# Pass A: Pre-OCR Zero/Low-Cost Filtering
# ---------------------------------------------------------------------------


def _normalize_compact(text: str) -> str:
    return re.sub(r"\s+", "", text or "").strip()


def _normalize_toc_titles(toc_title: str | Sequence[str] | None) -> list[str]:
    if not toc_title:
        return []
    if isinstance(toc_title, str):
        s = toc_title.strip()
        return [s] if s else []
    return [str(t).strip() for t in toc_title if str(t or "").strip()]


def _extract_median_dims(
    median_geom: PageGeometry | tuple[float, float] | None,
) -> tuple[float, float]:
    if median_geom is None:
        return 0.0, 0.0
    if isinstance(median_geom, PageGeometry):
        return float(median_geom.width_pt), float(median_geom.height_pt)
    if isinstance(median_geom, (tuple, list)) and len(median_geom) >= 2:
        return float(median_geom[0]), float(median_geom[1])
    return 0.0, 0.0


def classify_pre_ocr_role(
    page_index: int,
    total_pages: int,
    page_geom: PageGeometry,
    img_rgb: Any = None,
    toc_title: str | Sequence[str] = "",
    median_geom: PageGeometry | tuple[float, float] | None = None,
) -> BookPageRole | None:
    """Pass A pre-OCR classifier returning a non-body ``BookPageRole`` or ``None`` if uncertain.

    Detects:
    1. ``BLANK``: pure white / effectively empty scanned image.
    2. ``SPINE_JACKET``: abnormal width or height (>40% deviation from median page size)
       within first/last 5 pages, or explicit spine/jacket PDF bookmark.
    3. ``COVER`` / ``BACK_COVER``: high color saturation / high ink / shaded full-bleed
       graphic within first/last 3 pages, or explicit cover/back-cover PDF bookmark.
    """
    # 1. Pure blank scanned image check
    if img_rgb is not None and _check_blank_image(img_rgb):
        return BookPageRole.BLANK

    total = max(1, int(total_pages))
    in_front_5 = page_index < 5
    in_back_5 = total >= 4 and page_index >= max(0, total - 5)
    in_front_3 = page_index < min(3, max(1, total // 2 if total >= 2 else 1))
    in_back_3 = total >= 4 and page_index >= max(0, total - 3)

    # 2. Bookmark / TOC title cues on outer pages
    titles = _normalize_toc_titles(toc_title)
    for raw_t in titles:
        compact = _normalize_compact(raw_t)
        if not compact:
            continue
        if (in_front_5 or in_back_5) and _SPINE_JACKET_TOC_RE.search(raw_t):
            return BookPageRole.SPINE_JACKET
        if in_back_5 and _BACK_COVER_TOC_RE.match(compact):
            return BookPageRole.BACK_COVER
        if in_front_5 and _COVER_TOC_RE.match(compact):
            return BookPageRole.COVER
        if in_back_5 and _COVER_TOC_RE.match(compact):
            return BookPageRole.BACK_COVER

    # 3. Abnormal page dimensions in first/last 5 pages (e.g. narrow spine or unfolded jacket)
    med_w, med_h = _extract_median_dims(median_geom)
    if (in_front_5 or in_back_5) and med_w > 1.0 and med_h > 1.0:
        w_dev = abs(float(page_geom.width_pt) - med_w) / med_w
        h_dev = abs(float(page_geom.height_pt) - med_h) / med_h
        if w_dev > 0.40 or h_dev > 0.40:
            return BookPageRole.SPINE_JACKET

    # 4. Visual cover / back-cover features in first/last 3 pages
    if img_rgb is not None and (in_front_3 or in_back_3) and total >= 3:
        rgb_sat, ink_ratio, dark_bg_ratio, p90 = _compute_visual_cover_metrics(img_rgb)
        is_cover_visual = (
            rgb_sat >= 18.0
            or ink_ratio > 0.22
            or dark_bg_ratio > 0.16
            or (p90 < 230.0 and ink_ratio >= 0.15)
        )
        if is_cover_visual:
            return BookPageRole.COVER if in_front_3 else BookPageRole.BACK_COVER

    return None


def should_skip_page_before_ocr(
    page_index: int,
    total_pages: int,
    geom: PageGeometry,
    median_w: float,
    median_h: float,
    img_rgb: Any,
    toc_titles: Sequence[str] | str | None,
    options: ConvertOptions,
) -> tuple[bool, BookPageRole]:
    """Frozen Pass A gate deciding whether a page should be skipped before OCR.

    - ``BLANK`` is ALWAYS skipped (regardless of ``options.body_only``) so blank
      scans never fall back to full-page white JPEGs.
    - ``SPINE_JACKET``, ``COVER``, and ``BACK_COVER`` are skipped only when
      ``options.body_only`` is ``True``.
    """
    if img_rgb is not None and _check_blank_image(img_rgb):
        return True, BookPageRole.BLANK

    if not getattr(options, "body_only", False):
        return False, BookPageRole.BODY

    role = classify_pre_ocr_role(
        page_index=page_index,
        total_pages=total_pages,
        page_geom=geom,
        img_rgb=img_rgb,
        toc_title=toc_titles or "",
        median_geom=(median_w, median_h) if (median_w > 0 and median_h > 0) else None,
    )
    if role in (
        BookPageRole.BLANK,
        BookPageRole.SPINE_JACKET,
        BookPageRole.COVER,
        BookPageRole.BACK_COVER,
    ):
        return True, role
    return False, BookPageRole.BODY


# ---------------------------------------------------------------------------
# Pass B Helpers: Page-Level Feature Extraction & Role State Machine
# ---------------------------------------------------------------------------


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


def _char_jaccard(a: str, b: str) -> float:
    sa = {ch for ch in re.sub(r"\s+", "", a).lower() if ch.isalnum() or _is_cjk_char(ch)}
    sb = {ch for ch in re.sub(r"\s+", "", b).lower() if ch.isalnum() or _is_cjk_char(ch)}
    if not sa or not sb:
        return 0.0
    inter = len(sa & sb)
    union = len(sa | sb)
    return inter / float(union) if union > 0 else 0.0


def _parse_roman_int(token: str) -> int | None:
    s = token.strip().upper()
    if not s or not _ROMAN_NUM_RE.match(s):
        return None
    vals = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    total = 0
    prev = 0
    for ch in reversed(s):
        v = vals.get(ch, 0)
        if v < prev:
            total -= v
        else:
            total += v
            prev = v
    return total if 1 <= total <= 200 else None


def _parse_page_num_token(text: str) -> tuple[str | None, int | None, str]:
    """Extract (kind='arabic'|'roman'|None, int_value, remaining_label) from a short edge line."""
    s = (text or "").strip()
    if not s or len(s) > 60:
        return None, None, ""

    m_standalone = _STANDALONE_PAGE_NUM_RE.match(s)
    if m_standalone:
        tok = m_standalone.group("num").strip()
        m_digits = re.search(r"\d{1,4}", tok)
        if m_digits:
            return "arabic", int(m_digits.group(0)), ""
        rv = _parse_roman_int(tok)
        if rv is not None:
            return "roman", rv, ""

    m_lead = _COMPOSITE_LEADING_NUM_RE.match(s)
    if m_lead:
        tok = m_lead.group("num")
        label = m_lead.group("label").strip(" -—–·•|")
        if label:
            if _ARABIC_NUM_RE.match(tok):
                return "arabic", int(tok), label
            rv = _parse_roman_int(tok)
            if rv is not None and len(tok) <= 5:
                return "roman", rv, label

    m_trail = _COMPOSITE_TRAILING_NUM_RE.match(s)
    if m_trail:
        tok = m_trail.group("num")
        label = m_trail.group("label").strip(" -—–·•|")
        if label:
            if _ARABIC_NUM_RE.match(tok):
                return "arabic", int(tok), label
            rv = _parse_roman_int(tok)
            if rv is not None and len(tok) <= 5:
                return "roman", rv, label

    return None, None, ""


def _page_paragraphs(page: PageIR) -> list[ParagraphBlock]:
    return [b for b in page.blocks if isinstance(b, ParagraphBlock) and (b.text or "").strip()]


def _detect_edge_page_number(page: PageIR) -> tuple[str | None, int | None]:
    """Inspect explicit header/footer text first, then top/bottom 14% short lines for page numbers."""
    for raw_hf in (
        getattr(page, "footer_page_num", "") or "",
        getattr(page, "footer_text", "") or "",
        getattr(page, "header_text", "") or "",
    ):
        s_hf = str(raw_hf).strip()
        if not s_hf:
            continue
        # Check tab-split left/right segments first, then whole string
        pieces = [seg.strip() for seg in s_hf.split("\t") if seg.strip()] if "\t" in s_hf else []
        pieces.append(s_hf)
        for piece in pieces:
            kind, val, _ = _parse_page_num_token(piece)
            if kind is not None and val is not None:
                return kind, val

    if getattr(page, "_zones_enabled", False):
        return None, None

    paras = _page_paragraphs(page)
    if not paras:
        return None, None
    page_h = max(float(page.geometry.height_pt or 842.0), 100.0)
    # Check bottom band first (most books put page numbers at footer), then top band
    candidates: list[ParagraphBlock] = []
    for p in reversed(paras[-2:]):
        if p.bbox[1] >= page_h * 0.84 and len(p.text.strip()) <= 55 and not _FOOTNOTE_START_RE.match(p.text.strip()):
            candidates.append(p)
    for p in paras[:2]:
        if p.bbox[3] <= page_h * 0.16 and len(p.text.strip()) <= 55:
            candidates.append(p)

    for cand in candidates:
        kind, val, _ = _parse_page_num_token(cand.text)
        if kind is not None and val is not None:
            return kind, val
    return None, None


def _copyright_keyword_score(full_text_compact: str, full_text_raw: str) -> int:
    score = 0
    for pat in _COPYRIGHT_KEYWORD_GROUPS:
        if pat.search(full_text_compact) or pat.search(full_text_raw):
            score += 1
    return score


def _is_toc_page(
    page: PageIR,
    toc_titles: list[str],
    prev_was_toc: bool,
    page_pos_idx: int,
    total_pages: int,
) -> bool:
    if str(getattr(page, "page_role", "") or "").lower() == BookPageRole.TOC.value:
        return True
    paras = _page_paragraphs(page)
    if not paras:
        return False

    flagged_toc = sum(1 for p in paras if getattr(p, "is_toc_entry", False))
    top_compact = [_normalize_compact(p.text) for p in paras[:3]]
    has_toc_heading = any(_TOC_HEADING_RE.match(c) for c in top_compact)
    has_toc_bookmark = any(_TOC_HEADING_RE.match(_normalize_compact(t)) for t in toc_titles)

    if flagged_toc >= 2:
        return True
    if flagged_toc >= 1 and (has_toc_heading or has_toc_bookmark):
        return True

    entry_like = sum(1 for p in paras if _TOC_ENTRY_LINE_RE.search(p.text))
    if (has_toc_heading or has_toc_bookmark) and (entry_like >= 2 or len(paras) >= 3):
        # Verify lines are reasonably short (not a body page accidentally titled "目录")
        short_ratio = sum(1 for p in paras if len(p.text.strip()) <= 65) / float(len(paras))
        if short_ratio >= 0.70:
            return True

    in_front_zone = page_pos_idx < max(15, int(total_pages * 0.18))
    if (prev_was_toc or in_front_zone) and entry_like >= 4 and (entry_like / float(len(paras))) >= 0.40:
        return True

    return False


def _is_chapter_divider_page(page: PageIR, toc_titles: list[str]) -> bool:
    """Return True if page is a sparse half-title chapter divider (e.g. '第X章 + 标题')."""
    if any(b.block_type == "table" for b in page.blocks):
        return False
    paras = _page_paragraphs(page)
    if not (1 <= len(paras) <= 6):
        return False
    # Exclude publisher/title pages and TOC pages
    full_compact = _normalize_compact(" ".join(p.text for p in paras))
    if len(full_compact) > 110:
        return False
    if max(len(p.text.strip()) for p in paras) > 55:
        return False
    if _PUBLISHER_CUE_RE.search(full_compact) or _copyright_keyword_score(full_compact, " ".join(p.text for p in paras)) >= 2:
        return False
    if any(_TOC_HEADING_RE.match(_normalize_compact(p.text)) for p in paras[:3]):
        return False

    for p in paras[:5]:
        txt = p.text.strip()
        if _CHAPTER_HEADING_RE.match(txt) or _CHAPTER_PREFIX_ONLY_RE.match(_normalize_compact(txt)):
            return True
    for t in toc_titles:
        if _CHAPTER_HEADING_RE.match(t.strip()):
            return True
    return False


def _normalize_chapter_divider_page(page: PageIR) -> None:
    """Normalize a chapter divider page's chapter heading into Heading 1 and demote decorative text."""
    paras = _page_paragraphs(page)
    if not paras:
        return

    # Reset decorative running/display lines first so only the true chapter heading gets Heading 1
    for p in paras:
        p.heading_level = 0
        p.bold = False
        for sp in p.spans or ():
            sp.bold = False

    match_idx = -1
    is_prefix_only = False
    for idx, p in enumerate(paras):
        txt = p.text.strip()
        if _CHAPTER_PREFIX_ONLY_RE.match(_normalize_compact(txt)):
            match_idx = idx
            is_prefix_only = True
            break
        if _CHAPTER_HEADING_RE.match(txt):
            match_idx = idx
            break

    if (
        match_idx >= 0
        and is_prefix_only
        and (match_idx + 1) < len(paras)
        and len(paras[match_idx + 1].text.strip()) <= 45
        and not _CHAPTER_HEADING_RE.match(paras[match_idx + 1].text.strip())
    ):
        p_chap = paras[match_idx]
        p_title = paras[match_idx + 1]
        merged_txt = f"{p_chap.text.strip()} {p_title.text.strip()}"
        p_chap.text = merged_txt
        p_chap.heading_level = 1
        p_chap.bold = True
        p_chap.first_line_indent_pt = 0.0
        p_chap.spans = [
            TextSpan(
                text=merged_txt,
                font_name=p_chap.spans[0].font_name if p_chap.spans else "",
                font_size_pt=max(p_chap.font_size_pt, p_title.font_size_pt, 15.0),
                bold=True,
                color_hex=p_chap.color_hex,
            )
        ]
        page.blocks = [b for b in page.blocks if b is not p_title]
    elif match_idx >= 0:
        target = paras[match_idx]
        target.heading_level = 1
        target.bold = True
        target.first_line_indent_pt = 0.0
        for sp in target.spans or ():
            sp.bold = True
    else:
        paras[0].heading_level = 1
        paras[0].bold = True
        paras[0].first_line_indent_pt = 0.0
        for sp in paras[0].spans or ():
            sp.bold = True


def _is_title_page(page: PageIR, toc_titles: list[str], total_pages: int = 10) -> bool:
    """Detect front title/half-title page before body starts (short lines + publisher/author/centered)."""
    if any(b.block_type == "table" for b in page.blocks):
        return False
    paras = _page_paragraphs(page)
    if not paras:
        return False

    raw_join = "\n".join(p.text.strip() for p in paras)
    compact = _normalize_compact(raw_join)
    if len(compact) >= 120:
        return False
    if max(len(_normalize_compact(p.text)) for p in paras) >= 40:
        return False

    if any(_TITLE_PAGE_TOC_RE.match(_normalize_compact(t)) for t in toc_titles):
        return True
    if _PUBLISHER_CUE_RE.search(raw_join) or _PUBLISHER_CUE_RE.search(compact):
        return True
    if _AUTHOR_TRANSLATOR_CUE_RE.search(raw_join):
        return True

    # Prose sentences ending with Chinese period are body text, not title pages
    if any(p.text.strip().endswith("。") for p in paras):
        return False

    # Multi-page book half-title page: all short centered lines before body/TOC
    if total_pages >= 4 and len(paras) <= 5 and all(len(_normalize_compact(p.text)) <= 24 for p in paras):
        centered_cnt = sum(1 for p in paras if p.alignment == "center")
        if centered_cnt == len(paras) and (len(paras) >= 2 or paras[0].font_size_pt >= 14.0):
            return True
    return False


def _classify_pages_pass_b(
    pages: list[PageIR],
    meta: PreprocessMeta,
) -> dict[int, BookPageRole]:
    """Classify every PageIR into a semantic ``BookPageRole`` via a generic book state machine."""
    total = len(pages)
    if total == 0:
        return {}

    # Map page_index -> list of PDF bookmark titles
    toc_by_page: dict[int, list[str]] = {}
    for item in getattr(meta, "toc", None) or []:
        t = str(getattr(item, "title", "") or "").strip()
        pidx = int(getattr(item, "page_index", -1))
        if t and pidx >= 0:
            toc_by_page.setdefault(pidx, []).append(t)

    # First pass: inspect edge page numbers & basic text metrics
    edge_nums: list[tuple[str | None, int | None]] = [_detect_edge_page_number(p) for p in pages]

    roles: dict[int, BookPageRole] = {}
    body_started = False
    in_front_matter = False
    front_matter_pages = 0
    in_notes_refs = False
    in_back_matter = False
    prev_was_toc = False

    orig_total = max(total, int(getattr(meta, "original_page_count", 0) or 0))
    is_subset = orig_total > total
    eff_total = orig_total if is_subset else total

    front_cap = max(15, int(eff_total * 0.22))
    back_zone_start = int(eff_total * 0.85) if eff_total >= 8 else max(1, eff_total - 2)
    copyright_front_limit = min(12, max(4, int(eff_total * 0.12))) if eff_total > 20 else eff_total
    copyright_back_start = max(0, eff_total - max(12, int(eff_total * 0.12))) if eff_total > 20 else 0
    title_front_limit = min(10, max(4, int(eff_total * 0.15)))

    for pos, page in enumerate(pages):
        pidx = page.page_index
        eff_idx = (
            int(getattr(page.geometry, "source_page_index", pidx)) if is_subset else pos
        )
        existing_role = str(getattr(page, "page_role", "") or getattr(page, "book_role", "") or "").lower()
        if existing_role in (
            BookPageRole.COVER.value,
            BookPageRole.BACK_COVER.value,
            BookPageRole.SPINE_JACKET.value,
            BookPageRole.BLANK.value,
        ):
            roles[pos] = BookPageRole(existing_role)
            prev_was_toc = False
            continue

        paras = _page_paragraphs(page)
        has_non_para = any(b.block_type in ("table", "image") for b in page.blocks)
        if page.source_kind == "blank_scan" or (not paras and not has_non_para):
            roles[pos] = BookPageRole.BLANK
            prev_was_toc = False
            continue

        toc_titles = toc_by_page.get(pidx, [])
        raw_text = "\n".join(p.text.strip() for p in paras)
        compact_text = _normalize_compact(raw_text)
        total_chars = len(compact_text)
        top_compacts = [_normalize_compact(p.text) for p in paras[:2]]
        edge_kind, edge_val = edge_nums[pos]

        # 1. Explicit Cover / Back-Cover / Spine bookmark check
        if eff_idx < 5 or eff_idx >= eff_total - 5:
            for t in toc_titles:
                tc = _normalize_compact(t)
                if _SPINE_JACKET_TOC_RE.search(t):
                    roles[pos] = BookPageRole.SPINE_JACKET
                    break
                if eff_idx >= eff_total - 5 and _BACK_COVER_TOC_RE.match(tc):
                    roles[pos] = BookPageRole.BACK_COVER
                    break
                if eff_idx < 5 and _COVER_TOC_RE.match(tc):
                    roles[pos] = BookPageRole.COVER
                    break
            if pos in roles:
                prev_was_toc = False
                continue

        # 2. COPYRIGHT page (front/back edges, or anywhere in small <=20p docs)
        in_copyright_zone = (eff_idx < copyright_front_limit) or (eff_idx >= copyright_back_start)
        if in_copyright_zone:
            c_score = _copyright_keyword_score(compact_text, raw_text)
            bm_copyright = any(_COPYRIGHT_TOC_RE.search(t) for t in toc_titles)
            if (c_score >= 4) or (c_score >= 3 and total_chars < 1600) or (bm_copyright and c_score >= 1):
                roles[pos] = BookPageRole.COPYRIGHT
                prev_was_toc = False
                continue

        # 3. TOC page
        if _is_toc_page(page, toc_titles, prev_was_toc, eff_idx, eff_total):
            roles[pos] = BookPageRole.TOC
            prev_was_toc = True
            in_front_matter = False
            continue
        prev_was_toc = False

        # 4. CHAPTER_DIVIDER (before checking TITLE_PAGE so "第一章" divider isn't confused with title page)
        if _is_chapter_divider_page(page, toc_titles):
            roles[pos] = BookPageRole.CHAPTER_DIVIDER
            body_started = True
            in_front_matter = False
            in_notes_refs = False
            continue

        # 5. Pre-body zone: check BODY start triggers, TITLE_PAGE, FRONT_MATTER
        if not body_started:
            # Explicit body-start heading or bookmark (e.g. "导论", "第一章", "Introduction")
            has_body_start_heading = any(
                _BODY_START_HEADING_RE.match(c) for c in top_compacts
            ) or any(_BODY_START_HEADING_RE.match(_normalize_compact(t)) for t in toc_titles)
            has_front_heading = any(
                _FRONT_MATTER_HEADING_RE.match(c) for c in top_compacts
            ) or any(_FRONT_MATTER_HEADING_RE.match(_normalize_compact(t)) for t in toc_titles)

            # Arabic page number 1 / 001 (or small Arabic page number when not a front-matter heading)
            is_arabic_start = (edge_kind == "arabic" and edge_val is not None and 1 <= edge_val <= 3 and not has_front_heading)

            if has_body_start_heading or is_arabic_start:
                body_started = True
                in_front_matter = False
                roles[pos] = BookPageRole.BODY
                continue

            # Front matter entry (heading match or Roman numeral page footer)
            if has_front_heading or (edge_kind == "roman" and eff_idx < front_cap):
                roles[pos] = BookPageRole.FRONT_MATTER
                in_front_matter = True
                front_matter_pages += 1
                continue

            # Front matter continuation (e.g. page 2 of Acknowledgments)
            if in_front_matter and front_matter_pages < front_cap and eff_idx < front_cap:
                roles[pos] = BookPageRole.FRONT_MATTER
                front_matter_pages += 1
                continue

            # Title / half-title page in front pages before body begins
            if eff_idx < title_front_limit and _is_title_page(page, toc_titles, total_pages=eff_total):
                roles[pos] = BookPageRole.TITLE_PAGE
                continue

            # Otherwise body begins here!
            body_started = True
            in_front_matter = False

        # 6. Post-body zone: BACK_MATTER (last 15%), NOTES_REFS (second half), or BODY
        in_back_zone = eff_idx >= back_zone_start
        has_back_heading = any(
            _BACK_MATTER_HEADING_RE.match(c) for c in top_compacts
        ) or any(_BACK_MATTER_HEADING_RE.match(_normalize_compact(t)) for t in toc_titles)

        if in_back_zone and has_back_heading:
            roles[pos] = BookPageRole.BACK_MATTER
            in_back_matter = True
            in_notes_refs = False
            continue

        if in_back_matter and in_back_zone:
            # Stay in back matter unless a new chapter heading starts
            if any(_CHAPTER_HEADING_RE.match(p.text.strip()) for p in paras[:2]):
                in_back_matter = False
            else:
                roles[pos] = BookPageRole.BACK_MATTER
                continue

        has_notes_heading = any(
            _NOTES_REFS_HEADING_RE.match(c) for c in top_compacts
        ) or any(_NOTES_REFS_HEADING_RE.match(_normalize_compact(t)) for t in toc_titles)
        if has_notes_heading and (eff_idx >= int(eff_total * 0.35) or eff_total <= 6):
            roles[pos] = BookPageRole.NOTES_REFS
            in_notes_refs = True
            continue

        if in_notes_refs:
            roles[pos] = BookPageRole.NOTES_REFS
            continue

        roles[pos] = BookPageRole.BODY

    return roles


# ---------------------------------------------------------------------------
# Pass B Step 2: OCR Cross-Page Running Header & Footer Stripping
# ---------------------------------------------------------------------------


def _strip_ocr_headers_footers(
    pages: list[PageIR],
    meta: PreprocessMeta,
    options: ConvertOptions,
) -> int:
    """Detect and strip repeating OCR running headers/footers and page numbers across pages.

    Returns the number of removed header/footer blocks. When ``options.hf_mode`` is
    ``HeaderFooterMode.NATIVE``, backfills ``meta.header_footer`` if not already populated.
    """
    if options.hf_mode == HeaderFooterMode.KEEP_BODY:
        return 0

    ocr_pages = [
        p for p in pages
        if p.source_kind == "ocr"
        and getattr(p, "page_role", "body") not in (BookPageRole.TOC.value, BookPageRole.CHAPTER_DIVIDER.value)
    ]
    if len(ocr_pages) < 2:
        return 0

    # Collect known TOC / chapter headings to assist matching chapter running headers/footers
    known_titles: list[str] = []
    for item in getattr(meta, "toc", None) or []:
        t = str(getattr(item, "title", "") or "").strip()
        if len(t) >= 2:
            known_titles.append(t)
    for p in pages:
        if getattr(p, "page_role", "") == BookPageRole.CHAPTER_DIVIDER.value:
            for blk in _page_paragraphs(p):
                if len(blk.text.strip()) >= 2:
                    known_titles.append(blk.text.strip())

    # Candidate records: (page, block, band='top'|'bottom', num_kind, num_val, label, raw_text)
    candidates: list[dict[str, Any]] = []
    for p in ocr_pages:
        paras = _page_paragraphs(p)
        if len(paras) < 2:
            continue
        page_h = max(float(p.geometry.height_pt or 842.0), 100.0)

        # Top band candidates (first 2 paragraphs within top 12% of page)
        for blk in paras[:2]:
            txt = blk.text.strip()
            if (
                not getattr(blk, "is_toc_entry", False)
                and not getattr(blk, "is_footnote", False)
                and len(txt) <= 55
                and blk.bbox[1] <= page_h * 0.115
                and blk.bbox[3] <= page_h * 0.145
            ):
                nkind, nval, label = _parse_page_num_token(txt)
                candidates.append(
                    {
                        "page": p,
                        "block": blk,
                        "band": "top",
                        "num_kind": nkind,
                        "num_val": nval,
                        "label": label,
                        "raw": txt,
                    }
                )

        # Bottom band candidates (last 2 paragraphs within bottom 13% of page, excluding footnotes)
        for blk in paras[-2:]:
            txt = blk.text.strip()
            if (
                not getattr(blk, "is_toc_entry", False)
                and not getattr(blk, "is_footnote", False)
                and not _FOOTNOTE_START_RE.match(txt)
                and len(txt) <= 55
                and blk.bbox[1] >= page_h * 0.86
            ):
                nkind, nval, label = _parse_page_num_token(txt)
                candidates.append(
                    {
                        "page": p,
                        "block": blk,
                        "band": "bottom",
                        "num_kind": nkind,
                        "num_val": nval,
                        "label": label,
                        "raw": txt,
                    }
                )

    if not candidates:
        return 0

    removed_blocks: set[int] = set()
    header_labels: Counter[str] = Counter()
    footer_labels: Counter[str] = Counter()
    page_num_in_top = 0
    page_num_in_bottom = 0

    for band in ("top", "bottom"):
        band_cands = [c for c in candidates if c["band"] == band]
        if not band_cands:
            continue

        # Count pages having numeric tokens in this band
        num_pages = {c["page"].page_index for c in band_cands if c["num_kind"] is not None}
        composite_cands = [c for c in band_cands if c["num_kind"] is not None and c["label"]]

        is_subset_hf = (
            meta is not None
            and int(getattr(meta, "original_page_count", 0) or 0) > len(pages)
        )
        # Check monotonic page number progression across pages in this band
        ordered_nums = sorted(
            [
                (
                    int(getattr(c["page"].geometry, "source_page_index", c["page"].page_index))
                    if is_subset_hf
                    else c["page"].page_index,
                    c["num_val"],
                )
                for c in band_cands
                if c["num_kind"] == "arabic" and c["num_val"] is not None
            ],
            key=lambda x: x[0],
        )
        monotonic_pairs = 0
        for i in range(1, len(ordered_nums)):
            dp = ordered_nums[i][0] - ordered_nums[i - 1][0]
            dn = ordered_nums[i][1] - ordered_nums[i - 1][1]
            if dp > 0 and 0 <= dn <= dp + 4:
                monotonic_pairs += 1
        has_monotonic_seq = len(ordered_nums) >= 2 and monotonic_pairs >= max(1, int((len(ordered_nums) - 1) * 0.5))

        # 1. Standalone page numbers across >= 2 pages
        if len(num_pages) >= 2:
            for c in band_cands:
                if c["num_kind"] is not None and not c["label"]:
                    removed_blocks.add(id(c["block"]))
                    if band == "top":
                        page_num_in_top += 1
                    else:
                        page_num_in_bottom += 1

        # 2. Composite running header/footer (book/chapter title + page number)
        for i, c in enumerate(composite_cands):
            lbl = c["label"]
            matched = False
            # Match another page's composite label with Jaccard >= 0.65 (tolerates OCR noise like 乐〗见)
            for j, other in enumerate(composite_cands):
                if i == j or other["page"].page_index == c["page"].page_index:
                    continue
                if _char_jaccard(lbl, other["label"]) >= 0.65:
                    matched = True
                    break
            # Or match known book/chapter title
            if not matched and known_titles:
                if any(_char_jaccard(lbl, kt) >= 0.60 for kt in known_titles):
                    matched = True
            # Or part of a clear monotonic page-number sequence in this edge band
            if not matched and has_monotonic_seq and c["num_kind"] == "arabic":
                matched = True

            if matched:
                removed_blocks.add(id(c["block"]))
                if band == "top":
                    page_num_in_top += 1
                    header_labels[lbl] += 1
                else:
                    page_num_in_bottom += 1
                    footer_labels[lbl] += 1

        # 3. Static repeating header/footer (without page numbers)
        static_cands = [c for c in band_cands if id(c["block"]) not in removed_blocks]
        min_static_pages = 2 if len(ocr_pages) <= 6 else max(3, int(len(ocr_pages) * 0.25))
        for c in static_cands:
            raw_c = c["raw"]
            if len(_normalize_compact(raw_c)) < 2:
                continue
            matching_pages = {c["page"].page_index}
            for other in static_cands:
                if other["page"].page_index == c["page"].page_index:
                    continue
                if _char_jaccard(raw_c, other["raw"]) >= 0.72:
                    matching_pages.add(other["page"].page_index)
            if len(matching_pages) >= min_static_pages:
                removed_blocks.add(id(c["block"]))
                if band == "top":
                    header_labels[raw_c] += 1
                else:
                    footer_labels[raw_c] += 1

    if not removed_blocks:
        return 0

    removed_count = 0
    for p in ocr_pages:
        before = len(p.blocks)
        p.blocks = [b for b in p.blocks if id(b) not in removed_blocks]
        removed_count += before - len(p.blocks)

    # Backfill native Word header/footer spec when hf_mode == NATIVE
    if options.hf_mode == HeaderFooterMode.NATIVE and meta is not None:
        hf = meta.header_footer
        if not (hf.has_header or hf.has_footer or hf.has_page_number):
            if header_labels:
                hf.has_header = True
                hf.header_text = header_labels.most_common(1)[0][0]
                hf.header_alignment = "center"
            if footer_labels:
                hf.has_footer = True
                hf.footer_text = footer_labels.most_common(1)[0][0]
                hf.footer_alignment = "center"
            if page_num_in_bottom > 0 and page_num_in_bottom >= page_num_in_top:
                hf.has_page_number = True
                hf.page_number_in_footer = True
            elif page_num_in_top > 0:
                hf.has_page_number = True
                hf.page_number_in_header = True

    return removed_count


# ---------------------------------------------------------------------------
# Pass B Step 3: Footnote Tagging & OCR Cross-Page Continuation Merging
# ---------------------------------------------------------------------------


def _tag_page_footnotes(page: PageIR) -> None:
    """Identify page-bottom footnotes on OCR BODY pages and mark ``is_footnote=True``."""
    if page.source_kind != "ocr" or getattr(page, "page_role", "body") != BookPageRole.BODY.value:
        return
    paras = _page_paragraphs(page)
    if len(paras) < 2:
        return

    page_h = max(float(page.geometry.height_pt or 842.0), 100.0)
    body_sizes = [p.font_size_pt for p in paras if p.heading_level == 0 and len(p.text.strip()) >= 15]
    body_fs = float(statistics.median(body_sizes)) if body_sizes else 10.5

    # Inspect up to the bottom 3 paragraphs from bottom up
    scan_start = max(1, len(paras) - 3)
    footnote_below = False
    for idx in range(len(paras) - 1, scan_start - 1, -1):
        blk = paras[idx]
        if blk.heading_level > 0 or getattr(blk, "is_toc_entry", False):
            footnote_below = False
            continue
        if getattr(blk, "is_footnote", False):
            footnote_below = True
            continue

        txt = blk.text.strip()
        prev_blk = paras[idx - 1]
        v_gap = blk.bbox[1] - prev_blk.bbox[3]
        starts_fn = bool(_FOOTNOTE_START_RE.match(txt))
        is_smaller = blk.font_size_pt <= body_fs * 0.88
        in_lower_half = blk.bbox[1] >= page_h * 0.55
        in_bottom_quarter = blk.bbox[1] >= page_h * 0.72

        if starts_fn and in_lower_half and (blk.font_size_pt <= body_fs * 0.96 or v_gap >= body_fs * 1.2 or footnote_below):
            blk.is_footnote = True
            blk.first_line_indent_pt = 0.0
            blk.left_indent_pt = max(blk.left_indent_pt, round(blk.font_size_pt * 1.0, 1))
            footnote_below = True
        elif is_smaller and in_bottom_quarter and (v_gap >= body_fs * 1.3 or footnote_below) and len(txt) <= 280:
            blk.is_footnote = True
            blk.first_line_indent_pt = 0.0
            blk.left_indent_pt = max(blk.left_indent_pt, round(blk.font_size_pt * 1.0, 1))
            footnote_below = True
        else:
            footnote_below = False


def _ends_complete_sentence(text: str) -> bool:
    s = (text or "").rstrip()
    if not s:
        return True
    last = s[-1]
    if last in _SENTENCE_END_PUNCT:
        return True
    if last in _CLOSING_WRAPPER_PUNCT and len(s) >= 2 and s[-2] in _SENTENCE_END_PUNCT:
        return True
    return False


def _join_continuation_text(prev_text: str, next_text: str) -> str:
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


def _merge_paragraph_into(target: ParagraphBlock, cont: ParagraphBlock) -> None:
    """Append continuation paragraph ``cont`` cleanly onto ``target``."""
    prev_text = target.text
    next_text = cont.text
    joined = _join_continuation_text(prev_text, next_text)
    target.text = joined

    a = prev_text.rstrip()
    b = next_text.lstrip()
    last_ch = a[-1] if a else ""
    first_ch = b[0] if b else ""
    need_space = (
        bool(last_ch)
        and bool(first_ch)
        and not (_is_cjk_char(last_ch) or _is_cjk_char(first_ch))
        and not (last_ch == "-" and first_ch.isascii() and first_ch.islower())
    )

    if target.spans or cont.spans:
        t_spans = list(target.spans) if target.spans else [
            TextSpan(
                text=prev_text,
                font_size_pt=target.font_size_pt,
                bold=target.bold,
                italic=target.italic,
                color_hex=target.color_hex,
            )
        ]
        c_spans = list(cont.spans) if cont.spans else [
            TextSpan(
                text=next_text,
                font_size_pt=cont.font_size_pt,
                bold=cont.bold,
                italic=cont.italic,
                color_hex=cont.color_hex,
            )
        ]
        if last_ch == "-" and first_ch.isascii() and first_ch.islower() and t_spans:
            t_spans[-1].text = t_spans[-1].text.rstrip("-")
        if c_spans:
            first_c = c_spans[0]
            if need_space and not first_c.text.startswith(" "):
                first_c = TextSpan(
                    text=" " + first_c.text,
                    font_name=first_c.font_name,
                    font_size_pt=first_c.font_size_pt,
                    bold=first_c.bold,
                    italic=first_c.italic,
                    underline=first_c.underline,
                    color_hex=first_c.color_hex,
                    bbox=first_c.bbox,
                    superscript=first_c.superscript,
                    subscript=first_c.subscript,
                    strikethrough=first_c.strikethrough,
                    bg_color_hex=first_c.bg_color_hex,
                )
            # Coalesce if identical style
            if (
                t_spans
                and t_spans[-1].bold == first_c.bold
                and t_spans[-1].italic == first_c.italic
                and t_spans[-1].underline == first_c.underline
                and t_spans[-1].color_hex == first_c.color_hex
                and abs(t_spans[-1].font_size_pt - first_c.font_size_pt) < 0.2
                and t_spans[-1].font_name == first_c.font_name
            ):
                t_spans[-1].text += first_c.text
                t_spans.extend(c_spans[1:])
            else:
                t_spans.append(first_c)
                t_spans.extend(c_spans[1:])
        target.spans = t_spans


def _merge_ocr_cross_page_continuations(pages: list[PageIR]) -> int:
    """Merge unfinished cross-page OCR prose paragraphs and keep page-bottom footnotes deferred."""
    if len(pages) < 2:
        return 0

    for p in pages:
        _tag_page_footnotes(p)

    merged_count = 0
    for idx in range(len(pages) - 1):
        prev_page = pages[idx]
        curr_page = pages[idx + 1]

        if prev_page.source_kind != "ocr" or curr_page.source_kind != "ocr":
            continue
        if (
            getattr(prev_page, "page_role", "body") != BookPageRole.BODY.value
            or getattr(curr_page, "page_role", "body") != BookPageRole.BODY.value
        ):
            continue
        if curr_page.page_index - prev_page.page_index > 1:
            continue
        prev_src = int(getattr(prev_page.geometry, "source_page_index", prev_page.page_index))
        curr_src = int(getattr(curr_page.geometry, "source_page_index", curr_page.page_index))
        if curr_src - prev_src > 1:
            continue
        if not prev_page.blocks or not curr_page.blocks:
            continue

        # Locate the last non-footnote block on prev_page (skipping trailing page-bottom footnotes)
        last_body_idx = len(prev_page.blocks) - 1
        while (
            last_body_idx >= 0
            and isinstance(prev_page.blocks[last_body_idx], ParagraphBlock)
            and getattr(prev_page.blocks[last_body_idx], "is_footnote", False)
        ):
            last_body_idx -= 1

        if last_body_idx < 0:
            continue

        last_body = prev_page.blocks[last_body_idx]
        first_curr = curr_page.blocks[0]

        if not isinstance(last_body, ParagraphBlock) or not isinstance(first_curr, ParagraphBlock):
            continue
        if (
            last_body.heading_level > 0
            or first_curr.heading_level > 0
            or getattr(last_body, "is_toc_entry", False)
            or getattr(first_curr, "is_toc_entry", False)
            or getattr(first_curr, "is_footnote", False)
        ):
            continue
        if last_body.alignment not in ("left", "justify") or first_curr.alignment not in ("left", "justify"):
            continue
        if _ends_complete_sentence(last_body.text):
            continue

        # Require prev paragraph to be genuine body prose (not a tiny short line)
        geom = prev_page.geometry
        printable_w = max(
            120.0,
            float(geom.width_pt) - min(float(geom.margin_left_pt), 72.0) - min(float(geom.margin_right_pt), 72.0),
        )
        last_w = max(0.0, last_body.bbox[2] - last_body.bbox[0])
        if last_w < printable_w * 0.50 and len(last_body.text.strip()) < 22:
            continue

        # Next page's first paragraph must NOT have first-line indent, hanging indent, or list/heading start
        if first_curr.first_line_indent_pt >= max(first_curr.font_size_pt * 0.9, 8.0):
            continue
        if first_curr.hanging_indent_pt > 0.0:
            continue
        if _LIST_OR_CLAUSE_START_RE.match(first_curr.text.strip()):
            continue
        if abs(first_curr.font_size_pt - last_body.font_size_pt) > 1.8:
            continue

        # Merge continuation into last_body; trailing footnotes stay AFTER last_body (never wedged mid-sentence!)
        _merge_paragraph_into(last_body, first_curr)
        curr_page.blocks.pop(0)
        setattr(curr_page, "_suppress_page_break", True)
        merged_count += 1

    return merged_count


# ---------------------------------------------------------------------------
# Pass B Public Entry Point
# ---------------------------------------------------------------------------


def filter_and_refine_ocr_pages(
    pages: list[PageIR],
    meta: PreprocessMeta,
    options: ConvertOptions,
) -> tuple[list[PageIR], int]:
    """Post-OCR document-wide role filtering, H/F stripping, and cross-page prose refinement.

    Returns ``(kept_pages, skipped_non_body_pages)``.
    - When ``options.body_only`` is ``False``, zero pages are skipped
      (``skipped_non_body_pages == 0``), while OCR cross-page H/F stripping and
      cross-page prose continuation merging still clean up multi-page OCR books.
    - When ``options.body_only`` is ``True``, skips ``COVER``, ``BACK_COVER``,
      ``SPINE_JACKET``, ``BLANK``, ``TITLE_PAGE``, ``COPYRIGHT``, ``FRONT_MATTER``,
      ``BACK_MATTER``, and (unless ``options.body_only_keep_toc``) ``TOC``.
      Preserves ``CHAPTER_DIVIDER`` (normalized to Heading 1), ``BODY``, and ``NOTES_REFS``.
    """
    if not pages:
        return [], 0

    zones_enabled = bool(getattr(options, "zones", None) and options.zones.enabled)
    if zones_enabled:
        for p in pages:
            setattr(p, "_zones_enabled", True)

    roles_by_pos = _classify_pages_pass_b(pages, meta)
    for pos, page in enumerate(pages):
        role = roles_by_pos.get(pos, BookPageRole.BODY)
        if hasattr(page, "page_role"):
            page.page_role = role.value
        else:
            setattr(page, "page_role", role.value)
        if hasattr(page, "book_role"):
            page.book_role = role.value
        if role == BookPageRole.CHAPTER_DIVIDER:
            _normalize_chapter_divider_page(page)

    body_only = bool(getattr(options, "body_only", False))
    keep_toc = bool(getattr(options, "body_only_keep_toc", False))

    skip_roles: set[BookPageRole] = {
        BookPageRole.COVER,
        BookPageRole.BACK_COVER,
        BookPageRole.SPINE_JACKET,
        BookPageRole.BLANK,
        BookPageRole.TITLE_PAGE,
        BookPageRole.COPYRIGHT,
        BookPageRole.FRONT_MATTER,
        BookPageRole.BACK_MATTER,
    }
    if not keep_toc:
        skip_roles.add(BookPageRole.TOC)

    kept_pages: list[PageIR] = []
    skipped_count = 0

    for pos, page in enumerate(pages):
        role = roles_by_pos.get(pos, BookPageRole.BODY)
        if body_only and role in skip_roles:
            skipped_count += 1
            continue
        kept_pages.append(page)

    # Strip repeating OCR running headers/footers across kept pages (skip when custom zones already cropped body)
    if not zones_enabled:
        _strip_ocr_headers_footers(kept_pages, meta, options)

    # Merge unfinished cross-page OCR prose paragraphs & keep page-bottom footnotes deferred
    _merge_ocr_cross_page_continuations(kept_pages)

    return kept_pages, skipped_count


__all__ = [
    "BookPageRole",
    "classify_pre_ocr_role",
    "filter_and_refine_ocr_pages",
    "should_skip_page_before_ocr",
]
