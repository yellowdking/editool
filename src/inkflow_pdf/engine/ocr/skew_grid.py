"""Projection-profile image deskewing, 90-degree rotation, and morphological closed-grid table detection."""

from __future__ import annotations

from collections import deque

import math

import re

import statistics

from typing import Any

try:
    import cv2  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional pure-Pillow fallback
    cv2 = None  # type: ignore[assignment]

import numpy as np

from PIL import Image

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

from .winrt_ocr import rejoin_ocr_words

_STANDARD_BODY_FONT_SIZES: tuple[float, ...] = (
    8.0,
    8.5,
    9.0,
    9.5,
    10.0,
    10.5,
    11.0,
    12.0,
    14.0,
    16.0,
)

# Generic TOC & structural heading patterns (book-agnostic, zero hardcoded titles)
_TOC_TITLE_RE = re.compile(
    r"^(?:目\s*录|总\s*目\s*录|详\s*细\s*目\s*录|简\s*明\s*目\s*录|CONTENTS|TABLE\s+OF\s+CONTENTS)$",
    re.IGNORECASE,
)
_TOC_PAGE_NUM_RE = re.compile(r"^(?:[0-9]{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})$")
_TOC_DOT_LEADER_ONLY_RE = re.compile(r"^[\s\.·•…‧。\-—_]+$")
_TOC_DOT_LEADER_STRIP_RE = re.compile(r"[\.·•…‧\-—_]{2,}")
_TOC_INLINE_RIGHT_RE = re.compile(
    r"^(.+?)\s*(?:[\.·•…‧\-—_]{2,}|\s{2,})\s*([0-9]{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})$"
)
_TOC_INLINE_LEFT_RE = re.compile(
    r"^([0-9]{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s{2,}(.+)$"
)
_CHAPTER_PREFIX_TOKEN_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千万零〇两0-9]{1,6}[章节篇部卷回编讲课节款目条]"
    r"|附\s*录[一二三四五六七八九十A-Za-z0-9]{0,2}"
    r"|[一二三四五六七八九十]{1,4}[、\.．]"
    r"|（[一二三四五六七八九十0-9]{1,4}）"
    r"|Chapter\s+\d+|Part\s+[IVXLCDM\d]+|Section\s+\d+(?:\.\d+)*)$",
    re.IGNORECASE,
)
_CHAPTER_GLUED_TITLE_RE = re.compile(
    r"^(第[一二三四五六七八九十百千万零〇两0-9]{1,6}[章节篇部卷回编讲课节款目条])\s*([^\s，。、；：？！:;,.\)\]）】》」』”’].*)$"
)
_MARGIN_NUM_RE = re.compile(r"^\d{1,4}$")
_FUSED_RIGHT_MARGIN_NUM_RE = re.compile(
    r"(?<=[\u4e00-\u9fff。！？；：、，”’）》」』\]])([ \t]*\d{1,3})$"
)
_ROMAN_VALS = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}


def _ensure_rgb_ndarray(img_rgb: Any) -> np.ndarray | None:
    """Convert a PIL Image or array-like object into an RGB uint8 numpy ndarray, or None."""
    if img_rgb is None:
        return None
    if isinstance(img_rgb, Image.Image) or (
        hasattr(img_rgb, "convert") and hasattr(img_rgb, "size")
    ):
        return np.asarray(img_rgb.convert("RGB"), dtype=np.uint8)
    arr = np.asarray(img_rgb)
    if arr.ndim == 2:
        g = arr.astype(np.uint8)
        return np.stack([g, g, g], axis=-1)
    if arr.ndim == 3 and arr.shape[2] == 4:
        return arr[:, :, :3].astype(np.uint8)
    if arr.ndim == 3 and arr.shape[2] == 3:
        return arr.astype(np.uint8)
    return None


