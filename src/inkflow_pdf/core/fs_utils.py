"""Filesystem, process memory, single-instance lock, and path utilities for EdiTool.

Key guarantees:
- User data lives strictly under the platform app-data directory
  (``%LOCALAPPDATA%\\EdiTool\\`` on Windows,
  ``~/Library/Application Support/EdiTool/`` on macOS, overridable via
  ``EDITOOL_DATA_DIR`` or ``INKFLOW_DATA_DIR`` for tests), supporting
  portable read-only installs.
- Atomic output writes go through sibling ``~inkflow_<uuid>.tmp`` files with
  3-retry backoff ``os.replace`` and friendly ``ERR_FILE_LOCKED`` / ``ERR_DISK_FULL``
  exceptions (including macOS Office lock-file & ``libSystem`` handle checks).
- Safe reading & optional ASCII short temp staging for non-ASCII / spaces /
  Emoji / long paths (e.g. ``中文 路径(测试)_🚀.pdf``).
- Zero ``psutil`` dependency: Win32 ``GetProcessMemoryInfo`` & macOS
  ``proc_pid_rusage`` via ``ctypes``.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence

from inkflow_pdf.core.models import ConflictPolicy, ErrorCode

APP_DIR_NAME = "EdiTool"
PORTABLE_FLAG_NAME = "portable.flag"
PORTABLE_DATA_DIR_NAME = "EdiTool_Data"
IPC_INBOX_DIR_NAME = "ipc_inbox"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\EdiTool_SingleInstance_Mutex"
_INVALID_WIN_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_TEMP_PREFIX = "~inkflow_"
_TEMP_SUFFIX = ".tmp"
DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
_MACOS_OFFICE_PROC_NAMES = frozenset({"Microsoft Word", "Word", "wpsoffice"})
_MACOS_RUSAGE_INFO_V4 = 4
_MACOS_RUSAGE_BUF_SIZE = 512
_MACOS_RI_RESIDENT_SIZE_OFFSET = 64
_MACOS_RI_LIFETIME_MAX_PHYS_FOOTPRINT_OFFSET = 240
_PROC_ALL_PIDS = 1
_PROC_LISTPIDSPATH_EXCLUDE_EVTONLY = 2


class FileLockedError(OSError):
    """Raised when an output file is locked by another process (e.g. MS Word)."""

    error_code: ErrorCode = ErrorCode.ERR_FILE_LOCKED


class DiskFullError(OSError):
    """Raised when the target disk runs out of free space."""

    error_code: ErrorCode = ErrorCode.ERR_DISK_FULL


# ---------------------------------------------------------------------------
# Executable root, portable.flag mode, user data directory & IPC inbox
# ---------------------------------------------------------------------------


def get_exe_dir() -> Path:
    """Return the directory containing the frozen executable or the project root in dev.

    Strictly uses ``Path(sys.executable).resolve().parent`` when frozen — never
    ``sys._MEIPASS`` or ``Path.cwd()``.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[3]


def get_portable_base_dir() -> Path:
    """Return the directory where ``portable.flag`` and ``EdiTool_Data`` live.

    On frozen macOS ``*.app/Contents/MacOS/<bin>`` bundles, resolves to the
    sibling directory containing the ``.app`` bundle (``exe_path.parents[3]``).
    Otherwise delegates to :func:`get_exe_dir`.
    """
    if sys.platform == "darwin" and getattr(sys, "frozen", False):
        exe_path = Path(sys.executable).resolve()
        if (
            len(exe_path.parents) >= 4
            and exe_path.parent.name == "MacOS"
            and exe_path.parents[1].name == "Contents"
            and exe_path.parents[2].name.endswith(".app")
        ):
            return exe_path.parents[3]
    return get_exe_dir()


def _get_standard_local_data_dir() -> Path:
    if sys.platform == "win32":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / APP_DIR_NAME
        return Path.home() / "AppData" / "Local" / APP_DIR_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    return Path.home() / ".local" / "share" / APP_DIR_NAME


