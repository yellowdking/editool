"""E2E verification for the Windows portable PyInstaller release archive of EdiTool.

Gates enforced:
- ``dist/EdiTool-win64-portable.zip`` exists, valid ZIP, size <= 120 MB (120 MiB).
- Contains ``EdiTool.exe``, ``pdfium.dll``, and WinRT OCR binaries; strictly
  excludes ``opencv_videoio_ffmpeg*.dll`` and banned Qt/ONNX bloat.
- Extracted into a clean isolated temp folder with scrubbed environment (zero ``.venv``
  pollution) and run from outside the repo:
  1) ``EdiTool.exe --smoke-test`` exits 0 with zero crash/zombies and writes no
     user data into the portable install folder.
  2) ``EdiTool.exe convert <T01_cn_report.pdf> -o <tmp_out>`` exits 0 and produces
     a valid ``.docx`` verified via ``python-docx`` to contain the original Chinese text.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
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
PORTABLE_ZIP = DIST_DIR / "EdiTool-win64-portable.zip"
SHA256_FILE = DIST_DIR / "SHA256SUMS.txt"

MAX_PORTABLE_ZIP_BYTES = 120 * 1024 * 1024  # 120 MiB (matches PowerShell 120MB)
CJK_RE = re.compile(r"[\u4e00-\u9fff]")

FORBIDDEN_ARCHIVE_PATTERNS: tuple[str, ...] = (
    "opencv_videoio_ffmpeg*.dll",
    "qt6webengine*.dll",
    "qt6qml*.dll",
    "qt6quick*.dll",
    "qt6multimedia*.dll",
    "qt6sql*.dll",
    "qt6svg*.dll",
    "onnxruntime*.dll",
)


# ---------------------------------------------------------------------------
# Environment & Fixture Helpers
# ---------------------------------------------------------------------------


def _scrubbed_portable_env(app_data_dir: Path, *, headless: bool = False) -> dict[str, str]:
    """Create a clean Windows environment with zero .venv / PYTHONPATH contamination."""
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

    # Strip repo and .venv directories from PATH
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
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    if headless:
        env["QT_QPA_PLATFORM"] = "offscreen"
    else:
        env.pop("QT_QPA_PLATFORM", None)
    return env


def _find_extracted_exe(extract_root: Path) -> Path:
    matches = [
        p
        for p in extract_root.rglob("*.exe")
        if p.name.lower() == "editool.exe"
    ]
    assert matches, f"EdiTool.exe not found after extracting {PORTABLE_ZIP}"
    return matches[0]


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

    # Attempt generating via tests/benchmark/generate_suite.py if available
    gen_script = PROJECT_ROOT / "tests" / "benchmark" / "generate_suite.py"
    if gen_script.is_file():
        gen_out = work_dir / "generated_t01_suite"
        gen_out.mkdir(parents=True, exist_ok=True)
        py_exe = PROJECT_ROOT / ".venv" / "Scripts" / "python.exe"
        py_cmd = str(py_exe) if py_exe.is_file() else sys.executable
        proc = subprocess.run(
            [py_cmd, str(gen_script), str(gen_out)],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=90.0,
        )
        if proc.returncode == 0:
            for hit in sorted(gen_out.rglob("T01_cn_report.pdf")):
                return hit, _load_t01_anchors(hit.parent / "manifest.json")

    # Fallback: build a clean Chinese PDF with PyMuPDF + Windows Chinese system font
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
    font_candidates = [
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simsun.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
    ]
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

    # Also capture DrawingML text boxes (w:txbxContent) while skipping mc:Fallback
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
def unpacked_portable_app(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Extract portable zip once into a fresh isolated temporary directory."""
    if not PORTABLE_ZIP.is_file():
        pytest.fail(
            f"Portable release archive not found: {PORTABLE_ZIP}. "
            "Run packaging/build.ps1 first."
        )
    extract_root = tmp_path_factory.mktemp("inkflow_portable_isolated")
    with zipfile.ZipFile(PORTABLE_ZIP, "r") as zf:
        zf.extractall(extract_root)
    exe_path = _find_extracted_exe(extract_root)
    return extract_root, exe_path


# ---------------------------------------------------------------------------
# E2E Packaging Verification Tests
# ---------------------------------------------------------------------------


