"""Custom body/header/footer recognition zone resolver and auto-suggestion engine."""

from __future__ import annotations

import math

from pathlib import Path

import re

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

# ---------------------------------------------------------------------------
# RecognitionZones Resolution, Double-Valley Auto-Suggest & Band Extraction
# ---------------------------------------------------------------------------

_SUGGEST_GRID_H = 400
_SUGGEST_GRID_W = 280
_ZONE_ROMAN_RE = re.compile(r"^[IVXLCDM]{1,6}$|^[ivxlcdm]{1,6}$")
_ZONE_STANDALONE_NUM_RE = re.compile(
    r"^(?P<pre>\s*(?:[-–—·•~]\s*)?(?:第\s*|page\s*|p\.?\s*)?)"
    r"(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})"
    r"(?P<suf>(?:\s*(?:页(?:\s*共\s*\d+\s*页)?|(?:/|of)\s*\d+))?(?:\s*[-–—·•~])?\s*)$",
    re.IGNORECASE,
)
_ZONE_COMP_LEAD_RE = re.compile(
    r"^(?P<pre>\s*)(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})(?P<sep>\s+)(?P<rest>\S.*)$"
)
_ZONE_COMP_TRAIL_RE = re.compile(
    r"^(?P<rest>.*\S)(?P<sep>\s+)(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})(?P<suf>\s*)$"
)


def resolve_page_zones(
    zones: RecognitionZones | None,
    source_page_index: int,
    *,
    is_landscape: bool = False,
) -> tuple[ZoneRect | None, ZoneRect | None, ZoneRect | None]:
    """Resolve parity-mirrored ``(body, header, footer)`` normalized rects for one page.

    Returns ``(None, None, None)`` when ``zones`` is ``None`` or disabled.
    """
    if zones is None or not zones.enabled:
        return (None, None, None)

    should_mirror = bool(
        zones.mirror_even_pages
        and not is_landscape
        and (int(source_page_index) % 2) != (int(zones.anchor_page_parity) % 2)
    )
    r_body = zones.body.mirrored_x() if should_mirror else zones.body
    r_hdr: ZoneRect | None = None
    if zones.header_policy == ZoneExtractPolicy.SEPARATE and zones.header is not None:
        r_hdr = zones.header.mirrored_x() if should_mirror else zones.header
    r_ftr: ZoneRect | None = None
    if zones.footer_policy == ZoneExtractPolicy.SEPARATE and zones.footer is not None:
        r_ftr = zones.footer.mirrored_x() if should_mirror else zones.footer
    return (r_body, r_hdr, r_ftr)


def zone_to_page_pt_bbox(
    rect_zone: ZoneRect | None,
    page_rect: pymupdf.Rect,
) -> BBox | None:
    """Convert normalized ``ZoneRect`` into PDF point bbox anchored to ``page_rect``."""
    if rect_zone is None:
        return None
    pw = max(float(page_rect.width), 1.0)
    ph = max(float(page_rect.height), 1.0)
    bx0, by0, bx1, by1 = rect_zone.to_pt_bbox(pw, ph)
    return (
        float(page_rect.x0) + bx0,
        float(page_rect.y0) + by0,
        float(page_rect.x0) + bx1,
        float(page_rect.y0) + by1,
    )


def _sample_evenly(items: Sequence[int], limit: int) -> list[int]:
    if len(items) <= limit:
        return list(items)
    if limit <= 1:
        return [items[0]]
    step = (len(items) - 1) / float(limit - 1)
    chosen: list[int] = []
    seen: set[int] = set()
    for i in range(limit):
        val = items[min(len(items) - 1, int(round(i * step)))]
        if val not in seen:
            seen.add(val)
            chosen.append(val)
    return chosen


