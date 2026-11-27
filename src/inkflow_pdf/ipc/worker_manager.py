"""Subprocess WorkerManager for InkFlow PDF.

Architecture guarantees:
- Launches Qt-free worker subprocesses with ``CREATE_NO_WINDOW`` on Windows
  (supports both frozen ``sys.executable --worker`` and dev invocation).
- Dedicated background thread per worker continuously drains ``stderr`` into a
  2 MB rolling ``worker.log`` to eliminate Windows 4 KB pipe deadlocks.
- Two-stage <= 2.0 s cancellation: sends cooperative ``cancel`` first; if not
  acknowledged within 1.5 s, executes ``proc.kill()`` followed strictly by
  ``proc.wait(timeout=0.5)`` before removing ``~inkflow_*.tmp`` artifacts
  (preventing ``WinError 32`` handle races), then recycles the worker.
- Graceful worker recycling when a task exceeds 80 pages, worker RSS exceeds
  450 MB, or 20 files have been processed on the same subprocess.
- Crash isolation: unexpected worker exit marks only the affected task
  ``FAILED (ERR_WORKER_CRASH)`` and self-heals on subsequent tasks.
"""

from __future__ import annotations

import collections
import importlib.util
import os
import queue
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from inkflow_pdf.core.fs_utils import (
    DEFAULT_LOG_MAX_BYTES,
    RollingFileWriter,
    get_log_path,
    get_process_rss_mb,
    safe_remove,
)
from inkflow_pdf.core.models import (
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    DocKind,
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
    make_cancel_request,
    make_convert_request,
    make_ping_request,
    make_preflight_request,
    make_shutdown_request,
    new_request_id,
)

DEFAULT_CANCEL_GRACE_SEC = 1.5
DEFAULT_KILL_WAIT_SEC = 0.5
DEFAULT_RECYCLE_MAX_PAGES = 80
DEFAULT_RECYCLE_MAX_RSS_MB = 450.0
DEFAULT_RECYCLE_MAX_FILES = 20
DEFAULT_READY_TIMEOUT_SEC = 15.0


def build_worker_command(frozen: bool | None = None) -> list[str]:
    """Build the subprocess argv for launching the headless InkFlow worker."""
    is_frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if is_frozen:
        return [sys.executable, "--worker"]
    if importlib.util.find_spec("inkflow_pdf.__main__") is not None:
        return [sys.executable, "-m", "inkflow_pdf", "--worker"]
    return [sys.executable, "-m", "inkflow_pdf.worker_entry"]


@dataclass
class _WorkerSlot:
    """Encapsulates one live worker subprocess and its I/O drain threads."""

    slot_id: int
    proc: subprocess.Popen[str]
    events: queue.Queue[IPCMessage | None]
    stderr_tail: collections.deque[str]
    stdout_thread: threading.Thread
    stderr_thread: threading.Thread
    write_lock: threading.Lock = field(default_factory=threading.Lock)
    files_processed: int = 0
    last_rss_mb: float = 0.0
    alive: bool = True
    busy_task_id: str | None = None
    active_output_dir: Path | None = None
    pre_existing_temps: set[Path] = field(default_factory=set)
    explicit_tmp_path: Path | None = None
    cancel_requested: bool = False
    cancel_requested_at: float | None = None
    cancel_done_event: threading.Event = field(default_factory=threading.Event)

    @property
    def pid(self) -> int:
        return int(self.proc.pid)

    def send(self, msg: IPCMessage) -> bool:
        if self.proc.stdin is None or self.proc.poll() is not None:
            return False
        data = encode_message(msg)
        with self.write_lock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
                return True
            except OSError:
                return False


