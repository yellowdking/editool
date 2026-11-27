"""Asynchronous PDF page preview rendering service powered by ``pypdfium2``.

Key guarantees:
- **Hard max-edge clamps**:
  - Queue micro-thumbnail (``PreviewKind.QUEUE_THUMB``): ``<= 120px``
  - Page-selection thumbnail (``PreviewKind.PAGE_THUMB``): ``<= 160px``
  - High-resolution canvas (``PreviewKind.CANVAS``): ``<= 1600px``
- **Strict LRU cache bound**: at most ``60`` rendered pages in memory
  (``PREVIEW_CACHE_MAX_PAGES``) to prevent main-process OOM on 120+ page PDFs.
- **PDFium thread-safety & UI responsiveness**: all PDFium calls run serialized
  on a single background worker thread guarded by a lock, emitting thread-safe
  ``QImage`` objects (never constructing ``QPixmap`` off the GUI thread).
- **Non-ASCII / Emoji / Windows file-lock safety**: reads bytes via Python
  ``Path.read_bytes()`` for typical PDFs so Windows never holds a file handle
  or mangles Unicode/Emoji paths, and handles password-protected / corrupt /
  truncated / huge-page PDFs with clean error signals instead of crashing.
- **Deduplication & cancellation**: pending duplicate renders coalesce, and
  individual requests or all requests for a removed file can be cancelled before
  rendering starts.
"""

from __future__ import annotations

import hashlib
import heapq
import itertools
import threading
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QImage, QPixmap

from inkflow_pdf.ui.contracts import (
    PREVIEW_CACHE_MAX_PAGES,
    PREVIEW_KIND_MAX_EDGE,
    PREVIEW_MAX_EDGE_CANVAS,
    PreviewKind,
)

# Serialize all native pdfium calls across the process for safety.
_PDFIUM_LOCK = threading.Lock()

# Read PDFs up to 64 MB into memory to avoid Windows file locks & Unicode path bugs.
_MAX_IN_MEMORY_BYTES = 64 * 1024 * 1024


def _clamp_max_edge(kind: PreviewKind, requested: Optional[int] = None) -> int:
    hard_limit = PREVIEW_KIND_MAX_EDGE.get(kind, PREVIEW_MAX_EDGE_CANVAS)
    if requested is None or requested <= 0:
        return hard_limit
    return max(16, min(int(requested), hard_limit, PREVIEW_MAX_EDGE_CANVAS))


