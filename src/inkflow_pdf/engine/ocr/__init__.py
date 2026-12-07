"""Pure-offline OCR subsystem for EdiTool (bundled PP-OCRv6 neural engine + Vision/WinRT)."""

from __future__ import annotations

import sys
import threading
from typing import Any

from .base import (
    DEFAULT_OCR_UNAVAILABLE_GUIDE,
    NullOCRBackend,
    OCRBackend,
    OCRLine,
    OCRPageResult,
    OCRWord,
)

__all__ = [
    "DEFAULT_NEURAL_MODEL",
    "NeuralOCRBackend",
    "NullOCRBackend",
    "OCRBackend",
    "OCRLine",
    "OCRPageResult",
    "OCRWord",
    "VALID_NEURAL_MODELS",
    "VisionOCRBackend",
    "WinRTOCRBackend",
    "clear_neural_ocr_cache",
    "get_default_ocr_backend",
    "get_system_ocr_backend",
    "has_bundled_neural_models",
    "normalize_neural_model_tier",
    "rebuild_ocr_page",
    "reset_default_ocr_backend",
    "resolve_ocr_backend",
]

_DEFAULT_BACKEND_LOCK = threading.Lock()
_DEFAULT_BACKEND_INSTANCE: OCRBackend | None = None
_SYSTEM_BACKEND_INSTANCE: OCRBackend | None = None
_NEURAL_BACKENDS: dict[str, OCRBackend] = {}


def get_system_ocr_backend() -> OCRBackend:
    """Return process-wide singleton OS-native offline OCR backend (Vision or WinRT)."""
    global _SYSTEM_BACKEND_INSTANCE
    with _DEFAULT_BACKEND_LOCK:
        if _SYSTEM_BACKEND_INSTANCE is not None:
            return _SYSTEM_BACKEND_INSTANCE

        candidate: OCRBackend | None = None
        if sys.platform == "darwin":
            from .vision_ocr import VisionOCRBackend

            candidate = VisionOCRBackend()
        elif sys.platform == "win32":
            from .winrt_ocr import WinRTOCRBackend

            candidate = WinRTOCRBackend()

        if candidate is not None:
            if candidate.is_available():
                _SYSTEM_BACKEND_INSTANCE = candidate
            else:
                reason = candidate.unavailable_reason()
                candidate.close()
                _SYSTEM_BACKEND_INSTANCE = NullOCRBackend(reason=reason)
        else:
            _SYSTEM_BACKEND_INSTANCE = NullOCRBackend(reason=DEFAULT_OCR_UNAVAILABLE_GUIDE)
        return _SYSTEM_BACKEND_INSTANCE


def _get_cached_neural_backend(tier: str = "accurate") -> OCRBackend | None:
    from .neural_ocr import NeuralOCRBackend, normalize_neural_model_tier

    norm = normalize_neural_model_tier(tier)
    with _DEFAULT_BACKEND_LOCK:
        cached = _NEURAL_BACKENDS.get(norm)
        if cached is not None and cached.is_available():
            return cached
        candidate = NeuralOCRBackend(model=norm)
        if candidate.is_available():
            _NEURAL_BACKENDS[norm] = candidate
            return candidate
        candidate.close()
        return None


def get_default_ocr_backend() -> OCRBackend:
    """Return process-wide default offline OCR backend (bundled Neural accurate -> OS native)."""
    global _DEFAULT_BACKEND_INSTANCE
    with _DEFAULT_BACKEND_LOCK:
        if _DEFAULT_BACKEND_INSTANCE is not None:
            return _DEFAULT_BACKEND_INSTANCE

    neural = _get_cached_neural_backend("accurate")
    if neural is not None:
        with _DEFAULT_BACKEND_LOCK:
            _DEFAULT_BACKEND_INSTANCE = neural
            return _DEFAULT_BACKEND_INSTANCE

    sys_backend = get_system_ocr_backend()
    with _DEFAULT_BACKEND_LOCK:
        _DEFAULT_BACKEND_INSTANCE = sys_backend
        return _DEFAULT_BACKEND_INSTANCE


def resolve_ocr_backend(
    options: Any = None,
    *,
    cancel_event: threading.Event | None = None,
    fallback_factory: Any = None,
) -> OCRBackend:
    """Resolve the active local offline OCR backend for ``ConvertOptions``."""
    _ = cancel_event
    if callable(fallback_factory) and fallback_factory is not get_default_ocr_backend:
        return fallback_factory()

    raw_provider = getattr(options, "ocr_provider", "neural") if options is not None else "neural"
    prov_val = str(getattr(raw_provider, "value", raw_provider) or "neural").strip().lower()

    raw_model = (
        getattr(options, "ocr_model", None)
        if options is not None
        else None
    ) or "accurate"
    model_val = str(raw_model).strip().lower()

    # Check modular OCR provider registry for custom registered backends first
    from inkflow_pdf.engine.registry import get_ocr_provider_factory

    for candidate_key in (prov_val, model_val):
        custom_ocr_factory = get_ocr_provider_factory(candidate_key)
        if custom_ocr_factory is not None:
            custom_backend = custom_ocr_factory(options)
            if custom_backend is not None and custom_backend.is_available():
                return custom_backend

    if prov_val in ("local", "system", "winrt", "vision") or model_val in ("local", "system"):
        return get_system_ocr_backend()

    tier = "fast" if model_val == "fast" else "accurate"
    neural = _get_cached_neural_backend(tier)
    if neural is not None:
        return neural
    if callable(fallback_factory):
        return fallback_factory()
    return get_system_ocr_backend()


def reset_default_ocr_backend() -> None:
    """Close and clear cached singleton OCR backends."""
    global _DEFAULT_BACKEND_INSTANCE, _SYSTEM_BACKEND_INSTANCE
    with _DEFAULT_BACKEND_LOCK:
        for inst in (_DEFAULT_BACKEND_INSTANCE, _SYSTEM_BACKEND_INSTANCE, *_NEURAL_BACKENDS.values()):
            if inst is not None:
                try:
                    inst.close()
                except Exception:
                    pass
        _DEFAULT_BACKEND_INSTANCE = None
        _SYSTEM_BACKEND_INSTANCE = None
        _NEURAL_BACKENDS.clear()


def __getattr__(name: str) -> Any:
    if name == "WinRTOCRBackend":
        from . import winrt_ocr

        return getattr(winrt_ocr, name)
    if name == "VisionOCRBackend":
        from . import vision_ocr

        return getattr(vision_ocr, name)
    if name in (
        "DEFAULT_NEURAL_MODEL",
        "NeuralOCRBackend",
        "VALID_NEURAL_MODELS",
        "clear_neural_ocr_cache",
        "has_bundled_neural_models",
        "normalize_neural_model_tier",
    ):
        from . import neural_ocr

        return getattr(neural_ocr, name)
    if name == "rebuild_ocr_page":
        from . import layout_rebuilder

        return getattr(layout_rebuilder, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
