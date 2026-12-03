"""Headless isolated worker subprocess entry point for InkFlow PDF.

Key guarantees:
- Zero Qt (``PySide6``) imports anywhere in the worker lifecycle.
- Immediately duplicates FD 1 for exclusive ``@@IPC@@`` framing and redirects
  FD 1 -> FD 2 (stderr) plus ``sys.stdout = sys.stderr`` so stray third-party
  console output from PyMuPDF / pdf2docx / OpenCV can never corrupt IPC.
- Executes all engine work (preflight, conversion, WinRT OCR) on a single
  consistent main thread (preserving WinRT COM + ``asyncio.Runner`` affinity)
  while a lightweight stdin reader thread delivers cooperative ``cancel``
  signals immediately.
"""

from __future__ import annotations

import ctypes
import inspect
import os
import queue
import select
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Iterator, TextIO

from inkflow_pdf import __version__
from inkflow_pdf.core.fs_utils import (
    get_process_peak_rss_mb,
    get_process_rss_mb,
    normalize_long_path,
)
from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    ErrorCode,
    FilePreflight,
    PageAnalysis,
    QueueItemStatus,
    error_message_zh,
)
from inkflow_pdf.ipc.protocol import (
    IPCMessage,
    IPCProtocolError,
    MessageType,
    decode_line,
    encode_message,
    make_cancelled_event,
    make_convert_result,
    make_error_event,
    make_pong_event,
    make_preflight_result,
    make_progress_event,
    make_ready_event,
)


