"""Pre-OCR visual blank/cover classifier to skip non-body pages before neural OCR."""

from __future__ import annotations

import re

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

from .patterns import (
    BookPageRole,
    _BACK_COVER_TOC_RE,
    _COVER_TOC_RE,
    _SPINE_JACKET_TOC_RE,
)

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
