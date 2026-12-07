"""Native & OCR header/footer band extraction and Word HeaderFooterSpec synthesis."""

from __future__ import annotations

from collections import Counter, defaultdict

from dataclasses import dataclass, field, replace

import re

import statistics

from typing import Any, Sequence

import numpy as np

import pymupdf

from inkflow_pdf.core.models import (
    ConvertOptions,
    ErrorCode,
    HeaderFooterMode,
    PageAnalysis,
    PageType,
    RecognitionZones,
    ZoneExtractPolicy,
    ZoneRect,
)

from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces

from ..ir import (
    AnnotationSpec,
    BBox,
    FormFieldSpec,
    HeaderFooterSpec,
    LinkSpec,
    PageGeometry,
    PreprocessedDoc,
    PreprocessMeta,
    RasterizedRegion,
    TocSpec,
)

from ..preflight import (
    DENSE_VECTOR_THRESHOLD,
    FAST_TEXT_DICT_FLAGS,
    OVERSIZED_TARGET_PT,
    OVERSIZED_THRESHOLD_PT,
    _MUPDF_FATAL_KEYWORDS,
    analyze_page,
)

from .zones import (
    _ZONE_COMP_LEAD_RE,
    _ZONE_COMP_TRAIL_RE,
    _ZONE_ROMAN_RE,
    _ZONE_STANDALONE_NUM_RE,
)

@dataclass
class ExtractedBandRecord:
    """Extracted single-page header or footer text, alignment, rule, and positioned fragments."""

    page_index: int
    source_page_index: int
    text: str = ""
    left: str = ""
    right: str = ""
    has_rule: bool = False
    font_size_pt: float = 9.0
    alignment: str = "center"
    items: list[dict[str, Any]] = field(default_factory=list)


def _join_band_fragments(frags: Sequence[tuple[float, float, str, float]]) -> str:
    """Join sorted (x0, x1, text, fs) fragments on a header/footer row without CJK fake spaces."""
    if not frags:
        return ""
    parts: list[str] = []
    prev_x1: float | None = None
    prev_ch = ""
    prev_fs = 9.0
    for fx0, fx1, txt, fs in frags:
        s = txt.strip()
        if not s:
            continue
        if parts and prev_x1 is not None:
            gap = fx0 - prev_x1
            curr_ch = s[0]
            prev_cjk = "\u4e00" <= prev_ch <= "\u9fff"
            curr_cjk = "\u4e00" <= curr_ch <= "\u9fff"
            if prev_cjk and curr_cjk:
                if gap > max(prev_fs, fs) * 0.9:
                    parts.append(" ")
            elif prev_cjk or curr_cjk:
                if gap > max(prev_fs, fs) * 0.45:
                    parts.append(" ")
            else:
                if gap > max(prev_fs, fs) * 0.16:
                    parts.append(" ")
        parts.append(s)
        prev_x1 = fx1
        prev_ch = s[-1]
        prev_fs = fs
    return clean_cjk_fake_spaces("".join(parts)).strip()


def _split_band_row_left_right(
    frags: list[tuple[float, float, str, float]],
    band_bbox: BBox,
) -> tuple[str, str, str, str]:
    """Return ``(full_text, left_text, right_text, alignment)`` using ``gap > 0.15 * zone_w``."""
    if not frags:
        return "", "", "", "center"
    frags.sort(key=lambda f: f[0])
    zone_w = max(1.0, float(band_bbox[2]) - float(band_bbox[0]))
    best_gap = 0.0
    best_idx = -1
    for i in range(len(frags) - 1):
        gap = frags[i + 1][0] - frags[i][1]
        if gap > best_gap:
            best_gap = gap
            best_idx = i + 1

    if best_idx > 0 and best_gap > 0.15 * zone_w:
        left_txt = _join_band_fragments(frags[:best_idx])
        right_txt = _join_band_fragments(frags[best_idx:])
        if left_txt and right_txt:
            return f"{left_txt}\t{right_txt}", left_txt, right_txt, "left"

    full_txt = _join_band_fragments(frags)
    tx0 = min(f[0] for f in frags)
    tx1 = max(f[1] for f in frags)
    cx = (tx0 + tx1) * 0.5
    band_cx = (float(band_bbox[0]) + float(band_bbox[2])) * 0.5
    if abs(cx - band_cx) <= zone_w * 0.12:
        align = "center"
    elif cx < band_cx:
        align = "left"
    else:
        align = "right"
    return full_txt, "", "", align


