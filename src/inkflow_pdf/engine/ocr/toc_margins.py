"""OCR line y-clustering, TOC page reconstruction, and outer margin page-number stripping."""

from __future__ import annotations

import math

import re

import statistics

from typing import Any

import numpy as np

from ..ir import (
    BBox,
    EnhancedCell,
    PageBlock,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    TableBlock,
    TextSpan,
)

from .base import OCRLine, OCRPageResult, OCRWord

from .image_enhance import is_graphic_logo_word, normalize_cjk_quotes

from .skew_grid import (
    _CHAPTER_GLUED_TITLE_RE,
    _CHAPTER_PREFIX_TOKEN_RE,
    _FUSED_RIGHT_MARGIN_NUM_RE,
    _MARGIN_NUM_RE,
    _ROMAN_VALS,
    _TOC_DOT_LEADER_ONLY_RE,
    _TOC_DOT_LEADER_STRIP_RE,
    _TOC_INLINE_LEFT_RE,
    _TOC_INLINE_RIGHT_RE,
    _TOC_PAGE_NUM_RE,
    _TOC_TITLE_RE,
    _canonical_body_font_size,
)

def _derotate_bbox(
    bbox: tuple[float, float, float, float],
    cx: float,
    cy: float,
    angle_deg: float,
) -> tuple[float, float, float, float]:
    """Rotate bbox corners by -angle_deg around (cx, cy) to normalize tilted coordinates."""
    if abs(angle_deg) < 0.5:
        return bbox
    rad = math.radians(-angle_deg)
    cos_a = math.cos(rad)
    sin_a = math.sin(rad)
    x0, y0, x1, y1 = bbox
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    xs: list[float] = []
    ys: list[float] = []
    for px, py in corners:
        dx = px - cx
        dy = py - cy
        rx = cx + dx * cos_a - dy * sin_a
        ry = cy + dx * sin_a + dy * cos_a
        xs.append(rx)
        ys.append(ry)
    return (min(xs), min(ys), max(xs), max(ys))


def _infer_alignment(
    x0: float,
    x1: float,
    page_w: float,
    content_left: float,
    content_right: float,
) -> str:
    width = max(x1 - x0, 1.0)
    content_w = max(content_right - content_left, page_w * 0.5)
    line_center = (x0 + x1) * 0.5
    page_center = page_w * 0.5
    content_center = (content_left + content_right) * 0.5

    if width < content_w * 0.78:
        if (
            abs(line_center - page_center) <= page_w * 0.06
            or abs(line_center - content_center) <= content_w * 0.06
        ) and (x0 - content_left) > page_w * 0.06:
            return "center"
        if abs(x1 - content_right) <= page_w * 0.04 and x0 > content_center:
            return "right"
    return "left"


def _merge_line_texts(prev_text: str, next_text: str) -> str:
    """Join wrapped lines inside a paragraph without introducing CJK fake spaces."""
    a = prev_text.rstrip()
    b = next_text.lstrip()
    if not a:
        return b
    if not b:
        return a
    last_ch = a[-1]
    first_ch = b[0]
    if last_ch == "-" and first_ch.isascii() and first_ch.isalpha():
        return a[:-1] + b
    cp_a = ord(last_ch)
    cp_b = ord(first_ch)
    a_cjk = (0x3000 <= cp_a <= 0x9FFF) or (0xFF00 <= cp_a <= 0xFFEF) or (0x20000 <= cp_a <= 0x323AF)
    b_cjk = (0x3000 <= cp_b <= 0x9FFF) or (0xFF00 <= cp_b <= 0xFFEF) or (0x20000 <= cp_b <= 0x323AF)
    if a_cjk or b_cjk:
        return a + b
    return a + " " + b


def _parse_page_num_value(tok: str) -> tuple[bool, int] | None:
    """Parse a TOC page number token into ``(is_arabic, numeric_value)`` or None."""
    s = tok.strip()
    if not s or not _TOC_PAGE_NUM_RE.fullmatch(s):
        return None
    if s.isdigit():
        return True, int(s)
    # Roman numeral check
    up = s.upper()
    total = 0
    prev_val = 0
    for ch in reversed(up):
        val = _ROMAN_VALS.get(ch, 0)
        if val == 0:
            return None
        if val < prev_val:
            total -= val
        else:
            total += val
            prev_val = val
    if total <= 0 or total > 500:
        return None
    return False, total


