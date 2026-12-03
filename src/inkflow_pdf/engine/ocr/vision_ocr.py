"""macOS Vision offline OCR backend for InkFlow PDF.

Key design guarantees:
- Lazy-imports ``objc``, ``Foundation``, and ``Vision`` so importing on Windows/Linux
  never raises ``ImportError`` and ``is_available()`` returns ``False`` cleanly.
- Wraps all PyObjC allocations in ``objc.autorelease_pool()`` to prevent memory bloat
  across multi-page batch conversions.
- Locks ``VNRecognizeTextRequestRevision3`` with ``VNRequestTextRecognitionLevelAccurate``
  (``0``), ``["zh-Hans", "zh-Hant", "en-US"]``, and ``setUsesLanguageCorrection_(True)``.
- Converts Vision bottom-left normalized ``[0, 1]`` boxes into top-left ``PixelBBox``
  sorted in top-to-bottom, left-to-right reading order.
- Computes word ``NSRange`` strictly in UTF-16 code units (``len(s.encode("utf-16-le")) // 2``)
  so astral CJK Extension B–G surrogate pairs (e.g. ``𠮷``) never trigger ``NSRangeException``.
"""

from __future__ import annotations

import contextlib
import io
import logging
import re
import sys
import threading
import time
from typing import Any

from PIL import Image

from .base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    OCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
    PixelBBox,
    _INTERNAL_CJK_SPACE_RE,
    _to_pil_image,
    rejoin_ocr_words,
)

logger = logging.getLogger(__name__)

_VISION_MAX_IMAGE_DIM = 3840
_VISION_DEFAULT_LANGUAGES: tuple[str, ...] = ("zh-Hans", "zh-Hant", "en-US")
_VISION_TOKEN_RE = re.compile(r"[A-Za-z0-9_@#%&+\-]+|\S")


def _pil_to_opaque_png_bytes(img: Image.Image) -> bytes:
    """Convert PIL Image to opaque RGB PNG bytes (compositing transparency onto white)."""
    if img.mode in ("RGBA", "LA", "PA") or (
        img.mode == "P" and "transparency" in img.info
    ):
        rgba = img.convert("RGBA")
        canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgb = Image.alpha_composite(canvas, rgba).convert("RGB")
    elif img.mode != "RGB":
        rgb = img.convert("RGB")
    else:
        rgb = img
    buf = io.BytesIO()
    rgb.save(buf, format="PNG")
    return buf.getvalue()


def _vision_bbox_to_pixel(raw_bbox: Any, img_w: int, img_h: int) -> PixelBBox:
    """Convert Vision bottom-left normalized ``[0, 1]`` rect to top-left ``PixelBBox``."""
    if hasattr(raw_bbox, "origin") and hasattr(raw_bbox, "size"):
        bx = float(raw_bbox.origin.x)
        by = float(raw_bbox.origin.y)
        bw = float(raw_bbox.size.width)
        bh = float(raw_bbox.size.height)
    elif isinstance(raw_bbox, (tuple, list)) and len(raw_bbox) == 2:
        bx = float(raw_bbox[0][0])
        by = float(raw_bbox[0][1])
        bw = float(raw_bbox[1][0])
        bh = float(raw_bbox[1][1])
    elif isinstance(raw_bbox, (tuple, list)) and len(raw_bbox) == 4:
        bx, by, bw, bh = (float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3]))
    else:
        raise TypeError(f"Unsupported Vision boundingBox type: {type(raw_bbox)!r}")

    fw = float(img_w)
    fh = float(img_h)
    x0 = max(0.0, min(fw, bx * fw))
    x1 = max(x0, min(fw, (bx + bw) * fw))
    y0 = max(0.0, min(fh, (1.0 - (by + bh)) * fh))
    y1 = max(y0, min(fh, (1.0 - by) * fh))
    return (x0, y0, x1, y1)


