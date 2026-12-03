"""Frozen abstract OCR contracts and null fallback implementation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import io
import re
from typing import Any, Sequence

from PIL import Image

# (x0, y0, x1, y1) in input image pixel coordinates, top-left origin
PixelBBox = tuple[float, float, float, float]

DEFAULT_OCR_UNAVAILABLE_GUIDE = "离线识别不可用，已保留原页图像"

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
    """Reconstruct clean line text from OCRWord tokens without CJK fake spaces."""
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
            # Two Latin/ASCII words separated by OCR tokenizer.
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


@dataclass
class OCRWord:
    """Single recognized word token in input-image pixel coordinates."""

    text: str
    bbox: PixelBBox
    confidence: float = 1.0


@dataclass
class OCRLine:
    """Single recognized text line with CJK-rejoined text and constituent words."""

    text: str
    bbox: PixelBBox
    words: list[OCRWord] = field(default_factory=list)
    confidence: float = 1.0


@dataclass
class OCRPageResult:
    """Structured OCR output for a single page image."""

    lines: list[OCRLine] = field(default_factory=list)
    image_width: int = 0
    image_height: int = 0
    language: str = ""
    angle_deg: float = 0.0
    backend_name: str = ""
    elapsed_ms: float = 0.0
    warnings: list[str] = field(default_factory=list)
    orientation_deg: int = 0

    @property
    def full_text(self) -> str:
        return "\n".join(line.text for line in self.lines if line.text)

    @property
    def is_empty(self) -> bool:
        return not any(line.text.strip() for line in self.lines)


@dataclass
class OCRHubProbeResult:
    """Connectivity and authentication probe result for an OCR Hub endpoint."""

    ok: bool
    latency_ms: int = 0
    message: str = ""
    version: str = ""


class OCRBackend(ABC):
    """Abstract interface for OCR backends."""

    needs_stroke_enhancement: bool = False
    preferred_dpi: int = 300
    max_image_dimension: int = 3600

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable identifier of the OCR backend."""

    @abstractmethod
    def is_available(self) -> bool:
        """Return True if at least one OCR recognition language is usable."""

    @abstractmethod
    def available_languages(self) -> list[str]:
        """Return BCP-47 language tags available on this machine."""

    @abstractmethod
    def unavailable_reason(self) -> str:
        """Return user-facing guidance if backend is unavailable, else empty string."""

    @abstractmethod
    def recognize(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        """Run OCR on a PIL Image, numpy ndarray, or encoded image bytes."""

    def recognize_batch(
        self,
        images: Sequence[Any],
        lang_hint: str = "zh-Hans",
    ) -> list[OCRPageResult]:
        """Run OCR on a sequence of images, defaulting to sequential ``recognize`` calls."""
        return [self.recognize(img, lang_hint=lang_hint) for img in images]

    def close(self) -> None:
        """Release any long-lived runtime resources (safe to call multiple times)."""
        return None


class NullOCRBackend(OCRBackend):
    """Graceful fallback backend when Windows OCR runtime or language packs are missing."""

    def __init__(self, reason: str = DEFAULT_OCR_UNAVAILABLE_GUIDE) -> None:
        self._reason = reason or DEFAULT_OCR_UNAVAILABLE_GUIDE

    @property
    def name(self) -> str:
        return "null"

    def is_available(self) -> bool:
        return False

    def available_languages(self) -> list[str]:
        return []

    def unavailable_reason(self) -> str:
        return self._reason

    def recognize(self, image: Any, lang_hint: str = "zh-Hans") -> OCRPageResult:
        width = 0
        height = 0
        if hasattr(image, "size") and isinstance(image.size, tuple) and len(image.size) == 2:
            width, height = int(image.size[0]), int(image.size[1])
        elif hasattr(image, "shape") and len(image.shape) >= 2:
            height, width = int(image.shape[0]), int(image.shape[1])
        return OCRPageResult(
            lines=[],
            image_width=width,
            image_height=height,
            language="",
            backend_name=self.name,
            warnings=[self._reason],
        )
