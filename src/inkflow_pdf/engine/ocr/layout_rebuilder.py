"""OCR page layout rebuilder: lightweight deskew, paragraph clustering, and strict closed-grid table detection.

Pragmatic V1.0 policy (#20):
- Lightweight cv2 deskew for 0.5°–15° tilted scans (optional helper + angle reporting).
- Cluster OCR lines into clean ParagraphBlock flows with estimated font size (bbox_h * 0.78)
  and alignment (left / center / right).
- Only emit a TableBlock when a high-confidence closed grid is detected:
  >=2 horizontal lines x >=2 vertical lines with crisp intersections AND >=90% word-in-cell coverage.
  Otherwise safely fall back to clean ParagraphBlock flow.
"""

from __future__ import annotations

import math
import statistics
from typing import Any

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

try:
    import cv2  # type: ignore
    import numpy as np  # type: ignore

    _HAS_CV2 = True
except Exception:
    cv2 = None  # type: ignore
    np = None  # type: ignore
    _HAS_CV2 = False


def _ensure_rgb_ndarray(img_rgb: Any) -> Any | None:
    """Convert PIL Image or numpy array into an RGB uint8 numpy ndarray, or None."""
    if img_rgb is None or not _HAS_CV2:
        return None
    if hasattr(img_rgb, "convert") and hasattr(img_rgb, "size"):
        return np.asarray(img_rgb.convert("RGB"), dtype=np.uint8)
    arr = np.asarray(img_rgb)
    if arr.ndim == 2:
        return cv2.cvtColor(arr.astype(np.uint8), cv2.COLOR_GRAY2RGB)
    if arr.ndim == 3 and arr.shape[2] == 4:
        return arr[:, :, :3].astype(np.uint8)
    if arr.ndim == 3 and arr.shape[2] == 3:
        return arr.astype(np.uint8)
    return None