def test_portable_zip_exists_valid_and_within_120mb_limit() -> None:
    """Verify dist/EdiTool-win64-portable.zip exists, passes CRC check, and is <= 120 MB."""
    assert PORTABLE_ZIP.is_file(), f"Missing portable archive: {PORTABLE_ZIP}"

    size_bytes = PORTABLE_ZIP.stat().st_size
    size_mib = size_bytes / (1024.0 * 1024.0)
    assert size_bytes > 10 * 1024 * 1024, (
        f"Portable zip looks suspiciously tiny ({size_mib:.2f} MiB): {PORTABLE_ZIP}"
    )
    assert size_bytes <= MAX_PORTABLE_ZIP_BYTES, (
        f"Portable zip exceeded 120 MiB hard gate: {size_mib:.2f} MiB "
        f"({size_bytes:,} bytes > {MAX_PORTABLE_ZIP_BYTES:,} bytes)"
    )

    with zipfile.ZipFile(PORTABLE_ZIP, "r") as zf:
        bad_member = zf.testzip()
        assert bad_member is None, f"Corrupted member inside portable zip: {bad_member}"

    if SHA256_FILE.is_file():
        expected_lines = SHA256_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
        actual_hash = hashlib.sha256(PORTABLE_ZIP.read_bytes()).hexdigest().lower()
        matched = any(
            actual_hash in line.lower() and PORTABLE_ZIP.name.lower() in line.lower()
            for line in expected_lines
        )
        assert matched, (
            f"SHA256SUMS.txt does not match actual zip SHA-256 ({actual_hash}):\n"
            + "\n".join(expected_lines)
        )


def test_portable_zip_contents_include_required_and_exclude_bloat() -> None:
    """Verify required executables/DLLs are bundled and banned bloat DLLs are stripped."""
    assert PORTABLE_ZIP.is_file(), f"Missing portable archive: {PORTABLE_ZIP}"

    with zipfile.ZipFile(PORTABLE_ZIP, "r") as zf:
        members = [info.filename for info in zf.infolist() if not info.is_dir()]

    basenames_lower = [Path(m).name.lower() for m in members]

    assert "editool.exe" in basenames_lower, (
        "EdiTool.exe is missing from portable zip!"
    )
    assert "pdfium.dll" in basenames_lower, (
        "pdfium.dll (pypdfium2_raw) is missing from portable zip!"
    )

    # Check WinRT OCR binary extensions are bundled
    winrt_bins = [
        m for m in members if "winrt" in m.lower() and Path(m).suffix.lower() in (".pyd", ".dll")
    ]
    assert winrt_bins, (
        "No WinRT binary extensions (.pyd/.dll) found in portable zip — offline OCR would fail!"
    )

    # Strictly forbid opencv_videoio_ffmpeg*.dll and excluded Qt/ONNX bloat
    violations: list[str] = []
    for member in members:
        base = Path(member).name.lower()
        for pat in FORBIDDEN_ARCHIVE_PATTERNS:
            if fnmatch.fnmatch(base, pat):
                violations.append(member)
                break

    assert not violations, (
        f"Forbidden bloated binaries found in portable zip: {violations}"
    )


