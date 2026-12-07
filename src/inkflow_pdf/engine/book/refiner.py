"""OCR running header/footer stripper, footnote tagger, and cross-page sentence merger."""

from __future__ import annotations

from collections import Counter

import statistics

from typing import Any, Sequence

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode

from inkflow_pdf.engine.ir import (
    PageGeometry,
    PageIR,
    ParagraphBlock,
    PreprocessMeta,
    TextSpan,
)

from .patterns import (
    BookPageRole,
    _CLOSING_WRAPPER_PUNCT,
    _FOOTNOTE_START_RE,
    _LIST_OR_CLAUSE_START_RE,
    _SENTENCE_END_PUNCT,
)
from .pre_ocr import (
    _normalize_compact,
)
from .classifier import (
    _char_jaccard,
    _classify_pages_pass_b,
    _is_cjk_char,
    _normalize_chapter_divider_page,
    _page_paragraphs,
    _parse_page_num_token,
)

# ---------------------------------------------------------------------------
# Pass B Step 2: OCR Cross-Page Running Header & Footer Stripping
# ---------------------------------------------------------------------------


def _strip_ocr_headers_footers(
    pages: list[PageIR],
    meta: PreprocessMeta,
    options: ConvertOptions,
) -> int:
    """Detect and strip OCR running headers/footers and page numbers across 1..N pages.

    Returns the number of removed header/footer blocks. When ``options.hf_mode`` is
    ``HeaderFooterMode.NATIVE``, synthesizes rich ``meta.header_footer`` metadata.
    """
    from inkflow_pdf.engine.ocr.smart_hf import refine_multi_page_ocr_hf

    eff_meta = meta if meta is not None else PreprocessMeta()
    return refine_multi_page_ocr_hf(pages, eff_meta, options)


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
