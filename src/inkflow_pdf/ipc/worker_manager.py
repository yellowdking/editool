"""Subprocess WorkerManager for EdiTool.

Architecture guarantees:
- Launches Qt-free worker subprocesses with ``CREATE_NO_WINDOW`` on Windows
  (supports both frozen ``sys.executable --worker`` and dev invocation).
- Preserves PyInstaller ``_PYI_*`` environment variables so ``--onefile``
  ``--worker`` subprocesses reuse the parent's extracted ``%TEMP%\\_MEIxxxxxx``
  directory with zero duplicate extraction overhead.
- Four-layer zero-``%TEMP%\\_MEI*``-leak closure:
  1) Post-spawn ``_pool_lock`` recheck of ``self._closed`` in ``_acquire_slot()``
     (and ``READY`` handshake polling) eliminates lock-outside orphan worker races.
  2) Responsive ``preflight()`` 0.1 s loop checks ``self._closed`` and
     ``slot.cancel_requested`` to abort immediately on window close.
  3) Deterministic pipe closure + ``join(timeout=0.2)`` I/O thread draining after
     ``proc.wait()`` plus ``atexit.register(self.shutdown)``.
  4) Kernel-level 64-bit Win32 anonymous Job Object
     (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK``)
     bound strictly to ``--worker`` child handles only (never the GUI process,
     so ``os.startfile`` Word/Explorer processes survive app exit).
- Dedicated background thread per worker continuously drains ``stderr`` into a
  2 MB rolling ``worker.log`` to eliminate Windows 4 KB pipe deadlocks.
- Two-stage <= 2.0 s cancellation: sends cooperative ``cancel`` first; if not
  acknowledged within 1.5 s, executes ``proc.kill()`` followed strictly by
  ``proc.wait(timeout=0.5)`` before removing ``~inkflow_*.tmp`` artifacts.
"""

from __future__ import annotations

import atexit
import collections
import importlib.util
import os
import queue
import signal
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
DEFAULT_RECYCLE_MAX_PAGES = 200
DEFAULT_RECYCLE_MAX_RSS_MB = 2048.0
DEFAULT_RECYCLE_MAX_FILES = 20
DEFAULT_READY_TIMEOUT_SEC = 15.0

# ---------------------------------------------------------------------------
# Win32 64-bit Job Object Kernel Safety Net (worker handles ONLY)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _JOB_OBJECT_LIMIT_BREAKAWAY_OK = 0x00000800
    _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    _JobObjectExtendedLimitInformation = 9
    _HANDLE_FLAG_INHERIT = 0x00000001
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    class _IO_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_uint64),
            ("WriteOperationCount", ctypes.c_uint64),
            ("OtherOperationCount", ctypes.c_uint64),
            ("ReadTransferCount", ctypes.c_uint64),
            ("WriteTransferCount", ctypes.c_uint64),
            ("OtherTransferCount", ctypes.c_uint64),
        ]

    class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", _IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]