def test_unpacked_portable_smoke_test_clean_env(
    unpacked_portable_app: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    """Run extracted EdiTool.exe --smoke-test in a clean isolated environment."""
    _extract_root, exe_path = unpacked_portable_app
    exe_dir = exe_path.parent

    app_data = tmp_path / "portable_smoke_appdata"
    app_data.mkdir(parents=True, exist_ok=True)
    env = _scrubbed_portable_env(app_data, headless=True)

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
        stdout, stderr = proc.communicate(timeout=25.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        stdout, stderr = proc.communicate(timeout=5.0)
        pytest.fail(
            f"Portable EdiTool.exe --smoke-test timed out.\n"
            f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )
    elapsed = time.perf_counter() - t0

    assert proc.returncode == 0, (
        f"Portable EdiTool.exe --smoke-test failed (code={proc.returncode}, {elapsed:.2f}s)\n"
        f"STDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    assert "Traceback (most recent call last)" not in stderr, (
        f"Uncaught traceback in portable --smoke-test:\n{stderr}"
    )
    crash_log = app_data / "crash.log"
    assert not (crash_log.exists() and crash_log.read_text(encoding="utf-8", errors="replace").strip()), (
        f"Portable --smoke-test wrote crash.log: {crash_log}"
    )

    survivors = wait_for_no_children(pid)
    assert not survivors, f"Zombie children survived portable --smoke-test: {survivors}"

    # Verify read-only portable cleanliness: no runtime user files created inside exe_dir
    for forbidden_runtime_file in ("config.json", "history.db", "crash.log", "worker.log"):
        assert not (exe_dir / forbidden_runtime_file).exists(), (
            f"Portable app polluted its own install directory with {forbidden_runtime_file}"
        )


@pytest.mark.parametrize("mode", ["flowing", "exact"])
def test_unpacked_portable_cli_convert_t01_chinese_docx(
    unpacked_portable_app: tuple[Path, Path],
    tmp_path: Path,
    mode: str,
) -> None:
    """Run extracted EdiTool.exe convert --mode <flowing|exact> <T01_cn_report.pdf> and validate .docx."""
    _extract_root, exe_path = unpacked_portable_app

    t01_pdf, anchors = _resolve_t01_pdf(tmp_path)
    assert t01_pdf.is_file(), f"T01 test PDF not found: {t01_pdf}"

    out_dir = tmp_path / f"portable_out_{mode}"
    out_dir.mkdir(parents=True, exist_ok=True)
    report_json = tmp_path / f"portable_report_{mode}.json"
    app_data = tmp_path / f"portable_cli_appdata_{mode}"
    app_data.mkdir(parents=True, exist_ok=True)

    env = _scrubbed_portable_env(app_data, headless=False)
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
            f"Portable EdiTool.exe convert ({mode}) timed out.\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
        )

    assert proc.returncode == 0, (
        f"Portable EdiTool.exe convert ({mode}) failed (code={proc.returncode})\n"
        f"CMD: {cmd}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}"
    )
    assert "Traceback (most recent call last)" not in stderr, (
        f"Uncaught traceback in portable convert ({mode}):\n{stderr}"
    )

    survivors = wait_for_no_children(pid)
    assert not survivors, f"Zombie children survived portable convert ({mode}): {survivors}"

    leftover_tmps = list(out_dir.glob("~inkflow_*.tmp"))
    assert not leftover_tmps, f"Leftover temp files found after portable convert ({mode}): {leftover_tmps}"

    # Verify JSON report
    assert report_json.is_file(), f"Expected JSON report not created: {report_json}"
    report_data = json.loads(report_json.read_text(encoding="utf-8"))
    assert report_data.get("app") == "EdiTool", f"Unexpected app brand in JSON report: {report_data}"
    summary = report_data.get("summary", {})
    assert summary.get("succeeded", 0) >= 1 and summary.get("failed", 1) == 0, (
        f"Unexpected JSON report summary ({mode}): {report_data}"
    )

    # Locate and validate generated .docx with Layer 1 OPC linter + python-docx
    docx_files = sorted(out_dir.glob("*.docx"))
    assert len(docx_files) == 1, f"Expected 1 output .docx in {out_dir}, found: {docx_files}"
    docx_path = docx_files[0]
    assert docx_path.stat().st_size > 1024, f"Generated .docx ({mode}) too small: {docx_path}"

    # Full Layer 1 zero-tolerance OPC & Word-Crash compliance check
    l1 = check_layer1_opc(docx_path)
    assert l1.passed, (
        f"Layer 1 OPC check failed for portable {mode} output ({docx_path.name}): {l1.errors}"
    )

    extracted_text = _extract_docx_text_no_fallback(docx_path)
    assert "\ufffd" not in extracted_text, f"Replacement char U+FFFD found in converted T01 .docx ({mode})"

    extracted_cjk = "".join(CJK_RE.findall(extracted_text))
    assert len(extracted_cjk) >= 10, (
        f"Generated .docx ({mode}) contains insufficient Chinese text ({len(extracted_cjk)} CJK chars).\n"
        f"Extracted sample: {extracted_text[:400]!r}"
    )

    # Cross-check against manifest anchors or source PDF Chinese text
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
            # Verify strong Chinese character recall against the source PDF
            src_unique = set(src_cjk)
            docx_unique = set(extracted_cjk)
            overlap = len(src_unique & docx_unique) / max(1, len(src_unique))
            assert overlap >= 0.80, (
                f"Low Chinese character overlap between T01 PDF and converted .docx ({mode}): "
                f"{overlap:.1%} ({len(src_unique & docx_unique)}/{len(src_unique)})"
            )
