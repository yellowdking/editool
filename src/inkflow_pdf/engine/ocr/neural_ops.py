"""DBNet polygon unclipping, perspective text-line cropper, orientation batch, and CTC word-bbox decoder."""

from __future__ import annotations

import math

from typing import Any, Sequence

import cv2

import numpy as np

from PIL import Image

from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces, is_cjk_char

from inkflow_pdf.engine.ocr.base import (
    OCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
    PixelBBox,
)

from .neural_runtime import (
    _BOX_SORT_Y_THRESHOLD,
    _CLS_BATCH_SIZE,
    _CLS_IMAGE_SHAPE,
    _CLS_THRESH,
    _DET_BOX_THRESH,
    _DET_MAX_CANDIDATES,
    _DET_MIN_SIDE_LEN,
    _DET_THRESH,
    _DET_UNCLIP_RATIO,
    _LocalOnnxSession,
    _REC_BATCH_SIZE,
    _REC_IMAGE_SHAPE,
    _ULTRA_LONG_ASPECT_RATIO,
    _ULTRA_LONG_LONG_MAX,
    _ULTRA_LONG_SHORT_MAX,
)

def _to_rgb_array(image: Any) -> tuple[np.ndarray, int, int]:
    """Convert PIL Image or numpy array into opaque ``(H, W, 3)`` ``uint8`` RGB array."""
    if isinstance(image, Image.Image):
        orig_w, orig_h = image.size
        if orig_w <= 0 or orig_h <= 0:
            return np.zeros((0, 0, 3), dtype=np.uint8), orig_w, orig_h
        if image.mode in ("RGBA", "LA", "PA") or (
            image.mode == "P" and "transparency" in image.info
        ):
            rgba = image.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            rgb_pil = Image.alpha_composite(bg, rgba).convert("RGB")
        elif image.mode != "RGB":
            rgb_pil = image.convert("RGB")
        else:
            rgb_pil = image
        return np.asarray(rgb_pil, dtype=np.uint8), orig_w, orig_h

    if isinstance(image, np.ndarray):
        if image.ndim == 2:
            h, w = image.shape
            if h <= 0 or w <= 0:
                return np.zeros((0, 0, 3), dtype=np.uint8), w, h
            return np.stack([image, image, image], axis=-1).astype(np.uint8), w, h
        if image.ndim == 3:
            h, w, c = image.shape
            if h <= 0 or w <= 0:
                return np.zeros((0, 0, 3), dtype=np.uint8), w, h
            if c == 3:
                return np.ascontiguousarray(image, dtype=np.uint8), w, h
            if c == 4:
                pil_rgba = Image.fromarray(image.astype(np.uint8), mode="RGBA")
                bg = Image.new("RGBA", pil_rgba.size, (255, 255, 255, 255))
                rgb_pil = Image.alpha_composite(bg, pil_rgba).convert("RGB")
                return np.asarray(rgb_pil, dtype=np.uint8), w, h
            if c == 1:
                ch = image[:, :, 0]
                return np.stack([ch, ch, ch], axis=-1).astype(np.uint8), w, h

    raise TypeError(f"不支持的图像输入类型: {type(image)!r}")


