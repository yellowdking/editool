"""Main application shell (``MainWindow``) orchestrating navigation, themes,
isolated ``WorkerManager`` preflight/conversion, password unlock, history,
and zombie-free shutdown for EdiTool (本地离线 PDF 转 Word 工作台).
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import inspect
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any, Optional, Sequence

from PySide6.QtCore import QObject, QSize, Qt, Signal
from PySide6.QtGui import QCloseEvent, QKeySequence, QResizeEvent, QShortcut, QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf import __version__
from inkflow_pdf.core.config import AppConfig, ConfigManager
from inkflow_pdf.core.fs_utils import resolve_output_path
from inkflow_pdf.core.history import HistoryStore
from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    ErrorCode,
    FilePreflight,
    OCRMode,
    QueueItemStatus,
    error_message_zh,
)
from inkflow_pdf.ipc.worker_manager import WorkerManager
from inkflow_pdf.ui.contracts import QueueTaskSpec, ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_brand_icon, get_brand_pixmap, get_icon
from inkflow_pdf.ui.pages.history_page import HistoryPage
from inkflow_pdf.ui.pages.settings_page import SettingsPage
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import ThemeManager, resolve_theme_tokens
from inkflow_pdf.ui.widgets.common import BannerWidget, Divider, IconButton, ToastNotification
from inkflow_pdf.ui.win32_style import apply_win32_window_theme

APP_NAME = "EdiTool"
APP_SUBTITLE = "本地离线 PDF 转 Word 工作台"

DEFAULT_WINDOW_WIDTH = 1200
DEFAULT_WINDOW_HEIGHT = 760
MIN_WINDOW_WIDTH = 960
MIN_WINDOW_HEIGHT = 640
NAV_RAIL_WIDTH = 56


# ---------------------------------------------------------------------------
# OS File Helpers
# ---------------------------------------------------------------------------


def open_file_in_os(path: str | Path) -> bool:
    """Open a file or folder with the OS default application."""
    target = Path(path)
    if not str(path).strip() or not target.exists():
        return False
    try:
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target)])
        return True
    except OSError:
        return False


def reveal_in_explorer(path: str | Path) -> bool:
    """Highlight ``path`` in Windows Explorer (or open parent directory)."""
    if not str(path).strip():
        return False
    target = Path(path)
    if target.is_dir():
        return open_file_in_os(target)
    if target.is_file():
        if sys.platform == "win32":
            try:
                subprocess.Popen(["explorer", f"/select,{os.path.normpath(str(target))}"])
                return True
            except OSError:
                return open_file_in_os(target.parent)
        return open_file_in_os(target.parent)
    if target.parent.is_dir():
        return open_file_in_os(target.parent)
    return False


# ---------------------------------------------------------------------------
# Memory-Only Encrypted PDF Unlock Dialog
# ---------------------------------------------------------------------------


class PasswordUnlockDialog(QDialog):
    """Modal password prompt for encrypted PDFs (strictly memory-only)."""

    def __init__(
        self,
        file_name: str,
        *,
        error_hint: str = "",
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = resolve_theme_tokens(theme or ThemeMode.LIGHT)
        self.setWindowTitle("解锁加密 PDF")
        self.setModal(True)
        self.setMinimumWidth(420)
        self.setMaximumWidth(500)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        title = QLabel("输入 PDF 打开密码", self)
        title.setProperty("role", "page-title")
        root.addWidget(title)

        sub = QLabel(f"文件「{file_name}」已加密。密码仅在本次运行驻留内存，绝不写入磁盘。", self)
        sub.setProperty("role", "subtitle")
        sub.setWordWrap(True)
        root.addWidget(sub)

        if error_hint:
            err_banner = BannerWidget(error_hint, tone="err", theme=self._tokens, parent=self)
            root.addWidget(err_banner)

        pw_row = QHBoxLayout()
        pw_row.setContentsMargins(0, 0, 0, 0)
        pw_row.setSpacing(6)

        self._pw_edit = QLineEdit(self)
        self._pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._pw_edit.setPlaceholderText("请输入打开密码...")
        self._pw_edit.returnPressed.connect(self._on_accept)
        pw_row.addWidget(self._pw_edit, 1)

        self._eye_btn = IconButton(
            "eye",
            tooltip="显示/隐藏密码",
            icon_size=15,
            button_size=32,
            variant="ghost",
            theme=self._tokens,
            parent=self,
        )
        self._eye_btn.setCheckable(True)
        self._eye_btn.toggled.connect(self._on_toggle_echo)
        pw_row.addWidget(self._eye_btn, 0)
        root.addLayout(pw_row)

        self._batch_chk = QCheckBox("尝试用此密码解锁同批其他加密文件", self)
        self._batch_chk.setChecked(True)
        self._batch_chk.setCursor(Qt.CursorShape.PointingHandCursor)
        root.addWidget(self._batch_chk)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 6, 0, 0)
        btn_row.setSpacing(8)
        btn_row.addStretch(1)

        cancel_btn = QPushButton("取消", self)
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        self._ok_btn = QPushButton("解锁文档", self)
        self._ok_btn.setProperty("variant", "primary")
        self._ok_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ok_btn.setDefault(True)
        self._ok_btn.clicked.connect(self._on_accept)
        btn_row.addWidget(self._ok_btn)
        root.addLayout(btn_row)

        self._pw_edit.setFocus()

    def _on_toggle_echo(self, visible: bool) -> None:
        self._pw_edit.setEchoMode(
            QLineEdit.EchoMode.Normal if visible else QLineEdit.EchoMode.Password
        )

    def _on_accept(self) -> None:
        if not self._pw_edit.text():
            self._pw_edit.setFocus()
            return
        self.accept()

    def password(self) -> str:
        return self._pw_edit.text()

    def apply_to_batch(self) -> bool:
        return bool(self._batch_chk.isChecked())


# ---------------------------------------------------------------------------
# Thread-safe Qt Signal Bridge for Background Worker Calls
# ---------------------------------------------------------------------------


class _WorkerBridge(QObject):
    """Marshals background ``WorkerManager`` results back to the Qt GUI thread."""

    preflight_done = Signal(str, str, object, str)  # item_id, file_path, FilePreflight, used_pw
    progress_ready = Signal(str, object)  # item_id, ConvertProgress
    task_done = Signal(str, object, str)  # item_id, ConvertReport, page_range
    batch_done = Signal(int, int, int, str)  # ok_count, fail_count, cancel_count, first_out_path


# ---------------------------------------------------------------------------
# Main Application Window
# ---------------------------------------------------------------------------


class MainWindow(QMainWindow):
    """EdiTool desktop shell: 56px icon nav rail + stacked pages + full orchestration."""

    def __init__(
        self,
        *,
        config_manager: Optional[ConfigManager] = None,
        history_store: Optional[HistoryStore] = None,
        theme_manager: Optional[ThemeManager] = None,
        worker_manager: Optional[WorkerManager] = None,
        preview_service: Optional[PreviewService] = None,
        workbench_page: Optional[QWidget] = None,
        probe_ocr_on_init: bool = True,
        persist_geometry: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._persist_geometry = bool(persist_geometry)
        self._cleaned_up = False

        self.config_manager = config_manager or ConfigManager()
        self.history_store = history_store or HistoryStore()
        cfg = self.config_manager.config

        app = QApplication.instance()
        qapp = app if isinstance(app, QApplication) else None
        if theme_manager is not None:
            self.theme_manager = theme_manager
            if qapp is not None and not qapp.styleSheet():
                self.theme_manager.apply_to_app(qapp)
        else:
            self.theme_manager = ThemeManager(mode=cfg.theme, app=qapp)
            if qapp is not None:
                self.theme_manager.apply_to_app(qapp)

        self.preview_service = preview_service or PreviewService()
        self._owns_worker_manager = worker_manager is None
        self.worker_manager = worker_manager or WorkerManager(max_workers=cfg.max_workers)

        # In-memory transient state (passwords NEVER persisted to disk)
        self._item_passwords: dict[str, str] = {}
        self._batch_passwords: list[str] = []
        self._locked_items: dict[str, str] = {}  # item_id -> file_path
        self._preflight_cache: dict[str, FilePreflight] = {}
        self._cancelled_items: set[str] = set()
        self._batch_cancel_flag = threading.Event()
        self._batch_lock = threading.Lock()
        self._active_batch_threads: list[threading.Thread] = []
        self._is_converting = False

        self._preflight_pool = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="inkflow-preflight"
        )
        self._bridge = _WorkerBridge(self)
        self._bridge.preflight_done.connect(self._on_preflight_done)
        self._bridge.progress_ready.connect(self._on_progress_ready)
        self._bridge.task_done.connect(self._on_task_done)
        self._bridge.batch_done.connect(self._on_batch_done)

        self._tokens = self.theme_manager.tokens
        self._page_keys = ("workbench", "history", "settings")
        self._nav_buttons: dict[str, QToolButton] = {}
        self._nav_icon_names: dict[str, str] = {
            "workbench": "workbench",
            "history": "history",
            "settings": "settings",
        }

        self._setup_window(cfg)
        self._build_shell(workbench_page=workbench_page, probe_ocr_on_init=probe_ocr_on_init)
        self._connect_signals()
        self._setup_shortcuts()
        self._apply_theme(self.theme_manager.tokens)

    # ------------------------------------------------------------------
    # Window & Shell Construction
    # ------------------------------------------------------------------

    def _setup_window(self, cfg: AppConfig) -> None:
        self.setWindowTitle(f"{APP_NAME} — {APP_SUBTITLE}")
        self.setMinimumSize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)

        w = DEFAULT_WINDOW_WIDTH
        h = DEFAULT_WINDOW_HEIGHT
        if self._persist_geometry and cfg.window_geometry:
            w = max(MIN_WINDOW_WIDTH, int(cfg.window_geometry.get("width", w)))
            h = max(MIN_WINDOW_HEIGHT, int(cfg.window_geometry.get("height", h)))
        self.resize(w, h)
        self.setWindowIcon(get_brand_icon(32, theme=self._tokens))

    def _instantiate_workbench_page(self) -> QWidget:
        from inkflow_pdf.ui.pages.workbench_page import WorkbenchPage

        sig = inspect.signature(WorkbenchPage.__init__)
        params = set(sig.parameters.keys())
        kwargs: dict[str, Any] = {}
        if "preview_service" in params:
            kwargs["preview_service"] = self.preview_service
        if "theme_manager" in params:
            kwargs["theme_manager"] = self.theme_manager
        elif "theme" in params:
            kwargs["theme"] = self._tokens
        if "config_manager" in params:
            kwargs["config_manager"] = self.config_manager
        if "parent" in params:
            kwargs["parent"] = self
        return WorkbenchPage(**kwargs)

    def _build_shell(
        self,
        *,
        workbench_page: Optional[QWidget],
        probe_ocr_on_init: bool,
    ) -> None:
        central = QWidget(self)
        central.setObjectName("MainShellCentral")
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Left 56px ultra-slim navigation rail
        self._nav_rail = QFrame(central)
        self._nav_rail.setObjectName("Sidebar")
        self._nav_rail.setFixedWidth(NAV_RAIL_WIDTH)
        self._nav_rail.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)

        rail_lay = QVBoxLayout(self._nav_rail)
        rail_lay.setContentsMargins(8, 12, 8, 12)
        rail_lay.setSpacing(8)
        rail_lay.setAlignment(Qt.AlignmentFlag.AlignHCenter)

        # Top brand vector mark
        self._brand_lbl = QLabel(self._nav_rail)
        self._brand_lbl.setFixedSize(36, 36)
        self._brand_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._brand_lbl.setToolTip(f"{APP_NAME} v{__version__} · {APP_SUBTITLE}")
        rail_lay.addWidget(self._brand_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

        rail_div = Divider(Qt.Orientation.Horizontal, self._nav_rail)
        rail_div.setFixedWidth(28)
        rail_lay.addWidget(rail_div, 0, Qt.AlignmentFlag.AlignHCenter)
        rail_lay.addSpacing(2)

        # 3 navigation icon buttons
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        nav_defs = [
            ("workbench", "workbench", "转换工作台 (Ctrl+1)"),
            ("history", "history", "历史记录 (Ctrl+2)"),
            ("settings", "settings", "偏好设置 (Ctrl+3)"),
        ]
        for key, icon_name, tooltip in nav_defs:
            btn = QToolButton(self._nav_rail)
            btn.setObjectName(f"NavBtn_{key}")
            btn.setProperty("navRail", True)
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            btn.setFixedSize(40, 40)
            btn.setIconSize(QSize(20, 20))
            btn.setToolTip(tooltip)
            btn.clicked.connect(lambda _checked=False, k=key: self.set_current_page(k))
            self._nav_group.addButton(btn)
            self._nav_buttons[key] = btn
            rail_lay.addWidget(btn, 0, Qt.AlignmentFlag.AlignHCenter)

        rail_lay.addStretch(1)

        # Bottom quick theme toggle
        self._theme_toggle_btn = QToolButton(self._nav_rail)
        self._theme_toggle_btn.setObjectName("NavThemeToggleBtn")
        self._theme_toggle_btn.setProperty("variant", "ghost")
        self._theme_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._theme_toggle_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self._theme_toggle_btn.setFixedSize(38, 38)
        self._theme_toggle_btn.setIconSize(QSize(18, 18))
        self._theme_toggle_btn.clicked.connect(self.toggle_theme)
        rail_lay.addWidget(self._theme_toggle_btn, 0, Qt.AlignmentFlag.AlignHCenter)

        # Compact version badge
        ver_short = "v" + ".".join(__version__.split(".")[:2])
        self._version_lbl = QLabel(ver_short, self._nav_rail)
        self._version_lbl.setProperty("role", "micro")
        self._version_lbl.setProperty("mono", True)
        self._version_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._version_lbl.setToolTip(f"版本 {__version__}")
        rail_lay.addWidget(self._version_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

        root.addWidget(self._nav_rail)

        # Right QStackedWidget holding the 3 pages
        self._stack = QStackedWidget(central)
        self._stack.setObjectName("MainPageStack")

        self.workbench_page: Any = (
            workbench_page if workbench_page is not None else self._instantiate_workbench_page()
        )
        self.history_page = HistoryPage(
            history_store=self.history_store,
            theme=self._tokens,
            parent=self._stack,
        )
        self.settings_page = SettingsPage(
            config_manager=self.config_manager,
            theme=self._tokens,
            probe_ocr_on_init=probe_ocr_on_init,
            parent=self._stack,
        )

        self._stack.addWidget(self.workbench_page)
        self._stack.addWidget(self.history_page)
        self._stack.addWidget(self.settings_page)
        root.addWidget(self._stack, 1)

        self.setCentralWidget(central)

        # Push initial global options from saved preferences into workbench
        try:
            self.workbench_page.set_global_options(self.config_manager.config.to_convert_options())
        except Exception:
            pass

        # Non-blocking floating toast
        self.toast = ToastNotification(self, theme=self._tokens)

        self.set_current_page("workbench")

    def _connect_signals(self) -> None:
        self.theme_manager.theme_changed.connect(self._apply_theme)

        # WorkbenchPage contract & convenience signals
        for sig_name, handler in (
            ("start_requested", self._on_start_requested),
            ("cancel_requested", self._on_cancel_requested),
            ("preflight_requested", self._on_preflight_requested),
            ("retry_ocr_requested", self._on_retry_ocr_requested),
            ("open_output_requested", self._on_open_output_requested),
            ("reveal_output_requested", self._on_locate_file_requested),
            ("locate_output_requested", self._on_locate_file_requested),
            ("unlock_dialog_requested", self._on_unlock_requested),
            ("unlock_requested", self._on_unlock_requested),
        ):
            sig = getattr(self.workbench_page, sig_name, None)
            if sig is not None and hasattr(sig, "connect"):
                sig.connect(handler)

        # HistoryPage signals
        self.history_page.open_word_requested.connect(self._on_open_output_requested)
        self.history_page.locate_file_requested.connect(self._on_locate_file_requested)
        self.history_page.reimport_requested.connect(self._on_reimport_from_history)
        self.history_page.go_workbench_requested.connect(
            lambda: self.set_current_page("workbench")
        )

        # SettingsPage signals
        self.settings_page.theme_mode_changed.connect(self._on_settings_theme_changed)
        self.settings_page.max_workers_changed.connect(self._on_max_workers_changed)
        self.settings_page.config_changed.connect(self._on_settings_config_changed)
        self.settings_page.open_data_dir_requested.connect(self._on_open_data_dir)

    def _setup_shortcuts(self) -> None:
        QShortcut(QKeySequence("Ctrl+1"), self, activated=lambda: self.set_current_page("workbench"))
        QShortcut(QKeySequence("Ctrl+2"), self, activated=lambda: self.set_current_page("history"))
        QShortcut(QKeySequence("Ctrl+3"), self, activated=lambda: self.set_current_page("settings"))
        QShortcut(QKeySequence("Ctrl+Shift+T"), self, activated=self.toggle_theme)

    # ------------------------------------------------------------------
    # Navigation & Theme API
    # ------------------------------------------------------------------

    def current_page_key(self) -> str:
        idx = self._stack.currentIndex()
        if 0 <= idx < len(self._page_keys):
            return self._page_keys[idx]
        return "workbench"

    def set_current_page(self, key: str) -> None:
        if key not in self._page_keys:
            return
        idx = self._page_keys.index(key)
        self._stack.setCurrentIndex(idx)
        btn = self._nav_buttons.get(key)
        if btn is not None:
            btn.setChecked(True)
        if key == "history":
            self.history_page.refresh()
        self._refresh_nav_styles()

    def toggle_theme(self) -> None:
        new_tokens = self.theme_manager.toggle_light_dark()
        cfg = self.config_manager.config
        cfg.theme = new_tokens.name
        try:
            self.config_manager.save(cfg)
        except OSError:
            pass
        self.settings_page.sync_theme_mode(self.theme_manager.mode)

    def _on_settings_theme_changed(self, mode: ThemeMode) -> None:
        self.theme_manager.set_theme(mode)

    def _apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens
        self.setWindowIcon(get_brand_icon(32, theme=tokens))
        self._brand_lbl.setPixmap(get_brand_pixmap(30, theme=tokens))
        self._refresh_nav_styles()

        toggle_icon = "sun" if tokens.is_dark else "moon"
        toggle_tip = "切换至浅色主题 (Ctrl+Shift+T)" if tokens.is_dark else "切换至深色主题 (Ctrl+Shift+T)"
        self._theme_toggle_btn.setIcon(get_icon(toggle_icon, 18, theme=tokens))
        self._theme_toggle_btn.setToolTip(toggle_tip)

        if hasattr(self.workbench_page, "apply_theme"):
            try:
                self.workbench_page.apply_theme(tokens)
            except Exception:
                pass
        self.history_page.apply_theme(tokens)
        self.settings_page.apply_theme(tokens)
        self.toast.apply_theme(tokens)
        apply_win32_window_theme(self, tokens)

    def _refresh_nav_styles(self) -> None:
        t = self._tokens
        active_key = self.current_page_key()
        for key, btn in self._nav_buttons.items():
            is_active = key == active_key
            icon_col = t.accent if is_active else t.icon_default
            btn.setIcon(
                get_icon(
                    self._nav_icon_names[key],
                    size=20,
                    color=icon_col,
                    active_color=t.text_primary if not is_active else t.accent,
                    theme=t,
                )
            )
            if is_active:
                btn.setStyleSheet(
                    f"QToolButton {{"
                    f" background-color: {t.accent_soft};"
                    f" border: 1px solid {t.accent_border};"
                    f" border-radius: 9px;"
                    f"}}"
                )
            else:
                btn.setStyleSheet(
                    f"QToolButton {{"
                    f" background-color: transparent;"
                    f" border: 1px solid transparent;"
                    f" border-radius: 9px;"
                    f"}}"
                    f"QToolButton:hover {{"
                    f" background-color: {t.bg_hover};"
                    f"}}"
                )

    # ------------------------------------------------------------------
    # Settings Sync
    # ------------------------------------------------------------------

    def _on_settings_config_changed(self, cfg: AppConfig) -> None:
        if hasattr(self.workbench_page, "set_global_options"):
            try:
                self.workbench_page.set_global_options(cfg.to_convert_options())
            except Exception:
                pass

    def _on_max_workers_changed(self, max_workers: int) -> None:
        clamped = max(1, min(2, int(max_workers)))
        if self.worker_manager.max_workers == clamped:
            return
        if self._is_converting:
            self.toast.show_message(
                f"并发数已设为 {clamped}，将在下一次批量转换时生效", tone="info"
            )
            return
        if self._owns_worker_manager:
            old_wm = self.worker_manager
            self.worker_manager = WorkerManager(max_workers=clamped)
            threading.Thread(
                target=old_wm.shutdown,
                kwargs={"timeout": 1.5},
                daemon=True,
                name="inkflow-wm-swap",
            ).start()
            self.toast.show_message(f"Worker 并发进程数已更新为 {clamped}", tone="ok")

    # ------------------------------------------------------------------
    # Preflight & Memory-Only Password Unlock Flow
    # ------------------------------------------------------------------

    def add_files(self, paths: Sequence[str]) -> list[str]:
        """Programmatically enqueue PDF files into the workbench."""
        if not paths:
            return []
        self.set_current_page("workbench")
        if hasattr(self.workbench_page, "add_files"):
            return list(self.workbench_page.add_files(paths))
        return []

    def prompt_unlock_password(
        self,
        item_id: str,
        file_path: str,
        *,
        error_hint: str = "",
    ) -> Optional[tuple[str, bool]]:
        """Open modal password dialog for an encrypted PDF (never persists to disk)."""
        dlg = PasswordUnlockDialog(
            Path(file_path).name or file_path,
            error_hint=error_hint,
            theme=self._tokens,
            parent=self,
        )
        apply_win32_window_theme(dlg, self._tokens)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        pw = dlg.password()
        apply_batch = dlg.apply_to_batch()
        if not pw:
            return None

        self._item_passwords[item_id] = pw
        if apply_batch and pw not in self._batch_passwords:
            self._batch_passwords.append(pw)

        if hasattr(self.workbench_page, "submit_password"):
            self.workbench_page.submit_password(
                item_id, pw, apply_to_other_locked=apply_batch
            )
        else:
            self._submit_preflight(item_id, file_path, pw)
            if apply_batch:
                for other_id, other_path in list(self._locked_items.items()):
                    if other_id != item_id:
                        self._submit_preflight(other_id, other_path, pw)
        return pw, apply_batch

    def _on_unlock_requested(self, item_id: str, file_path: str) -> None:
        self.prompt_unlock_password(item_id, file_path)

    def _on_preflight_requested(self, item_id: str, file_path: str, password: str) -> None:
        if not item_id or not file_path:
            return
        if password:
            self._item_passwords[item_id] = password
            self._submit_preflight(item_id, file_path, password)
            return

        # If this item is already known to be locked and user triggered unlock without inline pw,
        # pop up the friendly password dialog (with batch unlock option).
        if item_id in self._locked_items:
            self.prompt_unlock_password(item_id, file_path)
            return

        effective_pw = self._item_passwords.get(item_id, "")
        self._submit_preflight(item_id, file_path, effective_pw)

    def _submit_preflight(self, item_id: str, file_path: str, password: str) -> None:
        if self._cleaned_up:
            return

        def _worker() -> None:
            used_pw = password
            try:
                pf = self.worker_manager.preflight(file_path, password=used_pw, full_scan=False)
                # Auto-try session batch passwords if needed
                if pf.needs_password and not used_pw and self._batch_passwords:
                    for cand_pw in list(self._batch_passwords):
                        retry_pf = self.worker_manager.preflight(
                            file_path, password=cand_pw, full_scan=False
                        )
                        if not retry_pf.needs_password and retry_pf.password_accepted:
                            pf = retry_pf
                            used_pw = cand_pw
                            break
            except Exception as exc:
                pf = FilePreflight(
                    file_path=file_path,
                    error_code=ErrorCode.ERR_WORKER_CRASH,
                    error_message=f"预检失败：{exc}",
                )
            if not self._cleaned_up:
                self._bridge.preflight_done.emit(item_id, file_path, pf, used_pw)

        try:
            self._preflight_pool.submit(_worker)
        except RuntimeError:
            pass

    def _on_preflight_done(
        self,
        item_id: str,
        file_path: str,
        preflight: FilePreflight,
        used_pw: str,
    ) -> None:
        if self._cleaned_up:
            return
        self._preflight_cache[item_id] = preflight

        if preflight.needs_password or preflight.error_code in (
            ErrorCode.ERR_PASSWORD_REQUIRED,
            ErrorCode.ERR_WRONG_PASSWORD,
        ):
            self._locked_items[item_id] = file_path
            if preflight.error_code == ErrorCode.ERR_WRONG_PASSWORD and used_pw:
                self._item_passwords.pop(item_id, None)
                self.toast.show_message(
                    f"「{Path(file_path).name}」密码不正确，请重新输入", tone="err"
                )
        else:
            self._locked_items.pop(item_id, None)
            if used_pw:
                self._item_passwords[item_id] = used_pw
                if hasattr(self.workbench_page, "set_item_password"):
                    try:
                        self.workbench_page.set_item_password(item_id, used_pw)
                    except Exception:
                        pass

        if hasattr(self.workbench_page, "update_item_preflight"):
            self.workbench_page.update_item_preflight(item_id, preflight)

    # ------------------------------------------------------------------
    # Conversion Batch & Single-File Force OCR Orchestration
    # ------------------------------------------------------------------

    def _on_start_requested(self, tasks: list[QueueTaskSpec]) -> None:
        if not tasks:
            self.toast.show_message("请先添加至少一个就绪的 PDF 文件", tone="warn")
            return

        # Persist current global options (never page_range or passwords)
        global_opts: ConvertOptions
        try:
            global_opts = self.workbench_page.get_global_options()
            if not isinstance(global_opts, ConvertOptions):
                global_opts = self.config_manager.config.to_convert_options()
        except Exception:
            global_opts = self.config_manager.config.to_convert_options()

        try:
            cfg = self.config_manager.config
            cfg.update_from_options(global_opts)
            self.config_manager.save(cfg)
        except OSError:
            pass

        self._launch_tasks(tasks, global_opts)

    def _on_retry_ocr_requested(self, spec: QueueTaskSpec) -> None:
        if not isinstance(spec, QueueTaskSpec) or not spec.file_path:
            return
        try:
            base_opts = self.workbench_page.get_global_options()
            if not isinstance(base_opts, ConvertOptions):
                base_opts = self.config_manager.config.to_convert_options()
        except Exception:
            base_opts = self.config_manager.config.to_convert_options()

        # Force OCR re-run must NEVER overwrite an existing .docx
        ocr_opts = (spec.options.copy() if isinstance(spec.options, ConvertOptions) else base_opts.copy())
        ocr_opts.ocr_mode = OCRMode.FORCE
        ocr_opts.conflict_policy = ConflictPolicy.AUTO_RENAME
        if spec.output_dir:
            ocr_opts.output_dir = spec.output_dir
        ocr_opts.page_range = spec.page_range
        ocr_opts.selected_pages = list(spec.selected_pages) if spec.selected_pages else None

        forced_spec = QueueTaskSpec(
            item_id=spec.item_id,
            file_path=spec.file_path,
            output_dir=spec.output_dir or ocr_opts.output_dir,
            output_path="",
            options=ocr_opts,
            page_range=spec.page_range,
            selected_pages=list(spec.selected_pages),
            password=spec.password or self._item_passwords.get(spec.item_id, ""),
            force_ocr=True,
        )
        self.toast.show_message(
            f"正在使用强制离线 OCR 重新转换「{Path(spec.file_path).name}」（自动保留原文件）",
            tone="info",
        )
        if hasattr(self.workbench_page, "mark_item_queued"):
            try:
                self.workbench_page.mark_item_queued(spec.item_id)
            except Exception:
                pass
        if hasattr(self.workbench_page, "set_batch_running"):
            try:
                self.workbench_page.set_batch_running(True)
            except Exception:
                pass
        self._launch_tasks([forced_spec], ocr_opts)

    def _launch_tasks(
        self,
        tasks: Sequence[QueueTaskSpec],
        global_opts: ConvertOptions,
    ) -> None:
        prepared: list[tuple[QueueTaskSpec, ConvertOptions, str]] = []
        for task in tasks:
            opts = (
                task.options.copy()
                if isinstance(task.options, ConvertOptions)
                else global_opts.copy()
            )
            opts.page_range = task.page_range or opts.page_range
            if task.selected_pages:
                opts.selected_pages = list(task.selected_pages)
            if task.output_dir:
                opts.output_dir = task.output_dir
            if task.force_ocr:
                opts.ocr_mode = OCRMode.FORCE
                opts.conflict_policy = ConflictPolicy.AUTO_RENAME
            pw = task.password or self._item_passwords.get(task.item_id, "")
            prepared.append((task, opts, pw))

        self._batch_cancel_flag.clear()
        self._cancelled_items.clear()
        self._is_converting = True

        concurrency = max(1, min(2, int(self.worker_manager.max_workers)))

        def _run_batch() -> None:
            ok_count = 0
            fail_count = 0
            cancel_count = 0
            first_out = ""
            stats_lock = threading.Lock()

            def _execute_one(entry: tuple[QueueTaskSpec, ConvertOptions, str]) -> None:
                nonlocal ok_count, fail_count, cancel_count, first_out
                task, opts, pw = entry
                item_id = task.item_id

                if self._cleaned_up or self._batch_cancel_flag.is_set() or item_id in self._cancelled_items:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path="",
                        status=QueueItemStatus.CANCELLED,
                        error_code=ErrorCode.ERR_CANCELLED,
                        error_message=error_message_zh(ErrorCode.ERR_CANCELLED),
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                    )
                    with stats_lock:
                        cancel_count += 1
                    if not self._cleaned_up:
                        self._bridge.task_done.emit(item_id, rep, opts.page_range)
                    return

                t0 = time.perf_counter()
                try:
                    out_path, skipped = resolve_output_path(
                        task.file_path,
                        output_dir=opts.output_dir,
                        conflict_policy=opts.conflict_policy,
                    )
                except OSError as exc:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path="",
                        status=QueueItemStatus.FAILED,
                        error_code=ErrorCode.ERR_CONVERSION_FAILED,
                        error_message=f"无法创建输出路径：{exc}",
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                        elapsed_sec=round(time.perf_counter() - t0, 3),
                    )
                    with stats_lock:
                        fail_count += 1
                    if not self._cleaned_up:
                        self._bridge.task_done.emit(item_id, rep, opts.page_range)
                    return

                if skipped:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path=str(out_path),
                        status=QueueItemStatus.DONE,
                        error_code=ErrorCode.OK,
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                        warnings=["目标文件已存在，按「跳过已有」策略保留原文件"],
                        elapsed_sec=round(time.perf_counter() - t0, 3),
                    )
                    with stats_lock:
                        ok_count += 1
                        if not first_out:
                            first_out = str(out_path)
                    if not self._cleaned_up:
                        self._bridge.task_done.emit(item_id, rep, opts.page_range)
                    return

                pf = self._preflight_cache.get(item_id)
                analyses = pf.page_analyses if (pf is not None and pf.is_full_scan) else None

                def _on_prog(prog: ConvertProgress) -> None:
                    if not self._cleaned_up:
                        self._bridge.progress_ready.emit(item_id, prog)

                try:
                    rep = self.worker_manager.convert(
                        task_id=item_id,
                        pdf_path=task.file_path,
                        output_path=out_path,
                        options=opts,
                        password=pw,
                        page_analyses=analyses,
                        on_progress=_on_prog,
                    )
                except Exception as exc:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path="",
                        status=QueueItemStatus.FAILED,
                        error_code=ErrorCode.ERR_WORKER_CRASH,
                        error_message=str(exc) or error_message_zh(ErrorCode.ERR_WORKER_CRASH),
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                        elapsed_sec=round(time.perf_counter() - t0, 3),
                    )

                with stats_lock:
                    if rep.status == QueueItemStatus.CANCELLED:
                        cancel_count += 1
                    elif rep.is_success:
                        ok_count += 1
                        if not first_out and rep.output_path:
                            first_out = rep.output_path
                    else:
                        fail_count += 1

                if not self._cleaned_up:
                    self._bridge.task_done.emit(item_id, rep, opts.page_range)

            if concurrency <= 1 or len(prepared) <= 1:
                for entry in prepared:
                    _execute_one(entry)
            else:
                with ThreadPoolExecutor(
                    max_workers=concurrency, thread_name_prefix="inkflow-batch"
                ) as pool:
                    list(pool.map(_execute_one, prepared))

            if not self._cleaned_up:
                self._bridge.batch_done.emit(ok_count, fail_count, cancel_count, first_out)

        thread = threading.Thread(target=_run_batch, name="inkflow-batch-runner", daemon=True)
        with self._batch_lock:
            self._active_batch_threads = [t for t in self._active_batch_threads if t.is_alive()]
            self._active_batch_threads.append(thread)
        thread.start()

    def _on_cancel_requested(self, item_id: str) -> None:
        if not item_id:
            self._batch_cancel_flag.set()
            self.worker_manager.cancel_all()
            self.toast.show_message("正在安全停止当前转换任务...", tone="warn")
        else:
            self._cancelled_items.add(item_id)
            self.worker_manager.cancel(item_id)
            self.toast.show_message("已发送取消请求...", tone="warn")

    def _on_progress_ready(self, item_id: str, progress: ConvertProgress) -> None:
        if self._cleaned_up:
            return
        if hasattr(self.workbench_page, "update_item_progress"):
            self.workbench_page.update_item_progress(item_id, progress)

    def _on_task_done(self, item_id: str, report: ConvertReport, page_range: str) -> None:
        if self._cleaned_up:
            return
        if hasattr(self.workbench_page, "update_item_done"):
            self.workbench_page.update_item_done(item_id, report)

        if report.status in (
            QueueItemStatus.DONE,
            QueueItemStatus.PARTIAL,
            QueueItemStatus.FAILED,
        ):
            try:
                self.history_store.add_report(report, page_range=page_range)
                if self.current_page_key() == "history":
                    self.history_page.refresh()
            except Exception:
                pass

    def _on_batch_done(
        self,
        ok_count: int,
        fail_count: int,
        cancel_count: int,
        first_out: str,
    ) -> None:
        self._is_converting = False
        if self._cleaned_up:
            return

        if cancel_count > 0 and ok_count == 0 and fail_count == 0:
            self.toast.show_message("已安全停止转换", tone="warn")
        elif fail_count == 0 and cancel_count == 0:
            self.toast.show_message(f"转换完成：共 {ok_count} 个文件全部成功", tone="ok")
        else:
            parts = []
            if ok_count:
                parts.append(f"{ok_count} 成功")
            if fail_count:
                parts.append(f"{fail_count} 失败")
            if cancel_count:
                parts.append(f"{cancel_count} 已取消")
            tone = "warn" if ok_count > 0 else "err"
            self.toast.show_message("批量任务结束：" + "，".join(parts), tone=tone)

        if (
            ok_count > 0
            and first_out
            and self.config_manager.config.open_output_after_convert
        ):
            reveal_in_explorer(first_out)

    # ------------------------------------------------------------------
    # File Opening, Re-Import & Lifecycle Safety
    # ------------------------------------------------------------------

    def _on_open_output_requested(self, path: str) -> None:
        if not path:
            return
        target = Path(path)
        if target.is_dir():
            ok = open_file_in_os(target)
        else:
            ok = open_file_in_os(target)
        if not ok:
            self.toast.show_message(f"文件不存在或已被移动：{path}", tone="warn")

    def _on_locate_file_requested(self, path: str) -> None:
        if not path:
            return
        if not reveal_in_explorer(path):
            self.toast.show_message(f"路径不存在：{path}", tone="warn")

    def _on_open_data_dir(self, path: str) -> None:
        if not open_file_in_os(path):
            self.toast.show_message(f"无法打开目录：{path}", tone="warn")

    def _on_reimport_from_history(self, source_path: str) -> None:
        if not source_path or not Path(source_path).is_file():
            self.toast.show_message("原 PDF 文件已不存在或被移动", tone="warn")
            return
        self.set_current_page("workbench")
        added = self.add_files([source_path])
        if added:
            self.toast.show_message(f"已重新导入「{Path(source_path).name}」", tone="ok")
        else:
            self.toast.show_message(f"「{Path(source_path).name}」已在当前队列中", tone="info")

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        apply_win32_window_theme(self, self._tokens)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "toast"):
            self.toast.reposition()

    def cleanup(self) -> None:
        """Idempotently stop workers, preview thread, and clear in-memory credentials."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._batch_cancel_flag.set()

        # Scrub memory-only credentials
        self._item_passwords.clear()
        self._batch_passwords.clear()
        self._locked_items.clear()

        if self._persist_geometry and not self.isMinimized():
            try:
                cfg = self.config_manager.config
                cfg.window_geometry = {
                    "width": int(self.width()),
                    "height": int(self.height()),
                }
                self.config_manager.save(cfg)
            except OSError:
                pass

        try:
            self._preflight_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

        try:
            self.worker_manager.shutdown(timeout=2.0)
        except Exception:
            pass

        try:
            self.preview_service.shutdown(timeout=2.0)
        except Exception:
            pass

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self.cleanup()
        super().closeEvent(event)


__all__ = [
    "DEFAULT_WINDOW_HEIGHT",
    "DEFAULT_WINDOW_WIDTH",
    "MIN_WINDOW_HEIGHT",
    "MIN_WINDOW_WIDTH",
    "MainWindow",
    "NAV_RAIL_WIDTH",
    "PasswordUnlockDialog",
    "open_file_in_os",
    "reveal_in_explorer",
]
