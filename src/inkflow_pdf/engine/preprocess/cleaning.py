"""CropBox purging, geometry normalization, header/footer stripping, and dense vector meltdown."""

from __future__ import annotations

from collections import Counter, defaultdict

import math

import re

import threading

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

from .watermarks import (
    _DIGITS_RE,
    _STANDALONE_PAGE_NUM_RE,
    _check_cancel,
    logger,
)

# ---------------------------------------------------------------------------
# Page Geometry Normalization (CropBox purge + Rotation baking + Oversized scale)
# ---------------------------------------------------------------------------


def _purge_outside_cropbox(single_doc: pymupdf.Document) -> None:
    """Physically delete text/images strictly outside CropBox before show_pdf_page baking.

    This ensures pdfplumber / pdf2docx never leak OUTSIDE_CROP_TRAP text hidden
    outside the visible CropBox clipping rectangle.
    """
    page = single_doc.load_page(0)
    mb = pymupdf.Rect(page.mediabox)
    cb = pymupdf.Rect(page.cropbox)
    orig_rot = int(page.rotation) % 360

    # Temporarily unrotate and expand CropBox to full MediaBox so outer strips are redactable
    page.set_rotation(0)
    page.set_cropbox(mb)

    # Convert unrotated PDF bottom-left rects? Wait: PyMuPDF mediabox/cropbox are ALREADY
    # in PyMuPDF top-left coordinates when rotation == 0!
    full_r = page.rect  # matches MediaBox in top-left coords
    # Compute CropBox in top-left page.rect coords:
    # PyMuPDF page.cropbox is in top-left unrotated coordinates matching page.mediabox!
    cb_rect = pymupdf.Rect(cb) & full_r
    if cb_rect.is_empty:
        page.set_cropbox(cb)
        page.set_rotation(orig_rot)
        return

    eps = 0.5
    strips = [
        # Top outer strip
        pymupdf.Rect(full_r.x0, full_r.y0, full_r.x1, cb_rect.y0 - eps),
        # Bottom outer strip
        pymupdf.Rect(full_r.x0, cb_rect.y1 + eps, full_r.x1, full_r.y1),
        # Left outer strip
        pymupdf.Rect(full_r.x0, full_r.y0, cb_rect.x0 - eps, full_r.y1),
        # Right outer strip
        pymupdf.Rect(cb_rect.x1 + eps, full_r.y0, full_r.x1, full_r.y1),
    ]
    added = False
    for strip in strips:
        if strip.width > 1.0 and strip.height > 1.0:
            page.add_redact_annot(strip, fill=None)
            added = True
    if added:
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_REMOVE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )

    # Restore exact CropBox and rotation before show_pdf_page baking
    page.set_cropbox(cb)
    page.set_rotation(orig_rot)


