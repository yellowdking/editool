# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller cross-platform specification for EdiTool v4.0 (Windows --onedir & macOS .app).

Guarantees:
- Windows: One-directory distribution ``dist/EdiTool/EdiTool.exe`` + ``_internal/``
  (``exclude_binaries=True``, ``console=False``, ``disable_windowed_traceback=True``,
  ``upx=False``) with embedded 7-size ``.ico``, Windows PE ``VSVersionInfo``, and
  bundled offline neural OCR ONNX models.
- macOS: Signed ``dist/EdiTool.app`` bundle (``arm64``, ``LSMinimumSystemVersion=14.0``,
  ``.icns``, ``CFBundleDocumentTypes`` for ``.pdf``) with bundled offline neural OCR ONNX models.
- Explicitly collects ``pypdfium2_raw``, bundled PP-OCRv6 + PP-LCNet ``.onnx`` weights,
  ``cv2``, ``shapely``, ``openvino`` (Windows) / ``onnxruntime`` (macOS), platform OCR bindings
  (Windows ``winrt`` / macOS ``Vision``), ``python-docx`` template, and Chinese/Unicode CMaps.
"""

from __future__ import annotations

from pathlib import Path
import runpy
import sys as _sys
import tomllib
from PyInstaller.config import CONF
from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)

CONF["upx_available"] = False

IS_WIN = _sys.platform == "win32"
IS_MACOS = _sys.platform == "darwin"

REPO_ROOT = Path(SPECPATH).resolve().parent
APP_VERSION = str(
    tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
).strip()
SRC_DIR = REPO_ROOT / "src"
ENTRY_SCRIPT = SRC_DIR / "inkflow_pdf" / "main.py"
RTHOOK_CRYPTO = REPO_ROOT / "packaging" / "rthook_stub_crypto.py"
ICON_PATH = REPO_ROOT / "packaging" / "assets" / ("app.icns" if IS_MACOS else "app.ico")
VERSION_INFO_PATH = REPO_ROOT / "build" / "version_info.txt"
MANIFEST_PATH = REPO_ROOT / "build" / "app.manifest"
OCR_MODELS_DIR = SRC_DIR / "inkflow_pdf" / "engine" / "ocr" / "models"
REQUIRED_ONNX_MODELS = (
    "cls.onnx",
    "det_fast.onnx",
    "rec_fast.onnx",
    "det_accurate.onnx",
    "rec_accurate.onnx",
)

# Ensure icon, PE version resource, and bundled offline ONNX models exist
if not ICON_PATH.is_file():
    runpy.run_path(str(REPO_ROOT / "packaging" / "icon_gen.py"), run_name="__main__")
if IS_WIN:
    runpy.run_path(str(REPO_ROOT / "packaging" / "version_info.py"), run_name="__main__")
if not all((OCR_MODELS_DIR / fn).is_file() for fn in REQUIRED_ONNX_MODELS):
    runpy.run_path(str(REPO_ROOT / "packaging" / "fetch_ocr_models.py"), run_name="__main__")

# ---------------------------------------------------------------------------
# Explicit Binary & Data Collection
# ---------------------------------------------------------------------------

collected_binaries: list[tuple[str, str]] = []
collected_datas: list[tuple[str, str]] = []
hidden_imports: list[str] = []

# 1. All inkflow_pdf submodules + 5 bundled offline ONNX neural weights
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
    "inkflow_pdf.engine.ocr.neural_ocr",
]
for _onnx_name in REQUIRED_ONNX_MODELS:
    _onnx_file = OCR_MODELS_DIR / _onnx_name
    if not _onnx_file.is_file():
        raise RuntimeError(f"Required offline OCR model missing: {_onnx_file}")
    collected_datas.append((str(_onnx_file), "inkflow_pdf/engine/ocr/models"))

# 2. pypdfium2_raw (pdfium.dll on Windows / libpdfium.dylib on macOS + version.json)
collected_binaries += collect_dynamic_libs("pypdfium2_raw")
collected_datas += collect_data_files("pypdfium2_raw")
_PDFIUM_LIB_NAME = "libpdfium.dylib" if IS_MACOS else "pdfium.dll"
try:
    import pypdfium2_raw

    raw_dir = Path(pypdfium2_raw.__file__).resolve().parent
    pdfium_lib = raw_dir / _PDFIUM_LIB_NAME
    if pdfium_lib.is_file():
        collected_binaries.append((str(pdfium_lib), "pypdfium2_raw"))
except Exception as exc:
    raise RuntimeError(f"Failed to locate pypdfium2_raw/{_PDFIUM_LIB_NAME}: {exc}") from exc

# 3. Neural OCR native dependencies: cv2, shapely, and onnxruntime (or openvino on Python 3.15+)
hidden_imports += ["cv2"]
collected_binaries += collect_dynamic_libs("cv2")

collected_binaries += collect_dynamic_libs("shapely")
hidden_imports += [
    m
    for m in collect_submodules("shapely")
    if ".tests" not in m and not m.endswith(".conftest")
]

_HAS_ORT = False
_HAS_OV = False


def _collect_openvino_cpu() -> bool:
    try:
        import openvino as _ov_pkg

        _ov_root = Path(_ov_pkg.__file__).resolve().parent
        _ov_keep_dlls = {
            "openvino.dll",
            "openvino_c.dll",
            "openvino_intel_cpu_plugin.dll",
            "openvino_onnx_frontend.dll",
        }
        for _ov_lib in sorted((_ov_root / "libs").glob("*")):
            if not _ov_lib.is_file():
                continue
            _lname = _ov_lib.name.lower()
            if _lname.endswith(".dll") and (_lname in _ov_keep_dlls or _lname.startswith("tbb")):
                collected_binaries.append((str(_ov_lib), "openvino/libs"))
            elif _lname.endswith(".xml"):
                collected_datas.append((str(_ov_lib), "openvino/libs"))
        hidden_imports.extend(
            m
            for m in collect_submodules("openvino")
            if not m.startswith(
                (
                    "openvino.tools",
                    "openvino.frontend.pytorch",
                    "openvino.frontend.tensorflow",
                    "openvino.frontend.paddle",
                    "openvino.frontend.jax",
                )
            )
        )
        return True
    except ImportError:
        return False


def _collect_onnxruntime() -> bool:
    try:
        import onnxruntime as _ort_pkg  # noqa: F401

        collected_binaries.extend(collect_dynamic_libs("onnxruntime"))
        collected_datas.extend(collect_data_files("onnxruntime"))
        hidden_imports.extend(
            m
            for m in collect_submodules("onnxruntime")
            if not m.startswith(("onnxruntime.tools", "onnxruntime.transformers", "onnxruntime.quantization"))
        )
        return True
    except ImportError:
        return False


if IS_WIN:
    _HAS_OV = _collect_openvino_cpu()
    if not _HAS_OV:
        _HAS_ORT = _collect_onnxruntime()
else:
    _HAS_ORT = _collect_onnxruntime()
    if not _HAS_ORT:
        _HAS_OV = _collect_openvino_cpu()

if not _HAS_OV and not _HAS_ORT:
    raise RuntimeError("Neither openvino nor onnxruntime is installed for neural OCR!")

# 4. Platform-specific system OCR runtime (secondary local option)
if IS_WIN:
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

if IS_MACOS:
    hidden_imports += ["objc", "Foundation", "Vision", "Quartz", "CoreML", "Cocoa"]

# 5. python-docx templates & pdfminer CJK CMaps
collected_datas += collect_data_files("docx")
collected_datas += collect_data_files("pdfminer")

# 6. Optional Python 3.15+ abi3t compatibility shim (Windows abi3t-compat/python3t.dll).
if IS_WIN:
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

KEEP_PIL_IMAGE_PLUGINS = {
    "PngImagePlugin",
    "JpegImagePlugin",
    "BmpImagePlugin",
    "GifImagePlugin",
    "TiffImagePlugin",
    "IcoImagePlugin",
    "PpmImagePlugin",
    "WebPImagePlugin",
    "MpoImagePlugin",
}

_COLD_PIL_PLUGIN_MODULES: list[str] = [
    "PIL.AvifImagePlugin",
    "PIL.BlpImagePlugin",
    "PIL.BufrStubImagePlugin",
    "PIL.CurImagePlugin",
    "PIL.DcxImagePlugin",
    "PIL.DdsImagePlugin",
    "PIL.EpsImagePlugin",
    "PIL.FitsImagePlugin",
    "PIL.FliImagePlugin",
    "PIL.FpxImagePlugin",
    "PIL.FtexImagePlugin",
    "PIL.GbrImagePlugin",
    "PIL.GribStubImagePlugin",
    "PIL.Hdf5StubImagePlugin",
    "PIL.IcnsImagePlugin",
    "PIL.ImImagePlugin",
    "PIL.ImtImagePlugin",
    "PIL.IptcImagePlugin",
    "PIL.Jpeg2KImagePlugin",
    "PIL.McIdasImagePlugin",
    "PIL.MicImagePlugin",
    "PIL.MpegImagePlugin",
    "PIL.MspImagePlugin",
    "PIL.PalmImagePlugin",
    "PIL.PcdImagePlugin",
    "PIL.PcxImagePlugin",
    "PIL.PdfImagePlugin",
    "PIL.PixarImagePlugin",
    "PIL.PsdImagePlugin",
    "PIL.QoiImagePlugin",
    "PIL.SgiImagePlugin",
    "PIL.SpiderImagePlugin",
    "PIL.SunImagePlugin",
    "PIL.TgaImagePlugin",
    "PIL.WmfImagePlugin",
    "PIL.XVThumbImagePlugin",
    "PIL.XbmImagePlugin",
    "PIL.XpmImagePlugin",
]
try:
    import PIL as _pil_pkg

    for _plug_file in sorted(Path(_pil_pkg.__file__).resolve().parent.glob("*ImagePlugin.py")):
        if _plug_file.stem not in KEEP_PIL_IMAGE_PLUGINS:
            _mod_name = f"PIL.{_plug_file.stem}"
            if _mod_name not in _COLD_PIL_PLUGIN_MODULES:
                _COLD_PIL_PLUGIN_MODULES.append(_mod_name)
except Exception:
    pass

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
    *[f"PIL.{name}" for name in sorted(KEEP_PIL_IMAGE_PLUGINS)],
    "numpy",
]

# ---------------------------------------------------------------------------
# Strict Exclusions (Dead Dependencies, Unused Subpackages & Qt Bloat)
# ---------------------------------------------------------------------------

EXCLUDED_MODULES = [
    "pdf2docx",
    "fontTools",
    "cryptography",
    "cffi",
    "_cffi_backend",
    "pycparser",
    "lxml.objectify",
    "lxml.html",
    "lxml.sax",
    "lxml.builder",
    "lxml.isoschematron",
    "lxml.cssselect",
    "lxml.doctestcompare",
    "numpy.f2py",
    "numpy.testing",
    "PIL._imagingft",
    "PIL._imagingtk",
    "PIL.ImageTk",
    "PIL._imagingcms",
    "PIL.ImageCms",
    *_COLD_PIL_PLUGIN_MODULES,
    "unittest",
    "xmlrpc",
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
    "rapidocr",
    "rapidocr_onnxruntime",
    "pikepdf",
    "pypdf",
    "psutil",
    "matplotlib",
    "scipy",
    "pandas",
    "IPython",
    "jupyter",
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
    "PySide6.QtDesigner",
    "PySide6.QtHelp",
    "PySide6.QtTest",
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
if _HAS_OV and not _HAS_ORT:
    EXCLUDED_MODULES.append("onnxruntime")
elif _HAS_ORT and not _HAS_OV:
    EXCLUDED_MODULES.append("openvino")
if not IS_MACOS:
    EXCLUDED_MODULES.extend(
        [
            "PySide6.QtOpenGL",
            "PySide6.QtOpenGLWidgets",
            "PySide6.QtDBus",
        ]
    )

STRIP_BINARY_TOKENS = (
    "opencv_videoio_ffmpeg",
    "openvino_intel_npu",
    "openvino_intel_gpu",
    "openvino_auto",
    "openvino_hetero",
    "openvino_ir_frontend",
    "openvino_pytorch_frontend",
    "openvino_tensorflow",
    "openvino_paddle_frontend",
    "openvino_jax_frontend",
    "openvino_gguf_frontend",
    "py_jax_frontend",
    "py_paddle_frontend",
    "py_pytorch_frontend",
    "py_tensorflow_frontend",
    "_rust.",
    "_cffi_backend",
    "_imagingft",
    "_imagingtk",
    "_imagingcms",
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
    "qt6designer",
    "qt6help",
    "qt6test",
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
    "qsvg",
    "qsvgicon",
    "qpdf",
    "qtiff",
    "qwebp",
    "qtga",
    "qwbmp",
    "qgif",
    "qjpeg",
    "qdirect2d",
    "qminimal",
    "_avif.",
)
if not IS_MACOS:
    STRIP_BINARY_TOKENS = STRIP_BINARY_TOKENS + ("qicns", "qt6opengl", "qt6dbus")

STRIP_PATH_SEGMENTS = (
    "/pdf2docx/",
    "/fonttools/",
    "/cryptography/",
    "/cffi/",
    ".dist-info/",
    "/lxml/isoschematron/",
    "/lxml/html/",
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
    qt_norm = norm_dest.replace("/pyside6/qt/", "/pyside6/")
    base = Path(dest_name).name.lower()
    src_base = Path(src_path).name.lower() if src_path else ""

    if ("/lxml/" in norm_dest) and base.startswith("objectify."):
        return True

    if "/openvino/" in norm_dest and (base.endswith(".lib") or base == "cache.json"):
        return True

    if norm_dest.startswith("/shiboken6/") and base.startswith(("vcruntime140", "msvcp140")):
        return True
    if norm_dest.startswith("/pyside6/") and base.startswith("vcruntime140"):
        return True

    if "/pdfminer/cmap/" in norm_dest:
        if base.endswith(".py"):
            return False
        if any(tok in base for tok in ("gb", "cns", "b5", "hk", "eten", "identity", "roman")):
            return False
        if ("utf" in base or "ucs" in base) and not any(
            jk in base for jk in ("jis", "japan", "uniks", "ksc", "korea")
        ):
            return False
        return True

    for tok in STRIP_BINARY_TOKENS:
        if IS_MACOS and tok == "qicns":
            continue
        if tok in base or tok in src_base:
            return True

    if "/pyside6/translations/" in qt_norm:
        if base in ("qtbase_zh_cn.qm", "qt_zh_cn.qm", "qtbase_en.qm"):
            return False
        return True

    if "/pyside6/plugins/platforms/" in qt_norm:
        if IS_MACOS:
            return base not in ("libqcocoa.dylib", "libqoffscreen.dylib")
        return base not in ("qwindows.dll", "qoffscreen.dll")
    if "/pyside6/plugins/styles/" in qt_norm:
        if IS_MACOS:
            return base not in ("libqmacstyle.dylib",)
        return base not in ("qmodernwindowsstyle.dll", "qwindowsvistastyle.dll")
    if "/pyside6/plugins/imageformats/" in qt_norm:
        if IS_MACOS:
            return base not in ("libqicns.dylib", "libqico.dylib")
        return base != "qico.dll"

    for seg in STRIP_PATH_SEGMENTS:
        if seg in qt_norm:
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
    runtime_hooks=[str(RTHOOK_CRYPTO)],
    excludes=EXCLUDED_MODULES,
    noarchive=False,
    optimize=0,
)

a.binaries = [item for item in a.binaries if not _should_strip(item[0], item[1])]
a.datas = [item for item in a.datas if not _should_strip(item[0], item[1])]
_COLD_PIL_SET = set(_COLD_PIL_PLUGIN_MODULES) | {"PIL.ImageCms"}
a.pure = [
    item
    for item in a.pure
    if not item[0].startswith(
        (
            "pdf2docx",
            "fontTools",
            "cryptography",
            "cffi",
            "pycparser",
            "unittest",
            "xmlrpc",
        )
    )
    and item[0] not in _COLD_PIL_SET
]

# Hard build-time assertions inside spec
_bin_names = [Path(item[0]).name.lower() for item in a.binaries]
_data_names = [Path(item[0]).name.lower() for item in a.datas]
_pure_names = [item[0] for item in a.pure]

assert any(name == _PDFIUM_LIB_NAME.lower() for name in _bin_names), (
    f"Build error: pypdfium2_raw/{_PDFIUM_LIB_NAME} missing from PyInstaller binaries!"
)
for _req_onnx in REQUIRED_ONNX_MODELS:
    assert _req_onnx.lower() in _data_names, (
        f"Build error: Required offline OCR ONNX model {_req_onnx} missing from PyInstaller datas!"
    )
if IS_WIN:
    assert any(
        "winrt" in item[0].lower() and Path(item[0]).suffix.lower() in (".pyd", ".dll")
        for item in a.binaries
    ), "Build error: WinRT binary extensions missing from PyInstaller binaries!"
    assert "qwindows.dll" in _bin_names and "qoffscreen.dll" in _bin_names, (
        "Build error: Required Qt platform plugins (qwindows.dll / qoffscreen.dll) missing!"
    )
    if _HAS_OV:
        for _ov_req in ("openvino.dll", "openvino_intel_cpu_plugin.dll", "openvino_onnx_frontend.dll"):
            assert _ov_req in _bin_names, f"Build error: Required OpenVINO DLL {_ov_req} missing!"
        assert not any(
            "openvino_intel_gpu" in n or "openvino_intel_npu" in n for n in _bin_names
        ), "Build error: OpenVINO GPU/NPU plugin leaked into Windows bundle!"
elif IS_MACOS:
    assert "libqcocoa.dylib" in _bin_names and "libqoffscreen.dylib" in _bin_names, (
        "Build error: Required Qt platform plugins (libqcocoa.dylib / libqoffscreen.dylib) missing!"
    )
    assert "libqicns.dylib" in _bin_names, (
        "Build error: Required Qt imageformat plugin (libqicns.dylib) missing!"
    )
assert not any("opencv_videoio_ffmpeg" in name for name in _bin_names), (
    "Build error: opencv_videoio_ffmpeg binary was NOT stripped!"
)
assert not any(
    "_rust." in name or name.startswith("_cffi_backend") or name in ("qjpeg.dll", "libqjpeg.dylib")
    for name in _bin_names
), "Build error: cryptography/_cffi_backend/qjpeg binary was NOT stripped!"
assert not any(
    mod in ("cryptography", "cffi")
    or mod.startswith(("pdf2docx", "fontTools", "cryptography.", "cffi."))
    for mod in _pure_names
), "Build error: Forbidden pure modules (pdf2docx/fontTools/cryptography/cffi) leaked into PYZ!"

pyz = PYZ(a.pure)

if IS_MACOS:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="EdiTool",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=True,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=str(ICON_PATH),
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="EdiTool",
    )
    app = BUNDLE(
        coll,
        name="EdiTool.app",
        icon=str(ICON_PATH),
        bundle_identifier="io.github.yellowdking.editool",
        version=APP_VERSION,
        info_plist={
            "CFBundleName": "EdiTool",
            "CFBundleDisplayName": "EdiTool",
            "CFBundleIdentifier": "io.github.yellowdking.editool",
            "CFBundleVersion": APP_VERSION,
            "CFBundleShortVersionString": APP_VERSION,
            "LSMinimumSystemVersion": "14.0",
            "NSHighResolutionCapable": True,
            "LSApplicationCategoryType": "public.app-category.productivity",
            "CFBundleDocumentTypes": [
                {
                    "CFBundleTypeName": "PDF Document",
                    "CFBundleTypeRole": "Alternate",
                    "LSHandlerRank": "Alternate",
                    "LSItemContentTypes": ["com.adobe.pdf"],
                    "CFBundleTypeExtensions": ["pdf"],
                }
            ],
        },
    )
else:
    exe = EXE(
        pyz,
        a.scripts,
        [],
        exclude_binaries=True,
        name="EdiTool",
        debug=False,
        bootloader_ignore_signals=False,
        strip=False,
        upx=False,
        console=False,
        disable_windowed_traceback=True,
        argv_emulation=False,
        target_arch=None,
        codesign_identity=None,
        entitlements_file=None,
        icon=str(ICON_PATH),
        version=str(VERSION_INFO_PATH),
        manifest=str(MANIFEST_PATH),
        uac_admin=False,
        uac_uiaccess=False,
    )
    coll = COLLECT(
        exe,
        a.binaries,
        a.datas,
        strip=False,
        upx=False,
        upx_exclude=[],
        name="EdiTool",
    )
