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


# ---------------------------------------------------------------------------
# Stage 1: Per-Page Row-Level Smart H/F Extraction (Before Paragraph Merging)
# ---------------------------------------------------------------------------


@dataclass
class SmartHFCandidate:
    """Deferred margin header/footer candidate for cross-page Stage-2 verification."""

    band: str  # "header" | "footer"
    text: str
    bbox: BBox
    y_ratio: float
    h_pt: float
    med_body_h_pt: float
    v_gap_pt: float
    med_line_gap_pt: float
    record: ExtractedBandRecord


def extract_smart_hf_from_rows(
    rows: list[dict[str, Any]],
    page_geom: PageGeometry,
    *,
    gray_arr: np.ndarray | None = None,
    img_w_px: int = 0,
    page_index: int = 0,
    source_page_index: int | None = None,
) -> tuple[
    list[dict[str, Any]],
    ExtractedBandRecord | None,
    ExtractedBandRecord | None,
    SmartHFCandidate | None,
    SmartHFCandidate | None,
]:
    """Separate definitive headers/footers from ``rows`` and tag ambiguous candidates for Stage 2.

    Guarantees at least 1 body row always remains so single-line pages are never emptied.
    """
    eff_src_idx = page_index if source_page_index is None else int(source_page_index)
    if len(rows) < 2:
        return rows, None, None, None, None

    page_w = max(1.0, float(page_geom.width_pt))
    page_h = max(1.0, float(page_geom.height_pt))

    # Strip pure rule-line OCR artifacts at extreme top/bottom margins first
    working = list(rows)
    saw_top_noise_rule = False
    saw_bot_noise_rule = False
    while len(working) >= 2 and working[0]["bbox"][1] <= page_h * 0.185 and is_pure_rule_noise_text(working[0]["text"]):
        saw_top_noise_rule = True
        working.pop(0)
    while len(working) >= 2 and working[-1]["bbox"][3] >= page_h * 0.815 and is_pure_rule_noise_text(working[-1]["text"]):
        saw_bot_noise_rule = True
        working.pop()

    if len(working) < 2:
        return working, None, None, None, None

    # Estimate body column bounds & median height/spacing from core body rows
    core_rows = [
        r for r in working[1:-1] if page_h * 0.16 <= r["yc"] <= page_h * 0.84
    ]
    if len(core_rows) < 2:
        core_rows = working[1:] if len(working) >= 3 else working

    med_body_h = float(statistics.median(r["h"] for r in core_rows))
    x0s = sorted(float(r["bbox"][0]) for r in working)
    x1s = sorted(float(r["bbox"][2]) for r in working)
    body_left = x0s[max(0, int(len(x0s) * 0.12))]
    body_right = x1s[min(len(x1s) - 1, int(len(x1s) * 0.88))]
    if body_right - body_left < page_w * 0.32:
        body_left = max(18.0, float(page_geom.margin_left_pt or page_w * 0.09))
        body_right = min(page_w - 18.0, page_w - float(page_geom.margin_right_pt or page_w * 0.09))
    body_w = max(80.0, body_right - body_left)

    tight_gaps: list[float] = []
    wide_body_gaps: list[float] = []
    for i in range(len(core_rows) - 1):
        g = float(core_rows[i + 1]["bbox"][1]) - float(core_rows[i]["bbox"][3])
        if 0.5 <= g <= med_body_h * 1.45:
            tight_gaps.append(g)
        elif med_body_h * 1.45 < g <= med_body_h * 4.2:
            wide_body_gaps.append(g)
    if tight_gaps:
        med_line_gap = float(statistics.median(tight_gaps))
    elif wide_body_gaps:
        med_line_gap = float(statistics.median(wide_body_gaps))
    else:
        med_line_gap = med_body_h * 0.55

    top_rule_y, bot_rule_y, fn_rule_y = detect_auto_page_rules(
        gray_arr, page_geom, body_left, body_right
    )

    hdr_rec: ExtractedBandRecord | None = None
    ftr_rec: ExtractedBandRecord | None = None
    hdr_cand: SmartHFCandidate | None = None
    ftr_cand: SmartHFCandidate | None = None

    # ---- 1. Top Header Evaluation ----
    if len(working) >= 2:
        r0 = working[0]
        r1 = working[1]
        r0_x0, r0_y0, r0_x1, r0_y1 = (float(v) for v in r0["bbox"])
        r0_h = float(r0["h"])
        r0_txt = clean_hf_ocr_text(str(r0["text"] or ""))
        v_gap_top = float(r1["bbox"][1]) - r0_y1

        in_top_zone = (r0_y0 <= page_h * 0.175 and r0_y1 <= page_h * 0.205) or (
            top_rule_y is not None and r0_y1 <= top_rule_y + 4.5
        )
        if in_top_zone and r0_txt and len(r0_txt) <= 64:
            above_top_rule = saw_top_noise_rule or (
                top_rule_y is not None
                and r0_y1 <= top_rule_y + 4.5
                and float(r1["bbox"][1]) >= top_rule_y - 2.0
            )
            cand_rec = build_band_record_from_ocr_row(
                r0,
                page_geom,
                body_left,
                body_right,
                page_index=page_index,
                source_page_index=eff_src_idx,
                has_rule=above_top_rule,
                img_w_px=img_w_px,
            )
            has_split_tabs = bool(cand_rec.left and cand_rec.right)
            is_standalone_num = _is_standalone_pnum(r0_txt)
            comp_match = _parse_composite_hf_pnum(r0_txt)

            is_high_hdr = False
            # (a) Sitting directly above a full-width top horizontal header rule
            if above_top_rule and r0_h <= med_body_h * 1.16:
                is_high_hdr = True
            # (b) Standalone top page number
            elif is_standalone_num and v_gap_top >= max(med_body_h * 0.75, 5.0):
                is_high_hdr = True
            # (c) Wide left/right split running header row (e.g. "德法之争        16")
            elif (
                has_split_tabs
                and r0_h <= med_body_h * 1.06
                and v_gap_top >= max(med_body_h * 0.85, 6.0)
                and len(cand_rec.left) <= 38
                and len(cand_rec.right) <= 38
            ):
                is_high_hdr = True
            # (d) Composite running header with page number
            elif comp_match is not None and r0_h <= med_body_h * 1.03 and v_gap_top >= max(med_body_h * 1.0, 7.0):
                side, _, _ = comp_match
                # Trailing page number ("文本与解释  17") is unambiguous;
                # Leading number ("16  德法之争") requires smaller-than-heading font or large gap
                if side == "right" or r0_h <= med_body_h * 0.94 or v_gap_top >= max(med_line_gap * 1.85, med_body_h * 1.38):
                    is_high_hdr = True
            # (e) Single-page distinct small-font margin header above multi-line body
            elif (
                len(working) >= 7
                and r0_y0 <= page_h * 0.145
                and r0_h <= med_body_h * 0.86
                and v_gap_top >= max(med_line_gap * 1.9, med_body_h * 1.4, 11.0)
                and 2 <= len(r0_txt) <= 38
                and (r0_x1 - r0_x0) <= body_w * 0.78
                and r0_txt[-1] not in _PROSE_CONT_END_CHARS
                and not _CHAPTER_HEADING_RE.match(r0_txt)
            ):
                is_high_hdr = True

            if is_high_hdr:
                hdr_rec = cand_rec
                working.pop(0)
            elif (
                r0_y0 <= page_h * 0.168
                and r0_h <= med_body_h * 1.03
                and v_gap_top >= max(med_line_gap * 1.45, med_body_h * 1.12, 8.0)
                and 2 <= len(r0_txt) <= 44
                and (r0_x1 - r0_x0) <= body_w * 0.84
                and r0_txt[-1] not in _PROSE_CONT_END_CHARS
            ):
                hdr_cand = SmartHFCandidate(
                    band="header",
                    text=r0_txt,
                    bbox=(r0_x0, r0_y0, r0_x1, r0_y1),
                    y_ratio=r0_y0 / page_h,
                    h_pt=r0_h,
                    med_body_h_pt=med_body_h,
                    v_gap_pt=v_gap_top,
                    med_line_gap_pt=med_line_gap,
                    record=cand_rec,
                )

    # ---- 2. Bottom Footer Evaluation ----
    if len(working) >= 2:
        rn = working[-1]
        rp = working[-2]
        rn_x0, rn_y0, rn_x1, rn_y1 = (float(v) for v in rn["bbox"])
        rn_h = float(rn["h"])
        rn_txt = clean_hf_ocr_text(str(rn["text"] or ""))
        v_gap_bot = rn_y0 - float(rp["bbox"][3])

        in_bot_zone = (rn_y0 >= page_h * 0.805 or rn_y1 >= page_h * 0.835) or (
            bot_rule_y is not None and rn_y0 >= bot_rule_y - 4.0
        )
        if in_bot_zone and rn_txt and len(rn_txt) <= 68:
            is_standalone_num = _is_standalone_pnum(rn_txt)
            # Footnote protection: never strip footnotes or continuation lines of footnotes!
            under_fn_rule = (
                fn_rule_y is not None
                and rn_y0 >= fn_rule_y - 2.0
                and not is_standalone_num
                and (bot_rule_y is None or bot_rule_y < fn_rule_y)
            )
            prev_is_fn_cluster = (
                _is_footnote_line(str(rp.get("text") or ""))
                and v_gap_bot <= max(med_line_gap * 1.45, med_body_h * 1.1)
                and not is_standalone_num
            )
            is_fn = _is_footnote_line(rn_txt) or under_fn_rule or prev_is_fn_cluster

            if not is_fn:
                below_bot_rule = saw_bot_noise_rule or (
                    bot_rule_y is not None
                    and rn_y0 >= bot_rule_y - 4.0
                    and float(rp["bbox"][3]) <= bot_rule_y + 2.0
                )
                cand_rec_f = build_band_record_from_ocr_row(
                    rn,
                    page_geom,
                    body_left,
                    body_right,
                    page_index=page_index,
                    source_page_index=eff_src_idx,
                    has_rule=below_bot_rule,
                    img_w_px=img_w_px,
                )
                has_split_tabs_f = bool(cand_rec_f.left and cand_rec_f.right)
                comp_match_f = _parse_composite_hf_pnum(rn_txt)

                is_high_ftr = False
                if below_bot_rule and rn_h <= med_body_h * 1.12:
                    is_high_ftr = True
                elif is_standalone_num and v_gap_bot >= max(med_body_h * 0.65, 4.5):
                    is_high_ftr = True
                elif (
                    has_split_tabs_f
                    and rn_h <= med_body_h * 1.05
                    and v_gap_bot >= max(med_body_h * 0.9, 6.0)
                    and len(cand_rec_f.left) <= 40
                    and len(cand_rec_f.right) <= 40
                ):
                    is_high_ftr = True
                elif comp_match_f is not None and rn_h <= med_body_h * 1.03 and v_gap_bot >= max(med_body_h * 0.95, 6.5):
                    is_high_ftr = True

                if is_high_ftr:
                    ftr_rec = cand_rec_f
                    working.pop()
                elif (
                    rn_y0 >= page_h * 0.835
                    and rn_h <= med_body_h * 1.02
                    and v_gap_bot >= max(med_line_gap * 1.5, med_body_h * 1.15, 8.5)
                    and 2 <= len(rn_txt) <= 48
                    and (rn_x1 - rn_x0) <= body_w * 0.84
                ):
                    ftr_cand = SmartHFCandidate(
                        band="footer",
                        text=rn_txt,
                        bbox=(rn_x0, rn_y0, rn_x1, rn_y1),
                        y_ratio=rn_y1 / page_h,
                        h_pt=rn_h,
                        med_body_h_pt=med_body_h,
                        v_gap_pt=v_gap_bot,
                        med_line_gap_pt=med_line_gap,
                        record=cand_rec_f,
                    )

    return working, hdr_rec, ftr_rec, hdr_cand, ftr_cand