def extract_native_band_record(
    fitz_page: pymupdf.Page,
    band_bbox: BBox | None,
    *,
    page_index: int,
    source_page_index: int,
    is_header: bool,
) -> ExtractedBandRecord:
    """Extract header or footer text, left/right tab split, font size, and rule from native PDF."""
    if band_bbox is None:
        return ExtractedBandRecord(page_index=page_index, source_page_index=source_page_index)

    clip_r = pymupdf.Rect(band_bbox) & fitz_page.rect
    if clip_r.is_empty:
        return ExtractedBandRecord(page_index=page_index, source_page_index=source_page_index)

    raw_frags: list[dict[str, Any]] = []
    sizes: list[float] = []
    try:
        tdict = fitz_page.get_text("dict", clip=fitz_page.rect, flags=FAST_TEXT_DICT_FLAGS)
    except Exception:
        tdict = {}

    for blk in tdict.get("blocks") or ():
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or ():
            for sp in line.get("spans") or ():
                txt = clean_cjk_fake_spaces(str(sp.get("text") or "")).strip()
                if not txt:
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                cx = (float(sb[0]) + float(sb[2])) * 0.5
                cy = (float(sb[1]) + float(sb[3])) * 0.5
                if not (band_bbox[0] <= cx <= band_bbox[2] and band_bbox[1] <= cy <= band_bbox[3]):
                    continue
                fs = round(max(5.0, min(28.0, float(sp.get("size", 9.0) or 9.0))), 1)
                sizes.append(fs)
                raw_frags.append(
                    {
                        "bbox": (float(sb[0]), float(sb[1]), float(sb[2]), float(sb[3])),
                        "text": txt,
                        "size_pt": fs,
                        "font": str(sp.get("font") or ""),
                        "bold": bool(int(sp.get("flags", 0)) & 16),
                        "italic": bool(int(sp.get("flags", 0)) & 2),
                        "color": sp.get("color"),
                    }
                )

    has_rule = False
    zone_w = max(1.0, float(band_bbox[2]) - float(band_bbox[0]))
    if is_header:
        try:
            for d in fitz_page.get_drawings() or ():
                if d.get("color") is None and d.get("fill") is None:
                    continue
                for item in d.get("items") or ():
                    if not item:
                        continue
                    if item[0] == "l" and len(item) >= 3:
                        p1, p2 = item[1], item[2]
                        ly = (float(p1.y) + float(p2.y)) * 0.5
                        lw = abs(float(p2.x) - float(p1.x))
                        if (
                            abs(float(p2.y) - float(p1.y)) <= 2.2
                            and lw >= zone_w * 0.25
                            and (band_bbox[1] + 2.0) <= ly <= (band_bbox[3] + 6.0)
                        ):
                            has_rule = True
                            break
                    elif item[0] == "re" and len(item) >= 2:
                        rr = pymupdf.Rect(item[1])
                        ly = (float(rr.y0) + float(rr.y1)) * 0.5
                        if (
                            rr.height <= 3.0
                            and rr.width >= zone_w * 0.25
                            and (band_bbox[1] + 2.0) <= ly <= (band_bbox[3] + 6.0)
                        ):
                            has_rule = True
                            break
                if has_rule:
                    break
        except Exception:
            pass

    if not raw_frags:
        return ExtractedBandRecord(
            page_index=page_index,
            source_page_index=source_page_index,
            has_rule=has_rule,
        )

    med_fs = round(float(statistics.median(sizes)), 1) if sizes else 9.0
    # Group into visual rows; take primary row(s)
    raw_frags.sort(key=lambda f: ((f["bbox"][1] + f["bbox"][3]) * 0.5, f["bbox"][0]))
    rows: list[list[dict[str, Any]]] = [[raw_frags[0]]]
    for fr in raw_frags[1:]:
        prev_r = rows[-1]
        py0 = min(x["bbox"][1] for x in prev_r)
        py1 = max(x["bbox"][3] for x in prev_r)
        ov = min(py1, fr["bbox"][3]) - max(py0, fr["bbox"][1])
        min_h = max(2.0, min(py1 - py0, fr["bbox"][3] - fr["bbox"][1]))
        if ov >= min_h * 0.40:
            prev_r.append(fr)
        else:
            rows.append([fr])

    if len(rows) == 1:
        row_tuples = [(f["bbox"][0], f["bbox"][2], f["text"], f["size_pt"]) for f in rows[0]]
        full_txt, left_txt, right_txt, align = _split_band_row_left_right(row_tuples, band_bbox)
    else:
        row_texts: list[str] = []
        for r_list in rows:
            rt = [(f["bbox"][0], f["bbox"][2], f["text"], f["size_pt"]) for f in r_list]
            ft, _, _, _ = _split_band_row_left_right(rt, band_bbox)
            if ft:
                row_texts.append(ft)
        full_txt = " ".join(row_texts).strip()
        left_txt, right_txt, align = "", "", "center"

    return ExtractedBandRecord(
        page_index=page_index,
        source_page_index=source_page_index,
        text=full_txt,
        left=left_txt,
        right=right_txt,
        has_rule=has_rule,
        font_size_pt=med_fs,
        alignment=align,
        items=raw_frags,
    )


