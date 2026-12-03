"""End-to-end offline benchmark test suite (T01-T12) for InkFlow PDF.

Covers:
1. Self-validation of generated T01-T12 fixtures & manifest.json + Layer 1-2 linter
   positive/negative sanity checks (runs immediately in Wave 1).
2. Preflight classification accuracy across T04/T07/T08/T09/T10/T11.
3. Dual-mode (Flowing + Exact) full conversion & Layer 1-3 quantitative gate verification.
4. Layer 4 performance, 120-page RSS stability, 30% mid-conversion cancellation,
   6-bad + 4-good batch isolation, and CLI exit code verification.
"""

from __future__ import annotations

import io
import json
import os
import statistics
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import docx
import pymupdf as fitz
import pytest
from lxml import etree
from PIL import Image, ImageDraw, ImageFont

from tests.benchmark.generate_suite import generate_all, get_pil_font, load_manifest
from tests.benchmark.verify_docx import (
    MC_NS,
    W_NS,
    WP_NS,
    VerificationReport,
    cer_similarity,
    check_layer1_opc,
    check_layer2_text,
    evaluate_layer4_metrics,
    format_markdown_report,
    verify_docx,
)

# ---------------------------------------------------------------------------
# Engine & WinRT OCR language pack availability detection
# ---------------------------------------------------------------------------

_REQUIRED_CASE_IDS = {
    "T01", "T02", "T03", "T04", "T05", "T06", "T07", "T08", "T09",
    "T10a", "T10b", "T10c",
    "T11a", "T11b", "T11c", "T11d", "T11e", "T11f",
    "T12",
}

_LOCAL_OCR_PROBE_CACHE: tuple[bool, list[str]] | None = None


def _probe_local_ocr_languages() -> tuple[bool, list[str]]:
    """Probe installed local offline OCR recognizer languages once per process."""
    global _LOCAL_OCR_PROBE_CACHE
    if _LOCAL_OCR_PROBE_CACHE is None:
        try:
            from inkflow_pdf.engine.ocr import get_default_ocr_backend

            backend = get_default_ocr_backend()
            _LOCAL_OCR_PROBE_CACHE = (
                bool(backend.is_available()),
                list(backend.available_languages()),
            )
        except Exception:
            _LOCAL_OCR_PROBE_CACHE = (False, [])
    return _LOCAL_OCR_PROBE_CACHE


def _has_zh_hans_local_ocr() -> bool:
    avail, langs = _probe_local_ocr_languages()
    return avail and any(str(tag).lower().startswith("zh-hans") for tag in langs)


def _has_en_local_ocr() -> bool:
    avail, langs = _probe_local_ocr_languages()
    return avail and any(str(tag).lower().startswith("en") for tag in langs)


_probe_winrt_ocr_languages = _probe_local_ocr_languages
_has_zh_hans_winrt_ocr = _has_zh_hans_local_ocr
_has_en_winrt_ocr = _has_en_local_ocr


def _engine_pipeline_available() -> bool:
    try:
        from inkflow_pdf.engine import pipeline  # noqa: F401

        return hasattr(pipeline, "run_conversion") and hasattr(pipeline, "run_preflight")
    except Exception:
        return False


def _preflight_available() -> bool:
    try:
        from inkflow_pdf.engine import preflight  # noqa: F401

        return hasattr(preflight, "analyze_pdf")
    except Exception:
        return False


requires_preflight = pytest.mark.skipif(
    not _preflight_available(),
    reason="engine.preflight not landed yet (Wave 1/2 pending)",
)
requires_pipeline = pytest.mark.skipif(
    not _engine_pipeline_available(),
    reason="engine.pipeline not landed yet (Wave 2 pending)",
)


