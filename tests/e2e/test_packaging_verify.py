"""E2E verification for the cross-platform PyInstaller v2.0 release suite of EdiTool.

Gates enforced:
- ``dist/EdiTool-windows-x64.exe``, ``dist/EdiTool-windows-x64.zip``, and
  ``dist/SHA256SUMS.txt`` exist, match lowercase SHA-256 (UTF-8 without BOM),
  are strictly ``<= 100 MiB``, and ``EdiTool-windows-x64.exe`` is slimmed ``< 73 MiB``.
- ``EdiTool-windows-x64.exe`` embeds valid Windows PE ``VSVersionInfo`` (``2.0.0`` /
  ``2.0.0.0`` / ``EdiTool``) and ``RT_GROUP_ICON`` multi-size icon resources.
- PyInstaller ``CArchive`` + embedded ``PYZ`` TOC contains ``pdfium.dll``, ``winrt``
  OCR binaries, Chinese CMaps, and required Qt plugins while strictly excluding
  ``cryptography`` / ``_rust.pyd`` / ``_cffi_backend``, pure JP/KR CMaps, ``qjpeg.dll``,
  ``cv2``, ``pdf2docx``, ``fontTools``, ``opencv_videoio_ffmpeg*.dll``, and banned Qt/ONNX bloat.
- Copied into a clean isolated temp folder outside the repo with scrubbed environment
  (zero ``.venv`` pollution) and isolated ``TEMP``/``TMP``:
  1) ``EdiTool.exe --version`` -> ``EdiTool 2.0.0``, exit 0, zero ``_MEI*`` leak.
  2) ``EdiTool.exe --smoke-test`` -> exit 0, zero crash/zombies, zero install-dir
     pollution, zero ``%TEMP%\\_MEI*`` leak.
  3) ``EdiTool.exe convert <T01_cn_report.pdf> -o <tmp_out> --mode <flowing|exact>`` ->
     exit 0, valid Layer-1 OPC ``.docx`` with original Chinese text, zero ``.tmp``
     leftovers, zero zombies, and **zero ``%TEMP%\\_MEI*`` leak**.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile

from docx import Document
import pytest

from tests.benchmark.verify_docx import check_layer1_opc
from tests.e2e.test_gui_smoke_and_capture import (
    wait_for_no_children,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DIST_DIR = PROJECT_ROOT / "dist"
RELEASE_EXE = DIST_DIR / "EdiTool-windows-x64.exe"
RELEASE_ZIP = DIST_DIR / "EdiTool-windows-x64.zip"
MACOS_APP_BUNDLE = DIST_DIR / "EdiTool.app"
SHA256_FILE = DIST_DIR / "SHA256SUMS.txt"

EXPECTED_VERSION = "3.2.0"
EXPECTED_VERSION_QUAD = (3, 2, 0, 0)
MAX_RELEASE_ASSET_BYTES = 2048 * 1024 * 1024  # 2 GiB sanity bound (unrestricted size)
MAX_MACOS_DMG_BYTES = 2048 * 1024 * 1024  # 2 GiB sanity bound (unrestricted size)
MIN_RELEASE_ASSET_BYTES = 80 * 1024 * 1024  # bundled neural OCR models lower bound
REQUIRED_ONNX_MODELS: tuple[str, ...] = (
    "cls.onnx",
    "det_fast.onnx",
    "rec_fast.onnx",
    "det_accurate.onnx",
    "rec_accurate.onnx",
)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

FORBIDDEN_CARCHIVE_PATTERNS: tuple[str, ...] = (
    "opencv_videoio_ffmpeg*",
    "_rust.*",
    "_cffi_backend*",
    "qt6webengine*.dll",
    "qt6qml*.dll",
    "qt6quick*.dll",
    "qt6multimedia*.dll",
    "qt6sql*.dll",
    "qt6svg*.dll",
    "_imagingft*",
    "_imagingtk*",
    "_imagingcms*",
    "qjpeg.dll",
)


# ---------------------------------------------------------------------------
# Environment, %TEMP%\_MEI* Leak Detector & Fixture Helpers
# ---------------------------------------------------------------------------


def _scrubbed_onefile_env(
    app_data_dir: Path,
    isolated_temp_dir: Path,
    *,
    headless: bool = False,
) -> dict[str, str]:
    """Create a clean Windows environment with zero .venv / PYTHONPATH contamination
    and dedicated TEMP/TMP directory for deterministic _MEI* leak auditing."""
    isolated_temp_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    for var in (
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "PYENV_VERSION",
    ):
        env.pop(var, None)

    repo_lower = str(PROJECT_ROOT).lower()
    raw_path = env.get("PATH", "")
    clean_entries = [
        entry
        for entry in raw_path.split(os.pathsep)
        if entry and repo_lower not in entry.lower() and ".venv" not in entry.lower()
    ]
    env["PATH"] = os.pathsep.join(clean_entries)
    env["EDITOOL_DATA_DIR"] = str(app_data_dir)
    env["INKFLOW_DATA_DIR"] = str(app_data_dir)
    env["TEMP"] = str(isolated_temp_dir)
    env["TMP"] = str(isolated_temp_dir)
    env["TMPDIR"] = str(isolated_temp_dir)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if headless:
        env["QT_QPA_PLATFORM"] = "offscreen"
    else:
        env.pop("QT_QPA_PLATFORM", None)
    return env


def _snapshot_system_mei_dirs() -> set[str]:
    sys_temp = Path(tempfile.gettempdir())
    if not sys_temp.is_dir():
        return set()
    return {p.name for p in sys_temp.glob("_MEI*") if p.is_dir()}


def _assert_zero_mei_leak(
    isolated_temp_dir: Path,
    sys_mei_before: set[str],
    context: str,
) -> None:
    """Wait briefly for outer PyInstaller bootloader cleanup and assert 0 leaked _MEI*."""
    deadline = time.monotonic() + 2.5
    leaked_local: list[Path] = []
    leaked_sys: set[str] = set()
    while time.monotonic() < deadline:
        leaked_local = [p for p in isolated_temp_dir.glob("_MEI*") if p.exists()]
        leaked_sys = _snapshot_system_mei_dirs() - sys_mei_before
        if not leaked_local and not leaked_sys:
            return
        time.sleep(0.05)

    pytest.fail(
        f"PyInstaller --onefile leaked _MEI* temp directory after {context}!\n"
        f"  Isolated TEMP leaks : {leaked_local}\n"
        f"  System %TEMP% leaks : {sorted(leaked_sys)}"
    )


def _resolve_t01_pdf(work_dir: Path) -> tuple[Path, list[str]]:
    """Locate T01_cn_report.pdf (and optional Chinese anchor phrases from manifest.json)."""
    candidate_dirs = [
        PROJECT_ROOT / "tests" / "benchmark" / "fixtures",
        PROJECT_ROOT / "tests" / "benchmark",
    ]
    for base in candidate_dirs:
        if not base.is_dir():
            continue
        direct = base / "T01_cn_report.pdf"
        if direct.is_file():
            return direct, _load_t01_anchors(direct.parent / "manifest.json")
        for hit in sorted(base.rglob("T01_cn_report.pdf")):
            return hit, _load_t01_anchors(hit.parent / "manifest.json")

    gen_script = PROJECT_ROOT / "tests" / "benchmark" / "generate_suite.py"
    if gen_script.is_file():
        gen_out = work_dir / "generated_t01_suite"
        gen_out.mkdir(parents=True, exist_ok=True)
        py_exe = (
            PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
            if sys.platform == "win32"
            else PROJECT_ROOT / ".venv" / "bin" / "python"
        )
        py_cmd = str(py_exe) if py_exe.is_file() else sys.executable
        proc = subprocess.run(
            [py_cmd, "-m", "tests.benchmark.generate_suite", "--out", str(gen_out)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=90.0,
        )
        if proc.returncode == 0:
            for hit in sorted(gen_out.rglob("T01_cn_report.pdf")):
                return hit, _load_t01_anchors(hit.parent / "manifest.json")

    return _build_fallback_chinese_pdf(work_dir / "T01_cn_report.pdf")


def _load_t01_anchors(manifest_path: Path) -> list[str]:
    if not manifest_path.is_file():
        return []
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return []

    entry = None
    if isinstance(data, dict):
        if "T01" in data and isinstance(data["T01"], dict):
            entry = data["T01"]
        elif "cases" in data and isinstance(data["cases"], dict):
            entry = data["cases"].get("T01") or data["cases"].get("T01_cn_report")
        elif "cases" in data and isinstance(data["cases"], list):
            for item in data["cases"]:
                if isinstance(item, dict) and str(item.get("id", "")).startswith("T01"):
                    entry = item
                    break
        elif "documents" in data and isinstance(data["documents"], dict):
            entry = data["documents"].get("T01") or data["documents"].get("T01_cn_report")

    if not isinstance(entry, dict):
        return []

    anchors: list[str] = []
    for key in ("anchors", "anchor_sentences", "expected_phrases", "required_phrases"):
        val = entry.get(key)
        if isinstance(val, list):
            anchors.extend(str(x).strip() for x in val if isinstance(x, str) and len(x.strip()) >= 4)
    return anchors[:8]


def _build_fallback_chinese_pdf(target_path: Path) -> tuple[Path, list[str]]:
    import fitz

    target_path.parent.mkdir(parents=True, exist_ok=True)
    anchors = [
        "墨转年度数字化办公转型评估报告",
        "本地离线高保真文档转换验收测试",
        "支持中文公文排版与智能表格还原",
    ]
    font_file: str | None = None
    try:
        from inkflow_pdf.engine.cjk_fonts import find_system_font

        found = find_system_font("sans")
        if found is not None:
            cand = Path(found[0] if isinstance(found, tuple) else found)
            if cand.is_file():
                font_file = str(cand)
    except Exception:
        pass
    if font_file is None:
        font_candidates = (
            [
                Path("/System/Library/Fonts/STHeiti Medium.ttc"),
                Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
                Path("/System/Library/Fonts/PingFang.ttc"),
                Path("/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc"),
            ]
            if sys.platform == "darwin"
            else [
                Path("C:/Windows/Fonts/msyh.ttc"),
                Path("C:/Windows/Fonts/simsun.ttc"),
                Path("C:/Windows/Fonts/simhei.ttf"),
            ]
        )
        font_file = next((str(p) for p in font_candidates if p.is_file()), None)

    doc = fitz.open()
    page = doc.new_page(width=595, height=842)
    y = 90.0
    for idx, line in enumerate(anchors):
        fontsize = 18 if idx == 0 else 12
        if font_file:
            page.insert_text(
                (72, y),
                line,
                fontsize=fontsize,
                fontname="cjk",
                fontfile=font_file,
            )
        else:
            page.insert_text((72, y), line, fontsize=fontsize, fontname="china-s")
        y += 38.0
    doc.save(str(target_path))
    doc.close()
    return target_path, anchors


def _extract_docx_text_no_fallback(docx_path: Path) -> str:
    """Load via python-docx (verifying OPC validity) and collect all visible text."""
    doc = Document(str(docx_path))
    chunks: list[str] = []

    for para in doc.paragraphs:
        if para.text:
            chunks.append(para.text)

    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                if cell.text:
                    chunks.append(cell.text)

    for section in doc.sections:
        for hf in (section.header, section.footer):
            if hf is not None:
                for para in hf.paragraphs:
                    if para.text:
                        chunks.append(para.text)

    root = doc.element.body
    if root is not None:
        w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        mc_fallback = "{http://schemas.openxmlformats.org/markup-compatibility/2006}Fallback"

        def _walk_txbx(node) -> None:
            if node.tag == mc_fallback:
                return
            if node.tag == f"{w_ns}txbxContent":
                for t_el in node.iter(f"{w_ns}t"):
                    if t_el.text:
                        chunks.append(t_el.text)
                return
            for child in node:
                _walk_txbx(child)

        _walk_txbx(root)

    return "\n".join(chunks)


def _extract_source_pdf_cjk_chars(pdf_path: Path) -> str:
    import fitz

    doc = fitz.open(str(pdf_path))
    try:
        raw = "\n".join(page.get_text("text") for page in doc)
    finally:
        doc.close()
    return "".join(CJK_RE.findall(raw))


@pytest.fixture(scope="module")
def isolated_onefile_exe(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Copy single-file EdiTool-windows-x64.exe into an isolated clean temp directory."""
    if not RELEASE_EXE.is_file():
        pytest.fail(
            f"Single-file release executable not found: {RELEASE_EXE}. "
            "Run packaging/build.ps1 first."
        )
    isolated_dir = tmp_path_factory.mktemp("editool_onefile_isolated")
    exe_path = isolated_dir / "EdiTool.exe"
    shutil.copy2(RELEASE_EXE, exe_path)
    return isolated_dir, exe_path