# ---------------------------------------------------------------------------
# Stage 2: Cross-Page Confirmation & HeaderFooterSpec Synthesis on PageIR
# ---------------------------------------------------------------------------


def _extract_block_candidate_from_ir(
    page_ir: PageIR,
    *,
    is_header: bool,
    out_pos: int,
) -> SmartHFCandidate | None:
    """Build a ``SmartHFCandidate`` from top/bottom ``ParagraphBlock`` when Stage 1 didn't run."""
    paras = [b for b in page_ir.blocks if isinstance(b, ParagraphBlock) and b.text.strip()]
    if len(paras) < 2:
        return None

    geom = page_ir.geometry
    page_h = max(1.0, float(geom.height_pt))
    page_w = max(1.0, float(geom.width_pt))
    src_idx = int(getattr(geom, "source_page_index", page_ir.page_index))
    med_fs = float(statistics.median(float(p.font_size_pt or 10.5) for p in paras))
    printable_w = max(100.0, page_w - float(geom.margin_left_pt or 45.0) - float(geom.margin_right_pt or 45.0))

    if is_header:
        blk = paras[0]
        if getattr(blk, "is_toc_entry", False) or getattr(blk, "is_toc_subtitle", False):
            return None
        nxt = paras[1]
        bx0, by0, bx1, by1 = blk.bbox
        txt = clean_hf_ocr_text(blk.text)
        if not txt or len(txt) > 56 or "\n" in txt:
            return None
        if by0 > page_h * 0.168 or by1 > page_h * 0.205:
            return None
        if float(blk.font_size_pt or med_fs) > med_fs * 1.06:
            return None
        v_gap = float(nxt.bbox[1]) - by1
        rec = build_band_record_from_block(
            blk, geom, page_index=out_pos, source_page_index=src_idx
        )
        return SmartHFCandidate(
            band="header",
            text=txt,
            bbox=blk.bbox,
            y_ratio=by0 / page_h,
            h_pt=float(blk.font_size_pt or med_fs),
            med_body_h_pt=med_fs,
            v_gap_pt=v_gap,
            med_line_gap_pt=max(4.0, med_fs * 0.5),
            record=rec,
        )

    blk = paras[-1]
    if getattr(blk, "is_footnote", False) or _is_footnote_line(blk.text):
        return None
    if getattr(blk, "is_toc_entry", False) or getattr(blk, "is_toc_subtitle", False):
        return None
    prv = paras[-2]
    bx0, by0, bx1, by1 = blk.bbox
    txt = clean_hf_ocr_text(blk.text)
    if not txt or len(txt) > 60 or "\n" in txt:
        return None
    if by0 < page_h * 0.805 and by1 < page_h * 0.835:
        return None
    if float(blk.font_size_pt or med_fs) > med_fs * 1.06:
        return None
    if (bx1 - bx0) > printable_w * 0.88 and not _parse_composite_hf_pnum(txt):
        return None
    v_gap = by0 - float(prv.bbox[3])
    rec = build_band_record_from_block(
        blk, geom, page_index=out_pos, source_page_index=src_idx
    )
    return SmartHFCandidate(
        band="footer",
        text=txt,
        bbox=blk.bbox,
        y_ratio=by1 / page_h,
        h_pt=float(blk.font_size_pt or med_fs),
        med_body_h_pt=med_fs,
        v_gap_pt=v_gap,
        med_line_gap_pt=max(4.0, med_fs * 0.5),
        record=rec,
    )


