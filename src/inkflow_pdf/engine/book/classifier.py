"""Two-pass book page role classifier (cover, copyright, TOC, chapter divider, body)."""

from __future__ import annotations

import re

from inkflow_pdf.engine.ir import (
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessMeta,
    TextSpan,
)

from .patterns import (
    BookPageRole,
    _ARABIC_NUM_RE,
    _AUTHOR_TRANSLATOR_CUE_RE,
    _BACK_COVER_TOC_RE,
    _BACK_MATTER_HEADING_RE,
    _BODY_START_HEADING_RE,
    _CHAPTER_HEADING_RE,
    _CHAPTER_PREFIX_ONLY_RE,
    _COMPOSITE_LEADING_NUM_RE,
    _COMPOSITE_TRAILING_NUM_RE,
    _COPYRIGHT_KEYWORD_GROUPS,
    _COPYRIGHT_TOC_RE,
    _COVER_TOC_RE,
    _FOOTNOTE_START_RE,
    _FRONT_MATTER_HEADING_RE,
    _NOTES_REFS_HEADING_RE,
    _PUBLISHER_CUE_RE,
    _ROMAN_NUM_RE,
    _SPINE_JACKET_TOC_RE,
    _STANDALONE_PAGE_NUM_RE,
    _TITLE_PAGE_TOC_RE,
    _TOC_ENTRY_LINE_RE,
    _TOC_HEADING_RE,
)
from .pre_ocr import (
    _normalize_compact,
)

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