def _is_mostly_monotonic_pages(tokens: list[str]) -> bool:
    """Return True if parsed TOC page numbers are broadly non-decreasing (allowing Roman -> Arabic reset)."""
    parsed = [_parse_page_num_value(t) for t in tokens]
    valid = [p for p in parsed if p is not None]
    if len(valid) < 2:
        return True
    ok_transitions = 0
    total_transitions = 0
    for (prev_ar, prev_v), (curr_ar, curr_v) in zip(valid, valid[1:]):
        total_transitions += 1
        if (not prev_ar and curr_ar) or (prev_ar == curr_ar and curr_v >= prev_v):
            ok_transitions += 1
    return (ok_transitions / float(total_transitions)) >= 0.65


def _join_row_segments(segs: list[dict[str, Any]], *, preserve_chapter_space: bool = True) -> str:
    """Join horizontally ordered segments in a single visual row with chapter-prefix space preservation."""
    if not segs:
        return ""
    out = segs[0]["text"].strip()
    prev = segs[0]
    for seg in segs[1:]:
        cur_txt = seg["text"].strip()
        if not cur_txt:
            continue
        if not out:
            out = cur_txt
            prev = seg
            continue
        min_h = max(min(prev["h"], seg["h"]), 1.0)
        horiz_gap = seg["bbox"][0] - prev["bbox"][2]
        prev_tok = prev["text"].strip()
        if (
            preserve_chapter_space
            and _CHAPTER_PREFIX_TOKEN_RE.match(prev_tok)
            and horiz_gap >= min_h * 0.45
        ):
            out = f"{out} {cur_txt}"
        elif horiz_gap > min_h * 1.5:
            out = f"{out}  {cur_txt}"
        else:
            out = _merge_line_texts(out, cur_txt)
        prev = seg
    return out


def _normalize_toc_title_text(segs: list[dict[str, Any]]) -> str:
    """Join TOC title segments, strip dot leaders, and guarantee a clear single space after chapter prefixes."""
    cleaned_segs: list[dict[str, Any]] = []
    for seg in segs:
        txt = _TOC_DOT_LEADER_STRIP_RE.sub(" ", seg["text"]).strip()
        if not txt or _TOC_DOT_LEADER_ONLY_RE.fullmatch(txt):
            continue
        cleaned_segs.append({**seg, "text": txt})
    if not cleaned_segs:
        return ""

    out = cleaned_segs[0]["text"]
    prev = cleaned_segs[0]
    for seg in cleaned_segs[1:]:
        cur_txt = seg["text"]
        min_h = max(min(prev["h"], seg["h"]), 1.0)
        horiz_gap = seg["bbox"][0] - prev["bbox"][2]
        if _CHAPTER_PREFIX_TOKEN_RE.match(prev["text"]) and horiz_gap >= min_h * 0.40:
            out = f"{out} {cur_txt}"
        elif horiz_gap >= min_h * 0.85:
            out = f"{out} {cur_txt}"
        else:
            out = _merge_line_texts(out, cur_txt)
        prev = seg

    out = re.sub(r"\s{2,}", " ", out).strip()
    m_glued = _CHAPTER_GLUED_TITLE_RE.match(out)
    if m_glued:
        out = f"{m_glued.group(1)} {m_glued.group(2)}"
    return normalize_cjk_quotes(out)