def _select_promoted_candidates(
    cands_by_pos: dict[int, SmartHFCandidate],
    confirmed_by_pos: dict[int, ExtractedBandRecord],
    known_titles: Sequence[str],
    total_ocr_pages: int,
) -> set[int]:
    """Return output page positions whose deferred ``SmartHFCandidate`` is confirmed."""
    if not cands_by_pos:
        return set()

    promoted: set[int] = set()
    all_items = list(cands_by_pos.items())

    # 1. Direct standalone or unambiguous composite page-number candidates (works even on 1..N pages)
    for pos, c in all_items:
        if _is_standalone_pnum(c.text) and c.v_gap_pt >= max(c.med_body_h_pt * 0.6, 4.0):
            promoted.add(pos)
            continue
        comp = _parse_composite_hf_pnum(c.text)
        if comp is not None and c.v_gap_pt >= max(c.med_body_h_pt * 0.8, 5.0):
            side, _, _ = comp
            if side == "right" or c.h_pt <= c.med_body_h_pt * 0.96 or total_ocr_pages >= 2:
                promoted.add(pos)

    if total_ocr_pages < 2 and not confirmed_by_pos:
        return promoted

    # Pool of reference texts & y_ratios from already-confirmed Stage-1 headers/footers
    confirmed_texts = [r.text for r in confirmed_by_pos.values() if (r.text or "").strip()]

    # 2. Cross-page text similarity (all pages, odd-with-odd, even-with-even) or TOC title match
    for pos, c in all_items:
        if pos in promoted:
            continue
        if any(_char_jaccard(c.text, ct) >= 0.65 for ct in confirmed_texts):
            promoted.add(pos)
            continue
        if any(
            other_pos != pos and _char_jaccard(c.text, other_c.text) >= 0.65
            for other_pos, other_c in all_items
        ):
            promoted.add(pos)
            continue
        if (
            c.band == "header"
            and known_titles
            and c.h_pt <= c.med_body_h_pt * 1.02
            and c.v_gap_pt >= max(c.med_body_h_pt * 1.1, 8.0)
            and any(_char_jaccard(c.text, kt) >= 0.72 for kt in known_titles)
        ):
            promoted.add(pos)

    # 3. Alternating odd/even book headers/footers: locked vertical margin band across >= 2 pages!
    # Even when page 16 says "德法之争" and page 17 says "文本与解释" (0% text overlap),
    # both sit at the same locked top margin y_ratio (within ±2.4%), have font_size <= body,
    # and have a wide vertical gap separating them from the body block.
    band_eligible: list[tuple[int, float]] = []
    for pos, c in all_items:
        if (
            c.h_pt <= c.med_body_h_pt * 1.02
            and c.v_gap_pt >= max(c.med_line_gap_pt * 1.55, c.med_body_h_pt * 1.2, 9.0)
            and 2 <= len(c.text) <= 42
            and c.text[-1] not in _PROSE_CONT_END_CHARS
            and not _CHAPTER_HEADING_RE.match(c.text)
        ):
            band_eligible.append((pos, c.y_ratio))

    total_band_anchors = len(band_eligible) + len(confirmed_by_pos)
    if total_band_anchors >= 2 and band_eligible:
        if len(band_eligible) >= 2:
            med_yr = float(statistics.median(yr for _, yr in band_eligible))
            matching_pos = [pos for pos, yr in band_eligible if abs(yr - med_yr) <= 0.024]
            if len(matching_pos) >= 2:
                promoted.update(matching_pos)
        elif len(band_eligible) == 1 and len(confirmed_by_pos) >= 1:
            # 1 plain-text page paired with >= 1 already-confirmed header/footer page!
            promoted.add(band_eligible[0][0])

    return promoted