def _normalize_geometries(
    subset_doc: pymupdf.Document,
    sel_pages: list[int],
    meta: PreprocessMeta,
    cancel_event: threading.Event | None,
) -> pymupdf.Document:
    """Normalize rotation, CropBox clipping, and oversized dimensions into a clean document.

    Fast-paths unchanged documents (zero page copies, preserving shared font/image xrefs)
    and batches contiguous unchanged page runs into single insert_pdf() calls to prevent
    shared font/image stream duplication on large PDFs.
    """
    num_pages = len(subset_doc)
    geometries: list[PageGeometry] = []
    needs_baking: list[bool] = []

    for out_idx in range(num_pages):
        _check_cancel(cancel_event)
        src_page = subset_doc.load_page(out_idx)
        source_page_idx = sel_pages[out_idx] if out_idx < len(sel_pages) else out_idx

        orig_rot = int(src_page.rotation) % 360
        mb = src_page.mediabox
        cb = src_page.cropbox
        vis_rect = src_page.rect

        was_cropped = (
            abs(float(cb.x0) - float(mb.x0)) > 1.0
            or abs(float(cb.y0) - float(mb.y0)) > 1.0
            or abs(float(cb.x1) - float(mb.x1)) > 1.0
            or abs(float(cb.y1) - float(mb.y1)) > 1.0
        )
        was_rotated = orig_rot != 0
        vw = max(1.0, float(vis_rect.width))
        vh = max(1.0, float(vis_rect.height))

        scale_factor = 1.0
        if vw > OVERSIZED_THRESHOLD_PT or vh > OVERSIZED_THRESHOLD_PT:
            scale_factor = min(OVERSIZED_TARGET_PT / vw, OVERSIZED_TARGET_PT / vh)
            meta.oversized_pages.append(out_idx)
            meta.warnings.append(
                f"第 {out_idx + 1} 页尺寸超限 ({vw:.0f}×{vh:.0f}pt)，"
                f"已按比例 {scale_factor:.3f} 等比缩放至 ≤1500pt。"
            )

        out_w = round(vw * scale_factor, 2)
        out_h = round(vh * scale_factor, 2)

        geometries.append(
            PageGeometry(
                page_index=out_idx,
                source_page_index=source_page_idx,
                width_pt=out_w,
                height_pt=out_h,
                orig_width_pt=round(vw, 2),
                orig_height_pt=round(vh, 2),
                orig_rotation=orig_rot,
                cropbox=(float(cb.x0), float(cb.y0), float(cb.x1), float(cb.y1)),
                mediabox=(float(mb.x0), float(mb.y0), float(mb.x1), float(mb.y1)),
                was_cropped=was_cropped,
                was_rotated=was_rotated,
                scale_factor=round(scale_factor, 4),
            )
        )
        needs_baking.append(was_cropped or was_rotated or scale_factor < 1.0)

    meta.page_geometries = geometries

    # Zero-copy fast path: if no page needs geometry baking, reuse subset_doc directly
    # so all shared font/image/CMap xrefs remain deduplicated.
    if not any(needs_baking):
        return subset_doc

    norm_doc = pymupdf.open()
    idx = 0
    while idx < num_pages:
        _check_cancel(cancel_event)
        if not needs_baking[idx]:
            run_start = idx
            while idx + 1 < num_pages and not needs_baking[idx + 1]:
                idx += 1
            norm_doc.insert_pdf(
                subset_doc,
                from_page=run_start,
                to_page=idx,
                links=True,
                annots=True,
            )
            idx += 1
            continue

        geom = geometries[idx]
        scratch = pymupdf.open()
        try:
            scratch.insert_pdf(subset_doc, from_page=idx, to_page=idx)
            if geom.was_cropped:
                _purge_outside_cropbox(scratch)
            new_page = norm_doc.new_page(width=geom.width_pt, height=geom.height_pt)
            # show_pdf_page honors source page's visual rotation and cropbox,
            # baking it cleanly into upright (rotation=0) coordinates of size (out_w, out_h).
            new_page.show_pdf_page(
                pymupdf.Rect(0.0, 0.0, geom.width_pt, geom.height_pt),
                scratch,
                0,
                rotate=0,
            )
        finally:
            scratch.close()
        idx += 1

    return norm_doc


# ---------------------------------------------------------------------------
# Header & Footer Detection and Surgical Stripping
# ---------------------------------------------------------------------------


def _normalize_hf_pattern(text: str) -> str:
    """Normalize digits to {N} to group repeating headers/footers and incrementing page numbers."""
    collapsed = re.sub(r"\s+", " ", text.strip())
    return _DIGITS_RE.sub("{N}", collapsed)


def _extract_first_int(text: str) -> int | None:
    m = _DIGITS_RE.search(text)
    return int(m.group(0)) if m else None


def _alignment_from_bbox(bbox: BBox, page_w: float) -> str:
    cx = (bbox[0] + bbox[2]) * 0.5
    if abs(cx - page_w * 0.5) <= page_w * 0.12:
        return "center"
    if cx < page_w * 0.4:
        return "left"
    return "right"