def detect_image_header_rule(upright_rgb: Any, header_rect: ZoneRect | None) -> bool:
    """Detect horizontal rule near bottom of header strip on scanned page image (pure NumPy)."""
    if upright_rgb is None or header_rect is None:
        return False
    try:
        arr = np.asarray(upright_rgb)
        if arr.ndim < 2 or arr.size == 0:
            return False
        h, w = arr.shape[:2]
        px0, py0, px1, py1 = header_rect.to_px_bbox(w, h)
        # Inspect lower half of header crop (+ a few pixels below) for a dark horizontal line
        y_top = max(py0, py0 + int((py1 - py0) * 0.45))
        y_bot = min(h, py1 + max(4, int(round(h * 0.008))))
        if y_bot <= y_top or px1 <= px0 + 10:
            return False
        strip = arr[y_top:y_bot, px0:px1]
        if strip.ndim == 3:
            gray = 0.299 * strip[:, :, 0] + 0.587 * strip[:, :, 1] + 0.114 * strip[:, :, 2]
        else:
            gray = strip.astype(np.float32)
        dark = gray < 165.0
        row_ratios = np.mean(dark, axis=1)
        return bool(np.any(row_ratios >= 0.30))
    except Exception:
        return False


def extract_ocr_band_record(
    ocr_res: Any,
    band_pt_bbox: BBox | None,
    page_w_pt: float,
    page_h_pt: float,
    *,
    page_index: int,
    source_page_index: int,
    has_rule: bool = False,
) -> ExtractedBandRecord:
    """Extract header or footer record from full-page-coordinate ``OCRPageResult``."""
    if ocr_res is None or band_pt_bbox is None or getattr(ocr_res, "is_empty", True):
        return ExtractedBandRecord(
            page_index=page_index,
            source_page_index=source_page_index,
            has_rule=has_rule,
        )

    img_w = max(1, int(getattr(ocr_res, "image_width", 0) or 1))
    img_h = max(1, int(getattr(ocr_res, "image_height", 0) or 1))
    sx = float(page_w_pt) / float(img_w)
    sy = float(page_h_pt) / float(img_h)
    zone_w = max(1.0, float(band_pt_bbox[2]) - float(band_pt_bbox[0]))

    raw_frags: list[dict[str, Any]] = []
    sizes: list[float] = []

    for line in getattr(ocr_res, "lines", None) or ():
        ltxt = clean_cjk_fake_spaces(str(getattr(line, "text", "") or "")).strip()
        if not ltxt:
            continue
        words = getattr(line, "words", None) or []
        if len(words) >= 2:
            # Split words across wide horizontal gaps (> 0.15 * zone_w) to preserve left/right!
            sorted_w = sorted(words, key=lambda w: float(w.bbox[0]))
            clusters: list[list[Any]] = [[sorted_w[0]]]
            for w in sorted_w[1:]:
                prev_w = clusters[-1][-1]
                gap_pt = (float(w.bbox[0]) - float(prev_w.bbox[2])) * sx
                if gap_pt > zone_w * 0.15:
                    clusters.append([w])
                else:
                    clusters[-1].append(w)
            for cl in clusters:
                cx0 = min(float(w.bbox[0]) for w in cl) * sx
                cy0 = min(float(w.bbox[1]) for w in cl) * sy
                cx1 = max(float(w.bbox[2]) for w in cl) * sx
                cy1 = max(float(w.bbox[3]) for w in cl) * sy
                ctxt = _join_band_fragments(
                    [(float(w.bbox[0]) * sx, float(w.bbox[2]) * sx, str(w.text or ""), max(6.0, (float(w.bbox[3]) - float(w.bbox[1])) * sy * 0.78)) for w in cl]
                )
                if not ctxt:
                    continue
                fs = round(max(6.0, min(28.0, (cy1 - cy0) * 0.78)), 1)
                sizes.append(fs)
                raw_frags.append({"bbox": (cx0, cy0, cx1, cy1), "text": ctxt, "size_pt": fs})
        else:
            lb = line.bbox
            lx0, ly0, lx1, ly1 = float(lb[0]) * sx, float(lb[1]) * sy, float(lb[2]) * sx, float(lb[3]) * sy
            fs = round(max(6.0, min(28.0, (ly1 - ly0) * 0.78)), 1)
            sizes.append(fs)
            raw_frags.append({"bbox": (lx0, ly0, lx1, ly1), "text": ltxt, "size_pt": fs})

    if not raw_frags:
        return ExtractedBandRecord(
            page_index=page_index,
            source_page_index=source_page_index,
            has_rule=has_rule,
        )

    med_fs = round(float(statistics.median(sizes)), 1) if sizes else 9.0
    raw_frags.sort(key=lambda f: ((f["bbox"][1] + f["bbox"][3]) * 0.5, f["bbox"][0]))
    row_tuples = [(f["bbox"][0], f["bbox"][2], f["text"], f["size_pt"]) for f in raw_frags]
    full_txt, left_txt, right_txt, align = _split_band_row_left_right(row_tuples, band_pt_bbox)

    return ExtractedBandRecord(
        page_index=page_index,
        source_page_index=source_page_index,
        text=full_txt,
        left=left_txt,
        right=right_txt,
        has_rule=has_rule,
        font_size_pt=med_fs,
        alignment=align,
        items=raw_frags,
    )