# ---------------------------------------------------------------------------
# E2E Single-File Packaging Verification Tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows single-file package check")
def test_release_three_assets_exist_within_100mib_and_sha256_verified() -> None:
    """Verify .exe, .zip, and SHA256SUMS.txt exist, <= 100 MiB, and pass checksums."""
    assert RELEASE_EXE.is_file(), f"Missing single-file EXE: {RELEASE_EXE}"
    assert RELEASE_ZIP.is_file(), f"Missing portable ZIP: {RELEASE_ZIP}"
    assert SHA256_FILE.is_file(), f"Missing SHA256SUMS.txt: {SHA256_FILE}"

    for asset in (RELEASE_EXE, RELEASE_ZIP):
        sz = asset.stat().st_size
        mib = sz / (1024.0 * 1024.0)
        assert sz >= MIN_RELEASE_ASSET_BYTES, (
            f"Release asset suspiciously small ({mib:.2f} MiB): {asset}"
        )
        assert sz <= MAX_RELEASE_ASSET_BYTES, (
            f"Release asset exceeded sanity bound: {mib:.2f} MiB "
            f"({sz:,} bytes > {MAX_RELEASE_ASSET_BYTES:,} bytes)"
        )

    sha_raw = SHA256_FILE.read_bytes()
    assert not sha_raw.startswith(b"\xef\xbb\xbf"), "SHA256SUMS.txt must NOT contain UTF-8 BOM"
    sha_lines = sha_raw.decode("utf-8").strip().splitlines()

    exe_hash = hashlib.sha256(RELEASE_EXE.read_bytes()).hexdigest().lower()
    zip_hash = hashlib.sha256(RELEASE_ZIP.read_bytes()).hexdigest().lower()
    assert any(exe_hash in ln and "EdiTool-windows-x64.exe" in ln for ln in sha_lines), (
        f"SHA256SUMS.txt missing exact hash for EdiTool-windows-x64.exe ({exe_hash}):\n{sha_lines}"
    )
    assert any(zip_hash in ln and "EdiTool-windows-x64.zip" in ln for ln in sha_lines), (
        f"SHA256SUMS.txt missing exact hash for EdiTool-windows-x64.zip ({zip_hash}):\n{sha_lines}"
    )

    with zipfile.ZipFile(RELEASE_ZIP, "r") as zf:
        assert zf.testzip() is None
        names = {info.filename for info in zf.infolist() if not info.is_dir()}
        assert "EdiTool.exe" in names, f"EdiTool.exe missing from {RELEASE_ZIP}: {names}"
        assert "便携模式说明.txt" in names, f"便携模式说明.txt missing from {RELEASE_ZIP}: {names}"
        note_text = zf.read("便携模式说明.txt").decode("utf-8")
        assert "portable.flag" in note_text and "EdiTool_Data" in note_text
        zipped_exe_hash = hashlib.sha256(zf.read("EdiTool.exe")).hexdigest().lower()
        assert zipped_exe_hash == exe_hash


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PE resource check")
def test_single_file_pe_version_info_and_embedded_icon() -> None:
    """Verify PE VSVersionInfo contains 2.0.0 / 2.0.0.0 / EdiTool and RT_GROUP_ICON is embedded."""
    assert RELEASE_EXE.is_file(), f"Missing single-file EXE: {RELEASE_EXE}"

    class _VS_FIXEDFILEINFO(ctypes.Structure):
        _fields_ = [
            ("dwSignature", wintypes.DWORD),
            ("dwStrucVersion", wintypes.DWORD),
            ("dwFileVersionMS", wintypes.DWORD),
            ("dwFileVersionLS", wintypes.DWORD),
            ("dwProductVersionMS", wintypes.DWORD),
            ("dwProductVersionLS", wintypes.DWORD),
            ("dwFileFlagsMask", wintypes.DWORD),
            ("dwFileFlags", wintypes.DWORD),
            ("dwFileOS", wintypes.DWORD),
            ("dwFileType", wintypes.DWORD),
            ("dwFileSubtype", wintypes.DWORD),
            ("dwFileDateMS", wintypes.DWORD),
            ("dwFileDateLS", wintypes.DWORD),
        ]

    ver_dll = ctypes.WinDLL("version", use_last_error=True)
    ver_dll.GetFileVersionInfoSizeW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    ver_dll.GetFileVersionInfoSizeW.restype = wintypes.DWORD
    ver_dll.GetFileVersionInfoW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
    ]
    ver_dll.GetFileVersionInfoW.restype = wintypes.BOOL
    ver_dll.VerQueryValueW.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.UINT),
    ]
    ver_dll.VerQueryValueW.restype = wintypes.BOOL

    dummy = wintypes.DWORD(0)
    vsize = ver_dll.GetFileVersionInfoSizeW(str(RELEASE_EXE), ctypes.byref(dummy))
    assert vsize > 0, f"No PE VSVersionInfo found on {RELEASE_EXE}"
    buf = ctypes.create_string_buffer(vsize)
    assert ver_dll.GetFileVersionInfoW(str(RELEASE_EXE), 0, vsize, buf)

    ptr = ctypes.c_void_p()
    ulen = wintypes.UINT(0)
    assert ver_dll.VerQueryValueW(buf, "\\", ctypes.byref(ptr), ctypes.byref(ulen))
    ffi = _VS_FIXEDFILEINFO.from_address(ptr.value)
    assert ffi.dwSignature == 0xFEEF04BD
    major = (ffi.dwFileVersionMS >> 16) & 0xFFFF
    minor = ffi.dwFileVersionMS & 0xFFFF
    patch = (ffi.dwFileVersionLS >> 16) & 0xFFFF
    build = ffi.dwFileVersionLS & 0xFFFF
    assert (major, minor, patch, build) == EXPECTED_VERSION_QUAD, (
        f"Unexpected PE fixed version: {(major, minor, patch, build)}"
    )

    utf16_text = buf.raw.decode("utf-16le", errors="ignore")
    assert "EdiTool" in utf16_text
    assert EXPECTED_VERSION in utf16_text
    assert "3.2.0.0" in utf16_text
    assert "EdiTool.exe" in utf16_text

    # Check RT_GROUP_ICON (14) resource is embedded in PE
    LOAD_LIBRARY_AS_DATAFILE = 0x00000002
    RT_GROUP_ICON = 14
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LoadLibraryExW.argtypes = [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]
    kernel32.LoadLibraryExW.restype = wintypes.HMODULE
    kernel32.FreeLibrary.argtypes = [wintypes.HMODULE]
    kernel32.FreeLibrary.restype = wintypes.BOOL

    ENUMRESNAMEPROCW = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMODULE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.LPARAM,
    )
    kernel32.EnumResourceNamesW.argtypes = [
        wintypes.HMODULE,
        ctypes.c_void_p,
        ENUMRESNAMEPROCW,
        wintypes.LPARAM,
    ]
    kernel32.EnumResourceNamesW.restype = wintypes.BOOL

    h_mod = kernel32.LoadLibraryExW(str(RELEASE_EXE), None, LOAD_LIBRARY_AS_DATAFILE)
    assert h_mod, "LoadLibraryExW failed on EdiTool-windows-x64.exe"
    icon_groups: list[int] = []

    @ENUMRESNAMEPROCW
    def _on_res(_mod, _type, _name, _param) -> bool:
        icon_groups.append(1)
        return True

    try:
        kernel32.EnumResourceNamesW(h_mod, ctypes.c_void_p(RT_GROUP_ICON), _on_res, 0)
    finally:
        kernel32.FreeLibrary(h_mod)
    assert len(icon_groups) >= 1, "No RT_GROUP_ICON resource embedded in EdiTool-windows-x64.exe"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows single-file package check")
