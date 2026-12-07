"""Unit tests for v3.1.0 modular subpackage boundaries and plugin registries."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

from docx import Document
import pymupdf
import pytest

from inkflow_pdf.core.models import ConvertMode, ConvertOptions, OCRMode
from inkflow_pdf.engine.ir import ConvertStats
from inkflow_pdf.engine.ocr import resolve_ocr_backend
from inkflow_pdf.engine.ocr.base import OCRBackend, OCRLine, OCRPageResult
from inkflow_pdf.engine.pipeline import run_conversion
from inkflow_pdf.engine.registry import (
    clear_custom_postprocessors,
    get_converter,
    list_converters,
    list_ocr_providers,
    list_postprocessors,
    register_converter,
    register_ocr_provider,
    register_postprocessor,
    unregister_converter,
    unregister_ocr_provider,
    unregister_postprocessor,
)

MODULAR_SUBPACKAGES: tuple[str, ...] = (
    "inkflow_pdf.engine.registry",
    "inkflow_pdf.engine.flowing",
    "inkflow_pdf.engine.flowing.utils",
    "inkflow_pdf.engine.flowing.media",
    "inkflow_pdf.engine.flowing.layout_xycut",
    "inkflow_pdf.engine.flowing.native_parser",
    "inkflow_pdf.engine.flowing.ocr_adapter",
    "inkflow_pdf.engine.flowing.docx_writer",
    "inkflow_pdf.engine.flowing.orchestrator",
    "inkflow_pdf.engine.exact",
    "inkflow_pdf.engine.exact.primitives",
    "inkflow_pdf.engine.exact.shapes_media",
    "inkflow_pdf.engine.exact.tables_text",
    "inkflow_pdf.engine.exact.ocr_bands",
    "inkflow_pdf.engine.exact.orchestrator",
    "inkflow_pdf.engine.preprocess",
    "inkflow_pdf.engine.preprocess.watermarks",
    "inkflow_pdf.engine.preprocess.cleaning",
    "inkflow_pdf.engine.preprocess.orchestrator",
    "inkflow_pdf.engine.preprocess.zones",
    "inkflow_pdf.engine.preprocess.bands",
    "inkflow_pdf.engine.tables",
    "inkflow_pdf.engine.tables.cells_geometry",
    "inkflow_pdf.engine.tables.lattice_three_line",
    "inkflow_pdf.engine.tables.stream_shaded",
    "inkflow_pdf.engine.tables.merger",
    "inkflow_pdf.engine.ooxml",
    "inkflow_pdf.engine.ooxml.xml_utils",
    "inkflow_pdf.engine.ooxml.headers_bookmarks",
    "inkflow_pdf.engine.ooxml.links_forms",
    "inkflow_pdf.engine.ooxml.opc_repair",
    "inkflow_pdf.engine.typography",
    "inkflow_pdf.engine.typography.aliases",
    "inkflow_pdf.engine.typography.docx_runs",
    "inkflow_pdf.engine.typography.system_fonts",
    "inkflow_pdf.engine.book",
    "inkflow_pdf.engine.book.patterns",
    "inkflow_pdf.engine.book.pre_ocr",
    "inkflow_pdf.engine.book.classifier",
    "inkflow_pdf.engine.book.refiner",
    "inkflow_pdf.engine.ocr.skew_grid",
    "inkflow_pdf.engine.ocr.toc_margins",
    "inkflow_pdf.engine.ocr.rebuilder",
    "inkflow_pdf.engine.ocr.smart_hf_rules",
    "inkflow_pdf.engine.ocr.smart_hf",
    "inkflow_pdf.engine.ocr.neural_runtime",
    "inkflow_pdf.engine.ocr.neural_ops",
    "inkflow_pdf.engine.ocr.neural_backend",
    "inkflow_pdf.ui.themes",
    "inkflow_pdf.ui.themes.tokens",
    "inkflow_pdf.ui.themes.stylesheet",
    "inkflow_pdf.ui.themes.manager",
    "inkflow_pdf.ui.queue",
    "inkflow_pdf.ui.queue.formatters",
    "inkflow_pdf.ui.queue.model",
    "inkflow_pdf.ui.queue.delegate",
    "inkflow_pdf.ui.queue.view",
    "inkflow_pdf.ui.queue.quick_bar",
    "inkflow_pdf.ui.preview",
    "inkflow_pdf.ui.preview.thumbs",
    "inkflow_pdf.ui.preview.cards",
    "inkflow_pdf.ui.preview.zone_canvas",
    "inkflow_pdf.ui.preview.builders_mixin",
    "inkflow_pdf.ui.preview.zone_report_mixin",
    "inkflow_pdf.ui.preview.panel",
    "inkflow_pdf.ui.workbench",
    "inkflow_pdf.ui.workbench.samples_dialogs",
    "inkflow_pdf.ui.workbench.capture_mixin",
    "inkflow_pdf.ui.workbench.actions_mixin",
    "inkflow_pdf.ui.workbench.page",
    "inkflow_pdf.ui.shell",
    "inkflow_pdf.ui.shell.os_actions",
    "inkflow_pdf.ui.shell.dialogs_overlay",
    "inkflow_pdf.ui.shell.theme_mixin",
    "inkflow_pdf.ui.shell.worker_mixin",
    "inkflow_pdf.ui.shell.window",
)


def test_all_modular_subpackages_import_cleanly_and_no_wildcard_imports() -> None:
    """Verify every modular submodule imports cleanly, has zero wildcard imports, and no 1500+ line monoliths remain."""
    for mod_name in MODULAR_SUBPACKAGES:
        mod = importlib.import_module(mod_name)
        assert mod is not None

    pkg_root = Path(__file__).resolve().parents[2] / "src" / "inkflow_pdf"
    py_files = sorted(pkg_root.rglob("*.py"))
    assert len(py_files) >= 65

    for py_file in py_files:
        src = py_file.read_text(encoding="utf-8")
        lines = src.splitlines()
        rel = py_file.relative_to(pkg_root)
        assert len(lines) <= 1350, f"Module {rel} grew too monolithic ({len(lines)} lines > 1350)"
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not any(a.name == "*" for a in node.names), (
                    f"Wildcard import forbidden in modular architecture: {rel}"
                )


def test_converter_and_postprocessor_plugin_registries_end_to_end(tmp_path: Path) -> None:
    """Verify custom converters and post-processor hooks plug into run_conversion without pipeline edits."""
    builtins = {e.mode for e in list_converters()}
    assert {"flowing", "exact"}.issubset(builtins)

    pdf_path = tmp_path / "plugin_test.pdf"
    pdf_doc = pymupdf.open()
    pg = pdf_doc.new_page(width=595, height=842)
    pg.insert_text((72, 100), "Modular plugin pipeline verification.")
    pdf_doc.save(str(pdf_path))
    pdf_doc.close()

    execution_trace: list[str] = []

    def _post_first(doc, _meta, _opts):
        execution_trace.append("post_10")
        doc.add_paragraph("HOOK_MARKER_ALPHA")
        return ["扩展钩子提示一"]

    def _post_second(doc, _meta, _opts):
        execution_trace.append("post_50")
        doc.add_paragraph("HOOK_MARKER_BETA")
        return None

    try:
        register_postprocessor("beta_hook", _post_second, order=50)
        register_postprocessor("alpha_hook", _post_first, order=10)
        assert [p.name for p in list_postprocessors()] == ["alpha_hook", "beta_hook"]

        out_docx = tmp_path / "hooked.docx"
        rep = run_conversion(pdf_path, out_docx, ConvertOptions(mode=ConvertMode.FLOWING))
        assert rep.is_success
        assert execution_trace == ["post_10", "post_50"]
        assert any("扩展钩子提示一" in w for w in rep.warnings)

        loaded = Document(str(out_docx))
        full_txt = "\n".join(p.text for p in loaded.paragraphs)
        assert "HOOK_MARKER_ALPHA" in full_txt
        assert "HOOK_MARKER_BETA" in full_txt

        # Verify custom converter override & restoration of builtin converter
        def _custom_flowing(pre, _options, _ocr, **_kwargs):
            n_pages = len(pre.meta.selected_pages)
            d = Document()
            d.add_paragraph(f"CUSTOM_CONVERTER_PAGES={n_pages}")
            st = ConvertStats(total_pages=n_pages, converted_pages=n_pages)
            return d, st

        register_converter("flowing", _custom_flowing, label="Custom Flowing Test")
        out_custom = tmp_path / "custom_conv.docx"
        rep2 = run_conversion(pdf_path, out_custom, ConvertOptions(mode=ConvertMode.FLOWING))
        assert rep2.is_success
        txt2 = "\n".join(p.text for p in Document(str(out_custom)).paragraphs)
        assert "CUSTOM_CONVERTER_PAGES=1" in txt2
    finally:
        unregister_converter("flowing")
        unregister_postprocessor("alpha_hook")
        clear_custom_postprocessors()

    # Builtin flowing must be restored automatically
    assert any(e.mode == "flowing" and e.is_builtin for e in list_converters())
    assert callable(get_converter("flowing"))


def test_custom_ocr_provider_registry_routing() -> None:
    """Verify register_ocr_provider plugs a new offline OCR backend into resolve_ocr_backend."""

    class _FormulaOCRBackend(OCRBackend):
        name = "formula_offline"

        def is_available(self) -> bool:
            return True

        def unavailable_reason(self) -> str:
            return ""

        def available_languages(self) -> list[str]:
            return ["zh-Hans", "en-US"]

        def recognize(self, image, lang: str = "zh-Hans") -> OCRPageResult:
            return OCRPageResult(
                lines=[OCRLine(text="E = mc^2", bbox=(10.0, 10.0, 120.0, 36.0), confidence=0.99)],
                language=lang,
                image_width=200,
                image_height=80,
            )

    try:
        register_ocr_provider("formula_v1", lambda _opts: _FormulaOCRBackend(), description="Offline formula OCR")
        assert any(p.name == "formula_v1" for p in list_ocr_providers())

        resolved = resolve_ocr_backend(ConvertOptions(ocr_mode=OCRMode.AUTO, ocr_model="formula_v1"))
        assert resolved.name == "formula_offline"
        res = resolved.recognize(None)
        assert res.lines[0].text == "E = mc^2"
    finally:
        unregister_ocr_provider("formula_v1")
        assert not any(p.name == "formula_v1" for p in list_ocr_providers())