def _is_restricted_darwin_portable_path(base_dir: Path) -> bool:
    """Return True if ``base_dir`` is inside a restricted/read-only macOS location."""
    user_apps = Path.home() / "Applications"
    candidates = [base_dir]
    try:
        candidates.append(base_dir.resolve())
    except OSError:
        pass
    user_apps_candidates = [user_apps]
    try:
        user_apps_candidates.append(user_apps.resolve())
    except OSError:
        pass

    for cand in candidates:
        posix = cand.as_posix()
        if "AppTranslocation" in cand.parts or "/AppTranslocation/" in posix:
            return True
        if posix == "/Volumes" or posix.startswith("/Volumes/"):
            return True
        if posix == "/Applications" or posix.startswith("/Applications/"):
            return True
        for uapp in user_apps_candidates:
            u_posix = uapp.as_posix().rstrip("/")
            if (
                cand == uapp
                or uapp in cand.parents
                or posix == u_posix
                or posix.startswith(f"{u_posix}/")
            ):
                return True
    return False


def _probe_dir_writable(directory: Path) -> bool:
    """Verify actual write permission inside ``directory`` via atomic temp file probe."""
    try:
        if not directory.is_dir():
            return False
        probe = directory / f"{_TEMP_PREFIX}wprobe_{uuid.uuid4().hex[:8]}{_TEMP_SUFFIX}"
        with open(probe, "wb") as fh:
            fh.write(b"1")
        safe_remove(probe, retries=2, delay=0.02)
        return True
    except OSError:
        return False


def can_enable_portable_mode() -> bool:
    """Return True if ``get_portable_base_dir()`` permits ``portable.flag`` & ``EdiTool_Data``."""
    try:
        base_dir = get_portable_base_dir()
        if sys.platform == "darwin" and _is_restricted_darwin_portable_path(base_dir):
            return False
        if not _probe_dir_writable(base_dir):
            return False
        flag_path = base_dir / PORTABLE_FLAG_NAME
        if flag_path.exists() and not flag_path.is_file():
            return False
        portable_dir = base_dir / PORTABLE_DATA_DIR_NAME
        if portable_dir.exists():
            return portable_dir.is_dir() and _probe_dir_writable(portable_dir)
        return True
    except OSError:
        return False


def is_portable_mode() -> bool:
    """Return True when ``portable.flag`` exists beside the app and ``EdiTool_Data`` is writable."""
    try:
        base_dir = get_portable_base_dir()
        flag_path = base_dir / PORTABLE_FLAG_NAME
        if not flag_path.is_file():
            return False
        portable_dir = base_dir / PORTABLE_DATA_DIR_NAME
        portable_dir.mkdir(parents=True, exist_ok=True)
        return _probe_dir_writable(portable_dir)
    except OSError:
        return False


def get_app_data_dir(override: str | Path | None = None) -> Path:
    """Return (and ensure) user data directory with strict priority:

    1. ``override`` explicit argument
    2. ``EDITOOL_DATA_DIR`` / ``INKFLOW_DATA_DIR`` environment variable (test isolation)
    3. ``get_portable_base_dir() / "EdiTool_Data"`` when ``portable.flag`` exists and is writable
    4. Standard platform local data directory (``%LOCALAPPDATA%\\EdiTool`` or
       ``~/Library/Application Support/EdiTool``)
    """
    if override is not None:
        base = Path(override)
    elif env_dir := (os.environ.get("EDITOOL_DATA_DIR") or os.environ.get("INKFLOW_DATA_DIR")):
        base = Path(env_dir)
    elif is_portable_mode():
        base = get_portable_base_dir() / PORTABLE_DATA_DIR_NAME
    else:
        base = _get_standard_local_data_dir()
    base.mkdir(parents=True, exist_ok=True)
    return base