def _rgb_to_gray_ndarray(arr: np.ndarray) -> np.ndarray:
    """Convert an RGB uint8 ndarray to 2D grayscale uint8 ndarray."""
    if arr.ndim == 2:
        return arr.astype(np.uint8)
    if cv2 is not None:
        return cv2.cvtColor(np.ascontiguousarray(arr, dtype=np.uint8), cv2.COLOR_RGB2GRAY)
    return np.asarray(Image.fromarray(arr, mode="RGB").convert("L"), dtype=np.uint8)


def _otsu_threshold(gray: np.ndarray) -> int:
    """Compute Otsu's binarization threshold on a 2D uint8 grayscale array using vectorized NumPy."""
    hist = np.bincount(gray.ravel(), minlength=256).astype(np.float64)
    total = float(gray.size)
    if total <= 0.0:
        return 128

    bins = np.arange(256, dtype=np.float64)
    weight_bg = np.cumsum(hist)
    weight_fg = total - weight_bg
    sum_total = float(np.dot(bins, hist))
    sum_bg = np.cumsum(bins * hist)
    sum_fg = sum_total - sum_bg

    valid = (weight_bg > 0.0) & (weight_fg > 0.0)
    if not np.any(valid):
        return 128

    mean_diff = (sum_bg[valid] / weight_bg[valid]) - (sum_fg[valid] / weight_fg[valid])
    var_between = weight_bg[valid] * weight_fg[valid] * (mean_diff * mean_diff)
    valid_indices = np.nonzero(valid)[0]
    return int(valid_indices[int(np.argmax(var_between))])


