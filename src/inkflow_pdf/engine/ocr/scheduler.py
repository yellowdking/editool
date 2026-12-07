"""Zoned OCR page recognition and bounded concurrent prefetch scheduler."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
import threading
from typing import Any, Callable, Iterator, Sequence

from PIL import Image
import numpy as np

from inkflow_pdf.core.models import ZoneRect

from .base import OCRBackend, OCRLine, OCRPageResult, OCRWord
from .image_enhance import is_effectively_blank_image
from .winrt_ocr import _to_pil_image

_MAX_CROPS_PER_BATCH = 12


@dataclass
class ZonedOCRTaskSpec:
    """Per-page zoned OCR input specification."""

    page_index: int
    image: Any
    lang_hint: str = "zh-Hans"
    body_rect: ZoneRect | None = None
    header_rect: ZoneRect | None = None
    footer_rect: ZoneRect | None = None
    has_header_rule_hint: bool = False


@dataclass
class ZonedOCRTaskOutput:
    """Per-page zoned OCR output with coordinates restored to full-page pixels."""

    page_index: int
    body_result: OCRPageResult
    header_result: OCRPageResult | None = None
    footer_result: OCRPageResult | None = None
    error: Exception | None = None


@dataclass(slots=True)
class _PreparedCrop:
    zone: str  # "body" | "header" | "footer"
    image: Image.Image
    offset_x: int
    offset_y: int


@dataclass(slots=True)
class _PreparedPage:
    seq_index: int
    page_index: int
    lang_hint: str
    full_w: int
    full_h: int
    crops: list[_PreparedCrop]
    header_preset: OCRPageResult | None = None
    footer_preset: OCRPageResult | None = None
    error: Exception | None = None


def _restore_crop_result(
    res: OCRPageResult,
    offset_x: int,
    offset_y: int,
    full_w: int,
    full_h: int,
    *,
    backend_name: str = "",
) -> OCRPageResult:
    """Translate crop-local ``OCRLine`` and ``OCRWord`` bboxes back to full-page pixels."""
    ox = float(offset_x)
    oy = float(offset_y)
    if (
        offset_x == 0
        and offset_y == 0
        and res.orientation_deg in (90, 270)
        and res.image_width == full_h
        and res.image_height == full_w
    ):
        target_w = full_h
        target_h = full_w
    else:
        target_w = full_w
        target_h = full_h
    max_w = float(max(0, target_w))
    max_h = float(max(0, target_h))
    restored_lines: list[OCRLine] = []

    for line in res.lines:
        lx0, ly0, lx1, ly1 = line.bbox
        nlx0 = max(0.0, min(max_w, float(lx0) + ox))
        nly0 = max(0.0, min(max_h, float(ly0) + oy))
        nlx1 = max(nlx0, min(max_w, float(lx1) + ox))
        nly1 = max(nly0, min(max_h, float(ly1) + oy))

        restored_words: list[OCRWord] = []
        for word in line.words:
            wx0, wy0, wx1, wy1 = word.bbox
            nwx0 = max(0.0, min(max_w, float(wx0) + ox))
            nwy0 = max(0.0, min(max_h, float(wy0) + oy))
            nwx1 = max(nwx0, min(max_w, float(wx1) + ox))
            nwy1 = max(nwy0, min(max_h, float(wy1) + oy))
            restored_words.append(
                OCRWord(
                    text=word.text,
                    bbox=(nwx0, nwy0, nwx1, nwy1),
                    confidence=word.confidence,
                )
            )

        restored_lines.append(
            OCRLine(
                text=line.text,
                bbox=(nlx0, nly0, nlx1, nly1),
                words=restored_words,
                confidence=line.confidence,
            )
        )

    return OCRPageResult(
        lines=restored_lines,
        image_width=target_w,
        image_height=target_h,
        language=res.language,
        angle_deg=res.angle_deg,
        backend_name=res.backend_name or backend_name,
        elapsed_ms=res.elapsed_ms,
        warnings=list(res.warnings),
        orientation_deg=res.orientation_deg,
    )


def _is_band_effectively_blank(crop: Image.Image) -> bool:
    """Return True if a header/footer strip is blank, preserving full resolution for single digits.

    ``is_effectively_blank_image`` downscales ``max_side > 600`` for full pages, which can shrink
    a centered single-digit page number inside a wide ``1637x180`` strip below the 30px cluster
    threshold. When the full-page gate says blank, inspect the unshrunk strip for coherent
    high-contrast ink strokes (>= 12 clustered 3x3 dark pixels with >= 50 gray contrast).
    """
    if not is_effectively_blank_image(crop):
        return False

    w, h = crop.size
    if w <= 0 or h <= 0:
        return True

    gray = np.asarray(crop.convert("L"), dtype=np.uint8)
    if h >= 24 and w >= 24:
        gray = gray[2 : h - 2, 2 : w - 2]
    if gray.size == 0 or gray.shape[0] < 3 or gray.shape[1] < 3:
        return True

    bg = float(np.percentile(gray, 90))
    min_gray = float(gray.min())
    if (bg - min_gray) < 50.0:
        return True

    ink_thresh = min(195.0, bg - 45.0)
    m_u8 = (gray < ink_thresh).astype(np.uint8)
    neigh_sum = (
        m_u8[:-2, :-2]
        + m_u8[:-2, 1:-1]
        + m_u8[:-2, 2:]
        + m_u8[1:-1, :-2]
        + m_u8[1:-1, 1:-1]
        + m_u8[1:-1, 2:]
        + m_u8[2:, :-2]
        + m_u8[2:, 1:-1]
        + m_u8[2:, 2:]
    )
    coherent_dark = int(np.count_nonzero((m_u8[1:-1, 1:-1] > 0) & (neigh_sum >= 3)))
    return coherent_dark < 12


def _prepare_zoned_page(
    seq_index: int,
    spec: ZonedOCRTaskSpec,
    *,
    backend_name: str = "",
) -> _PreparedPage:
    """Crop active zones for a page and skip effectively blank header/footer strips."""
    pil_img = _to_pil_image(spec.image)
    full_w, full_h = pil_img.size
    lang_hint = spec.lang_hint or "zh-Hans"

    if full_w <= 0 or full_h <= 0:
        return _PreparedPage(
            seq_index=seq_index,
            page_index=spec.page_index,
            lang_hint=lang_hint,
            full_w=full_w,
            full_h=full_h,
            crops=[],
        )

    crops: list[_PreparedCrop] = []
    if spec.body_rect is not None:
        bx0, by0, bx1, by1 = spec.body_rect.to_px_bbox(full_w, full_h)
        body_crop = pil_img.crop((bx0, by0, bx1, by1))
        crops.append(_PreparedCrop("body", body_crop, bx0, by0))
    else:
        crops.append(_PreparedCrop("body", pil_img, 0, 0))

    header_preset: OCRPageResult | None = None
    if spec.header_rect is not None:
        hx0, hy0, hx1, hy1 = spec.header_rect.to_px_bbox(full_w, full_h)
        header_crop = pil_img.crop((hx0, hy0, hx1, hy1))
        if _is_band_effectively_blank(header_crop):
            header_preset = OCRPageResult(
                lines=[],
                image_width=full_w,
                image_height=full_h,
                language=lang_hint,
                backend_name=backend_name,
            )
        else:
            crops.append(_PreparedCrop("header", header_crop, hx0, hy0))

    footer_preset: OCRPageResult | None = None
    if spec.footer_rect is not None:
        fx0, fy0, fx1, fy1 = spec.footer_rect.to_px_bbox(full_w, full_h)
        footer_crop = pil_img.crop((fx0, fy0, fx1, fy1))
        if _is_band_effectively_blank(footer_crop):
            footer_preset = OCRPageResult(
                lines=[],
                image_width=full_w,
                image_height=full_h,
                language=lang_hint,
                backend_name=backend_name,
            )
        else:
            crops.append(_PreparedCrop("footer", footer_crop, fx0, fy0))

    return _PreparedPage(
        seq_index=seq_index,
        page_index=spec.page_index,
        lang_hint=lang_hint,
        full_w=full_w,
        full_h=full_h,
        crops=crops,
        header_preset=header_preset,
        footer_preset=footer_preset,
    )


def _call_recognize_batch(
    ocr: OCRBackend,
    crops: Sequence[Image.Image],
    *,
    lang_hint: str,
) -> list[OCRPageResult]:
    if not crops:
        return []
    batch_fn = getattr(ocr, "recognize_batch", None)
    if callable(batch_fn):
        return list(batch_fn(crops, lang_hint=lang_hint))
    return [ocr.recognize(crop, lang_hint=lang_hint) for crop in crops]


def _execute_ocr_batch(
    ocr: OCRBackend,
    pages: Sequence[_PreparedPage],
) -> list[ZonedOCRTaskOutput]:
    """Run one ``ocr.recognize_batch`` across ``pages`` and restore full-page coordinates."""
    backend_name = str(getattr(ocr, "name", "") or "")
    flat_images: list[Image.Image] = []
    owners: list[tuple[int, _PreparedCrop]] = []

    for local_idx, page in enumerate(pages):
        for crop_entry in page.crops:
            flat_images.append(crop_entry.image)
            owners.append((local_idx, crop_entry))

    batch_error: Exception | None = None
    batch_results: list[OCRPageResult] = []
    if flat_images:
        try:
            batch_results = _call_recognize_batch(
                ocr,
                flat_images,
                lang_hint=pages[0].lang_hint,
            )
        except Exception as exc:
            batch_error = exc

    per_page_zones: list[dict[str, OCRPageResult]] = [{} for _ in pages]
    if batch_error is None:
        for res_idx, (local_idx, crop_entry) in enumerate(owners):
            page = pages[local_idx]
            raw_res = (
                batch_results[res_idx]
                if res_idx < len(batch_results)
                else OCRPageResult(
                    lines=[],
                    image_width=crop_entry.image.size[0],
                    image_height=crop_entry.image.size[1],
                    backend_name=backend_name,
                )
            )
            per_page_zones[local_idx][crop_entry.zone] = _restore_crop_result(
                raw_res,
                crop_entry.offset_x,
                crop_entry.offset_y,
                page.full_w,
                page.full_h,
                backend_name=backend_name,
            )

    outputs: list[ZonedOCRTaskOutput] = []
    for local_idx, page in enumerate(pages):
        zone_map = per_page_zones[local_idx]
        body_res = zone_map.get("body") or OCRPageResult(
            lines=[],
            image_width=page.full_w,
            image_height=page.full_h,
            language=page.lang_hint,
            backend_name=backend_name,
        )
        header_res = zone_map.get("header") if "header" in zone_map else page.header_preset
        footer_res = zone_map.get("footer") if "footer" in zone_map else page.footer_preset
        outputs.append(
            ZonedOCRTaskOutput(
                page_index=page.page_index,
                body_result=body_res,
                header_result=header_res,
                footer_result=footer_res,
                error=batch_error or page.error,
            )
        )
    return outputs


def recognize_zoned_page(
    ocr: OCRBackend,
    upright_rgb: Any,
    body_rect: ZoneRect,
    header_rect: ZoneRect | None = None,
    footer_rect: ZoneRect | None = None,
    *,
    lang_hint: str = "zh-Hans",
) -> tuple[OCRPageResult, OCRPageResult | None, OCRPageResult | None]:
    """Recognize body + optional non-blank header/footer in a single ``recognize_batch`` call."""
    backend_name = str(getattr(ocr, "name", "") or "")
    prep = _prepare_zoned_page(
        0,
        ZonedOCRTaskSpec(
            page_index=0,
            image=upright_rgb,
            lang_hint=lang_hint,
            body_rect=body_rect,
            header_rect=header_rect,
            footer_rect=footer_rect,
        ),
        backend_name=backend_name,
    )
    out = _execute_ocr_batch(ocr, [prep])[0]
    if out.error is not None:
        raise out.error
    return out.body_result, out.header_result, out.footer_result


class OCRPagePrefetchScheduler:
    """Bounded prepare + 2-slot concurrent batch OCR pipeline yielding pages in strict order."""

    def __init__(
        self,
        ocr: OCRBackend,
        task_factories: Sequence[Callable[[], ZonedOCRTaskSpec] | ZonedOCRTaskSpec],
        *,
        cancel_event: threading.Event | None = None,
        max_prepare_workers: int = 2,
        max_inflight_batches: int | None = None,
        batch_page_size: int = 4,
    ) -> None:
        self._ocr = ocr
        self._task_factories = list(task_factories)
        self._cancel_event = cancel_event
        self._max_prepare_workers = max(1, int(max_prepare_workers))
        if max_inflight_batches is None:
            ocr_name = str(getattr(ocr, "name", "") or "").lower()
            default_inflight = 1 if ocr_name.startswith("neural") else 2
            self._max_inflight_batches = default_inflight
        else:
            self._max_inflight_batches = max(1, int(max_inflight_batches))
        self._batch_page_size = max(1, int(batch_page_size))

    def _is_cancelled(self) -> bool:
        return bool(self._cancel_event is not None and self._cancel_event.is_set())

    def _prepare_worker(self, seq_index: int, item: Callable[[], ZonedOCRTaskSpec] | ZonedOCRTaskSpec) -> _PreparedPage:
        backend_name = str(getattr(self._ocr, "name", "") or "")
        if self._is_cancelled():
            return _PreparedPage(
                seq_index=seq_index,
                page_index=seq_index,
                lang_hint="zh-Hans",
                full_w=0,
                full_h=0,
                crops=[],
            )
        try:
            spec = item() if callable(item) else item
            return _prepare_zoned_page(seq_index, spec, backend_name=backend_name)
        except Exception as exc:
            return _PreparedPage(
                seq_index=seq_index,
                page_index=seq_index,
                lang_hint="zh-Hans",
                full_w=0,
                full_h=0,
                crops=[],
                error=exc,
            )

    def _batch_worker(self, pages: list[_PreparedPage]) -> list[ZonedOCRTaskOutput]:
        if self._is_cancelled():
            backend_name = str(getattr(self._ocr, "name", "") or "")
            return [
                ZonedOCRTaskOutput(
                    page_index=p.page_index,
                    body_result=OCRPageResult(
                        lines=[],
                        image_width=p.full_w,
                        image_height=p.full_h,
                        language=p.lang_hint,
                        backend_name=backend_name,
                    ),
                    header_result=p.header_preset,
                    footer_result=p.footer_preset,
                )
                for p in pages
            ]
        return _execute_ocr_batch(self._ocr, pages)

    def iter_results(self) -> Iterator[ZonedOCRTaskOutput]:
        """Execute zoned prepare + batch OCR concurrently and yield ``0..N-1`` in strict order."""
        total = len(self._task_factories)
        if total == 0 or self._is_cancelled():
            return

        prep_window = max(8, self._batch_page_size * (self._max_inflight_batches + 1))
        prep_pool = ThreadPoolExecutor(
            max_workers=self._max_prepare_workers,
            thread_name_prefix="ocr-prep",
        )
        ocr_pool = ThreadPoolExecutor(
            max_workers=self._max_inflight_batches,
            thread_name_prefix="ocr-batch",
        )

        prep_futures: dict[Future[_PreparedPage], int] = {}
        ocr_futures: dict[Future[list[ZonedOCRTaskOutput]], list[_PreparedPage]] = {}
        prepared_pages: dict[int, _PreparedPage] = {}
        completed_pages: dict[int, ZonedOCRTaskOutput] = {}

        next_prep_idx = 0
        next_batch_idx = 0
        next_yield_idx = 0
        aborted = False

        try:
            while next_yield_idx < total:
                if self._is_cancelled():
                    aborted = True
                    break

                # 1. Fill bounded prepare buffer
                while (
                    next_prep_idx < total
                    and (next_prep_idx - next_yield_idx) < prep_window
                    and not self._is_cancelled()
                ):
                    fut = prep_pool.submit(
                        self._prepare_worker,
                        next_prep_idx,
                        self._task_factories[next_prep_idx],
                    )
                    prep_futures[fut] = next_prep_idx
                    next_prep_idx += 1

                # 2. Pack consecutive ready pages into concurrent OCR batches
                while (
                    len(ocr_futures) < self._max_inflight_batches
                    and next_batch_idx < total
                    and next_batch_idx in prepared_pages
                    and not self._is_cancelled()
                ):
                    head_page = prepared_pages[next_batch_idx]
                    if head_page.error is not None or not head_page.crops:
                        prepared_pages.pop(next_batch_idx)
                        completed_pages[next_batch_idx] = ZonedOCRTaskOutput(
                            page_index=head_page.page_index,
                            body_result=OCRPageResult(
                                lines=[],
                                image_width=head_page.full_w,
                                image_height=head_page.full_h,
                                language=head_page.lang_hint,
                                backend_name=str(getattr(self._ocr, "name", "") or ""),
                            ),
                            header_result=head_page.header_preset,
                            footer_result=head_page.footer_preset,
                            error=head_page.error,
                        )
                        next_batch_idx += 1
                        continue

                    target_pages = min(2, total) if next_batch_idx == 0 else self._batch_page_size
                    base_lang = head_page.lang_hint
                    batch_pages: list[_PreparedPage] = []
                    crop_count = 0
                    blocked_by_boundary = False

                    scan_idx = next_batch_idx
                    while scan_idx < total and len(batch_pages) < target_pages:
                        cand = prepared_pages.get(scan_idx)
                        if cand is None:
                            break
                        if cand.error is not None or not cand.crops or cand.lang_hint != base_lang:
                            blocked_by_boundary = True
                            break
                        if batch_pages and (crop_count + len(cand.crops)) > _MAX_CROPS_PER_BATCH:
                            blocked_by_boundary = True
                            break
                        batch_pages.append(cand)
                        crop_count += len(cand.crops)
                        scan_idx += 1

                    should_dispatch = (
                        len(batch_pages) >= target_pages
                        or (next_batch_idx + len(batch_pages)) >= total
                        or blocked_by_boundary
                    )
                    if not should_dispatch:
                        break

                    for p in batch_pages:
                        prepared_pages.pop(p.seq_index, None)
                    next_batch_idx += len(batch_pages)
                    ofut = ocr_pool.submit(self._batch_worker, batch_pages)
                    ocr_futures[ofut] = batch_pages

                # 3. Yield completed pages in strict 0..N-1 order
                while next_yield_idx in completed_pages:
                    if self._is_cancelled():
                        aborted = True
                        break
                    yield completed_pages.pop(next_yield_idx)
                    next_yield_idx += 1
                if aborted or next_yield_idx >= total:
                    break

                # 4. Wait for next prepared page or completed OCR batch
                pending: list[Future[Any]] = list(prep_futures.keys()) + list(ocr_futures.keys())
                if not pending:
                    continue
                done_set, _ = wait(pending, timeout=0.05, return_when=FIRST_COMPLETED)
                if not done_set:
                    continue

                for fut in done_set:
                    if fut in prep_futures:
                        seq_idx = prep_futures.pop(fut)
                        try:
                            prepared_pages[seq_idx] = fut.result()
                        except Exception as exc:
                            prepared_pages[seq_idx] = _PreparedPage(
                                seq_index=seq_idx,
                                page_index=seq_idx,
                                lang_hint="zh-Hans",
                                full_w=0,
                                full_h=0,
                                crops=[],
                                error=exc,
                            )
                    elif fut in ocr_futures:
                        batch_pages = ocr_futures.pop(fut)
                        try:
                            outs = fut.result()
                        except Exception as exc:
                            outs = [
                                ZonedOCRTaskOutput(
                                    page_index=p.page_index,
                                    body_result=OCRPageResult(
                                        lines=[],
                                        image_width=p.full_w,
                                        image_height=p.full_h,
                                        language=p.lang_hint,
                                        backend_name=str(getattr(self._ocr, "name", "") or ""),
                                    ),
                                    header_result=p.header_preset,
                                    footer_result=p.footer_preset,
                                    error=exc,
                                )
                                for p in batch_pages
                            ]
                        for p, out in zip(batch_pages, outs):
                            completed_pages[p.seq_index] = out
        except GeneratorExit:
            aborted = True
            raise
        except Exception:
            aborted = True
            raise
        finally:
            if next_yield_idx < total:
                aborted = True
            if aborted:
                for fut in list(prep_futures.keys()):
                    fut.cancel()
                for fut in list(ocr_futures.keys()):
                    fut.cancel()
            prep_pool.shutdown(wait=not aborted, cancel_futures=aborted)
            ocr_pool.shutdown(wait=not aborted, cancel_futures=aborted)


__all__ = [
    "OCRPagePrefetchScheduler",
    "ZonedOCRTaskOutput",
    "ZonedOCRTaskSpec",
    "recognize_zoned_page",
]