def set_portable_mode(
    enabled: bool,
    *,
    current_config_path: str | Path | None = None,
) -> tuple[bool, Path, str]:
    """Enable or disable ``portable.flag`` mode with write-permission check and config migration.

    Returns ``(ok, effective_data_dir, message_zh)``.
    """
    base_dir = get_portable_base_dir()
    flag_path = base_dir / PORTABLE_FLAG_NAME
    portable_dir = base_dir / PORTABLE_DATA_DIR_NAME

    if enabled:
        prev_dir = get_app_data_dir()
        src_cfg = (
            Path(current_config_path)
            if current_config_path is not None
            else (prev_dir / "config.json")
        )
        if not can_enable_portable_mode():
            return (
                False,
                prev_dir,
                "当前程序所在目录不可写（如位于只读磁盘或系统受保护目录），无法开启随身便携模式。",
            )
        try:
            portable_dir.mkdir(parents=True, exist_ok=True)
            if not _probe_dir_writable(portable_dir):
                return (
                    False,
                    prev_dir,
                    "便携数据目录 EdiTool_Data 不可写，已保持标准本地模式。",
                )
            tmp_flag = base_dir / f"{_TEMP_PREFIX}pflag_{uuid.uuid4().hex[:8]}{_TEMP_SUFFIX}"
            try:
                tmp_flag.write_text(
                    "EdiTool portable mode enabled. Remove this file to use the standard local data directory.\n",
                    encoding="utf-8",
                )
                os.replace(tmp_flag, flag_path)
            except OSError:
                safe_remove(tmp_flag)
                raise

            dst_cfg = portable_dir / "config.json"
            if src_cfg.is_file() and not dst_cfg.exists():
                try:
                    if src_cfg.resolve() != dst_cfg.resolve():
                        shutil.copy2(src_cfg, dst_cfg)
                except OSError:
                    pass
            return (
                True,
                portable_dir,
                f"已开启随身便携模式，配置与数据目录：{portable_dir}",
            )
        except OSError as exc:
            safe_remove(flag_path)
            return (
                False,
                prev_dir,
                f"无法在当前目录开启便携模式（权限不足）：{exc}",
            )

    # Disable portable mode -> remove portable.flag and migrate config if target lacks one
    portable_cfg = portable_dir / "config.json"
    src_cfg = (
        Path(current_config_path)
        if (current_config_path is not None and Path(current_config_path).is_file())
        else portable_cfg
    )
    if flag_path.exists():
        if not safe_remove(flag_path) and flag_path.exists():
            return (
                False,
                get_app_data_dir(),
                "当前目录只读，无法移除 portable.flag 标识文件。",
            )

    target_dir = get_app_data_dir()
    dst_cfg = target_dir / "config.json"
    if src_cfg.is_file() and not dst_cfg.exists():
        try:
            if src_cfg.resolve() != dst_cfg.resolve():
                dst_cfg.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_cfg, dst_cfg)
        except OSError:
            pass
    return (
        True,
        target_dir,
        f"已切回标准本地模式，数据目录：{target_dir}",
    )


def get_ipc_inbox_dir(app_data_dir: str | Path | None = None) -> Path:
    """Return (and ensure) the zero-QtNetwork single-instance IPC inbox directory."""
    inbox = get_app_data_dir(app_data_dir) / IPC_INBOX_DIR_NAME
    inbox.mkdir(parents=True, exist_ok=True)
    return inbox


def enqueue_ipc_paths(
    paths: Sequence[str],
    *,
    focus_only: bool = False,
) -> Path:
    """Atomically enqueue file/folder paths (or a focus wakeup) for the running primary instance."""
    inbox = get_ipc_inbox_dir()
    normalized: list[str] = []
    for raw in paths:
        s = str(raw or "").strip()
        if not s:
            continue
        try:
            resolved = os.path.abspath(s) if Path(s).exists() else s
        except OSError:
            resolved = s
        if resolved not in normalized:
            normalized.append(resolved)

    stem = f"req_{time.time_ns()}_{uuid.uuid4().hex[:8]}"
    tmp_path = inbox / f".{stem}{_TEMP_SUFFIX}"
    final_path = inbox / f"{stem}.json"
    payload = {
        "paths": normalized,
        "focus_only": bool(focus_only),
        "ts": time.time(),
        "pid": os.getpid(),
    }
    encoded = json.dumps(payload, ensure_ascii=False)
    try:
        tmp_path.write_text(encoded, encoding="utf-8")
        os.replace(tmp_path, final_path)
    except Exception:
        safe_remove(tmp_path)
        raise
    return final_path