def _strip_matching_edge_block(page_ir: PageIR, cand: SmartHFCandidate, *, is_header: bool) -> bool:
    """Remove the top or bottom ``ParagraphBlock`` matching ``cand`` from ``page_ir.blocks``."""
    para_indices = [
        idx for idx, b in enumerate(page_ir.blocks) if isinstance(b, ParagraphBlock) and b.text.strip()
    ]
    if len(para_indices) < 2:
        return False
    target_idx = para_indices[0] if is_header else para_indices[-1]
    blk = page_ir.blocks[target_idx]
    assert isinstance(blk, ParagraphBlock)
    # Match either by close bbox Y or cleaned text equality
    by0_diff = abs(float(blk.bbox[1]) - float(cand.bbox[1]))
    txt_same = clean_hf_ocr_text(blk.text) == cand.text
    if by0_diff <= 6.0 or txt_same:
        del page_ir.blocks[target_idx]
        return True
    return False


def refine_multi_page_ocr_hf(
    pages: list[PageIR],
    meta: PreprocessMeta,
    options: ConvertOptions,
    *,
    known_titles: Sequence[str] = (),
) -> int:
    """Finalize smart OCR header/footer stripping across ``pages`` and synthesize ``meta.header_footer``.

    Works seamlessly for 1 single OCR page, 2-page odd/even selections, and full scanned books.
    """
    zones_cfg = getattr(options, "zones", None)
    if zones_cfg is not None and getattr(zones_cfg, "enabled", False):
        return 0
    if options.hf_mode == HeaderFooterMode.KEEP_BODY:
        return 0

    _NON_BODY_ROLES = {
        "toc",
        "cover",
        "back_cover",
        "copyright",
        "blank",
        "chapter_divider",
        "spine_jacket",
    }
    ocr_positions = [
        pos
        for pos, p in enumerate(pages)
        if p.source_kind == "ocr"
        and str(getattr(p, "page_role", "body") or "body") not in _NON_BODY_ROLES
        and str(getattr(p, "book_role", "body") or "body") not in _NON_BODY_ROLES
    ]
    if not ocr_positions:
        return 0

    hdr_confirmed: dict[int, ExtractedBandRecord] = {}
    ftr_confirmed: dict[int, ExtractedBandRecord] = {}
    hdr_cands: dict[int, SmartHFCandidate] = {}
    ftr_cands: dict[int, SmartHFCandidate] = {}
    stripped_count = 0

    for pos in ocr_positions:
        p_ir = pages[pos]
        if str(getattr(p_ir, "page_role", "")) == "toc" or str(getattr(p_ir, "book_role", "")) == "toc":
            continue

        st1_hdr = getattr(p_ir, "_auto_hdr_rec", None)
        if isinstance(st1_hdr, ExtractedBandRecord) and (st1_hdr.text or "").strip():
            hdr_confirmed[pos] = replace(st1_hdr, page_index=pos)
            stripped_count += 1
        else:
            c_h = getattr(p_ir, "_auto_hdr_cand", None)
            if isinstance(c_h, SmartHFCandidate):
                hdr_cands[pos] = replace(c_h, record=replace(c_h.record, page_index=pos))
            elif not hasattr(p_ir, "_auto_hf_checked"):
                fb_h = _extract_block_candidate_from_ir(p_ir, is_header=True, out_pos=pos)
                if fb_h is not None:
                    hdr_cands[pos] = fb_h

        st1_ftr = getattr(p_ir, "_auto_ftr_rec", None)
        if isinstance(st1_ftr, ExtractedBandRecord) and (st1_ftr.text or "").strip():
            ftr_confirmed[pos] = replace(st1_ftr, page_index=pos)
            stripped_count += 1
        else:
            c_f = getattr(p_ir, "_auto_ftr_cand", None)
            if isinstance(c_f, SmartHFCandidate):
                ftr_cands[pos] = replace(c_f, record=replace(c_f.record, page_index=pos))
            elif not hasattr(p_ir, "_auto_hf_checked"):
                fb_f = _extract_block_candidate_from_ir(p_ir, is_header=False, out_pos=pos)
                if fb_f is not None:
                    ftr_cands[pos] = fb_f

    # Also gather PDF bookmark titles + in-doc heading blocks as known_titles
    merged_titles: list[str] = [t.strip() for t in known_titles if t and len(t.strip()) >= 2]
    for toc_it in getattr(meta, "toc", None) or ():
        tt = str(getattr(toc_it, "title", "") or "").strip()
        if len(tt) >= 2:
            merged_titles.append(tt)
    for p in pages:
        if str(getattr(p, "page_role", "")) == "chapter_divider":
            for b in p.blocks:
                if isinstance(b, ParagraphBlock) and len(b.text.strip()) >= 2:
                    merged_titles.append(b.text.strip())
    for pos in ocr_positions:
        for b in pages[pos].blocks:
            if isinstance(b, ParagraphBlock) and b.heading_level in (1, 2) and len(b.text.strip()) >= 2:
                merged_titles.append(b.text.strip())

    prom_hdr = _select_promoted_candidates(
        hdr_cands, hdr_confirmed, merged_titles, len(ocr_positions)
    )
    for pos in prom_hdr:
        cand = hdr_cands[pos]
        if _strip_matching_edge_block(pages[pos], cand, is_header=True):
            hdr_confirmed[pos] = replace(cand.record, page_index=pos)
            stripped_count += 1

    prom_ftr = _select_promoted_candidates(
        ftr_cands, ftr_confirmed, merged_titles, len(ocr_positions)
    )
    for pos in prom_ftr:
        cand = ftr_cands[pos]
        if _strip_matching_edge_block(pages[pos], cand, is_header=False):
            ftr_confirmed[pos] = replace(cand.record, page_index=pos)
            stripped_count += 1

    # Annotate PageIR header/footer flags cleanly
    for pos in ocr_positions:
        p_ir = pages[pos]
        if pos in hdr_confirmed:
            p_ir.header_text = hdr_confirmed[pos].text
            p_ir.has_page_header = True
        elif hdr_confirmed:
            # First page / chapter opening page without a running header
            p_ir.has_page_header = False
        if pos in ftr_confirmed:
            p_ir.footer_text = ftr_confirmed[pos].text

    # Synthesize rich Word HeaderFooterSpec when hf_mode == NATIVE
    if options.hf_mode == HeaderFooterMode.NATIVE and (hdr_confirmed or ftr_confirmed):
        hdr_list = [hdr_confirmed[k] for k in sorted(hdr_confirmed)]
        ftr_list = [ftr_confirmed[k] for k in sorted(ftr_confirmed)]
        first_ocr_pos = ocr_positions[0]
        first_has_hdr = (first_ocr_pos in hdr_confirmed) or (len(ocr_positions) < 2)

        synth = synthesize_header_footer_spec(
            hdr_list,
            ftr_list,
            has_header_policy=bool(hdr_list),
            has_footer_policy=bool(ftr_list),
            first_page_has_header=first_has_hdr,
        )
        cur = meta.header_footer
        if not cur.has_header and not cur.has_footer and not cur.has_page_number:
            meta.header_footer = synth
        else:
            # Merge missing band(s) into partially populated mixed-doc HeaderFooterSpec
            if synth.has_header and not cur.has_header:
                cur.has_header = True
                cur.header_text = synth.header_text
                cur.header_left = synth.header_left
                cur.header_right = synth.header_right
                cur.header_alignment = synth.header_alignment
                cur.even_header_alignment = synth.even_header_alignment
                cur.has_header_rule = synth.has_header_rule
                if synth.odd_even_different:
                    cur.odd_even_different = True
                    cur.even_header_text = synth.even_header_text
                    cur.even_header_left = synth.even_header_left
                    cur.even_header_right = synth.even_header_right
                if synth.has_page_number and synth.page_number_in_header and not cur.has_page_number:
                    cur.has_page_number = True
                    cur.page_number_in_header = True
                    cur.page_num_start = synth.page_num_start
            if synth.has_footer and not cur.has_footer:
                cur.has_footer = True
                cur.footer_text = synth.footer_text
                cur.footer_left = synth.footer_left
                cur.footer_right = synth.footer_right
                cur.footer_alignment = synth.footer_alignment
                cur.even_footer_alignment = synth.even_footer_alignment
                cur.has_footer_rule = synth.has_footer_rule
                if synth.odd_even_different:
                    cur.odd_even_different = True
                    cur.even_footer_text = synth.even_footer_text
                    cur.even_footer_left = synth.even_footer_left
                    cur.even_footer_right = synth.even_footer_right
                if synth.has_page_number and synth.page_number_in_footer and not cur.has_page_number:
                    cur.has_page_number = True
                    cur.page_number_in_footer = True
                    cur.page_num_start = synth.page_num_start

    return stripped_count