def estimate_skew_angle(
    img_rgb: Any,
    min_angle_deg: float = 0.5,
    max_angle_deg: float = 15.0,
) -> float:
    """Estimate document skew angle in degrees within [min_angle_deg, max_angle_deg].

    Positive angle means text slopes downward left-to-right (clockwise); rotating by
    +angle counter-clockwise via ``PIL.Image.rotate(angle, ...)`` deskews it.
    Uses pure Pillow + NumPy Otsu thresholding and horizontal projection variance search.
    """
    arr = _ensure_rgb_ndarray(img_rgb)
    if arr is None or arr.size == 0:
        return 0.0

    h, w = arr.shape[:2]
    if h < 40 or w < 40:
        return 0.0

    # Downscale to max 900px for fast projection scoring (<10ms)
    scale = min(1.0, 900.0 / float(max(h, w)))
    if cv2 is not None:
        gray_full = cv2.cvtColor(np.ascontiguousarray(arr, dtype=np.uint8), cv2.COLOR_RGB2GRAY)
        if scale < 1.0:
            gray = cv2.resize(
                gray_full,
                (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                interpolation=cv2.INTER_AREA,
            )
        else:
            gray = gray_full
    else:
        gray_im = Image.fromarray(arr, mode="RGB").convert("L")
        if scale < 1.0:
            gray_im = gray_im.resize(
                (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                resample=Image.Resampling.BILINEAR,
            )
        gray = np.asarray(gray_im, dtype=np.uint8)

    if int(gray.max()) - int(gray.min()) < 12:
        return 0.0

    # Binary inverse: foreground text/lines become 255, background 0
    thresh = _otsu_threshold(gray)
    binary = np.where(gray <= thresh, np.uint8(255), np.uint8(0))
    fg_ratio = float(np.count_nonzero(binary)) / float(binary.size)
    if fg_ratio < 0.002 or fg_ratio > 0.65:
        return 0.0

    # Guard against 90°/270° rotated or vertical-text scans where vertical column
    # projection dominates horizontal row projection (prevents ±15° false deskew).
    row_sums_0 = np.sum(binary, axis=1, dtype=np.float64)
    col_sums_0 = np.sum(binary, axis=0, dtype=np.float64)
    row_diff_0 = np.diff(row_sums_0) / max(1.0, float(binary.shape[1]))
    col_diff_0 = np.diff(col_sums_0) / max(1.0, float(binary.shape[0]))
    row_energy = float(np.mean(row_diff_0 * row_diff_0)) if row_diff_0.size else 0.0
    col_energy = float(np.mean(col_diff_0 * col_diff_0)) if col_diff_0.size else 0.0
    if col_energy > max(row_energy * 2.2, 1.0):
        return 0.0

    # 2-level pyramid: coarse search on <=450px, fine search on <=900px
    fh, fw = binary.shape[:2]
    coarse_scale = min(1.0, 450.0 / float(max(fh, fw)))
    if coarse_scale < 1.0:
        cw, ch = max(1, int(round(fw * coarse_scale))), max(1, int(round(fh * coarse_scale)))
        if cv2 is not None:
            coarse_bin = cv2.resize(binary, (cw, ch), interpolation=cv2.INTER_NEAREST)
        else:
            coarse_bin = np.asarray(
                Image.fromarray(binary, mode="L").resize((cw, ch), resample=Image.Resampling.NEAREST),
                dtype=np.uint8,
            )
    else:
        coarse_bin = binary

    def _score_angle_img(bin_img: np.ndarray, angle_deg: float) -> float:
        if abs(angle_deg) < 1e-6:
            rot = bin_img
        elif cv2 is not None:
            bh, bw = bin_img.shape[:2]
            mat = cv2.getRotationMatrix2D((bw * 0.5, bh * 0.5), angle_deg, 1.0)
            rot = cv2.warpAffine(
                bin_img,
                mat,
                (bw, bh),
                flags=cv2.INTER_NEAREST,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=0,
            )
        else:
            rot_im = Image.fromarray(bin_img, mode="L").rotate(
                angle_deg,
                resample=Image.Resampling.NEAREST,
                expand=False,
                fillcolor=0,
            )
            rot = np.asarray(rot_im, dtype=np.uint8)
        row_sums = np.sum(rot, axis=1, dtype=np.float64)
        diff = np.diff(row_sums)
        return float(np.dot(diff, diff))

    # Coarse search: -max..+max step 1.0 deg on coarse pyramid
    best_angle = 0.0
    coarse_best_score = _score_angle_img(coarse_bin, 0.0)
    limit = int(math.ceil(max_angle_deg))
    for deg in range(-limit, limit + 1):
        if deg == 0:
            continue
        sc = _score_angle_img(coarse_bin, float(deg))
        if sc > coarse_best_score:
            coarse_best_score = sc
            best_angle = float(deg)

    # Fine search around best_angle: +-1.0 deg step 0.25 deg on full <=900px binary
    base_score = _score_angle_img(binary, 0.0)
    fine_best_angle = 0.0
    fine_best_score = base_score
    for step in range(-4, 5):
        cand = best_angle + step * 0.25
        if abs(cand) > max_angle_deg:
            continue
        sc = _score_angle_img(binary, cand)
        if sc > fine_best_score:
            fine_best_score = sc
            fine_best_angle = cand

    # Require meaningful improvement over 0° to avoid jitter on straight pages
    if abs(fine_best_angle) < min_angle_deg:
        return 0.0
    if base_score > 0 and (fine_best_score - base_score) / base_score < 0.05:
        return 0.0

    return round(fine_best_angle, 2)


def deskew_image(
    img_rgb: Any,
    min_angle_deg: float = 0.5,
    max_angle_deg: float = 15.0,
) -> tuple[Any, float]:
    """Detect and deskew an RGB image if skew is within [min_angle_deg, max_angle_deg].

    Returns ``(deskewed_rgb_ndarray_or_original, applied_angle_deg)``.
    """
    arr = _ensure_rgb_ndarray(img_rgb)
    if arr is None:
        return img_rgb, 0.0

    angle = estimate_skew_angle(arr, min_angle_deg=min_angle_deg, max_angle_deg=max_angle_deg)
    if abs(angle) < min_angle_deg or abs(angle) > max_angle_deg:
        return arr, 0.0

    if cv2 is not None:
        ah, aw = arr.shape[:2]
        mat = cv2.getRotationMatrix2D((aw * 0.5, ah * 0.5), angle, 1.0)
        rotated = cv2.warpAffine(
            arr,
            mat,
            (aw, ah),
            flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255),
        )
        return rotated, angle
    rotated_im = Image.fromarray(arr, mode="RGB").rotate(
        angle,
        resample=Image.Resampling.BICUBIC,
        expand=False,
        fillcolor=(255, 255, 255),
    )
    return np.asarray(rotated_im, dtype=np.uint8), angle


def rotate_rgb_cw(img_rgb: Any, cw_deg: int) -> Any:
    """Rotate a PIL Image or RGB ndarray clockwise by 90, 180, or 270 degrees."""
    if img_rgb is None:
        return None
    deg = int(cw_deg) % 360
    if deg == 90:
        op = Image.Transpose.ROTATE_270
    elif deg == 180:
        op = Image.Transpose.ROTATE_180
    elif deg == 270:
        op = Image.Transpose.ROTATE_90
    else:
        return img_rgb

    if isinstance(img_rgb, Image.Image):
        return img_rgb.transpose(op)

    arr = _ensure_rgb_ndarray(img_rgb)
    if arr is None:
        return img_rgb
    return np.asarray(Image.fromarray(arr, mode="RGB").transpose(op), dtype=np.uint8)


# ---------------------------------------------------------------------------
# Pure NumPy Vectorized Binarization & 1D Sliding-Window Morphology
# ---------------------------------------------------------------------------


def _adaptive_threshold_inv(gray: np.ndarray, block_size: int = 15, c_offset: int = -2) -> np.ndarray:
    """Local mean adaptive inverse threshold via 2D integral image (pure NumPy).

    Equivalent to ``adaptiveThreshold(255 - gray, ..., ADAPTIVE_THRESH_MEAN_C, block_size, c_offset)``,
    returning a 2D boolean foreground mask where dark strokes/lines are ``True``.
    """
    win = max(3, int(block_size) | 1)
    rad = win // 2
    area = win * win
    padded = np.pad(gray.astype(np.int32), rad, mode="edge")

    cs0 = np.pad(padded, ((1, 0), (0, 0)), mode="constant").cumsum(axis=0)
    box0 = cs0[win:, :] - cs0[:-win, :]
    cs1 = np.pad(box0, ((0, 0), (1, 0)), mode="constant").cumsum(axis=1)
    local_sum = cs1[:, win:] - cs1[:, :-win]

    # (255 - gray) > (255 - local_mean) - c_offset  <=>  gray * area < local_sum + c_offset * area
    return (gray.astype(np.int32) * area) < (local_sum + int(c_offset) * area)


def _erode_1d_horiz(mask: np.ndarray, k: int) -> np.ndarray:
    """Exact 1D horizontal binary erosion with odd window length ``k`` via cumsum."""
    win = max(1, int(k) | 1)
    if win <= 1:
        return mask.astype(bool, copy=True)
    pad = win // 2
    padded = np.pad(mask.astype(np.int32), ((0, 0), (pad, pad)), mode="constant", constant_values=0)
    cs = np.pad(padded, ((0, 0), (1, 0)), mode="constant").cumsum(axis=1)
    return (cs[:, win:] - cs[:, :-win]) == win


def _dilate_1d_horiz(mask: np.ndarray, k: int) -> np.ndarray:
    """Exact 1D horizontal binary dilation with odd window length ``k`` via cumsum."""
    win = max(1, int(k) | 1)
    if win <= 1:
        return mask.astype(bool, copy=True)
    pad = win // 2
    padded = np.pad(mask.astype(np.int32), ((0, 0), (pad, pad)), mode="constant", constant_values=0)
    cs = np.pad(padded, ((0, 0), (1, 0)), mode="constant").cumsum(axis=1)
    return (cs[:, win:] - cs[:, :-win]) > 0


def _morph_open_horiz(mask: np.ndarray, k: int) -> np.ndarray:
    win = max(3, int(k) | 1)
    return _dilate_1d_horiz(_erode_1d_horiz(mask, win), win)


def _morph_open_vert(mask: np.ndarray, k: int) -> np.ndarray:
    win = max(3, int(k) | 1)
    return _dilate_1d_horiz(_erode_1d_horiz(mask.T, win), win).T


def _dilate_rect_3x3(mask: np.ndarray) -> np.ndarray:
    return _dilate_1d_horiz(_dilate_1d_horiz(mask, 3).T, 3).T


def _find_grid_component_bboxes(grid_mask: np.ndarray, cell_px: int = 4) -> list[tuple[int, int, int, int]]:
    """Find connected-component bounding boxes ``(x, y, cw, ch)`` of a 2D boolean mask.

    Uses coarse ``cell_px x cell_px`` block pooling + 8-neighbor BFS for sub-millisecond
    component grouping, followed by exact pixel-level bbox refinement inside each ROI.
    """
    h, w = grid_mask.shape[:2]
    if h == 0 or w == 0 or not np.any(grid_mask):
        return []

    step = max(2, int(cell_px))
    gh = (h + step - 1) // step
    gw = (w + step - 1) // step
    pad_h = gh * step - h
    pad_w = gw * step - w
    if pad_h > 0 or pad_w > 0:
        padded = np.pad(grid_mask, ((0, pad_h), (0, pad_w)), mode="constant", constant_values=False)
    else:
        padded = grid_mask

    coarse = padded.reshape(gh, step, gw, step).any(axis=(1, 3))
    visited = np.zeros((gh, gw), dtype=bool)
    ys_active, xs_active = np.nonzero(coarse)

    bboxes: list[tuple[int, int, int, int]] = []
    for sy_i, sx_i in zip(ys_active.tolist(), xs_active.tolist()):
        if visited[sy_i, sx_i]:
            continue
        visited[sy_i, sx_i] = True
        q: deque[tuple[int, int]] = deque([(sy_i, sx_i)])
        min_cy = max_cy = sy_i
        min_cx = max_cx = sx_i

        while q:
            cy, cx = q.popleft()
            if cy < min_cy:
                min_cy = cy
            elif cy > max_cy:
                max_cy = cy
            if cx < min_cx:
                min_cx = cx
            elif cx > max_cx:
                max_cx = cx

            y_lo = max(0, cy - 1)
            y_hi = min(gh - 1, cy + 1)
            x_lo = max(0, cx - 1)
            x_hi = min(gw - 1, cx + 1)
            for ny in range(y_lo, y_hi + 1):
                for nx in range(x_lo, x_hi + 1):
                    if not visited[ny, nx] and coarse[ny, nx]:
                        visited[ny, nx] = True
                        q.append((ny, nx))

        px0 = max(0, min_cx * step)
        py0 = max(0, min_cy * step)
        px1 = min(w, (max_cx + 1) * step)
        py1 = min(h, (max_cy + 1) * step)
        sub = grid_mask[py0:py1, px0:px1]
        sub_ys, sub_xs = np.nonzero(sub)
        if sub_ys.size == 0:
            continue
        rx0 = px0 + int(sub_xs.min())
        ry0 = py0 + int(sub_ys.min())
        rx1 = px0 + int(sub_xs.max()) + 1
        ry1 = py0 + int(sub_ys.max()) + 1
        bboxes.append((rx0, ry0, rx1 - rx0, ry1 - ry0))

    bboxes.sort(key=lambda b: (b[1], b[0]))
    return bboxes


def _cluster_positions(coords: list[int], tol: int = 6) -> list[int]:
    """Cluster nearby 1D pixel line positions into single canonical coordinates."""
    if not coords:
        return []
    ordered = sorted(coords)
    clusters: list[list[int]] = [[ordered[0]]]
    for c in ordered[1:]:
        if c - clusters[-1][-1] <= tol:
            clusters[-1].append(c)
        else:
            clusters.append([c])
    return [int(round(sum(cl) / len(cl))) for cl in clusters]


def _detect_closed_grid_tables(
    img_arr: np.ndarray | None,
    all_words: list[OCRWord],
    sx: float,
    sy: float,
    *,
    gray: np.ndarray | None = None,
) -> tuple[list[TableBlock], set[int]]:
    """Detect only high-confidence closed-grid tables (>=2H x >=2V + >=90% word coverage).

    Returns ``(table_blocks, consumed_word_indices)``.
    """
    if (img_arr is None and gray is None) or not all_words:
        return [], set()

    if gray is not None:
        gray_u8 = _rgb_to_gray_ndarray(gray)
        h, w = gray_u8.shape[:2]
    else:
        assert img_arr is not None
        h, w = img_arr.shape[:2]
        if h < 60 or w < 60:
            return [], set()
        gray_u8 = _rgb_to_gray_ndarray(img_arr)

    if h < 60 or w < 60:
        return [], set()

    gray = gray_u8
    binary = _adaptive_threshold_inv(gray, block_size=15, c_offset=-2)

    h_kernel_len = max(25, w // 28) | 1
    v_kernel_len = max(25, h // 28) | 1

    horiz = _morph_open_horiz(binary, h_kernel_len)
    vert = _morph_open_vert(binary, v_kernel_len)

    # Dilate slightly so thin corners join cleanly
    horiz_d = _dilate_rect_3x3(horiz)
    vert_d = _dilate_rect_3x3(vert)
    grid_mask = horiz_d | vert_d
    intersections = horiz_d & vert_d

    cand_bboxes = _find_grid_component_bboxes(grid_mask, cell_px=4)
    tables: list[TableBlock] = []
    consumed_words: set[int] = set()

    for x, y, cw, ch in cand_bboxes:
        if cw < 60 or ch < 36:
            continue

        roi_h = horiz[y : y + ch, x : x + cw]
        roi_v = vert[y : y + ch, x : x + cw]
        roi_inter = intersections[y : y + ch, x : x + cw]

        # Extract strong horizontal rows spanning >= 55% of candidate width
        h_proj = np.count_nonzero(roi_h, axis=1)
        h_ys = [y + int(r) for r in np.where(h_proj >= cw * 0.55)[0]]
        h_lines = _cluster_positions(h_ys, tol=max(5, int(ch * 0.015)))

        # Extract strong vertical cols spanning >= 55% of candidate height
        v_proj = np.count_nonzero(roi_v, axis=0)
        v_xs = [x + int(c) for c in np.where(v_proj >= ch * 0.55)[0]]
        v_lines = _cluster_positions(v_xs, tol=max(5, int(cw * 0.015)))

        # Must have >= 2 horizontal lines and >= 2 vertical lines, forming at least 2 cells
        if len(h_lines) < 2 or len(v_lines) < 2:
            continue
        n_rows = len(h_lines) - 1
        n_cols = len(v_lines) - 1
        if n_rows * n_cols < 2 or n_cols > 63:
            continue

        # Verify crisp intersections at grid junctions (>= 75% of junctions present)
        total_junctions = len(h_lines) * len(v_lines)
        hit_junctions = 0
        for ly in h_lines:
            for lx in v_lines:
                ry = ly - y
                rx = lx - x
                y0_j = max(0, ry - 4)
                y1_j = min(ch, ry + 5)
                x0_j = max(0, rx - 4)
                x1_j = min(cw, rx + 5)
                if np.any(roi_inter[y0_j:y1_j, x0_j:x1_j]):
                    hit_junctions += 1
        if hit_junctions / float(total_junctions) < 0.75:
            continue

        gx0, gy0 = float(v_lines[0]), float(h_lines[0])
        gx1, gy1 = float(v_lines[-1]), float(h_lines[-1])

        # Find all OCR words overlapping the grid bounding box
        bbox_word_indices: list[int] = []
        cell_words: dict[tuple[int, int], list[OCRWord]] = {}
        assigned_count = 0

        for idx, word in enumerate(all_words):
            if idx in consumed_words:
                continue
            wx0, wy0, wx1, wy1 = word.bbox
            wcx = (wx0 + wx1) * 0.5
            wcy = (wy0 + wy1) * 0.5
            if gx0 - 4 <= wcx <= gx1 + 4 and gy0 - 4 <= wcy <= gy1 + 4:
                bbox_word_indices.append(idx)
                # Locate cell containing center and ensure word does not badly cross borders
                found_r = -1
                found_c = -1
                for r in range(n_rows):
                    if h_lines[r] - 2 <= wcy <= h_lines[r + 1] + 2:
                        found_r = r
                        break
                for c in range(n_cols):
                    if v_lines[c] - 2 <= wcx <= v_lines[c + 1] + 2:
                        found_c = c
                        break
                if found_r >= 0 and found_c >= 0:
                    # Check word is mostly contained inside the cell (at least 70% overlap)
                    cell_x0, cell_x1 = float(v_lines[found_c]), float(v_lines[found_c + 1])
                    cell_y0, cell_y1 = float(h_lines[found_r]), float(h_lines[found_r + 1])
                    inter_w = max(0.0, min(wx1, cell_x1 + 3.0) - max(wx0, cell_x0 - 3.0))
                    inter_h = max(0.0, min(wy1, cell_y1 + 3.0) - max(wy0, cell_y0 - 3.0))
                    word_area = max((wx1 - wx0) * (wy1 - wy0), 1.0)
                    if (inter_w * inter_h) / word_area >= 0.70:
                        cell_words.setdefault((found_r, found_c), []).append(word)
                        assigned_count += 1

        # Strict coverage gate: >= 2 words and >= 90% of words inside table bbox fall cleanly into cells
        if len(bbox_word_indices) < 2:
            continue
        coverage = assigned_count / float(len(bbox_word_indices))
        if coverage < 0.90:
            continue

        # Anti-false-table gate 1: require genuine 2D populated grid (>=35% cells, >=3 cells, >=2R x >=2C)
        non_empty_cells = sum(1 for v in cell_words.values() if v)
        non_empty_rows = len({r for (r, _c), v in cell_words.items() if v})
        non_empty_cols = len({c for (_r, c), v in cell_words.items() if v})
        if (
            non_empty_cells < 3
            or (non_empty_cells / float(n_rows * n_cols)) < 0.35
            or non_empty_rows < 2
            or non_empty_cols < 2
        ):
            continue

        # Anti-false-table gate 2: reject photographic / movie-still / halftone textured ROIs
        roi_y0, roi_y1 = max(0, int(gy0)), min(h, int(gy1))
        roi_x0, roi_x1 = max(0, int(gx0)), min(w, int(gx1))
        roi_gray = gray[roi_y0:roi_y1, roi_x0:roi_x1]
        if roi_gray.size > 0:
            mid_gray_ratio = float(np.mean((roi_gray > 40) & (roi_gray < 215)))
            dark_ratio = float(np.mean(roi_gray < 128))
            if mid_gray_ratio >= 0.30 or dark_ratio >= 0.35:
                continue

        # Collect cell raw font sizes to apply ±15% uniform table font snapping
        raw_cell_sizes: list[float] = []
        for cwords in cell_words.values():
            if cwords:
                avg_h_pt = sum((w_i.bbox[3] - w_i.bbox[1]) * sy for w_i in cwords) / len(cwords)
                raw_cell_sizes.append(max(6.5, min(28.0, round(avg_h_pt * 0.78, 1))))
        med_cell_fs = _canonical_body_font_size(statistics.median(raw_cell_sizes)) if raw_cell_sizes else 10.0

        # Build TableBlock with EnhancedCell list and 2D grid
        cells: list[EnhancedCell] = []
        grid: list[list[str]] = []
        for r in range(n_rows):
            row_texts: list[str] = []
            for c in range(n_cols):
                cwords = cell_words.get((r, c), [])
                text = _rejoin_cell_words(cwords)
                row_texts.append(text)
                cbbox: BBox = (
                    v_lines[c] * sx,
                    h_lines[r] * sy,
                    v_lines[c + 1] * sx,
                    h_lines[r + 1] * sy,
                )
                est_fs = med_cell_fs
                if cwords:
                    avg_h_pt = sum((w_i.bbox[3] - w_i.bbox[1]) * sy for w_i in cwords) / len(cwords)
                    raw_fs = max(6.5, min(28.0, round(avg_h_pt * 0.78, 1)))
                    est_fs = _snap_body_font_size(raw_fs, med_cell_fs, med_cell_fs)
                cells.append(
                    EnhancedCell(
                        row=r,
                        col=c,
                        row_span=1,
                        col_span=1,
                        text=text,
                        bbox=cbbox,
                        alignment="left",
                        bold=(r == 0),
                        font_size_pt=est_fs,
                    )
                )
            grid.append(row_texts)

        col_widths_pt = [(v_lines[c + 1] - v_lines[c]) * sx for c in range(n_cols)]
        tb_bbox: BBox = (gx0 * sx, gy0 * sy, gx1 * sx, gy1 * sy)
        tables.append(
            TableBlock(
                bbox=tb_bbox,
                rows=n_rows,
                cols=n_cols,
                cells=cells,
                grid=grid,
                col_widths_pt=col_widths_pt,
                has_borders=True,
                is_three_line=False,
                has_header_row=True,
            )
        )
        consumed_words.update(bbox_word_indices)

    return tables, consumed_words


def _canonical_body_font_size(med_fs: float) -> float:
    """Snap a raw median body font size to a clean standard half-point step when close."""
    nearest = min(_STANDARD_BODY_FONT_SIZES, key=lambda s: abs(s - med_fs))
    if abs(nearest - med_fs) <= 0.45:
        return nearest
    return round(med_fs * 2.0) / 2.0


def _snap_body_font_size(raw_fs: float, raw_med_fs: float, canonical_med_fs: float) -> float:
    """Snap approximate body font sizes within ±15% of ``raw_med_fs`` to ``canonical_med_fs``."""
    if raw_med_fs > 0.0 and (0.85 * raw_med_fs) <= raw_fs <= (1.15 * raw_med_fs):
        return canonical_med_fs
    return round(raw_fs * 2.0) / 2.0


def _rejoin_cell_words(words: list[OCRWord]) -> str:
    """Cluster words inside a single table cell into visual lines and rejoin cleanly."""
    if not words:
        return ""
    sorted_w = sorted(words, key=lambda w: ((w.bbox[1] + w.bbox[3]) * 0.5, w.bbox[0]))
    lines: list[list[OCRWord]] = []
    for w in sorted_w:
        wcy = (w.bbox[1] + w.bbox[3]) * 0.5
        wh = max(w.bbox[3] - w.bbox[1], 1.0)
        placed = False
        for grp in lines:
            gcy = sum((x.bbox[1] + x.bbox[3]) * 0.5 for x in grp) / len(grp)
            gh = max(sum(x.bbox[3] - x.bbox[1] for x in grp) / len(grp), 1.0)
            if abs(wcy - gcy) <= max(wh, gh) * 0.6:
                grp.append(w)
                placed = True
                break
        if not placed:
            lines.append([w])
    return "\n".join(rejoin_ocr_words(grp) for grp in lines if grp)