def drain_ipc_inbox() -> tuple[list[str], bool]:
    """Consume all pending IPC JSON requests in chronological order.

    Returns ``(deduped_paths, should_focus)`` where ``should_focus`` is True
    whenever at least one valid wakeup or file-drop request was consumed.
    """
    inbox = get_app_data_dir() / IPC_INBOX_DIR_NAME
    if not inbox.is_dir():
        return [], False

    collected: list[str] = []
    seen: set[str] = set()
    should_focus = False

    for item in sorted(inbox.glob("*.json")):
        try:
            raw = item.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, ValueError, json.JSONDecodeError):
            safe_remove(item)
            continue
        safe_remove(item)
        if not isinstance(parsed, dict):
            continue
        should_focus = True
        raw_paths = parsed.get("paths")
        if isinstance(raw_paths, list):
            for entry in raw_paths:
                s = str(entry or "").strip()
                if not s:
                    continue
                key = unicodedata.normalize("NFC", os.path.normcase(os.path.normpath(s)))
                if key not in seen:
                    seen.add(key)
                    collected.append(s)

    # Best-effort cleanup of stale dot-temp files (>30s old)
    now = time.time()
    for stale in inbox.glob(f".*{_TEMP_SUFFIX}"):
        try:
            if (now - stale.stat().st_mtime) > 30.0:
                safe_remove(stale)
        except OSError:
            continue

    return collected, should_focus


def get_cache_dir(app_data_dir: str | Path | None = None) -> Path:
    """Return (and ensure) the cache directory inside user data."""
    cache = get_app_data_dir(app_data_dir) / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    return cache


def get_log_path(name: str = "worker.log", app_data_dir: str | Path | None = None) -> Path:
    """Return the path for a rolling log file (e.g. ``worker.log``, ``crash.log``)."""
    return get_app_data_dir(app_data_dir) / name


class RollingFileWriter:
    """Thread-safe rolling text log writer capped at ``max_bytes`` (default 2 MB)."""

    def __init__(
        self,
        path: str | Path,
        max_bytes: int = DEFAULT_LOG_MAX_BYTES,
        backup_count: int = 2,
    ) -> None:
        self.path = Path(path)
        self.max_bytes = max(4096, int(max_bytes))
        self.backup_count = max(1, int(backup_count))
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, text: str) -> None:
        if not text:
            return
        encoded = text.encode("utf-8", errors="replace")
        with self._lock:
            self._rotate_if_needed(len(encoded))
            with open(self.path, "ab") as fh:
                fh.write(encoded)

    def writeline(self, line: str) -> None:
        if not line.endswith("\n"):
            line += "\n"
        self.write(line)

    def _rotate_if_needed(self, incoming_bytes: int) -> None:
        try:
            current_size = self.path.stat().st_size if self.path.exists() else 0
        except OSError:
            current_size = 0
        if current_size + incoming_bytes <= self.max_bytes:
            return

        # Shift older backups: .2 <- .1 <- base
        for idx in range(self.backup_count, 0, -1):
            dst = Path(f"{self.path}.{idx}")
            src = self.path if idx == 1 else Path(f"{self.path}.{idx - 1}")
            if not src.exists():
                continue
            try:
                if dst.exists():
                    dst.unlink()
                os.replace(src, dst)
            except OSError:
                # Best effort; if rotation fails, truncate base file to avoid unbounded growth
                if src == self.path:
                    try:
                        self.path.write_bytes(b"")
                    except OSError:
                        pass


# ---------------------------------------------------------------------------
# Single-instance lock (Win32 named mutex / POSIX flock lockfile)
# ---------------------------------------------------------------------------


