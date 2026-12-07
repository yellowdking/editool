"""NeuralOCRBackend coordinator with 4-way page orientation recovery and accurate rescue."""

from __future__ import annotations

from pathlib import Path

import time

from typing import Any, Sequence

import numpy as np

from inkflow_pdf.engine.ocr.base import (
    OCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
    PixelBBox,
)

from .neural_runtime import (
    DEFAULT_NEURAL_MODEL,
    _NeuralModelBundle,
    _RESCUE_CONF_GAIN,
    _RESCUE_CONF_MAX,
    _RESCUE_CONF_MIN,
    _RESCUE_MAX_LINES,
    _TEXT_SCORE_THRESH,
    _get_model_bundle,
    _has_inference_runtime,
    has_bundled_neural_models,
    logger,
    normalize_neural_model_tier,
    resolve_bundled_models_dir,
)
from .neural_ops import (
    _crop_quad_box,
    _detect_quad_boxes,
    _estimate_page_orientation_from_cls,
    _quad_to_pixel_bbox,
    _rotate_rgb_array_cw,
    _run_cls_batch,
    _run_rec_batch,
    _to_rgb_array,
)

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