def _password_digest(password: str) -> str:
    if not password:
        return ""
    return hashlib.sha256(password.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


def _normalize_path(file_path: str | Path) -> str:
    try:
        return str(Path(file_path).resolve())
    except OSError:
        return str(file_path)


def _file_signature(file_path: str) -> tuple[int, int]:
    try:
        st = Path(file_path).stat()
        return int(st.st_mtime_ns), int(st.st_size)
    except OSError:
        return 0, 0


def _classify_pdfium_error(exc: Exception, password: str) -> tuple[str, str]:
    msg = str(exc or "").strip()
    low = msg.lower()
    if isinstance(exc, FileNotFoundError):
        return "ERR_FILE_NOT_FOUND", f"文件不存在：{msg}"
    if isinstance(exc, IndexError):
        return "ERR_PAGE_OUT_OF_RANGE", msg or "页码超出范围"
    if "password" in low or "incorrect password" in low or "encrypted" in low:
        if password:
            return "ERR_WRONG_PASSWORD", "PDF 打开密码不正确"
        return "ERR_PASSWORD_REQUIRED", "PDF 已加密，需要输入打开密码"
    if "empty" in low:
        return "ERR_EMPTY_FILE", "PDF 文件为空"
    if isinstance(exc, MemoryError):
        return "ERR_MEMORY", "页面过大，预览渲染内存不足"
    return "ERR_INVALID_PDF", msg or f"无法渲染 PDF 预览（{type(exc).__name__}）"


@dataclass
class _RenderTask:
    priority: int
    seq: int
    request_id: str
    file_path: str
    norm_path: str
    page_index: int
    kind: PreviewKind
    max_edge: int
    password: str
    cache_key: tuple[Any, ...]


class PreviewService(QObject):
    """Background PDF page renderer with strict size clamping and LRU <= 60 pages.

    Signals:
        page_ready(request_id, file_path, page_index, kind, qimage)
        page_failed(request_id, file_path, page_index, error_code, error_message)
    """

    page_ready = Signal(str, str, int, object, object)
    page_failed = Signal(str, str, int, str, str)

    def __init__(
        self,
        max_cache_pages: int = PREVIEW_CACHE_MAX_PAGES,
        parent: Optional[QObject] = None,
    ) -> None:
        super().__init__(parent)
        self._max_cache_pages: int = max(1, min(int(max_cache_pages), PREVIEW_CACHE_MAX_PAGES))
        self._cache: OrderedDict[tuple[Any, ...], QImage] = OrderedDict()
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)

        # Priority queue of pending _RenderTask entries: (priority, seq, task)
        self._heap: list[tuple[int, int, _RenderTask]] = []
        self._seq_counter = itertools.count()
        self._pending_by_key: dict[tuple[Any, ...], _RenderTask] = {}
        self._pending_waiters: dict[tuple[Any, ...], list[str]] = {}
        self._cancelled_ids: set[str] = set()
        self._cancelled_files: set[str] = set()
        self._shutdown_flag: bool = False

        # Single-slot open PDFium document cache owned strictly by the worker thread
        self._doc_cache_key: Optional[tuple[str, int, int, str]] = None
        self._doc_cache_obj: Any = None
        self._doc_cache_bytes: Optional[bytes] = None

        self._worker: Optional[threading.Thread] = None

    # ------------------------------------------------------------------
    # Properties & Cache Inspection
    # ------------------------------------------------------------------

    @property
    def max_cache_pages(self) -> int:
        return self._max_cache_pages

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def _build_cache_key(
        self,
        file_path: str | Path,
        page_index: int,
        kind: PreviewKind,
        max_edge: int,
        password: str = "",
    ) -> tuple[Any, ...]:
        norm = _normalize_path(file_path)
        mtime_ns, size = _file_signature(norm)
        return (norm, mtime_ns, size, int(page_index), kind.value, int(max_edge), _password_digest(password))

    def get_cached_image(
        self,
        file_path: str | Path,
        page_index: int = 0,
        *,
        kind: PreviewKind = PreviewKind.QUEUE_THUMB,
        max_edge: Optional[int] = None,
        password: str = "",
    ) -> Optional[QImage]:
        """Look up a previously rendered ``QImage`` in the LRU cache."""
        clamped = _clamp_max_edge(kind, max_edge)
        key = self._build_cache_key(file_path, page_index, kind, clamped, password)
        with self._lock:
            img = self._cache.get(key)
            if img is not None:
                self._cache.move_to_end(key)
                return img
        return None

    def get_cached_pixmap(
        self,
        file_path: str | Path,
        page_index: int = 0,
        *,
        kind: PreviewKind = PreviewKind.QUEUE_THUMB,
        max_edge: Optional[int] = None,
        password: str = "",
    ) -> Optional[QPixmap]:
        """GUI-thread convenience wrapper converting a cached ``QImage`` to ``QPixmap``."""
        img = self.get_cached_image(
            file_path,
            page_index,
            kind=kind,
            max_edge=max_edge,
            password=password,
        )
        return QPixmap.fromImage(img) if img is not None and not img.isNull() else None

    def _put_cache(self, key: tuple[Any, ...], image: QImage) -> None:
        with self._lock:
            self._cache[key] = image
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_cache_pages:
                self._cache.popitem(last=False)

    # ------------------------------------------------------------------
    # Public Async & Sync API
    # ------------------------------------------------------------------

    def _ensure_worker_locked(self) -> None:
        if self._shutdown_flag:
            self._shutdown_flag = False
        if self._worker is None or not self._worker.is_alive():
            self._worker = threading.Thread(
                target=self._worker_loop,
                name="InkFlowPreviewWorker",
                daemon=True,
            )
            self._worker.start()

    def request_page(
        self,
        file_path: str | Path,
        page_index: int = 0,
        *,
        kind: PreviewKind = PreviewKind.QUEUE_THUMB,
        max_edge: Optional[int] = None,
        password: str = "",
        priority: Optional[int] = None,
    ) -> str:
        """Queue an asynchronous render request and return its ``request_id``.

        If the page is already cached, emits ``page_ready`` immediately and
        still returns a valid ``request_id``. Duplicate in-flight renders are
        deduplicated so PDFium only renders the page once.
        """
        raw_path = str(file_path)
        norm_path = _normalize_path(raw_path)
        clamped = _clamp_max_edge(kind, max_edge)
        req_id = uuid.uuid4().hex[:12]
        cache_key = self._build_cache_key(norm_path, page_index, kind, clamped, password)

        # Fast path: LRU hit
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                hit_img = cached
            else:
                hit_img = None

        if hit_img is not None:
            self.page_ready.emit(req_id, raw_path, int(page_index), kind, hit_img)
            return req_id

        # Lower numeric value = higher priority (CANVAS beats PAGE_THUMB beats QUEUE_THUMB)
        if priority is None:
            default_prio = {
                PreviewKind.CANVAS: 0,
                PreviewKind.PAGE_THUMB: 10,
                PreviewKind.QUEUE_THUMB: 20,
            }
            eff_prio = default_prio.get(kind, 15)
        else:
            eff_prio = int(priority)

        with self._lock:
            self._cancelled_files.discard(norm_path)
            if cache_key in self._pending_by_key:
                # Deduplicate: piggyback on existing pending task
                self._pending_waiters.setdefault(cache_key, []).append(req_id)
                self._cond.notify()
                return req_id

            seq = next(self._seq_counter)
            task = _RenderTask(
                priority=eff_prio,
                seq=seq,
                request_id=req_id,
                file_path=raw_path,
                norm_path=norm_path,
                page_index=int(page_index),
                kind=kind,
                max_edge=clamped,
                password=password,
                cache_key=cache_key,
            )
            self._pending_by_key[cache_key] = task
            self._pending_waiters[cache_key] = [req_id]
            heapq.heappush(self._heap, (eff_prio, seq, task))
            self._ensure_worker_locked()
            self._cond.notify()

        return req_id

    def render_page_sync(
        self,
        file_path: str | Path,
        page_index: int = 0,
        *,
        kind: PreviewKind = PreviewKind.QUEUE_THUMB,
        max_edge: Optional[int] = None,
        password: str = "",
    ) -> QImage:
        """Render one page synchronously with hard size clamping and LRU caching."""
        norm_path = _normalize_path(file_path)
        clamped = _clamp_max_edge(kind, max_edge)
        cache_key = self._build_cache_key(norm_path, page_index, kind, clamped, password)

        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is not None:
                self._cache.move_to_end(cache_key)
                return cached

        image = self._render_pdfium_page(
            norm_path=norm_path,
            page_index=int(page_index),
            max_edge=clamped,
            password=password,
            use_doc_cache=False,
        )
        self._put_cache(cache_key, image)
        return image

    def get_page_count(self, file_path: str | Path, password: str = "") -> int:
        """Safely query page count of a PDF via pypdfium2."""
        norm_path = _normalize_path(file_path)
        path_obj = Path(norm_path)
        if not path_obj.is_file():
            raise FileNotFoundError(norm_path)
        size = path_obj.stat().st_size
        if size <= 0:
            raise ValueError("PDF file is empty")

        import pypdfium2 as pdfium

        source: Any = path_obj.read_bytes() if size <= _MAX_IN_MEMORY_BYTES else str(path_obj)
        with _PDFIUM_LOCK:
            doc = pdfium.PdfDocument(source, password=password or None)
            try:
                return len(doc)
            finally:
                doc.close()

    # ------------------------------------------------------------------
    # Cancellation & Lifecycle
    # ------------------------------------------------------------------

    def cancel_request(self, request_id: str) -> bool:
        """Cancel a pending render request by its ``request_id``."""
        if not request_id:
            return False
        with self._lock:
            self._cancelled_ids.add(request_id)
            return True

    def cancel_for_file(self, file_path: str | Path) -> int:
        """Cancel all queued/in-flight renders for ``file_path``."""
        norm = _normalize_path(file_path)
        cancelled = 0
        with self._lock:
            self._cancelled_files.add(norm)
            keys_to_drop = [k for k, t in self._pending_by_key.items() if t.norm_path == norm]
            for key in keys_to_drop:
                self._pending_by_key.pop(key, None)
                waiters = self._pending_waiters.pop(key, [])
                self._cancelled_ids.update(waiters)
                cancelled += len(waiters)
        return cancelled

    def cancel_all(self) -> int:
        """Cancel all queued renders."""
        with self._lock:
            count = 0
            for waiters in self._pending_waiters.values():
                self._cancelled_ids.update(waiters)
                count += len(waiters)
            self._pending_by_key.clear()
            self._pending_waiters.clear()
            self._heap.clear()
            return count

    def clear_cache(self, file_path: Optional[str | Path] = None) -> None:
        """Clear cached rendered pages (all or for a specific file)."""
        with self._lock:
            if file_path is None:
                self._cache.clear()
            else:
                norm = _normalize_path(file_path)
                for key in [k for k in self._cache if k[0] == norm]:
                    self._cache.pop(key, None)

    def shutdown(self, timeout: float = 2.0) -> None:
        """Stop the background worker thread and release native PDFium handles."""
        with self._lock:
            self._shutdown_flag = True
            self._heap.clear()
            self._pending_by_key.clear()
            self._pending_waiters.clear()
            self._cond.notify_all()
            worker = self._worker

        if worker is not None and worker.is_alive():
            worker.join(timeout=timeout)

        self._close_doc_cache()

    # ------------------------------------------------------------------
    # Worker Loop & PDFium Rendering
    # ------------------------------------------------------------------

    def _close_doc_cache(self) -> None:
        with _PDFIUM_LOCK:
            if self._doc_cache_obj is not None:
                try:
                    self._doc_cache_obj.close()
                except Exception:
                    pass
                self._doc_cache_obj = None
                self._doc_cache_key = None
                self._doc_cache_bytes = None

    def _open_doc_locked(
        self,
        norm_path: str,
        password: str,
        use_doc_cache: bool,
    ) -> tuple[Any, bool]:
        """Open a ``pypdfium2.PdfDocument`` (caller MUST hold ``_PDFIUM_LOCK``).

        Returns ``(doc, should_close_after_use)``.
        """
        path_obj = Path(norm_path)
        if not path_obj.is_file():
            raise FileNotFoundError(norm_path)
        st = path_obj.stat()
        if st.st_size <= 0:
            raise ValueError("PDF file is empty")

        doc_key = (norm_path, int(st.st_mtime_ns), int(st.st_size), _password_digest(password))
        if use_doc_cache and self._doc_cache_obj is not None and self._doc_cache_key == doc_key:
            return self._doc_cache_obj, False

        import pypdfium2 as pdfium

        raw_bytes: Optional[bytes] = None
        if st.st_size <= _MAX_IN_MEMORY_BYTES:
            raw_bytes = path_obj.read_bytes()
            source: Any = raw_bytes
        else:
            source = str(path_obj)

        doc = pdfium.PdfDocument(source, password=password or None)
        if use_doc_cache:
            if self._doc_cache_obj is not None:
                try:
                    self._doc_cache_obj.close()
                except Exception:
                    pass
            self._doc_cache_obj = doc
            self._doc_cache_key = doc_key
            self._doc_cache_bytes = raw_bytes
            return doc, False
        return doc, True

    def _render_pdfium_page(
        self,
        *,
        norm_path: str,
        page_index: int,
        max_edge: int,
        password: str,
        use_doc_cache: bool,
    ) -> QImage:
        with _PDFIUM_LOCK:
            doc, should_close = self._open_doc_locked(norm_path, password, use_doc_cache)
            try:
                total = len(doc)
                if page_index < 0 or page_index >= total:
                    raise IndexError(f"Page {page_index} out of range (total {total})")

                page = doc[page_index]
                try:
                    w_pt, h_pt = page.get_size()
                    longest_pt = max(float(w_pt), float(h_pt), 1.0)
                    scale = max(0.01, float(max_edge) / longest_pt)
                    # Prevent absurdly high scale on degenerate 1pt micro-pages
                    scale = min(scale, 8.0)

                    bitmap = page.render(scale=scale, rotation=0)
                    try:
                        pil_img = bitmap.to_pil()
                        if pil_img.mode != "RGBA":
                            pil_img = pil_img.convert("RGBA")
                        w_px, h_px = pil_img.size
                        buf = pil_img.tobytes("raw", "RGBA")
                        qimg = QImage(
                            buf,
                            w_px,
                            h_px,
                            w_px * 4,
                            QImage.Format.Format_RGBA8888,
                        ).copy()
                    finally:
                        bitmap.close()
                finally:
                    page.close()
            finally:
                if should_close:
                    try:
                        doc.close()
                    except Exception:
                        pass

        if qimg.isNull():
            raise RuntimeError("Rendered QImage is null")

        # Hard post-render clamp to guarantee <= max_edge even with rounding
        if qimg.width() > max_edge or qimg.height() > max_edge:
            qimg = qimg.scaled(
                max_edge,
                max_edge,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return qimg

    def _worker_loop(self) -> None:
        while True:
            task: Optional[_RenderTask] = None
            waiters: list[str] = []

            with self._lock:
                while not self._heap and not self._shutdown_flag:
                    # Wait up to 1.5s; if idle, release cached doc handle to keep RAM lean
                    notified = self._cond.wait(timeout=1.5)
                    if not notified and not self._heap and not self._shutdown_flag:
                        break

                if self._shutdown_flag:
                    break

                if not self._heap:
                    # Idle timeout -> close doc cache outside self._lock
                    idle = True
                else:
                    idle = False
                    _, _, cand = heapq.heappop(self._heap)
                    # Pop associated waiters
                    pending_task = self._pending_by_key.get(cand.cache_key)
                    if pending_task is cand:
                        self._pending_by_key.pop(cand.cache_key, None)
                        raw_waiters = self._pending_waiters.pop(cand.cache_key, [])
                    else:
                        raw_waiters = []

                    if cand.norm_path in self._cancelled_files:
                        self._cancelled_ids.difference_update(raw_waiters)
                        continue

                    active_waiters = [w for w in raw_waiters if w not in self._cancelled_ids]
                    self._cancelled_ids.difference_update(raw_waiters)
                    if not active_waiters:
                        continue

                    # Double-check cache in case a sync call populated it
                    cached = self._cache.get(cand.cache_key)
                    if cached is not None:
                        self._cache.move_to_end(cand.cache_key)
                        hit_img = cached
                    else:
                        hit_img = None

                    task = cand
                    waiters = active_waiters

            if idle:
                self._close_doc_cache()
                continue

            if task is None:
                continue

            if hit_img is not None:
                for rid in waiters:
                    self.page_ready.emit(rid, task.file_path, task.page_index, task.kind, hit_img)
                continue

            try:
                qimg = self._render_pdfium_page(
                    norm_path=task.norm_path,
                    page_index=task.page_index,
                    max_edge=task.max_edge,
                    password=task.password,
                    use_doc_cache=True,
                )
                self._put_cache(task.cache_key, qimg)

                with self._lock:
                    if task.norm_path in self._cancelled_files:
                        continue
                    live_waiters = [w for w in waiters if w not in self._cancelled_ids]
                    self._cancelled_ids.difference_update(waiters)

                for rid in live_waiters:
                    self.page_ready.emit(rid, task.file_path, task.page_index, task.kind, qimg)
            except Exception as exc:
                err_code, err_msg = _classify_pdfium_error(exc, task.password)
                with self._lock:
                    if task.norm_path in self._cancelled_files:
                        continue
                    live_waiters = [w for w in waiters if w not in self._cancelled_ids]
                    self._cancelled_ids.difference_update(waiters)

                for rid in live_waiters:
                    self.page_failed.emit(rid, task.file_path, task.page_index, err_code, err_msg)

        self._close_doc_cache()


__all__ = [
    "PREVIEW_CACHE_MAX_PAGES",
    "PREVIEW_MAX_EDGE_CANVAS",
    "PREVIEW_MAX_EDGE_SELECT",
    "PREVIEW_MAX_EDGE_THUMB",
    "PreviewKind",
    "PreviewService",
]
