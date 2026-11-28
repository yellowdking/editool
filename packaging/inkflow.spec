# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller --onefile specification for EdiTool v1.1 (本地离线 PDF 转 Word 工作台).

Guarantees:
- Single-file executable ``dist/EdiTool.exe`` (``exclude_binaries=False``, ``console=False``,
  ``disable_windowed_traceback=True``, ``upx=False``) with embedded 7-size ``.ico``
  and Windows PE ``VSVersionInfo``.
- Explicitly collects ``pypdfium2_raw/pdfium.dll``, ``winrt`` binary extensions
  and ``.pywinrt`` metadata tables, ``python-docx`` template, and ``pdfminer`` CMaps.
- Cross-version safe across Python 3.12-3.15 (collects ``abi3t-compat/python3t.dll``
  only when present on Python 3.15+).
- Deeply strips dead/unused heavy modules (``cv2``, ``pdf2docx``, ``fontTools``,
  ``lxml.objectify/html/sax/isoschematron``, ``numpy.random/fft/f2py/testing``,
  ``PIL._imagingft/_imagingtk``, unused Qt6 modules & plugins) to keep the single-file
  EXE ~75 MB (strictly <= 100 MiB).
"""

from __future__ import annotations

import runpy
import sys as _sys
from pathlib import Path
from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

REPO_ROOT = Path(SPECPATH).resolve().parent
SRC_DIR = REPO_ROOT / "src"
ENTRY_SCRIPT = SRC_DIR / "inkflow_pdf" / "main.py"
ICON_PATH = REPO_ROOT / "packaging" / "assets" / "app.ico"
VERSION_INFO_PATH = REPO_ROOT / "build" / "version_info.txt"

# Ensure icon and PE version resource exist even when pyinstaller is invoked directly
if not ICON_PATH.is_file():
    runpy.run_path(str(REPO_ROOT / "packaging" / "icon_gen.py"), run_name="__main__")
if not VERSION_INFO_PATH.is_file():
    runpy.run_path(str(REPO_ROOT / "packaging" / "version_info.py"), run_name="__main__")

# ---------------------------------------------------------------------------
# Explicit Binary & Data Collection
# ---------------------------------------------------------------------------

collected_binaries: list[tuple[str, str]] = []
collected_datas: list[tuple[str, str]] = []
hidden_imports: list[str] = []

# 1. All inkflow_pdf submodules (entry lazily imports worker, cli, ui, engine)
hidden_imports += collect_submodules("inkflow_pdf")
hidden_imports += [
    "inkflow_pdf.engine.pipeline",
    "inkflow_pdf.engine.preflight",
    "inkflow_pdf.engine.preprocessor",
    "inkflow_pdf.engine.table_enhancer",
    "inkflow_pdf.engine.flowing_converter",
    "inkflow_pdf.engine.exact_converter",
    "inkflow_pdf.engine.cjk_fonts",
    "inkflow_pdf.engine.ooxml_sanitizer",
]

# 2. pypdfium2_raw (pdfium.dll + version.json)
collected_binaries += collect_dynamic_libs("pypdfium2_raw")
collected_datas += collect_data_files("pypdfium2_raw")
try:
    import pypdfium2_raw

    raw_dir = Path(pypdfium2_raw.__file__).resolve().parent
    pdfium_dll = raw_dir / "pdfium.dll"
    if pdfium_dll.is_file():
        collected_binaries.append((str(pdfium_dll), "pypdfium2_raw"))
except Exception as exc:
    raise RuntimeError(f"Failed to locate pypdfium2_raw/pdfium.dll: {exc}") from exc

# 3. Windows WinRT OCR runtime (_winrt*.pyd + *.pywinrt tables across namespace pkg)
winrt_submodules = [
    "winrt",
    "winrt._winrt",
    "winrt.runtime",
    "winrt.runtime._internals",
    "winrt.runtime.interop",
    "winrt.system",
    "winrt.system.hresult",
    "winrt.windows.foundation",
    "winrt.windows.foundation.collections",
    "winrt.windows.globalization",
    "winrt.windows.graphics.imaging",
    "winrt.windows.media.ocr",
    "winrt.windows.storage.streams",
]
hidden_imports += winrt_submodules
try:
    import winrt

    for path_entry in list(winrt.__path__):
        winrt_root = Path(path_entry).resolve()
        for fpath in winrt_root.rglob("*"):
            if not fpath.is_file() or "__pycache__" in fpath.parts:
                continue
            rel_parent = fpath.parent.relative_to(winrt_root)
            dest = str(Path("winrt") / rel_parent) if str(rel_parent) != "." else "winrt"
            suffix = fpath.suffix.lower()
            if suffix in (".pyd", ".dll"):
                collected_binaries.append((str(fpath), dest))
            elif suffix == ".pywinrt":
                collected_datas.append((str(fpath), dest))
except Exception as exc:
    raise RuntimeError(f"Failed to collect WinRT OCR binaries/tables: {exc}") from exc

# 4. python-docx templates & pdfminer CJK CMaps
collected_datas += collect_data_files("docx")
collected_datas += collect_data_files("pdfminer")

# 5. Optional Python 3.15+ abi3t compatibility shim (abi3t-compat/python3t.dll).
# Only collected when the file actually exists; safely skipped on Python 3.12-3.14.
_seen_abi3t_dlls: set[str] = set()
for _py_root in (
    Path(_sys.base_prefix),
    Path(_sys.prefix),
    Path(_sys.executable).resolve().parent,
):
    _abi3t_dir = _py_root / "abi3t-compat"
    if not _abi3t_dir.is_dir():
        continue
    for _dll in sorted(_abi3t_dir.glob("*.dll")):
        if _dll.is_file():
            _key = _dll.name.lower()
            if _key not in _seen_abi3t_dlls:
                collected_binaries.append((str(_dll), "."))
                _seen_abi3t_dlls.add(_key)

hidden_imports += [
    "pymupdf",
    "fitz",
    "pdfplumber",
    "pdfminer.high_level",
    "pdfminer.layout",
    "pypdfium2",
    "pypdfium2_raw",
    "docx",
    "lxml",
    "lxml.etree",
    "lxml._elementpath",
    "PIL",
    "PIL.Image",
    "PIL.ImageOps",
    "PIL.ImageDraw",
    "numpy",
]

# ---------------------------------------------------------------------------
# Strict Exclusions (Dead Dependencies, Unused Subpackages & Qt Bloat)
# ---------------------------------------------------------------------------

EXCLUDED_MODULES = [
    # Removed/unused heavy dependencies (V1.1 pure Pillow+NumPy architecture)
    "cv2",
    "pdf2docx",
    "fontTools",
    # Unused lxml extensions (python-docx & ooxml_sanitizer only use etree + _elementpath)
    "lxml.objectify",
    "lxml.html",
    "lxml.sax",
    "lxml.builder",
    "lxml.isoschematron",
    "lxml.cssselect",
    "lxml.doctestcompare",
    # Unused NumPy subpackages (OCR/image array ops only use core ndarray/linalg)
    "numpy.random",
    "numpy.fft",
    "numpy.f2py",
    "numpy.testing",
    "numpy.polynomial",
    # Unused Pillow native extensions (zero ImageFont / Tk usage in runtime)
    "PIL._imagingft",
    "PIL._imagingtk",
    "PIL.ImageTk",
    # Explicitly forbidden or dev-only packages
    "fire",
    "tkinter",
    "_tkinter",
    "tcl",
    "tk",
    "turtle",
    "pytest",
    "_pytest",
    "py",
    "pluggy",
    "iniconfig",
    "doctest",
    "pydoc",
    "onnxruntime",
    "rapidocr",
    "rapidocr_onnxruntime",
    "pikepdf",
    "pypdf",
    "shapely",
    "psutil",
    "matplotlib",
    "scipy",
    "pandas",
    "IPython",
    "jupyter",
    # Unused PySide6 modules
    "PySide6.QtWebEngine",
    "PySide6.QtWebEngineCore",
    "PySide6.QtWebEngineWidgets",
    "PySide6.QtWebEngineQuick",
    "PySide6.QtWebChannel",
    "PySide6.QtWebSockets",
    "PySide6.QtQml",
    "PySide6.QtQuick",
    "PySide6.QtQuickWidgets",
    "PySide6.QtQuickControls2",
    "PySide6.QtQuick3D",
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtSql",
    "PySide6.QtNetwork",
    "PySide6.QtNetworkAuth",
    "PySide6.QtSvg",
    "PySide6.QtSvgWidgets",
    "PySide6.QtOpenGL",
    "PySide6.QtOpenGLWidgets",
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtTest",
    "PySide6.QtDBus",
    "PySide6.QtPrintSupport",
    "PySide6.QtConcurrent",
    "PySide6.QtUiTools",
    "PySide6.QtXml",
    "PySide6.QtPdf",
    "PySide6.QtPdfWidgets",
    "PySide6.QtCharts",
    "PySide6.QtDataVisualization",
    "PySide6.QtGraphs",
    "PySide6.QtHttpServer",
    "PySide6.QtPositioning",
    "PySide6.QtSensors",
    "PySide6.QtSerialPort",
    "PySide6.QtSpatialAudio",
    "PySide6.QtStateMachine",
    "PySide6.QtTextToSpeech",
    "PySide6.Qt3DCore",
    "PySide6.Qt3DRender",
    "PySide6.Qt3DInput",
    "PySide6.Qt3DExtras",
    "PySide6.Qt3DAnimation",
    "PySide6.QtLabsPlatform",
    "PySide6.QtLabsStyleKit",
    "PySide6.QtLottie",
]

STRIP_BINARY_TOKENS = (
    "opencv_videoio_ffmpeg",
    "opencv_",
    "onnxruntime",
    "_imagingft",
    "_imagingtk",
    "_multiarray_tests",
    "_umath_tests",
    "qt6webengine",
    "qt6webchannel",
    "qt6websockets",
    "qt6qml",
    "qt6quick",
    "qt6multimedia",
    "qt6sql",
    "qt6network",
    "qt6svg",
    "qt6opengl",
    "qt6designer",
    "qt6help",
    "qt6test",
    "qt6dbus",
    "qt6printsupport",
    "qt6concurrent",
    "qt6uitools",
    "qt6xml",
    "qt6pdf",
    "qt6labs",
    "qt6lottie",
    "qt6shadertools",
    "qt6spatialaudio",
    "qt6virtualkeyboard",
    "qt6charts",
    "qt63d",
    "pyside6qml",
    "opengl32sw.dll",
    "d3dcompiler_",
    "qsvg.dll",
    "qsvgicon.dll",
    "qpdf.dll",
    "qtiff.dll",
    "qwebp.dll",
    "qicns.dll",
    "qtga.dll",
    "qwbmp.dll",
    "qgif.dll",
    "qdirect2d.dll",
    "qminimal.dll",
    "_avif.",
)

STRIP_PATH_SEGMENTS = (
    "/cv2/",
    "/pdf2docx/",
    "/fonttools/",
    "/lxml/isoschematron/",
    "/lxml/html/",
    "/numpy/random/",
    "/numpy/fft/",
    "/numpy/f2py/",
    "/numpy/testing/",
    "/docx/templates/default-docx-template/",
    "/pyside6/qml/",
    "/pyside6/translations/",
    "/pyside6/plugins/sqldrivers/",
    "/pyside6/plugins/multimedia/",
    "/pyside6/plugins/networkinformation/",
    "/pyside6/plugins/tls/",
    "/pyside6/plugins/iconengines/",
    "/pyside6/plugins/position/",
    "/pyside6/plugins/sensors/",
    "/pyside6/plugins/webview/",
    "/pyside6/plugins/texttospeech/",
    "/pyside6/plugins/printsupport/",
    "/pyside6/plugins/designer/",
    "/pyside6/plugins/generic/",
    "/pyside6/plugins/platforminputcontexts/",
    "/pyside6/plugins/sceneparsers/",
    "/pyside6/plugins/geometryloaders/",
    "/pyside6/plugins/renderers/",
)


def _should_strip(dest_name: str, src_path: str) -> bool:
    norm_dest = "/" + dest_name.replace("\\", "/").lower().lstrip("/")
    base = Path(dest_name).name.lower()
    src_base = Path(src_path).name.lower() if src_path else ""

    if base.startswith("cv2.") or src_base.startswith("cv2."):
        return True
    if ("/lxml/" in norm_dest) and base.startswith("objectify."):
        return True

    for tok in STRIP_BINARY_TOKENS:
        if tok in base or tok in src_base:
            return True

    # Keep Chinese & English Qt base translations only; strip rest
    if "/pyside6/translations/" in norm_dest:
        if base in ("qtbase_zh_cn.qm", "qt_zh_cn.qm", "qtbase_en.qm"):
            return False
        return True

    # Keep essential Windows Qt platform & style plugins
    if "/pyside6/plugins/platforms/" in norm_dest:
        return base not in ("qwindows.dll", "qoffscreen.dll")
    if "/pyside6/plugins/styles/" in norm_dest:
        return base not in ("qmodernwindowsstyle.dll", "qwindowsvistastyle.dll")
    if "/pyside6/plugins/imageformats/" in norm_dest:
        return base not in ("qico.dll", "qjpeg.dll")

    for seg in STRIP_PATH_SEGMENTS:
        if seg in norm_dest:
            return True

    return False


a = Analysis(
    [str(ENTRY_SCRIPT)],
    pathex=[str(SRC_DIR)],
    binaries=collected_binaries,
    datas=collected_datas,
    hiddenimports=sorted(set(hidden_imports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDED_MODULES,
    noarchive=False,
    optimize=0,
)

# Post-filter collected binaries, datas, and pure Python modules to guarantee lean bundle
a.binaries = [item for item in a.binaries if not _should_strip(item[0], item[1])]
a.datas = [item for item in a.datas if not _should_strip(item[0], item[1])]
a.pure = [
    item
    for item in a.pure
    if not item[0].startswith(("cv2", "pdf2docx", "fontTools"))
]

# Hard build-time assertions inside spec
_bin_names = [Path(item[0]).name.lower() for item in a.binaries]
_pure_names = [item[0] for item in a.pure]

assert any(name == "pdfium.dll" for name in _bin_names), (
    "Build error: pypdfium2_raw/pdfium.dll missing from PyInstaller binaries!"
)
assert any(
    "winrt" in item[0].lower() and Path(item[0]).suffix.lower() in (".pyd", ".dll")
    for item in a.binaries
), "Build error: WinRT binary extensions missing from PyInstaller binaries!"
assert "qwindows.dll" in _bin_names and "qoffscreen.dll" in _bin_names, (
    "Build error: Required Qt platform plugins (qwindows.dll / qoffscreen.dll) missing!"
)
assert not any("opencv_videoio_ffmpeg" in name or name.startswith("cv2.") for name in _bin_names), (
    "Build error: cv2 / opencv_videoio_ffmpeg binary was NOT stripped!"
)
assert not any(
    mod == "cv2" or mod.startswith(("cv2.", "pdf2docx", "fontTools"))
    for mod in _pure_names
), "Build error: Forbidden pure modules (cv2/pdf2docx/fontTools) leaked into PYZ!"

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    exclude_binaries=False,
    name="EdiTool",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=True,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_PATH),
    version=str(VERSION_INFO_PATH),
)