# ---------------------------------------------------------------------------
# Exact Mode Smart OCR Header/Footer Adapter
# ---------------------------------------------------------------------------


def split_exact_ocr_smart_hf(
    ocr_res: OCRPageResult,
    eff_w_pt: float,
    eff_h_pt: float,
    *,
    img_rgb: Any = None,
    page_index: int = 0,
    source_page_index: int = 0,
    geom: PageGeometry | None = None,
) -> tuple[
    OCRPageResult,
    ExtractedBandRecord | None,
    ExtractedBandRecord | None,
    tuple[SmartHFCandidate, set[int]] | None,
    tuple[SmartHFCandidate, set[int]] | None,
]:
    """Filter definitive header/footer ``OCRLine``s out of ``ocr_res`` for Exact mode."""
    if ocr_res is None or ocr_res.is_empty or len(ocr_res.lines) < 2:
        return ocr_res, None, None, None, None

    from .skew_grid import _ensure_rgb_ndarray, _rgb_to_gray_ndarray
    from .toc_margins import _cluster_lines_by_y_center, _detect_and_rebuild_toc

    img_arr = _ensure_rgb_ndarray(img_rgb)
    gray_arr = _rgb_to_gray_ndarray(img_arr) if img_arr is not None else None
    img_w = max(1, int(ocr_res.image_width or (img_arr.shape[1] if img_arr is not None else round(eff_w_pt))))
    img_h = max(1, int(ocr_res.image_height or (img_arr.shape[0] if img_arr is not None else round(eff_h_pt))))
    sx = eff_w_pt / float(img_w)
    sy = eff_h_pt / float(img_h)

    eff_geom = (
        replace(geom, width_pt=eff_w_pt, height_pt=eff_h_pt)
        if geom is not None
        else PageGeometry(page_index=page_index, source_page_index=source_page_index, width_pt=eff_w_pt, height_pt=eff_h_pt)
    )

    pt_lines: list[dict[str, Any]] = []
    for li, ln in enumerate(ocr_res.lines):
        txt = (ln.text or "").strip()
        if not txt:
            continue
        x0 = max(0.0, float(ln.bbox[0]) * sx)
        y0 = max(0.0, float(ln.bbox[1]) * sy)
        x1 = min(eff_w_pt, float(ln.bbox[2]) * sx)
        y1 = min(eff_h_pt, float(ln.bbox[3]) * sy)
        h_pt = max(4.0, y1 - y0)
        pt_lines.append(
            {
                "text": txt,
                "bbox": (x0, y0, x1, y1),
                "px_bbox": ln.bbox,
                "px_words": list(ln.words) if ln.words else [OCRWord(text=txt, bbox=ln.bbox, confidence=ln.confidence)],
                "h": h_pt,
                "yc": (y0 + y1) * 0.5,
                "font_size": max(6.0, min(72.0, round(h_pt * 0.78, 1))),
                "_src_line_idx": li,
            }
        )

    rows = _cluster_lines_by_y_center(pt_lines)
    if len(rows) < 2:
        return ocr_res, None, None, None, None
    _, is_toc = _detect_and_rebuild_toc(rows, eff_geom)
    if is_toc:
        return ocr_res, None, None, None, None

    kept_rows, hdr_rec, ftr_rec, hdr_cand, ftr_cand = extract_smart_hf_from_rows(
        rows,
        eff_geom,
        gray_arr=gray_arr,
        img_w_px=img_w,
        page_index=page_index,
        source_page_index=source_page_index,
    )

    kept_line_idxs: set[int] = set()
    for r in kept_rows:
        for seg in r.get("segments") or ():
            if "_src_line_idx" in seg:
                kept_line_idxs.add(int(seg["_src_line_idx"]))

    if not kept_line_idxs:
        return ocr_res, None, None, None, None

    def _row_line_idxs(target_bbox: BBox) -> set[int]:
        out: set[int] = set()
        for r in kept_rows:
            if abs(float(r["bbox"][1]) - target_bbox[1]) <= 2.0 and abs(float(r["bbox"][3]) - target_bbox[3]) <= 2.0:
                for seg in r.get("segments") or ():
                    if "_src_line_idx" in seg:
                        out.add(int(seg["_src_line_idx"]))
        return out

    # Map original line indices -> new filtered line indices in filtered OCRPageResult
    new_lines: list[OCRLine] = []
    old_to_new: dict[int, int] = {}
    for old_i, ln in enumerate(ocr_res.lines):
        if old_i in kept_line_idxs:
            old_to_new[old_i] = len(new_lines)
            new_lines.append(ln)

    hdr_cand_info: tuple[SmartHFCandidate, set[int]] | None = None
    if hdr_cand is not None:
        mapped = {old_to_new[i] for i in _row_line_idxs(hdr_cand.bbox) if i in old_to_new}
        if mapped:
            hdr_cand_info = (hdr_cand, mapped)

    ftr_cand_info: tuple[SmartHFCandidate, set[int]] | None = None
    if ftr_cand is not None:
        mapped = {old_to_new[i] for i in _row_line_idxs(ftr_cand.bbox) if i in old_to_new}
        if mapped:
            ftr_cand_info = (ftr_cand, mapped)

    filtered_res = replace(ocr_res, lines=new_lines)
    return filtered_res, hdr_rec, ftr_rec, hdr_cand_info, ftr_cand_info