def _roman_to_int(token: str) -> int | None:
    s = token.strip().upper()
    if not s or not _ZONE_ROMAN_RE.match(s):
        return None
    vals = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    tot = 0
    prev = 0
    for ch in reversed(s):
        v = vals.get(ch, 0)
        if v < prev:
            tot -= v
        else:
            tot += v
            prev = v
    return tot if 1 <= tot <= 200 else None


def _parse_band_page_num(text: str) -> tuple[str | None, int | None, str]:
    """Parse Arabic/Roman page number from a band slot and return ``(kind, val, templated_text)``."""
    s = (text or "").strip()
    if not s or len(s) > 80:
        return None, None, s

    m = _ZONE_STANDALONE_NUM_RE.match(s)
    if m:
        tok = m.group("num")
        if tok.isdigit():
            return "arabic", int(tok), f"{m.group('pre')}{{PAGE}}{m.group('suf')}".strip()
        rv = _roman_to_int(tok)
        if rv is not None:
            return "roman", rv, f"{m.group('pre')}{{PAGE}}{m.group('suf')}".strip()

    m_lead = _ZONE_COMP_LEAD_RE.match(s)
    if m_lead:
        tok = m_lead.group("num")
        if tok.isdigit():
            return "arabic", int(tok), f"{{PAGE}}{m_lead.group('sep')}{m_lead.group('rest')}".strip()
        rv = _roman_to_int(tok)
        if rv is not None and len(tok) <= 5:
            return "roman", rv, f"{{PAGE}}{m_lead.group('sep')}{m_lead.group('rest')}".strip()

    m_trail = _ZONE_COMP_TRAIL_RE.match(s)
    if m_trail:
        tok = m_trail.group("num")
        if tok.isdigit():
            return "arabic", int(tok), f"{m_trail.group('rest')}{m_trail.group('sep')}{{PAGE}}".strip()
        rv = _roman_to_int(tok)
        if rv is not None and len(tok) <= 5:
            return "roman", rv, f"{m_trail.group('rest')}{m_trail.group('sep')}{{PAGE}}".strip()

    return None, None, s