class SingleInstanceLock:
    """Prevents multiple GUI instances from colliding on the same user profile."""

    def __init__(
        self,
        name: str = SINGLE_INSTANCE_MUTEX_NAME,
        lock_file: str | Path | None = None,
    ) -> None:
        self.name = name
        self.lock_file = Path(lock_file) if lock_file is not None else None
        self._handle: int | None = None
        self._file_fh: object | None = None
        self._acquired = False

    @property
    def acquired(self) -> bool:
        return self._acquired

    def _resolve_lock_file_path(self) -> Path:
        if self.lock_file is not None:
            return self.lock_file
        if sys.platform != "win32" and self.name != SINGLE_INSTANCE_MUTEX_NAME:
            digest = hashlib.sha1(self.name.encode("utf-8")).hexdigest()[:12]
            return get_app_data_dir() / f"instance_{digest}.lock"
        return get_app_data_dir() / "instance.lock"

    def acquire(self) -> bool:
        if self._acquired:
            return True

        if sys.platform == "win32" and self.lock_file is None:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CreateMutexW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_bool,
                ctypes.c_wchar_p,
            ]
            kernel32.CreateMutexW.restype = ctypes.c_void_p
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool

            ctypes.set_last_error(0)
            handle = kernel32.CreateMutexW(None, False, self.name)
            last_err = ctypes.get_last_error()
            if not handle:
                return False
            # ERROR_ALREADY_EXISTS == 183
            if last_err == 183:
                kernel32.CloseHandle(handle)
                return False
            self._handle = int(handle)
            self._acquired = True
            return True

        # File-based lock (POSIX default or explicit lock_file in tests)
        path = self._resolve_lock_file_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")
        try:
            try:
                os.set_inheritable(fh.fileno(), False)
            except OSError:
                pass
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                if os.path.getsize(path) == 0:
                    fh.write(b"0")
                    fh.flush()
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._file_fh = fh
        self._acquired = True
        return True

    def release(self) -> None:
        if not self._acquired:
            return
        if self._handle is not None and sys.platform == "win32":
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
            kernel32.CloseHandle(ctypes.c_void_p(self._handle))
            self._handle = None
        if self._file_fh is not None:
            fh = self._file_fh
            self._file_fh = None
            try:
                if sys.platform == "win32":
                    import msvcrt

                    fh.seek(0)  # type: ignore[attr-defined]
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)  # type: ignore[attr-defined]
            except OSError:
                pass
            finally:
                try:
                    fh.close()  # type: ignore[attr-defined]
                except OSError:
                    pass
        self._acquired = False

    def __enter__(self) -> SingleInstanceLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()


# ---------------------------------------------------------------------------
# Output path resolution, atomic writes, and temp cleanup
# ---------------------------------------------------------------------------


def sanitize_filename_stem(stem: str) -> str:
    """Clean illegal cross-platform filename characters while preserving Unicode/CJK/Emoji."""
    normalized = unicodedata.normalize("NFC", stem)
    cleaned = _INVALID_WIN_FILENAME_RE.sub("_", normalized).strip().rstrip(".")
    return cleaned or "document"


def _find_next_available_path(target: Path) -> Path:
    parent = target.parent
    stem = target.stem
    suffix = target.suffix
    for idx in range(1, 10000):
        candidate = parent / f"{stem} ({idx}){suffix}"
        if not candidate.exists():
            return candidate
    return parent / f"{stem}_{uuid.uuid4().hex[:8]}{suffix}"


def resolve_output_path(
    source_pdf: str | Path,
    output_dir: str | Path | None = None,
    conflict_policy: ConflictPolicy = ConflictPolicy.AUTO_RENAME,
    suffix: str = ".docx",
) -> tuple[Path, bool]:
    """Compute final output ``.docx`` path according to ``conflict_policy``.

    Returns:
        ``(resolved_path, skipped)`` where ``skipped`` is True only when
        ``conflict_policy == ConflictPolicy.SKIP`` and the target already exists.
    """
    src = Path(source_pdf)
    out_dir = Path(output_dir) if output_dir and str(output_dir).strip() else src.parent
    out_dir.mkdir(parents=True, exist_ok=True)

    stem = sanitize_filename_stem(src.stem)
    ext = suffix if suffix.startswith(".") else f".{suffix}"
    target = out_dir / f"{stem}{ext}"

    if not target.exists():
        return target, False

    if conflict_policy == ConflictPolicy.SKIP:
        return target, True
    if conflict_policy == ConflictPolicy.OVERWRITE:
        return target, False
    return _find_next_available_path(target), False


def make_temp_output_path(target_path: str | Path) -> Path:
    """Create a sibling temporary path ``~inkflow_<uuid>.tmp`` in the same directory."""
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target.parent / f"{_TEMP_PREFIX}{uuid.uuid4().hex[:12]}{_TEMP_SUFFIX}"


def _is_disk_full_error(exc: OSError) -> bool:
    winerr = getattr(exc, "winerror", None)
    return exc.errno == errno.ENOSPC or winerr in (39, 112)


def _is_locked_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerr = getattr(exc, "winerror", None)
    return winerr in (5, 32, 33) or exc.errno in (errno.EACCES, errno.EPERM, errno.EBUSY)


