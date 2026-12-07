"""Intelligent automatic header and footer detection & extraction for OCR pages.

Combines visual horizontal rule detection, margin geometry, font-size ratio vs body,
page-number syntax, left/right tab splitting, and cross-page (including odd/even
alternating book header) consistency to separate headers and footers from body text
without requiring manual zone drawing.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import re
import statistics
from typing import Any, Sequence

import numpy as np

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode
from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces
from inkflow_pdf.engine.ir import (
    BBox,
    HeaderFooterSpec,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessMeta,
)
from inkflow_pdf.engine.preprocess.bands import (
    ExtractedBandRecord,
    _join_band_fragments,
    _split_band_row_left_right,
    synthesize_header_footer_spec,
)

from .base import OCRLine, OCRPageResult, OCRWord
from .image_enhance import normalize_cjk_quotes

# ---------------------------------------------------------------------------
# Lexical & Structural Patterns
# ---------------------------------------------------------------------------

_PURE_RULE_NOISE_RE = re.compile(r"^[\s_\-—–─━=~·•.]{3,}$")
_EDGE_RULE_NOISE_LEAD_RE = re.compile(r"^(?:[_\─━=]{2,}|—{3,}|-{3,})\s*")
_EDGE_RULE_NOISE_TRAIL_RE = re.compile(r"\s*(?:[_\─━=]{2,}|—{3,}|-{3,})$")

_ROMAN_TOKEN_RE = re.compile(
    r"^(?:M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})|[ⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫⅰⅱⅲⅳⅴⅵⅶⅷⅸⅹ]+)$",
    re.IGNORECASE,
)

_STANDALONE_PNUM_RE = re.compile(
    r"^(?:"
    r"[-—–─·•\[\(（【〔\s]*\d{1,4}[-—–─·•\]\)）】〕\s]*"
    r"|第\s*[\d一二三四五六七八九十百零○]+\s*页(?:\s*[/／|·\-—]?\s*共\s*[\d一二三四五六七八九十百]+\s*页)?"
    r"|Page\s+\d{1,4}(?:\s+of\s+\d{1,4})?"
    r"|P\.?\s*\d{1,4}"
    r"|\d{1,4}\s*[/／]\s*\d{1,4}"
    r"|[-—–─·•\s]*[IVXLCDMⅠⅡⅢⅣⅤⅥⅦⅧⅨⅩⅪⅫ]{1,7}[-—–─·•\s]*"
    r")$",
    re.IGNORECASE,
)

# Leading page number + running title, e.g. "002 现代情感结构研究" or "16 / 德法之争"
# Excludes numbered headings like "1. 导论", "1、导论", "1.1 背景", "2026年..."
_COMP_LEAD_PNUM_RE = re.compile(
    r"^(?P<num>\d{1,4})(?P<sep>\s*[/／|｜·•\-—]\s*|\s+)(?P<rest>\S.{0,44})$"
)
_HEADING_NUMBER_PREFIX_RE = re.compile(
    r"^(?:"
    r"\d+\s*[.、．:：)]\s*\S"
    r"|\d+\.\d+"
    r"|\d{4}\s*[年\-/／.]"
    r"|\d+\s*(?:%|元|万|亿|km|mm|cm|kg|mg|ml|GB|MB|KB)\b"
    r")",
    re.IGNORECASE,
)

# Trailing running title + page number, e.g. "德法之争  16" or "导论 · 015"
_COMP_TRAIL_PNUM_RE = re.compile(
    r"^(?P<rest>.{2,44}?\S)(?P<sep>\s*[/／|｜·•\-—]\s*|\s+)(?P<num>\d{1,4}|Page\s+\d{1,4}|第\s*\d{1,4}\s*页)$",
    re.IGNORECASE,
)
_TOC_DOT_LEADER_RE = re.compile(r"(?:\.{3,}|…{2,}|·{4,}|•{4,})")

_FOOTNOTE_HEAD_RE = re.compile(
    r"^\s*(?:"
    r"[①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳⑴⑵⑶⑷⑸⑹⑺⑻⑼⑽]"
    r"|\[\d{1,3}\]"
    r"|【\d{1,3}】"
    r"|〔\d{1,3}〕"
    r"|\(\d{1,3}\)\s*\S"
    r"|（\d{1,3}）\s*\S"
    r"|(?:注|译注|编注|注释|资料来源|数据来源)\s*[：:]"
    r"|[*†‡§]\s*\S"
    r")"
)

_CHAPTER_HEADING_RE = re.compile(
    r"^\s*(?:"
    r"第\s*[一二三四五六七八九十百零○\d]+\s*[章节篇部卷回讲]"
    r"|[一二三四五六七八九十]+[、.．]\s*\S"
    r"|[（(][一二三四五六七八九十\d]+[)）]\s*\S"
    r"|(?:Chapter|Section|Part|Appendix)\s+[0-9IVX]+"
    r"|(?:目\s*录|前\s*言|序\s*言|导\s*言|引\s*言|后\s*记|参考文献|致\s*谢)$"
    r")",
    re.IGNORECASE,
)

_PROSE_CONT_END_CHARS = set("，、；：,;:（(《“‘")


def is_pure_rule_noise_text(text: str) -> bool:
    """Return True if ``text`` is purely OCR garbage from a horizontal rule line."""
    s = (text or "").strip()
    if not s:
        return False
    if any(ch.isalnum() or "\u4e00" <= ch <= "\u9fff" for ch in s):
        return False
    return bool(_PURE_RULE_NOISE_RE.fullmatch(s))


def clean_hf_ocr_text(text: str) -> str:
    """Clean OCR rule-line underscores/bars and fake CJK spaces from header/footer text."""
    s = clean_cjk_fake_spaces(normalize_cjk_quotes((text or "").strip()))
    if not s:
        return ""
    s = _EDGE_RULE_NOISE_LEAD_RE.sub("", s)
    s = _EDGE_RULE_NOISE_TRAIL_RE.sub("", s)
    return s.strip()


def _is_standalone_pnum(text: str) -> bool:
    s = clean_hf_ocr_text(text)
    if not s or len(s) > 28:
        return False
    if not _STANDALONE_PNUM_RE.fullmatch(s):
        return False
    # Guard single Latin letter 'I' or 'V' unless surrounded by dashes/dots or digits
    stripped = re.sub(r"[-—–─·•\[\]\(\)（）【】〔〕\s]", "", s)
    if not stripped:
        return False
    if stripped.isalpha() and not _ROMAN_TOKEN_RE.fullmatch(stripped) and "page" not in s.lower():
        return False
    return True


def _parse_composite_hf_pnum(text: str) -> tuple[str, str, str] | None:
    """If ``text`` is a composite header/footer with page number, return ``(side, num_str, title_str)``."""
    s = clean_hf_ocr_text(text)
    if not s or len(s) > 56 or _TOC_DOT_LEADER_RE.search(s):
        return None
    if _HEADING_NUMBER_PREFIX_RE.match(s):
        return None

    m_trail = _COMP_TRAIL_PNUM_RE.match(s)
    if m_trail:
        rest = m_trail.group("rest").strip()
        num_tok = m_trail.group("num").strip()
        raw_digits = re.sub(r"\D+", "", num_tok)
        if raw_digits:
            val = int(raw_digits)
            is_explicit = ("page" in num_tok.lower()) or ("页" in num_tok)
            if is_explicit or (1 <= val <= 1500 and not (1900 <= val <= 2099)):
                # Avoid matching prose ending in a year or quantity
                if any(ch.isalpha() or "\u4e00" <= ch <= "\u9fff" for ch in rest):
                    return ("right", num_tok, rest)

    m_lead = _COMP_LEAD_PNUM_RE.match(s)
    if m_lead:
        num_tok = m_lead.group("num").strip()
        rest = m_lead.group("rest").strip()
        val = int(num_tok)
        if 1 <= val <= 1500 and not (1900 <= val <= 2099):
            if any(ch.isalpha() or "\u4e00" <= ch <= "\u9fff" for ch in rest):
                return ("left", num_tok, rest)

    return None


def _is_footnote_line(text: str) -> bool:
    return bool(_FOOTNOTE_HEAD_RE.match((text or "").strip()))


def _char_jaccard(a: str, b: str) -> float:
    sa = {
        c
        for c in re.sub(r"[\s\d\-—–─·•|｜/／]+", "", a).lower()
        if c.isalnum() or "\u4e00" <= c <= "\u9fff"
    }
    sb = {
        c
        for c in re.sub(r"[\s\d\-—–─·•|｜/／]+", "", b).lower()
        if c.isalnum() or "\u4e00" <= c <= "\u9fff"
    }
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


# ---------------------------------------------------------------------------
# Visual Horizontal Rule Detection (Distinguishes Header/Footer vs Footnote Rules)
# ---------------------------------------------------------------------------


def detect_auto_page_rules(
    gray_arr: np.ndarray | None,
    page_geom: PageGeometry,
    body_left_pt: float,
    body_right_pt: float,
) -> tuple[float | None, float | None, float | None]:
    """Detect ``(top_header_rule_y_pt, bottom_footer_rule_y_pt, footnote_sep_rule_y_pt)``.

    - Full-width header rules span ``>= 46%`` of printable body width in the top ``3.5%..19.5%`` band
      with clean whitespace immediately below (avoiding table top borders and dark photo banners).
    - Full-width footer rules span ``>= 54%`` of printable body width in the bottom ``80.5%..96.5%`` band.
    - Short left-aligned footnote separator rules span ``14%..46%`` of printable body width on the left
      half of the page while leaving the right half empty.
    """
    if gray_arr is None or gray_arr.ndim < 2 or gray_arr.size == 0:
        return None, None, None

    img_h, img_w = gray_arr.shape[:2]
    if img_h < 120 or img_w < 100 or page_geom.width_pt <= 0 or page_geom.height_pt <= 0:
        return None, None, None

    sx_px = float(img_w) / float(page_geom.width_pt)
    sy_pt = float(page_geom.height_pt) / float(img_h)

    px0 = max(0, min(img_w - 20, int(round(body_left_pt * sx_px))))
    px1 = max(px0 + 20, min(img_w, int(round(body_right_pt * sx_px))))
    span_w = max(20, px1 - px0)
    max_thick = max(7, int(round(img_h * 0.007)))

    def _find_thin_rule(y_start: int, y_end: int, min_cov: float, check_below: bool) -> float | None:
        if y_end <= y_start + 3:
            return None
        strip = gray_arr[y_start:y_end, px0:px1]
        dark = strip < 172
        row_cov = np.mean(dark, axis=1)
        hit_idxs = np.where(row_cov >= min_cov)[0]
        if hit_idxs.size == 0:
            return None

        # Group contiguous hit rows into thin rule clusters
        clusters: list[tuple[int, int]] = []
        c_s = int(hit_idxs[0])
        c_e = c_s
        for idx in hit_idxs[1:]:
            ii = int(idx)
            if ii <= c_e + 2:
                c_e = ii
            else:
                clusters.append((c_s, c_e))
                c_s = c_e = ii
        clusters.append((c_s, c_e))

        best_y_px: float | None = None
        for cs, ce in clusters:
            thick = ce - cs + 1
            if thick > max_thick:
                continue
            abs_cs = y_start + cs
            abs_ce = y_start + ce
            # Require rule horizontal extent across page width too
            band_mask = np.any(dark[cs : ce + 1, :], axis=0)
            xs = np.where(band_mask)[0]
            if xs.size == 0:
                continue
            extent_ratio = float(xs[-1] - xs[0] + 1) / float(span_w)
            if extent_ratio < max(min_cov, 0.48):
                continue

            # Verify whitespace gap on the body-facing side (excludes grid tables & filled banners)
            pad = max(4, int(round(img_h * 0.004)))
            win = max(10, int(round(img_h * 0.014)))
            if check_below:
                wb0 = min(img_h, abs_ce + pad)
                wb1 = min(img_h, wb0 + win)
                if wb1 > wb0 + 3:
                    below_dark = float(np.mean(gray_arr[wb0:wb1, px0:px1] < 170))
                    if below_dark > 0.075:
                        continue
            else:
                wa1 = max(0, abs_cs - pad)
                wa0 = max(0, wa1 - win)
                if wa1 > wa0 + 3:
                    above_dark = float(np.mean(gray_arr[wa0:wa1, px0:px1] < 170))
                    if above_dark > 0.075:
                        continue

            cand_y = (abs_cs + abs_ce) * 0.5
            # For top header rule, prefer the lowest valid rule in top band; for footer, highest
            if best_y_px is None:
                best_y_px = cand_y
            elif check_below and cand_y > best_y_px:
                best_y_px = cand_y
            elif not check_below and cand_y < best_y_px:
                best_y_px = cand_y

        return round(best_y_px * sy_pt, 2) if best_y_px is not None else None

    top_y = _find_thin_rule(
        int(round(img_h * 0.032)),
        int(round(img_h * 0.195)),
        min_cov=0.45,
        check_below=True,
    )
    bot_y = _find_thin_rule(
        int(round(img_h * 0.805)),
        int(round(img_h * 0.965)),
        min_cov=0.54,
        check_below=False,
    )

    # Short left-aligned footnote separator rule search (y in 62%..91% of page height)
    fn_y: float | None = None
    fn_s = int(round(img_h * 0.62))
    fn_e = int(round(img_h * 0.91))
    if fn_e > fn_s + 4:
        mid_x = px0 + span_w // 2
        left_half = gray_arr[fn_s:fn_e, px0:mid_x] < 172
        right_half = gray_arr[fn_s:fn_e, mid_x:px1] < 172
        l_cov = np.mean(left_half, axis=1)
        r_cov = np.mean(right_half, axis=1)
        fn_hits = np.where((l_cov >= 0.28) & (l_cov <= 0.92) & (r_cov <= 0.05))[0]
        if fn_hits.size > 0:
            # Verify thinness (1..max_thick px)
            cs = int(fn_hits[0])
            ce = cs
            for idx in fn_hits[1:]:
                ii = int(idx)
                if ii <= ce + 2:
                    ce = ii
                else:
                    if (ce - cs + 1) <= max_thick:
                        fn_y = round((fn_s + (cs + ce) * 0.5) * sy_pt, 2)
                        break
                    cs = ce = ii
            if fn_y is None and (ce - cs + 1) <= max_thick:
                fn_y = round((fn_s + (cs + ce) * 0.5) * sy_pt, 2)

    return top_y, bot_y, fn_y


# ---------------------------------------------------------------------------
# Band Record Construction from OCR Rows or ParagraphBlocks
# ---------------------------------------------------------------------------


def build_band_record_from_ocr_row(
    row: dict[str, Any],
    page_geom: PageGeometry,
    body_left_pt: float,
    body_right_pt: float,
    *,
    page_index: int,
    source_page_index: int,
    has_rule: bool = False,
    img_w_px: int = 0,
) -> ExtractedBandRecord:
    """Convert an OCR clustered row (with segment/word X-bboxes) into an ``ExtractedBandRecord``."""
    band_left = min(body_left_pt, float(row["bbox"][0]))
    band_right = max(body_right_pt, float(row["bbox"][2]))
    band_w = max(80.0, band_right - band_left)
    band_bbox: BBox = (band_left, float(row["bbox"][1]), band_right, float(row["bbox"][3]))
    sx = (page_geom.width_pt / float(img_w_px)) if img_w_px > 0 else 0.0

    frags: list[tuple[float, float, str, float]] = []
    sizes: list[float] = []

    for seg in row.get("segments") or ():
        stxt = clean_hf_ocr_text(str(seg.get("text") or ""))
        if not stxt or is_pure_rule_noise_text(stxt):
            continue
        s_fs = float(seg.get("font_size") or row.get("font_size") or 9.0)
        px_words: list[OCRWord] = list(seg.get("px_words") or [])
        if sx > 0.0 and len(px_words) >= 2:
            sorted_w = sorted(px_words, key=lambda w: float(w.bbox[0]))
            clusters: list[list[OCRWord]] = [[sorted_w[0]]]
            for w in sorted_w[1:]:
                gap_pt = (float(w.bbox[0]) - float(clusters[-1][-1].bbox[2])) * sx
                if gap_pt > band_w * 0.12:
                    clusters.append([w])
                else:
                    clusters[-1].append(w)
            if len(clusters) >= 2:
                for cl in clusters:
                    cx0 = min(float(w.bbox[0]) for w in cl) * sx
                    cx1 = max(float(w.bbox[2]) for w in cl) * sx
                    c_txt = clean_hf_ocr_text(
                        _join_band_fragments(
                            [
                                (
                                    float(w.bbox[0]) * sx,
                                    float(w.bbox[2]) * sx,
                                    str(w.text or ""),
                                    s_fs,
                                )
                                for w in cl
                            ]
                        )
                    )
                    if c_txt and not is_pure_rule_noise_text(c_txt):
                        frags.append((cx0, cx1, c_txt, s_fs))
                        sizes.append(s_fs)
                continue

        sb = seg["bbox"]
        frags.append((float(sb[0]), float(sb[2]), stxt, s_fs))
        sizes.append(s_fs)

    if not frags:
        fallback_txt = clean_hf_ocr_text(str(row.get("text") or ""))
        if not fallback_txt or is_pure_rule_noise_text(fallback_txt):
            return ExtractedBandRecord(
                page_index=page_index,
                source_page_index=source_page_index,
                has_rule=has_rule,
            )
        rb = row["bbox"]
        frags = [(float(rb[0]), float(rb[2]), fallback_txt, float(row.get("font_size") or 9.0))]
        sizes = [float(row.get("font_size") or 9.0)]

    med_fs = round(float(statistics.median(sizes)), 1) if sizes else 9.0
    full_txt, left_txt, right_txt, align = _split_band_row_left_right(frags, band_bbox)
    full_txt = clean_hf_ocr_text(full_txt)
    left_txt = clean_hf_ocr_text(left_txt)
    right_txt = clean_hf_ocr_text(right_txt)
    if left_txt and right_txt:
        full_txt = f"{left_txt}\t{right_txt}"

    # Fallback split when detector merged a wide-spanning composite header into 1 segment
    row_span = max(f[1] for f in frags) - min(f[0] for f in frags)
    if not left_txt and not right_txt and row_span >= band_w * 0.48:
        comp = _parse_composite_hf_pnum(full_txt)
        if comp is not None:
            side, pnum_tok, title_tok = comp
            if side == "left":
                left_txt, right_txt = pnum_tok, title_tok
            else:
                left_txt, right_txt = title_tok, pnum_tok
            full_txt = f"{left_txt}\t{right_txt}"
            align = "left"

    return ExtractedBandRecord(
        page_index=page_index,
        source_page_index=source_page_index,
        text=full_txt,
        left=left_txt,
        right=right_txt,
        has_rule=has_rule,
        font_size_pt=med_fs,
        alignment=align,
    )


def build_band_record_from_block(
    blk: ParagraphBlock,
    page_geom: PageGeometry,
    *,
    page_index: int,
    source_page_index: int,
    has_rule: bool = False,
) -> ExtractedBandRecord:
    """Build an ``ExtractedBandRecord`` from an already-constructed ``ParagraphBlock``."""
    raw = clean_hf_ocr_text(blk.text)
    if "\t" in raw:
        lp, rp = raw.split("\t", 1)
        left_txt, right_txt = clean_hf_ocr_text(lp), clean_hf_ocr_text(rp)
        return ExtractedBandRecord(
            page_index=page_index,
            source_page_index=source_page_index,
            text=f"{left_txt}\t{right_txt}",
            left=left_txt,
            right=right_txt,
            has_rule=has_rule,
            font_size_pt=float(blk.font_size_pt or 9.0),
            alignment="left",
        )

    band_left = max(18.0, float(page_geom.margin_left_pt or 45.0))
    band_right = max(band_left + 100.0, float(page_geom.width_pt) - max(18.0, float(page_geom.margin_right_pt or 45.0)))
    band_w = band_right - band_left
    bx0, _, bx1, _ = blk.bbox
    blk_w = bx1 - bx0

    if blk_w >= band_w * 0.48:
        comp = _parse_composite_hf_pnum(raw)
        if comp is not None:
            side, pnum_tok, title_tok = comp
            left_txt, right_txt = (pnum_tok, title_tok) if side == "left" else (title_tok, pnum_tok)
            return ExtractedBandRecord(
                page_index=page_index,
                source_page_index=source_page_index,
                text=f"{left_txt}\t{right_txt}",
                left=left_txt,
                right=right_txt,
                has_rule=has_rule,
                font_size_pt=float(blk.font_size_pt or 9.0),
                alignment="left",
            )

    cx = (bx0 + bx1) * 0.5
    page_cx = page_geom.width_pt * 0.5
    if abs(cx - page_cx) <= band_w * 0.14:
        align = "center"
    elif cx < page_cx:
        align = "left"
    else:
        align = "right"

    return ExtractedBandRecord(
        page_index=page_index,
        source_page_index=source_page_index,
        text=raw,
        has_rule=has_rule,
        font_size_pt=float(blk.font_size_pt or 9.0),
        alignment=align,
    )
