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

from inkflow_pdf.core.config import AppConfig, ConfigManager
from inkflow_pdf.core.fs_utils import (
    PORTABLE_DATA_DIR_NAME,
    PORTABLE_FLAG_NAME,
    SingleInstanceLock,
    can_enable_portable_mode,
    drain_ipc_inbox,
    enqueue_ipc_paths,
    get_app_data_dir,
    get_exe_dir,
    is_portable_mode,
    set_portable_mode,
)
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
    PageAnalysis,
    PageType,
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
    open_source_requested = Signal(str)
    items_removed = Signal(list)
    toast_requested = Signal(str, str)
    after_convert_action_changed = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.added_paths: list[str] = []
        self.global_options: ConvertOptions = ConvertOptions()
        self.preflights: dict[str, FilePreflight] = {}
        self.progress_events: list[tuple[str, ConvertProgress]] = []
        self.done_reports: dict[str, ConvertReport] = {}
        self.applied_scenes: list[str] = []
        self.applied_themes: list[str] = []
        self.item_passwords: dict[str, str] = {}
        self.after_convert_action: str = "none"
        self.prompt_files_count: int = 0
        self.prompt_folder_count: int = 0
        self.start_shortcut_count: int = 0
        self.stop_shortcut_count: int = 0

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

    def set_item_password(self, item_id: str, password: str) -> None:
        self.item_passwords[item_id] = password

    def set_after_convert_action(self, action: str) -> None:
        self.after_convert_action = action

    def prompt_add_files(self) -> None:
        self.prompt_files_count += 1

    def prompt_add_folder(self) -> None:
        self.prompt_folder_count += 1

    def request_start_conversion(self) -> None:
        self.start_shortcut_count += 1

    def request_stop_conversion(self) -> None:
        self.stop_shortcut_count += 1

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
            is_full_scan=False,
            page_analyses=[
                PageAnalysis(page_index=0, page_type=PageType.NATIVE, visible_chars=180),
                PageAnalysis(page_index=1, page_type=PageType.NATIVE, visible_chars=210),
            ],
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
                "page_analyses": page_analyses,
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

    # Check OCR status ready (banner hidden, pure Chinese language labels) vs missing guidance
    page.refresh_ocr_status(
        OcrStatusInfo(available=True, has_chinese=True, languages=["zh-Hans-CN", "en-US"])
    )
    assert page._ocr_badge.tone == "ok"
    assert page._ocr_badge.text() == "已就绪"
    assert page._ocr_langs_lbl.text() == "简体中文、英语"
    assert "zh-Hans-CN" not in page._ocr_langs_lbl.text()
    assert page._ocr_banner.isVisibleTo(page) is False

    page.refresh_ocr_status(
        OcrStatusInfo(available=True, has_chinese=False, languages=["en-US"])
    )
    assert page._ocr_badge.tone == "warn"
    assert page._ocr_badge.text() == "缺少中文包"
    assert page._ocr_banner.isVisibleTo(page) is True
    assert page._ocr_banner._action_btn.text() == ("语言设置" if sys.platform == "win32" else "")

    page.refresh_ocr_status(OcrStatusInfo(available=False, has_chinese=False, languages=[]))
    assert page._ocr_badge.tone == "warn"
    assert page._ocr_badge.text() == "不可用"
    assert page._ocr_banner.isVisibleTo(page) is True

    # Concurrency toggle 1 -> 2 saves config cleanly without verbose lecture banner
    worker_events: list[int] = []
    theme_events: list[ThemeMode] = []
    page.max_workers_changed.connect(worker_events.append)
    page.theme_mode_changed.connect(theme_events.append)

    page._workers_segment.set_current_key("2", emit=True)
    assert worker_events == [2]
    assert not hasattr(page, "_worker_mem_banner")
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
    assert win.windowTitle() == "EdiTool"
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
    assert dlg._pw_edit.placeholderText() == "输入打开密码"
    assert dlg._batch_chk.text() == "应用到同批加密文件"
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
    assert (
        "EdiTool-windows-x64.zip" in ps1_text
        or "EdiTool-win64-portable.zip" in ps1_text
    )
    assert "SHA256SUMS.txt" in ps1_text
    assert "100" in ps1_text or "120" in ps1_text
    assert "opencv_videoio_ffmpeg" in ps1_text

    readme_text = readme.read_text(encoding="utf-8")
    assert "EdiTool" in readme_text

    ci_text = ci_yml.read_text(encoding="utf-8")
    assert "windows-latest" in ci_text
    assert "--smoke-test" in ci_text
    assert "build.ps1" in ci_text


# ---------------------------------------------------------------------------
# 7. V1.1 Portable Mode (portable.flag), Read-Only Fallback & Settings Toggle
# ---------------------------------------------------------------------------


def test_portable_flag_routing_config_migration_and_readonly_fallback(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inkflow_pdf.core import fs_utils

    exe_dir = tmp_path / "usb_app"
    exe_dir.mkdir(parents=True)
    fake_exe = exe_dir / "EdiTool.exe"
    fake_exe.write_bytes(b"MZ")
    fake_meipass = tmp_path / "_MEI_should_never_be_used"
    fake_meipass.mkdir()
    other_cwd = tmp_path / "other_cwd"
    other_cwd.mkdir()

    local_appdata = tmp_path / "local_appdata"
    local_appdata.mkdir()

    # Verify get_exe_dir() strictly resolves sys.executable parent when frozen
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)
    monkeypatch.chdir(other_cwd)
    assert get_exe_dir() == exe_dir.resolve()

    # Priority 1 & 2: explicit override & env vars still supersede portable.flag
    (exe_dir / PORTABLE_FLAG_NAME).write_text("1", encoding="utf-8")
    env_override = tmp_path / "env_isolated"
    monkeypatch.setenv("EDITOOL_DATA_DIR", str(env_override))
    assert get_app_data_dir() == env_override
    monkeypatch.delenv("EDITOOL_DATA_DIR", raising=False)
    monkeypatch.delenv("INKFLOW_DATA_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    if sys.platform == "darwin":
        monkeypatch.setenv("HOME", str(local_appdata))
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: local_appdata))
    (exe_dir / PORTABLE_FLAG_NAME).unlink()

    # Standard local mode by default
    assert is_portable_mode() is False
    assert can_enable_portable_mode() is True
    std_dir = get_app_data_dir()
    expected_std_dir = (
        (local_appdata / "Library" / "Application Support" / "EdiTool")
        if sys.platform == "darwin"
        else (local_appdata / "EdiTool")
    )
    assert std_dir == expected_std_dir

    # Seed custom config in standard local dir, then switch to portable mode
    local_cfg_mgr = ConfigManager(std_dir / "config.json")
    local_cfg_mgr.update(theme="dark", after_convert_action="open_word_single")

    ok, target_dir, msg = set_portable_mode(True)
    assert ok is True
    assert target_dir == exe_dir / PORTABLE_DATA_DIR_NAME
    assert (exe_dir / PORTABLE_FLAG_NAME).is_file()
    assert is_portable_mode() is True
    assert get_app_data_dir() == exe_dir / PORTABLE_DATA_DIR_NAME
    assert "便携" in msg

    # Verify config.json was smoothly migrated to EdiTool_Data
    migrated_cfg = ConfigManager(target_dir / "config.json").load()
    assert migrated_cfg.theme == "dark"
    assert migrated_cfg.after_convert_action == "open_word_single"

    # SettingsPage badge & toggle button sync
    page = SettingsPage(
        config_manager=ConfigManager(target_dir / "config.json"),
        probe_ocr_on_init=False,
    )
    assert page._portable_badge.text() == "便携模式"
    assert page._portable_toggle_btn.text() == "切回本地模式"

    # Toggle back to standard local mode via SettingsPage
    ok_off, back_dir, _ = page.toggle_portable_mode()
    assert ok_off is True
    assert back_dir == std_dir
    assert not (exe_dir / PORTABLE_FLAG_NAME).exists()
    assert is_portable_mode() is False
    assert page._portable_badge.text() == "本地模式"
    assert page._portable_toggle_btn.text() == "开启便携模式"

    # Simulate read-only directory: enabling portable mode fails gracefully & existing flag degrades safely
    (exe_dir / PORTABLE_FLAG_NAME).write_text("readonly", encoding="utf-8")
    monkeypatch.setattr(fs_utils, "_probe_dir_writable", lambda _p: False)
    assert is_portable_mode() is False
    assert can_enable_portable_mode() is False
    assert get_app_data_dir() == std_dir  # safe fallback to %LOCALAPPDATA%\EdiTool!

    toasts: list[tuple[str, str]] = []
    page.toast_requested.connect(lambda m, t: toasts.append((m, t)))
    ok_ro, ro_dir, ro_msg = page.apply_portable_mode(True)
    assert ok_ro is False
    assert ro_dir == std_dir
    assert "不可写" in ro_msg
    assert page._portable_banner.isVisibleTo(page) is True
    assert toasts and toasts[-1][1] == "warn"
    page.close()