def _detect_and_strip_headers_footers(
    doc: pymupdf.Document,
    meta: PreprocessMeta,
    hf_mode: HeaderFooterMode,
    cancel_event: threading.Event | None,
) -> bool:
    """Detect repeating/incrementing header & footer lines across >=2 pages and strip safely."""
    num_pages = len(doc)
    if hf_mode == HeaderFooterMode.KEEP_BODY or num_pages < 2:
        return False

    # Collect candidate top-10% and bottom-10% lines per page
    # entry: (page_idx, text, norm_pattern, bbox, page_w, page_h)
    top_candidates: list[tuple[int, str, str, BBox, float, float]] = []
    bot_candidates: list[tuple[int, str, str, BBox, float, float]] = []
    page_all_lines: dict[int, list[BBox]] = {}

    for pno in range(num_pages):
        _check_cancel(cancel_event)
        page = doc.load_page(pno)
        pw = max(float(page.rect.width), 1.0)
        ph = max(float(page.rect.height), 1.0)
        all_line_bboxes: list[BBox] = []

        try:
            tdict = page.get_text("dict", flags=FAST_TEXT_DICT_FLAGS)
        except Exception:
            tdict = {"blocks": []}

        for block in tdict.get("blocks") or []:
            if block.get("type") != 0:
                continue
            for line in block.get("lines") or []:
                ltext = "".join(str(s.get("text") or "") for s in (line.get("spans") or [])).strip()
                if not ltext or len(ltext) > 120:
                    continue
                lb = line.get("bbox")
                if not lb or len(lb) != 4:
                    continue
                bbox: BBox = (float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3]))
                all_line_bboxes.append(bbox)

                # Top 10% band (allow slight tolerance to 11% for line descenders)
                if bbox[1] <= ph * 0.10 and bbox[3] <= ph * 0.13:
                    top_candidates.append((pno, ltext, _normalize_hf_pattern(ltext), bbox, pw, ph))
                # Bottom 10% band
                elif bbox[1] >= ph * 0.87 and bbox[3] >= ph * 0.89:
                    bot_candidates.append((pno, ltext, _normalize_hf_pattern(ltext), bbox, pw, ph))

        page_all_lines[pno] = all_line_bboxes

    min_pages_required = 2 if num_pages <= 4 else max(2, int(math.ceil(num_pages * 0.4)))

    def _select_band_matches(
        candidates: list[tuple[int, str, str, BBox, float, float]],
    ) -> tuple[list[tuple[int, str, str, BBox, float, float]], str, bool, str, str, str]:
        """Return (matched_entries, static_text, has_page_num, prefix, suffix, alignment)."""
        by_pat: dict[str, list[tuple[int, str, str, BBox, float, float]]] = defaultdict(list)
        for item in candidates:
            by_pat[item[2]].append(item)

        matched: list[tuple[int, str, str, BBox, float, float]] = []
        static_texts: list[str] = []
        has_page_num = False
        pn_prefix = ""
        pn_suffix = ""
        best_align = "center"

        for pat, items in by_pat.items():
            distinct_pages = {it[0] for it in items}
            if len(distinct_pages) < min_pages_required:
                continue

            # Verify consistent vertical position (Y spread <= 18pt)
            ys = [it[3][1] for it in items]
            if max(ys) - min(ys) > 18.0:
                continue

            # Check if this pattern carries an incrementing page number
            if "{N}" in pat:
                nums_by_page = sorted(
                    ((it[0], _extract_first_int(it[1])) for it in items if _extract_first_int(it[1]) is not None),
                    key=lambda x: x[0],
                )
                nums = [x[1] for x in nums_by_page if x[1] is not None]
                is_incrementing = (
                    len(nums) >= 2
                    and len(set(nums)) >= 2
                    and all(nums[k] <= nums[k + 1] for k in range(len(nums) - 1))
                )
                is_static_same = len({it[1].strip() for it in items}) == 1

                if not is_incrementing and not is_static_same:
                    continue

                matched.extend(items)
                if is_incrementing:
                    has_page_num = True
                    # Extract prefix/suffix around first {N}
                    sample_pat = pat
                    idx_n = sample_pat.find("{N}")
                    if idx_n >= 0:
                        pn_prefix = sample_pat[:idx_n]
                        after = sample_pat[idx_n + 3 :]
                        # Strip "/ {N}" total-page suffix cleanly if present
                        pn_suffix = after.replace("{N}", str(num_pages))
                    best_align = _alignment_from_bbox(items[0][3], items[0][4])
                elif is_static_same:
                    static_texts.append(items[0][1].strip())
                    best_align = _alignment_from_bbox(items[0][3], items[0][4])
            else:
                # Exact repeating non-numeric header/footer text across pages
                matched.extend(items)
                static_texts.append(items[0][1].strip())
                best_align = _alignment_from_bbox(items[0][3], items[0][4])

        # Also catch standalone numeric page numbers in bottom/top band even if one page was skipped
        if not has_page_num:
            pn_items = [it for it in candidates if _STANDALONE_PAGE_NUM_RE.match(it[1])]
            distinct_pn_pages = {it[0] for it in pn_items}
            if len(distinct_pn_pages) >= min_pages_required:
                nums = [
                    _extract_first_int(it[1])
                    for it in sorted(pn_items, key=lambda x: x[0])
                ]
                nums_clean = [n for n in nums if n is not None]
                if len(set(nums_clean)) >= 2:
                    existing_keys = {(m[0], m[3]) for m in matched}
                    for it in pn_items:
                        if (it[0], it[3]) not in existing_keys:
                            matched.append(it)
                    has_page_num = True
                    sample_pat = pn_items[0][2]
                    idx_n = sample_pat.find("{N}")
                    if idx_n >= 0:
                        pn_prefix = sample_pat[:idx_n]
                        pn_suffix = sample_pat[idx_n + 3 :].replace("{N}", str(num_pages))
                    best_align = _alignment_from_bbox(pn_items[0][3], pn_items[0][4])

        return matched, "  ".join(static_texts).strip(), has_page_num, pn_prefix, pn_suffix, best_align

    top_matched, hdr_text, hdr_has_pn, hdr_pre, hdr_suf, hdr_align = _select_band_matches(top_candidates)
    bot_matched, ftr_text, ftr_has_pn, ftr_pre, ftr_suf, ftr_align = _select_band_matches(bot_candidates)

    spec = HeaderFooterSpec()
    strip_bboxes_by_page: dict[int, list[BBox]] = defaultdict(list)

    if top_matched:
        spec.has_header = True
        spec.header_text = hdr_text
        spec.header_alignment = hdr_align
        spec.header_y_limit_pt = round(max(m[3][3] for m in top_matched), 2)
        if hdr_has_pn:
            spec.has_page_number = True
            spec.page_number_in_header = True
            spec.page_number_prefix = hdr_pre
            spec.page_number_suffix = hdr_suf
        for m in top_matched:
            spec.header_bboxes_by_page.setdefault(m[0], []).append(m[3])
            strip_bboxes_by_page[m[0]].append(m[3])

    if bot_matched:
        spec.has_footer = True
        spec.footer_text = ftr_text
        spec.footer_alignment = ftr_align
        spec.footer_y_limit_pt = round(min(m[3][1] for m in bot_matched), 2)
        if ftr_has_pn:
            spec.has_page_number = True
            spec.page_number_in_footer = True
            if not spec.page_number_in_header:
                spec.page_number_prefix = ftr_pre
                spec.page_number_suffix = ftr_suf
        for m in bot_matched:
            spec.footer_bboxes_by_page.setdefault(m[0], []).append(m[3])
            strip_bboxes_by_page[m[0]].append(m[3])

    meta.header_footer = spec

    # Surgically redact ONLY matched header/footer bboxes without harming body text or graphics
    applied_any = False
    for pno, bboxes in strip_bboxes_by_page.items():
        _check_cancel(cancel_event)
        page = doc.load_page(pno)
        matched_set = set(bboxes)
        other_rects = [
            pymupdf.Rect(lb) for lb in page_all_lines.get(pno, []) if lb not in matched_set
        ]

        added = False
        for bb in bboxes:
            r = pymupdf.Rect(bb)
            # Safety guard: never redact a rect that overlaps non-header/footer body text
            if any(not (r & o).is_empty for o in other_rects):
                continue
            page.add_redact_annot(r, fill=None)
            added = True

        if added:
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                text=pymupdf.PDF_REDACT_TEXT_REMOVE,
            )
            applied_any = True

    return applied_any