def _macos_office_lock_candidates(target: Path) -> list[Path]:
    """Return Word / WPS lock-file sibling paths for ``target`` on macOS."""
    stem = target.stem
    suffix = target.suffix
    names: list[str] = [f"~${stem}{suffix}"]
    if len(stem) <= 6:
        word_name = f"~${stem}{suffix}"
    elif len(stem) == 7:
        word_name = f"~${stem[1:]}{suffix}"
    else:
        word_name = f"~${stem[2:]}{suffix}"
    if word_name not in names:
        names.append(word_name)
    return [target.parent / name for name in names]


def _has_active_macos_office_process() -> bool:
    """Return True if Microsoft Word or WPS Office is running on macOS."""
    try:
        res = subprocess.run(
            ["ps", "-axo", "comm="],
            capture_output=True,
            text=True,
            timeout=1.0,
            check=False,
        )
        if res.returncode != 0:
            return False
        for line in res.stdout.splitlines():
            proc_name = line.strip().rsplit("/", 1)[-1]
            if proc_name in _MACOS_OFFICE_PROC_NAMES:
                return True
        return False
    except Exception:
        return False


def _is_macos_file_in_use(target: Path) -> bool:
    """Detect whether ``target`` is actively held by Office or another process on macOS."""
    now = time.time()
    for lock_path in _macos_office_lock_candidates(target):
        try:
            if not lock_path.exists():
                continue
            age = now - lock_path.stat().st_mtime
        except OSError:
            continue
        if age < 3.0 or _has_active_macos_office_process():
            return True

    if not target.exists():
        return False

    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        proc_listpidspath = lib.proc_listpidspath
        proc_listpidspath.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_char_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        proc_listpidspath.restype = ctypes.c_int

        target_bytes = os.fsencode(target.resolve())
        pid_buf = (ctypes.c_int32 * 64)()
        nbytes = proc_listpidspath(
            _PROC_ALL_PIDS,
            0,
            target_bytes,
            _PROC_LISTPIDSPATH_EXCLUDE_EVTONLY,
            pid_buf,
            ctypes.sizeof(pid_buf),
        )
        if nbytes > 0:
            count = min(len(pid_buf), nbytes // ctypes.sizeof(ctypes.c_int32))
            self_pid = os.getpid()
            for idx in range(count):
                pid_val = int(pid_buf[idx])
                if pid_val > 0 and pid_val != self_pid:
                    return True
    except Exception:
        pass
    return False


def atomic_replace(
    tmp_path: str | Path,
    target_path: str | Path,
    *,
    conflict_policy: ConflictPolicy = ConflictPolicy.OVERWRITE,
    retries: int = 3,
    base_delay: float = 0.15,
) -> Path:
    """Atomically move ``tmp_path`` onto ``target_path`` with 3-retry backoff.

    If ``target_path`` remains locked (e.g. open in Word) after all retries:
    - With ``ConflictPolicy.AUTO_RENAME``, falls back to an incremented sibling name.
    - Otherwise removes ``tmp_path`` and raises ``FileLockedError``.
    """
    tmp = Path(tmp_path)
    target = Path(target_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    attempts = max(1, int(retries))
    last_exc: OSError | None = None

    for attempt in range(attempts):
        try:
            if sys.platform == "darwin" and _is_macos_file_in_use(target):
                raise PermissionError(errno.EACCES, f"Target file is in use: {target}")
            os.replace(tmp, target)
            return target
        except OSError as exc:
            if _is_disk_full_error(exc):
                safe_remove(tmp)
                raise DiskFullError(f"磁盘空间不足，无法写入: {target}") from exc
            if not _is_locked_error(exc):
                safe_remove(tmp)
                raise
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(base_delay * (2**attempt))

    if conflict_policy == ConflictPolicy.AUTO_RENAME:
        alt = _find_next_available_path(target)
        try:
            os.replace(tmp, alt)
            return alt
        except OSError as exc:
            safe_remove(tmp)
            if _is_disk_full_error(exc):
                raise DiskFullError(f"磁盘空间不足，无法写入: {alt}") from exc
            raise FileLockedError(f"目标文件被占用: {alt}") from exc

    safe_remove(tmp)
    raise FileLockedError(
        f"目标文件正被其他程序占用，无法覆盖: {target}"
    ) from last_exc


def safe_remove(
    path: str | Path | None, retries: int = 3, delay: float = 0.08
) -> bool:
    """Remove a file if it exists, retrying briefly on transient file locks."""
    if path is None:
        return False
    p = Path(path)
    for attempt in range(max(1, int(retries))):
        try:
            p.unlink()
            return True
        except FileNotFoundError:
            return False
        except OSError:
            if attempt + 1 < retries:
                time.sleep(delay)
    return False


def cleanup_stale_temps(
    directory: str | Path, max_age_sec: float = 0.0
) -> int:
    """Remove leftover ``~inkflow_*.tmp`` files in ``directory``."""
    base = Path(directory)
    if not base.is_dir():
        return 0
    now = time.time()
    removed = 0
    for item in base.glob(f"{_TEMP_PREFIX}*{_TEMP_SUFFIX}"):
        try:
            if max_age_sec > 0.0 and (now - item.stat().st_mtime) < max_age_sec:
                continue
            if safe_remove(item):
                removed += 1
        except OSError:
            continue
    return removed


# ---------------------------------------------------------------------------
# Non-ASCII / spaces / Emoji / long-path safe PDF reading & staging
# ---------------------------------------------------------------------------


def normalize_long_path(path: str | Path) -> str:
    """Apply Windows ``\\\\?\\`` extended-length prefix when path exceeds 240 chars."""
    raw = os.path.abspath(os.fspath(path))
    if sys.platform != "win32":
        return raw
    if raw.startswith("\\\\?\\") or len(raw) < 240:
        return raw
    if raw.startswith("\\\\"):
        return "\\\\?\\UNC\\" + raw[2:]
    return "\\\\?\\" + raw


def read_pdf_bytes_safe(pdf_path: str | Path) -> bytes:
    """Read raw PDF bytes safely across Unicode, spaces, Emoji, and >260-char paths."""
    norm = normalize_long_path(pdf_path)
    with open(norm, "rb") as fh:
        return fh.read()


def needs_ascii_staging(path: str | Path) -> bool:
    """Return True if path contains non-ASCII characters, spaces, or long length."""
    s = os.path.abspath(os.fspath(path))
    if len(s) >= 220 or " " in s:
        return True
    try:
        s.encode("ascii")
    except UnicodeEncodeError:
        return True
    return False


def _pick_ascii_temp_dir(preferred: str | Path | None = None) -> Path:
    candidates: list[Path] = []
    if preferred is not None:
        candidates.append(Path(preferred))
    candidates.append(Path(tempfile.gettempdir()))
    if sys.platform == "win32":
        candidates.append(Path(os.environ.get("SystemRoot", "C:\\Windows")) / "Temp")
    else:
        candidates.append(Path("/tmp"))

    for cand in candidates:
        try:
            s = os.path.abspath(str(cand))
            s.encode("ascii")
            if " " not in s:
                cand.mkdir(parents=True, exist_ok=True)
                return cand
        except (UnicodeEncodeError, OSError):
            continue
    fallback = Path(tempfile.gettempdir())
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


@contextmanager
def staged_ascii_pdf(
    pdf_path: str | Path, temp_dir: str | Path | None = None
) -> Iterator[Path]:
    """Yield an ASCII-safe path to ``pdf_path`` for C/C++ libraries.

    When the original path is already short pure ASCII without spaces, yields
    it directly with zero copying. Otherwise streams bytes into a short ASCII
    temporary ``.pdf`` copy and guarantees cleanup on exit.
    """
    src = Path(pdf_path)
    if not needs_ascii_staging(src):
        yield src
        return

    staging_root = _pick_ascii_temp_dir(temp_dir)
    staged = staging_root / f"inkflow_src_{uuid.uuid4().hex[:12]}.pdf"
    try:
        data = read_pdf_bytes_safe(src)
        staged.write_bytes(data)
        yield staged
    finally:
        safe_remove(staged)


# ---------------------------------------------------------------------------
# Cross-platform ctypes RSS inspection (zero psutil)
# ---------------------------------------------------------------------------


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


def _query_win32_memory_counters(pid: int | None = None) -> _PROCESS_MEMORY_COUNTERS | None:
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # Prefer K32GetProcessMemoryInfo in kernel32 (Win7+), fallback to psapi.dll
    get_mem = getattr(kernel32, "K32GetProcessMemoryInfo", None)
    if get_mem is None:
        try:
            psapi = ctypes.WinDLL("psapi", use_last_error=True)
            get_mem = psapi.GetProcessMemoryInfo
        except OSError:
            return None

    get_mem.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_PROCESS_MEMORY_COUNTERS),
        ctypes.c_uint32,
    ]
    get_mem.restype = ctypes.c_bool

    own_handle = False
    if pid is None or pid == os.getpid():
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        handle = kernel32.GetCurrentProcess()
    else:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        PROCESS_VM_READ = 0x0010
        kernel32.OpenProcess.argtypes = [
            ctypes.c_uint32,
            ctypes.c_bool,
            ctypes.c_uint32,
        ]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ,
            False,
            int(pid),
        )
        if not handle:
            return None
        own_handle = True

    try:
        counters = _PROCESS_MEMORY_COUNTERS()
        counters.cb = ctypes.sizeof(_PROCESS_MEMORY_COUNTERS)
        ok = get_mem(handle, ctypes.byref(counters), counters.cb)
        return counters if ok else None
    finally:
        if own_handle:
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_bool
            kernel32.CloseHandle(handle)


