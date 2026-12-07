"""Top-level MainWindow shell with navigation rail, macOS menu bar, and single-instance IPC."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import ctypes

import inspect

from pathlib import Path

import sys

import threading

from typing import Any, Optional, Sequence

from PySide6.QtCore import (
    QEasingCurve,
    QFileSystemWatcher,
    QObject,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    Signal,
)

from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)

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
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf import __version__

from inkflow_pdf.core.config import AppConfig, ConfigManager

from inkflow_pdf.core.fs_utils import (
    drain_ipc_inbox,
    get_exe_dir,
    get_ipc_inbox_dir,
    resolve_output_path,
)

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

from inkflow_pdf.ui.pages.history_page import HistoryPage

from inkflow_pdf.ui.pages.settings_page import SettingsPage

from inkflow_pdf.ui.preview_service import PreviewService

from inkflow_pdf.ui.theme import (
    ThemeManager,
    build_stylesheet,
    get_theme_manager,
    resolve_theme_tokens,
)

from inkflow_pdf.ui.widgets.common import BannerWidget, Divider, IconButton, ToastNotification

from inkflow_pdf.ui.win32_style import (
    DwmFrameState,
    apply_native_titlebar_theme,
    apply_win32_window_theme,
    interpolate_native_titlebar_theme,
)

from .os_actions import (
    APP_NAME,
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    NAV_RAIL_WIDTH,
)
from .dialogs_overlay import (
    _ThemeTransitionOverlay,
    _WorkerBridge,
    _resolve_shell_window_icon,
)
from .theme_mixin import (
    MainWindowThemeMixin,
)
from .worker_mixin import (
    MainWindowWorkerMixin,
)

class MainWindow(MainWindowThemeMixin, MainWindowWorkerMixin, QMainWindow):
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
        self._owns_config_manager = config_manager is None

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
        self._wm_swap_threads: list[threading.Thread] = []
        self._is_converting = False
        self._shortcuts: dict[str, QShortcut] = {}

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
        self._theme_animations_enabled: bool = (
            QGuiApplication.platformName().lower() != "offscreen"
        )
        self._theme_transition_duration_ms: int = 240
        self._is_preparing_theme_transition: bool = False
        self._pending_theme_snapshot: Optional[QPixmap] = None
        self._updates_suspended_for_theme: bool = False
        self._deferred_qss_pages: set[str] = set()
        self._deferred_theme_pages: set[str] = set()
        self._last_managed_qss: str = ""
        self._current_dwm_state: DwmFrameState = DwmFrameState.from_tokens(self._tokens)
        self._dwm_anim_from: DwmFrameState = self._current_dwm_state
        self._dwm_anim_to: DwmFrameState = self._current_dwm_state
        self._deferred_page_timer = QTimer(self)
        self._deferred_page_timer.setSingleShot(True)
        self._deferred_page_timer.setInterval(35)
        self._deferred_page_timer.timeout.connect(self._flush_next_deferred_page)

        self._setup_window(cfg)
        self._build_shell(workbench_page=workbench_page, probe_ocr_on_init=probe_ocr_on_init)
        self._transition_overlay = _ThemeTransitionOverlay(self.centralWidget())
        self._transition_overlay.progress_changed.connect(self._on_theme_transition_progress)
        self._transition_overlay.transition_finished.connect(self._on_theme_transition_finished)
        self._connect_signals()
        self._setup_shortcuts()
        self._setup_ipc_inbox_watcher()
        register_fn = getattr(self.theme_manager, "register_window", None)
        if callable(register_fn):
            register_fn(self)
        self._apply_theme(self.theme_manager.tokens)

    # ------------------------------------------------------------------
    # Window & Shell Construction
    # ------------------------------------------------------------------

    def _setup_window(self, cfg: AppConfig) -> None:
        self.setWindowTitle(APP_NAME)
        self.setMinimumSize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)

        w = DEFAULT_WINDOW_WIDTH
        h = DEFAULT_WINDOW_HEIGHT
        if self._persist_geometry and cfg.window_geometry:
            w = max(MIN_WINDOW_WIDTH, int(cfg.window_geometry.get("width", w)))
            h = max(MIN_WINDOW_HEIGHT, int(cfg.window_geometry.get("height", h)))

        screen = QGuiApplication.primaryScreen()
        if screen is not None and QGuiApplication.platformName().lower() != "offscreen":
            avail = screen.availableGeometry()
            if avail.width() >= 480 and avail.height() >= 480:
                min_w = min(MIN_WINDOW_WIDTH, avail.width())
                min_h = min(MIN_WINDOW_HEIGHT, avail.height())
                self.setMinimumSize(min_w, min_h)
                w = max(min_w, min(w, avail.width()))
                h = max(min_h, min(h, avail.height()))

        self.resize(w, h)
        self.setWindowIcon(_resolve_shell_window_icon(self._tokens))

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
        central.setAutoFillBackground(True)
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
        self._brand_lbl.setToolTip(f"{APP_NAME} v{__version__}")
        rail_lay.addWidget(self._brand_lbl, 0, Qt.AlignmentFlag.AlignHCenter)

        rail_div = Divider(Qt.Orientation.Horizontal, self._nav_rail)
        rail_div.setFixedWidth(28)
        rail_lay.addWidget(rail_div, 0, Qt.AlignmentFlag.AlignHCenter)
        rail_lay.addSpacing(2)

        # 3 navigation icon buttons
        mod_label = "⌘" if sys.platform == "darwin" else "Ctrl+"
        self._nav_group = QButtonGroup(self)
        self._nav_group.setExclusive(True)
        nav_defs = [
            ("workbench", "workbench", f"工作台 ({mod_label}1)"),
            ("history", "history", f"历史记录 ({mod_label}2)"),
            ("settings", "settings", f"设置 ({mod_label}3)"),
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

        # Push initial global options & after-convert action from saved preferences into workbench
        self._push_config_options_to_workbench(self.config_manager.config)
        self._sync_workbench_after_convert_action(self.config_manager.config.after_convert_action)

        # Non-blocking floating toast
        self.toast = ToastNotification(self, theme=self._tokens)

        if sys.platform == "darwin":
            self._setup_macos_menu_bar()

        self.set_current_page("workbench")

    def _connect_signals(self) -> None:
        about_to_change = getattr(self.theme_manager, "theme_about_to_change", None)
        if about_to_change is not None and hasattr(about_to_change, "connect"):
            about_to_change.connect(self._on_theme_about_to_change)
        self.theme_manager.theme_changed.connect(self._apply_theme)

        # WorkbenchPage contract & convenience signals (safe getattr binding)
        for sig_name, handler in (
            ("start_requested", self._on_start_requested),
            ("cancel_requested", self._on_cancel_requested),
            ("preflight_requested", self._on_preflight_requested),
            ("retry_ocr_requested", self._on_retry_ocr_requested),
            ("open_output_requested", self._on_open_output_requested),
            ("open_source_requested", self._on_open_source_requested),
            ("reveal_output_requested", self._on_locate_file_requested),
            ("locate_output_requested", self._on_locate_file_requested),
            ("unlock_dialog_requested", self._on_unlock_requested),
            ("unlock_requested", self._on_unlock_requested),
            ("items_removed", self._on_items_removed),
            ("toast_requested", self._on_toast_requested),
            ("after_convert_action_changed", self._on_workbench_after_action_changed),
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
        self.settings_page.after_convert_action_changed.connect(
            self._on_settings_after_action_changed
        )
        self.settings_page.portable_mode_changed.connect(self._on_portable_mode_changed)
        self.settings_page.toast_requested.connect(self._on_toast_requested)
        self.settings_page.open_data_dir_requested.connect(self._on_open_data_dir)

    def _setup_macos_menu_bar(self) -> None:
        menu_bar = self.menuBar()
        if menu_bar is None:
            return

        file_menu = menu_bar.addMenu("文件")
        act_open = QAction("打开文件...", self)
        act_open.setShortcut(QKeySequence("Ctrl+O"))
        act_open.triggered.connect(self.trigger_add_files)
        file_menu.addAction(act_open)

        act_folder = QAction("添加文件夹...", self)
        act_folder.setShortcut(QKeySequence("Ctrl+Shift+O"))
        act_folder.triggered.connect(self.trigger_add_folder)
        file_menu.addAction(act_folder)

        file_menu.addSeparator()

        act_start = QAction("开始转换", self)
        act_start.setShortcut(QKeySequence("Ctrl+Return"))
        act_start.triggered.connect(self.trigger_start_conversion)
        file_menu.addAction(act_start)

        act_stop = QAction("停止转换", self)
        act_stop.triggered.connect(self.trigger_stop_conversion)
        file_menu.addAction(act_stop)

        act_prefs = QAction("设置...", self)
        act_prefs.setMenuRole(QAction.MenuRole.PreferencesRole)
        act_prefs.setShortcut(QKeySequence("Ctrl+,"))
        act_prefs.triggered.connect(lambda: self.set_current_page("settings"))
        file_menu.addAction(act_prefs)

        act_about = QAction(f"关于 {APP_NAME}", self)
        act_about.setMenuRole(QAction.MenuRole.AboutRole)
        act_about.triggered.connect(self._show_about_dialog)
        file_menu.addAction(act_about)

        act_quit = QAction(f"退出 {APP_NAME}", self)
        act_quit.setMenuRole(QAction.MenuRole.QuitRole)
        act_quit.triggered.connect(self.close)
        file_menu.addAction(act_quit)

        edit_menu = menu_bar.addMenu("编辑")
        act_paste = QAction("粘贴", self)
        act_paste.setShortcut(QKeySequence.StandardKey.Paste)
        act_paste.triggered.connect(self._trigger_edit_paste)
        edit_menu.addAction(act_paste)

        act_select_all = QAction("全选", self)
        act_select_all.setShortcut(QKeySequence.StandardKey.SelectAll)
        act_select_all.triggered.connect(self._trigger_edit_select_all)
        edit_menu.addAction(act_select_all)

        act_clear = QAction("清空", self)
        act_clear.triggered.connect(self._trigger_edit_clear)
        edit_menu.addAction(act_clear)

    def _show_about_dialog(self) -> None:
        QMessageBox.about(self, APP_NAME, f"{APP_NAME} v{__version__}")

    def _trigger_edit_paste(self) -> None:
        fw = QApplication.focusWidget()
        if fw is not None and hasattr(fw, "paste"):
            fw.paste()
            return
        clipboard = QApplication.clipboard()
        if clipboard is None:
            return
        md = clipboard.mimeData()
        if md is not None and md.hasUrls():
            paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile() and u.toLocalFile()]
            if paths:
                self.add_files(paths)

    def _trigger_edit_select_all(self) -> None:
        fw = QApplication.focusWidget()
        if fw is not None and hasattr(fw, "selectAll"):
            fw.selectAll()
            return
        fn = getattr(self.workbench_page, "select_all", None)
        if callable(fn):
            fn()

    def _trigger_edit_clear(self) -> None:
        fw = QApplication.focusWidget()
        if isinstance(fw, QLineEdit):
            fw.clear()
            return
        if self.current_page_key() == "workbench":
            for attr in ("clear_queue", "_clear_queue"):
                fn = getattr(self.workbench_page, attr, None)
                if callable(fn):
                    fn()
                    return

    def _setup_shortcuts(self) -> None:
        menu_bound_on_mac = {"add_files", "add_folder", "start_return"} if sys.platform == "darwin" else set()
        defs = [
            ("nav_workbench", "Ctrl+1", lambda: self.set_current_page("workbench")),
            ("nav_history", "Ctrl+2", lambda: self.set_current_page("history")),
            ("nav_settings", "Ctrl+3", lambda: self.set_current_page("settings")),
            ("toggle_theme", "Ctrl+Shift+T", self.toggle_theme),
            ("add_files", "Ctrl+O", self.trigger_add_files),
            ("add_folder", "Ctrl+Shift+O", self.trigger_add_folder),
            ("start_return", "Ctrl+Return", self.trigger_start_conversion),
            ("start_enter", "Ctrl+Enter", self.trigger_start_conversion),
            ("stop_escape", "Esc", self._on_escape_shortcut),
            ("history_search", "Ctrl+F", self.trigger_focus_search),
        ]
        for name, seq, callback in defs:
            key_seq = QKeySequence() if name in menu_bound_on_mac else QKeySequence(seq)
            sc = QShortcut(key_seq, self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(callback)
            self._shortcuts[name] = sc

    def _setup_ipc_inbox_watcher(self) -> None:
        self._ipc_watcher = QFileSystemWatcher(self)
        self._ipc_watcher.directoryChanged.connect(self._on_ipc_directory_changed)
        self._sync_ipc_watch_dir()

        self._ipc_poll_timer = QTimer(self)
        self._ipc_poll_timer.setInterval(750)
        self._ipc_poll_timer.timeout.connect(self._on_ipc_poll_tick)
        self._ipc_poll_timer.start()

    def _sync_ipc_watch_dir(self) -> None:
        if self._cleaned_up:
            return
        try:
            inbox_dir = str(get_ipc_inbox_dir())
            watched = set(self._ipc_watcher.directories())
            if inbox_dir not in watched:
                if watched:
                    self._ipc_watcher.removePaths(list(watched))
                self._ipc_watcher.addPath(inbox_dir)
        except OSError:
            pass

    def _on_ipc_directory_changed(self, _path: str) -> None:
        if not self._cleaned_up:
            self.process_ipc_inbox()

    def _on_ipc_poll_tick(self) -> None:
        if self._cleaned_up:
            return
        self._sync_ipc_watch_dir()
        self.process_ipc_inbox()

    def _restore_and_activate_window(self) -> None:
        """Restore minimized window and bring to foreground via Qt + Win32 user32."""
        if self.isMinimized():
            self.showNormal()
        elif not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()

        if (
            sys.platform == "win32"
            and QGuiApplication.platformName().lower() != "offscreen"
        ):
            try:
                hwnd = int(self.winId())
                if hwnd:
                    user32 = ctypes.WinDLL("user32", use_last_error=True)
                    SW_RESTORE = 9
                    if user32.IsIconic(ctypes.c_void_p(hwnd)):
                        user32.ShowWindow(ctypes.c_void_p(hwnd), SW_RESTORE)
                    user32.SetForegroundWindow(ctypes.c_void_p(hwnd))
            except Exception:
                pass

    def process_ipc_inbox(self) -> list[str]:
        """Drain single-instance IPC inbox, wake window, and append dropped files/folders."""
        if self._cleaned_up:
            return []
        paths, should_focus = drain_ipc_inbox()
        if not should_focus and not paths:
            return []

        self._restore_and_activate_window()
        if paths:
            self.set_current_page("workbench")
            added = self.add_files(paths)
            if added:
                self.toast.show_message(f"已导入 {len(added)} 个 PDF 文件", tone="ok")
            return added
        return []

    # ------------------------------------------------------------------
    # Global Shortcut Actions
    # ------------------------------------------------------------------

    def trigger_add_files(self) -> None:
        self.set_current_page("workbench")
        fn = getattr(self.workbench_page, "prompt_add_files", None)
        if callable(fn):
            fn()

    def trigger_add_folder(self) -> None:
        self.set_current_page("workbench")
        fn = getattr(self.workbench_page, "prompt_add_folder", None)
        if callable(fn):
            fn()

    def trigger_start_conversion(self) -> None:
        if self._is_converting:
            return
        if self.current_page_key() != "workbench":
            self.set_current_page("workbench")
        fn = getattr(self.workbench_page, "request_start_conversion", None)
        if callable(fn):
            fn()

    def trigger_stop_conversion(self) -> None:
        if not self._is_converting:
            return
        fn = getattr(self.workbench_page, "request_stop_conversion", None)
        if callable(fn):
            fn()
        if not self._batch_cancel_flag.is_set():
            self._on_cancel_requested("")

    def _on_escape_shortcut(self) -> None:
        if self._is_converting:
            self.trigger_stop_conversion()
            return
        if self.current_page_key() == "workbench":
            fn = getattr(self.workbench_page, "handle_escape", None)
            if callable(fn):
                fn()

    def trigger_focus_search(self) -> None:
        if self.current_page_key() == "history":
            self.history_page.focus_search()

    # ------------------------------------------------------------------
    # Navigation & Theme API
    # ------------------------------------------------------------------

    def current_page_key(self) -> str:
        idx = self._stack.currentIndex()
        if 0 <= idx < len(self._page_keys):
            return self._page_keys[idx]
        return "workbench"

    def _page_widget(self, key: str) -> Optional[QWidget]:
        if key == "workbench":
            return self.workbench_page
        if key == "history":
            return self.history_page
        if key == "settings":
            return self.settings_page
        return None

    def set_current_page(self, key: str) -> None:
        if key not in self._page_keys:
            return
        self._flush_deferred_page(key)
        idx = self._page_keys.index(key)
        self._stack.setCurrentIndex(idx)
        btn = self._nav_buttons.get(key)
        if btn is not None:
            btn.setChecked(True)
        if key == "history":
            self.history_page.refresh()
        self._refresh_nav_styles()

    # ------------------------------------------------------------------
    # Settings Sync
    # ------------------------------------------------------------------

    def _sync_workbench_after_convert_action(self, action: str) -> None:
        set_fn = getattr(self.workbench_page, "set_after_convert_action", None)
        if callable(set_fn):
            try:
                set_fn(action)
            except Exception:
                pass

    def _push_config_options_to_workbench(self, cfg: AppConfig) -> None:
        if not hasattr(self.workbench_page, "set_global_options"):
            return
        try:
            opts = cfg.to_convert_options()
            for attr in ("ocr_provider", "ocr_model"):
                if hasattr(cfg, attr) and not hasattr(opts, attr):
                    setattr(opts, attr, getattr(cfg, attr))
            self.workbench_page.set_global_options(opts)
        except Exception:
            pass

    def _on_settings_config_changed(self, cfg: AppConfig) -> None:
        self._push_config_options_to_workbench(cfg)
        self._sync_workbench_after_convert_action(cfg.after_convert_action)

    def _on_settings_after_action_changed(self, action: str) -> None:
        self._sync_workbench_after_convert_action(action)

    def _on_workbench_after_action_changed(self, action: str) -> None:
        cfg = self.config_manager.config
        cfg.after_convert_action = action
        try:
            self.config_manager.save(cfg)
        except OSError:
            pass
        self.settings_page.sync_after_convert_action(cfg.after_convert_action)

    def _on_portable_mode_changed(self, _enabled: bool, data_dir: str) -> None:
        if self._owns_config_manager and data_dir:
            self.config_manager.path = Path(data_dir) / "config.json"
            try:
                self.config_manager.save(self.config_manager.config)
            except OSError:
                pass
        self._sync_ipc_watch_dir()

    def _on_toast_requested(self, message: str, tone: str) -> None:
        if message:
            self.toast.show_message(message, tone=tone or "info")

    def _on_items_removed(self, item_ids: list[str]) -> None:
        """Scrub all in-memory credentials and preflight caches for removed queue items."""
        if not item_ids:
            return
        for raw_id in item_ids:
            iid = str(raw_id)
            self._item_passwords.pop(iid, None)
            self._locked_items.pop(iid, None)
            self._preflight_cache.pop(iid, None)
            self._cancelled_items.discard(iid)
        if not self._item_passwords and not self._locked_items:
            self._batch_passwords.clear()

    def _on_max_workers_changed(self, max_workers: int) -> None:
        clamped = max(1, min(2, int(max_workers)))
        if self.worker_manager.max_workers == clamped:
            return
        if self._is_converting:
            self.toast.show_message(
                f"并发数已设为 {clamped}，下次转换生效", tone="info"
            )
            return
        if self._owns_worker_manager:
            old_wm = self.worker_manager
            self.worker_manager = WorkerManager(max_workers=clamped)
            swap_thread = threading.Thread(
                target=old_wm.shutdown,
                kwargs={"timeout": 1.5},
                daemon=True,
                name="inkflow-wm-swap",
            )
            self._wm_swap_threads = [t for t in self._wm_swap_threads if t.is_alive()]
            self._wm_swap_threads.append(swap_thread)
            swap_thread.start()
            self.toast.show_message(f"并发数已设为 {clamped}", tone="ok")
