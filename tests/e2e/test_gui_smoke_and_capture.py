"""E2E verification for GUI smoke test, 12-scene dual-theme capture, single-instance lock,
and zombie-free shutdown.

Ownership: qa-ui-release-verifier (read-only on src/ and packaging/).
Gates enforced (Blueprint #20 Section 6 & Assignment #35):
- ``python -m inkflow_pdf --smoke-test`` under ``QT_QPA_PLATFORM=offscreen`` exits 0
  with zero uncaught exceptions and net warm startup <= 3.0s.
- ``python -m inkflow_pdf --capture-dir <dir>`` generates 12 valid 1200x760 PNGs
  (light & dark x 6 CAPTURE_SCENES), non-blank, theme-distinct, scene-distinct.
- Single-instance mutex exclusion across OS processes and clean shutdown with zero
  zombie worker subprocesses (verified via Win32 Toolhelp32 ctypes, zero psutil).
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Iterable

from PIL import Image, ImageStat
import pytest

from inkflow_pdf.core.fs_utils import SingleInstanceLock
from inkflow_pdf.ui.contracts import CAPTURE_SCENES

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_THEMES: tuple[str, ...] = ("light", "dark")
EXPECTED_SIZE: tuple[int, int] = (1200, 760)
MIN_PNG_BYTES = 5_000
MAX_SMOKE_WARM_SEC = 5.0 if sys.platform == "darwin" else 3.0
MAX_SMOKE_COLD_SEC = 15.0


# ---------------------------------------------------------------------------
# Pure Win32 ctypes process-tree helpers (zero psutil dependency)
# ---------------------------------------------------------------------------


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


def snapshot_processes() -> list[tuple[int, int, str]]:
    """Return ``[(pid, parent_pid, exe_name), ...]`` via Win32 Toolhelp32."""
    if sys.platform != "win32":
        return []
    TH32CS_SNAPPROCESS = 0x00000002
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32FirstW.restype = wintypes.BOOL
    kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_PROCESSENTRY32W)]
    kernel32.Process32NextW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return []

    rows: list[tuple[int, int, str]] = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
        if kernel32.Process32FirstW(snap, ctypes.byref(entry)):
            while True:
                rows.append(
                    (
                        int(entry.th32ProcessID),
                        int(entry.th32ParentProcessID),
                        str(entry.szExeFile),
                    )
                )
                if not kernel32.Process32NextW(snap, ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)
    return rows


def find_child_processes(parent_pid: int) -> list[tuple[int, str]]:
    """Return currently running ``(pid, exe_name)`` whose parent is ``parent_pid``."""
    if sys.platform == "win32":
        return [
            (pid, exe)
            for pid, ppid, exe in snapshot_processes()
            if ppid == parent_pid and pid != parent_pid
        ]
    try:
        res = subprocess.run(
            ["pgrep", "-P", str(int(parent_pid))],
            capture_output=True,
            text=True,
            timeout=5.0,
        )
    except OSError:
        return []
    if res.returncode not in (0, 1):
        return []
    children: list[tuple[int, str]] = []
    for line in res.stdout.splitlines():
        raw = line.strip()
        if not raw.isdigit():
            continue
        cpid = int(raw)
        if cpid == parent_pid:
            continue
        comm = ""
        try:
            ps_res = subprocess.run(
                ["ps", "-p", str(cpid), "-o", "comm="],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            comm = ps_res.stdout.strip()
        except OSError:
            pass
        children.append((cpid, comm or str(cpid)))
    return children


def is_pid_alive(pid: int) -> bool:
    """Check whether ``pid`` is still active without psutil."""
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
        except OSError:
            return False
        try:
            ps_res = subprocess.run(
                ["ps", "-p", str(int(pid)), "-o", "stat="],
                capture_output=True,
                text=True,
                timeout=3.0,
            )
            stat = ps_res.stdout.strip()
            if not stat or stat.startswith("Z"):
                return False
        except OSError:
            pass
        return True

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok and code.value == STILL_ACTIVE)
    finally:
        kernel32.CloseHandle(handle)


def wait_for_no_children(parent_pid: int, timeout: float = 2.0) -> list[tuple[int, str]]:
    """Poll briefly until ``parent_pid`` has no surviving child processes."""
    deadline = time.monotonic() + timeout
    while True:
        children = find_child_processes(parent_pid)
        if not children or time.monotonic() >= deadline:
            return children
        time.sleep(0.1)


def wait_for_pids_dead(pids: Iterable[int], timeout: float = 2.5) -> list[int]:
    """Poll briefly until every PID in ``pids`` has exited."""
    targets = [int(p) for p in pids if int(p) > 0]
    deadline = time.monotonic() + timeout
    while True:
        alive = [p for p in targets if is_pid_alive(p)]
        if not alive or time.monotonic() >= deadline:
            return alive
        time.sleep(0.1)


# ---------------------------------------------------------------------------
# Subprocess & Capture helpers
# ---------------------------------------------------------------------------


def _venv_python() -> str:
    if sys.platform == "win32":
        candidate = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
    else:
        candidate = PROJECT_ROOT / ".venv" / "bin" / "python"
    if candidate.is_file():
        return str(candidate)
    return sys.executable


def _headless_env(app_data_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["EDITOOL_DATA_DIR"] = str(app_data_dir)
    env["INKFLOW_DATA_DIR"] = str(app_data_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _run_module_cmd(
    args: list[str],
    *,
    app_data_dir: Path,
    timeout: float = 30.0,
) -> tuple[subprocess.CompletedProcess[str], float, int]:
    """Execute ``.venv\\Scripts\\python.exe -m inkflow_pdf <args>`` and track PID + duration."""
    cmd = [_venv_python(), "-m", "inkflow_pdf", *args]
    env = _headless_env(app_data_dir)
    t0 = time.perf_counter()
    proc = subprocess.Popen(
        cmd,
        cwd=str(PROJECT_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    pid = int(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate(timeout=5)
        elapsed = time.perf_counter() - t0
        pytest.fail(
            f"Command timed out after {elapsed:.2f}s: {' '.join(cmd)}\n"
            f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )
    elapsed = time.perf_counter() - t0
    completed = subprocess.CompletedProcess(
        args=cmd,
        returncode=int(proc.returncode or 0),
        stdout=stdout,
        stderr=stderr,
    )
    return completed, elapsed, pid


def _assert_no_crash_artifacts(app_data_dir: Path, stderr: str) -> None:
    assert "Traceback (most recent call last)" not in stderr, (
        f"Uncaught Python traceback detected in stderr:\n{stderr}"
    )
    crash_log = app_data_dir / "crash.log"
    if crash_log.exists():
        content = crash_log.read_text(encoding="utf-8", errors="replace")
        assert not content.strip(), f"Non-empty crash.log written:\n{content}"


def _locate_capture_png(capture_dir: Path, theme: str, scene: str) -> Path | None:
    """Resolve expected screenshot path across standard naming layouts."""
    direct_candidates = [
        capture_dir / f"{theme}_{scene}.png",
        capture_dir / theme / f"{scene}.png",
        capture_dir / f"{scene}_{theme}.png",
        capture_dir / f"{theme}-{scene}.png",
        capture_dir / f"{scene}-{theme}.png",
    ]
    for cand in direct_candidates:
        if cand.is_file():
            return cand
    # Fallback recursive search if nested differently
    for png in sorted(capture_dir.rglob("*.png")):
        rel = png.relative_to(capture_dir).as_posix().lower()
        if theme in rel and scene in rel:
            return png
    return None


# ---------------------------------------------------------------------------
# E2E Tests
# ---------------------------------------------------------------------------


def test_gui_smoke_test_fast_exit_zero_and_no_zombies(tmp_path: Path) -> None:
    """Verify ``-m inkflow_pdf --smoke-test`` exits 0 cleanly in <= 3.0s net startup."""
    app_data_cold = tmp_path / "appdata_cold"
    app_data_cold.mkdir(parents=True, exist_ok=True)

    res_cold, elapsed_cold, pid_cold = _run_module_cmd(
        ["--smoke-test"],
        app_data_dir=app_data_cold,
        timeout=MAX_SMOKE_COLD_SEC + 5.0,
    )
    assert res_cold.returncode == 0, (
        f"--smoke-test cold run failed (code={res_cold.returncode}, {elapsed_cold:.2f}s)\n"
        f"STDOUT:\n{res_cold.stdout}\nSTDERR:\n{res_cold.stderr}"
    )
    _assert_no_crash_artifacts(app_data_cold, res_cold.stderr)
    assert elapsed_cold <= MAX_SMOKE_COLD_SEC, (
        f"--smoke-test cold startup took {elapsed_cold:.2f}s (> {MAX_SMOKE_COLD_SEC:.1f}s)"
    )
    survivors_cold = wait_for_no_children(pid_cold)
    assert not survivors_cold, f"Zombie children after cold --smoke-test: {survivors_cold}"

    # Measure net warm startup (cold OS DLL/font cache already primed)
    if elapsed_cold <= MAX_SMOKE_WARM_SEC:
        net_elapsed = elapsed_cold
    else:
        app_data_warm = tmp_path / "appdata_warm"
        app_data_warm.mkdir(parents=True, exist_ok=True)
        res_warm, elapsed_warm, pid_warm = _run_module_cmd(
            ["--smoke-test"],
            app_data_dir=app_data_warm,
            timeout=MAX_SMOKE_COLD_SEC,
        )
        assert res_warm.returncode == 0, (
            f"--smoke-test warm run failed (code={res_warm.returncode}, {elapsed_warm:.2f}s)\n"
            f"STDOUT:\n{res_warm.stdout}\nSTDERR:\n{res_warm.stderr}"
        )
        _assert_no_crash_artifacts(app_data_warm, res_warm.stderr)
        survivors_warm = wait_for_no_children(pid_warm)
        assert not survivors_warm, f"Zombie children after warm --smoke-test: {survivors_warm}"
        net_elapsed = elapsed_warm

    assert net_elapsed <= MAX_SMOKE_WARM_SEC, (
        f"--smoke-test net startup exceeded 3.0s gate: "
        f"cold={elapsed_cold:.2f}s, net={net_elapsed:.2f}s"
    )


def test_capture_dir_outputs_12_valid_dual_theme_pngs(tmp_path: Path) -> None:
    """Verify ``--capture-dir`` renders 12 valid, distinct 1200x760 PNGs (light & dark x 6)."""
    override_dir = os.environ.get("INKFLOW_E2E_CAPTURE_OUT", "").strip()
    if override_dir:
        capture_dir = Path(override_dir)
        capture_dir.mkdir(parents=True, exist_ok=True)
    else:
        capture_dir = tmp_path / "captures"
        capture_dir.mkdir(parents=True, exist_ok=True)

    app_data = tmp_path / "appdata_capture"
    app_data.mkdir(parents=True, exist_ok=True)

    res, elapsed, pid = _run_module_cmd(
        ["--capture-dir", str(capture_dir)],
        app_data_dir=app_data,
        timeout=120.0,
    )
    assert res.returncode == 0, (
        f"--capture-dir failed (code={res.returncode}, {elapsed:.2f}s)\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    _assert_no_crash_artifacts(app_data, res.stderr)
    survivors = wait_for_no_children(pid)
    assert not survivors, f"Zombie children after --capture-dir: {survivors}"

    resolved: dict[tuple[str, str], Path] = {}
    missing: list[str] = []
    for theme in EXPECTED_THEMES:
        for scene in CAPTURE_SCENES:
            found = _locate_capture_png(capture_dir, theme, scene)
            if found is None:
                missing.append(f"{theme}_{scene}.png")
            else:
                resolved[(theme, scene)] = found

    all_pngs = sorted(p.relative_to(capture_dir).as_posix() for p in capture_dir.rglob("*.png"))
    assert not missing, (
        f"Missing expected capture PNGs: {missing}\nFound PNGs in {capture_dir}: {all_pngs}"
    )
    assert len(set(resolved.values())) == 12, (
        f"Expected 12 distinct capture PNG files, got {len(set(resolved.values()))}"
    )

    luma_by_key: dict[tuple[str, str], float] = {}
    hashes_by_theme: dict[str, dict[str, str]] = {t: {} for t in EXPECTED_THEMES}

    for (theme, scene), png_path in resolved.items():
        size_bytes = png_path.stat().st_size
        assert size_bytes >= MIN_PNG_BYTES, (
            f"Screenshot too small ({size_bytes} bytes < {MIN_PNG_BYTES}): {png_path.name}"
        )

        raw_bytes = png_path.read_bytes()
        hashes_by_theme[theme][scene] = hashlib.sha256(raw_bytes).hexdigest()

        with Image.open(png_path) as img:
            assert img.format == "PNG", f"Expected PNG format for {png_path.name}, got {img.format}"
            assert img.size == EXPECTED_SIZE, (
                f"Wrong screenshot resolution for {png_path.name}: "
                f"expected {EXPECTED_SIZE}, got {img.size}"
            )
            rgb = img.convert("RGB")
            stat = ImageStat.Stat(rgb)
            mean_luma = sum(stat.mean) / 3.0
            max_std = max(stat.stddev)
            max_span = max(hi - lo for lo, hi in stat.extrema)

            assert 5.0 < mean_luma < 252.0, (
                f"Screenshot appears solid black/white (mean_luma={mean_luma:.1f}): {png_path.name}"
            )
            assert max_std >= 5.0 and max_span >= 20, (
                f"Screenshot appears visually flat/blank "
                f"(max_std={max_std:.2f}, max_span={max_span}): {png_path.name}"
            )
            luma_by_key[(theme, scene)] = mean_luma

    # Light vs Dark contrast gate for every scene
    for scene in CAPTURE_SCENES:
        light_luma = luma_by_key[("light", scene)]
        dark_luma = luma_by_key[("dark", scene)]
        assert light_luma > 160.0, (
            f"Light theme scene '{scene}' is unexpectedly dark (mean_luma={light_luma:.1f})"
        )
        assert dark_luma < 95.0, (
            f"Dark theme scene '{scene}' is unexpectedly bright (mean_luma={dark_luma:.1f})"
        )
        assert (light_luma - dark_luma) >= 80.0, (
            f"Insufficient light/dark contrast for '{scene}': "
            f"light={light_luma:.1f}, dark={dark_luma:.1f}"
        )

    # All 6 scenes within each theme must be distinct (no duplicated captures)
    for theme in EXPECTED_THEMES:
        scene_hashes = hashes_by_theme[theme]
        unique_hashes = set(scene_hashes.values())
        assert len(unique_hashes) == len(CAPTURE_SCENES), (
            f"Duplicate scene screenshots detected in '{theme}' theme: {scene_hashes}"
        )


def test_single_instance_mutex_and_duplicate_gui_guard(tmp_path: Path) -> None:
    """Verify OS-level single-instance exclusion across processes and duplicate GUI exit."""
    prefix = "Local\\" if sys.platform == "win32" else ""
    test_mutex = f"{prefix}InkFlowPDF_E2E_Mutex_{os.getpid()}_{int(time.time() * 1000)}"
    probe_script = (
        "import sys; "
        "from inkflow_pdf.core.fs_utils import SingleInstanceLock; "
        "lock = SingleInstanceLock(name=sys.argv[1]); "
        "ok = lock.acquire(); "
        "lock.release(); "
        "sys.exit(0 if ok else 7)"
    )

    # 1. Cross-process mutex exclusion
    primary_lock = SingleInstanceLock(name=test_mutex)
    assert primary_lock.acquire(), "Primary process failed to acquire test SingleInstanceLock"
    try:
        r_blocked = subprocess.run(
            [_venv_python(), "-c", probe_script, test_mutex],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        assert r_blocked.returncode == 7, (
            f"Second process unexpectedly acquired held mutex (code={r_blocked.returncode}, "
            f"stderr={r_blocked.stderr})"
        )
    finally:
        primary_lock.release()

    r_free = subprocess.run(
        [_venv_python(), "-c", probe_script, test_mutex],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert r_free.returncode == 0, (
        f"Process could not acquire released mutex (code={r_free.returncode}, stderr={r_free.stderr})"
    )

    # 2. Launch real app entry while production mutex is held -> must not hang or spawn workers
    app_data = tmp_path / "appdata_dup"
    app_data.mkdir(parents=True, exist_ok=True)
    app_mutex = SingleInstanceLock(
        lock_file=(app_data / "instance.lock") if sys.platform != "win32" else None
    )
    if not app_mutex.acquire():
        pytest.skip("Another InkFlow PDF instance already holds the default mutex on this machine")

    proc = subprocess.Popen(
        [_venv_python(), "-m", "inkflow_pdf"],
        cwd=str(PROJECT_ROOT),
        env=_headless_env(app_data),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    dup_pid = int(proc.pid)
    try:
        try:
            stdout, stderr = proc.communicate(timeout=12.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            stdout, stderr = proc.communicate(timeout=5.0)
            pytest.fail(
                "Duplicate GUI instance did not exit within 12s while default "
                "SingleInstanceLock was held (likely blocked on modal dialog or missing lock check).\n"
                f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
            )
        _assert_no_crash_artifacts(app_data, stderr)
        survivors = wait_for_no_children(dup_pid)
        assert not survivors, f"Duplicate GUI instance leaked child processes: {survivors}"
    finally:
        app_mutex.release()


def test_main_window_close_terminates_active_workers_cleanly(tmp_path: Path) -> None:
    """Verify closing MainWindow cleanly shuts down active worker subprocesses (zero zombies)."""
    import fitz

    sample_pdf = tmp_path / "close_check.pdf"
    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    page.insert_text((72, 100), "InkFlow PDF shutdown verification")
    doc.save(str(sample_pdf))
    doc.close()

    app_data = tmp_path / "appdata_close"
    app_data.mkdir(parents=True, exist_ok=True)

    driver = r"""