def _create_worker_job_object() -> int | None:
    """Create a non-inheritable anonymous Win32 Job Object with KILL_ON_JOB_CLOSE."""
    if sys.platform != "win32":
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        kernel32.SetHandleInformation.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
        ]
        kernel32.SetHandleInformation.restype = wintypes.BOOL
        kernel32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        kernel32.SetInformationJobObject.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        h_job = kernel32.CreateJobObjectW(None, None)
        if not h_job:
            return None

        # Never allow worker subprocesses to inherit a handle to the Job Object,
        # otherwise KILL_ON_JOB_CLOSE would not fire when parent dies abruptly.
        kernel32.SetHandleInformation(h_job, _HANDLE_FLAG_INHERIT, 0)

        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        ok = kernel32.SetInformationJobObject(
            h_job,
            _JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        )
        if not ok:
            # Fallback without BREAKAWAY_OK in restricted nested job containers
            info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            ok = kernel32.SetInformationJobObject(
                h_job,
                _JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
        if not ok:
            kernel32.CloseHandle(h_job)
            return None
        return int(h_job)
    except Exception:
        return None


def _assign_proc_to_job(job_handle: int | None, proc: subprocess.Popen[str]) -> bool:
    """Assign ONLY the spawned worker subprocess handle to ``job_handle``."""
    if sys.platform != "win32" or not job_handle:
        return False
    try:
        proc_handle = int(getattr(proc, "_handle", 0) or 0)
        if not proc_handle:
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
        return bool(
            kernel32.AssignProcessToJobObject(
                wintypes.HANDLE(job_handle),
                wintypes.HANDLE(proc_handle),
            )
        )
    except Exception:
        return False


def _close_job_object(job_handle: int | None) -> None:
    """Close ``job_handle``, triggering kernel cleanup of any remaining job processes."""
    if sys.platform != "win32" or not job_handle:
        return
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(wintypes.HANDLE(job_handle))
    except Exception:
        pass


def is_pid_in_job(pid: int, job_handle: int | None) -> bool:
    """Return True if ``pid`` belongs to ``job_handle`` (Win32 diagnostic/test helper)."""
    if sys.platform != "win32" or not job_handle or pid <= 0:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.IsProcessInJob.argtypes = [
            wintypes.HANDLE,
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.BOOL),
        ]
        kernel32.IsProcessInJob.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        h_proc = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not h_proc:
            return False
        try:
            result = wintypes.BOOL(False)
            if not kernel32.IsProcessInJob(
                h_proc,
                wintypes.HANDLE(job_handle),
                ctypes.byref(result),
            ):
                return False
            return bool(result.value)
        finally:
            kernel32.CloseHandle(h_proc)
    except Exception:
        return False


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Force-terminate a worker subprocess (and its POSIX process group if detached)."""
    if sys.platform != "win32":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except Exception:
            pass
    try:
        proc.kill()
    except OSError:
        pass


def build_worker_command(frozen: bool | None = None) -> list[str]:
    """Build the subprocess argv for launching the headless EdiTool worker."""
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
    job_assigned: bool = False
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
            except (OSError, ValueError):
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
        self.max_workers = max(1, min(4, int(max_workers)))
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
        self._job_handle: int | None = _create_worker_job_object()

        # Observability counters (useful for diagnostics & unit tests)
        self.spawn_count = 0
        self.recycle_count = 0
        self.crash_count = 0

        atexit.register(self.shutdown)

    def __enter__(self) -> WorkerManager:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.shutdown()

    @property
    def has_job_object(self) -> bool:
        """Return True if a Win32 Job Object is active for worker containment."""
        return bool(self._job_handle)

    def is_pid_in_job(self, pid: int) -> bool:
        """Check whether ``pid`` is assigned to this manager's Win32 Job Object."""
        with self._pool_lock:
            job_h = self._job_handle
        return is_pid_in_job(pid, job_h)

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
        # IRON RULE: Preserve os.environ (especially _PYI_APPLICATION_HOME_DIR,
        # _PYI_ARCHIVE_FILE, _PYI_PARENT_PROCESS_LEVEL) and NEVER set
        # PYINSTALLER_RESET_ENVIRONMENT so --onefile --worker reuses parent _MEIPASS!
        env = os.environ.copy()
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
        if self._worker_env:
            env.update(self._worker_env)

        creationflags = 0
        start_new_session = sys.platform != "win32"
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        else:
            env["EDITOOL_PARENT_PID"] = str(os.getpid())

        with self._pool_lock:
            if self._closed:
                raise RuntimeError("WorkerManager is shut down")
            slot_id = self._next_slot_id
            self._next_slot_id += 1
            self.spawn_count += 1
            job_h = self._job_handle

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
            start_new_session=start_new_session,
        )

        # Bind strictly the worker child handle (never parent GUI!) to Job Object
        job_assigned = _assign_proc_to_job(job_h, proc)

        ev_queue: queue.Queue[IPCMessage | None] = queue.Queue()
        stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
        slot_ref: list[_WorkerSlot] = []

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
                if not slot_ref or slot_ref[0].alive:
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

        slot = _WorkerSlot(
            slot_id=slot_id,
            proc=proc,
            events=ev_queue,
            stderr_tail=stderr_tail,
            stdout_thread=t_out,
            stderr_thread=t_err,
            job_assigned=job_assigned,
        )
        slot_ref.append(slot)
        t_out.start()
        t_err.start()

        # Wait for READY handshake (aborting immediately if manager shuts down)
        deadline = time.monotonic() + self._ready_timeout_sec
        while True:
            if self._closed:
                self._terminate_slot(slot, force=True)
                raise RuntimeError("WorkerManager is shut down")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._terminate_slot(slot, force=True)
                raise RuntimeError("Worker subprocess timed out waiting for READY")
            try:
                msg = slot.events.get(timeout=min(0.1, remaining))
            except queue.Empty:
                if self._closed:
                    self._terminate_slot(slot, force=True)
                    raise RuntimeError("WorkerManager is shut down")
                if proc.poll() is not None:
                    self._terminate_slot(slot, force=True)
                    tail = "\n".join(slot.stderr_tail)
                    raise RuntimeError(
                        f"Worker exited during startup (code={proc.returncode}): {tail}"
                    )
                continue
            if msg is None:
                self._terminate_slot(slot, force=True)
                if self._closed:
                    raise RuntimeError("WorkerManager is shut down")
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

            # Layer 1 race guard: re-verify _closed after lock-outside _spawn_slot()
            closed_after_spawn = False
            with self._pool_lock:
                if self._closed:
                    closed_after_spawn = True
                else:
                    slot.busy_task_id = task_key
                    slot.cancel_requested = False
                    slot.cancel_requested_at = None
                    slot.cancel_done_event.clear()
                    self._busy_slots[task_key] = slot

            if closed_after_spawn:
                self._terminate_slot(slot, force=True)
                raise RuntimeError("WorkerManager is shut down")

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
                if recycle and not crashed and not self._closed:
                    self.recycle_count += 1

        if should_kill:
            self._terminate_slot(slot, force=(crashed or self._closed))

        self._slot_sem.release()

    def _close_pipes_and_join_threads(self, slot: _WorkerSlot, join_timeout: float = 0.2) -> None:
        proc = slot.proc
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass

        cur = threading.current_thread()
        for th in (slot.stdout_thread, slot.stderr_thread):
            if th is not cur and th.is_alive():
                th.join(timeout=join_timeout)

    def _terminate_slot(
        self,
        slot: _WorkerSlot,
        *,
        force: bool = False,
        grace_sec: float = 0.3,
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
                _kill_process_tree(proc)
                try:
                    proc.wait(timeout=max(self._kill_wait_sec, 0.5))
                except subprocess.TimeoutExpired:
                    pass
        else:
            try:
                proc.wait(timeout=0.1)
            except subprocess.TimeoutExpired:
                pass

        self._close_pipes_and_join_threads(slot, join_timeout=0.2)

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
                if self._closed or slot.cancel_requested:
                    self._terminate_slot(slot, force=True)
                    raise RuntimeError("WorkerManager is shut down")
                rem = deadline - time.monotonic()
                if rem <= 0:
                    crashed = True
                    raise TimeoutError("Worker PING timed out")
                try:
                    msg = slot.events.get(timeout=min(0.1, rem))
                except queue.Empty:
                    if slot.proc.poll() is not None:
                        crashed = True
                        raise RuntimeError("Worker crashed during PING")
                    continue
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
                # Layer 2 guard: abort preflight immediately on shutdown or cancel
                if self._closed or slot.cancel_requested:
                    recycle = True
                    self._terminate_slot(slot, force=True)
                    return FilePreflight(
                        file_path=path_str,
                        doc_kind=DocKind.CORRUPTED,
                        error_code=ErrorCode.ERR_CANCELLED,
                        error_message=error_message_zh(ErrorCode.ERR_CANCELLED),
                    )

                rem = deadline - time.monotonic()
                if rem <= 0:
                    crashed = True
                    self._terminate_slot(slot, force=True)
                    return FilePreflight(
                        file_path=path_str,
                        doc_kind=DocKind.CORRUPTED,
                        error_code=ErrorCode.ERR_WORKER_CRASH,
                        error_message="预检超时，已自动重启工作进程",
                    )
                try:
                    ev = slot.events.get(timeout=min(0.1, rem))
                except queue.Empty:
                    if self._closed or slot.cancel_requested:
                        recycle = True
                        self._terminate_slot(slot, force=True)
                        return FilePreflight(
                            file_path=path_str,
                            doc_kind=DocKind.CORRUPTED,
                            error_code=ErrorCode.ERR_CANCELLED,
                            error_message=error_message_zh(ErrorCode.ERR_CANCELLED),
                        )
                    if slot.proc.poll() is not None:
                        crashed = True
                        return self._crash_preflight(path_str, slot)
                    continue

                if ev is None:
                    if self._closed or slot.cancel_requested:
                        recycle = True
                        self._terminate_slot(slot, force=True)
                        return FilePreflight(
                            file_path=path_str,
                            doc_kind=DocKind.CORRUPTED,
                            error_code=ErrorCode.ERR_CANCELLED,
                            error_message=error_message_zh(ErrorCode.ERR_CANCELLED),
                        )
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
                if slot.cancel_requested or self._closed:
                    if not slot.cancel_requested:
                        slot.cancel_requested = True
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

                poll_step = 0.05 if (slot.cancel_requested or self._closed) else 0.1
                try:
                    ev = slot.events.get(timeout=poll_step)
                except queue.Empty:
                    if slot.proc.poll() is not None:
                        # Drain any final queued message before declaring crash
                        try:
                            ev = slot.events.get_nowait()
                        except queue.Empty:
                            if slot.cancel_requested or self._closed:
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
                    if slot.cancel_requested or self._closed:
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
        """Request two-stage cancellation for a running task (or all running tasks)."""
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
        """Deterministically stop all idle and busy worker processes and release handles."""
        with self._pool_lock:
            already_closed = self._closed
            self._closed = True
            busy = list(self._busy_slots.values())
            idle = list(self._idle_slots)
            self._idle_slots.clear()

        if already_closed and not busy and not idle:
            with self._pool_lock:
                job_h = self._job_handle
                self._job_handle = None
            _close_job_object(job_h)
            try:
                atexit.unregister(self.shutdown)
            except Exception:
                pass
            return

        now = time.monotonic()
        for slot in busy:
            if not slot.cancel_requested:
                slot.cancel_requested_at = now
                slot.cancel_requested = True
            slot.send(make_cancel_request(task_id=slot.busy_task_id or ""))
            slot.send(make_shutdown_request())

        for slot in idle:
            self._terminate_slot(slot, force=False, grace_sec=min(0.3, timeout))

        deadline = time.monotonic() + timeout
        for slot in busy:
            rem = max(0.0, deadline - time.monotonic())
            if not slot.cancel_done_event.wait(timeout=rem):
                self._force_kill_and_cleanup(slot)
            self._terminate_slot(slot, force=True)

        with self._pool_lock:
            job_h = self._job_handle
            self._job_handle = None
        _close_job_object(job_h)

        try:
            atexit.unregister(self.shutdown)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _force_kill_and_cleanup(self, slot: _WorkerSlot) -> None:
        """Stage 2 forced termination: kill -> wait(0.5s) -> clean .tmp -> drain pipes."""
        proc = slot.proc
        slot.alive = False
        if proc.poll() is None:
            _kill_process_tree(proc)
        try:
            proc.wait(timeout=max(self._kill_wait_sec, 0.5))
        except subprocess.TimeoutExpired:
            pass
        # Only delete .tmp AFTER proc.wait() guarantees OS handle release!
        self._cleanup_task_temps(slot)
        self._close_pipes_and_join_threads(slot, join_timeout=0.2)

    def _wait_and_cleanup(self, slot: _WorkerSlot) -> None:
        proc = slot.proc
        slot.alive = False
        try:
            proc.wait(timeout=self._kill_wait_sec)
        except subprocess.TimeoutExpired:
            _kill_process_tree(proc)
            try:
                proc.wait(timeout=self._kill_wait_sec)
            except subprocess.TimeoutExpired:
                pass
        self._cleanup_task_temps(slot)
        self._close_pipes_and_join_threads(slot, join_timeout=0.2)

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
    "is_pid_in_job",
]