# ---------------------------------------------------------------------------
# 8. Single-Instance IPC Inbox, -dash.pdf Args, Folder Drop & Amphibious CLI
# ---------------------------------------------------------------------------


def test_gui_args_dash_pdf_folder_and_amphibious_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inkflow_pdf import main as app_main

    dash_pdf = tmp_path / "-2026合同报表.pdf"
    dash_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    dash_dir = tmp_path / "-待转换目录"
    dash_dir.mkdir()

    monkeypatch.chdir(tmp_path)
    parsed = app_main._parse_gui_args(["-2026合同报表.pdf", "-待转换目录"])
    assert parsed.smoke_test is False
    assert parsed.files == ["-2026合同报表.pdf", "-待转换目录"]

    # Unknown non-existent flag still raises SystemExit(2)
    with pytest.raises(SystemExit) as exc_info:
        app_main._parse_gui_args(["--nonexistent-flag-xyz"])
    assert exc_info.value.code == 2

    # Amphibious CLI stream guard: piped stdout must NEVER be overwritten
    import io

    pipe_buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", pipe_buf)
    app_main._ensure_std_streams(attach_console=True)
    assert sys.stdout is pipe_buf

    # Headless --help returns 0 without importing PySide6
    res_help = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from inkflow_pdf.main import main; "
            "rc = main(['--help']); assert rc == 0; assert 'PySide6' not in sys.modules",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert res_help.returncode == 0
    assert "EdiTool" in res_help.stdout