def estimate_skew_angle(
    img_rgb: Any,
    min_angle_deg: float = 0.5,
    max_angle_deg: float = 15.0,
) -> float:
    """Estimate document skew angle in degrees within [min_angle_deg, max_angle_deg].

    Positive angle means text slopes downward left-to-right (clockwise); rotating by
    +angle counter-clockwise in OpenCV (or -angle depending on convention) deskews it.
    Uses horizontal projection profile variance search for stability on CJK & Latin text.
    """
    arr = _ensure_rgb_ndarray(img_rgb)
    if arr is None or arr.size == 0:
        return 0.0

    h, w = arr.shape[:2]
    if h < 40 or w < 40:
        return 0.0

    # Downscale to max 900px for fast projection scoring (<10ms)
    scale = min(1.0, 900.0 / float(max(h, w)))
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    if scale < 1.0:
        gray = cv2.resize(
            gray,
            (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
            interpolation=cv2.INTER_AREA,
        )

    # Binary inverse: foreground text/lines become 1, background 0
    _, binary = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
    fg_ratio = float(np.count_nonzero(binary)) / float(binary.size)
    if fg_ratio < 0.002 or fg_ratio > 0.65:
        return 0.0

    bh, bw = binary.shape[:2]
    center = (bw / 2.0, bh / 2.0)

    def _score_angle(angle_deg: float) -> float:
        if abs(angle_deg) < 1e-6:
            rot = binary
        else:
            mat = cv2.getRotationMatrix2D(center, angle_deg, 1.0)
            rot = cv2.warpAffine(
                binary,
                mat,
                (bw, bh),
                flags=cv2.INTER_NEAREST,
                borderMode=cv2.BORDER_CONSTANT,
                borderValue=0,
            )
        row_sums = np.sum(rot, axis=1, dtype=np.float64)
        # Sharp text rows maximize squared differences / variance of horizontal projection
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

    Returns (deskewed_rgb_ndarray_or_original, applied_angle_deg).
    """
    arr = _ensure_rgb_ndarray(img_rgb)
    if arr is None:
        return img_rgb, 0.0

    angle = estimate_skew_angle(arr, min_angle_deg=min_angle_deg, max_angle_deg=max_angle_deg)
    if abs(angle) < min_angle_deg or abs(angle) > max_angle_deg:
        return arr, 0.0

    h, w = arr.shape[:2]
    center = (w / 2.0, h / 2.0)
    mat = cv2.getRotationMatrix2D(center, angle, 1.0)
    rotated = cv2.warpAffine(
        arr,
        mat,
        (w, h),
        flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_CONSTANT,
        borderValue=(255, 255, 255),
    )
    return rotated, angle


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
    img_arr: Any,
    all_words: list[OCRWord],
    sx: float,
    sy: float,
) -> tuple[list[TableBlock], set[int]]:
    """Detect only high-confidence closed-grid tables (>=2H x >=2V + >=90% word coverage).

    Returns (table_blocks, consumed_word_indices).
    """
    if img_arr is None or not _HAS_CV2 or not all_words:
        return [], set()

    h, w = img_arr.shape[:2]
    if h < 60 or w < 60:
        return [], set()

    gray = cv2.cvtColor(img_arr, cv2.COLOR_RGB2GRAY)
    binary = cv2.adaptiveThreshold(
        255 - gray,
        255,
        cv2.ADAPTIVE_THRESH_MEAN_C,
        cv2.THRESH_BINARY,
        15,
        -2,
    )

    h_kernel_len = max(25, w // 28)
    v_kernel_len = max(25, h // 28)
    h_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (h_kernel_len, 1))
    v_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (1, v_kernel_len))

    horiz = cv2.morphologyEx(binary, cv2.MORPH_OPEN, h_kernel)
    vert = cv2.morphologyEx(binary, cv2.MORPH_OPEN, v_kernel)

    # Dilate slightly so thin corners join cleanly
    d_kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    horiz_d = cv2.dilate(horiz, d_kernel, iterations=1)
    vert_d = cv2.dilate(vert, d_kernel, iterations=1)
    grid_mask = cv2.bitwise_or(horiz_d, vert_d)
    intersections = cv2.bitwise_and(horiz_d, vert_d)

    contours, _ = cv2.findContours(grid_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    tables: list[TableBlock] = []
    consumed_words: set[int] = set()

    for cnt in contours:
        x, y, cw, ch = cv2.boundingRect(cnt)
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

        # Build TableBlock with EnhancedCell list and 2D grid
        cells: list[EnhancedCell] = []
        grid: list[list[str]] = []
        for r in range(n_rows):
            row_texts: list[str] = []
            for c in range(n_cols):
                cwords = cell_words.get((r, c), [])
                # Group words inside cell by Y line before rejoining
                text = _rejoin_cell_words(cwords)
                row_texts.append(text)
                cbbox: BBox = (
                    v_lines[c] * sx,
                    h_lines[r] * sy,
                    v_lines[c + 1] * sx,
                    h_lines[r + 1] * sy,
                )
                est_fs = 10.0
                if cwords:
                    avg_h_pt = sum((w_i.bbox[3] - w_i.bbox[1]) * sy for w_i in cwords) / len(cwords)
                    est_fs = max(6.5, min(28.0, round(avg_h_pt * 0.78, 1)))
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
    # Check CJK / fullwidth boundary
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

    # Optional closed-grid table detection (strict gate: >=2H x >=2V + >=90% word coverage)
    table_blocks: list[TableBlock] = []
    consumed_words: set[int] = set()
    if img_arr is not None:
        work_arr = img_arr
        if 0.5 <= abs(skew_angle) <= 15.0 and abs(ocr_result.angle_deg or 0.0) < 0.5:
            # Only use deskewed copy for grid check if image wasn't already aligned with OCR coords
            work_arr = img_arr
        table_blocks, consumed_words = _detect_closed_grid_tables(work_arr, all_words, sx, sy)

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
        # If line was partially consumed by a table, rebuild from remaining words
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
            # Same visual horizontal line: keep ordered left-to-right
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

    # Estimate page body typography statistics
    para_blocks: list[ParagraphBlock] = []
    if merged_rows:
        heights = [r["h"] for r in merged_rows]
        med_h = statistics.median(heights)
        med_fs = max(6.0, min(72.0, round(med_h * 0.78, 1)))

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
            # Check if a table sits vertically between prev and row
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
            avg_fs = round(sum(item["font_size"] for item in grp) / len(grp), 1)
            align = grp[0]["align"]

            heading_level = 0
            bold = False
            if len(grp) <= 2 and len(text) <= 80:
                if avg_fs >= med_fs * 1.35:
                    heading_level = 1
                    bold = True
                elif avg_fs >= med_fs * 1.18:
                    heading_level = 2
                    bold = True

            first_indent = 0.0
            if align == "left" and heading_level == 0:
                delta = grp[0]["bbox"][0] - content_left
                if avg_fs * 1.2 <= delta <= avg_fs * 3.5:
                    first_indent = round(delta, 1)

            span = TextSpan(
                text=text,
                font_size_pt=avg_fs,
                bold=bold,
                bbox=(bx0, by0, bx1, by1),
            )
            para_blocks.append(
                ParagraphBlock(
                    text=text,
                    bbox=(bx0, by0, bx1, by1),
                    spans=[span],
                    font_size_pt=avg_fs,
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