def _rotate_rgb_array_cw(rgb: np.ndarray, cw_deg: int) -> np.ndarray:
    deg = int(cw_deg) % 360
    if deg == 90:
        return cv2.rotate(rgb, cv2.ROTATE_90_CLOCKWISE)
    if deg == 180:
        return cv2.rotate(rgb, cv2.ROTATE_180)
    if deg == 270:
        return cv2.rotate(rgb, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return rgb


def _order_points_clockwise(pts: np.ndarray) -> np.ndarray:
    x_sorted = pts[np.argsort(pts[:, 0]), :]
    left_most = x_sorted[:2, :]
    right_most = x_sorted[2:, :]
    left_most = left_most[np.argsort(left_most[:, 1]), :]
    tl, bl = left_most
    right_most = right_most[np.argsort(right_most[:, 1]), :]
    tr, br = right_most
    return np.array([tl, tr, br, bl], dtype=np.float32)


def _min_area_box_and_rect(
    contour: np.ndarray,
) -> tuple[np.ndarray, float, tuple[tuple[float, float], tuple[float, float], float]]:
    rect = cv2.minAreaRect(contour)
    points = sorted(list(cv2.boxPoints(rect)), key=lambda x: x[0])
    if points[1][1] > points[0][1]:
        i1, i4 = 0, 1
    else:
        i1, i4 = 1, 0
    if points[3][1] > points[2][1]:
        i2, i3 = 2, 3
    else:
        i2, i3 = 3, 2
    box = np.array([points[i1], points[i2], points[i3], points[i4]], dtype=np.float32)
    return box, float(min(rect[1])), rect


def _get_mini_boxes(contour: np.ndarray) -> tuple[np.ndarray, float]:
    box, sside, _rect = _min_area_box_and_rect(contour)
    return box, sside


def _box_score_fast(bitmap: np.ndarray, box: np.ndarray) -> float:
    h, w = bitmap.shape[:2]
    b = box.copy()
    xmin = int(np.clip(np.floor(b[:, 0].min()), 0, w - 1))
    xmax = int(np.clip(np.ceil(b[:, 0].max()), 0, w - 1))
    ymin = int(np.clip(np.floor(b[:, 1].min()), 0, h - 1))
    ymax = int(np.clip(np.ceil(b[:, 1].max()), 0, h - 1))
    mask = np.zeros((ymax - ymin + 1, xmax - xmin + 1), dtype=np.uint8)
    b[:, 0] -= xmin
    b[:, 1] -= ymin
    cv2.fillPoly(mask, [b.reshape(-1, 2).astype(np.int32)], 1)
    return float(cv2.mean(bitmap[ymin : ymax + 1, xmin : xmax + 1], mask)[0])


def _sort_quad_boxes(dt_boxes: np.ndarray) -> np.ndarray:
    if len(dt_boxes) == 0:
        return dt_boxes
    y_coords = dt_boxes[:, 0, 1]
    y_order = np.argsort(y_coords, kind="stable")
    boxes_y = dt_boxes[y_order]
    y_sorted = y_coords[y_order]
    dy = np.diff(y_sorted)
    line_ids = np.concatenate([[0], np.cumsum((dy >= _BOX_SORT_Y_THRESHOLD).astype(np.int32))])
    x_coords = boxes_y[:, 0, 0]
    order = np.lexsort((x_coords, line_ids))
    return boxes_y[order]


def _detect_quad_boxes(
    det_session: _LocalOnnxSession,
    rgb: np.ndarray,
    *,
    max_side_len: int,
) -> tuple[np.ndarray, list[str]]:
    """Run DBNet text detection on ``rgb`` and return sorted ``(N, 4, 2)`` boxes in ``rgb`` coords."""
    ori_h, ori_w = rgb.shape[:2]
    warnings: list[str] = []
    work = rgb
    scale_back_x = 1.0
    scale_back_y = 1.0

    long_side = max(ori_w, ori_h)
    short_side = max(1, min(ori_w, ori_h))
    if long_side / float(short_side) >= _ULTRA_LONG_ASPECT_RATIO:
        if short_side > _ULTRA_LONG_SHORT_MAX or long_side > _ULTRA_LONG_LONG_MAX:
            sc = min(
                _ULTRA_LONG_SHORT_MAX / float(short_side),
                _ULTRA_LONG_LONG_MAX / float(long_side),
            )
            nw = max(1, int(round(ori_w * sc)))
            nh = max(1, int(round(ori_h * sc)))
            work = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)
            scale_back_x = ori_w / float(nw)
            scale_back_y = ori_h / float(nh)
            warnings.append(
                f"OCR 超长图像 ({ori_w}x{ori_h})，已按比例缩放至 {nw}x{nh} 后还原坐标。"
            )
    elif long_side > max_side_len:
        sc = max_side_len / float(long_side)
        nw = max(1, int(round(ori_w * sc)))
        nh = max(1, int(round(ori_h * sc)))
        work = cv2.resize(rgb, (nw, nh), interpolation=cv2.INTER_AREA)
        scale_back_x = ori_w / float(nw)
        scale_back_y = ori_h / float(nh)

    # Pad narrow horizontal strips (e.g. header/footer bands) with background color
    wh, ww = work.shape[:2]
    pad_top = 0
    if wh <= 36 or (ww / float(max(1, wh))) > 8.0:
        target_h = max(int(ww / 8.0), 48) * 2
        pad_top = max(16, int(abs(target_h - wh) // 2))
        border_rgb = tuple(int(v) for v in np.median(work, axis=(0, 1)))
        work = cv2.copyMakeBorder(
            work,
            pad_top,
            pad_top,
            0,
            0,
            cv2.BORDER_CONSTANT,
            value=border_rgb,
        )

    padded_h, padded_w = work.shape[:2]
    min_side = min(padded_h, padded_w)
    det_ratio = (_DET_MIN_SIDE_LEN / float(min_side)) if min_side < _DET_MIN_SIDE_LEN else 1.0
    max_side = max(padded_h, padded_w)
    if max_side * det_ratio > float(max_side_len):
        det_ratio = float(max_side_len) / float(max(1, max_side))
    det_h = max(32, int(round((padded_h * det_ratio) / 32.0) * 32))
    det_w = max(32, int(round((padded_w * det_ratio) / 32.0) * 32))

    resized = cv2.resize(work, (det_w, det_h), interpolation=cv2.INTER_LINEAR)
    norm = resized.astype(np.float32) * np.float32(1.0 / 127.5) - np.float32(1.0)
    det_input = norm.transpose((2, 0, 1))[np.newaxis, :]
    preds = det_session(det_input)
    prob_map = preds[0, 0]

    seg = (prob_map > _DET_THRESH).astype(np.uint8)
    mask = cv2.dilate(seg, np.ones((2, 2), dtype=np.uint8))
    outs = cv2.findContours(mask * 255, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    contours = outs[0] if len(outs) == 2 else outs[1]

    raw_boxes: list[np.ndarray] = []
    for cnt in contours[:_DET_MAX_CANDIDATES]:
        pts, sside, rect = _min_area_box_and_rect(cnt)
        if sside < 3.0:
            continue
        score = _box_score_fast(prob_map, pts)
        if score < _DET_BOX_THRESH:
            continue
        (cx, cy), (rw, rh), angle = rect
        if rw <= 0.0 or rh <= 0.0:
            continue
        dist = (rw * rh) * _DET_UNCLIP_RATIO / (2.0 * (rw + rh))
        exp_w = rw + 2.0 * dist
        exp_h = rh + 2.0 * dist
        if min(exp_w, exp_h) < 5.0:
            continue
        box = cv2.boxPoints(((cx, cy), (exp_w, exp_h), angle)).astype(np.float32)

        box = _order_points_clockwise(box)
        box[:, 0] = box[:, 0] / float(det_w) * float(padded_w)
        box[:, 1] = box[:, 1] / float(det_h) * float(padded_h) - float(pad_top)
        box[:, 0] = np.clip(box[:, 0] * scale_back_x, 0.0, float(ori_w - 1))
        box[:, 1] = np.clip(box[:, 1] * scale_back_y, 0.0, float(ori_h - 1))

        bw = float(np.linalg.norm(box[0] - box[1]))
        bh = float(np.linalg.norm(box[0] - box[3]))
        if bw <= 3.0 or bh <= 3.0:
            continue
        raw_boxes.append(box)

    if not raw_boxes:
        return np.zeros((0, 4, 2), dtype=np.float32), warnings

    arr = np.asarray(raw_boxes, dtype=np.float32)
    return _sort_quad_boxes(arr), warnings


def _crop_quad_box(rgb: np.ndarray, box: np.ndarray) -> tuple[np.ndarray, bool, int, int]:
    """Perspective-crop ``box`` from ``rgb``.

    Returns ``(padded_crop, was_vertical_rot90, pad_left, orig_horiz_w)``.
    """
    crop_w = max(
        1,
        int(
            round(
                max(
                    float(np.linalg.norm(box[0] - box[1])),
                    float(np.linalg.norm(box[2] - box[3])),
                )
            )
        ),
    )
    crop_h = max(
        1,
        int(
            round(
                max(
                    float(np.linalg.norm(box[0] - box[3])),
                    float(np.linalg.norm(box[1] - box[2])),
                )
            )
        ),
    )
    h_img, w_img = rgb.shape[:2]
    axis_aligned = (
        max(abs(float(box[0, 1]) - float(box[1, 1])), abs(float(box[3, 1]) - float(box[2, 1]))) <= 1.5
        and max(abs(float(box[0, 0]) - float(box[3, 0])), abs(float(box[1, 0]) - float(box[2, 0]))) <= 1.5
    )
    if axis_aligned:
        x0 = max(0, int(round(min(float(box[0, 0]), float(box[3, 0])))))
        y0 = max(0, int(round(min(float(box[0, 1]), float(box[1, 1])))))
        x1 = min(w_img, int(round(max(float(box[1, 0]), float(box[2, 0])))))
        y1 = min(h_img, int(round(max(float(box[2, 1]), float(box[3, 1])))))
        if x1 > x0 and y1 > y0:
            dst = np.ascontiguousarray(rgb[y0:y1, x0:x1])
        else:
            axis_aligned = False

    if not axis_aligned:
        pts_std = np.array(
            [[0, 0], [crop_w, 0], [crop_w, crop_h], [0, crop_h]],
            dtype=np.float32,
        )
        mat = cv2.getPerspectiveTransform(box.astype(np.float32), pts_std)
        dst = cv2.warpPerspective(
            rgb,
            mat,
            (crop_w, crop_h),
            borderMode=cv2.BORDER_REPLICATE,
            flags=cv2.INTER_LINEAR,
        )
    was_vertical = False
    if dst.shape[0] / float(max(1, dst.shape[1])) >= 1.5:
        dst = np.ascontiguousarray(np.rot90(dst))
        was_vertical = True

    raw_w = int(dst.shape[1])
    pad_l = max(3, min(8, int(round(dst.shape[0] * 0.10))))
    pad_r = max(4, min(10, int(round(dst.shape[0] * 0.14))))
    padded = cv2.copyMakeBorder(dst, 0, 0, pad_l, pad_r, cv2.BORDER_REPLICATE)
    return padded, was_vertical, pad_l, raw_w


def _run_cls_batch(
    cls_session: _LocalOnnxSession,
    crops: list[np.ndarray],
) -> list[tuple[np.ndarray, str, float]]:
    """Classify ``0°`` vs ``180°`` orientation in width-sorted batches and flip ``180°`` crops."""
    if not crops:
        return []
    img_c, img_h, img_w = _CLS_IMAGE_SHAPE
    ratios = [c.shape[1] / float(max(1, c.shape[0])) for c in crops]
    indices = np.argsort(np.asarray(ratios))
    results: list[tuple[np.ndarray, str, float]] = [(crops[0], "0", 1.0)] * len(crops)

    for beg in range(0, len(crops), _CLS_BATCH_SIZE):
        end = min(len(crops), beg + _CLS_BATCH_SIZE)
        batch = np.zeros((end - beg, img_c, img_h, img_w), dtype=np.float32)
        for bi, pos in enumerate(range(beg, end)):
            c = crops[int(indices[pos])]
            h, w = c.shape[:2]
            rw = min(img_w, max(1, int(math.ceil(img_h * (w / float(max(1, h)))))))
            rs = cv2.resize(c, (rw, img_h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
            rs = rs.transpose((2, 0, 1)) * np.float32(1.0 / 127.5) - np.float32(1.0)
            batch[bi, :, :, :rw] = rs

        probs = cls_session(batch)
        pred_idxs = probs.argmax(axis=1)
        for bi, pos in enumerate(range(beg, end)):
            orig_i = int(indices[pos])
            p_idx = int(pred_idxs[bi])
            label = "180" if p_idx == 1 else "0"
            score = float(probs[bi, p_idx])
            out_crop = crops[orig_i]
            if label == "180" and score >= _CLS_THRESH:
                out_crop = cv2.rotate(out_crop, cv2.ROTATE_180)
            results[orig_i] = (out_crop, label, score)

    return results


def _decode_ctc_with_words(
    vocab: list[str],
    token_indices: np.ndarray,
    token_probs: np.ndarray,
    *,
    line_bbox: PixelBBox,
    valid_timestep_limit: float,
    pad_left_frac: float,
    pad_right_frac: float,
) -> tuple[str, float, list[OCRWord]]:
    """Decode CTC sequence into cleaned text, confidence, and proportional ``OCRWord`` boxes."""
    total_steps = len(token_indices)
    if total_steps == 0:
        return "", 0.0, []

    selection = np.ones(total_steps, dtype=bool)
    selection[1:] = token_indices[1:] != token_indices[:-1]
    selection &= token_indices != 0

    valid_cols = np.where(selection)[0]
    if len(valid_cols) == 0:
        return "", 0.0, []

    vocab_len = len(vocab)
    chars: list[str] = []
    confs: list[float] = []
    cols: list[int] = []
    for col in valid_cols:
        tid = int(token_indices[col])
        if 0 < tid < vocab_len:
            chars.append(vocab[tid])
            confs.append(float(token_probs[col]))
            cols.append(int(col))

    if not chars:
        return "", 0.0, []

    raw_text = "".join(chars)
    clean_text = clean_cjk_fake_spaces(raw_text, preserve_toc_spaces=True).strip()
    if not clean_text:
        return "", 0.0, []

    mean_conf = float(np.mean(confs))
    lx0, ly0, lx1, ly1 = line_bbox
    line_w = max(1.0, float(lx1) - float(lx0))
    eff_steps = max(1.0, float(valid_timestep_limit))
    inner_frac = max(0.2, 1.0 - pad_left_frac - pad_right_frac)

    # Group contiguous ASCII words/numbers vs CJK/punctuation tokens into OCRWord spans
    words: list[OCRWord] = []
    tok_chars: list[str] = []
    tok_cols: list[int] = []
    tok_confs: list[float] = []
    tok_kind = ""

    def _flush_token() -> None:
        if not tok_chars:
            return
        t_str = "".join(tok_chars).strip()
        if not t_str:
            return
        c_first = tok_cols[0]
        c_last = tok_cols[-1]
        half_span = 0.75 if len(tok_cols) == 1 else 0.55
        f0 = ((c_first - half_span) / eff_steps - pad_left_frac) / inner_frac
        f1 = ((c_last + half_span) / eff_steps - pad_left_frac) / inner_frac
        f0 = max(0.0, min(1.0, f0))
        f1 = max(f0 + 0.01, min(1.0, f1))
        wx0 = min(float(lx1), float(lx0) + f0 * line_w)
        wx1 = max(wx0, min(float(lx1), float(lx0) + f1 * line_w))
        words.append(
            OCRWord(
                text=t_str,
                bbox=(wx0, float(ly0), wx1, float(ly1)),
                confidence=float(np.mean(tok_confs)),
            )
        )

    prev_col = -999
    for ch, col, cf in zip(chars, cols, confs):
        if ch.isspace():
            _flush_token()
            tok_chars.clear()
            tok_cols.clear()
            tok_confs.clear()
            tok_kind = ""
            prev_col = col
            continue

        kind = "cjk" if is_cjk_char(ch) else ("ascii" if ch.isascii() and ch.isalnum() else "sym")
        large_gap = prev_col >= 0 and (col - prev_col) > 4
        if tok_chars and (large_gap or (kind != tok_kind and not (tok_kind == "ascii" and ch in ".-_/"))):
            _flush_token()
            tok_chars.clear()
            tok_cols.clear()
            tok_confs.clear()

        tok_chars.append(ch)
        tok_cols.append(col)
        tok_confs.append(cf)
        tok_kind = kind if not (tok_kind == "ascii" and ch in ".-_/") else "ascii"
        prev_col = col

    _flush_token()

    if not words:
        words = [OCRWord(text=clean_text, bbox=line_bbox, confidence=mean_conf)]

    return clean_text, mean_conf, words


def _run_rec_batch(
    rec_session: _LocalOnnxSession,
    vocab: list[str],
    items: list[tuple[np.ndarray, PixelBBox, int, int]],
) -> list[tuple[str, float, list[OCRWord]]]:
    """Recognize ``(crop, line_bbox, pad_left, orig_horiz_w)`` items in width-sorted batches."""
    if not items:
        return []

    img_c, img_h, base_w = _REC_IMAGE_SHAPE
    wh_ratios = [it[0].shape[1] / float(max(1, it[0].shape[0])) for it in items]
    indices = np.argsort(np.asarray(wh_ratios))
    outputs: list[tuple[str, float, list[OCRWord]]] = [("", 0.0, [])] * len(items)

    beg = 0
    total_items = len(items)
    while beg < total_items:
        probe_end = min(total_items, beg + 8)
        probe_wh = max(
            base_w / float(img_h),
            max(wh_ratios[int(indices[p])] for p in range(beg, probe_end)),
        )
        est_w = max(base_w, int(math.ceil(img_h * probe_wh)))
        step_size = 8 if est_w > 960 else 16
        end = min(total_items, beg + step_size)
        max_wh = max(
            base_w / float(img_h),
            max(wh_ratios[int(indices[p])] for p in range(beg, end)),
        )
        raw_batch_w = max(base_w, int(math.ceil(img_h * max_wh)))
        align = 32 if raw_batch_w <= 640 else 64
        batch_w = ((raw_batch_w + align - 1) // align) * align
        batch = np.zeros((end - beg, img_c, img_h, batch_w), dtype=np.float32)
        resized_widths: list[int] = []

        for bi, pos in enumerate(range(beg, end)):
            crop = items[int(indices[pos])][0]
            ch, cw = crop.shape[:2]
            rw = min(batch_w, max(1, int(math.ceil(img_h * (cw / float(max(1, ch)))))))
            resized_widths.append(rw)
            rs = cv2.resize(crop, (rw, img_h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
            rs = rs.transpose((2, 0, 1)) * np.float32(1.0 / 127.5) - np.float32(1.0)
            batch[bi, :, :, :rw] = rs

        preds = rec_session(batch)
        pred_idxs = preds.argmax(axis=2)
        pred_probs = preds.max(axis=2)
        total_steps = preds.shape[1]

        for bi, pos in enumerate(range(beg, end)):
            orig_i = int(indices[pos])
            crop, bbox, pad_l, orig_w = items[orig_i]
            total_crop_w = max(1.0, float(crop.shape[1]))
            pad_r = max(0.0, total_crop_w - float(pad_l) - float(orig_w))
            valid_steps = total_steps * (resized_widths[bi] / float(max(1, batch_w)))
            outputs[orig_i] = _decode_ctc_with_words(
                vocab,
                pred_idxs[bi],
                pred_probs[bi],
                line_bbox=bbox,
                valid_timestep_limit=valid_steps,
                pad_left_frac=float(pad_l) / total_crop_w,
                pad_right_frac=pad_r / total_crop_w,
            )

        beg = end

    return outputs


def _estimate_page_orientation_from_cls(
    boxes: np.ndarray,
    crop_infos: list[tuple[np.ndarray, bool, int, int]],
    cls_results: list[tuple[np.ndarray, str, float]],
) -> int:
    """Vote on whole-page clockwise rotation ``0 / 90 / 180 / 270`` needed to restore upright."""
    if len(boxes) == 0:
        return 0

    weights: dict[int, float] = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}
    counts: dict[int, int] = {0: 0, 90: 0, 180: 0, 270: 0}
    max_len_by_ang: dict[int, float] = {0: 0.0, 90: 0.0, 180: 0.0, 270: 0.0}

    for (_padded, was_vert, _pad_l, orig_horiz_w), (aligned_crop, cls_lbl, cls_prob) in zip(
        crop_infos, cls_results
    ):
        ch = max(1, aligned_crop.shape[0])
        if orig_horiz_w < ch * 1.35 or orig_horiz_w < 18:
            continue
        if cls_prob < 0.78:
            continue

        if not was_vert:
            cand = 180 if cls_lbl == "180" else 0
        else:
            # np.rot90 rotated vertical strip 90° CCW:
            # - If cls=="180", strip was 90° CCW from upright -> needs 90° CW to restore upright.
            # - If cls=="0", strip was 90° CW from upright -> needs 270° CW to restore upright.
            cand = 90 if cls_lbl == "180" else 270

        w_len = float(orig_horiz_w)
        weights[cand] += w_len
        counts[cand] += 1
        if w_len > max_len_by_ang[cand]:
            max_len_by_ang[cand] = w_len

    total_w = sum(weights.values())
    total_c = sum(counts.values())
    if total_w <= 0.0 or total_c <= 0:
        return 0

    for cand in (90, 180, 270):
        if (
            max_len_by_ang[cand] >= 20.0
            and (weights[cand] / total_w) >= 0.65
            and (counts[cand] / total_c) >= 0.60
        ):
            return cand
    return 0


def _quad_to_pixel_bbox(box: np.ndarray, max_w: int, max_h: int) -> PixelBBox:
    x0 = max(0.0, min(float(max_w), float(np.min(box[:, 0]))))
    y0 = max(0.0, min(float(max_h), float(np.min(box[:, 1]))))
    x1 = max(x0, min(float(max_w), float(np.max(box[:, 0]))))
    y1 = max(y0, min(float(max_h), float(np.max(box[:, 1]))))
    return (x0, y0, x1, y1)
