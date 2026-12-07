"""Modular plugin & extension registry for EdiTool conversion pipelines.

Provides decoupled registration points for adding new features without modifying
core orchestration code:
1. **Converters** (``register_converter`` / ``get_converter``): register new
   conversion modes or output builders (e.g. ``flowing``, ``exact``, ``markdown``).
2. **Document Post-Processors** (``register_postprocessor`` / ``run_postprocessors``):
   register custom ``DocxDocument`` enrichment or cleanup passes executed between
   layout conversion and OOXML finalization.
3. **OCR Providers** (``register_ocr_provider`` / ``get_ocr_provider_factory``):
   register additional offline OCR backends (e.g. formula, table, handwriting)
   selectable via ``ConvertOptions.ocr_provider`` or ``ocr_model``.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
from typing import Any, Callable

from docx.document import Document as DocxDocument

from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    register_custom_ocr_model_key,
    unregister_custom_ocr_model_key,
)
from inkflow_pdf.engine.ir import ConvertStats, PreprocessedDoc, PreprocessMeta
from inkflow_pdf.engine.ocr.base import OCRBackend

logger = logging.getLogger(__name__)

ConverterFn = Callable[..., tuple[DocxDocument, ConvertStats]]
PostProcessorFn = Callable[[DocxDocument, PreprocessMeta, ConvertOptions], list[str] | None]
OCRProviderFactory = Callable[[Any], OCRBackend | None]


@dataclass(frozen=True, slots=True)
class ConverterEntry:
    mode: str
    handler: ConverterFn
    label: str = ""
    description: str = ""
    is_builtin: bool = False


@dataclass(frozen=True, slots=True)
class PostProcessorEntry:
    name: str
    handler: PostProcessorFn
    order: int = 100
    description: str = ""


@dataclass(frozen=True, slots=True)
class OCRProviderEntry:
    name: str
    factory: OCRProviderFactory
    description: str = ""


_REGISTRY_LOCK = threading.RLock()
_CONVERTERS: dict[str, ConverterEntry] = {}
_POSTPROCESSORS: dict[str, PostProcessorEntry] = {}
_OCR_PROVIDERS: dict[str, OCRProviderEntry] = {}
_BUILTINS_BOOTSTRAPPED = False


def _normalize_key(raw: Any) -> str:
    val = getattr(raw, "value", raw)
    return str(val or "").strip().lower()


def _flowing_builtin_dispatch(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr_backend: OCRBackend,
    *,
    on_progress: Callable[[ConvertProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[DocxDocument, ConvertStats]:
    from inkflow_pdf.engine.flowing_converter import convert_flowing

    return convert_flowing(
        pre,
        options,
        ocr_backend,
        on_progress=on_progress,
        cancel_event=cancel_event,
    )


def _exact_builtin_dispatch(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr_backend: OCRBackend,
    *,
    on_progress: Callable[[ConvertProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[DocxDocument, ConvertStats]:
    from inkflow_pdf.engine.exact_converter import convert_exact

    return convert_exact(
        pre,
        options,
        ocr_backend,
        on_progress=on_progress,
        cancel_event=cancel_event,
    )


def _ensure_builtin_converters() -> None:
    global _BUILTINS_BOOTSTRAPPED
    with _REGISTRY_LOCK:
        if _BUILTINS_BOOTSTRAPPED:
            return
        _CONVERTERS.setdefault(
            "flowing",
            ConverterEntry(
                mode="flowing",
                handler=_flowing_builtin_dispatch,
                label="流式重排",
                description="Editable flowing paragraphs, tables, headings, and lists.",
                is_builtin=True,
            ),
        )
        _CONVERTERS.setdefault(
            "exact",
            ConverterEntry(
                mode="exact",
                handler=_exact_builtin_dispatch,
                label="精准版面",
                description="Coordinate-anchored textboxes, fixed tables, and backgrounds.",
                is_builtin=True,
            ),
        )
        _BUILTINS_BOOTSTRAPPED = True


def register_converter(
    mode: Any,
    handler: ConverterFn,
    *,
    label: str = "",
    description: str = "",
) -> None:
    """Register or override a layout converter for ``mode``."""
    _ensure_builtin_converters()
    key = _normalize_key(mode)
    if not key:
        raise ValueError("Converter mode key cannot be empty")
    if not callable(handler):
        raise TypeError("Converter handler must be callable")
    with _REGISTRY_LOCK:
        _CONVERTERS[key] = ConverterEntry(
            mode=key,
            handler=handler,
            label=label or key,
            description=description,
            is_builtin=False,
        )


def unregister_converter(mode: Any) -> bool:
    """Remove a custom converter (restoring builtin if ``flowing`` or ``exact``)."""
    global _BUILTINS_BOOTSTRAPPED
    key = _normalize_key(mode)
    with _REGISTRY_LOCK:
        existed = key in _CONVERTERS
        _CONVERTERS.pop(key, None)
        if key in ("flowing", "exact"):
            _BUILTINS_BOOTSTRAPPED = False
            _ensure_builtin_converters()
        return existed


def get_converter(mode: Any) -> ConverterFn:
    """Resolve the registered converter callable for ``mode``."""
    _ensure_builtin_converters()
    key = _normalize_key(mode) or "flowing"
    with _REGISTRY_LOCK:
        entry = _CONVERTERS.get(key)
        if entry is not None:
            return entry.handler
    raise KeyError(f"Unsupported converter mode: {mode!r}")


def list_converters() -> list[ConverterEntry]:
    """Return all registered converters in deterministic mode order."""
    _ensure_builtin_converters()
    with _REGISTRY_LOCK:
        return [ _CONVERTERS[k] for k in sorted(_CONVERTERS) ]


def register_postprocessor(
    name: str,
    handler: PostProcessorFn,
    *,
    order: int = 100,
    description: str = "",
) -> None:
    """Register a document post-processor hook executed after layout conversion."""
    key = _normalize_key(name)
    if not key:
        raise ValueError("Post-processor name cannot be empty")
    if not callable(handler):
        raise TypeError("Post-processor handler must be callable")
    with _REGISTRY_LOCK:
        _POSTPROCESSORS[key] = PostProcessorEntry(
            name=key,
            handler=handler,
            order=int(order),
            description=description,
        )


def unregister_postprocessor(name: str) -> bool:
    key = _normalize_key(name)
    with _REGISTRY_LOCK:
        return _POSTPROCESSORS.pop(key, None) is not None


def clear_custom_postprocessors() -> None:
    with _REGISTRY_LOCK:
        _POSTPROCESSORS.clear()


def list_postprocessors() -> list[PostProcessorEntry]:
    with _REGISTRY_LOCK:
        return sorted(_POSTPROCESSORS.values(), key=lambda e: (e.order, e.name))


def run_postprocessors(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
) -> list[str]:
    """Run all registered post-processors in ``order`` sequence, isolating hook warnings."""
    warnings: list[str] = []
    for entry in list_postprocessors():
        try:
            res = entry.handler(doc, meta, options)
            if isinstance(res, list):
                warnings.extend(str(w) for w in res if str(w or "").strip())
        except Exception as exc:
            logger.warning("Post-processor %r failed: %s", entry.name, exc)
            warnings.append(f"后处理扩展 {entry.name} 执行异常: {exc}")
    return warnings


def register_ocr_provider(
    name: str,
    factory: OCRProviderFactory,
    *,
    description: str = "",
) -> None:
    """Register an offline OCR backend factory addressable by provider/model name."""
    key = _normalize_key(name)
    if not key:
        raise ValueError("OCR provider name cannot be empty")
    if not callable(factory):
        raise TypeError("OCR provider factory must be callable")
    with _REGISTRY_LOCK:
        _OCR_PROVIDERS[key] = OCRProviderEntry(
            name=key,
            factory=factory,
            description=description,
        )
        register_custom_ocr_model_key(key)


def unregister_ocr_provider(name: str) -> bool:
    key = _normalize_key(name)
    with _REGISTRY_LOCK:
        unregister_custom_ocr_model_key(key)
        return _OCR_PROVIDERS.pop(key, None) is not None


def get_ocr_provider_factory(name: Any) -> OCRProviderFactory | None:
    key = _normalize_key(name)
    if not key:
        return None
    with _REGISTRY_LOCK:
        entry = _OCR_PROVIDERS.get(key)
        return entry.factory if entry is not None else None


def list_ocr_providers() -> list[OCRProviderEntry]:
    with _REGISTRY_LOCK:
        return [_OCR_PROVIDERS[k] for k in sorted(_OCR_PROVIDERS)]
