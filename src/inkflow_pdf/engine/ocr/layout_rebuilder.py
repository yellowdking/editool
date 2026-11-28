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
) -> tuple[list[TableBlock], set[int]]:
    """Detect only high-confidence closed-grid tables (>=2H x >=2V + >=90% word coverage).

    Returns ``(table_blocks, consumed_word_indices)``.
    """
    if img_arr is None or not all_words:
        return [], set()

    h, w = img_arr.shape[:2]
    if h < 60 or w < 60:
        return [], set()

    gray = _rgb_to_gray_ndarray(img_arr)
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


def rebuild_ocr_page(
    ocr_result: OCRPageResult,
    page_geom: PageGeometry,
    img_rgb: Any = None,
) -> PageIR:
    """Convert raw OCRPageResult (+ optional RGB page image) into a structured PageIR."""
    warnings = list(ocr_result.warnings)
    img_arr = _ensure_rgb_ndarray(img_rgb)

    img_w = ocr_result.image_width
    img_h = ocr_result.image_height
    if (img_w <= 0 or img_h <= 0) and img_arr is not None:
        img_h, img_w = img_arr.shape[:2]
    if img_w <= 0:
        img_w = max(1, int(round(page_geom.width_pt)))
    if img_h <= 0:
        img_h = max(1, int(round(page_geom.height_pt)))

    sx = page_geom.width_pt / float(img_w)
    sy = page_geom.height_pt / float(img_h)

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

    # Closed-grid table detection (strict gate: >=2H x >=2V + >=90% word coverage)
    table_blocks: list[TableBlock] = []
    consumed_words: set[int] = set()
    if img_arr is not None:
        table_blocks, consumed_words = _detect_closed_grid_tables(img_arr, all_words, sx, sy)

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
        if line_consumed_counts.get(li, 0) > 0 and line.words:
            rem_words = [
                all_words[wi]
                for wi, wli in enumerate(word_to_line_idx)
                if wli == li and wi not in consumed_words
            ]
            if not rem_words:
                continue
            text = rejoin_ocr_words(rem_words)
            raw_bbox = (
                min(w.bbox[0] for w in rem_words),
                min(w.bbox[1] for w in rem_words),
                max(w.bbox[2] for w in rem_words),
                max(w.bbox[3] for w in rem_words),
            )
        else:
            text = line.text.strip()
            raw_bbox = line.bbox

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
                "h": h_pt,
                "font_size": font_size_pt,
            }
        )

    # Sort visual lines top-to-bottom, merging same-row fragments when close
    pt_lines.sort(key=lambda item: (item["bbox"][1], item["bbox"][0]))
    merged_rows: list[dict[str, Any]] = []
    for item in pt_lines:
        if not merged_rows:
            merged_rows.append(item)
            continue
        prev = merged_rows[-1]
        py0, py1 = prev["bbox"][1], prev["bbox"][3]
        cy0, cy1 = item["bbox"][1], item["bbox"][3]
        overlap_y = max(0.0, min(py1, cy1) - max(py0, cy0))
        min_h = min(prev["h"], item["h"])
        horiz_gap = item["bbox"][0] - prev["bbox"][2]
        if min_h > 0 and overlap_y / min_h >= 0.55 and horiz_gap >= -min_h * 0.5:
            if item["bbox"][0] >= prev["bbox"][0]:
                sep = "  " if horiz_gap > min_h * 1.5 else ""
                joined_text = (
                    prev["text"] + sep + item["text"]
                    if sep
                    else _merge_line_texts(prev["text"], item["text"])
                )
            else:
                joined_text = _merge_line_texts(item["text"], prev["text"])
            prev["text"] = joined_text
            prev["bbox"] = (
                min(prev["bbox"][0], item["bbox"][0]),
                min(py0, cy0),
                max(prev["bbox"][2], item["bbox"][2]),
                max(py1, cy1),
            )
            prev["h"] = max(prev["h"], item["h"])
            prev["font_size"] = max(6.0, min(72.0, round(prev["h"] * 0.78, 1)))
        else:
            merged_rows.append(item)

    # Estimate page body typography statistics + ±15% body font smoothing
    para_blocks: list[ParagraphBlock] = []
    if merged_rows:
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

            span = TextSpan(
                text=text,
                font_size_pt=final_fs,
                bold=bold,
                bbox=(bx0, by0, bx1, by1),
            )
            para_blocks.append(
                ParagraphBlock(
                    text=text,
                    bbox=(bx0, by0, bx1, by1),
                    spans=[span],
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

    return PageIR(
        page_index=page_geom.page_index,
        geometry=page_geom,
        blocks=blocks,
        source_kind="ocr",
        skew_angle_deg=skew_angle,
        warnings=warnings,
    )