# ---------------------------------------------------------------------------
# Dense Vector Region Meltdown (> 3000 drawings -> 200 DPI PNG)
# ---------------------------------------------------------------------------


def _meltdown_dense_vectors(
    doc: pymupdf.Document,
    meta: PreprocessMeta,
    page_analyses: list[PageAnalysis],
    dpi_raster: int,
    cancel_event: threading.Event | None,
) -> None:
    """Detect dense vector non-text regions (>3000 paths) and rasterize them safely."""
    dpi = max(120, min(300, int(dpi_raster or 200)))

    for pno in range(len(doc)):
        _check_cancel(cancel_event)
        pa = page_analyses[pno] if pno < len(page_analyses) else None
        # Do not rasterize VECTOR_TEXT pages here — they are handled by OCR pipeline
        if pa is not None and pa.page_type == PageType.VECTOR_TEXT:
            continue

        page = doc.load_page(pno)
        try:
            drawings = page.get_drawings()
        except Exception:
            continue
        if not drawings:
            continue

        total_items = sum(len(d.get("items") or ()) for d in drawings)
        eff_count = max(len(drawings), total_items)
        if eff_count <= DENSE_VECTOR_THRESHOLD:
            continue

        page_rect = page.rect
        page_area = max(float(page_rect.width * page_rect.height), 1.0)

        # Collect drawing rects excluding full-page background frames (>90% page area)
        vec_rects: list[pymupdf.Rect] = []
        for d in drawings:
            r = d.get("rect")
            if r is None:
                continue
            dr = pymupdf.Rect(r) & page_rect
            if dr.is_empty:
                continue
            if (dr.width * dr.height) / page_area > 0.90:
                continue
            vec_rects.append(dr)

        if not vec_rects:
            vec_bbox = pymupdf.Rect(page_rect)
        else:
            vx0 = min(r.x0 for r in vec_rects)
            vy0 = min(r.y0 for r in vec_rects)
            vx1 = max(r.x1 for r in vec_rects)
            vy1 = max(r.y1 for r in vec_rects)
            # Slight padding of 2pt clamped to page rect
            vec_bbox = pymupdf.Rect(
                max(page_rect.x0, vx0 - 2.0),
                max(page_rect.y0, vy0 - 2.0),
                min(page_rect.x1, vx1 + 2.0),
                min(page_rect.y1, vy1 + 2.0),
            )

        if vec_bbox.width < 4.0 or vec_bbox.height < 4.0:
            continue

        # Render ONLY vector art (or clipped area without losing text: we preserve text via TEXT_NONE!)
        # If text overlaps vec_bbox, render clean vector layer on a temporary copy with text stripped
        # so the inserted PNG doesn't double-paint text behind real selectable text!
        try:
            has_overlapping_text = False
            for b in (page.get_text("dict", clip=vec_bbox, flags=FAST_TEXT_DICT_FLAGS).get("blocks") or []):
                if b.get("type") == 0 and b.get("lines"):
                    has_overlapping_text = True
                    break

            if has_overlapping_text:
                tmp_doc = pymupdf.open()
                try:
                    tmp_doc.insert_pdf(doc, from_page=pno, to_page=pno)
                    tp = tmp_doc.load_page(0)
                    tp.add_redact_annot(vec_bbox, fill=None)
                    tp.apply_redactions(
                        images=pymupdf.PDF_REDACT_IMAGE_NONE,
                        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                        text=pymupdf.PDF_REDACT_TEXT_REMOVE,
                    )
                    pix = tp.get_pixmap(dpi=dpi, clip=vec_bbox, alpha=False)
                finally:
                    tmp_doc.close()
            else:
                pix = page.get_pixmap(dpi=dpi, clip=vec_bbox, alpha=False)

            png_bytes = pix.tobytes("png")
            width_px, height_px = int(pix.width), int(pix.height)
        except Exception as exc:
            meta.warnings.append(f"第 {pno + 1} 页密集矢量区光栅化失败: {exc}")
            continue

        # Remove dense vector paths inside vec_bbox WITHOUT touching any text or existing images
        try:
            page.add_redact_annot(vec_bbox, fill=None)
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                text=pymupdf.PDF_REDACT_TEXT_NONE,
            )
            page.insert_image(vec_bbox, stream=png_bytes, overlay=False)
        except Exception as exc:
            meta.warnings.append(f"第 {pno + 1} 页密集矢量区替换警告: {exc}")

        region = RasterizedRegion(
            page_index=pno,
            bbox=(
                round(float(vec_bbox.x0), 2),
                round(float(vec_bbox.y0), 2),
                round(float(vec_bbox.x1), 2),
                round(float(vec_bbox.y1), 2),
            ),
            png_bytes=png_bytes,
            width_px=width_px,
            height_px=height_px,
            dpi=dpi,
            drawing_count=eff_count,
        )
        meta.rasterized_regions.setdefault(pno, []).append(region)
        meta.dense_vector_pages.append(pno)
        meta.warnings.append(
            f"第 {pno + 1} 页检测到密集矢量区（{eff_count} 条路径），已熔断光栅化为 {dpi} DPI PNG。"
        )