def _rasterize_page_ink_grid(page: pymupdf.Page) -> np.ndarray | None:
    """Build a [400, 280] boolean ink mask for a PDF page (<3ms native, p88 scanned)."""
    rect = page.rect
    pw = max(float(rect.width), 1.0)
    ph = max(float(rect.height), 1.0)
    sx = _SUGGEST_GRID_W / pw
    sy = _SUGGEST_GRID_H / ph

    mask = np.zeros((_SUGGEST_GRID_H, _SUGGEST_GRID_W), dtype=bool)
    has_native_content = False

    def _paint_bbox(bx0: float, by0: float, bx1: float, by1: float) -> None:
        gx0 = max(0, min(_SUGGEST_GRID_W - 1, int(math.floor((bx0 - float(rect.x0)) * sx))))
        gy0 = max(0, min(_SUGGEST_GRID_H - 1, int(math.floor((by0 - float(rect.y0)) * sy))))
        gx1 = max(gx0 + 1, min(_SUGGEST_GRID_W, int(math.ceil((bx1 - float(rect.x0)) * sx))))
        gy1 = max(gy0 + 1, min(_SUGGEST_GRID_H, int(math.ceil((by1 - float(rect.y0)) * sy))))
        mask[gy0:gy1, gx0:gx1] = True

    # Native fast path: text blocks + drawings (no bitmap decode)
    try:
        tdict = page.get_text("dict", clip=rect, flags=FAST_TEXT_DICT_FLAGS)
    except Exception:
        tdict = {}

    text_line_count = 0
    for blk in tdict.get("blocks") or ():
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or ():
            dvec = line.get("dir", (1.0, 0.0))
            if isinstance(dvec, (list, tuple)) and len(dvec) >= 2:
                angle = abs(math.degrees(math.atan2(float(dvec[1]), float(dvec[0])))) % 180.0
                if 15.0 <= angle <= 75.0 or 105.0 <= angle <= 165.0:
                    continue
            for sp in line.get("spans") or ():
                txt = str(sp.get("text") or "").strip()
                if not txt:
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                sr = pymupdf.Rect(sb) & rect
                if sr.is_empty:
                    continue
                _paint_bbox(float(sr.x0), float(sr.y0), float(sr.x1), float(sr.y1))
                text_line_count += 1
                has_native_content = True

    try:
        drawings = page.get_drawings() or ()
    except Exception:
        drawings = ()

    page_area = pw * ph
    drawing_hits = 0
    for d in drawings:
        if d.get("color") is None and d.get("fill") is None:
            continue
        dr = d.get("rect")
        if dr is None:
            continue
        r = pymupdf.Rect(dr) & rect
        if r.is_empty:
            continue
        if (float(r.width) * float(r.height)) / page_area > 0.85:
            continue
        _paint_bbox(float(r.x0), float(r.y0), float(r.x1), float(r.y1))
        drawing_hits += 1

    if text_line_count >= 1 or drawing_hits >= 2:
        has_native_content = True

    # Include non-background figures on native pages; if a full-page scan image exists
    # alongside only a tiny corner stamp/OCR artifact, fall through and combine with scan ink.
    has_full_page_image = False
    if has_native_content:
        try:
            for info in page.get_image_info(xrefs=False) or ():
                ib = info.get("bbox")
                if not ib or len(ib) != 4:
                    continue
                ir = pymupdf.Rect(ib) & rect
                if ir.is_empty:
                    continue
                if (float(ir.width) * float(ir.height)) / page_area > 0.72:
                    has_full_page_image = True
                    continue
                _paint_bbox(float(ir.x0), float(ir.y0), float(ir.x1), float(ir.y1))
        except Exception:
            pass
        min_native_cells = int(_SUGGEST_GRID_W * _SUGGEST_GRID_H * 0.06)
        if not (has_full_page_image and int(mask.sum()) < min_native_cells):
            return mask if int(mask.sum()) >= 8 else None

    # Scanned page path: low-res grayscale + p88 normalization + 4-side binding edge strip
    try:
        mat = pymupdf.Matrix(_SUGGEST_GRID_W / pw, _SUGGEST_GRID_H / ph)
        pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csGRAY, alpha=False)
        gray_raw = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
        if gray_raw.shape != (_SUGGEST_GRID_H, _SUGGEST_GRID_W):
            gh, gw = gray_raw.shape
            ys = np.linspace(0, max(0, gh - 1), _SUGGEST_GRID_H).astype(int)
            xs = np.linspace(0, max(0, gw - 1), _SUGGEST_GRID_W).astype(int)
            gray = gray_raw[np.ix_(ys, xs)].astype(np.float32)
        else:
            gray = gray_raw.astype(np.float32)
    except Exception:
        return None

    p88 = float(np.percentile(gray, 88))
    if p88 <= 8.0:
        return None
    ink = np.clip((p88 - gray) / max(p88 * 0.65, 1.0), 0.0, 1.0)
    scan_mask = ink >= 0.18

    # Strip dark binding borders on outer edges (single col/row black ratio > 55%)
    edge_x = max(1, int(_SUGGEST_GRID_W * 0.10))
    edge_y = max(1, int(_SUGGEST_GRID_H * 0.06))
    for x in range(edge_x):
        if float(scan_mask[:, x].mean()) > 0.55:
            scan_mask[:, x] = False
        if float(scan_mask[:, _SUGGEST_GRID_W - 1 - x].mean()) > 0.55:
            scan_mask[:, _SUGGEST_GRID_W - 1 - x] = False
    for y in range(edge_y):
        if float(scan_mask[y, :].mean()) > 0.55:
            scan_mask[y, :] = False
        if float(scan_mask[_SUGGEST_GRID_H - 1 - y, :].mean()) > 0.55:
            scan_mask[_SUGGEST_GRID_H - 1 - y, :] = False

    if has_native_content and int(mask.sum()) > 0:
        scan_mask = scan_mask | mask
    if int(scan_mask.sum()) < 16:
        return None
    return scan_mask


