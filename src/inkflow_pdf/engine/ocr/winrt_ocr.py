"""Windows WinRT offline OCR backend for InkFlow PDF.

Hard constraints implemented:
- Single-threaded singleton reusing one asyncio.Runner() and per-language OcrEngine cache.
- Mandatory 4-channel BGRA8 + BitmapAlphaMode.PREMULTIPLIED SoftwareBitmap conversion.
- OcrEngine.max_image_dimension clamping (fallback 2500px) with 1/scale bbox back-projection.
- Multi-tier language fallback: lang_hint -> zh-Hans* -> zh* -> en* -> user profile -> NullOCRBackend.
- Word-level rejoining by gap & CJK/ASCII character class to eliminate WinRT CJK fake spaces.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import logging
import re
import threading
import time
from typing import Any

from PIL import Image

from .base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    NullOCRBackend,
    OCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
)

logger = logging.getLogger(__name__)

_FALLBACK_MAX_IMAGE_DIM = 2500
_OPENING_PUNCT = set("([{（【《「『“‘〈〔〖")
_CLOSING_PUNCT = set(")]}）】》」』”’〉〕〗.,;:!?，。；：！？、%‰℃°")
_CJK_EXTRA_PUNCT = set("‘’“”—…·—–")

# Matches spaces directly between two CJK/fullwidth characters inside a single token
_INTERNAL_CJK_SPACE_RE = re.compile(
    r"(?<=[\u3000-\u303F\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF\U00020000-\U000323AF])"
    r"[ \t]+"
    r"(?=[\u3000-\u303F\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFF00-\uFFEF\U00020000-\U000323AF])"
)


def _is_cjk_or_fullwidth(ch: str) -> bool:
    """Return True for CJK ideographs (including Ext B-G), kana, and CJK/fullwidth punctuation."""
    if not ch:
        return False
    cp = ord(ch)
    if (
        0x3000 <= cp <= 0x303F  # CJK symbols and punctuation
        or 0x3040 <= cp <= 0x31FF  # Hiragana, Katakana, Bopomofo
        or 0x3400 <= cp <= 0x4DBF  # CJK Extension A
        or 0x4E00 <= cp <= 0x9FFF  # CJK Unified Ideographs
        or 0xF900 <= cp <= 0xFAFF  # CJK Compatibility Ideographs
        or 0xFE30 <= cp <= 0xFE4F  # CJK Compatibility Forms
        or 0xFF00 <= cp <= 0xFFEF  # Halfwidth and Fullwidth Forms
        or 0x20000 <= cp <= 0x323AF  # CJK Extensions B-G (covers 𠮷 and 𠀀)
    ):
        return True
    return ch in _CJK_EXTRA_PUNCT


def _is_ascii_word_char(ch: str) -> bool:
    return bool(ch) and ch.isascii() and (ch.isalnum() or ch in "_@#%&+")


def rejoin_ocr_words(words: list[OCRWord]) -> str:
    """Reconstruct clean line text from WinRT OCRWord tokens without CJK fake spaces."""
    if not words:
        return ""

    ordered = sorted(words, key=lambda w: (w.bbox[0], w.bbox[1]))
    parts: list[str] = []
    prev_word: OCRWord | None = None
    prev_text = ""

    for word in ordered:
        token = _INTERNAL_CJK_SPACE_RE.sub("", word.text.strip())
        if not token:
            continue

        if prev_word is None:
            parts.append(token)
            prev_word = word
            prev_text = token
            continue

        prev_ch = prev_text[-1]
        curr_ch = token[0]
        prev_h = max(prev_word.bbox[3] - prev_word.bbox[1], 1.0)
        curr_h = max(word.bbox[3] - word.bbox[1], 1.0)
        char_h = max(prev_h, curr_h, 1.0)
        gap = word.bbox[0] - prev_word.bbox[2]

        prev_cjk = _is_cjk_or_fullwidth(prev_ch)
        curr_cjk = _is_cjk_or_fullwidth(curr_ch)

        need_space = False
        if prev_cjk and curr_cjk:
            # Never insert spaces between adjacent Chinese characters unless there is a wide column gap.
            need_space = gap > char_h * 1.8
        elif prev_ch in _OPENING_PUNCT or curr_ch in _CLOSING_PUNCT:
            need_space = gap > char_h * 1.6
        elif prev_cjk or curr_cjk:
            # Mixed CJK + Latin/digits (e.g. "2026年", "第1章", "PDF文档"): keep compact unless clearly separated.
            need_space = gap > char_h * 0.95
        elif _is_ascii_word_char(prev_ch) and _is_ascii_word_char(curr_ch):
            # Two Latin/ASCII words separated by WinRT tokenizer.
            need_space = True
        elif prev_ch in ",.;:!?)" and _is_ascii_word_char(curr_ch):
            need_space = gap > char_h * 0.1
        else:
            need_space = gap > char_h * 0.35

        if need_space:
            parts.append(" ")
        parts.append(token)
        prev_word = word
        prev_text = token

    return "".join(parts)


def _to_pil_image(image: Any) -> Image.Image:
    """Normalize PIL.Image, numpy ndarray, or raw encoded image bytes into a PIL Image."""
    if isinstance(image, Image.Image):
        return image
    if isinstance(image, (bytes, bytearray, memoryview)):
        return Image.open(io.BytesIO(bytes(image)))
    if hasattr(image, "shape") and hasattr(image, "dtype"):
        import numpy as np

        arr = np.asarray(image)
        if arr.dtype != np.uint8:
            arr = np.clip(arr, 0, 255).astype(np.uint8)
        return Image.fromarray(arr)
    raise TypeError(f"Unsupported image type for OCR: {type(image)!r}")


def _pil_to_bgra8_premultiplied_bytes(img: Image.Image) -> tuple[bytes, int, int]:
    """Convert PIL Image to packed 4-channel BGRA8 premultiplied bytes on white canvas."""
    rgba = img.convert("RGBA")
    # Composite onto opaque white so alpha == 255 everywhere (trivially premultiplied and clean for OCR).
    if rgba.getextrema()[3][0] < 255:
        canvas = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        rgba = Image.alpha_composite(canvas, rgba)
    width, height = rgba.size
    try:
        bgra_bytes = rgba.tobytes("raw", "BGRA")
    except Exception:
        r, g, b, a = rgba.split()
        bgra_bytes = Image.merge("RGBA", (b, g, r, a)).tobytes()
    return bgra_bytes, width, height


class WinRTOCRBackend(OCRBackend):
    """Single-threaded offline OCR backend powered by Windows.Media.Ocr."""

    needs_stroke_enhancement: bool = True
    preferred_dpi: int = 300

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runner: asyncio.Runner | None = None
        self._fallback_executor: ThreadPoolExecutor | None = None
        self._fallback_runner: asyncio.Runner | None = None
        self._engines: dict[str, Any] = {}
        self._available_langs: list[str] = []
        self._max_dim: int = _FALLBACK_MAX_IMAGE_DIM
        self._available: bool = False
        self._unavailable_reason: str = ""
        self._winrt_modules: dict[str, Any] = {}
        self._closed: bool = False
        self._initialize()

    def _initialize(self) -> None:
        try:
            from winrt.windows.globalization import Language
            from winrt.windows.graphics.imaging import (
                BitmapAlphaMode,
                BitmapPixelFormat,
                SoftwareBitmap,
            )
            from winrt.windows.media.ocr import OcrEngine
            from winrt.windows.storage.streams import DataWriter
        except Exception as exc:
            self._available = False
            self._unavailable_reason = (
                f"当前环境未安装或无法加载 Windows WinRT OCR 运行时组件（{exc}）。"
                f"{DEFAULT_OCR_UNAVAILABLE_GUIDE}"
            )
            return

        self._winrt_modules = {
            "Language": Language,
            "BitmapAlphaMode": BitmapAlphaMode,
            "BitmapPixelFormat": BitmapPixelFormat,
            "SoftwareBitmap": SoftwareBitmap,
            "OcrEngine": OcrEngine,
            "DataWriter": DataWriter,
        }

        try:
            raw_max = int(getattr(OcrEngine, "max_image_dimension", _FALLBACK_MAX_IMAGE_DIM))
            if raw_max > 0:
                self._max_dim = raw_max
        except Exception:
            self._max_dim = _FALLBACK_MAX_IMAGE_DIM

        langs: list[str] = []
        try:
            for lang_obj in OcrEngine.available_recognizer_languages:
                tag = str(getattr(lang_obj, "language_tag", "") or "").strip()
                if not tag:
                    continue
                try:
                    if OcrEngine.is_language_supported(lang_obj):
                        langs.append(tag)
                except Exception:
                    langs.append(tag)
        except Exception as exc:
            logger.warning("Failed to enumerate WinRT OCR languages: %s", exc)

        self._available_langs = langs

        # Verify at least one engine can be created (language list or user profile fallback).
        probe_engine, _ = self._resolve_engine("zh-Hans")
        if probe_engine is not None:
            self._available = True
            self._unavailable_reason = ""
        else:
            self._available = False
            self._unavailable_reason = DEFAULT_OCR_UNAVAILABLE_GUIDE

    @property
    def name(self) -> str:
        return "winrt"

    @property
    def max_image_dimension(self) -> int:
        return self._max_dim

    def is_available(self) -> bool:
        return self._available

    def available_languages(self) -> list[str]:
        return list(self._available_langs)

    def unavailable_reason(self) -> str:
        return self._unavailable_reason

    def _try_create_engine_for_tag(self, tag: str) -> Any | None:
        if tag in self._engines:
            return self._engines[tag]
        Language = self._winrt_modules.get("Language")
        OcrEngine = self._winrt_modules.get("OcrEngine")
        if Language is None or OcrEngine is None:
            return None
        try:
            lang_obj = Language(tag)
            if not OcrEngine.is_language_supported(lang_obj):
                return None
            engine = OcrEngine.try_create_from_language(lang_obj)
            if engine is not None:
                self._engines[tag] = engine
                return engine
        except Exception:
            return None
        return None

    def _resolve_engine(self, lang_hint: str) -> tuple[Any | None, str]:
        """Multi-tier language resolution: lang_hint -> zh-Hans* -> zh* -> en* -> any -> user profile."""
        OcrEngine = self._winrt_modules.get("OcrEngine")
        if OcrEngine is None:
            return None, ""

        candidates: list[str] = []
        hint = (lang_hint or "").strip()
        hint_lower = hint.lower()

        # 1. Exact or prefix matches against enumerated available languages for lang_hint
        if hint:
            for tag in self._available_langs:
                if tag.lower() == hint_lower:
                    candidates.append(tag)
            for tag in self._available_langs:
                if tag.lower().startswith(hint_lower) and tag not in candidates:
                    candidates.append(tag)
            if hint not in candidates:
                candidates.append(hint)

        # 2. zh-Hans*
        for tag in self._available_langs:
            if tag.lower().startswith("zh-hans") and tag not in candidates:
                candidates.append(tag)
        for fallback_tag in ("zh-Hans-CN", "zh-Hans"):
            if fallback_tag not in candidates:
                candidates.append(fallback_tag)

        # 3. zh*
        for tag in self._available_langs:
            if tag.lower().startswith("zh") and tag not in candidates:
                candidates.append(tag)

        # 4. en*
        for tag in self._available_langs:
            if tag.lower().startswith("en") and tag not in candidates:
                candidates.append(tag)
        if "en-US" not in candidates:
            candidates.append("en-US")

        # 5. Any remaining installed language
        for tag in self._available_langs:
            if tag not in candidates:
                candidates.append(tag)

        for tag in candidates:
            engine = self._try_create_engine_for_tag(tag)
            if engine is not None:
                resolved_tag = tag
                try:
                    rec_lang = getattr(engine, "recognizer_language", None)
                    if rec_lang is not None and getattr(rec_lang, "language_tag", None):
                        resolved_tag = str(rec_lang.language_tag)
                except Exception:
                    pass
                return engine, resolved_tag

        # 6. User profile languages fallback
        cache_key = "__user_profile__"
        if cache_key in self._engines:
            eng = self._engines[cache_key]
            rec_tag = ""
            try:
                rec_tag = str(eng.recognizer_language.language_tag)
            except Exception:
                pass
            return eng, rec_tag

        try:
            engine = OcrEngine.try_create_from_user_profile_languages()
            if engine is not None:
                self._engines[cache_key] = engine
                rec_tag = ""
                try:
                    rec_tag = str(engine.recognizer_language.language_tag)
                except Exception:
                    pass
                return engine, rec_tag
        except Exception:
            pass

        return None, ""

    def _run_coro(self, coro: Any) -> Any:
        """Execute WinRT coroutine using the persistent single-threaded asyncio.Runner."""
        # Check if caller is already inside a running asyncio event loop
        try:
            asyncio.get_running_loop()
            in_running_loop = True
        except RuntimeError:
            in_running_loop = False

        if not in_running_loop:
            if self._runner is None:
                self._runner = asyncio.Runner()
            return self._runner.run(coro)

        # Safe bridge when invoked from an existing event loop: reuse a dedicated single thread
        if self._fallback_executor is None:
            self._fallback_executor = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="inkflow-winrt-ocr"
            )

        def _exec_in_worker() -> Any:
            if self._fallback_runner is None:
                self._fallback_runner = asyncio.Runner()
            return self._fallback_runner.run(coro)

        return self._fallback_executor.submit(_exec_in_worker).result()

    def _create_software_bitmap(self, bgra_bytes: bytes, width: int, height: int) -> Any:
        BitmapAlphaMode = self._winrt_modules["BitmapAlphaMode"]
        BitmapPixelFormat = self._winrt_modules["BitmapPixelFormat"]
        SoftwareBitmap = self._winrt_modules["SoftwareBitmap"]
        DataWriter = self._winrt_modules["DataWriter"]

        writer = DataWriter()
        writer.write_bytes(bgra_bytes)
        ibuf = writer.detach_buffer()

        # Construct explicit BGRA8 + PREMULTIPLIED SoftwareBitmap (compatible across PyWinRT versions).
        try:
            bmp = SoftwareBitmap(
                BitmapPixelFormat.BGRA8,
                width,
                height,
                BitmapAlphaMode.PREMULTIPLIED,
            )
            bmp.copy_from_buffer(ibuf)
            return bmp
        except Exception:
            return SoftwareBitmap.create_copy_from_buffer(
                ibuf,
                BitmapPixelFormat.BGRA8,
                width,
                height,
                BitmapAlphaMode.PREMULTIPLIED,
            )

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

            engine, resolved_lang = self._resolve_engine(lang_hint)
            if engine is None:
                return OCRPageResult(
                    lines=[],
                    image_width=orig_w,
                    image_height=orig_h,
                    backend_name=self.name,
                    warnings=[self._unavailable_reason or DEFAULT_OCR_UNAVAILABLE_GUIDE],
                )

            warnings: list[str] = []
            work_img = pil_img
            scale = 1.0
            if orig_w > self._max_dim or orig_h > self._max_dim:
                scale = min(self._max_dim / float(orig_w), self._max_dim / float(orig_h))
                new_w = max(1, int(round(orig_w * scale)))
                new_h = max(1, int(round(orig_h * scale)))
                work_img = pil_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                warnings.append(
                    f"OCR 图像超限 ({orig_w}x{orig_h})，已降采样至 {new_w}x{new_h} 后反算坐标。"
                )

            bgra_bytes, work_w, work_h = _pil_to_bgra8_premultiplied_bytes(work_img)
            inv_sx = orig_w / float(work_w)
            inv_sy = orig_h / float(work_h)

            bmp = self._create_software_bitmap(bgra_bytes, work_w, work_h)
            try:
                async def _do_ocr() -> Any:
                    return await engine.recognize_async(bmp)

                raw_result = self._run_coro(_do_ocr())
            finally:
                try:
                    bmp.close()
                except Exception:
                    pass

            ocr_lines: list[OCRLine] = []
            raw_lines = getattr(raw_result, "lines", None) or []
            for raw_line in raw_lines:
                line_words: list[OCRWord] = []
                raw_words = getattr(raw_line, "words", None) or []
                for rw in raw_words:
                    w_text = str(getattr(rw, "text", "") or "")
                    rect = getattr(rw, "bounding_rect", None)
                    if rect is None:
                        continue
                    x0 = float(rect.x) * inv_sx
                    y0 = float(rect.y) * inv_sy
                    x1 = float(rect.x + rect.width) * inv_sx
                    y1 = float(rect.y + rect.height) * inv_sy
                    line_words.append(
                        OCRWord(text=w_text, bbox=(x0, y0, x1, y1), confidence=1.0)
                    )

                if line_words:
                    lx0 = min(w.bbox[0] for w in line_words)
                    ly0 = min(w.bbox[1] for w in line_words)
                    lx1 = max(w.bbox[2] for w in line_words)
                    ly1 = max(w.bbox[3] for w in line_words)
                    line_text = rejoin_ocr_words(line_words)
                else:
                    fallback_text = _INTERNAL_CJK_SPACE_RE.sub(
                        "", str(getattr(raw_line, "text", "") or "").strip()
                    )
                    if not fallback_text:
                        continue
                    lx0, ly0, lx1, ly1 = 0.0, 0.0, float(orig_w), float(orig_h)
                    line_text = fallback_text

                if line_text.strip():
                    ocr_lines.append(
                        OCRLine(
                            text=line_text,
                            bbox=(lx0, ly0, lx1, ly1),
                            words=line_words,
                            confidence=1.0,
                        )
                    )

            angle = 0.0
            raw_angle = getattr(raw_result, "text_angle", None)
            if raw_angle is not None:
                try:
                    angle = float(raw_angle)
                except Exception:
                    angle = 0.0

            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return OCRPageResult(
                lines=ocr_lines,
                image_width=orig_w,
                image_height=orig_h,
                language=resolved_lang,
                angle_deg=angle,
                backend_name=self.name,
                elapsed_ms=round(elapsed_ms, 2),
                warnings=warnings,
            )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._engines.clear()
            if self._runner is not None:
                try:
                    self._runner.close()
                except Exception:
                    pass
                self._runner = None
            if self._fallback_executor is not None:
                try:
                    if self._fallback_runner is not None:
                        self._fallback_executor.submit(self._fallback_runner.close).result(timeout=2.0)
                except Exception:
                    pass
                try:
                    self._fallback_executor.shutdown(wait=False)
                except Exception:
                    pass
                self._fallback_executor = None
                self._fallback_runner = None


_DEFAULT_BACKEND_LOCK = threading.Lock()
_DEFAULT_BACKEND_INSTANCE: OCRBackend | None = None


def get_default_ocr_backend() -> OCRBackend:
    """Return process-wide singleton offline OCR backend (WinRT or NullOCRBackend fallback)."""
    global _DEFAULT_BACKEND_INSTANCE
    with _DEFAULT_BACKEND_LOCK:
        if _DEFAULT_BACKEND_INSTANCE is not None:
            return _DEFAULT_BACKEND_INSTANCE

        winrt_backend = WinRTOCRBackend()
        if winrt_backend.is_available():
            _DEFAULT_BACKEND_INSTANCE = winrt_backend
        else:
            reason = winrt_backend.unavailable_reason()
            winrt_backend.close()
            _DEFAULT_BACKEND_INSTANCE = NullOCRBackend(reason=reason)
        return _DEFAULT_BACKEND_INSTANCE


def reset_default_ocr_backend() -> None:
    """Close and clear the cached singleton OCR backend (useful for tests/shutdown)."""
    global _DEFAULT_BACKEND_INSTANCE
    with _DEFAULT_BACKEND_LOCK:
        if _DEFAULT_BACKEND_INSTANCE is not None:
            try:
                _DEFAULT_BACKEND_INSTANCE.close()
            except Exception:
                pass
            _DEFAULT_BACKEND_INSTANCE = None
