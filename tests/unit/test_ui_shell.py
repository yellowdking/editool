"""Unit tests for InkFlow PDF desktop shell, history, settings, capture harness,
unified cold-start entrypoint, and packaging assets.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Sequence

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEventLoop, Qt, Signal
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

from inkflow_pdf.core.config import ConfigManager
from inkflow_pdf.core.history import HistoryStore
from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertMode,
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    DocKind,
    ErrorCode,
    FilePreflight,
    HistoryRecord,
    OCRMode,
    PresetId,
    QueueItemStatus,
)
from inkflow_pdf.ui.capture_harness import (
    CAPTURE_HEIGHT,
    CAPTURE_WIDTH,
    audit_layout_clipping,
    create_capture_sample_pdfs,
    run_capture,
)
from inkflow_pdf.ui.contracts import (
    CAPTURE_SCENES,
    PreviewKind,
    QueueTaskSpec,
    ThemeMode,
    ThemeTokens,
    WorkbenchProtocol,
)
from inkflow_pdf.ui.main_window import (
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    NAV_RAIL_WIDTH,
    MainWindow,
    PasswordUnlockDialog,
)
from inkflow_pdf.ui.pages.history_page import HistoryPage
from inkflow_pdf.ui.pages.settings_page import OcrStatusInfo, SettingsPage
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import ThemeManager

PROJECT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _process_until(predicate: Any, timeout_sec: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
    return bool(predicate())


class _StubWorkbench(QWidget):
    """Lightweight WorkbenchProtocol implementation for isolated shell unit tests."""

    start_requested = Signal(list)
    cancel_requested = Signal(str)
    preflight_requested = Signal(str, str, str)
    retry_ocr_requested = Signal(object)
    open_output_requested = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.added_paths: list[str] = []
        self.global_options: ConvertOptions = ConvertOptions()
        self.preflights: dict[str, FilePreflight] = {}
        self.progress_events: list[tuple[str, ConvertProgress]] = []
        self.done_reports: dict[str, ConvertReport] = {}
        self.applied_scenes: list[str] = []
        self.applied_themes: list[str] = []

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 24, 24, 24)
        self._scene_lbl = QLabel("Workbench Ready", self)
        self._scene_lbl.setProperty("role", "page-title")
        self._action_btn = QPushButton("开始转换", self)
        self._action_btn.setProperty("variant", "primary")
        lay.addWidget(self._scene_lbl)
        lay.addWidget(self._action_btn)
        lay.addStretch(1)

    def add_files(self, paths: Sequence[str]) -> list[str]:
        ids: list[str] = []
        for p in paths:
            if p not in self.added_paths:
                self.added_paths.append(p)
                item_id = f"stub-{len(self.added_paths)}"
                ids.append(item_id)
                self.preflight_requested.emit(item_id, p, "")
        return ids

    def set_global_options(self, options: ConvertOptions) -> None:
        self.global_options = options.copy()

    def get_global_options(self) -> ConvertOptions:
        return self.global_options.copy()

    def update_item_preflight(self, item_id: str, preflight: FilePreflight) -> None:
        self.preflights[item_id] = preflight

    def update_item_progress(self, item_id: str, progress: ConvertProgress) -> None:
        self.progress_events.append((item_id, progress))

    def update_item_done(self, item_id: str, report: ConvertReport) -> None:
        self.done_reports[item_id] = report

    def apply_capture_state(self, scene_id: str) -> None:
        self.applied_scenes.append(scene_id)
        self._scene_lbl.setText(f"Scene: {scene_id}")

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self.applied_themes.append(tokens.name)


class _FakeWorkerManager:
    """In-memory deterministic WorkerManager double for testing shell orchestration."""

    def __init__(self, max_workers: int = 1) -> None:
        self.max_workers = max_workers
        self.preflight_calls: list[tuple[str, str]] = []
        self.convert_calls: list[dict[str, Any]] = []
        self.cancelled_ids: list[str | None] = []
        self.shutdown_called = False

    def preflight(
        self,
        pdf_path: str | Path,
        password: str = "",
        full_scan: bool = False,
        timeout: float = 30.0,
    ) -> FilePreflight:
        p = str(pdf_path)
        self.preflight_calls.append((p, password))
        if "locked" in p and password != "secret123":
            return FilePreflight(
                file_path=p,
                doc_kind=DocKind.ENCRYPTED,
                error_code=(
                    ErrorCode.ERR_WRONG_PASSWORD
                    if password
                    else ErrorCode.ERR_PASSWORD_REQUIRED
                ),
                error_message="需要密码",
                is_encrypted=True,
                needs_password=True,
                password_accepted=False,
            )
        return FilePreflight(
            file_path=p,
            page_count=4,
            doc_kind=DocKind.NATIVE,
            error_code=ErrorCode.OK,
            native_pages=4,
            is_encrypted="locked" in p,
            needs_password=False,
            password_accepted=True,
        )

    def convert(
        self,
        task_id: str,
        pdf_path: str | Path,
        output_path: str | Path,
        options: ConvertOptions,
        *,
        password: str = "",
        page_analyses: Any = None,
        on_progress: Any = None,
        tmp_path: Any = None,
        timeout: Any = None,
    ) -> ConvertReport:
        self.convert_calls.append(
            {
                "task_id": task_id,
                "pdf_path": str(pdf_path),
                "output_path": str(output_path),
                "options": options.copy(),
                "password": password,
            }
        )
        if on_progress is not None:
            on_progress(
                ConvertProgress(
                    task_id=task_id,
                    current_page=2,
                    total_pages=4,
                    percent=50.0,
                    stage="converting",
                )
            )
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"fake-docx-bytes")
        return ConvertReport(
            task_id=task_id,
            source_path=str(pdf_path),
            output_path=str(out),
            status=QueueItemStatus.DONE,
            error_code=ErrorCode.OK,
            mode=options.mode,
            preset=options.preset,
            ocr_mode=options.ocr_mode,
            total_pages=4,
            converted_pages=4,
            ocr_pages=4 if options.ocr_mode == OCRMode.FORCE else 0,
            tables_detected=2,
            elapsed_sec=0.45,
            output_size_bytes=out.stat().st_size,
        )

    def cancel(self, task_id: str | None = None) -> bool:
        self.cancelled_ids.append(task_id)
        return True

    def cancel_all(self) -> None:
        self.cancelled_ids.append(None)

    def shutdown(self, timeout: float = 2.0) -> None:
        self.shutdown_called = True


# ---------------------------------------------------------------------------
# 1. Cold-Start Rule (Zero PySide6 on --worker / convert / --version)
# ---------------------------------------------------------------------------


def test_main_cold_start_dispatches_without_importing_pyside6() -> None:
    """Verify --version, convert --help, and --worker dispatch before importing PySide6."""
    py = sys.executable

    probe_version = (
        "import sys; "
        "from inkflow_pdf.main import main; "
        "rc = main(['--version']); "
        "assert rc == 0, rc; "
        "assert 'PySide6' not in sys.modules, 'PySide6 imported during --version!'"
    )
    res_ver = subprocess.run(
        [py, "-c", probe_version],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert res_ver.returncode == 0, f"STDOUT:\n{res_ver.stdout}\nSTDERR:\n{res_ver.stderr}"
    assert "EdiTool" in res_ver.stdout

    probe_cli = (
        "import sys; "
        "from inkflow_pdf.main import main; "
        "rc = main(['convert', '--help']); "
        "assert rc == 0, rc; "
        "assert 'PySide6' not in sys.modules, 'PySide6 imported during convert CLI!'"
    )
    res_cli = subprocess.run(
        [py, "-c", probe_cli],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert res_cli.returncode == 0, f"STDOUT:\n{res_cli.stdout}\nSTDERR:\n{res_cli.stderr}"

    probe_worker = (
        "import sys; "
        "from inkflow_pdf import worker_entry; "
        "called = []; "
        "worker_entry.run_worker = lambda: (called.append(True) or 0); "
        "from inkflow_pdf.main import main; "
        "rc = main(['--worker']); "
        "assert rc == 0 and called == [True]; "
        "assert 'PySide6' not in sys.modules, 'PySide6 imported during --worker!'"
    )
    res_worker = subprocess.run(
        [py, "-c", probe_worker],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert res_worker.returncode == 0, f"STDOUT:\n{res_worker.stdout}\nSTDERR:\n{res_worker.stderr}"


# ---------------------------------------------------------------------------
# 2. HistoryPage Tests
# ---------------------------------------------------------------------------


def test_history_page_search_filter_actions_and_clear(qapp: QApplication, tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "history.db")
    store.add(
        HistoryRecord(
            task_id="h1",
            source_path="C:/Docs/年度报告.pdf",
            output_path="C:/Docs/年度报告.docx",
            status=QueueItemStatus.DONE,
            mode=ConvertMode.FLOWING,
            preset=PresetId.GENERAL,
            total_pages=10,
            converted_pages=10,
            tables_detected=2,
            elapsed_sec=1.5,
            output_size_bytes=120_000,
        )
    )
    store.add(
        HistoryRecord(
            task_id="h2",
            source_path="C:/Docs/扫描合同.pdf",
            output_path="C:/Docs/扫描合同.docx",
            status=QueueItemStatus.PARTIAL,
            mode=ConvertMode.FLOWING,
            preset=PresetId.SCAN,
            total_pages=6,
            converted_pages=5,
            ocr_pages=5,
            elapsed_sec=4.2,
            warnings=["第 6 页已降级保留高清图像"],
        )
    )
    store.add(
        HistoryRecord(
            task_id="h3",
            source_path="C:/Docs/损坏文件.pdf",
            output_path="",
            status=QueueItemStatus.FAILED,
            error_code=ErrorCode.ERR_INVALID_PDF,
            error_message="文件已损坏",
        )
    )

    page = HistoryPage(history_store=store)
    page.resize(1100, 700)
    page.show()
    QCoreApplication.processEvents()

    assert len(page.records()) == 3
    assert not audit_layout_clipping(page, scene_label="history_full")

    # Status filter pills
    page.set_filter(status="done")
    assert [r.task_id for r in page.records()] == ["h1"]

    page.set_filter(status="partial")
    assert [r.task_id for r in page.records()] == ["h2"]

    page.set_filter(status="failed")
    assert [r.task_id for r in page.records()] == ["h3"]

    # Search filter
    page.set_filter(status="all", search="扫描合同")
    assert [r.task_id for r in page.records()] == ["h2"]

    # Signal verification
    opened: list[str] = []
    located: list[str] = []
    reimported: list[str] = []
    page.open_word_requested.connect(opened.append)
    page.locate_file_requested.connect(located.append)
    page.reimport_requested.connect(reimported.append)

    card = page._row_cards[0]
    card._open_btn.click()
    card._locate_btn.click()
    card._reimport_btn.click()
    assert opened == ["C:/Docs/扫描合同.docx"]
    assert located == ["C:/Docs/扫描合同.docx"]
    assert reimported == ["C:/Docs/扫描合同.pdf"]

    # Theme switch + clear history -> empty state
    page.apply_theme(ThemeMode.DARK)
    removed = page.clear_history(confirm=False)
    assert removed == 3
    assert len(page.records()) == 0
    assert page._stack.currentWidget() is page._empty_state

    page.close()


# ---------------------------------------------------------------------------
# 3. SettingsPage Tests
# ---------------------------------------------------------------------------


def test_settings_page_persistence_workers_and_ocr_card(qapp: QApplication, tmp_path: Path) -> None:
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    page = SettingsPage(config_manager=cfg_mgr, probe_ocr_on_init=False)
    page.resize(1100, 720)
    page.show()
    QCoreApplication.processEvents()

    # Check OCR status ready vs missing guidance
    page.refresh_ocr_status(
        OcrStatusInfo(available=True, has_chinese=True, languages=["zh-Hans-CN", "en-US"])
    )
    assert page._ocr_badge.tone == "ok"
    assert "zh-Hans-CN" in page._ocr_langs_lbl.text()

    page.refresh_ocr_status(OcrStatusInfo(available=False, has_chinese=False, languages=[]))
    assert page._ocr_badge.tone == "warn"
    assert "语言和区域" in page._ocr_banner._message_label.text()

    # Concurrency toggle 1 -> 2 shows prominent memory warning and saves config
    worker_events: list[int] = []
    theme_events: list[ThemeMode] = []
    page.max_workers_changed.connect(worker_events.append)
    page.theme_mode_changed.connect(theme_events.append)

    page._workers_segment.set_current_key("2", emit=True)
    assert worker_events == [2]
    assert page._worker_mem_banner.property("tone") == "warn"
    assert ConfigManager(tmp_path / "config.json").load().max_workers == 2

    # Theme & default options persistence
    page._theme_segment.set_current_key("dark", emit=True)
    assert theme_events == [ThemeMode.DARK]
    page._mode_segment.set_current_key(ConvertMode.EXACT.value, emit=True)
    page._out_mode_segment.set_current_key("custom", emit=True)
    page._out_dir_edit.setText(str(tmp_path / "out"))
    page._save_from_controls()

    reloaded = ConfigManager(tmp_path / "config.json").load()
    assert reloaded.theme == "dark"
    assert reloaded.last_mode == ConvertMode.EXACT
    assert reloaded.use_source_dir is False
    assert reloaded.default_output_dir == str(tmp_path / "out")

    page.apply_theme(ThemeMode.DARK)
    QCoreApplication.processEvents()
    assert not audit_layout_clipping(page, scene_label="settings_dark")

    page.close()


# ---------------------------------------------------------------------------
# 4. MainWindow Shell & Workflow Orchestration Tests
# ---------------------------------------------------------------------------


def test_main_window_navigation_theme_orchestration_and_shutdown(
    qapp: QApplication, tmp_path: Path
) -> None:
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    hist_store = HistoryStore(tmp_path / "history.db")
    theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    theme_mgr.apply_to_app(qapp)

    fake_wm = _FakeWorkerManager(max_workers=1)
    stub_wb = _StubWorkbench()
    assert isinstance(stub_wb, WorkbenchProtocol)

    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        worker_manager=fake_wm,  # type: ignore[arg-type]
        preview_service=PreviewService(),
        workbench_page=stub_wb,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    win.show()
    QCoreApplication.processEvents()

    # Window brand title, geometry & nav rail invariants
    assert "EdiTool" in win.windowTitle()
    assert "本地离线 PDF 转 Word 工作台" in win.windowTitle()
    assert win.width() == DEFAULT_WINDOW_WIDTH
    assert win.height() == DEFAULT_WINDOW_HEIGHT
    assert win.minimumWidth() == MIN_WINDOW_WIDTH
    assert win.minimumHeight() == MIN_WINDOW_HEIGHT
    assert win._nav_rail.width() == NAV_RAIL_WIDTH

    # Page navigation
    for key in ("workbench", "history", "settings", "workbench"):
        win.set_current_page(key)
        assert win.current_page_key() == key

    # Quick theme toggle syncs ThemeManager, Workbench, History, Settings
    win.toggle_theme()
    assert theme_mgr.is_dark is True
    assert stub_wb.applied_themes[-1] == "dark"
    win.toggle_theme()
    assert theme_mgr.is_dark is False

    # Enqueue files -> triggers async preflight
    pdf_a = tmp_path / "doc_a.pdf"
    pdf_b = tmp_path / "doc_b_locked.pdf"
    pdf_a.write_bytes(b"%PDF-1.4\n%%EOF\n")
    pdf_b.write_bytes(b"%PDF-1.4\n%%EOF\n")

    ids = win.add_files([str(pdf_a), str(pdf_b)])
    assert len(ids) == 2
    assert _process_until(lambda: len(stub_wb.preflights) == 2)
    assert stub_wb.preflights[ids[0]].is_ok is True
    assert stub_wb.preflights[ids[1]].needs_password is True

    # Password unlock dialog smoke instantiation
    dlg = PasswordUnlockDialog("doc_b_locked.pdf", error_hint="密码错误")
    assert dlg.apply_to_batch() is True
    dlg._pw_edit.setText("secret123")
    assert dlg.password() == "secret123"
    dlg.close()

    # Start conversion with distinct per-file page_range scopes (isolation check)
    out_dir = tmp_path / "converted"
    spec_a = QueueTaskSpec(
        item_id=ids[0],
        file_path=str(pdf_a),
        output_dir=str(out_dir),
        page_range="1-2",
        selected_pages=[1, 2],
    )
    spec_b = QueueTaskSpec(
        item_id=ids[1],
        file_path=str(pdf_b),
        output_dir=str(out_dir),
        page_range="3-4",
        selected_pages=[3, 4],
        password="secret123",
    )
    stub_wb.start_requested.emit([spec_a, spec_b])
    assert _process_until(lambda: len(stub_wb.done_reports) == 2)

    # Verify per-file ConvertOptions isolation & password delivery
    assert len(fake_wm.convert_calls) == 2
    by_id = {c["task_id"]: c for c in fake_wm.convert_calls}
    assert by_id[ids[0]]["options"].page_range == "1-2"
    assert by_id[ids[0]]["password"] == ""
    assert by_id[ids[1]]["options"].page_range == "3-4"
    assert by_id[ids[1]]["password"] == "secret123"

    # Verify HistoryStore persistence (2 records, zero passwords persisted)
    assert hist_store.count() == 2
    raw_db = (tmp_path / "history.db").read_bytes()
    assert b"secret123" not in raw_db

    # Force OCR retry creates non-overwriting output with OCRMode.FORCE
    stub_wb.retry_ocr_requested.emit(spec_a)
    assert _process_until(lambda: len(fake_wm.convert_calls) == 3)
    retry_call = fake_wm.convert_calls[-1]
    assert retry_call["options"].ocr_mode == OCRMode.FORCE
    assert retry_call["options"].conflict_policy == ConflictPolicy.AUTO_RENAME
    assert Path(retry_call["output_path"]).name == "doc_a (1).docx"

    # Cancel forwards cleanly
    stub_wb.cancel_requested.emit("")
    assert None in fake_wm.cancelled_ids

    # Closing cleans up WorkerManager & scrubs memory passwords
    win.close()
    assert fake_wm.shutdown_called is True
    assert win._item_passwords == {}
    assert win._batch_passwords == []


# ---------------------------------------------------------------------------
# 5. Capture Harness Sample PDFs & 12-PNG Generation
# ---------------------------------------------------------------------------


def test_capture_harness_renders_real_pdfs_and_12_pngs(qapp: QApplication, tmp_path: Path) -> None:
    samples = create_capture_sample_pdfs(tmp_path / "pdfs")
    assert set(samples.keys()) == {"report", "paper", "scan"}

    ps = PreviewService()
    try:
        img = ps.render_page_sync(samples["report"], 0, kind=PreviewKind.QUEUE_THUMB)
        assert not img.isNull()
        assert max(img.width(), img.height()) <= 120
    finally:
        ps.shutdown()

    capture_out = tmp_path / "captures"
    summary = run_capture(capture_out, app=qapp, workbench_page=_StubWorkbench())
    assert summary.ok, f"Capture failed or clipped: {summary.clipping_issues}"
    assert len(summary.generated_files) == 2 * len(CAPTURE_SCENES) == 12
    for theme in ("light", "dark"):
        for scene in CAPTURE_SCENES:
            png = capture_out / f"{theme}_{scene}.png"
            assert png.is_file() and png.stat().st_size > 4_000


# ---------------------------------------------------------------------------
# 6. Packaging, CI, and Documentation Contract Checks
# ---------------------------------------------------------------------------


def test_packaging_and_ci_assets_exist_with_required_guards() -> None:
    spec_path = PROJECT_ROOT / "packaging" / "inkflow.spec"
    build_ps1 = PROJECT_ROOT / "packaging" / "build.ps1"
    ci_yml = PROJECT_ROOT / ".github" / "workflows" / "ci-release.yml"
    readme = PROJECT_ROOT / "README.md"

    for p in (spec_path, build_ps1, ci_yml, readme):
        assert p.is_file(), f"Missing required deliverable: {p}"

    spec_text = spec_path.read_text(encoding="utf-8")
    assert 'name="EdiTool"' in spec_text
    assert "pdfium.dll" in spec_text
    assert "opencv_videoio_ffmpeg" in spec_text
    assert "winrt" in spec_text
    assert "console=False" in spec_text
    assert "QtWebEngine" in spec_text

    ps1_text = build_ps1.read_text(encoding="utf-8")
    assert "EdiTool.exe" in ps1_text
    assert "EdiTool-win64-portable.zip" in ps1_text
    assert "SHA256SUMS.txt" in ps1_text
    assert "120" in ps1_text
    assert "pdfium.dll" in ps1_text
    assert "opencv_videoio_ffmpeg" in ps1_text

    readme_text = readme.read_text(encoding="utf-8")
    assert "EdiTool" in readme_text

    ci_text = ci_yml.read_text(encoding="utf-8")
    assert "windows-latest" in ci_text
    assert "--smoke-test" in ci_text
    assert "build.ps1" in ci_text