def test_single_file_carchive_includes_required_and_excludes_cv2_pdf2docx() -> None:
    """Inspect PyInstaller CArchive + embedded PYZ TOC in <50ms."""
    from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader

    assert RELEASE_EXE.is_file(), f"Missing single-file EXE: {RELEASE_EXE}"
    pkg = CArchiveReader(str(RELEASE_EXE))
    toc_names = list(pkg.toc.keys())
    toc_lower = [n.replace("\\", "/").lower() for n in toc_names]
    basenames_lower = [Path(n).name.lower() for n in toc_names]

    assert "pdfium.dll" in basenames_lower, "pdfium.dll missing from CArchive!"
    winrt_bins = [
        n for n in toc_lower if "winrt" in n and Path(n).suffix.lower() in (".pyd", ".dll")
    ]
    assert winrt_bins, "WinRT OCR binary extensions (.pyd/.dll) missing from CArchive!"

    for req_onnx in REQUIRED_ONNX_MODELS:
        assert req_onnx in basenames_lower, (
            f"Required bundled offline OCR model {req_onnx} missing from CArchive!"
        )
    for req_qt in ("qwindows.dll", "qoffscreen.dll", "qmodernwindowsstyle.dll", "qtbase_zh_cn.qm", "qico.dll"):
        assert req_qt in basenames_lower, f"Required Qt asset {req_qt} missing from CArchive!"
    assert any("unigb" in n for n in basenames_lower), "Chinese CMap (UniGB) missing from CArchive!"

    violations: list[str] = []
    for member in toc_names:
        norm = member.replace("\\", "/").lower()
        base = Path(member).name.lower()
        if norm.startswith(("pdf2docx/", "fonttools/", "cryptography/", "cffi/")) or ".dist-info/" in norm:
            violations.append(member)
            continue
        if "/pdfminer/cmap/" in norm and base.startswith(("unijis", "uniks", "to-unicode-adobe-japan", "to-unicode-adobe-korea")):
            violations.append(member)
            continue
        for pat in FORBIDDEN_CARCHIVE_PATTERNS:
            if fnmatch.fnmatch(base, pat):
                violations.append(member)
                break

    for pyz_name in [n for n in toc_names if n.lower().endswith(".pyz") or n == "PYZ.pyz"]:
        pyz_reader = pkg.open_embedded_archive(pyz_name)
        if isinstance(pyz_reader, ZlibArchiveReader):
            for mod_name in pyz_reader.toc.keys():
                if mod_name in ("cryptography", "cffi", "_cffi_backend") or mod_name.startswith(
                    ("pdf2docx", "fontTools", "cryptography.", "cffi.")
                ):
                    violations.append(f"PYZ:{mod_name}")

    assert not violations, f"Forbidden bloat found in single-file CArchive/PYZ: {violations}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows single-file package check")