def test_single_instance_ipc_inbox_enqueues_files_and_folders(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inkflow_pdf import main as app_main

    appdata = tmp_path / "ipc_appdata"
    monkeypatch.setenv("EDITOOL_DATA_DIR", str(appdata))

    direct_pdf = tmp_path / "-直接拖入.pdf"
    direct_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    drop_folder = tmp_path / "批量目录"
    nested = drop_folder / "sub"
    nested.mkdir(parents=True)
    nested_pdf = nested / "嵌套公文.pdf"
    nested_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    (nested / "ignore.txt").write_text("skip", encoding="utf-8")

    stub_wb = _StubWorkbench()
    fake_wm = _FakeWorkerManager()
    win = MainWindow(
        config_manager=ConfigManager(appdata / "config.json"),
        history_store=HistoryStore(appdata / "history.db"),
        worker_manager=fake_wm,  # type: ignore[arg-type]
        preview_service=PreviewService(),
        workbench_page=stub_wb,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    win.set_current_page("settings")
    win.show()
    QCoreApplication.processEvents()

    # Deliver paths via atomic IPC inbox -> MainWindow watcher/timer wakes, switches to workbench & expands folder
    req_file = enqueue_ipc_paths([str(direct_pdf), str(drop_folder)])
    assert req_file.suffix == ".json"
    assert _process_until(lambda: len(stub_wb.added_paths) == 2, timeout_sec=3.0)
    assert win.current_page_key() == "workbench"
    added_names = {Path(p).name for p in stub_wb.added_paths}
    assert added_names == {"-直接拖入.pdf", "嵌套公文.pdf"}
    assert drain_ipc_inbox() == ([], False)

    # Verify duplicate _run_interactive_gui behavior when lock is already held:
    # 1) offscreen + no files -> returns exit code 2
    # 2) with files/folders -> enqueues into ipc_inbox and returns 0 (zero modal dialog)
    class _HeldLock:
        def acquire(self) -> bool:
            return False

        def release(self) -> None:
            pass

    monkeypatch.setattr("inkflow_pdf.core.fs_utils.SingleInstanceLock", _HeldLock)
    rc_no_args = app_main._run_interactive_gui(qapp, [])
    assert rc_no_args == 2

    other_pdf = tmp_path / "二次双击.pdf"
    other_pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
    rc_with_file = app_main._run_interactive_gui(qapp, [str(other_pdf)])
    assert rc_with_file == 0
    assert _process_until(lambda: len(stub_wb.added_paths) == 3, timeout_sec=3.0)
    assert Path(stub_wb.added_paths[-1]).name == "二次双击.pdf"

    win.close()


# ---------------------------------------------------------------------------
# 9. Three-State after_convert_action, Shortcuts, Password Scrub & 960x640 Gate
# ---------------------------------------------------------------------------


def test_after_convert_action_three_state_and_legacy_compat(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inkflow_pdf.ui import main_window as mw_mod

    # 1. Bidirectional compatibility with legacy open_output_after_convert
    legacy_migrated = AppConfig.from_dict({"open_output_after_convert": True})
    assert legacy_migrated.after_convert_action == "open_dir"
    assert legacy_migrated.open_output_after_convert is True

    word_single = AppConfig(after_convert_action="open_word_single")
    assert word_single.open_output_after_convert is True
    reloaded = AppConfig.from_dict(word_single.to_dict())
    assert reloaded.after_convert_action == "open_word_single"

    word_single.open_output_after_convert = False
    assert word_single.after_convert_action == "none"
    word_single.open_output_after_convert = True
    assert word_single.after_convert_action == "open_dir"

    # 2. MainWindow batch completion action dispatch
    opened_files: list[str] = []
    revealed_dirs: list[str] = []
    monkeypatch.setattr(mw_mod, "open_file_in_os", lambda p: (opened_files.append(str(p)) or True))
    monkeypatch.setattr(
        mw_mod, "reveal_in_explorer", lambda p: (revealed_dirs.append(str(p)) or True)
    )

    cfg_mgr = ConfigManager(tmp_path / "config.json")
    stub_wb = _StubWorkbench()
    fake_wm = _FakeWorkerManager()
    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=HistoryStore(tmp_path / "history.db"),
        worker_manager=fake_wm,  # type: ignore[arg-type]
        preview_service=PreviewService(),
        workbench_page=stub_wb,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )

    # Sync between Workbench signal -> ConfigManager -> SettingsPage
    stub_wb.after_convert_action_changed.emit("open_word_single")
    assert cfg_mgr.config.after_convert_action == "open_word_single"
    assert win.settings_page._after_action_combo.currentData() == "open_word_single"

    # Single-file success with open_word_single -> opens Word directly
    win._on_batch_done(1, 0, 0, "C:/Out/single.docx")
    assert opened_files == ["C:/Out/single.docx"]
    assert revealed_dirs == []

    # Multi-file batch with open_word_single -> degrades to reveal_in_explorer (no 20 Word popups!)
    opened_files.clear()
    win._on_batch_done(3, 0, 0, "C:/Out/batch_first.docx")
    assert opened_files == []
    assert revealed_dirs == ["C:/Out/batch_first.docx"]

    # open_dir -> always reveals directory even for single file
    revealed_dirs.clear()
    win.settings_page._after_action_combo.setCurrentIndex(
        win.settings_page._after_action_combo.findData("open_dir")
    )
    assert stub_wb.after_convert_action == "open_dir"
    win._on_batch_done(1, 0, 0, "C:/Out/single.docx")
    assert opened_files == []
    assert revealed_dirs == ["C:/Out/single.docx"]

    win.close()


def test_global_shortcuts_password_scrub_and_preflight_analyses_passthrough(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOOL_DATA_DIR", str(tmp_path / "appdata"))
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    hist_store = HistoryStore(tmp_path / "history.db")
    stub_wb = _StubWorkbench()
    fake_wm = _FakeWorkerManager()

    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        worker_manager=fake_wm,  # type: ignore[arg-type]
        preview_service=PreviewService(),
        workbench_page=stub_wb,
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    win.show()
    QCoreApplication.processEvents()

    # Global shortcuts: Ctrl+O, Ctrl+Shift+O, Ctrl+Return (cross-tab), Esc, History Ctrl+F
    win._shortcuts["add_files"].activated.emit()
    win._shortcuts["add_folder"].activated.emit()
    win.set_current_page("settings")
    win._shortcuts["start_return"].activated.emit()
    assert stub_wb.prompt_files_count == 1
    assert stub_wb.prompt_folder_count == 1
    assert stub_wb.start_shortcut_count == 1
    assert win.current_page_key() == "workbench"

    # Esc only triggers stop while converting
    win._shortcuts["stop_escape"].activated.emit()
    assert stub_wb.stop_shortcut_count == 0
    win._is_converting = True
    win._shortcuts["stop_escape"].activated.emit()
    assert stub_wb.stop_shortcut_count == 1
    assert None in fake_wm.cancelled_ids
    win._is_converting = False

    # History Ctrl+F focuses search box
    win.set_current_page("history")
    win.history_page._search_input.setText("合同")
    win._shortcuts["history_search"].activated.emit()
    assert win.history_page._search_input.selectedText() == "合同"

    # Wrong password clears stale credentials; removing item scrubs all memory caches
    pdf_ok = tmp_path / "normal.pdf"
    pdf_locked = tmp_path / "locked_doc.pdf"
    pdf_ok.write_bytes(b"%PDF-1.4\n%%EOF\n")
    pdf_locked.write_bytes(b"%PDF-1.4\n%%EOF\n")

    ids = win.add_files([str(pdf_ok), str(pdf_locked)])
    assert _process_until(lambda: len(stub_wb.preflights) == 2)

    # Trigger wrong password -> clears cached password on both MainWindow & Workbench
    win._batch_passwords.append("wrong_pw")
    win._on_preflight_requested(ids[1], str(pdf_locked), "wrong_pw")
    assert _process_until(
        lambda: stub_wb.preflights[ids[1]].error_code == ErrorCode.ERR_WRONG_PASSWORD
    )
    assert ids[1] not in win._item_passwords
    assert "wrong_pw" not in win._batch_passwords
    assert stub_wb.item_passwords.get(ids[1]) == ""

    # Unlock with valid password, then remove locked item -> memory passwords scrubbed to empty
    win._batch_passwords.append("secret123")
    win._on_preflight_requested(ids[1], str(pdf_locked), "secret123")
    assert _process_until(lambda: stub_wb.preflights[ids[1]].password_accepted is True)
    assert win._item_passwords[ids[1]] == "secret123"

    stub_wb.items_removed.emit([ids[1]])
    assert ids[1] not in win._item_passwords
    assert ids[1] not in win._locked_items
    assert ids[1] not in win._preflight_cache
    assert win._batch_passwords == []

    # Verify non-full-scan preflight page_analyses are forwarded to WorkerManager.convert()
    spec_ok = QueueTaskSpec(
        item_id=ids[0],
        file_path=str(pdf_ok),
        output_dir=str(tmp_path / "out"),
    )
    stub_wb.start_requested.emit([spec_ok])
    assert _process_until(lambda: ids[0] in stub_wb.done_reports)
    assert fake_wm.convert_calls[-1]["page_analyses"] is not None
    assert len(fake_wm.convert_calls[-1]["page_analyses"]) == 2

    win.close()

    # Verify HistoryStore deterministically closes SQLite handles (immediate unlink without gc)
    import shutil

    isolated_db_dir = tmp_path / "strict_sqlite_close"
    isolated_db_dir.mkdir()
    temp_store = HistoryStore(isolated_db_dir / "history.db")
    temp_store.add(HistoryRecord(task_id="z1", source_path="a.pdf", output_path="a.docx"))
    assert temp_store.count() == 1
    shutil.rmtree(isolated_db_dir)
    assert not isolated_db_dir.exists()


def test_min_window_960x640_dual_theme_zero_clipping(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EDITOOL_DATA_DIR", str(tmp_path / "min_appdata"))
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    hist_store = HistoryStore(tmp_path / "history.db")
    hist_store.add(
        HistoryRecord(
            task_id="m1",
            source_path="C:/Docs/超长文件名公文排版与跨页表格压力测试样本_2026.pdf",
            output_path="C:/Docs/超长文件名公文排版与跨页表格压力测试样本_2026.docx",
            status=QueueItemStatus.DONE,
            total_pages=24,
            converted_pages=24,
            elapsed_sec=2.1,
            output_size_bytes=256_000,
        )
    )
    theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    theme_mgr.apply_to_app(qapp)

    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        worker_manager=_FakeWorkerManager(),  # type: ignore[arg-type]
        preview_service=PreviewService(),
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    win.resize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
    win.show()
    QCoreApplication.processEvents()

    try:
        for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
            theme_mgr.set_theme(mode, force_emit=True)
            QCoreApplication.processEvents()
            for page_key in ("workbench", "history", "settings"):
                win.set_current_page(page_key)
                if page_key == "settings":
                    win.settings_page._portable_banner.set_banner(
                        "便携模式提示横幅零裁切校验", tone="info"
                    )
                    win.settings_page._portable_banner.setVisible(True)
                QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 30)
                issues = audit_layout_clipping(
                    win, scene_label=f"min960x640_{mode.value}_{page_key}"
                )
                assert not issues, f"960x640 clipping detected: {issues}"
    finally:
        win.close()


def test_settings_page_cards_parenting_zero_overlap_solid_scroll_and_no_native_children(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for v1.1.1 OCR card bottom ghost bug on Windows native Qt6.

    Verifies:
    1. All 5 SettingsPage CardFrame instances are parented directly under
       ``_cards_container`` inside the QScrollArea (never ``SettingsPage`` itself).
    2. Pairwise card ``geometry()`` strictly has zero overlap and monotonic Y order
       across 1200x760 and 960x640, Light and Dark themes, and OCR ready/missing states.
    3. Scrolling to top, mid, and bottom keeps all cards strictly within container bounds.
    4. QScrollArea viewport and host use opaque solid ``bg_canvas`` (never transparent)
       to prevent Windows native scroll-blit ghosting.
    5. Zero child widgets inside MainWindow/SettingsPage acquire ``WA_NativeWindow``
       (preventing stranded Win32 child HWNDs).
    """
    from inkflow_pdf.ui.theme import DARK_TOKENS, LIGHT_TOKENS, build_stylesheet
    from inkflow_pdf.ui.widgets.common import CardFrame

    monkeypatch.setenv("EDITOOL_DATA_DIR", str(tmp_path / "settings_ghost_appdata"))
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    hist_store = HistoryStore(tmp_path / "history.db")
    theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    theme_mgr.apply_to_app(qapp)

    # Verify QSS uses solid bg_canvas for QScrollArea, viewport & scroll contents in both themes
    for tok in (LIGHT_TOKENS, DARK_TOKENS):
        qss = build_stylesheet(tok)
        assert f"QScrollArea {{\n    background-color: {tok.bg_canvas};" in qss
        assert (
            f"QScrollArea > QWidget#qt_scrollarea_viewport,\n"
            f"QScrollArea > QWidget > QWidget {{\n    background-color: {tok.bg_canvas};"
        ) in qss

    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        worker_manager=_FakeWorkerManager(),  # type: ignore[arg-type]
        preview_service=PreviewService(),
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    win.set_current_page("settings")
    win.show()
    QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 30)

    try:
        sp = win.settings_page
        sc = sp._scroll
        host = sp._scroll_host
        container = sp._cards_container

        # Solid styled background enabled on viewport and host (zero transparent blit ghosting)
        assert sc.viewport().testAttribute(Qt.WidgetAttribute.WA_StyledBackground) is True
        assert host.testAttribute(Qt.WidgetAttribute.WA_StyledBackground) is True
        assert host.autoFillBackground() is True
        assert sc.widget() is host
        assert container.parentWidget() is host

        # All 5 CardFrames must be direct children of container (never SettingsPage)
        found_cards = sp.findChildren(CardFrame)
        assert len(found_cards) == 5
        assert len(sp._cards) == 5
        for card in found_cards:
            assert card.parentWidget() is container
            assert card.parentWidget() is not sp
            assert card.parentWidget() is not sc

        # Zero child widgets may acquire WA_NativeWindow
        native_children = [
            f"{type(w).__name__}({w.objectName()})"
            for w in win.findChildren(QWidget)
            if w.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        ]
        assert native_children == [], f"Unexpected WA_NativeWindow child widgets: {native_children}"

        # Check Light & Dark x 1200x760 & 960x640 x OCR providers & states x scroll top/mid/bot
        sb = sc.verticalScrollBar()
        for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
            theme_mgr.set_theme(mode, force_emit=True)
            for prov in ("auto", "official", "ocr_hub", "local"):
                sp._ocr_provider_segment.set_current_key(prov, emit=True)
                for ocr_info in (
                    OcrStatusInfo(available=True, has_chinese=True, languages=["zh-Hans-CN"]),
                    OcrStatusInfo(available=False, has_chinese=False, languages=[]),
                ):
                    sp.refresh_ocr_status(ocr_info)
                    for width, height in (
                        (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT),
                        (MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
                    ):
                        win.resize(width, height)
                        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 30)
                        vmax = sb.maximum()
                        if height <= MIN_WINDOW_HEIGHT:
                            assert vmax > 0, (
                                f"SettingsPage should be scrollable at {width}x{height} ({prov})"
                            )
                        else:
                            assert vmax >= 0
                        for sval in sorted({0, vmax // 2, vmax}):
                            sb.setValue(sval)
                            QCoreApplication.processEvents(
                                QEventLoop.ProcessEventsFlag.AllEvents, 20
                            )
                            c_rect = container.rect()
                            geoms = [c.geometry() for c in sp._cards]
                            for idx, g in enumerate(geoms):
                                assert g.width() > 0 and g.height() > 0
                                assert g.left() >= c_rect.left() and g.right() <= c_rect.right()
                                assert g.top() >= c_rect.top() and g.bottom() <= c_rect.bottom()
                                if idx > 0:
                                    assert geoms[idx - 1].bottom() < g.top(), (
                                        f"Card {idx - 1} overlaps Card {idx}: {geoms[idx - 1]} vs {g}"
                                    )
                            for i in range(len(geoms)):
                                for j in range(i + 1, len(geoms)):
                                    assert not geoms[i].intersects(geoms[j]), (
                                        f"Cards {i} and {j} intersect: {geoms[i]} vs {geoms[j]}"
                                    )
    finally:
        win.close()


# ---------------------------------------------------------------------------
# 10. V1.3 OCR Hub Card, Async Connectivity Probe, Minimalist Copy & Native HWND Gate
# ---------------------------------------------------------------------------


def test_ocr_recheck_button_real_click_and_signal_safety(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for v1.3.0 crash: ``_ocr_recheck_btn.click()`` emitting ``clicked(False)``
    must NEVER pass ``False`` into ``refresh_ocr_status(status)`` or raise AttributeError.
    """
    from inkflow_pdf.ui.pages import settings_page as settings_mod
    from inkflow_pdf.ui.widgets.common import EmptyStateWidget
    from inkflow_pdf.ui.widgets.preview_panel import PreviewPanel

    probe_calls: list[int] = []
    next_status = OcrStatusInfo(
        available=True,
        has_chinese=True,
        languages=["zh-Hans-CN", "en-US"],
    )

    def _fake_winrt_probe() -> OcrStatusInfo:
        probe_calls.append(1)
        return next_status

    monkeypatch.setattr(settings_mod, "probe_winrt_ocr_status", _fake_winrt_probe)

    cfg_mgr = ConfigManager(tmp_path / "config.json")
    page = SettingsPage(config_manager=cfg_mgr, probe_ocr_on_init=False)
    page.resize(DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)
    page.show()
    QCoreApplication.processEvents()

    try:
        # 1. Real QPushButton.click() emits clicked(False) through Qt's meta-object system
        page._ocr_recheck_btn.click()
        QCoreApplication.processEvents()
        assert len(probe_calls) == 1
        assert page._ocr_badge.text() == "已就绪"
        assert page._ocr_badge.tone == "ok"
        assert page._ocr_langs_lbl.text() == "简体中文、英语"
        assert page._ocr_banner.isVisibleTo(page) is False

        # Second click when local packs are missing
        next_status = OcrStatusInfo(available=False, has_chinese=False, languages=[])
        page._ocr_recheck_btn.click()
        QCoreApplication.processEvents()
        assert len(probe_calls) == 2
        assert page._ocr_badge.text() == "不可用"
        assert page._ocr_badge.tone == "warn"
        assert page._ocr_banner.isVisibleTo(page) is True

        # 2. Defensive guard even if someone directly invokes refresh_ocr_status(False)
        next_status = OcrStatusInfo(available=True, has_chinese=False, languages=["en-US"])
        res_info = page.refresh_ocr_status(False)  # type: ignore[arg-type]
        assert isinstance(res_info, OcrStatusInfo)
        assert len(probe_calls) == 3
        assert page._ocr_badge.text() == "缺少中文包"

        # 3. EmptyStateWidget.add_action swallows clicked(bool) for callbacks with default args
        received_args: list[object] = []

        def _cb_with_default(sentinel: object = "keep_default") -> None:
            received_args.append(sentinel)

        empty = EmptyStateWidget("eye", "空态测试", "", parent=page)
        act_btn = empty.add_action("执行", _cb_with_default)
        act_btn.click()
        QCoreApplication.processEvents()
        assert received_args == ["keep_default"]

        # 4. PreviewPanel _WarningRowCard click jump safety
        pp = PreviewPanel(parent=page)
        pp._populate_warnings(["第 2 页存在扫描倾斜"])
        assert len(pp._warning_buttons) == 1
        pp._warning_buttons[0].click()
        QCoreApplication.processEvents()
        pp.shutdown()
    finally:
        page.close()


def test_settings_ocr_card_provider_toggle_persistence_and_async_probe(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import dataclass
    import json
    import threading

    from inkflow_pdf import __version__
    from inkflow_pdf.engine import ocr as ocr_mod

    cfg_path = tmp_path / "config.json"
    cfg_mgr = ConfigManager(cfg_path)
    page = SettingsPage(config_manager=cfg_mgr, probe_ocr_on_init=False)
    page.resize(DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)
    page.show()
    QCoreApplication.processEvents()

    try:
        # 1. Verify 5 minimalist card titles, empty subtitles, 4-state segment, no model tier row
        titles = [c.title_label.text() if c.title_label else "" for c in page._cards]
        assert titles == ["外观", "默认策略", "并发", "OCR", "数据与关于"]
        for card in page._cards:
            assert card._subtitle_label is None
        assert page._about_title_lbl.text() == f"EdiTool v{__version__}"
        assert page._ocr_provider_segment.keys() == ["auto", "official", "ocr_hub", "local"]
        assert [
            page._ocr_provider_segment.button(k).text()
            for k in page._ocr_provider_segment.keys()
        ] == ["自动", "官方服务", "自定义", "本地离线"]
        assert not hasattr(page, "_ocr_hub_model_segment")
        assert not hasattr(page, "_lbl_ocr_hub_model")

        # 2. Verify dynamic row visibility across all 4 states: auto / official / ocr_hub / local
        page.refresh_ocr_status(OcrStatusInfo(available=False, has_chinese=False, languages=[]))

        # State A: auto -> 服务节点 + 官方默认 + 测试 + 本地语种/状态, URL/Key & guide hidden
        assert page._ocr_provider_segment.current_key() == "auto"
        assert page._lbl_ocr_hub_url.isVisibleTo(page) is True
        assert page._lbl_ocr_hub_url.text() == "服务节点"
        assert page._ocr_official_lbl.isVisibleTo(page) is True
        assert page._ocr_official_lbl.text() == "官方默认"
        assert page._ocr_hub_test_btn.isVisibleTo(page) is True
        assert page._ocr_hub_url_edit.isVisibleTo(page) is False
        assert page._lbl_ocr_hub_key.isVisibleTo(page) is False
        assert page._ocr_hub_key_edit.isVisibleTo(page) is False
        assert page._ocr_hub_guide_box.isVisibleTo(page) is False
        assert page._ocr_lang_combo.isVisibleTo(page) is True
        assert page._ocr_badge.isVisibleTo(page) is True
        assert page._ocr_recheck_btn.isVisibleTo(page) is True
        assert page._ocr_banner.isVisibleTo(page) is True

        # State B: official -> 服务节点 + 官方默认 + 测试 only; URL/Key, guide & local rows hidden
        page._ocr_provider_segment.set_current_key("official", emit=True)
        QCoreApplication.processEvents()
        assert page._lbl_ocr_hub_url.isVisibleTo(page) is True
        assert page._lbl_ocr_hub_url.text() == "服务节点"
        assert page._ocr_official_lbl.isVisibleTo(page) is True
        assert page._ocr_hub_test_btn.isVisibleTo(page) is True
        assert page._ocr_hub_url_edit.isVisibleTo(page) is False
        assert page._lbl_ocr_hub_key.isVisibleTo(page) is False
        assert page._ocr_hub_key_edit.isVisibleTo(page) is False
        assert page._ocr_hub_guide_box.isVisibleTo(page) is False
        assert page._ocr_lang_combo.isVisibleTo(page) is False
        assert page._ocr_badge.isVisibleTo(page) is False
        assert page._ocr_recheck_btn.isVisibleTo(page) is False
        assert page._ocr_banner.isVisibleTo(page) is False

        # State C: ocr_hub (自定义) -> empty URL edit + 测试 + 访问密钥 + 自建说明; 官方默认 & local hidden
        page._ocr_provider_segment.set_current_key("ocr_hub", emit=True)
        QCoreApplication.processEvents()
        assert page._lbl_ocr_hub_url.isVisibleTo(page) is True
        assert page._lbl_ocr_hub_url.text() == "服务地址"
        assert page._ocr_official_lbl.isVisibleTo(page) is False
        assert page._ocr_hub_url_edit.isVisibleTo(page) is True
        assert page._ocr_hub_url_edit.text() == ""
        assert page._ocr_hub_url_edit.placeholderText() == "如 192.168.1.10:18620"
        assert page._ocr_hub_test_btn.isVisibleTo(page) is True
        assert page._lbl_ocr_hub_key.isVisibleTo(page) is True
        assert page._ocr_hub_key_edit.isVisibleTo(page) is True
        assert page._ocr_hub_key_edit.placeholderText() == "选填"
        assert page._ocr_hub_guide_box.isVisibleTo(page) is True
        assert page._ocr_lang_combo.isVisibleTo(page) is False
        assert page._ocr_badge.isVisibleTo(page) is False
        assert page._ocr_recheck_btn.isVisibleTo(page) is False
        assert page._ocr_banner.isVisibleTo(page) is False

        # Verify self-hosted setup guide content, external repo link & clipboard copy button
        assert page._ocr_guide_title_lbl.text() == "自定义服务端搭建说明"
        assert page._ocr_guide_repo_lbl.openExternalLinks() is True
        assert "https://github.com/yellowdking/ocr-hub" in page._ocr_guide_repo_lbl.text()
        expected_docker_cmd = (
            "docker run -d --name ocr-hub -p 18620:18620 "
            "-v ocr-models:/opt/ocr-hub/models --restart unless-stopped bbplin/ocr-hub:latest"
        )
        assert page._ocr_guide_cmd_lbl.text() == expected_docker_cmd
        assert bool(
            page._ocr_guide_cmd_lbl.textInteractionFlags()
            & Qt.TextInteractionFlag.TextSelectableByMouse
        )
        assert "18620" in page._ocr_guide_hint_lbl.text()
        assert "OCR_API_KEY" in page._ocr_guide_hint_lbl.text()

        copy_toasts: list[tuple[str, str]] = []
        page.toast_requested.connect(lambda m, t: copy_toasts.append((m, t)))
        QApplication.clipboard().setText("")
        assert page._ocr_copy_cmd_btn.text() == "复制命令"
        page._ocr_copy_cmd_btn.click()
        QCoreApplication.processEvents()
        assert QApplication.clipboard().text() == expected_docker_cmd
        assert page._ocr_copy_cmd_btn.text() == "已复制"
        assert ("已复制", "ok") in copy_toasts
        page._reset_copy_cmd_button()
        assert page._ocr_copy_cmd_btn.text() == "复制命令"

        # State D: local -> hub rows & self-hosted guide completely hidden; local rows visible
        page._ocr_provider_segment.set_current_key("local", emit=True)
        QCoreApplication.processEvents()
        assert page._lbl_ocr_hub_url.isVisibleTo(page) is False
        assert page._ocr_official_lbl.isVisibleTo(page) is False
        assert page._ocr_hub_url_edit.isVisibleTo(page) is False
        assert page._ocr_hub_test_btn.isVisibleTo(page) is False
        assert page._lbl_ocr_hub_key.isVisibleTo(page) is False
        assert page._ocr_hub_key_edit.isVisibleTo(page) is False
        assert page._ocr_hub_guide_box.isVisibleTo(page) is False
        assert page._ocr_lang_combo.isVisibleTo(page) is True
        assert page._ocr_badge.isVisibleTo(page) is True
        assert page._ocr_recheck_btn.isVisibleTo(page) is True
        assert page._ocr_banner.isVisibleTo(page) is True

        # 2b. Verify legacy 127.0.0.1:18620 cleanup & official IP scrubbing on load_from_config
        for legacy_payload in (
            {"ocr_provider": "auto", "ocr_hub_url": "127.0.0.1:18620"},
            {"ocr_provider": "official", "ocr_hub_url": "http://127.0.0.1:18620/"},
            {"ocr_provider": "ocr_hub", "ocr_hub_url": "43.155.231.14:18620"},
            {"ocr_provider": "ocr_hub", "ocr_hub_url": "http://43.155.231.14:18620/v1"},
        ):
            leg_cfg_path = tmp_path / "legacy_clean.json"
            leg_cfg_path.write_text(
                json.dumps(legacy_payload, ensure_ascii=False), encoding="utf-8"
            )
            page_clean = SettingsPage(
                config_manager=ConfigManager(leg_cfg_path), probe_ocr_on_init=False
            )
            page_clean._ocr_provider_segment.set_current_key("ocr_hub", emit=True)
            assert page_clean._ocr_hub_url_edit.text() == ""
            page_clean.close()

        # 3. Verify persistence & lossless round-trip across custom <-> auto/official
        page._ocr_provider_segment.set_current_key("ocr_hub", emit=True)
        page._ocr_hub_url_edit.setText("10.0.0.8:18620")
        page._ocr_hub_key_edit.setText("sk-hub-secret")
        page._set_combo_by_data(page._ocr_lang_combo, "zh-Hant")
        page._save_from_controls()

        raw_saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert raw_saved["ocr_provider"] == "ocr_hub"
        assert raw_saved["ocr_hub_url"] == "10.0.0.8:18620"
        assert raw_saved["ocr_hub_key"] == "sk-hub-secret"
        assert raw_saved["ocr_lang"] == "zh-Hant"

        # Switching to official -> auto -> back to ocr_hub preserves custom URL & Key
        page._ocr_provider_segment.set_current_key("official", emit=True)
        raw_official = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert raw_official["ocr_provider"] == "official"
        assert raw_official["ocr_hub_url"] == "10.0.0.8:18620"
        assert raw_official["ocr_hub_key"] == "sk-hub-secret"

        page2 = SettingsPage(config_manager=ConfigManager(cfg_path), probe_ocr_on_init=False)
        assert page2._ocr_provider_segment.current_key() == "official"
        page2._ocr_provider_segment.set_current_key("ocr_hub", emit=True)
        assert page2._ocr_hub_url_edit.text() == "10.0.0.8:18620"
        assert page2._ocr_hub_key_edit.text() == "sk-hub-secret"
        assert page2._ocr_lang_combo.currentData() == "zh-Hant"
        page2.close()

        # Legacy "winrt" -> "local" and "custom" -> "ocr_hub" normalization
        for legacy_val, expected_key in (("winrt", "local"), ("custom", "ocr_hub")):
            raw_saved["ocr_provider"] = legacy_val
            cfg_path.write_text(json.dumps(raw_saved, ensure_ascii=False), encoding="utf-8")
            page_leg = SettingsPage(config_manager=ConfigManager(cfg_path), probe_ocr_on_init=False)
            assert page_leg._ocr_provider_segment.current_key() == expected_key
            page_leg.close()

        # 4. Real button click async probe off GUI thread (both official/auto & custom ocr_hub)
        @dataclass
        class _ProbeRes:
            ok: bool
            latency_ms: int = 0
            message: str = ""
            version: str = ""

        seen_calls: list[tuple[str, str, bool]] = []
        next_result = _ProbeRes(ok=True, latency_ms=118, message="已连通 118ms")

        def _fake_probe(url: str, api_key: str = "", timeout: float = 6.0) -> _ProbeRes:
            is_bg = threading.current_thread() is not threading.main_thread()
            seen_calls.append((url, api_key, is_bg))
            return next_result

        monkeypatch.setattr(ocr_mod, "probe_ocr_hub", _fake_probe, raising=False)

        probed_events: list[tuple[bool, str]] = []
        page.ocr_hub_probed.connect(lambda ok, txt: probed_events.append((ok, txt)))

        # Official mode click: probes official endpoint with api_key="" and NEVER overwrites custom URL/Key
        page._ocr_provider_segment.set_current_key("ocr_hub", emit=True)
        page._ocr_hub_url_edit.setText("10.0.0.8:18620")
        page._ocr_hub_key_edit.setText("sk-hub-secret")
        page._save_from_controls()

        page._ocr_provider_segment.set_current_key("official", emit=True)
        page._ocr_hub_test_btn.click()
        assert _process_until(lambda: len(probed_events) == 1)
        off_url, off_key, off_bg = seen_calls[-1]
        assert off_url != "10.0.0.8:18620"
        assert off_key == ""
        assert off_bg is True
        assert page._ocr_hub_status_badge.isVisibleTo(page) is True
        assert page._ocr_hub_status_badge.text() == "已连通 118ms"
        assert page._ocr_hub_status_badge.tone == "ok"

        after_off_probe = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert after_off_probe["ocr_hub_url"] == "10.0.0.8:18620"
        assert after_off_probe["ocr_hub_key"] == "sk-hub-secret"

        # Switching mode clears stale connectivity badge immediately
        page._ocr_provider_segment.set_current_key("ocr_hub", emit=True)
        QCoreApplication.processEvents()
        assert page._ocr_hub_status_badge.text() == ""
        assert page._ocr_hub_status_badge.isVisibleTo(page) is False
        assert page._ocr_hub_url_edit.text() == "10.0.0.8:18620"
        assert page._ocr_hub_key_edit.text() == "sk-hub-secret"

        # Custom mode empty URL click: NO thread/probe call, shows "请填写地址" immediately!
        probed_events.clear()
        calls_before_empty = len(seen_calls)
        page._ocr_hub_url_edit.setText("   ")
        page._ocr_hub_test_btn.click()
        QCoreApplication.processEvents()
        assert len(seen_calls) == calls_before_empty
        assert page._ocr_hub_status_badge.isVisibleTo(page) is True
        assert page._ocr_hub_status_badge.text() == "请填写地址"
        assert page._ocr_hub_test_btn.isEnabled() is True
        assert probed_events == [(False, "请填写地址")]
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["ocr_hub_url"] == ""

        # Typing a non-empty URL clears the "请填写地址" prompt cleanly
        page._ocr_hub_url_edit.setText("127.0.0.1:18620")
        QCoreApplication.processEvents()
        assert page._ocr_hub_status_badge.isVisibleTo(page) is False

        # Custom mode click: probes custom URL + custom Key
        probed_events.clear()
        next_result = _ProbeRes(ok=True, latency_ms=24, message="已连通 24ms")
        page._ocr_hub_test_btn.click()

        assert _process_until(lambda: len(probed_events) == 1)
        assert seen_calls[-1] == ("127.0.0.1:18620", "sk-hub-secret", True)
        assert probed_events[-1] == (True, "已连通 24ms")
        assert page._ocr_hub_status_badge.isVisibleTo(page) is True
        assert page._ocr_hub_status_badge.text() == "已连通 24ms"
        assert page._ocr_hub_status_badge.tone == "ok"
        assert page._ocr_hub_test_btn.isEnabled() is True

        # Verify use_official keyword routing when probe_ocr_hub supports use_official
        kw_calls: list[tuple[str, str, bool]] = []

        def _fake_probe_v132(
            url: str,
            api_key: str = "",
            timeout: float = 6.0,
            *,
            use_official: bool = False,
        ) -> _ProbeRes:
            kw_calls.append((url, api_key, use_official))
            return _ProbeRes(ok=True, latency_ms=55, message="已连通 55ms")

        monkeypatch.setattr(ocr_mod, "probe_ocr_hub", _fake_probe_v132, raising=False)
        probed_events.clear()
        page._ocr_provider_segment.set_current_key("auto", emit=True)
        page._ocr_hub_test_btn.click()
        assert _process_until(lambda: len(probed_events) == 1)
        assert kw_calls[-1] == ("", "", True)

        probed_events.clear()
        page._ocr_provider_segment.set_current_key("ocr_hub", emit=True)
        page._ocr_hub_url_edit.setText("192.168.1.10:18620")
        page._ocr_hub_test_btn.click()
        assert _process_until(lambda: len(probed_events) == 1)
        assert kw_calls[-1] == ("192.168.1.10:18620", "sk-hub-secret", False)

        monkeypatch.setattr(ocr_mod, "probe_ocr_hub", _fake_probe, raising=False)

        for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
            page.apply_theme(mode)
            for width, height in (
                (DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT),
                (MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT),
            ):
                page.resize(width, height)
                QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
                assert not audit_layout_clipping(
                    page, scene_label=f"ocr_probe_ok_{mode.value}_{width}x{height}"
                )

        for err_msg in ("未连接", "认证失败", "连接超时", "地址无效"):
            probed_events.clear()
            next_result = _ProbeRes(ok=False, latency_ms=0, message=err_msg)
            page._ocr_hub_test_btn.click()
            assert _process_until(lambda: len(probed_events) == 1)
            assert page._ocr_hub_status_badge.text() == err_msg
            assert page._ocr_hub_status_badge.tone == "err"
    finally:
        page.close()


def test_minimalist_copy_compliance_and_real_windows_zero_child_hwnd(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from PySide6.QtWidgets import QAbstractButton, QComboBox, QLineEdit

    monkeypatch.setenv("EDITOOL_DATA_DIR", str(tmp_path / "compliance_appdata"))
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    hist_store = HistoryStore(tmp_path / "history.db")
    hist_store.add(
        HistoryRecord(
            task_id="c1",
            source_path="C:/Docs/合同样本.pdf",
            output_path="C:/Docs/合同样本.docx",
            status=QueueItemStatus.DONE,
            total_pages=5,
            converted_pages=5,
        )
    )

    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        worker_manager=_FakeWorkerManager(),  # type: ignore[arg-type]
        preview_service=PreviewService(),
        workbench_page=_StubWorkbench(),
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    win.show()
    dlg = PasswordUnlockDialog("加密样本.pdf", error_hint="密码错误")

    forbidden_tokens = (
        "43.155.231.14",
        "识别精度",
        "高精度",
        "WinRT",
        "OHP-v1",
        "PP-OCRv6",
        "Paper Monochrome",
        "Obsidian Graphite",
        "portable.flag",
        "(zh-Hans",
        "(zh-Hant",
        "(en-US",
        "100% 本地离线",
        "绝不上传",
        "文档不离本机",
        "本地离线 PDF 转 Word 工作台",
        "驻留内存",
        "绝不写入磁盘",
        "绝不落盘",
        "绝不保存密码",
        "独立无头子进程",
        "开源技术栈",
        "PySide6",
        "PyMuPDF",
        "pypdfium2",
        "pdfplumber",
        "python-docx",
        "（推荐",
    )

    def _collect_strings(root: QWidget) -> list[str]:
        texts = [root.windowTitle(), root.toolTip()]
        for w in root.findChildren(QWidget):
            if w.toolTip():
                texts.append(w.toolTip())
            if isinstance(w, (QLabel, QAbstractButton)):
                texts.append(w.text())
            elif isinstance(w, QLineEdit):
                texts.append(w.text())
                texts.append(w.placeholderText())
            elif isinstance(w, QComboBox):
                for idx in range(w.count()):
                    texts.append(w.itemText(idx))
        return [t for t in texts if t]

    try:
        for prov in ("auto", "official", "ocr_hub", "local"):
            win.settings_page._ocr_provider_segment.set_current_key(prov, emit=True)
            for ready in (True, False):
                win.settings_page.refresh_ocr_status(
                    OcrStatusInfo(
                        available=ready,
                        has_chinese=ready,
                        languages=["zh-Hans-CN", "en-US"] if ready else [],
                    )
                )
                for text in _collect_strings(win.settings_page):
                    for bad in forbidden_tokens:
                        assert bad not in text, f"Forbidden copy {bad!r} in SettingsPage: {text!r}"

        for text in _collect_strings(win.history_page) + _collect_strings(dlg):
            for bad in forbidden_tokens:
                assert bad not in text, f"Forbidden copy {bad!r} in UI: {text!r}"
        assert win.windowTitle() == "EdiTool"

        # Source-level guard: zero occurrences of official IP across src/inkflow_pdf/ui/
        ui_root = PROJECT_ROOT / "src" / "inkflow_pdf" / "ui"
        for py_file in ui_root.rglob("*.py"):
            src_text = py_file.read_text(encoding="utf-8")
            assert "43.155.231.14" not in src_text, f"Official IP leaked in {py_file}"
    finally:
        dlg.close()
        win.close()

    # Subprocess native Windows QPA check: EnumChildWindows == 0 & dual-theme zero clipping
    if sys.platform == "win32":
        env = dict(os.environ)
        env.pop("QT_QPA_PLATFORM", None)
        env["EDITOOL_DATA_DIR"] = str(tmp_path / "win_native_appdata")
        native_probe = (
            "import ctypes, tempfile\n"
            "from ctypes import wintypes\n"
            "from pathlib import Path\n"
            "from PySide6.QtCore import QCoreApplication, QEventLoop, Qt\n"
            "from PySide6.QtWidgets import QApplication, QWidget\n"
            "from inkflow_pdf.core.config import ConfigManager\n"
            "from inkflow_pdf.core.history import HistoryStore\n"
            "from inkflow_pdf.ui.contracts import ThemeMode\n"
            "from inkflow_pdf.ui.theme import ThemeManager\n"
            "from inkflow_pdf.ui.main_window import MainWindow\n"
            "from inkflow_pdf.ui.pages.settings_page import OcrStatusInfo\n"
            "from inkflow_pdf.ui.capture_harness import audit_layout_clipping\n"
            "app = QApplication(['EdiTool'])\n"
            "with tempfile.TemporaryDirectory() as td:\n"
            "    tm = ThemeManager(mode=ThemeMode.LIGHT, app=app)\n"
            "    tm.apply_to_app(app)\n"
            "    win = MainWindow(\n"
            "        config_manager=ConfigManager(Path(td)/'c.json'),\n"
            "        history_store=HistoryStore(Path(td)/'h.db'),\n"
            "        theme_manager=tm,\n"
            "        probe_ocr_on_init=False,\n"
            "        persist_geometry=False,\n"
            "    )\n"
            "    win.set_current_page('settings')\n"
            "    win.show()\n"
            "    for prov in ('auto', 'official', 'ocr_hub', 'local'):\n"
            "        win.settings_page._ocr_provider_segment.set_current_key(prov, emit=True)\n"
            "        win.settings_page.refresh_ocr_status(OcrStatusInfo(available=False, has_chinese=False))\n"
            "        for mode in (ThemeMode.LIGHT, ThemeMode.DARK):\n"
            "            tm.set_theme(mode, force_emit=True)\n"
            "            for w, h in ((1200, 760), (960, 640)):\n"
            "                win.resize(w, h)\n"
            "                QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 25)\n"
            "                assert not audit_layout_clipping(win, scene_label=f'{prov}_{mode.value}_{w}x{h}')\n"
            "    hwnd = int(win.winId())\n"
            "    kids = []\n"
            "    PROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)\n"
            "    ctypes.windll.user32.EnumChildWindows(wintypes.HWND(hwnd), PROC(lambda ch, _: kids.append(int(ch)) or True), 0)\n"
            "    native_w = [type(x).__name__ for x in win.findChildren(QWidget) if x.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)]\n"
            "    win.close()\n"
            "    assert kids == [], f'Child HWNDs leaked: {kids}'\n"
            "    assert native_w == [], f'WA_NativeWindow leaked: {native_w}'\n"
        )
        res = subprocess.run(
            [sys.executable, "-c", native_probe],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30.0,
        )
        assert res.returncode == 0, f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"


def test_main_window_theme_transition_overlay_and_rapid_toggle(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inkflow_pdf.ui import win32_style as ws
    from inkflow_pdf.ui.theme import DARK_TOKENS, LIGHT_TOKENS

    monkeypatch.setenv("EDITOOL_DATA_DIR", str(tmp_path / "theme_anim_appdata"))
    cfg_mgr = ConfigManager(tmp_path / "config.json")
    hist_store = HistoryStore(tmp_path / "history.db")
    theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    theme_mgr.apply_to_app(qapp)

    win = MainWindow(
        config_manager=cfg_mgr,
        history_store=hist_store,
        theme_manager=theme_mgr,
        worker_manager=_FakeWorkerManager(),  # type: ignore[arg-type]
        preview_service=PreviewService(),
        workbench_page=_StubWorkbench(),
        probe_ocr_on_init=False,
        persist_geometry=False,
    )
    win.show()
    QCoreApplication.processEvents()

    try:
        # 1. Default offscreen mode disables transition overlay so captures stay crisp
        assert win.is_theme_transition_active() is False
        assert win.defers_native_titlebar_sync() is False
        win.toggle_theme()
        QCoreApplication.processEvents()
        assert theme_mgr.is_dark is True
        assert win.is_theme_transition_active() is False
        assert win._transition_overlay.isVisible() is False

        win.toggle_theme()
        QCoreApplication.processEvents()
        assert theme_mgr.is_dark is False
        assert win.is_theme_transition_active() is False
        assert win._current_dwm_state == ws.DwmFrameState.from_tokens(LIGHT_TOKENS)

        # 2. Explicitly enabling animation triggers pre-swap tint, deferred titlebar sync,
        #    synchronized DWM interpolation, and lazy hidden-page refresh.
        defer_checks_during_sync: list[bool] = []
        orig_sync_win32 = ws.sync_win32_theme

        def _spy_sync_win32(theme: Any) -> int:
            defer_checks_during_sync.append(win.defers_native_titlebar_sync())
            return orig_sync_win32(theme)

        monkeypatch.setattr(ws, "sync_win32_theme", _spy_sync_win32)

        progress_events: list[tuple[float, float, ws.DwmFrameState]] = []
        win._transition_overlay.progress_changed.connect(
            lambda p: progress_events.append(
                (float(p), win._transition_overlay.opacity(), win._current_dwm_state)
            )
        )

        win.set_current_page("workbench")
        win.set_theme_animation_enabled(True, duration_ms=180)
        win.toggle_theme()

        # Immediately after toggle_theme(): defer guard blocked early titlebar snap,
        # overlay started fade from 0.92, and hidden pages are deferred.
        assert defer_checks_during_sync == [True]
        assert theme_mgr.is_dark is True
        assert win.is_theme_transition_active() is True
        assert win.defers_native_titlebar_sync() is True
        assert (
            win._transition_overlay.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            is True
        )
        assert (
            win._transition_overlay.testAttribute(Qt.WidgetAttribute.WA_NoSystemBackground)
            is True
        )
        assert not win._transition_overlay._snapshot.isNull()
        assert progress_events[0][0] == pytest.approx(0.05)
        assert progress_events[0][1] == pytest.approx(1.0)
        assert progress_events[1][0] == pytest.approx(0.08)
        assert progress_events[1][1] == pytest.approx(0.92)

        assert "workbench" not in win._deferred_qss_pages
        assert "workbench" not in win._deferred_theme_pages
        assert "history" in win._deferred_qss_pages and "history" in win._deferred_theme_pages
        assert "settings" in win._deferred_qss_pages and "settings" in win._deferred_theme_pages
        assert "#111216" in win.workbench_page.styleSheet()
        assert "#FAFAFA" in win.history_page.styleSheet()

        # Switching to a deferred page immediately flushes QSS + theme before showing
        win.set_current_page("history")
        assert "history" not in win._deferred_qss_pages
        assert "history" not in win._deferred_theme_pages
        assert "#111216" in win.history_page.styleSheet()
        assert win.history_page._tokens.is_dark is True
        win.set_current_page("workbench")

        # Advance briefly mid-animation -> progress_changed tracks 1 - opacity monotonically
        mid_deadline = time.monotonic() + 0.06
        while time.monotonic() < mid_deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 15)
            time.sleep(0.01)

        fade_events = progress_events[1:]
        assert len(fade_events) >= 2
        for p, op, _state in fade_events:
            assert p == pytest.approx(1.0 - op, abs=1e-5)
        assert all(
            fade_events[i][0] <= fade_events[i + 1][0] + 1e-6
            for i in range(len(fade_events) - 1)
        )
        mid_dwm_state = win._current_dwm_state

        # Rapidly reverse theme mid-animation -> continues smoothly from current _current_dwm_state
        win.toggle_theme()
        QCoreApplication.processEvents()
        assert theme_mgr.is_dark is False
        assert win.is_theme_transition_active() is True
        assert win._dwm_anim_from == mid_dwm_state
        assert win._dwm_anim_to == ws.DwmFrameState.from_tokens(LIGHT_TOKENS)

        # Advance ~280ms and verify overlay auto-hides, frees snapshot, and flushes deferred pages
        fade_deadline = time.monotonic() + 0.28
        while time.monotonic() < fade_deadline:
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
            time.sleep(0.015)
        assert _process_until(lambda: not win.is_theme_transition_active(), timeout_sec=0.8)
        assert _process_until(
            lambda: not win._deferred_qss_pages and not win._deferred_theme_pages,
            timeout_sec=0.8,
        )
        assert win._transition_overlay.isVisible() is False
        assert win._transition_overlay.opacity() <= 0.001
        assert win._transition_overlay._snapshot.isNull()
        assert win.defers_native_titlebar_sync() is False
        assert win._current_dwm_state == ws.DwmFrameState.from_tokens(LIGHT_TOKENS)
        assert win.settings_page._tokens.is_dark is False
        assert "#FAFAFA" in win.settings_page.styleSheet()

        # 3. Switching via SettingsPage segmented control also activates transition overlay
        win.set_current_page("settings")
        QCoreApplication.processEvents()
        win.settings_page._theme_segment.set_current_key("dark", emit=True)
        QCoreApplication.processEvents()
        assert theme_mgr.is_dark is True
        assert win.is_theme_transition_active() is True
        assert _process_until(
            lambda: (
                not win.is_theme_transition_active()
                and not win._transition_overlay.isVisible()
                and not win._deferred_qss_pages
                and not win._deferred_theme_pages
            ),
            timeout_sec=0.8,
        )
        assert win._transition_overlay._snapshot.isNull()
        assert win._current_dwm_state == ws.DwmFrameState.from_tokens(DARK_TOKENS)
    finally:
        win.close()
