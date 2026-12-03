"""Frozen abstract OCR contracts and null fallback implementation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Sequence

# (x0, y0, x1, y1) in input image pixel coordinates, top-left origin
PixelBBox = tuple[float, float, float, float]

DEFAULT_OCR_UNAVAILABLE_GUIDE = (
    "未检测到可用的 Windows 离线 OCR 语言包，扫描页将保留为高清内嵌图片。"
    "如需开启离线文字识别，请打开 Windows「设置 → 时间和语言 → 语言和区域」，"
    "添加或修复「中文(简体，中国)」或「英语(美国)」语言包后重试。"
)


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