def _cluster_lines_by_y_center(pt_lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cluster visual OCR fragments sharing the same horizontal band by Y-center, preserving X-sorted segments."""
    if not pt_lines:
        return []
    ordered = sorted(pt_lines, key=lambda item: (item["yc"], item["bbox"][0]))
    clusters: list[list[dict[str, Any]]] = []
    cluster_meta: list[list[float]] = []  # [yc_sum, count, min_y0, max_y1, max_h]

    for item in ordered:
        iy0, iy1 = item["bbox"][1], item["bbox"][3]
        ih = item["h"]
        iyc = item["yc"]

        best_idx = -1
        best_dist = float("inf")
        # Scan recent clusters (sorted by yc, so candidates are near the tail)
        for ci in range(len(clusters) - 1, max(-1, len(clusters) - 8), -1):
            c_yc_sum, c_cnt, c_y0, c_y1, c_h = cluster_meta[ci]
            c_yc = c_yc_sum / c_cnt
            overlap_y = max(0.0, min(c_y1, iy1) - max(c_y0, iy0))
            min_h = max(min(c_h, ih), 1.0)
            max_h = max(c_h, ih, 1.0)
            dist = abs(iyc - c_yc)
            if (overlap_y / min_h >= 0.45) or (dist <= max(max_h * 0.35, 3.0) and overlap_y > 0.0):
                if dist < best_dist:
                    best_dist = dist
                    best_idx = ci

        if best_idx >= 0:
            clusters[best_idx].append(item)
            meta = cluster_meta[best_idx]
            meta[0] += iyc
            meta[1] += 1.0
            meta[2] = min(meta[2], iy0)
            meta[3] = max(meta[3], iy1)
            meta[4] = max(meta[4], ih)
        else:
            clusters.append([item])
            cluster_meta.append([iyc, 1.0, iy0, iy1, ih])

    rows: list[dict[str, Any]] = []
    for cl in clusters:
        cl.sort(key=lambda seg: seg["bbox"][0])
        bx0 = min(s["bbox"][0] for s in cl)
        by0 = min(s["bbox"][1] for s in cl)
        bx1 = max(s["bbox"][2] for s in cl)
        by1 = max(s["bbox"][3] for s in cl)
        row_h = max(s["h"] for s in cl)
        rows.append(
            {
                "segments": cl,
                "text": _join_row_segments(cl),
                "bbox": (bx0, by0, bx1, by1),
                "h": row_h,
                "yc": (by0 + by1) * 0.5,
                "font_size": max(6.0, min(72.0, round(row_h * 0.78, 1))),
            }
        )

    rows.sort(key=lambda r: (r["yc"], r["bbox"][0]))
    return rows


def _filter_row_graphic_logos(rows: list[dict[str, Any]], logo_gray: np.ndarray | None) -> list[dict[str, Any]]:
    """Filter isolated single-char graphic logo segments that WinRT split into separate OCRLines on a short row."""
    if logo_gray is None or not rows:
        return rows
    cleaned_rows: list[dict[str, Any]] = []
    for row in rows:
        segs = row["segments"]
        total_chars = sum(len(s["text"].strip()) for s in segs)
        if len(segs) >= 2 and total_chars <= 18:
            # Flatten pixel-coordinate words across all segments in this row
            row_px_words: list[OCRWord] = []
            seg_word_map: list[tuple[dict[str, Any], list[OCRWord]]] = []
            for seg in segs:
                sw = seg.get("px_words") or [OCRWord(text=seg["text"].strip(), bbox=seg["px_bbox"])]
                seg_word_map.append((seg, sw))
                row_px_words.extend(sw)

            kept_segs: list[dict[str, Any]] = []
            for idx_s, (seg, sw) in enumerate(seg_word_map):
                is_edge = idx_s == 0 or idx_s == len(seg_word_map) - 1
                if (
                    is_edge
                    and len(sw) == 1
                    and len(seg["text"].strip()) == 1
                    and is_graphic_logo_word(sw[0], row_px_words, logo_gray)
                ):
                    continue
                kept_segs.append(seg)

            if not kept_segs:
                continue
            if len(kept_segs) != len(segs):
                bx0 = min(s["bbox"][0] for s in kept_segs)
                by0 = min(s["bbox"][1] for s in kept_segs)
                bx1 = max(s["bbox"][2] for s in kept_segs)
                by1 = max(s["bbox"][3] for s in kept_segs)
                row_h = max(s["h"] for s in kept_segs)
                row = {
                    "segments": kept_segs,
                    "text": _join_row_segments(kept_segs),
                    "bbox": (bx0, by0, bx1, by1),
                    "h": row_h,
                    "yc": (by0 + by1) * 0.5,
                    "font_size": max(6.0, min(72.0, round(row_h * 0.78, 1))),
                }
        cleaned_rows.append(row)
    return cleaned_rows


def _parse_toc_row_candidates(
    row: dict[str, Any],
    med_h: float,
    page_w: float,
) -> tuple[tuple[str, list[dict[str, Any]], float] | None, tuple[str, list[dict[str, Any]], float] | None]:
    """Return ``(left_candidate, right_candidate)`` for a row.

    Each candidate is ``(page_num_str, title_segments, page_num_x_anchor)`` or ``None``.
    """
    segs = row["segments"]
    if not segs:
        return None, None

    left_cand: tuple[str, list[dict[str, Any]], float] | None = None
    right_cand: tuple[str, list[dict[str, Any]], float] | None = None
    min_gap = max(med_h * 1.1, page_w * 0.03)

    if len(segs) == 1:
        raw_t = segs[0]["text"].strip()
        m_r = _TOC_INLINE_RIGHT_RE.match(raw_t)
        if m_r:
            title_part = _TOC_DOT_LEADER_STRIP_RE.sub(" ", m_r.group(1)).strip()
            pnum = m_r.group(2).strip()
            if title_part and _parse_page_num_value(pnum) is not None:
                right_cand = (pnum, [{**segs[0], "text": title_part}], segs[0]["bbox"][2])
        m_l = _TOC_INLINE_LEFT_RE.match(raw_t)
        if m_l:
            pnum = m_l.group(1).strip()
            title_part = _TOC_DOT_LEADER_STRIP_RE.sub(" ", m_l.group(2)).strip()
            if title_part and _parse_page_num_value(pnum) is not None:
                left_cand = (pnum, [{**segs[0], "text": title_part}], segs[0]["bbox"][0])
        return left_cand, right_cand

    # Multi-segment right-page-number candidate
    last_seg = segs[-1]
    last_clean = _TOC_DOT_LEADER_STRIP_RE.sub("", last_seg["text"]).strip()
    if _parse_page_num_value(last_clean) is not None:
        title_segs = segs[:-1]
        has_dots = any(_TOC_DOT_LEADER_STRIP_RE.search(s["text"]) for s in segs)
        gap_r = last_seg["bbox"][0] - segs[-2]["bbox"][2]
        if (has_dots or gap_r >= min_gap) and _normalize_toc_title_text(title_segs):
            right_cand = (last_clean, title_segs, last_seg["bbox"][2])

    # Multi-segment left-page-number candidate
    first_seg = segs[0]
    first_clean = first_seg["text"].strip()
    if _parse_page_num_value(first_clean) is not None:
        title_segs = segs[1:]
        gap_l = segs[1]["bbox"][0] - first_seg["bbox"][2]
        if gap_l >= min_gap and _normalize_toc_title_text(title_segs):
            left_cand = (first_clean, title_segs, first_seg["bbox"][2])

    return left_cand, right_cand


def _make_paragraph_block(
    *,
    text: str,
    bbox: BBox,
    font_size_pt: float,
    bold: bool = False,
    alignment: str = "left",
    heading_level: int = 0,
    space_after_pt: float = 4.0,
    first_line_indent_pt: float = 0.0,
    left_indent_pt: float = 0.0,
    tab_stops: list[tuple[float, str, str]] | None = None,
    tab_stop_right_pt: float = 0.0,
    tab_leader: str = "",
    is_toc_entry: bool = False,
    is_toc_subtitle: bool = False,
    is_footnote: bool = False,
) -> ParagraphBlock:
    """Build a ParagraphBlock compatible with both legacy and V1.2 frozen IR fields."""
    span = TextSpan(
        text=text,
        font_size_pt=font_size_pt,
        bold=bold,
        bbox=bbox,
    )
    dc_fields = getattr(ParagraphBlock, "__dataclass_fields__", {})
    kwargs: dict[str, Any] = {
        "text": text,
        "bbox": bbox,
        "spans": [span],
        "font_size_pt": font_size_pt,
        "bold": bold,
        "alignment": alignment,
        "heading_level": heading_level,
        "space_after_pt": space_after_pt,
        "first_line_indent_pt": first_line_indent_pt,
        "left_indent_pt": left_indent_pt,
    }
    optional_vals: dict[str, Any] = {
        "tab_stops": list(tab_stops) if tab_stops else [],
        "tab_stop_right_pt": tab_stop_right_pt,
        "tab_leader": tab_leader,
        "is_toc_entry": is_toc_entry,
        "is_toc_subtitle": is_toc_subtitle,
        "is_footnote": is_footnote,
    }
    extra_attrs: dict[str, Any] = {}
    for k, v in optional_vals.items():
        if k in dc_fields:
            kwargs[k] = v
        else:
            extra_attrs[k] = v

    blk = ParagraphBlock(**kwargs)
    for k, v in extra_attrs.items():
        setattr(blk, k, v)
    return blk


def _detect_and_rebuild_toc(
    rows: list[dict[str, Any]],
    page_geom: PageGeometry,
) -> tuple[list[ParagraphBlock], bool]:
    """Detect a generic TOC page (left or right page numbers) and rebuild tab-stopped TOC blocks."""
    if len(rows) < 3:
        return [], False

    med_h = statistics.median(r["h"] for r in rows)
    page_w = page_geom.width_pt

    toc_title_indices: set[int] = set()
    for idx in range(min(3, len(rows))):
        compact = re.sub(r"[\s:：·•\-—_]+", "", rows[idx]["text"])
        if _TOC_TITLE_RE.fullmatch(compact) or _TOC_TITLE_RE.fullmatch(rows[idx]["text"].strip()):
            toc_title_indices.add(idx)
    has_toc_title = bool(toc_title_indices)

    left_matches: dict[int, tuple[str, list[dict[str, Any]], float]] = {}
    right_matches: dict[int, tuple[str, list[dict[str, Any]], float]] = {}
    for idx, row in enumerate(rows):
        if idx in toc_title_indices:
            continue
        lc, rc = _parse_toc_row_candidates(row, med_h, page_w)
        if lc is not None:
            left_matches[idx] = lc
        if rc is not None:
            right_matches[idx] = rc

    if len(left_matches) >= len(right_matches):
        side = "left"
        active_matches = left_matches
    else:
        side = "right"
        active_matches = right_matches

    hit_count = len(active_matches)
    non_title_count = max(1, len(rows) - len(toc_title_indices))

    is_toc = False
    if has_toc_title and hit_count >= 2:
        is_toc = True
    elif hit_count >= 4 and (hit_count / float(non_title_count)) >= 0.40:
        ordered_indices = sorted(active_matches.keys())
        pnums = [active_matches[i][0] for i in ordered_indices]
        anchors = [active_matches[i][2] for i in ordered_indices]
        anchor_spread = (
            (max(anchors) - min(anchors))
            if len(anchors) <= 4
            else (
                sorted(anchors)[int(len(anchors) * 0.85)]
                - sorted(anchors)[int(len(anchors) * 0.15)]
            )
        )
        # Left-page-num TOC without title requires a well-aligned page-number column
        aligned_ok = side == "right" or anchor_spread <= page_w * 0.08
        if aligned_ok and _is_mostly_monotonic_pages(pnums):
            is_toc = True

    if not is_toc:
        return [], False

    # Compute TOC body font size solely from title segments (excluding smaller page-number tokens)
    title_heights: list[float] = []
    title_x0s: list[float] = []
    for idx, (_, t_segs, _) in active_matches.items():
        if t_segs:
            title_heights.append(max(s["h"] for s in t_segs))
            title_x0s.append(min(s["bbox"][0] for s in t_segs))

    toc_med_h = statistics.median(title_heights) if title_heights else med_h
    toc_raw_fs = max(6.5, min(24.0, round(toc_med_h * 0.78, 1)))
    toc_fs = _canonical_body_font_size(toc_raw_fs)
    base_title_x0 = (
        sorted(title_x0s)[max(0, int(len(title_x0s) * 0.15))]
        if title_x0s
        else page_geom.margin_left_pt
    )
    printable_w_pt = round(
        max(120.0, page_geom.width_pt - page_geom.margin_left_pt - page_geom.margin_right_pt),
        1,
    )

    blocks: list[ParagraphBlock] = []
    seen_entry = False
    prev_entry_y1 = -1.0

    for idx, row in enumerate(rows):
        bx0, by0, bx1, by1 = row["bbox"]

        if idx in toc_title_indices:
            title_txt = normalize_cjk_quotes(row["text"].strip())
            title_fs = max(toc_fs + 2.0, round(row["font_size"] * 2.0) / 2.0)
            blocks.append(
                _make_paragraph_block(
                    text=title_txt,
                    bbox=(bx0, by0, bx1, by1),
                    font_size_pt=title_fs,
                    bold=True,
                    alignment="center",
                    heading_level=1,
                    space_after_pt=8.0,
                )
            )
            continue

        if idx in active_matches:
            pnum, t_segs, _ = active_matches[idx]
            title_txt = _normalize_toc_title_text(t_segs)
            if not title_txt:
                continue
            entry_x0 = min(s["bbox"][0] for s in t_segs)
            entry_indent = (
                round(toc_fs * 2.0, 1)
                if (entry_x0 - base_title_x0) >= max(toc_fs * 1.4, 14.0)
                else 0.0
            )
            blocks.append(
                _make_paragraph_block(
                    text=f"{title_txt}\t{pnum}",
                    bbox=(bx0, by0, bx1, by1),
                    font_size_pt=toc_fs,
                    bold=False,
                    alignment="left",
                    heading_level=0,
                    space_after_pt=3.0,
                    left_indent_pt=entry_indent,
                    tab_stops=[(printable_w_pt, "right", "dot")],
                    tab_stop_right_pt=printable_w_pt,
                    tab_leader="dot",
                    is_toc_entry=True,
                    is_toc_subtitle=False,
                )
            )
            seen_entry = True
            prev_entry_y1 = by1
            continue

        # Non-page-number row on a TOC page: detect subtitle / multi-line explanation line
        sub_txt = _normalize_toc_title_text(row["segments"])
        if not sub_txt:
            continue
        is_subtitle = seen_entry and (
            (bx0 - base_title_x0) >= max(toc_fs * 0.85, 8.0)
            or (prev_entry_y1 >= 0.0 and (by0 - prev_entry_y1) <= max(toc_med_h * 2.6, 28.0))
        )
        if is_subtitle:
            blocks.append(
                _make_paragraph_block(
                    text=sub_txt,
                    bbox=(bx0, by0, bx1, by1),
                    font_size_pt=toc_fs,
                    bold=False,
                    alignment="left",
                    heading_level=0,
                    space_after_pt=3.0,
                    left_indent_pt=round(toc_fs * 2.2, 1),
                    is_toc_entry=False,
                    is_toc_subtitle=True,
                )
            )
            prev_entry_y1 = by1
        else:
            blocks.append(
                _make_paragraph_block(
                    text=sub_txt,
                    bbox=(bx0, by0, bx1, by1),
                    font_size_pt=toc_fs,
                    bold=False,
                    alignment="left",
                    heading_level=0,
                    space_after_pt=4.0,
                )
            )

    return blocks, True


def _strip_outer_margin_numbers(
    rows: list[dict[str, Any]],
    page_geom: PageGeometry,
) -> list[dict[str, Any]]:
    """Strip isolated outer-margin page/edition numbers (边码) from non-TOC pages."""
    if len(rows) < 4:
        return rows

    med_h = statistics.median(r["h"] for r in rows)
    page_w = page_geom.width_pt
    page_h = page_geom.height_pt

    # Compute main text column [body_left, body_right] from non-numeric body segments
    body_x0s: list[float] = []
    body_x1s: list[float] = []
    pure_body_x1s: list[float] = []
    for row in rows:
        non_num_segs = [
            s for s in row["segments"] if not _MARGIN_NUM_RE.fullmatch(s["text"].strip())
        ]
        if not non_num_segs:
            continue
        rx0 = min(s["bbox"][0] for s in non_num_segs)
        rx1 = max(s["bbox"][2] for s in non_num_segs)
        if (rx1 - rx0) >= page_w * 0.30:
            body_x0s.append(rx0)
            body_x1s.append(rx1)
            if not _FUSED_RIGHT_MARGIN_NUM_RE.search(non_num_segs[-1]["text"].strip()):
                pure_body_x1s.append(rx1)

    if len(body_x0s) < 3:
        return rows

    body_x0s.sort()
    body_x1s.sort()
    body_left = body_x0s[max(0, int(len(body_x0s) * 0.15))]
    if len(pure_body_x1s) >= 3:
        pure_body_x1s.sort()
        body_right = pure_body_x1s[min(len(pure_body_x1s) - 1, int(len(pure_body_x1s) * 0.85))]
    else:
        body_right = body_x1s[min(len(body_x1s) - 1, int(len(body_x1s) * 0.75))]
    if body_right - body_left < page_w * 0.30:
        return rows

    cleaned: list[dict[str, Any]] = []
    for row in rows:
        segs = list(row["segments"])
        # Standalone isolated margin number row strictly outside main text column in body vertical band
        if len(segs) == 1:
            txt = segs[0]["text"].strip()
            sx0, sy0, sx1, sy1 = segs[0]["bbox"]
            yc = (sy0 + sy1) * 0.5
            if (
                _MARGIN_NUM_RE.fullmatch(txt)
                and (0.08 * page_h <= yc <= 0.90 * page_h)
                and (sx1 <= body_left - med_h * 0.6 or sx0 >= body_right + med_h * 0.5)
            ):
                continue

        changed = False
        # Strip leading outer-left margin number (must sit strictly left of body_left)
        if len(segs) >= 2 and _MARGIN_NUM_RE.fullmatch(segs[0]["text"].strip()):
            gap_l = segs[1]["bbox"][0] - segs[0]["bbox"][2]
            if segs[0]["bbox"][2] <= body_left - med_h * 0.5 and gap_l >= med_h * 0.80:
                segs = segs[1:]
                changed = True

        # Strip trailing outer-right margin number (must sit strictly outside right edge of main column)
        if len(segs) >= 2 and _MARGIN_NUM_RE.fullmatch(segs[-1]["text"].strip()):
            gap_r = segs[-1]["bbox"][0] - segs[-2]["bbox"][2]
            if segs[-1]["bbox"][0] >= body_right + med_h * 0.5 and gap_r >= med_h * 0.80:
                segs = segs[:-1]
                changed = True

        # Strip fused trailing outer-right margin number when detector merged line + margin digit into one box
        if segs:
            last_seg = segs[-1]
            lsx0, lsy0, lsx1, lsy1 = last_seg["bbox"]
            row_x0 = segs[0]["bbox"][0]
            yc_last = (lsy0 + lsy1) * 0.5
            if (
                0.08 * page_h <= yc_last <= 0.90 * page_h
                and row_x0 <= body_left + med_h * 3.5
                and (body_right - row_x0) >= (body_right - body_left) * 0.60
                and lsx0 <= body_right - med_h * 1.5
                and lsx1 >= body_right + med_h * 0.75
            ):
                last_txt = last_seg["text"].strip()
                m_fused = _FUSED_RIGHT_MARGIN_NUM_RE.search(last_txt)
                if m_fused:
                    trimmed_txt = last_txt[: m_fused.start(1)].rstrip()
                    if trimmed_txt:
                        clamped_x1 = max(lsx0 + 4.0, min(lsx1, body_right))
                        segs[-1] = {
                            **last_seg,
                            "text": trimmed_txt,
                            "bbox": (lsx0, lsy0, clamped_x1, lsy1),
                        }
                        changed = True

        if not segs:
            continue
        if changed:
            bx0 = min(s["bbox"][0] for s in segs)
            by0 = min(s["bbox"][1] for s in segs)
            bx1 = max(s["bbox"][2] for s in segs)
            by1 = max(s["bbox"][3] for s in segs)
            row_h = max(s["h"] for s in segs)
            row = {
                "segments": segs,
                "text": _join_row_segments(segs),
                "bbox": (bx0, by0, bx1, by1),
                "h": row_h,
                "yc": (by0 + by1) * 0.5,
                "font_size": max(6.0, min(72.0, round(row_h * 0.78, 1))),
            }
        cleaned.append(row)

    return cleaned
