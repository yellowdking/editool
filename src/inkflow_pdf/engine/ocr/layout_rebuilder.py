"""OCR page layout rebuilder: lightweight deskew, paragraph clustering, and strict closed-grid table detection.

Pure Pillow + NumPy implementation (zero OpenCV / cv2 runtime dependency):
- Lightweight Otsu binarization + horizontal projection variance deskew for 0.5°–15° tilted scans.
- Cluster OCR lines into clean ParagraphBlock flows with estimated font size (bbox_h * 0.78),
  ±15% body font-size smoothing/snapping, and alignment (left / center / right).
- Only emit a TableBlock when a high-confidence closed grid is detected via vectorized 1D
  sliding-window morphology: >=2 horizontal lines x >=2 vertical lines with crisp intersections
  AND >=90% word-in-cell coverage. Otherwise safely fall back to clean ParagraphBlock flow.
"""

from __future__ import annotations

from collections import deque
import math
import re
import statistics
from typing import Any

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
from .image_enhance import is_graphic_logo_word, normalize_cjk_quotes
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
    """Convert an RGB uint8 ndarray to 2D grayscale uint8 ndarray via Pillow."""
    if arr.ndim == 2:
        return arr.astype(np.uint8)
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

    pil_bin = Image.fromarray(binary, mode="L")

    def _score_angle(angle_deg: float) -> float:
        if abs(angle_deg) < 1e-6:
            rot = binary
        else:
            rot_im = pil_bin.rotate(
                angle_deg,
                resample=Image.Resampling.NEAREST,
                expand=False,
                fillcolor=0,
            )
            rot = np.asarray(rot_im, dtype=np.uint8)
        row_sums = np.sum(rot, axis=1, dtype=np.float64)
        # Sharp text rows maximize squared differences of horizontal projection
        diff = np.diff(row_sums)
        return float(np.dot(diff, diff))

    # Coarse search: -max..+max step 1.0 deg
    base_score = _score_angle(0.0)
    best_angle = 0.0
    best_score = base_score

    limit = int(math.ceil(max_angle_deg))
    for deg in range(-limit, limit + 1):
        if deg == 0:
            continue
        sc = _score_angle(float(deg))
        if sc > best_score:
            best_score = sc
            best_angle = float(deg)

    # Fine search around best_angle: +-1.0 deg step 0.25 deg
    fine_best_angle = best_angle
    fine_best_score = best_score
    for step in range(-4, 5):
        cand = best_angle + step * 0.25
        if abs(cand) > max_angle_deg:
            continue
        sc = _score_angle(cand)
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


