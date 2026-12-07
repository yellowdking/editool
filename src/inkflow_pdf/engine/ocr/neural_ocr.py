"""Pure-offline desktop neural OCR backend (bundled PP-OCRv6 + PP-LCNet ONNX).

Features:
- 100% local offline execution with zero network calls or runtime downloads.
- Bundled dual tiers: ``accurate`` (PP-OCRv6 medium, default) and ``fast``
  (PP-OCRv6 small with automatic local ``accurate`` rescue on low-confidence lines).
- Cross-platform ONNX execution via ``onnxruntime`` (Windows x64, macOS arm64,
  macOS x64) with seamless ``openvino`` fallback (Python 3.15+).
- Lossless in-memory RGB input, narrow-strip letterbox padding for header/footer
  zones, 4-way (``0° / 90° / 180° / 270°``) page orientation auto-correction,
  and CTC timestep sub-line ``OCRWord`` bounding boxes for table/column layout.
"""

from __future__ import annotations

import logging
import math
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Sequence

import cv2
import numpy as np
from PIL import Image
from shapely.geometry import Polygon

from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces, is_cjk_char
from inkflow_pdf.engine.ocr.base import (
    OCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
    PixelBBox,
)

logger = logging.getLogger(__name__)

VALID_NEURAL_MODELS: tuple[str, ...] = ("accurate", "fast")
DEFAULT_NEURAL_MODEL: str = "accurate"

_MODEL_FILENAMES: dict[str, tuple[str, str]] = {
    "accurate": ("det_accurate.onnx", "rec_accurate.onnx"),
    "fast": ("det_fast.onnx", "rec_fast.onnx"),
}
_CLS_FILENAME = "cls.onnx"
_CLS_IMAGE_SHAPE: tuple[int, int, int] = (3, 80, 160)
_REC_IMAGE_SHAPE: tuple[int, int, int] = (3, 48, 320)

_CLS_BATCH_SIZE = 12
_REC_BATCH_SIZE = 12
_CLS_THRESH = 0.85
_TEXT_SCORE_THRESH = 0.45

_DET_THRESH = 0.30
_DET_BOX_THRESH = 0.48
_DET_MAX_CANDIDATES = 1200
_DET_UNCLIP_RATIO = 1.75
_DET_MIN_SIDE_LEN = 736
_BOX_SORT_Y_THRESHOLD = 10.0

_ULTRA_LONG_ASPECT_RATIO = 3.5
_ULTRA_LONG_SHORT_MAX = 1280
_ULTRA_LONG_LONG_MAX = 4480

_RESCUE_CONF_MIN = 0.35
_RESCUE_CONF_MAX = 0.82
_RESCUE_CONF_GAIN = 0.025
_RESCUE_MAX_LINES = 16


def normalize_neural_model_tier(model: Any) -> str:
    """Normalize tier string to ``'accurate'`` (default) or ``'fast'``."""
    raw = str(model or "").strip().lower()
    if raw == "fast":
        return "fast"
    return "accurate"


def resolve_bundled_models_dir(custom_dir: str | Path | None = None) -> Path:
    """Locate bundled ``models/`` directory in source checkout or PyInstaller bundle."""
    if custom_dir is not None:
        return Path(custom_dir)
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        frozen_dir = Path(meipass) / "inkflow_pdf" / "engine" / "ocr" / "models"
        if frozen_dir.is_dir():
            return frozen_dir
    return Path(__file__).resolve().parent / "models"


def has_bundled_neural_models(
    tier: str = DEFAULT_NEURAL_MODEL,
    models_dir: str | Path | None = None,
) -> bool:
    """Return True if bundled ``.onnx`` files for ``tier`` exist locally."""
    norm_tier = normalize_neural_model_tier(tier)
    mdir = resolve_bundled_models_dir(models_dir)
    det_fn, rec_fn = _MODEL_FILENAMES[norm_tier]
    return (
        (mdir / _CLS_FILENAME).is_file()
        and (mdir / det_fn).is_file()
        and (mdir / rec_fn).is_file()
    )


