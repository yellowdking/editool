"""Two-stage automatic header/footer extraction and cross-page refinement for OCR pages."""

from __future__ import annotations

from dataclasses import dataclass, replace
import statistics
from typing import Any, Sequence

import numpy as np

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode
from inkflow_pdf.engine.ir import (
    BBox,
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessMeta,
)
from inkflow_pdf.engine.preprocess.bands import (
    ExtractedBandRecord,
    synthesize_header_footer_spec,
)

from .base import OCRLine, OCRPageResult, OCRWord
from .smart_hf_rules import (
    _CHAPTER_HEADING_RE,
    _PROSE_CONT_END_CHARS,
    _char_jaccard,
    _is_footnote_line,
    _is_standalone_pnum,
    _parse_composite_hf_pnum,
    build_band_record_from_block,
    build_band_record_from_ocr_row,
    clean_hf_ocr_text,
    detect_auto_page_rules,
    is_pure_rule_noise_text,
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