def rebuild_ocr_page(
    ocr_result: OCRPageResult,
    page_geom: PageGeometry,
    img_rgb: Any = None,
    *,
    gray_arr: np.ndarray | None = None,
    known_skew_angle: float | None = None,
) -> PageIR:
    """Convert raw OCRPageResult (+ optional RGB/grayscale page image) into a structured PageIR."""
    warnings = list(ocr_result.warnings)
    img_arr = _ensure_rgb_ndarray(img_rgb)
    logo_gray: np.ndarray | None = None
    if gray_arr is not None:
        logo_gray = _rgb_to_gray_ndarray(np.asarray(gray_arr))
    elif img_arr is not None:
        logo_gray = _rgb_to_gray_ndarray(img_arr)

    img_w = ocr_result.image_width
    img_h = ocr_result.image_height
    if (img_w <= 0 or img_h <= 0) and img_arr is not None:
        img_h, img_w = img_arr.shape[:2]
    elif (img_w <= 0 or img_h <= 0) and logo_gray is not None:
        img_h, img_w = logo_gray.shape[:2]
    if img_w <= 0:
        img_w = max(1, int(round(page_geom.width_pt)))
    if img_h <= 0:
        img_h = max(1, int(round(page_geom.height_pt)))

    sx = page_geom.width_pt / float(img_w)
    sy = page_geom.height_pt / float(img_h)

    if known_skew_angle is not None:
        skew_angle = float(known_skew_angle)
    else:
        skew_angle = float(ocr_result.angle_deg or 0.0)
        if abs(skew_angle) < 0.5 and img_arr is not None:
            skew_angle = estimate_skew_angle(img_arr, min_angle_deg=0.5, max_angle_deg=15.0)

    if ocr_result.is_empty:
        return PageIR(
            page_index=page_geom.page_index,
            geometry=page_geom,
            blocks=[],
            source_kind="ocr",
            skew_angle_deg=skew_angle,
            warnings=warnings,
        )

    # Flatten words with back-reference to line index for table detection
    all_words: list[OCRWord] = []
    word_to_line_idx: list[int] = []
    for li, line in enumerate(ocr_result.lines):
        if line.words:
            for w in line.words:
                all_words.append(w)
                word_to_line_idx.append(li)
        else:
            all_words.append(OCRWord(text=line.text, bbox=line.bbox, confidence=line.confidence))
            word_to_line_idx.append(li)

    # Closed-grid table detection (strict gate + anti-photo texture & 2D density double gate)
    table_blocks: list[TableBlock] = []
    consumed_words: set[int] = set()
    if img_arr is not None or logo_gray is not None:
        table_blocks, consumed_words = _detect_closed_grid_tables(
            img_arr, all_words, sx, sy, gray=logo_gray
        )

    # Build remaining non-table OCR lines in PDF point coordinates (derotated if OCR reported tilt)
    consumed_line_indices: set[int] = set()
    line_word_counts: dict[int, int] = {}
    line_consumed_counts: dict[int, int] = {}
    for wi, li in enumerate(word_to_line_idx):
        line_word_counts[li] = line_word_counts.get(li, 0) + 1
        if wi in consumed_words:
            line_consumed_counts[li] = line_consumed_counts.get(li, 0) + 1
    for li, total_cnt in line_word_counts.items():
        if line_consumed_counts.get(li, 0) >= total_cnt:
            consumed_line_indices.add(li)

    cx = img_w * 0.5
    cy = img_h * 0.5
    coord_angle = float(ocr_result.angle_deg or 0.0)
    if not (0.5 <= abs(coord_angle) <= 15.0):
        coord_angle = 0.0

    pt_lines: list[dict[str, Any]] = []
    for li, line in enumerate(ocr_result.lines):
        if li in consumed_line_indices:
            continue
        if line.words:
            if line_consumed_counts.get(li, 0) > 0:
                active_words = [
                    all_words[wi]
                    for wi, wli in enumerate(word_to_line_idx)
                    if wli == li and wi not in consumed_words
                ]
            else:
                active_words = list(line.words)

            if not active_words:
                continue

            # Filter isolated graphic logo false-OCR tokens on short lines (e.g. publisher emblem)
            if logo_gray is not None and len(active_words) >= 2:
                filtered_words = [
                    w for w in active_words if not is_graphic_logo_word(w, active_words, logo_gray)
                ]
                if not filtered_words:
                    continue
                if len(filtered_words) != len(active_words):
                    active_words = filtered_words
                    text = rejoin_ocr_words(active_words)
                    raw_bbox = (
                        min(w.bbox[0] for w in active_words),
                        min(w.bbox[1] for w in active_words),
                        max(w.bbox[2] for w in active_words),
                        max(w.bbox[3] for w in active_words),
                    )
                elif line_consumed_counts.get(li, 0) > 0:
                    text = rejoin_ocr_words(active_words)
                    raw_bbox = (
                        min(w.bbox[0] for w in active_words),
                        min(w.bbox[1] for w in active_words),
                        max(w.bbox[2] for w in active_words),
                        max(w.bbox[3] for w in active_words),
                    )
                else:
                    text = line.text.strip()
                    raw_bbox = line.bbox
            elif line_consumed_counts.get(li, 0) > 0:
                text = rejoin_ocr_words(active_words)
                raw_bbox = (
                    min(w.bbox[0] for w in active_words),
                    min(w.bbox[1] for w in active_words),
                    max(w.bbox[2] for w in active_words),
                    max(w.bbox[3] for w in active_words),
                )
            else:
                text = line.text.strip()
                raw_bbox = line.bbox
            px_words = active_words
        else:
            text = line.text.strip()
            raw_bbox = line.bbox
            px_words = [OCRWord(text=text, bbox=raw_bbox, confidence=line.confidence)]

        if not text:
            continue

        norm_px = _derotate_bbox(raw_bbox, cx, cy, coord_angle)
        x0 = max(0.0, norm_px[0] * sx)
        y0 = max(0.0, norm_px[1] * sy)
        x1 = min(page_geom.width_pt, norm_px[2] * sx)
        y1 = min(page_geom.height_pt, norm_px[3] * sy)
        h_pt = max(y1 - y0, 4.0)
        font_size_pt = max(6.0, min(72.0, round(h_pt * 0.78, 1)))
        pt_lines.append(
            {
                "text": text,
                "bbox": (x0, y0, x1, y1),
                "px_bbox": raw_bbox,
                "px_words": px_words,
                "h": h_pt,
                "yc": (y0 + y1) * 0.5,
                "font_size": font_size_pt,
            }
        )

    # Y-center same-row clustering (accurately merges left-column text & right/left page numbers)
    merged_rows = _cluster_lines_by_y_center(pt_lines)
    merged_rows = _filter_row_graphic_logos(merged_rows, logo_gray)

    # Generic bidirectional TOC detection & high-precision tab-stop reconstruction
    para_blocks: list[ParagraphBlock] = []
    detected_toc = False
    if merged_rows and not table_blocks:
        toc_blocks, detected_toc = _detect_and_rebuild_toc(merged_rows, page_geom)
        if detected_toc:
            para_blocks = toc_blocks

    # Standard body/heading paragraph reconstruction (when not a TOC page)
    if merged_rows and not detected_toc:
        merged_rows = _strip_outer_margin_numbers(merged_rows, page_geom)

    if merged_rows and not detected_toc:
        heights = [r["h"] for r in merged_rows]
        med_h = statistics.median(heights)
        med_fs = max(6.0, min(72.0, round(med_h * 0.78, 1)))
        canonical_body_fs = _canonical_body_font_size(med_fs)

        x0s = sorted(r["bbox"][0] for r in merged_rows)
        x1s = sorted(r["bbox"][2] for r in merged_rows)
        content_left = x0s[max(0, int(len(x0s) * 0.1))]
        content_right = x1s[min(len(x1s) - 1, int(len(x1s) * 0.9))]
        content_w = max(content_right - content_left, page_geom.width_pt * 0.4)

        for r in merged_rows:
            r["align"] = _infer_alignment(
                r["bbox"][0], r["bbox"][2], page_geom.width_pt, content_left, content_right
            )

        # Group visual lines into paragraphs
        groups: list[list[dict[str, Any]]] = [[merged_rows[0]]]
        for row in merged_rows[1:]:
            prev_group = groups[-1]
            prev = prev_group[-1]
            v_gap = row["bbox"][1] - prev["bbox"][3]
            h_ratio = row["h"] / max(prev["h"], 1.0)
            same_size = 0.72 <= h_ratio <= 1.38
            same_align = row["align"] == prev["align"]
            is_indented_start = (
                row["align"] == "left"
                and (row["bbox"][0] - content_left) > med_h * 1.25
                and (row["bbox"][0] - prev["bbox"][0]) > med_h * 0.8
            )
            prev_short = (
                prev["align"] == "left"
                and (content_right - prev["bbox"][2]) > max(content_w * 0.22, med_h * 4.0)
            )
            blocked_by_table = any(
                prev["bbox"][3] <= tb.bbox[1] <= row["bbox"][1] for tb in table_blocks
            )

            can_merge = (
                not blocked_by_table
                and same_size
                and same_align
                and row["align"] == "left"
                and -med_h * 0.2 <= v_gap <= max(med_h * 0.85, 6.0)
                and not is_indented_start
                and not prev_short
            )
            if can_merge:
                prev_group.append(row)
            else:
                groups.append([row])

        for grp in groups:
            text = grp[0]["text"]
            for line_item in grp[1:]:
                text = _merge_line_texts(text, line_item["text"])
            text = normalize_cjk_quotes(text)

            bx0 = min(item["bbox"][0] for item in grp)
            by0 = min(item["bbox"][1] for item in grp)
            bx1 = max(item["bbox"][2] for item in grp)
            by1 = max(item["bbox"][3] for item in grp)
            raw_avg_fs = round(sum(item["font_size"] for item in grp) / len(grp), 1)
            align = grp[0]["align"]

            heading_level = 0
            bold = False
            if len(grp) <= 2 and len(text) <= 80:
                if raw_avg_fs >= med_fs * 1.35:
                    heading_level = 1
                    bold = True
                elif raw_avg_fs >= med_fs * 1.18:
                    heading_level = 2
                    bold = True

            # Smooth body font sizes within ±15% of page median to eliminate OCR line jitter
            if heading_level == 0:
                final_fs = _snap_body_font_size(raw_avg_fs, med_fs, canonical_body_fs)
            else:
                final_fs = round(raw_avg_fs * 2.0) / 2.0

            first_indent = 0.0
            if align == "left" and heading_level == 0:
                delta = grp[0]["bbox"][0] - content_left
                if final_fs * 1.2 <= delta <= final_fs * 3.5:
                    first_indent = round(delta, 1)

            para_blocks.append(
                _make_paragraph_block(
                    text=text,
                    bbox=(bx0, by0, bx1, by1),
                    font_size_pt=final_fs,
                    bold=bold,
                    alignment=align,
                    heading_level=heading_level,
                    space_after_pt=6.0 if heading_level else 4.0,
                    first_line_indent_pt=first_indent,
                )
            )

    blocks: list[PageBlock] = []
    blocks.extend(para_blocks)
    blocks.extend(table_blocks)
    blocks.sort(key=lambda b: (b.bbox[1], b.bbox[0]))

    page_ir_kwargs: dict[str, Any] = {
        "page_index": page_geom.page_index,
        "geometry": page_geom,
        "blocks": blocks,
        "source_kind": "ocr",
        "skew_angle_deg": skew_angle,
        "warnings": warnings,
    }
    page_dc_fields = getattr(PageIR, "__dataclass_fields__", {})
    if detected_toc:
        if "page_role" in page_dc_fields:
            page_ir_kwargs["page_role"] = "toc"
        if "book_role" in page_dc_fields:
            page_ir_kwargs["book_role"] = "toc"

    return PageIR(**page_ir_kwargs)