def _query_darwin_rusage(pid: int | None = None) -> tuple[int, int] | None:
    if sys.platform != "darwin":
        return None
    target_pid = os.getpid() if pid is None else int(pid)
    if target_pid <= 0:
        return None
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        proc_pid_rusage = lib.proc_pid_rusage
        proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        proc_pid_rusage.restype = ctypes.c_int
        buf = (ctypes.c_ubyte * _MACOS_RUSAGE_BUF_SIZE)()
        if proc_pid_rusage(target_pid, _MACOS_RUSAGE_INFO_V4, buf) != 0:
            return None
        raw = bytes(buf)
        resident = struct.unpack_from("<Q", raw, _MACOS_RI_RESIDENT_SIZE_OFFSET)[0]
        peak_footprint = struct.unpack_from(
            "<Q", raw, _MACOS_RI_LIFETIME_MAX_PHYS_FOOTPRINT_OFFSET
        )[0]
        return int(resident), int(peak_footprint)
    except Exception:
        return None


def get_process_rss_mb(pid: int | None = None) -> float:
    """Return current process RSS in MiB via ctypes (0.0 if unavailable)."""
    if sys.platform == "darwin":
        info = _query_darwin_rusage(pid)
        if info is None:
            return 0.0
        return round(info[0] / 1048576.0, 2)
    counters = _query_win32_memory_counters(pid)
    if counters is None:
        return 0.0
    return round(counters.WorkingSetSize / 1048576.0, 2)