import inspect
import json
import sys
import time
from pathlib import Path

from PySide6.QtWidgets import QApplication

from inkflow_pdf.core.config import ConfigManager
from inkflow_pdf.core.history import HistoryStore
from inkflow_pdf.ipc.worker_manager import WorkerManager
from inkflow_pdf.ui.main_window import MainWindow
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import ThemeManager

pdf_path = Path(sys.argv[1])
app_data = Path(sys.argv[2])

app = QApplication(["inkflow-e2e-close"])
sig = inspect.signature(MainWindow.__init__)
params = set(sig.parameters.keys())

kwargs = {}
if "config_manager" in params:
    kwargs["config_manager"] = ConfigManager(app_data / "config.json")
if "history_store" in params:
    kwargs["history_store"] = HistoryStore(app_data / "history.db")
if "theme_manager" in params:
    kwargs["theme_manager"] = ThemeManager(app)
if "worker_manager" in params:
    kwargs["worker_manager"] = WorkerManager(max_workers=1, log_path=app_data / "worker.log")
if "preview_service" in params:
    kwargs["preview_service"] = PreviewService()

win = MainWindow(**kwargs)
win.show()
app.processEvents()

# Locate the window's WorkerManager instance and warm up an active worker subprocess
wm = None
for attr in ("worker_manager", "_worker_manager", "workers", "_workers"):
    cand = getattr(win, attr, None)
    if isinstance(cand, WorkerManager):
        wm = cand
        break