# ---------------------------------------------------------------------------
# Metadata Sidecar Extraction (TOC, Links, AcroForm Widgets, Annotations)
# ---------------------------------------------------------------------------


def _extract_sidecar_metadata(
    src_doc: pymupdf.Document,
    sel_pages: list[int],
    options: ConvertOptions,
    meta: PreprocessMeta,
    cancel_event: threading.Event | None,
) -> None:
    """Extract TOC (levels 1-3), hyperlinks, AcroForm values, and annotations into meta."""
    src_to_out = {src_idx: out_idx for out_idx, src_idx in enumerate(sel_pages)}

    # Source PDF metadata
    try:
        doc_meta = src_doc.metadata or {}
        meta.source_title = str(doc_meta.get("title") or "").strip()
        meta.source_author = str(doc_meta.get("author") or "").strip()
    except Exception:
        pass

    # 1. TOC outline (levels 1-3)
    if options.keep_toc:
        try:
            raw_toc = src_doc.get_toc(simple=True) or []
            for entry in raw_toc:
                if not entry or len(entry) < 3:
                    continue
                lvl = int(entry[0])
                title = str(entry[1] or "").strip()
                src_pno_1based = int(entry[2])
                if not title or lvl < 1 or lvl > 3:
                    continue
                src_pno = max(0, src_pno_1based - 1)
                if src_pno in src_to_out:
                    meta.toc.append(
                        TocSpec(
                            level=lvl,
                            title=title,
                            page_index=src_to_out[src_pno],
                            source_page_index=src_pno,
                        )
                    )
        except Exception as exc:
            logger.debug("TOC extraction warning: %s", exc)

    # 2. Per-page Links, AcroForm widgets, and Annotations (scaled to match final geometry)
    for out_idx, src_idx in enumerate(sel_pages):
        _check_cancel(cancel_event)
        page = src_doc.load_page(src_idx)
        vis_rect = page.rect
        vw = max(1.0, float(vis_rect.width))
        vh = max(1.0, float(vis_rect.height))
        scale = (
            min(OVERSIZED_TARGET_PT / vw, OVERSIZED_TARGET_PT / vh)
            if (vw > OVERSIZED_THRESHOLD_PT or vh > OVERSIZED_THRESHOLD_PT)
            else 1.0
        )

        def _scale_rect(r: pymupdf.Rect) -> BBox:
            return (
                round(float(r.x0) * scale, 2),
                round(float(r.y0) * scale, 2),
                round(float(r.x1) * scale, 2),
                round(float(r.y1) * scale, 2),
            )

        # Hyperlinks
        if options.keep_hyperlinks:
            try:
                for link in page.get_links() or ():
                    uri = str(link.get("uri") or "").strip()
                    from_rect = link.get("from")
                    if not from_rect:
                        continue
                    lr = pymupdf.Rect(from_rect) & vis_rect
                    if lr.is_empty:
                        continue
                    anchor = page.get_textbox(lr).strip()
                    anchor = re.sub(r"\s+", " ", anchor)
                    if uri:
                        meta.links.append(
                            LinkSpec(
                                page_index=out_idx,
                                bbox=_scale_rect(lr),
                                uri=uri,
                                anchor_text=anchor,
                                link_type="uri",
                            )
                        )
                    elif link.get("page") is not None:
                        tgt_src = int(link["page"])
                        if tgt_src in src_to_out:
                            meta.links.append(
                                LinkSpec(
                                    page_index=out_idx,
                                    bbox=_scale_rect(lr),
                                    uri="",
                                    anchor_text=anchor,
                                    link_type="internal",
                                    target_page=src_to_out[tgt_src],
                                )
                            )
            except Exception as exc:
                logger.debug("Link extraction warning on p%d: %s", src_idx, exc)

        # AcroForm widgets
        if options.keep_form_values:
            try:
                for widget in page.widgets() or ():
                    fname = str(getattr(widget, "field_name", "") or "").strip()
                    fval = getattr(widget, "field_value", None)
                    fval_str = "" if fval is None else str(fval).strip()
                    if not fname and not fval_str:
                        continue
                    ftype_str = str(getattr(widget, "field_type_string", "") or "text").lower()
                    if "check" in ftype_str or "radio" in ftype_str:
                        ftype = "checkbox"
                    elif "combo" in ftype_str or "list" in ftype_str:
                        ftype = "choice"
                    elif "text" in ftype_str:
                        ftype = "text"
                    else:
                        ftype = "other"
                    wr = pymupdf.Rect(widget.rect) & vis_rect if getattr(widget, "rect", None) else pymupdf.Rect()
                    meta.form_fields.append(
                        FormFieldSpec(
                            page_index=out_idx,
                            name=fname,
                            value=fval_str,
                            field_type=ftype,
                            bbox=_scale_rect(wr),
                        )
                    )
            except Exception as exc:
                logger.debug("Form field extraction warning on p%d: %s", src_idx, exc)

        # Review annotations (exclude Link, Widget, Watermark)
        if options.keep_annotations:
            try:
                for annot in page.annots() or ():
                    subtype = annot.type[1] if annot.type and len(annot.type) > 1 else ""
                    if subtype in ("Link", "Widget", "Watermark"):
                        continue
                    info = annot.info or {}
                    content = str(info.get("content") or "").strip()
                    author = str(info.get("title") or "").strip()
                    if not content:
                        continue
                    ar = pymupdf.Rect(annot.rect) & vis_rect if getattr(annot, "rect", None) else pymupdf.Rect()
                    meta.annotations.append(
                        AnnotationSpec(
                            page_index=out_idx,
                            author=author,
                            content=content,
                            annot_type=subtype or "Text",
                            bbox=_scale_rect(ar),
                        )
                    )
            except Exception as exc:
                logger.debug("Annotation extraction warning on p%d: %s", src_idx, exc)