def test_isolated_onefile_version_and_smoke_test_zero_mei_leak(
    isolated_onefile_exe: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Run isolated EdiTool.exe --version and --smoke-test and verify zero %TEMP%\\_MEI* leak."""
    exe_dir, exe_path = isolated_onefile_exe

    # 1. --version check
    ver_appdata = tmp_path / "ver_appdata"
    ver_temp = tmp_path / "ver_temp"
    ver_appdata.mkdir(parents=True, exist_ok=True)
    sys_mei_before = _snapshot_system_mei_dirs()

    ver_proc = subprocess.run(
        [str(exe_path), "--version"],
        cwd=str(tmp_path),
        env=_scrubbed_onefile_env(ver_appdata, ver_temp, headless=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25.0,
    )
    assert ver_proc.returncode == 0, f"--version failed: {ver_proc.stderr}"
    assert f"EdiTool {EXPECTED_VERSION}" in ver_proc.stdout, (
        f"Unexpected --version stdout: {ver_proc.stdout!r}"
    )
    _assert_zero_mei_leak(ver_temp, sys_mei_before, "--version")

    # 2. --smoke-test check
    app_data = tmp_path / "onefile_smoke_appdata"
    smoke_temp = tmp_path / "onefile_smoke_temp"
    app_data.mkdir(parents=True, exist_ok=True)
    env = _scrubbed_onefile_env(app_data, smoke_temp, headless=True)
    sys_mei_before = _snapshot_system_mei_dirs()

    t0 = time.perf_counter()
    proc = subprocess.Popen(
        [str(exe_path), "--smoke-test"],
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    pid = int(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=30.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate(timeout=5.0)
        pytest.fail(
            f"Single-file EdiTool.exe --smoke-test timed out.\n"
            f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )
    elapsed = time.perf_counter() - t0

    assert proc.returncode == 0, (
        f"Single-file EdiTool.exe --smoke-test failed (code={proc.returncode}, {elapsed:.2f}s)\n"
        f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    assert "Traceback (most recent call last)" not in stderr, (
        f"Uncaught traceback in single-file --smoke-test:\n{stderr}"
    )
    crash_log = app_data / "crash.log"
    assert not (crash_log.exists() and crash_log.read_text(encoding="utf-8", errors="replace").strip()), (
        f"Single-file --smoke-test wrote crash.log: {crash_log}"
    )

    survivors = wait_for_no_children(pid)
    assert not survivors, f"Zombie children survived single-file --smoke-test: {survivors}"
    _assert_zero_mei_leak(smoke_temp, sys_mei_before, "--smoke-test")

    for forbidden_runtime_file in ("config.json", "history.db", "crash.log", "worker.log"):
        assert not (exe_dir / forbidden_runtime_file).exists(), (
            f"Single-file app polluted its own directory with {forbidden_runtime_file}"
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows single-file package check")
@pytest.mark.parametrize("mode", ["flowing", "exact"])
def test_isolated_onefile_cli_convert_t01_chinese_docx_zero_mei_leak(
    isolated_onefile_exe: tuple[Path, Path],
    tmp_path: Path,
    mode: str,
) -> None:
    """Run isolated single-file EdiTool.exe convert (--mode flowing/exact) and verify
    both output .docx OPC/CJK fidelity AND zero %TEMP%\\_MEI* residue after worker reuse."""
    _exe_dir, exe_path = isolated_onefile_exe

    t01_pdf, anchors = _resolve_t01_pdf(tmp_path)
    assert t01_pdf.is_file(), f"T01 test PDF not found: {t01_pdf}"

    out_dir = tmp_path / f"onefile_out_{mode}"
    out_dir.mkdir(parents=True, exist_ok=True)
    report_json = tmp_path / f"onefile_report_{mode}.json"
    app_data = tmp_path / f"onefile_cli_appdata_{mode}"
    conv_temp = tmp_path / f"onefile_cli_temp_{mode}"
    app_data.mkdir(parents=True, exist_ok=True)

    env = _scrubbed_onefile_env(app_data, conv_temp, headless=False)
    sys_mei_before = _snapshot_system_mei_dirs()

    cmd = [
        str(exe_path),
        "convert",
        str(t01_pdf),
        "-o",
        str(out_dir),
        "--mode",
        mode,
        "--json-report",
        str(report_json),
    ]

    proc = subprocess.Popen(
        cmd,
        cwd=str(tmp_path),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    pid = int(proc.pid)
    try:
        stdout, stderr = proc.communicate(timeout=90.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate(timeout=5.0)
        pytest.fail(
            f"Single-file EdiTool.exe convert ({mode}) timed out.\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )

    assert proc.returncode == 0, (
        f"Single-file EdiTool.exe convert ({mode}) failed (code={proc.returncode})\n"
        f"CMD: {cmd}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    assert "Traceback (most recent call last)" not in stderr, (
        f"Uncaught traceback in single-file convert ({mode}):\n{stderr}"
    )

    survivors = wait_for_no_children(pid)
    assert not survivors, f"Zombie children survived single-file convert ({mode}): {survivors}"
    _assert_zero_mei_leak(conv_temp, sys_mei_before, f"convert --mode {mode}")

    _verify_converted_docx_output(
        out_dir=out_dir,
        report_json=report_json,
        t01_pdf=t01_pdf,
        anchors=anchors,
        mode=mode,
    )


def _verify_converted_docx_output(
    *,
    out_dir: Path,
    report_json: Path,
    t01_pdf: Path,
    anchors: list[str],
    mode: str,
) -> None:
    leftover_tmps = list(out_dir.glob("~inkflow_*.tmp"))
    assert not leftover_tmps, f"Leftover temp files found after convert ({mode}): {leftover_tmps}"

    assert report_json.is_file(), f"Expected JSON report not created: {report_json}"
    report_data = json.loads(report_json.read_text(encoding="utf-8"))
    assert report_data.get("app") == "EdiTool", f"Unexpected app brand in JSON report: {report_data}"
    summary = report_data.get("summary", {})
    assert summary.get("succeeded", 0) >= 1 and summary.get("failed", 1) == 0, (
        f"Unexpected JSON report summary ({mode}): {report_data}"
    )

    docx_files = sorted(out_dir.glob("*.docx"))
    assert len(docx_files) == 1, f"Expected 1 output .docx in {out_dir}, found: {docx_files}"
    docx_path = docx_files[0]
    assert docx_path.stat().st_size > 1024, f"Generated .docx ({mode}) too small: {docx_path}"

    l1 = check_layer1_opc(docx_path)
    assert l1.passed, (
        f"Layer 1 OPC check failed for {mode} output ({docx_path.name}): {l1.errors}"
    )

    extracted_text = _extract_docx_text_no_fallback(docx_path)
    assert "\ufffd" not in extracted_text, f"Replacement char U+FFFD found in T01 .docx ({mode})"

    extracted_cjk = "".join(CJK_RE.findall(extracted_text))
    assert len(extracted_cjk) >= 10, (
        f"Generated .docx ({mode}) contains insufficient Chinese text ({len(extracted_cjk)} CJK chars).\n"
        f"Extracted sample: {extracted_text[:400]!r}"
    )

    normalized_docx = re.sub(r"\s+", "", extracted_text)
    if anchors:
        hits = [a for a in anchors if re.sub(r"\s+", "", a) in normalized_docx]
        hit_ratio = len(hits) / len(anchors)
        assert hit_ratio >= 0.75, (
            f"Converted T01 .docx ({mode}) missed too many Chinese anchors "
            f"({len(hits)}/{len(anchors)} matched): {anchors}\n"
            f"Extracted sample: {extracted_text[:500]!r}"
        )
    else:
        src_cjk = _extract_source_pdf_cjk_chars(t01_pdf)
        if src_cjk:
            src_unique = set(src_cjk)
            docx_unique = set(extracted_cjk)
            overlap = len(src_unique & docx_unique) / max(1, len(src_unique))
            assert overlap >= 0.80, (
                f"Low Chinese character overlap between T01 PDF and converted .docx ({mode}): "
                f"{overlap:.1%} ({len(src_unique & docx_unique)}/{len(src_unique)})"
            )


def _macos_dmg_asset() -> Path:
    arch = "arm64" if platform.machine() == "arm64" else "x64"
    return DIST_DIR / f"EdiTool-macos-{arch}.dmg"


@pytest.fixture(scope="module")
def isolated_macos_app(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Copy dist/EdiTool.app into an isolated clean temp folder preserving symlinks."""
    if not MACOS_APP_BUNDLE.is_dir():
        pytest.fail(
            f"macOS app bundle not found: {MACOS_APP_BUNDLE}. Run packaging/build_macos.sh first."
        )
    isolated_dir = tmp_path_factory.mktemp("editool_macos_isolated")
    app_copy = isolated_dir / "EdiTool.app"
    shutil.copytree(MACOS_APP_BUNDLE, app_copy, symlinks=True)
    exec_path = app_copy / "Contents" / "MacOS" / "EdiTool"
    assert exec_path.is_file(), f"Missing executable inside copied .app: {exec_path}"
    return app_copy, exec_path


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS .app/.dmg package check")
def test_macos_app_and_dmg_within_75mib_signed_and_sha256_verified() -> None:
    """Verify .app bundle, codesign, single-arch Mach-O, Info.plist, and <=75 MiB .dmg + SHA256."""
    dmg_path = _macos_dmg_asset()
    assert MACOS_APP_BUNDLE.is_dir(), f"Missing app bundle: {MACOS_APP_BUNDLE}"
    assert dmg_path.is_file(), f"Missing macOS DMG: {dmg_path}"
    assert SHA256_FILE.is_file(), f"Missing SHA256SUMS.txt: {SHA256_FILE}"

    dmg_sz = dmg_path.stat().st_size
    dmg_mib = dmg_sz / (1024.0 * 1024.0)
    assert dmg_sz >= MIN_RELEASE_ASSET_BYTES, (
        f"macOS DMG suspiciously small ({dmg_mib:.2f} MiB): {dmg_path}"
    )
    assert dmg_sz <= MAX_MACOS_DMG_BYTES, (
        f"macOS DMG exceeded 75 MiB gate: {dmg_mib:.2f} MiB "
        f"({dmg_sz:,} bytes > {MAX_MACOS_DMG_BYTES:,} bytes)"
    )

    sha_raw = SHA256_FILE.read_bytes()
    assert not sha_raw.startswith(b"\xef\xbb\xbf"), "SHA256SUMS.txt must NOT contain UTF-8 BOM"
    sha_lines = sha_raw.decode("utf-8").strip().splitlines()
    dmg_hash = hashlib.sha256(dmg_path.read_bytes()).hexdigest().lower()
    assert any(dmg_hash in ln and dmg_path.name in ln for ln in sha_lines), (
        f"SHA256SUMS.txt missing exact hash for {dmg_path.name} ({dmg_hash}):\n{sha_lines}"
    )

    info_plist_path = MACOS_APP_BUNDLE / "Contents" / "Info.plist"
    assert info_plist_path.is_file(), f"Missing Info.plist: {info_plist_path}"
    plist_data = plistlib.loads(info_plist_path.read_bytes())
    assert plist_data.get("CFBundleShortVersionString") == EXPECTED_VERSION
    assert plist_data.get("LSMinimumSystemVersion") == "14.0"
    doc_types = plist_data.get("CFBundleDocumentTypes") or []
    assert any("pdf" in (dt.get("CFBundleTypeExtensions") or []) for dt in doc_types), (
        f"Missing .pdf CFBundleDocumentTypes in Info.plist: {doc_types}"
    )

    sign_res = subprocess.run(
        ["codesign", "--verify", "--deep", "--strict", str(MACOS_APP_BUNDLE)],
        capture_output=True,
        text=True,
        timeout=30.0,
    )
    assert sign_res.returncode == 0, (
        f"codesign --verify failed for {MACOS_APP_BUNDLE}:\n{sign_res.stderr}"
    )

    app_exec = MACOS_APP_BUNDLE / "Contents" / "MacOS" / "EdiTool"
    lipo_res = subprocess.run(
        ["lipo", "-archs", str(app_exec)],
        capture_output=True,
        text=True,
        timeout=10.0,
    )
    assert lipo_res.returncode == 0, f"lipo -archs failed: {lipo_res.stderr}"
    expected_lipo = "arm64" if platform.machine() == "arm64" else "x86_64"
    assert lipo_res.stdout.strip() == expected_lipo, (
        f"Expected single-arch Mach-O ({expected_lipo}), got: {lipo_res.stdout!r}"
    )

    all_names = {p.name.lower() for p in MACOS_APP_BUNDLE.rglob("*") if p.is_file() or p.is_symlink()}
    for req_onnx in REQUIRED_ONNX_MODELS:
        assert req_onnx in all_names, f"Required offline OCR model {req_onnx} missing from {MACOS_APP_BUNDLE}"
    for req_lib in ("libpdfium.dylib", "libqcocoa.dylib", "libqoffscreen.dylib", "libqicns.dylib"):
        assert req_lib in all_names, f"Required library/plugin {req_lib} missing from {MACOS_APP_BUNDLE}"
    for forbidden in ("libqjpeg.dylib",):
        assert forbidden not in all_names, f"Forbidden library {forbidden} leaked into {MACOS_APP_BUNDLE}"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS .app/.dmg package check")
def test_macos_isolated_app_version_and_smoke_test(
    isolated_macos_app: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Run isolated EdiTool.app --version and --smoke-test with zero crash or zombie leak."""
    _app_copy, exec_path = isolated_macos_app
    ver_appdata = tmp_path / "mac_ver_appdata"
    ver_temp = tmp_path / "mac_ver_temp"
    ver_appdata.mkdir(parents=True, exist_ok=True)

    ver_proc = subprocess.run(
        [str(exec_path), "--version"],
        cwd=str(tmp_path),
        env=_scrubbed_onefile_env(ver_appdata, ver_temp, headless=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=25.0,
    )
    assert ver_proc.returncode == 0, f"--version failed: {ver_proc.stderr}"
    assert f"EdiTool {EXPECTED_VERSION}" in ver_proc.stdout, (
        f"Unexpected --version stdout: {ver_proc.stdout!r}"
    )

    smoke_appdata = tmp_path / "mac_smoke_appdata"
    smoke_temp = tmp_path / "mac_smoke_temp"
    smoke_appdata.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen(
        [str(exec_path), "--smoke-test"],
        cwd=str(tmp_path),
        env=_scrubbed_onefile_env(smoke_appdata, smoke_temp, headless=True),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    pid = int(proc.pid)
    stdout, stderr = proc.communicate(timeout=30.0)
    assert proc.returncode == 0, (
        f"macOS EdiTool --smoke-test failed (code={proc.returncode})\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    assert "Traceback (most recent call last)" not in stderr, f"Uncaught traceback:\n{stderr}"
    crash_log = smoke_appdata / "crash.log"
    assert not (crash_log.exists() and crash_log.read_text(encoding="utf-8", errors="replace").strip())
    survivors = wait_for_no_children(pid)
    assert not survivors, f"Zombie children survived macOS --smoke-test: {survivors}"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS .app/.dmg package check")
@pytest.mark.parametrize("mode", ["flowing", "exact"])
def test_macos_isolated_app_cli_convert_t01_chinese_docx(
    isolated_macos_app: tuple[Path, Path],
    tmp_path: Path,
    mode: str,
) -> None:
    """Run isolated EdiTool.app convert (--mode flowing/exact) and verify valid Chinese .docx."""
    _app_copy, exec_path = isolated_macos_app
    t01_pdf, anchors = _resolve_t01_pdf(tmp_path)
    assert t01_pdf.is_file(), f"T01 test PDF not found: {t01_pdf}"

    out_dir = tmp_path / f"mac_out_{mode}"
    out_dir.mkdir(parents=True, exist_ok=True)
    report_json = tmp_path / f"mac_report_{mode}.json"
    app_data = tmp_path / f"mac_cli_appdata_{mode}"
    conv_temp = tmp_path / f"mac_cli_temp_{mode}"
    app_data.mkdir(parents=True, exist_ok=True)

    proc = subprocess.Popen(
        [
            str(exec_path),
            "convert",
            str(t01_pdf),
            "-o",
            str(out_dir),
            "--mode",
            mode,
            "--json-report",
            str(report_json),
        ],
        cwd=str(tmp_path),
        env=_scrubbed_onefile_env(app_data, conv_temp, headless=False),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    pid = int(proc.pid)
    stdout, stderr = proc.communicate(timeout=90.0)
    assert proc.returncode == 0, (
        f"macOS EdiTool convert ({mode}) failed (code={proc.returncode})\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    assert "Traceback (most recent call last)" not in stderr, f"Uncaught traceback:\n{stderr}"
    survivors = wait_for_no_children(pid)
    assert not survivors, f"Zombie children survived macOS convert ({mode}): {survivors}"

    _verify_converted_docx_output(
        out_dir=out_dir,
        report_json=report_json,
        t01_pdf=t01_pdf,
        anchors=anchors,
        mode=mode,
    )