def _utf16_len(text: str) -> int:
    """Return length of ``text`` in UTF-16 code units (matches ``NSString.length()``)."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def _extract_word_tokens_with_utf16_ranges(text: str) -> list[tuple[str, int, int]]:
    """Return ``(token, utf16_location, utf16_length)`` pairs for non-whitespace tokens."""
    if not text:
        return []
    tokens: list[tuple[str, int, int]] = []
    py_pos = 0
    utf16_pos = 0
    for match in _VISION_TOKEN_RE.finditer(text):
        start, end = match.span()
        if start > py_pos:
            utf16_pos += _utf16_len(text[py_pos:start])
        tok = match.group(0)
        tok_u16_len = _utf16_len(tok)
        if tok_u16_len > 0:
            tokens.append((tok, utf16_pos, tok_u16_len))
        utf16_pos += tok_u16_len
        py_pos = end
    return tokens


def _sort_lines_reading_order(lines: list[OCRLine]) -> list[OCRLine]:
    """Sort OCR lines into visual top-to-bottom, left-to-right reading order."""
    if len(lines) <= 1:
        return lines

    # Initial top-to-bottom pass by vertical center
    by_y = sorted(lines, key=lambda ln: ((ln.bbox[1] + ln.bbox[3]) * 0.5, ln.bbox[0]))
    rows: list[list[OCRLine]] = []
    for ln in by_y:
        cy = (ln.bbox[1] + ln.bbox[3]) * 0.5
        lh = max(1.0, ln.bbox[3] - ln.bbox[1])
        placed = False
        for row in rows:
            rep = row[0]
            rep_cy = (rep.bbox[1] + rep.bbox[3]) * 0.5
            rep_h = max(1.0, rep.bbox[3] - rep.bbox[1])
            y_ov = min(ln.bbox[3], rep.bbox[3]) - max(ln.bbox[1], rep.bbox[1])
            min_h = min(lh, rep_h)
            if abs(cy - rep_cy) <= 0.45 * min_h or y_ov >= 0.45 * min_h:
                row.append(ln)
                placed = True
                break
        if not placed:
            rows.append([ln])

    rows.sort(key=lambda r: min(item.bbox[1] for item in r))
    ordered: list[OCRLine] = []
    for row in rows:
        row.sort(key=lambda item: (item.bbox[0], item.bbox[1]))
        ordered.extend(row)
    return ordered


class VisionOCRBackend(OCRBackend):
    """Offline OCR backend powered by macOS Apple Vision (``VNRecognizeTextRequest``)."""

    needs_stroke_enhancement: bool = False
    preferred_dpi: int = 250

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._available: bool = False
        self._available_langs: list[str] = []
        self._unavailable_reason: str = ""
        self._max_dim: int = _VISION_MAX_IMAGE_DIM
        self._frameworks: dict[str, Any] = {}
        self._closed: bool = False
        self._initialize()

    def _initialize(self) -> None:
        if sys.platform != "darwin":
            self._available = False
            self._available_langs = []
            self._unavailable_reason = DEFAULT_OCR_UNAVAILABLE_GUIDE
            return

        try:
            import Foundation
            import Vision
            import objc
        except Exception:
            self._available = False
            self._available_langs = []
            self._unavailable_reason = DEFAULT_OCR_UNAVAILABLE_GUIDE
            return

        self._frameworks = {
            "objc": objc,
            "Foundation": Foundation,
            "Vision": Vision,
        }

        pool_ctx = (
            objc.autorelease_pool()
            if hasattr(objc, "autorelease_pool")
            else contextlib.nullcontext()
        )
        langs: list[str] = []
        try:
            with pool_ctx:
                accurate_level = int(getattr(Vision, "VNRequestTextRecognitionLevelAccurate", 0))
                revision = int(getattr(Vision, "VNRecognizeTextRequestRevision3", 3))
                req_cls = Vision.VNRecognizeTextRequest
                if hasattr(req_cls, "supportedRecognitionLanguagesForTextRecognitionLevel_revision_error_"):
                    raw_res = req_cls.supportedRecognitionLanguagesForTextRecognitionLevel_revision_error_(
                        accurate_level, revision, None
                    )
                    raw_langs = raw_res[0] if isinstance(raw_res, tuple) else raw_res
                else:
                    req = req_cls.alloc().init()
                    if hasattr(req, "setRevision_"):
                        req.setRevision_(revision)
                    if hasattr(req, "setRecognitionLevel_"):
                        req.setRecognitionLevel_(accurate_level)
                    raw_res = req.supportedRecognitionLanguagesAndReturnError_(None)
                    raw_langs = raw_res[0] if isinstance(raw_res, tuple) else raw_res
                langs = [str(tag).strip() for tag in (raw_langs or []) if str(tag).strip()]
        except Exception as exc:
            logger.warning("Failed to enumerate macOS Vision OCR languages: %s", exc)
            self._available = False
            self._available_langs = []
            self._unavailable_reason = DEFAULT_OCR_UNAVAILABLE_GUIDE
            return

        self._available_langs = langs
        has_zh_hans = any(tag.lower().startswith("zh-hans") for tag in langs)
        if has_zh_hans:
            self._available = True
            self._unavailable_reason = ""
        else:
            self._available = False
            self._unavailable_reason = DEFAULT_OCR_UNAVAILABLE_GUIDE

    @property
    def name(self) -> str:
        return "vision"

    @property
    def max_image_dimension(self) -> int:
        return self._max_dim

    def is_available(self) -> bool:
        return self._available

    def available_languages(self) -> list[str]:
        return list(self._available_langs)

    def unavailable_reason(self) -> str:
        return self._unavailable_reason

    def recognize(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        t0 = time.perf_counter()
        pil_img = _to_pil_image(image)
        orig_w, orig_h = pil_img.size

        if orig_w <= 0 or orig_h <= 0:
            return OCRPageResult(
                lines=[],
                image_width=orig_w,
                image_height=orig_h,
                backend_name=self.name,
                warnings=["输入图像尺寸无效（宽或高为 0）。"],
            )

        with self._lock:
            if self._closed or not self._available:
                return OCRPageResult(
                    lines=[],
                    image_width=orig_w,
                    image_height=orig_h,
                    backend_name=self.name,
                    warnings=[self._unavailable_reason or DEFAULT_OCR_UNAVAILABLE_GUIDE],
                )

            objc = self._frameworks["objc"]
            Foundation = self._frameworks["Foundation"]
            Vision = self._frameworks["Vision"]

            warnings: list[str] = []
            work_img = pil_img
            if orig_w > self._max_dim or orig_h > self._max_dim:
                scale = min(self._max_dim / float(orig_w), self._max_dim / float(orig_h))
                new_w = max(1, int(round(orig_w * scale)))
                new_h = max(1, int(round(orig_h * scale)))
                work_img = pil_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                warnings.append(
                    f"OCR 图像超限 ({orig_w}x{orig_h})，已降采样至 {new_w}x{new_h} 后反算坐标。"
                )

            png_bytes = _pil_to_opaque_png_bytes(work_img)
            pool_ctx = (
                objc.autorelease_pool()
                if hasattr(objc, "autorelease_pool")
                else contextlib.nullcontext()
            )

            ocr_lines: list[OCRLine] = []
            with pool_ctx:
                ns_data = Foundation.NSData.dataWithBytes_length_(png_bytes, len(png_bytes))
                handler = Vision.VNImageRequestHandler.alloc().initWithData_orientation_options_(
                    ns_data, 1, {}
                )
                request = Vision.VNRecognizeTextRequest.alloc().init()
                revision = int(getattr(Vision, "VNRecognizeTextRequestRevision3", 3))
                accurate_level = int(getattr(Vision, "VNRequestTextRecognitionLevelAccurate", 0))
                request.setRevision_(revision)
                request.setRecognitionLevel_(accurate_level)
                request.setRecognitionLanguages_(list(_VISION_DEFAULT_LANGUAGES))
                request.setUsesLanguageCorrection_(True)

                perf_res = handler.performRequests_error_([request], None)
                ok = perf_res[0] if isinstance(perf_res, tuple) else bool(perf_res)
                err = perf_res[1] if isinstance(perf_res, tuple) and len(perf_res) > 1 else None
                if not ok or err is not None:
                    warnings.append(f"Vision OCR 识别失败：{err or 'unknown error'}")
                    return OCRPageResult(
                        lines=[],
                        image_width=orig_w,
                        image_height=orig_h,
                        language=lang_hint or "zh-Hans",
                        backend_name=self.name,
                        elapsed_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                        warnings=warnings,
                    )

                observations = request.results() or []
                for obs in observations:
                    cands = obs.topCandidates_(1)
                    if not cands:
                        continue
                    cand = cands[0]
                    raw_text = str(cand.string() or "")
                    if not raw_text.strip():
                        continue

                    try:
                        conf = max(0.0, min(1.0, float(cand.confidence())))
                    except Exception:
                        conf = 1.0

                    line_bbox = _vision_bbox_to_pixel(obs.boundingBox(), orig_w, orig_h)
                    tokens = _extract_word_tokens_with_utf16_ranges(raw_text)
                    total_u16 = max(1, _utf16_len(raw_text))
                    line_w_px = max(0.0, line_bbox[2] - line_bbox[0])

                    line_words: list[OCRWord] = []
                    for tok, u16_loc, u16_len in tokens:
                        word_bbox: PixelBBox | None = None
                        if hasattr(cand, "boundingBoxForRange_error_"):
                            ns_range = (
                                Foundation.NSMakeRange(u16_loc, u16_len)
                                if hasattr(Foundation, "NSMakeRange")
                                else (u16_loc, u16_len)
                            )
                            try:
                                range_res = cand.boundingBoxForRange_error_(ns_range, None)
                                rect_obs = (
                                    range_res[0]
                                    if isinstance(range_res, tuple)
                                    else range_res
                                )
                                if rect_obs is not None:
                                    raw_wb = (
                                        rect_obs.boundingBox()
                                        if hasattr(rect_obs, "boundingBox")
                                        else rect_obs
                                    )
                                    word_bbox = _vision_bbox_to_pixel(raw_wb, orig_w, orig_h)
                            except Exception:
                                word_bbox = None

                        if word_bbox is None:
                            wx0 = line_bbox[0] + line_w_px * (u16_loc / float(total_u16))
                            wx1 = line_bbox[0] + line_w_px * ((u16_loc + u16_len) / float(total_u16))
                            word_bbox = (wx0, line_bbox[1], max(wx0, wx1), line_bbox[3])

                        line_words.append(OCRWord(text=tok, bbox=word_bbox, confidence=conf))

                    if line_words:
                        line_text = rejoin_ocr_words(line_words)
                    else:
                        line_text = _INTERNAL_CJK_SPACE_RE.sub("", raw_text.strip())

                    if line_text.strip():
                        ocr_lines.append(
                            OCRLine(
                                text=line_text,
                                bbox=line_bbox,
                                words=line_words,
                                confidence=conf,
                            )
                        )

            sorted_lines = _sort_lines_reading_order(ocr_lines)
            resolved_lang = (
                lang_hint
                if lang_hint and any(t.lower() == lang_hint.lower() for t in self._available_langs)
                else "zh-Hans"
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return OCRPageResult(
                lines=sorted_lines,
                image_width=orig_w,
                image_height=orig_h,
                language=resolved_lang,
                backend_name=self.name,
                elapsed_ms=round(elapsed_ms, 2),
                warnings=warnings,
            )

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._frameworks.clear()