def finalize_exact_smart_hf(
    entries: Sequence[dict[str, Any]],
    meta: PreprocessMeta,
    options: ConvertOptions,
) -> int:
    """Confirm cross-page candidates in Exact mode, remove promoted ``<w:r>`` boxes, and populate ``meta.header_footer``."""
    if not entries or options.hf_mode == HeaderFooterMode.KEEP_BODY:
        return 0

    hdr_confirmed: dict[int, ExtractedBandRecord] = {}
    ftr_confirmed: dict[int, ExtractedBandRecord] = {}
    hdr_cands: dict[int, SmartHFCandidate] = {}
    ftr_cands: dict[int, SmartHFCandidate] = {}
    stripped = 0

    for pos, ent in enumerate(entries):
        rh = ent.get("hdr_rec")
        if isinstance(rh, ExtractedBandRecord) and (rh.text or "").strip():
            hdr_confirmed[pos] = replace(rh, page_index=pos)
            stripped += 1
        else:
            ch = ent.get("hdr_cand")
            if isinstance(ch, SmartHFCandidate):
                hdr_cands[pos] = replace(ch, record=replace(ch.record, page_index=pos))

        rf = ent.get("ftr_rec")
        if isinstance(rf, ExtractedBandRecord) and (rf.text or "").strip():
            ftr_confirmed[pos] = replace(rf, page_index=pos)
            stripped += 1
        else:
            cf = ent.get("ftr_cand")
            if isinstance(cf, SmartHFCandidate):
                ftr_cands[pos] = replace(cf, record=replace(cf.record, page_index=pos))

    known_titles = [
        str(getattr(t, "title", "") or "").strip()
        for t in (getattr(meta, "toc", None) or ())
        if len(str(getattr(t, "title", "") or "").strip()) >= 2
    ]

    prom_h = _select_promoted_candidates(hdr_cands, hdr_confirmed, known_titles, len(entries))
    for pos in prom_h:
        for r_el in entries[pos].get("hdr_runs") or ():
            parent = r_el.getparent()
            if parent is not None:
                parent.remove(r_el)
        hdr_confirmed[pos] = replace(hdr_cands[pos].record, page_index=pos)
        stripped += 1

    prom_f = _select_promoted_candidates(ftr_cands, ftr_confirmed, known_titles, len(entries))
    for pos in prom_f:
        for r_el in entries[pos].get("ftr_runs") or ():
            parent = r_el.getparent()
            if parent is not None:
                parent.remove(r_el)
        ftr_confirmed[pos] = replace(ftr_cands[pos].record, page_index=pos)
        stripped += 1

    if options.hf_mode == HeaderFooterMode.NATIVE and (hdr_confirmed or ftr_confirmed):
        hdr_list = [hdr_confirmed[k] for k in sorted(hdr_confirmed)]
        ftr_list = [ftr_confirmed[k] for k in sorted(ftr_confirmed)]
        first_has_hdr = (0 in hdr_confirmed) or (len(entries) < 2)
        synth = synthesize_header_footer_spec(
            hdr_list,
            ftr_list,
            has_header_policy=bool(hdr_list),
            has_footer_policy=bool(ftr_list),
            first_page_has_header=first_has_hdr,
        )
        cur = meta.header_footer
        if not cur.has_header and not cur.has_footer and not cur.has_page_number:
            meta.header_footer = synth

    return stripped