def get_process_peak_rss_mb(pid: int | None = None) -> float:
    """Return peak process memory in MiB via ctypes (0.0 if unavailable)."""
    if sys.platform == "darwin":
        info = _query_darwin_rusage(pid)
        peak_bytes = info[1] if info is not None else 0
        if pid is None or int(pid) == os.getpid():
            try:
                import resource

                self_max = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
                if self_max > peak_bytes:
                    peak_bytes = self_max
            except Exception:
                pass
        if peak_bytes <= 0:
            return 0.0
        return round(peak_bytes / 1048576.0, 2)
    counters = _query_win32_memory_counters(pid)
    if counters is None:
        return 0.0
    return round(counters.PeakWorkingSetSize / 1048576.0, 2)


__all__ = [
    "APP_DIR_NAME",
    "DEFAULT_LOG_MAX_BYTES",
    "DiskFullError",
    "FileLockedError",
    "IPC_INBOX_DIR_NAME",
    "PORTABLE_DATA_DIR_NAME",
    "PORTABLE_FLAG_NAME",
    "RollingFileWriter",
    "SINGLE_INSTANCE_MUTEX_NAME",
    "SingleInstanceLock",
    "atomic_replace",
    "can_enable_portable_mode",
    "cleanup_stale_temps",
    "drain_ipc_inbox",
    "enqueue_ipc_paths",
    "get_app_data_dir",
    "get_cache_dir",
    "get_exe_dir",
    "get_ipc_inbox_dir",
    "get_log_path",
    "get_portable_base_dir",
    "get_process_peak_rss_mb",
    "get_process_rss_mb",
    "is_portable_mode",
    "make_temp_output_path",
    "needs_ascii_staging",
    "normalize_long_path",
    "read_pdf_bytes_safe",
    "resolve_output_path",
    "safe_remove",
    "sanitize_filename_stem",
    "set_portable_mode",
    "staged_ascii_pdf",
]