def _text_similarity_jaccard(a: str, b: str) -> float:
    sa = {c for c in re.sub(r"\s+", "", a).lower() if c.isalnum() or "\u4e00" <= c <= "\u9fff"}
    sb = {c for c in re.sub(r"\s+", "", b).lower() if c.isalnum() or "\u4e00" <= c <= "\u9fff"}
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _synthesize_single_band(
    records: Sequence[ExtractedBandRecord],
    *,
    default_start_base: int | None = None,
) -> dict[str, Any]:
    """Merge extracted records for one band (header or footer) into odd/even templates & page num."""
    non_empty = [r for r in records if (r.text or "").strip()]
    if not non_empty:
        return {"has_content": False}

    # Check each slot ('left', 'right', 'text') for incrementing page numbers
    has_pn = False
    pn_start: int | None = None
    templated: dict[int, tuple[str, str, str, str]] = {}  # page_index -> (full, left, right, align)

    for rec in non_empty:
        templated[rec.page_index] = (rec.text, rec.left, rec.right, rec.alignment)

    for slot_name in ("right", "left", "text"):
        parsed_seq: list[tuple[int, str, int, str]] = []
        for rec in sorted(non_empty, key=lambda r: r.page_index):
            if slot_name in ("left", "right") and not (rec.left or rec.right):
                continue
            if slot_name == "text" and (rec.left or rec.right):
                continue
            raw_val = getattr(rec, slot_name, "")
            if not raw_val:
                continue
            kind, val, tmpl = _parse_band_page_num(raw_val)
            if kind is not None and val is not None:
                parsed_seq.append((rec.page_index, kind, val, tmpl))

        is_inc_seq = False
        if len(parsed_seq) >= 2:
            vals = [x[2] for x in parsed_seq]
            inc_pairs = sum(1 for i in range(1, len(vals)) if vals[i] > vals[i - 1])
            if len(set(vals)) >= 2 and inc_pairs >= max(1, (len(vals) - 1) // 2):
                is_inc_seq = True
        elif len(non_empty) == 1 and len(parsed_seq) == 1:
            # Single-page PDF with standalone or clear non-year composite page number token
            _, p_kind, p_val, _ = parsed_seq[0]
            raw_slot = getattr(non_empty[0], slot_name, "").strip()
            if _ZONE_STANDALONE_NUM_RE.match(raw_slot):
                is_inc_seq = True
            elif p_kind == "roman" or (1 <= p_val <= 1500 and not (1900 <= p_val <= 2099)):
                is_inc_seq = True

        if is_inc_seq:
            has_pn = True
            p0, _, v0, _ = parsed_seq[0]
            pn_start = max(1, v0 - p0)
            by_p = {p: tmpl for p, _, _, tmpl in parsed_seq}
            for rec in non_empty:
                if rec.page_index not in by_p:
                    continue
                tmpl = by_p[rec.page_index]
                cur_full, cur_l, cur_r, cur_a = templated[rec.page_index]
                if slot_name == "left":
                    cur_l = tmpl
                    cur_full = f"{cur_l}\t{cur_r}" if cur_r else cur_l
                elif slot_name == "right":
                    cur_r = tmpl
                    cur_full = f"{cur_l}\t{cur_r}" if cur_l else cur_r
                else:
                    cur_full = tmpl
                templated[rec.page_index] = (cur_full, cur_l, cur_r, cur_a)
            break

    start_base = (
        pn_start
        if pn_start is not None
        else (default_start_base if default_start_base is not None else 1)
    )
    odd_items: list[tuple[str, str, str, str]] = []
    even_items: list[tuple[str, str, str, str]] = []
    for rec in non_empty:
        tup = templated[rec.page_index]
        word_pnum = start_base + rec.page_index
        if word_pnum % 2 == 1:
            odd_items.append(tup)
        else:
            even_items.append(tup)

    def _most_common_tup(items: list[tuple[str, str, str, str]]) -> tuple[str, str, str, str]:
        if not items:
            return ("", "", "", "center")
        return Counter(items).most_common(1)[0][0]

    odd_best = _most_common_tup(odd_items)
    even_best = _most_common_tup(even_items)

    if not odd_items and even_items:
        odd_best = even_best
    if not even_items and odd_items:
        even_best = odd_best

    odd_even_diff = False
    if odd_items and even_items:
        o_txt = re.sub(r"\s+", " ", odd_best[0]).strip()
        e_txt = re.sub(r"\s+", " ", even_best[0]).strip()
        swapped_tabs = bool(
            (odd_best[1] or odd_best[2])
            and (even_best[1] or even_best[2])
            and (
                _text_similarity_jaccard(odd_best[1], even_best[1]) < 0.78
                or _text_similarity_jaccard(odd_best[2], even_best[2]) < 0.78
            )
        )
        if o_txt != e_txt and (_text_similarity_jaccard(o_txt, e_txt) < 0.78 or swapped_tabs):
            odd_even_diff = True

    has_rule = any(r.has_rule for r in non_empty)
    return {
        "has_content": True,
        "odd": odd_best,
        "even": even_best,
        "odd_even_different": odd_even_diff,
        "has_page_number": has_pn,
        "page_num_start": pn_start,
        "has_rule": has_rule,
    }


def synthesize_header_footer_spec(
    header_records: Sequence[ExtractedBandRecord],
    footer_records: Sequence[ExtractedBandRecord],
    *,
    has_header_policy: bool,
    has_footer_policy: bool,
    first_page_has_header: bool = True,
) -> HeaderFooterSpec:
    """Merge per-page extracted header/footer records into ``HeaderFooterSpec``."""
    spec = HeaderFooterSpec()
    hdr_info = _synthesize_single_band(header_records) if has_header_policy else {"has_content": False}
    ftr_info = _synthesize_single_band(footer_records) if has_footer_policy else {"has_content": False}
    shared_pn_start = hdr_info.get("page_num_start") or ftr_info.get("page_num_start")
    if shared_pn_start is not None:
        if has_header_policy and hdr_info.get("has_content") and hdr_info.get("page_num_start") is None:
            hdr_info = _synthesize_single_band(header_records, default_start_base=int(shared_pn_start))
        if has_footer_policy and ftr_info.get("has_content") and ftr_info.get("page_num_start") is None:
            ftr_info = _synthesize_single_band(footer_records, default_start_base=int(shared_pn_start))

    if hdr_info.get("has_content"):
        o_txt, o_l, o_r, o_align = hdr_info["odd"]
        e_txt, e_l, e_r, e_align = hdr_info["even"]
        spec.has_header = True
        spec.header_text = o_txt
        spec.header_left = o_l
        spec.header_right = o_r
        spec.header_alignment = o_align
        spec.even_header_alignment = e_align
        spec.has_header_rule = bool(hdr_info.get("has_rule", False))
        if hdr_info.get("odd_even_different"):
            spec.odd_even_different = True
            spec.even_header_text = e_txt
            spec.even_header_left = e_l
            spec.even_header_right = e_r
        if hdr_info.get("has_page_number"):
            spec.has_page_number = True
            spec.page_number_in_header = True
            if hdr_info.get("page_num_start") is not None:
                spec.page_num_start = int(hdr_info["page_num_start"])
        if not first_page_has_header:
            spec.different_first_page = True

    if ftr_info.get("has_content"):
        o_txt, o_l, o_r, o_align = ftr_info["odd"]
        e_txt, e_l, e_r, e_align = ftr_info["even"]
        spec.has_footer = True
        spec.footer_text = o_txt
        spec.footer_left = o_l
        spec.footer_right = o_r
        spec.footer_alignment = o_align
        spec.even_footer_alignment = e_align
        spec.has_footer_rule = bool(ftr_info.get("has_rule", False))
        if ftr_info.get("odd_even_different"):
            spec.odd_even_different = True
            spec.even_footer_text = e_txt
            spec.even_footer_left = e_l
            spec.even_footer_right = e_r
        if ftr_info.get("has_page_number"):
            spec.has_page_number = True
            spec.page_number_in_footer = True
            if ftr_info.get("page_num_start") is not None and spec.page_num_start is None:
                spec.page_num_start = int(ftr_info["page_num_start"])

    # If odd_even_different was set by one band, ensure the other band also mirrors into even_*
    if spec.odd_even_different:
        if spec.has_header and not spec.even_header_text:
            spec.even_header_text = spec.header_text
            spec.even_header_left = spec.header_left
            spec.even_header_right = spec.header_right
        if spec.has_footer and not spec.even_footer_text:
            spec.even_footer_text = spec.footer_text
            spec.even_footer_left = spec.footer_left
            spec.even_footer_right = spec.footer_right

    return spec