class WorkerManager:
    """Manages a pool of isolated headless PDF conversion worker subprocesses."""

    def __init__(
        self,
        max_workers: int = 1,
        *,
        worker_cmd: list[str] | None = None,
        worker_env: dict[str, str] | None = None,
        log_path: str | Path | None = None,
        log_max_bytes: int = DEFAULT_LOG_MAX_BYTES,
        cancel_grace_sec: float = DEFAULT_CANCEL_GRACE_SEC,
        kill_wait_sec: float = DEFAULT_KILL_WAIT_SEC,
        recycle_max_pages: int = DEFAULT_RECYCLE_MAX_PAGES,
        recycle_max_rss_mb: float = DEFAULT_RECYCLE_MAX_RSS_MB,
        recycle_max_files: int = DEFAULT_RECYCLE_MAX_FILES,
        ready_timeout_sec: float = DEFAULT_READY_TIMEOUT_SEC,
    ) -> None:
        self.max_workers = max(1, min(2, int(max_workers)))
        self._worker_cmd = list(worker_cmd) if worker_cmd is not None else None
        self._worker_env = dict(worker_env) if worker_env is not None else None
        self._cancel_grace_sec = float(cancel_grace_sec)
        self._kill_wait_sec = float(kill_wait_sec)
        self._recycle_max_pages = int(recycle_max_pages)
        self._recycle_max_rss_mb = float(recycle_max_rss_mb)
        self._recycle_max_files = int(recycle_max_files)
        self._ready_timeout_sec = float(ready_timeout_sec)

        resolved_log = Path(log_path) if log_path is not None else get_log_path("worker.log")
        self._log_writer = RollingFileWriter(resolved_log, max_bytes=log_max_bytes)

        self._pool_lock = threading.RLock()
        self._slot_sem = threading.Semaphore(self.max_workers)
        self._idle_slots: list[_WorkerSlot] = []
        self._busy_slots: dict[str, _WorkerSlot] = {}
        self._next_slot_id = 1
        self._closed = False

        # Observability counters (useful for diagnostics & unit tests)
        self.spawn_count = 0
        self.recycle_count = 0
        self.crash_count = 0

    def __enter__(self) -> WorkerManager:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.shutdown()

    def active_pids(self) -> list[int]:
        """Return PIDs of currently running worker subprocesses."""
        with self._pool_lock:
            slots = list(self._idle_slots) + list(self._busy_slots.values())
            return [s.pid for s in slots if s.proc.poll() is None]

    # ------------------------------------------------------------------
    # Subprocess lifecycle & I/O draining
    # ------------------------------------------------------------------

    def _spawn_slot(self) -> _WorkerSlot:
        cmd = self._worker_cmd if self._worker_cmd is not None else build_worker_command()
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if self._worker_env:
            env.update(self._worker_env)

        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        with self._pool_lock:
            slot_id = self._next_slot_id
            self._next_slot_id += 1
            self.spawn_count += 1

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=creationflags,
        )

        ev_queue: queue.Queue[IPCMessage | None] = queue.Queue()
        stderr_tail: collections.deque[str] = collections.deque(maxlen=40)

        def _drain_stdout() -> None:
            assert proc.stdout is not None
            try:
                for line in proc.stdout:
                    try:
                        msg = decode_line(line)
                    except IPCProtocolError as exc:
                        self._log_writer.writeline(
                            f"[slot-{slot_id} pid={proc.pid}] protocol error: {exc}"
                        )
                        continue
                    if msg is not None:
                        ev_queue.put(msg)
                    elif line.strip():
                        # Unexpected non-IPC stdout noise goes to worker.log
                        self._log_writer.writeline(
                            f"[slot-{slot_id} pid={proc.pid} stdout] {line.rstrip()}"
                        )
            except Exception as exc:
                self._log_writer.writeline(
                    f"[slot-{slot_id} pid={proc.pid}] stdout reader stopped: {exc}"
                )
            finally:
                ev_queue.put(None)

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            try:
                for line in proc.stderr:
                    stripped = line.rstrip("\r\n")
                    if stripped:
                        stderr_tail.append(stripped)
                    self._log_writer.write(
                        f"[slot-{slot_id} pid={proc.pid}] {line}"
                    )
            except Exception:
                pass

        t_out = threading.Thread(
            target=_drain_stdout,
            name=f"inkflow-worker-out-{slot_id}",
            daemon=True,
        )
        t_err = threading.Thread(
            target=_drain_stderr,
            name=f"inkflow-worker-err-{slot_id}",
            daemon=True,
        )
        t_out.start()
        t_err.start()

        slot = _WorkerSlot(
            slot_id=slot_id,
            proc=proc,
            events=ev_queue,
            stderr_tail=stderr_tail,
            stdout_thread=t_out,
            stderr_thread=t_err,
        )

        # Wait for READY handshake
        deadline = time.monotonic() + self._ready_timeout_sec
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._terminate_slot(slot, force=True)
                raise RuntimeError("Worker subprocess timed out waiting for READY")
            try:
                msg = slot.events.get(timeout=min(0.25, remaining))
            except queue.Empty:
                if proc.poll() is not None:
                    self._terminate_slot(slot, force=True)
                    tail = "\n".join(slot.stderr_tail)
                    raise RuntimeError(
                        f"Worker exited during startup (code={proc.returncode}): {tail}"
                    )
                continue
            if msg is None:
                self._terminate_slot(slot, force=True)
                tail = "\n".join(slot.stderr_tail)
                raise RuntimeError(
                    f"Worker closed stdout before READY (code={proc.poll()}): {tail}"
                )
            if msg.type == MessageType.READY:
                slot.last_rss_mb = float(msg.payload.get("rss_mb", 0.0))
                return slot

    def _acquire_slot(self, task_key: str) -> _WorkerSlot:
        self._slot_sem.acquire()
        try:
            with self._pool_lock:
                if self._closed:
                    raise RuntimeError("WorkerManager is shut down")
                slot: _WorkerSlot | None = None
                while self._idle_slots:
                    candidate = self._idle_slots.pop()
                    if candidate.alive and candidate.proc.poll() is None:
                        slot = candidate
                        break
                    self._terminate_slot(candidate, force=True)

            if slot is None:
                slot = self._spawn_slot()

            with self._pool_lock:
                slot.busy_task_id = task_key
                slot.cancel_requested = False
                slot.cancel_requested_at = None
                slot.cancel_done_event.clear()
                self._busy_slots[task_key] = slot
            return slot
        except Exception:
            self._slot_sem.release()
            raise

    def _release_slot(
        self,
        task_key: str,
        slot: _WorkerSlot,
        *,
        recycle: bool = False,
        crashed: bool = False,
    ) -> None:
        with self._pool_lock:
            self._busy_slots.pop(task_key, None)
            slot.busy_task_id = None
            slot.active_output_dir = None
            slot.pre_existing_temps.clear()
            slot.explicit_tmp_path = None
            slot.cancel_done_event.set()
            should_kill = recycle or crashed or self._closed or (slot.proc.poll() is not None)
            if not should_kill:
                self._idle_slots.append(slot)
            else:
                if recycle and not crashed:
                    self.recycle_count += 1

        if should_kill:
            self._terminate_slot(slot, force=crashed)

        self._slot_sem.release()

    def _terminate_slot(
        self,
        slot: _WorkerSlot,
        *,
        force: bool = False,
        grace_sec: float = 0.8,
    ) -> None:
        slot.alive = False
        proc = slot.proc
        if proc.poll() is None:
            if not force:
                slot.send(make_shutdown_request())
                try:
                    proc.wait(timeout=grace_sec)
                except subprocess.TimeoutExpired:
                    pass
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=self._kill_wait_sec)
                except subprocess.TimeoutExpired:
                    pass
        else:
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass

        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def _snapshot_temps(self, output_path: str | Path) -> tuple[Path | None, set[Path]]:
        if not output_path:
            return None, set()
        out_dir = Path(output_path).parent
        if not out_dir.is_dir():
            return out_dir, set()
        return out_dir, set(out_dir.glob("~inkflow_*.tmp"))

    def _cleanup_task_temps(self, slot: _WorkerSlot) -> None:
        if slot.explicit_tmp_path is not None:
            safe_remove(slot.explicit_tmp_path)
        if slot.active_output_dir is not None and slot.active_output_dir.is_dir():
            for candidate in slot.active_output_dir.glob("~inkflow_*.tmp"):
                if candidate not in slot.pre_existing_temps:
                    safe_remove(candidate)

    def _should_recycle(
        self,
        slot: _WorkerSlot,
        *,
        task_pages: int = 0,
        reported_rss_mb: float = 0.0,
    ) -> bool:
        if slot.proc.poll() is not None:
            return True
        if task_pages > self._recycle_max_pages:
            return True
        if slot.files_processed >= self._recycle_max_files:
            return True
        live_rss = get_process_rss_mb(slot.pid)
        rss = max(reported_rss_mb, live_rss, slot.last_rss_mb)
        slot.last_rss_mb = rss
        if rss > self._recycle_max_rss_mb:
            return True
        return False

    # ------------------------------------------------------------------
    # Public operations
    # ------------------------------------------------------------------

    def ping(self, timeout: float = 5.0) -> float:
        """Ping a worker and return its reported RSS in MiB."""
        req_id = new_request_id()
        task_key = f"ping:{req_id}"
        slot = self._acquire_slot(task_key)
        crashed = False
        try:
            if not slot.send(make_ping_request(req_id)):
                crashed = True
                raise RuntimeError("Failed to send PING to worker")
            deadline = time.monotonic() + timeout
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    crashed = True
                    raise TimeoutError("Worker PING timed out")
                msg = slot.events.get(timeout=rem)
                if msg is None:
                    crashed = True
                    raise RuntimeError("Worker crashed during PING")
                if msg.type == MessageType.PONG and msg.request_id == req_id:
                    return float(msg.payload.get("rss_mb", 0.0))
        finally:
            self._release_slot(task_key, slot, crashed=crashed)

    def preflight(
        self,
        pdf_path: str | Path,
        password: str = "",
        full_scan: bool = False,
        timeout: float = 30.0,
    ) -> FilePreflight:
        """Run isolated PDF preflight in a worker subprocess."""
        req_id = new_request_id()
        task_key = f"preflight:{req_id}"
        path_str = str(pdf_path)
        slot = self._acquire_slot(task_key)
        crashed = False
        recycle = False

        try:
            msg_out = make_preflight_request(
                pdf_path=path_str,
                password=password,
                full_scan=full_scan,
                request_id=req_id,
                task_id=task_key,
            )
            if not slot.send(msg_out):
                crashed = True
                return self._crash_preflight(path_str, slot, "无法向工作进程发送预检请求")

            deadline = time.monotonic() + timeout
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    crashed = True
                    return FilePreflight(
                        file_path=path_str,
                        doc_kind=DocKind.CORRUPTED,
                        error_code=ErrorCode.ERR_WORKER_CRASH,
                        error_message="预检超时，已自动重启工作进程",
                    )
                try:
                    ev = slot.events.get(timeout=min(0.25, rem))
                except queue.Empty:
                    if slot.proc.poll() is not None:
                        crashed = True
                        return self._crash_preflight(path_str, slot)
                    continue

                if ev is None:
                    crashed = True
                    return self._crash_preflight(path_str, slot)

                if ev.request_id and ev.request_id != req_id:
                    continue

                if ev.type == MessageType.PREFLIGHT_RESULT:
                    rss = float(ev.payload.get("rss_mb", 0.0))
                    recycle = self._should_recycle(slot, reported_rss_mb=rss)
                    return FilePreflight.from_dict(ev.payload.get("preflight") or {})

                if ev.type == MessageType.ERROR:
                    code = ErrorCode(
                        ev.payload.get("error_code", ErrorCode.ERR_CONVERSION_FAILED.value)
                    )
                    return FilePreflight(
                        file_path=path_str,
                        doc_kind=DocKind.CORRUPTED,
                        error_code=code,
                        error_message=str(ev.payload.get("message", "")),
                    )
        finally:
            if crashed:
                with self._pool_lock:
                    self.crash_count += 1
            self._release_slot(task_key, slot, recycle=recycle, crashed=crashed)

    def convert(
        self,
        task_id: str,
        pdf_path: str | Path,
        output_path: str | Path,
        options: ConvertOptions,
        *,
        password: str = "",
        page_analyses: list[PageAnalysis] | None = None,
        on_progress: Callable[[ConvertProgress], None] | None = None,
        tmp_path: str | Path | None = None,
        timeout: float | None = None,
    ) -> ConvertReport:
        """Execute one PDF conversion inside an isolated worker subprocess."""
        req_id = new_request_id()
        task_key = task_id or req_id
        pdf_str = str(pdf_path)
        out_str = str(output_path)
        start_ts = time.perf_counter()

        slot = self._acquire_slot(task_key)
        out_dir, pre_temps = self._snapshot_temps(out_str)
        slot.active_output_dir = out_dir
        slot.pre_existing_temps = pre_temps
        slot.explicit_tmp_path = Path(tmp_path) if tmp_path is not None else None

        crashed = False
        recycle = False
        deadline = (time.monotonic() + timeout) if timeout is not None else None

        try:
            req = make_convert_request(
                task_id=task_key,
                pdf_path=pdf_str,
                output_path=out_str,
                options=options,
                password=password,
                page_analyses=page_analyses,
                request_id=req_id,
            )
            if not slot.send(req):
                crashed = True
                return self._crash_report(task_key, pdf_str, options, start_ts, slot)

            while True:
                # Two-stage cancel watchdog: if cancel was requested, enforce <= 1.5s grace
                if slot.cancel_requested:
                    if slot.cancel_requested_at is None:
                        slot.cancel_requested_at = time.monotonic()
                    elapsed_cancel = time.monotonic() - slot.cancel_requested_at
                    if elapsed_cancel >= self._cancel_grace_sec:
                        # Stage 2: kill -> MUST wait(timeout=0.5) -> cleanup .tmp -> recycle
                        recycle = True
                        self._force_kill_and_cleanup(slot)
                        return ConvertReport(
                            task_id=task_key,
                            source_path=pdf_str,
                            output_path="",
                            status=QueueItemStatus.CANCELLED,
                            error_code=ErrorCode.ERR_CANCELLED,
                            error_message=error_message_zh(ErrorCode.ERR_CANCELLED),
                            mode=options.mode,
                            preset=options.preset,
                            ocr_mode=options.ocr_mode,
                            elapsed_sec=round(time.perf_counter() - start_ts, 3),
                        )

                if deadline is not None and time.monotonic() >= deadline:
                    crashed = True
                    self._force_kill_and_cleanup(slot)
                    return ConvertReport(
                        task_id=task_key,
                        source_path=pdf_str,
                        output_path="",
                        status=QueueItemStatus.FAILED,
                        error_code=ErrorCode.ERR_WORKER_CRASH,
                        error_message="转换任务超时，已终止并回收工作进程",
                        mode=options.mode,
                        preset=options.preset,
                        ocr_mode=options.ocr_mode,
                        elapsed_sec=round(time.perf_counter() - start_ts, 3),
                    )

                poll_step = 0.05 if slot.cancel_requested else 0.1
                try:
                    ev = slot.events.get(timeout=poll_step)
                except queue.Empty:
                    if slot.proc.poll() is not None:
                        # Drain any final queued message before declaring crash
                        try:
                            ev = slot.events.get_nowait()
                        except queue.Empty:
                            if slot.cancel_requested:
                                recycle = True
                                self._wait_and_cleanup(slot)
                                return self._cancelled_report(
                                    task_key, pdf_str, options, start_ts
                                )
                            crashed = True
                            self._wait_and_cleanup(slot)
                            return self._crash_report(
                                task_key, pdf_str, options, start_ts, slot
                            )
                    else:
                        continue

                if ev is None:
                    if slot.cancel_requested:
                        recycle = True
                        self._wait_and_cleanup(slot)
                        return self._cancelled_report(
                            task_key, pdf_str, options, start_ts
                        )
                    crashed = True
                    self._wait_and_cleanup(slot)
                    return self._crash_report(
                        task_key, pdf_str, options, start_ts, slot
                    )

                if ev.request_id and ev.request_id != req_id:
                    continue

                if ev.type == MessageType.PROGRESS:
                    prog = ConvertProgress.from_dict(ev.payload.get("progress") or {})
                    if not prog.task_id:
                        prog.task_id = task_key
                    if prog.rss_mb > slot.last_rss_mb:
                        slot.last_rss_mb = prog.rss_mb
                    if on_progress is not None:
                        try:
                            on_progress(prog)
                        except Exception:
                            pass
                    continue

                if ev.type == MessageType.CANCELLED:
                    self._cleanup_task_temps(slot)
                    rss = float(ev.payload.get("rss_mb", 0.0))
                    recycle = self._should_recycle(slot, reported_rss_mb=rss)
                    return self._cancelled_report(
                        task_key, pdf_str, options, start_ts
                    )

                if ev.type == MessageType.CONVERT_RESULT:
                    report = ConvertReport.from_dict(ev.payload.get("report") or {})
                    if not report.task_id:
                        report.task_id = task_key
                    if not report.source_path:
                        report.source_path = pdf_str
                    if report.elapsed_sec <= 0.0:
                        report.elapsed_sec = round(time.perf_counter() - start_ts, 3)

                    slot.files_processed += 1
                    rss = max(
                        float(ev.payload.get("rss_mb", 0.0)),
                        float(report.peak_rss_mb),
                    )
                    task_pages = max(report.total_pages, report.converted_pages)
                    recycle = self._should_recycle(
                        slot,
                        task_pages=task_pages,
                        reported_rss_mb=rss,
                    )
                    return report

                if ev.type == MessageType.ERROR:
                    err_code_raw = ev.payload.get(
                        "error_code", ErrorCode.ERR_CONVERSION_FAILED.value
                    )
                    try:
                        err_code = ErrorCode(err_code_raw)
                    except ValueError:
                        err_code = ErrorCode.ERR_CONVERSION_FAILED
                    return ConvertReport(
                        task_id=task_key,
                        source_path=pdf_str,
                        output_path="",
                        status=QueueItemStatus.FAILED,
                        error_code=err_code,
                        error_message=str(ev.payload.get("message", ""))
                        or error_message_zh(err_code),
                        mode=options.mode,
                        preset=options.preset,
                        ocr_mode=options.ocr_mode,
                        elapsed_sec=round(time.perf_counter() - start_ts, 3),
                    )
        finally:
            if crashed:
                with self._pool_lock:
                    self.crash_count += 1
            self._release_slot(task_key, slot, recycle=recycle, crashed=crashed)

    def cancel(self, task_id: str | None = None) -> bool:
        """Request two-stage cancellation for a running task (or all running tasks).

        Sends Stage 1 cooperative ``cancel`` IPC immediately; the running
        ``convert()`` loop escalates to Stage 2 ``kill()`` + ``wait(0.5)`` +
        ``.tmp`` cleanup if not acknowledged within ``cancel_grace_sec`` (1.5s).
        """
        with self._pool_lock:
            if task_id is None:
                targets = list(self._busy_slots.values())
            else:
                slot = self._busy_slots.get(task_id)
                targets = [slot] if slot is not None else []

        if not targets:
            return False

        now = time.monotonic()
        for slot in targets:
            if not slot.cancel_requested:
                slot.cancel_requested_at = now
                slot.cancel_requested = True
            slot.send(make_cancel_request(task_id=slot.busy_task_id or ""))
        return True

    def cancel_all(self) -> None:
        """Cancel all active tasks."""
        self.cancel(None)

    def shutdown(self, timeout: float = 2.0) -> None:
        """Gracefully stop all idle and busy worker processes."""
        with self._pool_lock:
            self._closed = True
            busy = list(self._busy_slots.values())
            idle = list(self._idle_slots)
            self._idle_slots.clear()

        for slot in busy:
            slot.cancel_requested = True
            slot.send(make_cancel_request(task_id=slot.busy_task_id or ""))

        for slot in idle:
            self._terminate_slot(slot, force=False, grace_sec=min(0.8, timeout))

        deadline = time.monotonic() + timeout
        for slot in busy:
            rem = max(0.0, deadline - time.monotonic())
            if not slot.cancel_done_event.wait(timeout=rem):
                self._force_kill_and_cleanup(slot)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _force_kill_and_cleanup(self, slot: _WorkerSlot) -> None:
        """Stage 2 forced termination: kill -> wait(0.5s) -> clean .tmp."""
        proc = slot.proc
        slot.alive = False
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=self._kill_wait_sec)
        except subprocess.TimeoutExpired:
            pass
        # Only delete .tmp AFTER proc.wait() guarantees OS handle release!
        self._cleanup_task_temps(slot)

    def _wait_and_cleanup(self, slot: _WorkerSlot) -> None:
        proc = slot.proc
        slot.alive = False
        try:
            proc.wait(timeout=self._kill_wait_sec)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=self._kill_wait_sec)
            except (OSError, subprocess.TimeoutExpired):
                pass
        self._cleanup_task_temps(slot)

    @staticmethod
    def _cancelled_report(
        task_id: str,
        pdf_path: str,
        options: ConvertOptions,
        start_ts: float,
    ) -> ConvertReport:
        return ConvertReport(
            task_id=task_id,
            source_path=pdf_path,
            output_path="",
            status=QueueItemStatus.CANCELLED,
            error_code=ErrorCode.ERR_CANCELLED,
            error_message=error_message_zh(ErrorCode.ERR_CANCELLED),
            mode=options.mode,
            preset=options.preset,
            ocr_mode=options.ocr_mode,
            elapsed_sec=round(time.perf_counter() - start_ts, 3),
        )

    @staticmethod
    def _crash_report(
        task_id: str,
        pdf_path: str,
        options: ConvertOptions,
        start_ts: float,
        slot: _WorkerSlot,
    ) -> ConvertReport:
        code = slot.proc.poll()
        tail = " | ".join(list(slot.stderr_tail)[-3:])
        detail = f" (exit={code})" if code is not None else ""
        if tail:
            detail += f": {tail[:240]}"
        return ConvertReport(
            task_id=task_id,
            source_path=pdf_path,
            output_path="",
            status=QueueItemStatus.FAILED,
            error_code=ErrorCode.ERR_WORKER_CRASH,
            error_message=f"{error_message_zh(ErrorCode.ERR_WORKER_CRASH)}{detail}",
            mode=options.mode,
            preset=options.preset,
            ocr_mode=options.ocr_mode,
            elapsed_sec=round(time.perf_counter() - start_ts, 3),
        )

    @staticmethod
    def _crash_preflight(
        pdf_path: str, slot: _WorkerSlot, prefix: str | None = None
    ) -> FilePreflight:
        code = slot.proc.poll()
        msg = prefix or error_message_zh(ErrorCode.ERR_WORKER_CRASH)
        if code is not None:
            msg = f"{msg} (exit={code})"
        return FilePreflight(
            file_path=pdf_path,
            doc_kind=DocKind.CORRUPTED,
            error_code=ErrorCode.ERR_WORKER_CRASH,
            error_message=msg,
        )


__all__ = [
    "DEFAULT_CANCEL_GRACE_SEC",
    "DEFAULT_KILL_WAIT_SEC",
    "DEFAULT_READY_TIMEOUT_SEC",
    "DEFAULT_RECYCLE_MAX_FILES",
    "DEFAULT_RECYCLE_MAX_PAGES",
    "DEFAULT_RECYCLE_MAX_RSS_MB",
    "WorkerManager",
    "build_worker_command",
]