# ---------------------------------------------------------------------------
# Session fixture: T01-T12 benchmark corpus
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def benchmark_fixtures(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    """Return ``(fixtures_dir, manifest)`` for T01-T12.

    Uses ``tests/benchmark/fixtures`` if ``manifest.json`` is already present and
    all expected files exist; otherwise generates fresh deterministic fixtures.
    """
    env_dir = os.environ.get("INKFLOW_BENCH_FIXTURES")
    if env_dir:
        fdir = Path(env_dir)
    else:
        fdir = Path(__file__).resolve().parent / "fixtures"

    manifest_file = fdir / "manifest.json"
    if manifest_file.is_file():
        try:
            manifest = load_manifest(fdir)
            cases = manifest.get("cases", {})
            if _REQUIRED_CASE_IDS.issubset(cases.keys()) and all(
                (fdir / m["filename"]).exists() for m in cases.values()
            ):
                return fdir, manifest
        except (OSError, json.JSONDecodeError, KeyError, TypeError):
            pass

    manifest = generate_all(fdir, include_stress=True, stress_pages=120)
    return fdir, manifest


# ---------------------------------------------------------------------------
# Helpers for synthetic DOCX creation (used in Wave 1 linter self-tests)
# ---------------------------------------------------------------------------


def _make_clean_test_docx(path: Path, text: str = "中文公文测试：𠮷田与𠀀正常显示。") -> Path:
    d = docx.Document()
    p = d.add_paragraph()
    run = p.add_run(text)
    rpr = run._r.get_or_add_rPr()
    rfonts = etree.SubElement(rpr, f"{{{W_NS}}}rFonts")
    rfonts.set(f"{{{W_NS}}}ascii", "Microsoft YaHei")
    rfonts.set(f"{{{W_NS}}}hAnsi", "Microsoft YaHei")
    rfonts.set(f"{{{W_NS}}}eastAsia", "Microsoft YaHei")
    d.save(str(path))
    return path


def _rewrite_zip_member(src_docx: Path, dst_docx: Path, member: str, new_bytes: bytes) -> Path:
    with zipfile.ZipFile(src_docx, "r") as zin, zipfile.ZipFile(
        dst_docx, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            if item.filename == member:
                zout.writestr(item, new_bytes)
            else:
                zout.writestr(item, zin.read(item.filename))
    return dst_docx


# ---------------------------------------------------------------------------
# 1. Wave 1 Self-Checks: T01-T12 Corpus Integrity & Verifier Positive/Negative Tests
# ---------------------------------------------------------------------------


class TestBenchmarkSelfCheck:
    """Validates generated T01-T12 PDFs and verifies every Layer 1-2 linter rule."""

    def test_suite_manifest_and_files_complete(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        fdir, manifest = benchmark_fixtures
        cases = manifest["cases"]
        required_ids = {
            "T01", "T02", "T03", "T04", "T05", "T06", "T07", "T08", "T09",
            "T10a", "T10b", "T10c",
            "T11a", "T11b", "T11c", "T11d", "T11e", "T11f",
            "T12",
        }
        assert required_ids.issubset(cases.keys())
        for cid in required_ids:
            fp = fdir / cases[cid]["filename"]
            assert fp.exists(), f"Missing generated fixture for {cid}: {fp}"

    def test_t01_extb_chars_extractable_from_source_pdf(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        fdir, manifest = benchmark_fixtures
        t01_meta = manifest["cases"]["T01"]
        doc = fitz.open(fdir / t01_meta["filename"])
        try:
            full_txt = "\n".join(p.get_text("text") for p in doc)
            if t01_meta.get("extb_font_available", True):
                assert "𠮷" in full_txt, "T01 must contain extractable U+20BB7 𠮷"
                assert "𠀀" in full_txt, "T01 must contain extractable U+20000 𠀀"
            else:
                assert "生僻字专项核验" in full_txt
        finally:
            doc.close()

    def test_t04_images_smask_cmyk_and_5000_vectors(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        fdir, manifest = benchmark_fixtures
        doc = fitz.open(fdir / manifest["cases"]["T04"]["filename"])
        try:
            p1_imgs = doc[0].get_images(full=True)
            assert len(p1_imgs) == 3
            assert any(im[1] > 0 for im in p1_imgs), "T04 P1 must include an /SMask image"
            assert any(
                fitz.Pixmap(doc, im[0]).colorspace is not None
                and fitz.Pixmap(doc, im[0]).colorspace.n == 4
                for im in p1_imgs
            ), "T04 P1 must include a 4-channel CMYK image"
            assert len(doc[1].get_drawings()) >= 5000, "T04 P2 must contain >= 5000 vector drawings"
        finally:
            doc.close()

    def test_t05_geometry_rotations_and_cropbox_trap(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        fdir, manifest = benchmark_fixtures
        doc = fitz.open(fdir / manifest["cases"]["T05"]["filename"])
        try:
            assert len(doc) == 5
            assert doc[0].rect.height > doc[0].rect.width
            assert doc[1].rect.width > doc[1].rect.height
            assert doc[2].cropbox != doc[2].mediabox
            raw_cs = doc[2].read_contents().decode("latin1", errors="ignore")
            hex_trap = "OUTSIDE_CROP_TRAP".encode("ascii").hex()
            assert ("OUTSIDE_CROP_TRAP" in raw_cs) or (hex_trap in raw_cs.lower())
            assert "OUTSIDE_CROP_TRAP" not in doc[2].get_text("text")
            assert doc[3].rotation == 90 and doc[3].rect.width > doc[3].rect.height
            assert doc[4].rotation == 270 and doc[4].rect.height > doc[4].rect.width
        finally:
            doc.close()

    def test_t07_and_t08_structural_signals(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        fdir, manifest = benchmark_fixtures
        # T07 checks
        d7 = fitz.open(fdir / manifest["cases"]["T07"]["filename"])
        try:
            assert len(d7) == 3
            assert len(d7[0].get_text("text").strip()) == 0 and len(d7[0].get_images()) >= 1
            assert len(d7[1].get_text("text").strip()) > 30 and len(d7[1].get_images()) == 0
            assert "3 Tr" in d7[2].read_contents().decode("latin1", errors="ignore")
            assert len(d7[2].get_images()) >= 1
        finally:
            d7.close()

        # T08 checks: missing /ToUnicode + garbled U+FFFD/PUA
        d8 = fitz.open(fdir / manifest["cases"]["T08"]["filename"])
        try:
            fonts = d8[0].get_fonts(full=True)
            assert any(
                "/ToUnicode" not in d8.xref_object(f[0]) and f[5] == "Identity-H"
                for f in fonts
            ), "T08 must include an Identity-H font without /ToUnicode"
            extracted = d8[0].get_text("text")
            assert ("\ufffd" in extracted) or any(0xE000 <= ord(c) <= 0xF8FF for c in extracted)
        finally:
            d8.close()

    def test_t09_t10_t11_t12_structural_signals(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        fdir, manifest = benchmark_fixtures
        cases = manifest["cases"]

        # T09: widgets, annots, links, 3-level TOC
        d9 = fitz.open(fdir / cases["T09"]["filename"])
        try:
            widgets = list(d9[0].widgets() or [])
            assert len(widgets) >= 4
            assert len(list(d9[0].annots() or [])) >= 1
            assert len(d9[0].get_links()) >= 1 and len(d9[1].get_links()) >= 1
            toc = d9.get_toc()
            assert {item[0] for item in toc} >= {1, 2, 3}
        finally:
            d9.close()

        # T10 encrypted states (PyMuPDF auto-authenticates empty user_pw on open, exposing metadata['encryption'])
        d10a = fitz.open(fdir / cases["T10a"]["filename"])
        assert bool(d10a.metadata.get("encryption")) and not d10a.needs_pass
        d10a.close()

        d10b = fitz.open(fdir / cases["T10b"]["filename"])
        assert d10b.is_encrypted and d10b.needs_pass
        assert d10b.authenticate("inkflow2026") > 0
        d10b.close()

        # T11a-f
        assert (fdir / cases["T11a"]["filename"]).stat().st_size == 0
        assert (fdir / cases["T11b"]["filename"]).read_bytes().startswith(b"\x89PNG")
        d11d = fitz.open(fdir / cases["T11d"]["filename"])
        assert d11d[0].rect.width == pytest.approx(2160.0)
        d11d.close()
        assert cases["T11e"]["filename"] == "中文 路径(测试)_🚀.pdf"

        # T12
        d12 = fitz.open(fdir / cases["T12"]["filename"])
        assert len(d12) == 120
        d12.close()

    def test_verifier_layer1_positive_and_negative_linter(self, tmp_path: Path) -> None:
        """Self-test verify_docx.py against clean and intentionally broken .docx files."""
        clean = _make_clean_test_docx(tmp_path / "clean.docx")
        l1_ok = check_layer1_opc(clean)
        assert l1_ok.passed, f"Clean docx must pass Layer 1: {l1_ok}"

        with zipfile.ZipFile(clean, "r") as zf:
            orig_doc_xml = zf.read("word/document.xml")

        # Negative 1: Oversized page > 31680 twips
        oversized_xml = orig_doc_xml.replace(
            b'w:w="12240"', b'w:w="40000"'
        )
        if oversized_xml == orig_doc_xml:
            root = etree.fromstring(orig_doc_xml)
            for pgsz in root.findall(f".//{{{W_NS}}}pgSz"):
                pgsz.set(f"{{{W_NS}}}w", "40000")
            oversized_xml = etree.tostring(root, xml_declaration=True, encoding="UTF-8")
        bad_pgsz = _rewrite_zip_member(clean, tmp_path / "bad_pgsz.docx", "word/document.xml", oversized_xml)
        r_pgsz = check_layer1_opc(bad_pgsz)
        assert not r_pgsz.passed and r_pgsz.pgsz_violations

        # Negative 2: Illegal XML 1.0 control char (\x07)
        bad_ctrl_xml = orig_doc_xml.replace(b"normal", b"norm\x07al")
        if bad_ctrl_xml == orig_doc_xml:
            bad_ctrl_xml = orig_doc_xml.replace(b"</w:t>", b"\x07</w:t>", 1)
        bad_ctrl = _rewrite_zip_member(clean, tmp_path / "bad_ctrl.docx", "word/document.xml", bad_ctrl_xml)
        r_ctrl = check_layer1_opc(bad_ctrl)
        assert not r_ctrl.passed and r_ctrl.illegal_xml_chars_count > 0

        # Negative 3: Table with w:tc NOT ending in w:p + >63 logical columns
        root = etree.fromstring(orig_doc_xml)
        body = root.find(f"{{{W_NS}}}body")
        assert body is not None
        tbl = etree.Element(f"{{{W_NS}}}tbl")
        tr = etree.SubElement(tbl, f"{{{W_NS}}}tr")
        tc = etree.SubElement(tr, f"{{{W_NS}}}tc")
        tcpr = etree.SubElement(tc, f"{{{W_NS}}}tcPr")
        gs = etree.SubElement(tcpr, f"{{{W_NS}}}gridSpan")
        gs.set(f"{{{W_NS}}}val", "64")
        # Intentionally omit trailing <w:p> inside <w:tc>!
        body.insert(0, tbl)
        bad_tbl = _rewrite_zip_member(
            clean,
            tmp_path / "bad_tbl.docx",
            "word/document.xml",
            etree.tostring(root, xml_declaration=True, encoding="UTF-8"),
        )
        r_tbl = check_layer1_opc(bad_tbl)
        assert not r_tbl.passed and len(r_tbl.table_violations) >= 2

        # Negative 4: Duplicate wp:docPr/@id
        root2 = etree.fromstring(orig_doc_xml)
        body2 = root2.find(f"{{{W_NS}}}body")
        assert body2 is not None
        for _ in range(2):
            p_el = etree.SubElement(body2, f"{{{W_NS}}}p")
            r_el = etree.SubElement(p_el, f"{{{W_NS}}}r")
            dr = etree.SubElement(r_el, f"{{{W_NS}}}drawing")
            dp = etree.SubElement(dr, f"{{{WP_NS}}}docPr")
            dp.set("id", "7")
            dp.set("name", "Dup")
        bad_dp = _rewrite_zip_member(
            clean,
            tmp_path / "bad_dp.docx",
            "word/document.xml",
            etree.tostring(root2, xml_declaration=True, encoding="UTF-8"),
        )
        r_dp = check_layer1_opc(bad_dp)
        assert not r_dp.passed and r_dp.docpr_violations

        # Negative 5: CMYK embedded image in word/media/
        cmyk_buf = io.BytesIO()
        Image.new("CMYK", (32, 32), (100, 50, 0, 10)).save(cmyk_buf, format="JPEG")
        bad_cmyk = tmp_path / "bad_cmyk.docx"
        with zipfile.ZipFile(clean, "r") as zin, zipfile.ZipFile(bad_cmyk, "w") as zout:
            for item in zin.infolist():
                zout.writestr(item, zin.read(item.filename))
            zout.writestr("word/media/bad_cmyk.jpg", cmyk_buf.getvalue())
        r_cmyk = check_layer1_opc(bad_cmyk)
        assert not r_cmyk.passed and r_cmyk.media_violations

    def test_verifier_layer2_skips_mc_fallback(self, tmp_path: Path) -> None:
        """Verify Layer 2 text extraction strictly skips <mc:Fallback> (zero double-counting)."""
        clean = _make_clean_test_docx(tmp_path / "mc_base.docx", text="唯一正文锚点。")
        with zipfile.ZipFile(clean, "r") as zf:
            root = etree.fromstring(zf.read("word/document.xml"))
        body = root.find(f"{{{W_NS}}}body")
        assert body is not None

        # Inject an mc:AlternateContent with Choice text and duplicated Fallback text + trap token
        p = etree.Element(f"{{{W_NS}}}p")
        ac = etree.SubElement(p, f"{{{MC_NS}}}AlternateContent")
        choice = etree.SubElement(ac, f"{{{MC_NS}}}Choice", Requires="wps")
        r_ch = etree.SubElement(choice, f"{{{W_NS}}}r")
        rpr = etree.SubElement(r_ch, f"{{{W_NS}}}rPr")
        rf = etree.SubElement(rpr, f"{{{W_NS}}}rFonts")
        rf.set(f"{{{W_NS}}}eastAsia", "Microsoft YaHei")
        t_ch = etree.SubElement(r_ch, f"{{{W_NS}}}t")
        t_ch.text = "精确文本框内容。"

        fallback = etree.SubElement(ac, f"{{{MC_NS}}}Fallback")
        r_fb = etree.SubElement(fallback, f"{{{W_NS}}}r")
        t_fb = etree.SubElement(r_fb, f"{{{W_NS}}}t")
        t_fb.text = "精确文本框内容。FALLBACK_DUPLICATE_SHOULD_BE_SKIPPED"
        body.insert(1, p)

        mc_docx = _rewrite_zip_member(
            clean,
            tmp_path / "mc_test.docx",
            "word/document.xml",
            etree.tostring(root, xml_declaration=True, encoding="UTF-8"),
        )
        l2 = check_layer2_text(
            mc_docx,
            {
                "id": "MC_TEST",
                "expected_text": "唯一正文锚点。\n精确文本框内容。",
                "min_cer_similarity": 0.99,
                "forbidden_tokens": ["FALLBACK_DUPLICATE_SHOULD_BE_SKIPPED"],
                "min_eastasia_coverage": 0.95,
            },
            mode="exact",
        )
        assert l2.fallback_nodes_skipped >= 1
        assert l2.passed, f"mc:Fallback must be strictly skipped: {l2}"
        assert l2.cer_similarity == 1.0


# ---------------------------------------------------------------------------
# 2. Wave 2 Preflight Classification Gates (T04 / T07 / T08 / T09 / T10 / T11)
# ---------------------------------------------------------------------------


@requires_preflight
class TestPreflightGates:
    """Validate preflight classification & error detection across T04/T07/T08/T09/T10/T11."""

    def test_t07_hybrid_page_classification_100_percent(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        from inkflow_pdf.core.models import PageType
        from inkflow_pdf.engine.preflight import analyze_pdf

        fdir, manifest = benchmark_fixtures
        pf = analyze_pdf(str(fdir / manifest["cases"]["T07"]["filename"]), full_scan=True)
        assert pf.is_ok
        assert pf.page_count == 3
        actual_types = [p.page_type for p in pf.page_analyses]
        assert actual_types == [PageType.SCANNED, PageType.NATIVE, PageType.HYBRID_OCR], (
            f"T07 page classification mismatch: {actual_types}"
        )

    def test_t08_missing_tounicode_garbled_detected_100_percent(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        from inkflow_pdf.core.models import DocKind, PageType
        from inkflow_pdf.engine.preflight import analyze_pdf

        fdir, manifest = benchmark_fixtures
        pf = analyze_pdf(str(fdir / manifest["cases"]["T08"]["filename"]), full_scan=True)
        assert pf.is_ok
        assert pf.garbled_pages == 1
        assert pf.doc_kind == DocKind.GARBLED
        assert pf.page_analyses[0].page_type == PageType.GARBLED

    def test_t04_dense_vector_and_t09_metadata_and_t10_t11_errors(
        self, benchmark_fixtures: tuple[Path, dict[str, Any]]
    ) -> None:
        from inkflow_pdf.core.models import ErrorCode
        from inkflow_pdf.engine.preflight import analyze_pdf

        fdir, manifest = benchmark_fixtures
        cases = manifest["cases"]

        pf04 = analyze_pdf(str(fdir / cases["T04"]["filename"]), full_scan=True)
        assert pf04.is_ok and pf04.dense_vector_pages >= 1

        pf09 = analyze_pdf(str(fdir / cases["T09"]["filename"]), full_scan=True)
        assert pf09.is_ok and pf09.has_toc and pf09.has_forms and pf09.has_annotations

        pf10a = analyze_pdf(str(fdir / cases["T10a"]["filename"]), password="")
        assert pf10a.is_ok

        pf10b_nopw = analyze_pdf(str(fdir / cases["T10b"]["filename"]), password="")
        assert pf10b_nopw.error_code == ErrorCode.ERR_PASSWORD_REQUIRED

        pf10b_ok = analyze_pdf(str(fdir / cases["T10b"]["filename"]), password="inkflow2026")
        assert pf10b_ok.is_ok

        pf10c_bad = analyze_pdf(str(fdir / cases["T10c"]["filename"]), password="wrong_password_123")
        assert pf10c_bad.error_code == ErrorCode.ERR_WRONG_PASSWORD

        assert analyze_pdf(str(fdir / cases["T11a"]["filename"])).error_code == ErrorCode.ERR_EMPTY_FILE
        assert analyze_pdf(str(fdir / cases["T11b"]["filename"])).error_code == ErrorCode.ERR_INVALID_PDF
        assert analyze_pdf(str(fdir / cases["T11c"]["filename"])).error_code == ErrorCode.ERR_INVALID_PDF

        pf11d = analyze_pdf(str(fdir / cases["T11d"]["filename"]), full_scan=True)
        assert pf11d.is_ok and pf11d.oversized_pages >= 1


# ---------------------------------------------------------------------------
# 3. Wave 2 Dual-Mode End-to-End Conversion & Layer 1-3 Acceptance Gates
# ---------------------------------------------------------------------------


@requires_pipeline
class TestE2EDualModeBenchmark:
    """Run Flowing and Exact modes across T01-T11 and assert Layer 1-3 gates."""

    @pytest.mark.parametrize(
        "case_id",
        ["T01", "T02", "T03", "T04", "T05", "T06", "T07", "T08", "T09", "T10a", "T10b", "T11d", "T11e", "T11f"],
    )
    def test_flowing_mode_layer1_to_3(
        self,
        case_id: str,
        benchmark_fixtures: tuple[Path, dict[str, Any]],
        tmp_path: Path,
    ) -> None:
        from inkflow_pdf.core.models import ConvertMode, OCRMode, PresetId
        from inkflow_pdf.core.presets import apply_preset
        from inkflow_pdf.engine.pipeline import run_conversion

        fdir, manifest = benchmark_fixtures
        meta = manifest["cases"][case_id]
        src_pdf = fdir / meta["filename"]
        out_docx = tmp_path / f"{case_id}_flowing.docx"

        preset_str = meta.get("recommended_preset", "general")
        opts = apply_preset(PresetId(preset_str))
        opts.mode = ConvertMode.FLOWING
        if case_id in ("T07", "T08"):
            opts.ocr_mode = OCRMode.AUTO

        report = run_conversion(
            pdf_path=str(src_pdf),
            output_path=str(out_docx),
            options=opts,
            password=meta.get("password", ""),
            task_id=f"e2e-flow-{case_id}",
        )
        assert report.is_success, f"{case_id} flowing failed: {report.error_code} {report.error_message}"
        assert out_docx.is_file()

        ver = verify_docx(out_docx, meta, case_id=case_id, mode="flowing")
        has_zh_ocr = _has_zh_hans_local_ocr()

        if case_id == "T08":
            # T08 must ALWAYS pass Layer 1 OPC and never silently leak garbled text
            assert ver.layer1.passed, f"T08 Layer 1 failed: {ver.failures}"
            assert ver.layer2 is not None
            if has_zh_ocr:
                # Strict gate when Simplified Chinese WinRT OCR language pack is installed
                assert (
                    report.ocr_pages >= 1
                    or any("乱码" in w or "ToUnicode" in w or "OCR" in w for w in report.warnings)
                ), f"T08 must trigger OCR fallback or explicit garbled warning! warnings={report.warnings}"
                if report.ocr_pages >= 1:
                    assert ver.layer2.garbled_ratio < 0.01
            else:
                # Graceful degradation on English-only Windows Server runners without zh-Hans OCR pack
                assert ver.layer2.garbled_ratio < 0.01, (
                    f"T08 leaked garbled chars without zh-Hans OCR: {ver.layer2.garbled_ratio}"
                )
                assert (
                    report.ocr_pages >= 1
                    or (
                        report.fallback_image_pages >= 1
                        and any("乱码" in w or "ToUnicode" in w or "OCR" in w for w in report.warnings)
                    )
                ), f"T08 degraded path must run available OCR or image-fallback with warning! report={report}"
        elif case_id == "T07" and not has_zh_ocr:
            # On runners lacking zh-Hans WinRT OCR pack (e.g. English GitHub windows-latest),
            # P1 scanned Chinese OCR >= 90% cannot be achieved without the system language pack.
            # Strictly verify Layer 1 OPC, zero garbled text, P2/P3 native+hybrid Chinese recall,
            # and clean P1 OCR/image-fallback handling without crashing.
            assert report.converted_pages == 3
            assert ver.layer1.passed, f"T07 Layer 1 failed: {ver.failures}"
            assert ver.layer3 is None or ver.layer3.passed, f"T07 Layer 3 failed: {ver.failures}"
            assert ver.layer2 is not None
            assert ver.layer2.garbled_ratio <= float(meta.get("max_ocr_garbled_ratio", 0.005))
            if ver.layer2.eastasia_coverage is not None:
                assert ver.layer2.eastasia_coverage >= float(meta.get("min_eastasia_coverage", 0.95))
            assert ver.layer2.fake_space_rate < float(meta.get("max_fake_space_rate", 0.02))
            # Verify P2 (NATIVE) & P3 (HYBRID_OCR) Chinese text survived intact
            loaded_doc = docx.Document(str(out_docx))
            body_blob = "".join(p.text for p in loaded_doc.paragraphs)
            for p_anchor in meta.get("anchor_sentences", [])[1:]:
                assert p_anchor in body_blob, f"T07 missing native/hybrid anchor {p_anchor!r}"
            assert (
                report.ocr_pages >= 1
                or (
                    report.fallback_image_pages >= 1
                    and any("OCR" in w for w in report.warnings)
                )
            ), f"T07 P1 must either invoke available OCR or fall back to page image with warning: {report}"
        else:
            assert ver.passed, (
                f"{case_id} (flowing) failed gates:\n" + format_markdown_report([ver])
            )

    def test_english_scanned_pdf_ocr_pipeline(self, tmp_path: Path) -> None:
        """Verify end-to-end scanned PDF OCR pipeline on English text (validates WinRT OCR on en-US CI runners)."""
        from inkflow_pdf.core.models import ConvertMode, ConvertOptions, OCRMode, PageType
        from inkflow_pdf.engine.pipeline import run_conversion, run_preflight

        lines = [
            "EdiTool Offline OCR Verification",
            "This scanned document verifies end to end Windows OCR conversion.",
            "Layer one compliance and text accuracy remain strictly enforced.",
        ]
        img = Image.new("RGB", (1500, 900), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        f_title = get_pil_font("latin_bold", 48)
        f_body = get_pil_font("latin", 34)
        draw.text((120, 120), lines[0], fill=(0, 0, 0), font=f_title)
        draw.text((120, 260), lines[1], fill=(0, 0, 0), font=f_body)
        draw.text((120, 360), lines[2], fill=(0, 0, 0), font=f_body)
        buf = io.BytesIO()
        img.save(buf, format="PNG")

        pdf_path = tmp_path / "en_scanned_ocr.pdf"
        doc = fitz.open()
        page = doc.new_page(width=595, height=420)
        page.insert_image(fitz.Rect(0, 0, 595, 420), stream=buf.getvalue())
        doc.save(str(pdf_path))
        doc.close()

        pf = run_preflight(pdf_path, full_scan=True)
        assert pf.is_ok and pf.page_analyses[0].page_type == PageType.SCANNED

        out_docx = tmp_path / "en_scanned_ocr.docx"
        opts = ConvertOptions(mode=ConvertMode.FLOWING, ocr_mode=OCRMode.AUTO, ocr_lang="en-US")
        rep = run_conversion(pdf_path, out_docx, opts, task_id="e2e-en-ocr")
        assert rep.is_success, f"English scanned OCR failed: {rep.error_code} {rep.error_message}"
        assert check_layer1_opc(out_docx).passed

        if _has_en_local_ocr():
            assert rep.ocr_pages == 1
            actual_text = "\n".join(p.text for p in docx.Document(str(out_docx)).paragraphs)
            sim = cer_similarity("\n".join(lines), actual_text)
            assert sim >= 0.90, f"English scanned E2E OCR 1-CER {sim:.4f} < 0.90; got: {actual_text!r}"
        else:
            assert rep.ocr_pages >= 1 or (
                rep.fallback_image_pages >= 1 and any("OCR" in w for w in rep.warnings)
            )

    def test_t07_t08_graceful_fallback_without_zh_hans_ocr(
        self,
        benchmark_fixtures: tuple[Path, dict[str, Any]],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Simulate missing WinRT OCR packs (NullOCRBackend) and verify T07/T08 pass Layer 1 cleanly."""
        from inkflow_pdf.core.models import ConvertMode, ConvertOptions, OCRMode
        from inkflow_pdf.engine import pipeline as pipeline_mod
        from inkflow_pdf.engine.ocr.base import NullOCRBackend

        monkeypatch.setattr(
            pipeline_mod,
            "get_default_ocr_backend",
            lambda: NullOCRBackend(reason="模拟缺少离线 OCR 语言包"),
        )
        fdir, manifest = benchmark_fixtures

        for cid in ("T07", "T08"):
            meta = manifest["cases"][cid]
            out_docx = tmp_path / f"{cid}_no_ocr.docx"
            opts = ConvertOptions(mode=ConvertMode.FLOWING, ocr_mode=OCRMode.AUTO)
            rep = pipeline_mod.run_conversion(
                pdf_path=fdir / meta["filename"],
                output_path=out_docx,
                options=opts,
                task_id=f"degraded-{cid}",
            )
            assert rep.is_success, f"{cid} degraded conversion failed: {rep.error_code} {rep.error_message}"
            assert rep.fallback_image_pages >= 1
            assert any("OCR" in w for w in rep.warnings)
            l1 = check_layer1_opc(out_docx)
            assert l1.passed, f"{cid} degraded Layer 1 failed: {l1.errors}"
            l2 = check_layer2_text(out_docx, {"id": cid, "max_garbled_ratio": 0.005}, mode="flowing")
            assert l2.garbled_ratio <= 0.005

    @pytest.mark.parametrize(
        "case_id",
        ["T01", "T02", "T03", "T04", "T05", "T06", "T09", "T10a", "T11d", "T11e", "T11f"],
    )
    def test_exact_mode_layer1_and_core_text(
        self,
        case_id: str,
        benchmark_fixtures: tuple[Path, dict[str, Any]],
        tmp_path: Path,
    ) -> None:
        from inkflow_pdf.core.models import ConvertMode, PresetId
        from inkflow_pdf.core.presets import apply_preset
        from inkflow_pdf.engine.pipeline import run_conversion

        fdir, manifest = benchmark_fixtures
        meta = manifest["cases"][case_id]
        src_pdf = fdir / meta["filename"]
        out_docx = tmp_path / f"{case_id}_exact.docx"

        opts = apply_preset(PresetId(meta.get("recommended_preset", "general")))
        opts.mode = ConvertMode.EXACT

        report = run_conversion(
            pdf_path=str(src_pdf),
            output_path=str(out_docx),
            options=opts,
            password=meta.get("password", ""),
            task_id=f"e2e-exact-{case_id}",
        )
        assert report.is_success, f"{case_id} exact failed: {report.error_code} {report.error_message}"
        assert out_docx.is_file()

        ver = verify_docx(out_docx, meta, case_id=case_id, mode="exact")
        # Layer 1 is 100% zero-tolerance in BOTH Flowing and Exact modes!
        assert ver.layer1.passed, f"{case_id} (exact) Layer 1 failed: {ver.failures}"
        # Negative traps & rare chars & garbled gate must also hold in Exact mode!
        assert ver.layer2 is not None
        if case_id == "T11d":
            # T11d intentionally injects 3 raw illegal control bytes (\x07/\x0b/\x1f) into a Type1
            # Helvetica stream; MuPDF's exact text flags map those 3 unmapped bytes to U+FFFD while
            # Layer 1 guarantees 0 illegal XML control chars and <=31680 twips clamping.
            assert ver.layer2.garbled_ratio <= 0.025, f"T11d (exact) unexpected garbled={ver.layer2.garbled_ratio}"
            assert ver.layer2.cer_similarity is not None and ver.layer2.cer_similarity >= 0.90
        else:
            assert ver.layer2.garbled_ratio == 0.0, f"{case_id} (exact) garbled={ver.layer2.garbled_ratio}"
        assert not ver.layer2.rare_chars_missing, f"{case_id} (exact) missing rare chars"
        for tok, hits in ver.layer2.forbidden_token_hits.items():
            assert hits == 0, f"{case_id} (exact) leaked forbidden token {tok!r} ({hits}x)"


# ---------------------------------------------------------------------------
# 4. Wave 2 Layer 4 Gates: Performance, 120p RSS, 30% Cancel, 6+4 Batch & CLI
# ---------------------------------------------------------------------------


@requires_pipeline
class TestLayer4PerformanceAndIsolation:
    """Verify Layer 4 speed, 120-page RSS stability, 30% cancellation, batch isolation, and CLI."""

    def test_native_median_speed_and_t12_stress_rss(
        self,
        benchmark_fixtures: tuple[Path, dict[str, Any]],
        tmp_path: Path,
    ) -> None:
        from inkflow_pdf.core.models import ConvertOptions, ConvertProgress
        from inkflow_pdf.ipc.worker_manager import WorkerManager

        fdir, manifest = benchmark_fixtures
        cases = manifest["cases"]

        is_ci = os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"

        with WorkerManager(max_workers=1) as wm:
            # Warm the worker subprocess before timing so cold process spawn doesn't skew per-page speed
            wm.ping(timeout=20.0)

            # Measure native per-page median speed across T01, T02, T05, T06
            per_page_times: list[float] = []
            for cid in ("T01", "T02", "T05", "T06"):
                meta = cases[cid]
                out_p = tmp_path / f"{cid}_perf.docx"
                t0 = time.perf_counter()
                rep = wm.convert(
                    task_id=f"perf-{cid}",
                    pdf_path=fdir / meta["filename"],
                    output_path=out_p,
                    options=ConvertOptions(),
                )
                dt = time.perf_counter() - t0
                assert rep.is_success, f"Perf run {cid} failed: {rep.error_code}"
                per_page_times.append(dt / max(1, meta["expected_pages"]))

            native_median = statistics.median(per_page_times)

            # T12 120-page stress test tracking RSS per page
            t12_meta = cases["T12"]
            t12_out = tmp_path / "T12_stress_120p.docx"
            first_half_rss: list[float] = []
            second_half_rss: list[float] = []
            peak_rss = 0.0

            def _track_progress(prog: ConvertProgress) -> None:
                nonlocal peak_rss
                if prog.rss_mb > 0:
                    peak_rss = max(peak_rss, prog.rss_mb)
                    if prog.current_page <= 60:
                        first_half_rss.append(prog.rss_mb)
                    else:
                        second_half_rss.append(prog.rss_mb)

            t12_start = time.perf_counter()
            t12_rep = wm.convert(
                task_id="stress-t12",
                pdf_path=fdir / t12_meta["filename"],
                output_path=t12_out,
                options=ConvertOptions(),
                on_progress=_track_progress,
                timeout=180.0 if is_ci else 120.0,
            )
            t12_elapsed = time.perf_counter() - t12_start
            assert t12_rep.is_success, f"T12 failed: {t12_rep.error_code} {t12_rep.error_message}"
            assert t12_out.is_file()

            # Layer 1 compliance on 120-page output
            l1_t12 = check_layer1_opc(t12_out)
            assert l1_t12.passed, f"T12 120-page DOCX failed Layer 1: {l1_t12}"

            peak_rss = max(peak_rss, t12_rep.peak_rss_mb)
            delta_rss = (
                (max(second_half_rss) - max(first_half_rss))
                if (first_half_rss and second_half_rss)
                else 0.0
            )
            if is_ci:
                # Keep memory & correctness gates 100% strict on shared GitHub VMs; allow CPU headroom
                l4_mem = evaluate_layer4_metrics(
                    {
                        "t12_peak_rss_mb": peak_rss,
                        "t12_second_half_rss_delta_mb": max(0.0, delta_rss),
                    }
                )
                assert l4_mem.passed, f"Layer 4 CI memory gate failed: {l4_mem}"
                assert native_median <= 1.5, f"CI native median {native_median:.3f}s/page > 1.5s"
                assert t12_elapsed <= 120.0, f"CI T12 total elapsed {t12_elapsed:.2f}s > 120.0s"
            else:
                l4 = evaluate_layer4_metrics(
                    {
                        "native_median_sec_per_page": native_median,
                        "t12_total_sec": t12_elapsed,
                        "t12_peak_rss_mb": peak_rss,
                        "t12_second_half_rss_delta_mb": max(0.0, delta_rss),
                    }
                )
                assert l4.passed, f"Layer 4 perf/RSS gate failed: {l4}"

    def test_t12_cancel_at_30_percent_and_zero_leftovers(
        self,
        benchmark_fixtures: tuple[Path, dict[str, Any]],
        tmp_path: Path,
    ) -> None:
        from inkflow_pdf.core.models import ConvertOptions, ConvertProgress, ErrorCode, QueueItemStatus
        from inkflow_pdf.ipc.worker_manager import WorkerManager

        is_ci = os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"
        fdir, manifest = benchmark_fixtures
        t12_pdf = fdir / manifest["cases"]["T12"]["filename"]
        cancel_out = tmp_path / "T12_cancelled.docx"

        cancel_triggered_at: list[float] = []
        cancel_sent = threading.Event()

        with WorkerManager(max_workers=1) as wm:
            wm.ping(timeout=20.0)

            def _on_prog(prog: ConvertProgress) -> None:
                if not cancel_sent.is_set() and prog.percent >= 30.0:
                    cancel_sent.set()
                    cancel_triggered_at.append(time.perf_counter())
                    wm.cancel("cancel-t12")

            # Backup timer in case conversion is super fast and finishes before 30%
            def _safety_cancel() -> None:
                if not cancel_sent.wait(timeout=3.0 if is_ci else 1.0):
                    cancel_sent.set()
                    cancel_triggered_at.append(time.perf_counter())
                    wm.cancel("cancel-t12")

            t_guard = threading.Thread(target=_safety_cancel, daemon=True)
            t_guard.start()

            rep = wm.convert(
                task_id="cancel-t12",
                pdf_path=t12_pdf,
                output_path=cancel_out,
                options=ConvertOptions(),
                on_progress=_on_prog,
            )
            done_ts = time.perf_counter()
            t_guard.join(timeout=2.0)

            assert rep.status == QueueItemStatus.CANCELLED
            assert rep.error_code == ErrorCode.ERR_CANCELLED
            assert cancel_triggered_at, "Cancel was never triggered"
            cancel_latency = done_ts - cancel_triggered_at[0]

            leftover_tmps = list(tmp_path.glob("~inkflow_*.tmp"))
            assert len(leftover_tmps) == 0, f"Leftover tmp files after cancel: {leftover_tmps}"
            assert not cancel_out.exists(), "Cancelled conversion must not leave half-written .docx"

        # After WorkerManager exit, zero active worker PIDs must remain
        assert wm.active_pids() == []
        max_cancel = 5.0 if is_ci else 2.0
        assert cancel_latency <= max_cancel, f"Cancel latency {cancel_latency:.3f}s > {max_cancel:.1f}s"

    def test_mixed_batch_6_bad_4_good_isolation_and_cli(
        self,
        benchmark_fixtures: tuple[Path, dict[str, Any]],
        tmp_path: Path,
    ) -> None:
        from inkflow_pdf.cli import EXIT_BAD_ARGS, EXIT_OK, EXIT_PARTIAL_OR_FAIL, run_cli
        from inkflow_pdf.core.models import ConvertOptions, ErrorCode
        from inkflow_pdf.ipc.worker_manager import WorkerManager

        fdir, manifest = benchmark_fixtures
        cases = manifest["cases"]

        # 6 bad inputs (empty, fake header, truncated, missing file, user pw missing, wrong pw)
        bad_specs = [
            (fdir / cases["T11a"]["filename"], "", ErrorCode.ERR_EMPTY_FILE),
            (fdir / cases["T11b"]["filename"], "", ErrorCode.ERR_INVALID_PDF),
            (fdir / cases["T11c"]["filename"], "", ErrorCode.ERR_INVALID_PDF),
            (tmp_path / "does_not_exist.pdf", "", ErrorCode.ERR_FILE_NOT_FOUND),
            (fdir / cases["T10b"]["filename"], "", ErrorCode.ERR_PASSWORD_REQUIRED),
            (fdir / cases["T10c"]["filename"], "wrong_password_123", ErrorCode.ERR_WRONG_PASSWORD),
        ]
        # 4 good inputs (including unicode/emoji filename T11e)
        good_ids = ["T01", "T02", "T05", "T11e"]
        good_specs = [(fdir / cases[cid]["filename"], cid) for cid in good_ids]

        wm_out = tmp_path / "batch_wm"
        wm_out.mkdir()
        good_ok = 0
        bad_structured = 0

        with WorkerManager(max_workers=1) as wm:
            # Interleave bad and good files in one batch on the same WorkerManager!
            for idx in range(max(len(bad_specs), len(good_specs))):
                if idx < len(bad_specs):
                    bpath, bpw, exp_ec = bad_specs[idx]
                    rep = wm.convert(
                        task_id=f"batch-bad-{idx}",
                        pdf_path=bpath,
                        output_path=wm_out / f"bad_{idx}.docx",
                        options=ConvertOptions(),
                        password=bpw,
                    )
                    assert not rep.is_success
                    if rep.error_code == exp_ec:
                        bad_structured += 1
                if idx < len(good_specs):
                    gpath, gcid = good_specs[idx]
                    gout = wm_out / f"good_{gcid}.docx"
                    rep = wm.convert(
                        task_id=f"batch-good-{gcid}",
                        pdf_path=gpath,
                        output_path=gout,
                        options=ConvertOptions(),
                    )
                    if rep.is_success and gout.is_file() and check_layer1_opc(gout).passed:
                        good_ok += 1

        l4_batch = evaluate_layer4_metrics(
            {
                "batch_good_success_rate": good_ok / len(good_specs),
                "batch_bad_structured_errors": bad_structured,
                "batch_bad_total": len(bad_specs),
            }
        )
        assert l4_batch.passed, f"Mixed batch isolation failed: {l4_batch}"

        # CLI end-to-end verification (exit 0 all good, exit 1 partial fail, exit 2 bad --pages)
        cli_ok_dir = tmp_path / "cli_ok"
        cli_report = tmp_path / "cli_report.json"
        rc_ok = run_cli(
            [
                "convert",
                str(fdir / cases["T01"]["filename"]),
                str(fdir / cases["T11e"]["filename"]),
                "-o",
                str(cli_ok_dir),
                "--mode",
                "flowing",
                "--preset",
                "general",
                "--json-report",
                str(cli_report),
                "-q",
            ]
        )
        assert rc_ok == EXIT_OK
        jdata = json.loads(cli_report.read_text(encoding="utf-8"))
        assert jdata["summary"]["succeeded"] == 2 and jdata["summary"]["failed"] == 0

        cli_mix_dir = tmp_path / "cli_mix"
        rc_mix = run_cli(
            [
                "convert",
                str(fdir / cases["T11a"]["filename"]),
                str(fdir / cases["T01"]["filename"]),
                "-o",
                str(cli_mix_dir),
                "-q",
            ]
        )
        assert rc_mix == EXIT_PARTIAL_OR_FAIL

        rc_bad_args = run_cli(
            ["convert", str(fdir / cases["T01"]["filename"]), "--pages", "abc-def", "-q"]
        )
        assert rc_bad_args == EXIT_BAD_ARGS