if wm is None:
    for val in vars(win).values():
        if isinstance(val, WorkerManager):
            wm = val
            break

assert wm is not None, "MainWindow does not expose or hold a WorkerManager instance"

# Spawn a real worker subprocess via ping + preflight
wm.ping(timeout=10.0)
wm.preflight(pdf_path, timeout=15.0)
active_pids = wm.active_pids()
assert active_pids, "Expected at least one active worker subprocess before close()"

print("@@WORKER_PIDS@@" + json.dumps(active_pids), flush=True)

# Trigger normal window close lifecycle
win.close()
for _ in range(10):
    app.processEvents()
    time.sleep(0.03)

remaining = wm.active_pids()
print("@@REMAINING_PIDS@@" + json.dumps(remaining), flush=True)
sys.exit(0)
"""

    proc = subprocess.Popen(
        [_venv_python(), "-c", driver, str(sample_pdf), str(app_data)],
        cwd=str(PROJECT_ROOT),
        env=_headless_env(app_data),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    gui_pid = int(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=30.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate(timeout=5.0)
        pytest.fail(f"MainWindow close driver timed out.\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}")

    assert proc.returncode == 0, (
        f"MainWindow close driver failed (code={proc.returncode})\n"
        f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    _assert_no_crash_artifacts(app_data, stderr)

    worker_pids: list[int] = []
    remaining_pids: list[int] = []
    for line in stdout.splitlines():
        if line.startswith("@@WORKER_PIDS@@"):
            worker_pids = json.loads(line.removeprefix("@@WORKER_PIDS@@"))
        elif line.startswith("@@REMAINING_PIDS@@"):
            remaining_pids = json.loads(line.removeprefix("@@REMAINING_PIDS@@"))

    assert worker_pids, f"Failed to capture active worker PIDs from driver output:\n{stdout}"
    assert not remaining_pids, f"WorkerManager still reported active PIDs after close(): {remaining_pids}"

    still_alive = wait_for_pids_dead(worker_pids, timeout=3.0)
    assert not still_alive, f"Zombie worker PIDs survived MainWindow.close(): {still_alive}"

    children = wait_for_no_children(gui_pid, timeout=2.0)
    assert not children, f"Zombie child processes survived GUI exit: {children}"