def _has_inference_runtime() -> bool:
    """Return True if ``onnxruntime`` or ``openvino`` is importable."""
    try:
        import onnxruntime  # noqa: F401

        return True
    except Exception:
        pass
    try:
        from openvino import Core  # noqa: F401

        return True
    except Exception:
        return False


class _LocalOnnxSession:
    """Thread-safe local ONNX session backed by ``onnxruntime`` or ``openvino``."""

    def __init__(self, model_path: Path) -> None:
        if not model_path.is_file():
            raise FileNotFoundError(f"OCR 模型文件不存在: {model_path}")
        self.model_path = model_path
        self._engine = ""
        self._ort_session: Any = None
        self._ort_in_name: str = ""
        self._ort_out_name: str = ""
        self._ov_compiled: Any = None
        self._characters: list[str] | None = None

        ort_err: Exception | None = None
        try:
            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.log_severity_level = 4
            opts.enable_cpu_mem_arena = False
            opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            cpu_count = os.cpu_count() or 4
            opts.intra_op_num_threads = max(2, min(8, cpu_count))
            opts.inter_op_num_threads = 1

            sess = ort.InferenceSession(
                str(model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            self._ort_session = sess
            self._ort_in_name = sess.get_inputs()[0].name
            self._ort_out_name = sess.get_outputs()[0].name
            meta = sess.get_modelmeta().custom_metadata_map
            if "character" in meta and meta["character"]:
                self._characters = meta["character"].splitlines()
            self._engine = "onnxruntime"
            return
        except Exception as exc:
            ort_err = exc

        try:
            from openvino import Core

            core = _get_shared_openvino_core()
            model = core.read_model(str(model_path))
            rt_info = model.get_rt_info()
            if "framework" in rt_info and "character" in rt_info["framework"]:
                val = getattr(rt_info["framework"]["character"], "value", None)
                if isinstance(val, str) and val:
                    self._characters = val.splitlines()
            self._ov_compiled = core.compile_model(model=model, device_name="CPU")
            self._engine = "openvino"
        except Exception as ov_exc:
            raise RuntimeError(
                f"无法初始化本地推理引擎 (onnxruntime={ort_err}; openvino={ov_exc})"
            ) from ov_exc

    @property
    def characters(self) -> list[str] | None:
        return self._characters

    def __call__(self, tensor: np.ndarray) -> np.ndarray:
        arr = np.ascontiguousarray(tensor, dtype=np.float32)
        if self._engine == "onnxruntime":
            out = self._ort_session.run([self._ort_out_name], {self._ort_in_name: arr})[0]
            return np.asarray(out)
        req = self._ov_compiled.create_infer_request()
        req.infer([arr])
        return np.array(req.get_output_tensor().data, copy=True)


_OV_CORE_LOCK = threading.Lock()
_OV_CORE_SINGLETON: Any = None


def _get_shared_openvino_core() -> Any:
    global _OV_CORE_SINGLETON
    with _OV_CORE_LOCK:
        if _OV_CORE_SINGLETON is None:
            from openvino import Core

            core = Core()
            cpu_count = os.cpu_count() or 4
            try:
                core.set_property(
                    "CPU",
                    {"INFERENCE_NUM_THREADS": max(2, min(8, cpu_count))},
                )
            except Exception:
                pass
            _OV_CORE_SINGLETON = core
        return _OV_CORE_SINGLETON


class _NeuralModelBundle:
    """Compiled ``det + cls + rec`` ONNX sessions and CTC vocabulary for one tier."""

    def __init__(self, models_dir: Path, tier: str) -> None:
        self.models_dir = models_dir
        self.tier = tier
        det_fn, rec_fn = _MODEL_FILENAMES[tier]
        self.det_session = _LocalOnnxSession(models_dir / det_fn)
        self.cls_session = _LocalOnnxSession(models_dir / _CLS_FILENAME)
        self.rec_session = _LocalOnnxSession(models_dir / rec_fn)
        raw_chars = self.rec_session.characters
        if not raw_chars:
            raise RuntimeError(f"识别模型缺少内置字符表元数据: {models_dir / rec_fn}")
        self.vocab: list[str] = ["blank", *raw_chars, " "]


_BUNDLE_CACHE_LOCK = threading.RLock()
_BUNDLE_CACHE: dict[tuple[str, str], _NeuralModelBundle] = {}


def _get_model_bundle(models_dir: Path, tier: str) -> _NeuralModelBundle:
    key = (str(models_dir.resolve()), normalize_neural_model_tier(tier))
    with _BUNDLE_CACHE_LOCK:
        cached = _BUNDLE_CACHE.get(key)
        if cached is not None:
            return cached
        bundle = _NeuralModelBundle(models_dir, key[1])
        _BUNDLE_CACHE[key] = bundle
        return bundle


def clear_neural_ocr_cache() -> None:
    """Release cached ONNX sessions (primarily for unit tests / memory benchmarks)."""
    with _BUNDLE_CACHE_LOCK:
        _BUNDLE_CACHE.clear()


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


def _get_mini_boxes(contour: np.ndarray) -> tuple[np.ndarray, float]:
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
    return box, float(min(rect[1]))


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
    det_h = max(32, int(round((padded_h * det_ratio) / 32.0) * 32))
    det_w = max(32, int(round((padded_w * det_ratio) / 32.0) * 32))

    resized = cv2.resize(work, (det_w, det_h), interpolation=cv2.INTER_LINEAR)
    norm = (resized.astype(np.float32) / 255.0 - 0.5) / 0.5
    det_input = norm.transpose((2, 0, 1))[np.newaxis, :]
    preds = det_session(det_input)
    prob_map = preds[0, 0]

    seg = (prob_map > _DET_THRESH).astype(np.uint8)
    mask = cv2.dilate(seg, np.ones((2, 2), dtype=np.uint8))
    outs = cv2.findContours(mask * 255, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    contours = outs[0] if len(outs) == 2 else outs[1]

    raw_boxes: list[np.ndarray] = []
    for cnt in contours[:_DET_MAX_CANDIDATES]:
        pts, sside = _get_mini_boxes(cnt)
        if sside < 3.0:
            continue
        score = _box_score_fast(prob_map, pts)
        if score < _DET_BOX_THRESH:
            continue
        poly = Polygon(pts)
        if poly.area <= 0.0 or poly.length <= 0.0:
            continue
        dist = poly.area * _DET_UNCLIP_RATIO / poly.length
        expanded = poly.buffer(dist, join_style="round")
        if expanded.is_empty or not hasattr(expanded, "exterior"):
            continue
        exp_coords = np.asarray(expanded.exterior.coords, dtype=np.float32).reshape(-1, 1, 2)
        box, sside2 = _get_mini_boxes(exp_coords)
        if sside2 < 5.0:
            continue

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
        flags=cv2.INTER_CUBIC,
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
            rs = (rs.transpose((2, 0, 1)) / 255.0 - 0.5) / 0.5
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

    for beg in range(0, len(items), _REC_BATCH_SIZE):
        end = min(len(items), beg + _REC_BATCH_SIZE)
        max_wh = max(
            base_w / float(img_h),
            max(wh_ratios[int(indices[p])] for p in range(beg, end)),
        )
        batch_w = max(base_w, int(math.ceil(img_h * max_wh)))
        batch = np.zeros((end - beg, img_c, img_h, batch_w), dtype=np.float32)
        resized_widths: list[int] = []

        for bi, pos in enumerate(range(beg, end)):
            crop = items[int(indices[pos])][0]
            ch, cw = crop.shape[:2]
            rw = min(batch_w, max(1, int(math.ceil(img_h * (cw / float(max(1, ch)))))))
            resized_widths.append(rw)
            rs = cv2.resize(crop, (rw, img_h), interpolation=cv2.INTER_LINEAR).astype(np.float32)
            rs = (rs.transpose((2, 0, 1)) / 255.0 - 0.5) / 0.5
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


class NeuralOCRBackend(OCRBackend):
    """Pure-offline desktop PP-OCRv6 ONNX backend with ``accurate`` and ``fast`` tiers."""

    needs_stroke_enhancement: bool = False
    preferred_dpi: int = 240
    max_image_dimension: int = 3840

    def __init__(
        self,
        model: str = DEFAULT_NEURAL_MODEL,
        *,
        models_dir: str | Path | None = None,
        adaptive_accurate_rescue: bool = True,
    ) -> None:
        self._tier = normalize_neural_model_tier(model)
        self._models_dir = resolve_bundled_models_dir(models_dir)
        self.adaptive_accurate_rescue = bool(adaptive_accurate_rescue)
        self._closed = False
        self._unavailable_reason = ""

    @property
    def name(self) -> str:
        return f"neural_{self._tier}"

    @property
    def model_tier(self) -> str:
        return self._tier

    def is_available(self) -> bool:
        if self._closed:
            return False
        if not has_bundled_neural_models(self._tier, self._models_dir):
            self._unavailable_reason = "本地离线 OCR 模型文件缺失"
            return False
        if not _has_inference_runtime():
            self._unavailable_reason = "本地离线推理运行时不可用"
            return False
        return True

    def unavailable_reason(self) -> str:
        if self.is_available():
            return ""
        return self._unavailable_reason or "本地离线 OCR 不可用"

    def available_languages(self) -> list[str]:
        if not self.is_available():
            return []
        return ["zh-Hans", "zh-Hant", "en-US"]

    def _max_det_side(self) -> int:
        return 1536 if self._tier == "accurate" else 1152

    def _maybe_rescue_low_conf_lines(
        self,
        lines_and_crops: list[tuple[OCRLine, np.ndarray, int, int]],
    ) -> None:
        """Upgrade low-confidence ``fast`` lines using bundled ``rec_accurate.onnx`` locally."""
        if (
            not self.adaptive_accurate_rescue
            or self._tier != "fast"
            or not lines_and_crops
            or not has_bundled_neural_models("accurate", self._models_dir)
        ):
            return

        candidates: list[tuple[OCRLine, tuple[np.ndarray, PixelBBox, int, int]]] = []
        for line, crop, pad_l, orig_w in lines_and_crops:
            conf = float(line.confidence)
            if _RESCUE_CONF_MIN <= conf < _RESCUE_CONF_MAX and len(line.text.strip()) >= 2:
                candidates.append((line, (crop, line.bbox, pad_l, orig_w)))

        if not (1 <= len(candidates) <= _RESCUE_MAX_LINES):
            return

        try:
            acc_bundle = _get_model_bundle(self._models_dir, "accurate")
            rescued = _run_rec_batch(
                acc_bundle.rec_session,
                acc_bundle.vocab,
                [it for _, it in candidates],
            )
        except Exception:
            return

        for (line, _), (new_txt, new_conf, new_words) in zip(candidates, rescued):
            if new_txt and new_conf > float(line.confidence) + _RESCUE_CONF_GAIN:
                line.text = new_txt
                line.confidence = round(new_conf, 4)
                line.words = new_words

    def _recognize_rgb_pass(
        self,
        bundle: _NeuralModelBundle,
        rgb: np.ndarray,
    ) -> tuple[
        list[OCRLine],
        list[tuple[OCRLine, np.ndarray, int, int]],
        int,
        list[str],
    ]:
        h, w = rgb.shape[:2]
        boxes, warnings = _detect_quad_boxes(
            bundle.det_session,
            rgb,
            max_side_len=self._max_det_side(),
        )
        if len(boxes) == 0:
            return [], [], 0, warnings

        crop_infos = [_crop_quad_box(rgb, box) for box in boxes]
        cls_out = _run_cls_batch(bundle.cls_session, [ci[0] for ci in crop_infos])
        est_orient = _estimate_page_orientation_from_cls(boxes, crop_infos, cls_out)

        rec_inputs: list[tuple[np.ndarray, PixelBBox, int, int]] = []
        for box, (_raw_crop, _was_v, pad_l, orig_w), (aligned_crop, _lbl, _pr) in zip(
            boxes, crop_infos, cls_out
        ):
            bbox = _quad_to_pixel_bbox(box, w, h)
            rec_inputs.append((aligned_crop, bbox, pad_l, orig_w))

        rec_out = _run_rec_batch(bundle.rec_session, bundle.vocab, rec_inputs)

        lines: list[OCRLine] = []
        line_crops: list[tuple[OCRLine, np.ndarray, int, int]] = []
        for (aligned_crop, bbox, pad_l, orig_w), (txt, conf, words) in zip(rec_inputs, rec_out):
            if not txt or conf < _TEXT_SCORE_THRESH:
                continue
            line_obj = OCRLine(
                text=txt,
                bbox=bbox,
                words=words,
                confidence=round(conf, 4),
            )
            lines.append(line_obj)
            line_crops.append((line_obj, aligned_crop, pad_l, orig_w))

        return lines, line_crops, est_orient, warnings

    def recognize(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        t0 = time.perf_counter()
        rgb, orig_w, orig_h = _to_rgb_array(image)
        if orig_w <= 0 or orig_h <= 0:
            return OCRPageResult(
                lines=[],
                image_width=orig_w,
                image_height=orig_h,
                language=lang_hint or "zh-Hans",
                backend_name=self.name,
                warnings=["输入图像尺寸无效（宽或高为 0）。"],
            )

        if not self.is_available():
            return OCRPageResult(
                lines=[],
                image_width=orig_w,
                image_height=orig_h,
                language=lang_hint or "zh-Hans",
                backend_name=self.name,
                warnings=[self.unavailable_reason()],
            )

        try:
            bundle = _get_model_bundle(self._models_dir, self._tier)
            lines, line_crops, est_orient, warnings = self._recognize_rgb_pass(bundle, rgb)
            final_w, final_h = orig_w, orig_h
            final_orient = 0

            if est_orient in (90, 180, 270):
                rot_rgb = _rotate_rgb_array_cw(rgb, est_orient)
                rot_lines, rot_crops, _rot_est, rot_warns = self._recognize_rgb_pass(
                    bundle, rot_rgb
                )
                score_orig = sum(len(ln.text) * float(ln.confidence) for ln in lines)
                score_rot = sum(len(ln.text) * float(ln.confidence) for ln in rot_lines)
                if rot_lines and score_rot >= score_orig * 0.75:
                    lines = rot_lines
                    line_crops = rot_crops
                    warnings = rot_warns
                    final_h, final_w = rot_rgb.shape[:2]
                    final_orient = est_orient

            self._maybe_rescue_low_conf_lines(line_crops)

            return OCRPageResult(
                lines=lines,
                image_width=final_w,
                image_height=final_h,
                language=lang_hint or "zh-Hans",
                angle_deg=0.0,
                orientation_deg=final_orient,
                backend_name=self.name,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                warnings=warnings,
            )
        except Exception as exc:
            logger.warning("NeuralOCRBackend failed: %s", exc)
            return OCRPageResult(
                lines=[],
                image_width=orig_w,
                image_height=orig_h,
                language=lang_hint or "zh-Hans",
                backend_name=self.name,
                elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                warnings=[f"本地离线 OCR 识别异常: {exc}"],
            )

    def recognize_batch(
        self,
        images: Sequence[Any],
        lang_hint: str = "zh-Hans",
    ) -> list[OCRPageResult]:
        """Recognize multiple images/zone-crops, pooling ``cls`` and ``rec`` batches across crops."""
        img_list = list(images)
        if not img_list:
            return []
        if len(img_list) == 1:
            return [self.recognize(img_list[0], lang_hint=lang_hint)]
        if not self.is_available():
            return [self.recognize(im, lang_hint=lang_hint) for im in img_list]

        t0 = time.perf_counter()
        try:
            bundle = _get_model_bundle(self._models_dir, self._tier)
        except Exception:
            return [self.recognize(im, lang_hint=lang_hint) for im in img_list]

        results: list[OCRPageResult | None] = [None] * len(img_list)
        det_records: list[
            tuple[
                int,
                np.ndarray,
                int,
                int,
                np.ndarray,
                list[tuple[np.ndarray, bool, int, int]],
                list[str],
            ]
        ] = []
        flat_crops: list[np.ndarray] = []
        slice_ranges: list[tuple[int, int]] = []

        for idx, im in enumerate(img_list):
            rgb, ow, oh = _to_rgb_array(im)
            if ow <= 0 or oh <= 0:
                results[idx] = OCRPageResult(
                    lines=[],
                    image_width=ow,
                    image_height=oh,
                    language=lang_hint or "zh-Hans",
                    backend_name=self.name,
                    warnings=["输入图像尺寸无效（宽或高为 0）。"],
                )
                continue
            boxes, warns = _detect_quad_boxes(
                bundle.det_session,
                rgb,
                max_side_len=self._max_det_side(),
            )
            if len(boxes) == 0:
                results[idx] = OCRPageResult(
                    lines=[],
                    image_width=ow,
                    image_height=oh,
                    language=lang_hint or "zh-Hans",
                    backend_name=self.name,
                    elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                    warnings=warns,
                )
                continue
            c_infos = [_crop_quad_box(rgb, b) for b in boxes]
            start_pos = len(flat_crops)
            flat_crops.extend(ci[0] for ci in c_infos)
            end_pos = len(flat_crops)
            det_records.append((idx, rgb, ow, oh, boxes, c_infos, warns))
            slice_ranges.append((start_pos, end_pos))

        if det_records:
            flat_cls = _run_cls_batch(bundle.cls_session, flat_crops)
            pooled_rec_in: list[tuple[np.ndarray, PixelBBox, int, int]] = []
            rec_slices: list[tuple[int, int, int, np.ndarray, int, int, list[str]]] = []

            for (idx, rgb, ow, oh, boxes, c_infos, warns), (s_beg, s_end) in zip(
                det_records, slice_ranges
            ):
                cls_sub = flat_cls[s_beg:s_end]
                est_orient = _estimate_page_orientation_from_cls(boxes, c_infos, cls_sub)
                if est_orient in (90, 180, 270):
                    # Rotated page: delegate to full upright 2-pass recognize()
                    results[idx] = self.recognize(rgb, lang_hint=lang_hint)
                    continue

                r_beg = len(pooled_rec_in)
                for box, (_raw_c, _was_v, pad_l, orig_w), (aligned_c, _lbl, _pr) in zip(
                    boxes, c_infos, cls_sub
                ):
                    bbox = _quad_to_pixel_bbox(box, ow, oh)
                    pooled_rec_in.append((aligned_c, bbox, pad_l, orig_w))
                r_end = len(pooled_rec_in)
                rec_slices.append((idx, r_beg, r_end, rgb, ow, oh, warns))

            if pooled_rec_in:
                pooled_rec_out = _run_rec_batch(
                    bundle.rec_session,
                    bundle.vocab,
                    pooled_rec_in,
                )
                all_rescue: list[tuple[OCRLine, np.ndarray, int, int]] = []
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)

                for idx, r_beg, r_end, _rgb, ow, oh, warns in rec_slices:
                    page_lines: list[OCRLine] = []
                    for (aligned_c, bbox, pad_l, orig_w), (txt, conf, words) in zip(
                        pooled_rec_in[r_beg:r_end],
                        pooled_rec_out[r_beg:r_end],
                    ):
                        if not txt or conf < _TEXT_SCORE_THRESH:
                            continue
                        ln = OCRLine(
                            text=txt,
                            bbox=bbox,
                            words=words,
                            confidence=round(conf, 4),
                        )
                        page_lines.append(ln)
                        all_rescue.append((ln, aligned_c, pad_l, orig_w))

                    results[idx] = OCRPageResult(
                        lines=page_lines,
                        image_width=ow,
                        image_height=oh,
                        language=lang_hint or "zh-Hans",
                        angle_deg=0.0,
                        orientation_deg=0,
                        backend_name=self.name,
                        elapsed_ms=elapsed_ms,
                        warnings=warns,
                    )

                if all_rescue:
                    self._maybe_rescue_low_conf_lines(all_rescue)

        return [
            r
            if r is not None
            else OCRPageResult(
                lines=[],
                image_width=0,
                image_height=0,
                language=lang_hint or "zh-Hans",
                backend_name=self.name,
            )
            for r in results
        ]

    def close(self) -> None:
        self._closed = True


__all__ = [
    "DEFAULT_NEURAL_MODEL",
    "NeuralOCRBackend",
    "VALID_NEURAL_MODELS",
    "clear_neural_ocr_cache",
    "has_bundled_neural_models",
    "normalize_neural_model_tier",
    "resolve_bundled_models_dir",
]