def _grid_x_bounds(masks: Sequence[np.ndarray], y0: int, y1: int) -> tuple[float, float] | None:
    """Compute horizontal ink envelope [x0, x1] in [0, 1] across masks in row slice [y0..y1]."""
    if not masks or y1 < y0:
        return None
    ys0 = max(0, y0)
    ys1 = min(_SUGGEST_GRID_H - 1, y1)
    if ys1 < ys0:
        return None
    col_hits = np.zeros(_SUGGEST_GRID_W, dtype=np.int32)
    for m in masks:
        col_hits += np.sum(m[ys0 : ys1 + 1, :], axis=0, dtype=np.int32)
    # Require >= 2 hits when multiple rows/pages exist to resist single-pixel dust
    min_hits = 2 if (len(masks) >= 2 or (ys1 - ys0) >= 6) and int(col_hits.max()) >= 3 else 1
    active = np.flatnonzero(col_hits >= min_hits)
    if active.size == 0:
        active = np.flatnonzero(col_hits > 0)
    if active.size == 0:
        return None
    return float(active[0]) / _SUGGEST_GRID_W, float(active[-1] + 1) / _SUGGEST_GRID_W


def suggest_recognition_zones(
    pdf_source: bytes | Path | str,
    *,
    password: str = "",
) -> RecognitionZones:
    """Auto-suggest normalized ``RecognitionZones`` via stratified ink projection (<35ms target).

    Detects top running headers and single-line bottom page numbers/footers via
    horizontal double-valley projection while keeping multi-line page-bottom
    footnotes safely inside ``body``. Also detects odd/even horizontal mirroring.
    """
    if isinstance(pdf_source, (bytes, bytearray, memoryview)):
        doc = pymupdf.open(stream=bytes(pdf_source), filetype="pdf")
    else:
        raw_bytes = Path(pdf_source).read_bytes()
        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")

    try:
        if doc.needs_pass:
            if doc.authenticate(password or "") == 0:
                return RecognitionZones(enabled=True)

        total = int(doc.page_count)
        if total <= 0:
            return RecognitionZones(enabled=True)

        # Skip front/back covers when document has >= 4 pages
        if total >= 4:
            candidates = list(range(1, total - 1))
        elif total == 3:
            candidates = [1]
        else:
            candidates = list(range(total))

        # Determine dominant portrait/landscape orientation across candidate slice
        sample_dims: list[tuple[int, bool]] = []
        for idx in _sample_evenly(candidates, 12):
            r = doc.load_page(idx).rect
            sample_dims.append((idx, float(r.width) > float(r.height)))
        if sample_dims:
            land_cnt = sum(1 for _, is_l in sample_dims if is_l)
            dominant_land = land_cnt > len(sample_dims) / 2.0
        else:
            dominant_land = False

        even_pool = [i for i in candidates if i % 2 == 0]
        odd_pool = [i for i in candidates if i % 2 == 1]
        sampled_even = _sample_evenly(even_pool, 6)
        sampled_odd = _sample_evenly(odd_pool, 6)
        ordered_sample = sampled_even + sampled_odd
        # Include remaining candidates as backups if initial picks are blank/folded
        backup_pool = [i for i in candidates if i not in set(ordered_sample)]
        if total >= 3:
            backup_pool.extend([i for i in range(total) if i not in set(candidates)])

        even_masks: list[np.ndarray] = []
        odd_masks: list[np.ndarray] = []

        def _collect_page(pidx: int) -> bool:
            pg = doc.load_page(pidx)
            r = pg.rect
            if (float(r.width) > float(r.height)) != dominant_land and len(candidates) >= 3:
                return False
            grid = _rasterize_page_ink_grid(pg)
            if grid is None:
                return False
            if pidx % 2 == 0:
                even_masks.append(grid)
            else:
                odd_masks.append(grid)
            return True

        for idx in ordered_sample:
            _collect_page(idx)

        if (len(even_masks) + len(odd_masks)) < min(4, total):
            for idx in backup_pool:
                if (len(even_masks) + len(odd_masks)) >= 12:
                    break
                _collect_page(idx)

        all_masks = even_masks + odd_masks
        if not all_masks:
            return RecognitionZones(enabled=True)

        union_mask = np.any(all_masks, axis=0)
        row_has_ink = np.sum(union_mask, axis=1) >= 2
        active_rows = np.flatnonzero(row_has_ink)
        if active_rows.size == 0:
            return RecognitionZones(enabled=True)

        first_ink_y = int(active_rows[0])
        last_ink_y = int(active_rows[-1])
        row_page_hits = np.sum([np.any(m, axis=1) for m in all_masks], axis=0)
        min_valley = max(3, int(round(0.012 * _SUGGEST_GRID_H)))
        min_consensus = 2 if len(all_masks) >= 3 else 1

        # 1. Top header valley: search upward from y=0.22*H for >=0.012*H blank valley
        header_island: tuple[int, int] | None = None
        header_valley: tuple[int, int] | None = None
        y_scan_top = min(_SUGGEST_GRID_H - 1, int(round(0.22 * _SUGGEST_GRID_H)))

        # Collect blank runs inside [first_ink_y, y_scan_top]
        blank_runs_top: list[tuple[int, int]] = []
        in_blank = False
        b_start = 0
        for y in range(first_ink_y, y_scan_top + 1):
            if not row_has_ink[y]:
                if not in_blank:
                    in_blank = True
                    b_start = y
            else:
                if in_blank:
                    if (y - b_start) >= min_valley:
                        blank_runs_top.append((b_start, y - 1))
                    in_blank = False
        if in_blank and (y_scan_top + 1 - b_start) >= min_valley and y_scan_top < last_ink_y:
            # Extend blank run downward slightly to find where body ink actually resumes
            vy_end = y_scan_top
            while vy_end + 1 <= last_ink_y and not row_has_ink[vy_end + 1]:
                vy_end += 1
            if vy_end < last_ink_y:
                blank_runs_top.append((b_start, vy_end))

        # Walk valleys from bottom-most toward top; pick compact top running-header island
        for vy0, vy1 in reversed(blank_runs_top):
            island_h = vy0 - first_ink_y
            if island_h <= 0:
                continue
            if island_h <= int(round(0.060 * _SUGGEST_GRID_H)) and vy0 <= int(round(0.15 * _SUGGEST_GRID_H)):
                max_hits = int(np.max(row_page_hits[first_ink_y:vy0]))
                if max_hits >= min_consensus:
                    header_island = (first_ink_y, vy0 - 1)
                    header_valley = (vy0, vy1)
                    break

        body_top_px = (header_valley[1] + 1) if header_valley is not None else first_ink_y

        # 2. Bottom footer valley: from bottom up, locate bottom-most single-line island
        #    (height <= 0.045*H, y >= 0.85*H) with >= 0.012*H blank valley directly above it.
        #    Multi-line footnotes (> 0.045*H or above the footer valley) stay inside body!
        footer_island: tuple[int, int] | None = None
        footer_valley: tuple[int, int] | None = None

        # Walk upward from last_ink_y bridging small internal gaps < min_valley
        fy0 = last_ink_y
        y_cur = last_ink_y - 1
        while y_cur > body_top_px:
            if row_has_ink[y_cur]:
                fy0 = y_cur
                y_cur -= 1
            else:
                gap_top = y_cur
                while gap_top > body_top_px and not row_has_ink[gap_top]:
                    gap_top -= 1
                gap_len = y_cur - gap_top
                if gap_len >= min_valley:
                    island_h = last_ink_y - fy0 + 1
                    if (
                        island_h <= int(round(0.045 * _SUGGEST_GRID_H))
                        and fy0 >= int(round(0.85 * _SUGGEST_GRID_H))
                    ):
                        max_hits = int(np.max(row_page_hits[fy0 : last_ink_y + 1]))
                        if max_hits >= min_consensus:
                            footer_island = (fy0, last_ink_y)
                            footer_valley = (gap_top + 1, fy0 - 1)
                    break
                # Small gap < min_valley belongs to the same bottom island
                fy0 = gap_top
                y_cur = gap_top - 1

        body_bot_px = (footer_valley[0] - 1) if footer_valley is not None else last_ink_y
        if body_bot_px < body_top_px:
            body_top_px = first_ink_y
            body_bot_px = last_ink_y
            header_island = None
            header_valley = None
            footer_island = None
            footer_valley = None

        # 3. Horizontal body envelope per parity + mirror symmetry detection
        even_x = _grid_x_bounds(even_masks, body_top_px, body_bot_px) if even_masks else None
        odd_x = _grid_x_bounds(odd_masks, body_top_px, body_bot_px) if odd_masks else None

        mirror_even = False
        anchor_parity = 0
        if even_x is not None and odd_x is not None:
            x0_e, x1_e = even_x
            x0_o, x1_o = odd_x
            shift = abs(x0_o - x0_e)
            mirror_err = max(abs(x0_o - (1.0 - x1_e)), abs(x1_o - (1.0 - x0_e)))
            if shift >= 0.025 and mirror_err <= 0.025:
                mirror_even = True
                anchor_parity = 0
                raw_bx0 = min(x0_e, 1.0 - x1_o)
                raw_bx1 = max(x1_e, 1.0 - x0_o)
            else:
                raw_bx0 = min(x0_e, x0_o)
                raw_bx1 = max(x1_e, x1_o)
        elif even_x is not None:
            raw_bx0, raw_bx1 = even_x
        elif odd_x is not None:
            raw_bx0, raw_bx1 = odd_x
        else:
            raw_bx0, raw_bx1 = 0.08, 0.92

        pad_x = 0.012
        pad_y = 0.012
        bx0 = max(0.0, raw_bx0 - pad_x)
        bx1 = min(1.0, raw_bx1 + pad_x)
        by0 = max(0.0, (body_top_px / float(_SUGGEST_GRID_H)) - pad_y)
        by1 = min(1.0, ((body_bot_px + 1) / float(_SUGGEST_GRID_H)) + pad_y)

        if header_island is not None and header_valley is not None:
            h_gap_mid = ((header_valley[0] + header_valley[1] + 1) * 0.5) / float(_SUGGEST_GRID_H)
            by0 = max(by0, min(h_gap_mid + 0.002, body_top_px / float(_SUGGEST_GRID_H)))
        if footer_island is not None and footer_valley is not None:
            f_gap_mid = ((footer_valley[0] + footer_valley[1] + 1) * 0.5) / float(_SUGGEST_GRID_H)
            by1 = min(by1, max(f_gap_mid - 0.002, (body_bot_px + 1) / float(_SUGGEST_GRID_H)))

        body_rect = ZoneRect(x0=bx0, y0=by0, x1=bx1, y1=by1)

        def _make_band_rect(island: tuple[int, int], *, is_hdr: bool) -> ZoneRect:
            iy0, iy1 = island
            hx_even = _grid_x_bounds(even_masks, iy0, iy1) if even_masks else None
            hx_odd = _grid_x_bounds(odd_masks, iy0, iy1) if odd_masks else None
            if mirror_even and hx_even is not None and hx_odd is not None:
                rx0 = min(hx_even[0], 1.0 - hx_odd[1])
                rx1 = max(hx_even[1], 1.0 - hx_odd[0])
            elif hx_even is not None and hx_odd is not None:
                rx0 = min(hx_even[0], hx_odd[0])
                rx1 = max(hx_even[1], hx_odd[1])
            elif hx_even is not None:
                rx0, rx1 = hx_even
            elif hx_odd is not None:
                rx0, rx1 = hx_odd
            else:
                rx0, rx1 = raw_bx0, raw_bx1

            rx0 = max(0.0, min(body_rect.x0, rx0 - pad_x))
            rx1 = min(1.0, max(body_rect.x1, rx1 + pad_x))
            if is_hdr:
                ry1 = min(body_rect.y0 - 0.004, ((iy1 + 1) / float(_SUGGEST_GRID_H)) + 0.008)
                ry0 = max(0.0, min(ry1 - 0.016, (iy0 / float(_SUGGEST_GRID_H)) - 0.008))
            else:
                ry0 = max(body_rect.y1 + 0.004, (iy0 / float(_SUGGEST_GRID_H)) - 0.008)
                ry1 = min(1.0, max(ry0 + 0.016, ((iy1 + 1) / float(_SUGGEST_GRID_H)) + 0.008))
            return ZoneRect(x0=rx0, y0=ry0, x1=rx1, y1=ry1)

        hdr_rect = _make_band_rect(header_island, is_hdr=True) if header_island is not None else None
        ftr_rect = _make_band_rect(footer_island, is_hdr=False) if footer_island is not None else None

        return RecognitionZones(
            enabled=True,
            body=body_rect,
            header_policy=ZoneExtractPolicy.IGNORE,
            header=hdr_rect,
            footer_policy=ZoneExtractPolicy.IGNORE,
            footer=ftr_rect,
            mirror_even_pages=mirror_even,
            anchor_page_parity=anchor_parity,
        )
    finally:
        doc.close()