class _IPCChannel:
    """Thread-safe writer over the duplicated raw stdout IPC file descriptor."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._lock = threading.Lock()

    def send(self, msg: IPCMessage) -> None:
        line = encode_message(msg)
        with self._lock:
            self._stream.write(line)
            self._stream.flush()


def _hide_macos_dock_icon() -> None:
    """Transform worker process to a UIElement (no secondary Dock icon) on macOS."""
    if sys.platform != "darwin":
        return
    try:
        app_services = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )

        class _ProcessSerialNumber(ctypes.Structure):
            _fields_ = [
                ("highLongOfPSN", ctypes.c_uint32),
                ("lowLongOfPSN", ctypes.c_uint32),
            ]

        psn = _ProcessSerialNumber(0, 2)  # kCurrentProcess
        app_services.TransformProcessType.argtypes = [
            ctypes.POINTER(_ProcessSerialNumber),
            ctypes.c_uint32,
        ]
        app_services.TransformProcessType.restype = ctypes.c_int32
        app_services.TransformProcessType(ctypes.byref(psn), 4)
    except Exception:
        pass


def _check_parent_pid_or_exit() -> None:
    """Exit immediately with code 0 if worker is orphaned or parent PID mismatches."""
    if sys.platform == "win32":
        return
    ppid = os.getppid()
    if ppid == 1:
        os._exit(0)
    expected_raw = os.environ.get("EDITOOL_PARENT_PID", "").strip()
    if expected_raw:
        try:
            expected_pid = int(expected_raw)
        except ValueError:
            os._exit(0)
        if expected_pid <= 0 or ppid != expected_pid:
            os._exit(0)


def _isolate_ipc_stdout() -> TextIO:
    """Duplicate FD 1 for exclusive IPC writes and redirect FD 1 to FD 2 (stderr)."""
    try:
        raw_out_fd = os.dup(1)
        os.dup2(2, 1)
        ipc_out = os.fdopen(raw_out_fd, "w", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr
        return ipc_out
    except OSError:
        # Fallback for unusual test harnesses without standard numeric FDs
        return sys.stdout


def _call_adapted(func: Callable[..., Any], **kwargs: Any) -> Any:
    """Invoke ``func`` passing only keyword arguments accepted by its signature."""
    sig = inspect.signature(func)
    params = sig.parameters
    accepts_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )
    if accepts_var_kw:
        return func(**kwargs)

    filtered: dict[str, Any] = {}
    for name, value in kwargs.items():
        if name in params:
            filtered[name] = value

    # Handle common callback alias (progress_cb vs on_progress)
    if (
        "on_progress" in kwargs
        and "on_progress" not in filtered
        and "progress_cb" in params
    ):
        filtered["progress_cb"] = kwargs["on_progress"]

    return func(**filtered)


def _resolve_preflight_fn() -> Callable[..., FilePreflight] | None:
    """Lazily resolve ``engine.preflight.analyze_pdf`` first (lightweight PyMuPDF,
    avoids loading NumPy/OpenCV during preflight), falling back to ``engine.pipeline.run_preflight``."""
    try:
        from inkflow_pdf.engine import preflight  # type: ignore[import-not-found]

        fn = getattr(preflight, "analyze_pdf", None)
        if callable(fn):
            return fn
    except ImportError:
        pass

    try:
        from inkflow_pdf.engine import pipeline  # type: ignore[import-not-found]

        fn = getattr(pipeline, "run_preflight", None)
        if callable(fn):
            return fn
    except ImportError:
        pass

    return None


def _resolve_conversion_fn() -> Callable[..., ConvertReport] | None:
    """Lazily resolve ``engine.pipeline.run_conversion``."""
    try:
        from inkflow_pdf.engine import pipeline  # type: ignore[import-not-found]

        fn = getattr(pipeline, "run_conversion", None)
        if callable(fn):
            return fn
    except ImportError:
        pass
    return None


class _WorkerSession:
    """Single-threaded engine execution loop with async stdin cancel delivery."""

    def __init__(self, channel: _IPCChannel, stdin_stream: TextIO) -> None:
        self._channel = channel
        self._stdin = stdin_stream
        self._cmd_queue: queue.Queue[IPCMessage | None] = queue.Queue()
        self._state_lock = threading.Lock()
        self._active_task_id: str | None = None
        self._active_cancel_event: threading.Event | None = None
        self._stop_requested = False
        self._hard_exit_timer: threading.Timer | None = None

    def _iter_stdin_lines(self) -> Iterator[str]:
        """Yield lines from stdin without holding a blocking Win32 ReadFile on idle pipes.

        On Windows synchronous anonymous pipes, a background thread blocked in
        ``ReadFile(STD_INPUT_HANDLE)`` holds the pipe's synchronous I/O lock,
        deadlocking ``libscipy_openblas64_.dll`` DllMain (``GetFileType``) on
        ``import numpy``. Probing with ``PeekNamedPipe`` first ensures ``os.read``
        is called only when buffered bytes are already available (<=10ms latency).
        """
        if sys.platform == "win32":
            fd: int | None = None
            handle: int | None = None
            try:
                fd = self._stdin.fileno()
                import msvcrt

                handle = msvcrt.get_osfhandle(fd)
            except Exception:
                fd = None
                handle = None

            if fd is not None and handle is not None:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.GetFileType.argtypes = [ctypes.c_void_p]
                kernel32.GetFileType.restype = ctypes.c_uint32
                FILE_TYPE_PIPE = 0x0003
                if kernel32.GetFileType(ctypes.c_void_p(handle)) == FILE_TYPE_PIPE:
                    kernel32.PeekNamedPipe.argtypes = [
                        ctypes.c_void_p,
                        ctypes.c_void_p,
                        ctypes.c_uint32,
                        ctypes.c_void_p,
                        ctypes.POINTER(ctypes.c_uint32),
                        ctypes.c_void_p,
                    ]
                    kernel32.PeekNamedPipe.restype = ctypes.c_bool
                    avail = ctypes.c_uint32(0)
                    buf = bytearray()
                    while not self._stop_requested:
                        avail.value = 0
                        ok = kernel32.PeekNamedPipe(
                            ctypes.c_void_p(handle),
                            None,
                            0,
                            None,
                            ctypes.byref(avail),
                            None,
                        )
                        if not ok:
                            if buf:
                                yield buf.decode("utf-8", errors="replace")
                                buf.clear()
                            return
                        if avail.value == 0:
                            time.sleep(0.01)
                            continue
                        chunk = os.read(fd, min(int(avail.value), 65536))
                        if not chunk:
                            if buf:
                                yield buf.decode("utf-8", errors="replace")
                                buf.clear()
                            return
                        buf.extend(chunk)
                        while True:
                            nl = buf.find(b"\n")
                            if nl < 0:
                                break
                            raw_line = bytes(buf[: nl + 1])
                            del buf[: nl + 1]
                            yield raw_line.decode("utf-8", errors="replace")
                    return

        for raw_line in self._stdin:
            if not raw_line:
                break
            yield raw_line

    def _arm_hard_exit_timer(
        self, delay_sec: float = 0.8, exit_code: int = 1
    ) -> threading.Timer:
        """Arm a daemon self-destruct timer if cooperative cancellation hangs."""
        with self._state_lock:
            if self._hard_exit_timer is not None:
                return self._hard_exit_timer
            timer = threading.Timer(delay_sec, os._exit, args=(exit_code,))
            timer.daemon = True
            timer.name = "worker-hard-exit-timer"
            timer.start()
            self._hard_exit_timer = timer
            return timer

    def _parent_kqueue_watcher_loop(self, parent_pid: int) -> None:
        """Monitor parent PID exit via macOS ``select.kqueue`` (``KQ_FILTER_PROC``)."""
        if parent_pid <= 1:
            self._stop_requested = True
            self._trigger_cancel("")
            self._arm_hard_exit_timer(0.8, exit_code=1)
            self._cmd_queue.put(None)
            return

        kq = None
        try:
            kq = select.kqueue()
            ev = select.kevent(
                parent_pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                fflags=select.KQ_NOTE_EXIT,
            )
            kq.control([ev], 0, 0)
            if os.getppid() != parent_pid:
                raise ProcessLookupError("Parent exited during kqueue registration")
            kq.control(None, 1, None)
        except Exception:
            pass
        finally:
            if kq is not None:
                try:
                    kq.close()
                except OSError:
                    pass

        if not self._stop_requested:
            self._stop_requested = True
            self._trigger_cancel("")
            self._arm_hard_exit_timer(0.8, exit_code=1)
            self._cmd_queue.put(None)

    def _start_darwin_parent_kqueue_watcher(self) -> None:
        if sys.platform != "darwin":
            return
        parent_pid = os.getppid()
        watcher = threading.Thread(
            target=self._parent_kqueue_watcher_loop,
            args=(parent_pid,),
            name="worker-darwin-kqueue-watchdog",
            daemon=True,
        )
        watcher.start()

    def _stdin_reader_loop(self) -> None:
        graceful = False
        try:
            for raw_line in self._iter_stdin_lines():
                if not raw_line:
                    break
                try:
                    msg = decode_line(raw_line)
                except IPCProtocolError as exc:
                    sys.stderr.write(f"[worker] malformed IPC line: {exc}\n")
                    sys.stderr.flush()
                    continue
                if msg is None:
                    continue

                if msg.type == MessageType.CANCEL:
                    self._trigger_cancel(msg.task_id)
                    continue
                if msg.type == MessageType.SHUTDOWN:
                    graceful = True
                    self._stop_requested = True
                    self._trigger_cancel("")
                    self._cmd_queue.put(msg)
                    break

                self._cmd_queue.put(msg)
        except Exception as exc:
            sys.stderr.write(f"[worker] stdin reader error: {exc}\n")
            sys.stderr.flush()
        finally:
            # Parent closed pipe -> cancel active work; arm hard exit on unexpected EOF
            self._stop_requested = True
            self._trigger_cancel("")
            if not graceful:
                self._arm_hard_exit_timer(0.8, exit_code=1)
            self._cmd_queue.put(None)

    def _trigger_cancel(self, task_id: str) -> None:
        with self._state_lock:
            if self._active_cancel_event is None:
                return
            if not task_id or self._active_task_id == task_id:
                self._active_cancel_event.set()

    def run(self) -> int:
        if sys.platform == "darwin":
            self._start_darwin_parent_kqueue_watcher()

        reader = threading.Thread(
            target=self._stdin_reader_loop,
            name="worker-stdin-reader",
            daemon=True,
        )
        reader.start()

        self._channel.send(
            make_ready_event(
                pid=os.getpid(),
                rss_mb=get_process_rss_mb(),
                version=__version__,
            )
        )

        while True:
            msg = self._cmd_queue.get()
            if msg is None or msg.type == MessageType.SHUTDOWN:
                break

            if msg.type == MessageType.PING:
                self._channel.send(
                    make_pong_event(msg.request_id, rss_mb=get_process_rss_mb())
                )
            elif msg.type == MessageType.PREFLIGHT:
                self._handle_preflight(msg)
            elif msg.type == MessageType.CONVERT:
                self._handle_convert(msg)
            else:
                self._channel.send(
                    make_error_event(
                        request_id=msg.request_id,
                        error_code=ErrorCode.ERR_CONVERSION_FAILED,
                        message=f"Unsupported worker command: {msg.type.value}",
                        task_id=msg.task_id,
                    )
                )

            if self._stop_requested:
                break

        return 0

    def _handle_preflight(self, msg: IPCMessage) -> None:
        payload = msg.payload
        pdf_path = str(payload.get("pdf_path", ""))
        password = str(payload.get("password", ""))
        full_scan = bool(payload.get("full_scan", False))

        preflight_fn = _resolve_preflight_fn()
        if preflight_fn is None:
            self._channel.send(
                make_error_event(
                    request_id=msg.request_id,
                    error_code=ErrorCode.ERR_CONVERSION_FAILED,
                    message="预检引擎模块尚未就绪（engine.preflight / engine.pipeline 不可用）",
                    task_id=msg.task_id,
                )
            )
            return

        try:
            effective_path = (
                normalize_long_path(pdf_path) if len(pdf_path) >= 240 else pdf_path
            )
            result = _call_adapted(
                preflight_fn,
                pdf_path=effective_path,
                password=password,
                full_scan=full_scan,
            )
            if not isinstance(result, FilePreflight):
                raise TypeError(
                    f"Expected FilePreflight, got {type(result).__name__}"
                )
            result.file_path = pdf_path
            if not result.file_name and pdf_path:
                result.file_name = Path(pdf_path).name
            self._channel.send(
                make_preflight_result(
                    request_id=msg.request_id,
                    preflight=result,
                    task_id=msg.task_id,
                    rss_mb=get_process_rss_mb(),
                )
            )
        except Exception as exc:
            tb = traceback.format_exc()
            sys.stderr.write(f"[worker] preflight error:\n{tb}\n")
            sys.stderr.flush()
            self._channel.send(
                make_error_event(
                    request_id=msg.request_id,
                    error_code=ErrorCode.ERR_CONVERSION_FAILED,
                    message=f"预检失败: {exc}",
                    task_id=msg.task_id,
                    details=tb[-2000:],
                )
            )

    def _handle_convert(self, msg: IPCMessage) -> None:
        payload = msg.payload
        task_id = msg.task_id or str(payload.get("task_id", ""))
        pdf_path = str(payload.get("pdf_path", ""))
        output_path = str(payload.get("output_path", ""))
        password = str(payload.get("password", ""))
        options = ConvertOptions.from_dict(payload.get("options"))
        raw_analyses = payload.get("page_analyses")
        page_analyses = (
            [PageAnalysis.from_dict(p) for p in raw_analyses]
            if isinstance(raw_analyses, list)
            else None
        )

        convert_fn = _resolve_conversion_fn()
        if convert_fn is None:
            self._channel.send(
                make_error_event(
                    request_id=msg.request_id,
                    error_code=ErrorCode.ERR_CONVERSION_FAILED,
                    message="转换引擎模块尚未就绪（engine.pipeline.run_conversion 不可用）",
                    task_id=task_id,
                )
            )
            return

        cancel_event = threading.Event()
        with self._state_lock:
            self._active_task_id = task_id
            self._active_cancel_event = cancel_event

        start_ts = time.perf_counter()

        def on_progress(progress: ConvertProgress | dict[str, Any]) -> None:
            if isinstance(progress, dict):
                prog = ConvertProgress.from_dict(progress)
            else:
                prog = progress
            if not prog.task_id:
                prog.task_id = task_id
            if prog.elapsed_sec <= 0.0:
                prog.elapsed_sec = round(time.perf_counter() - start_ts, 3)
            if prog.rss_mb <= 0.0:
                prog.rss_mb = get_process_rss_mb()
            self._channel.send(make_progress_event(msg.request_id, prog))

        try:
            report = _call_adapted(
                convert_fn,
                pdf_path=pdf_path,
                output_path=output_path,
                options=options,
                password=password,
                task_id=task_id,
                page_analyses=page_analyses,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )

            rss_now = get_process_rss_mb()
            peak_rss = max(rss_now, get_process_peak_rss_mb())

            if cancel_event.is_set() or (
                isinstance(report, ConvertReport)
                and (
                    report.status == QueueItemStatus.CANCELLED
                    or report.error_code == ErrorCode.ERR_CANCELLED
                )
            ):
                self._channel.send(
                    make_cancelled_event(
                        request_id=msg.request_id,
                        task_id=task_id,
                        rss_mb=rss_now,
                    )
                )
                return

            if not isinstance(report, ConvertReport):
                raise TypeError(
                    f"Expected ConvertReport, got {type(report).__name__}"
                )

            if not report.task_id:
                report.task_id = task_id
            if not report.source_path:
                report.source_path = pdf_path
            if report.elapsed_sec <= 0.0:
                report.elapsed_sec = round(time.perf_counter() - start_ts, 3)
            report.peak_rss_mb = max(report.peak_rss_mb, peak_rss)

            self._channel.send(
                make_convert_result(
                    request_id=msg.request_id,
                    report=report,
                    rss_mb=rss_now,
                )
            )
        except Exception as exc:
            if cancel_event.is_set():
                self._channel.send(
                    make_cancelled_event(
                        request_id=msg.request_id,
                        task_id=task_id,
                        rss_mb=get_process_rss_mb(),
                    )
                )
                return

            tb = traceback.format_exc()
            sys.stderr.write(f"[worker] convert error:\n{tb}\n")
            sys.stderr.flush()

            err_code = getattr(exc, "error_code", None)
            if not isinstance(err_code, ErrorCode):
                err_code = ErrorCode.ERR_CONVERSION_FAILED

            err_msg = str(exc).strip() or error_message_zh(err_code)
            report = ConvertReport(
                task_id=task_id,
                source_path=pdf_path,
                output_path="",
                status=QueueItemStatus.FAILED,
                error_code=err_code,
                error_message=err_msg,
                mode=options.mode,
                preset=options.preset,
                ocr_mode=options.ocr_mode,
                elapsed_sec=round(time.perf_counter() - start_ts, 3),
                peak_rss_mb=max(get_process_rss_mb(), get_process_peak_rss_mb()),
            )
            self._channel.send(
                make_convert_result(
                    request_id=msg.request_id,
                    report=report,
                    rss_mb=get_process_rss_mb(),
                )
            )
        finally:
            with self._state_lock:
                self._active_task_id = None
                self._active_cancel_event = None


def run_worker() -> int:
    """Entry point invoked by ``main.py --worker`` or ``python -m inkflow_pdf.worker_entry``."""
    _check_parent_pid_or_exit()
    _hide_macos_dock_icon()

    # Reconfigure stdin/stderr to UTF-8 safely across platforms
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stderr, "reconfigure"):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    ipc_out = _isolate_ipc_stdout()
    channel = _IPCChannel(ipc_out)
    session = _WorkerSession(channel, sys.stdin)
    try:
        return session.run()
    finally:
        try:
            ipc_out.flush()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(run_worker())
