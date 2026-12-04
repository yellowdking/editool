"""Main application shell (``MainWindow``) orchestrating navigation, themes,
isolated ``WorkerManager`` preflight/conversion, password unlock, history,
and zombie-free shutdown for EdiTool.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ctypes
import inspect
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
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
from inkflow_pdf.ui.contracts import QueueTaskSpec, ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_brand_icon, get_brand_pixmap, get_icon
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
from inkflow_pdf.ui.widgets.drop_zone import collect_pdf_paths
from inkflow_pdf.ui.win32_style import (
    DwmFrameState,
    apply_native_titlebar_theme,
    apply_win32_window_theme,
    interpolate_native_titlebar_theme,
)

APP_NAME = "EdiTool"
APP_SUBTITLE = "PDF 转 Word"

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
            subprocess.run(["open", str(target)], check=False, timeout=5)
        else:
            subprocess.run(["xdg-open", str(target)], check=False, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def reveal_in_explorer(path: str | Path) -> bool:
    """Highlight ``path`` in Windows Explorer or macOS Finder (or open parent directory)."""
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
        if sys.platform == "darwin":
            try:
                subprocess.run(["open", "-R", str(target)], check=False, timeout=5)
                return True
            except (OSError, subprocess.SubprocessError):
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
        self.setWindowTitle("解锁 PDF")
        self.setModal(True)
        self.setMinimumWidth(380)
        self.setMaximumWidth(460)

        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        title = QLabel(f"解锁「{file_name}」", self)
        title.setProperty("role", "page-title")
        title.setWordWrap(True)
        root.addWidget(title)

        if error_hint:
            err_banner = BannerWidget(error_hint, tone="err", theme=self._tokens, parent=self)
            root.addWidget(err_banner)

        pw_row = QHBoxLayout()
        pw_row.setContentsMargins(0, 0, 0, 0)
        pw_row.setSpacing(6)

        self._pw_edit = QLineEdit(self)
        self._pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._pw_edit.setPlaceholderText("输入打开密码")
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

        self._batch_chk = QCheckBox("应用到同批加密文件", self)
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

        self._ok_btn = QPushButton("解锁", self)
        self._ok_btn.setProperty("variant", "primary")
        self._ok_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ok_btn.setDefault(True)
        self._ok_btn.clicked.connect(self._on_accept)
        btn_row.addWidget(self._ok_btn)
        root.addLayout(btn_row)

        self._pw_edit.setFocus()

        if not self.styleSheet():
            mgr = get_theme_manager()
            if mgr is not None and mgr.tokens == self._tokens:
                self.setStyleSheet(mgr.stylesheet)
            else:
                self.setStyleSheet(build_stylesheet(self._tokens))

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


def _resolve_shell_window_icon(tokens: ThemeTokens) -> QIcon:
    """Prefer multi-resolution ``packaging/assets/app.ico`` when available."""
    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        candidates.append(mp / "packaging" / "assets" / "app.ico")
        candidates.append(mp / "app.ico")
    exe_dir = get_exe_dir()
    candidates.append(exe_dir / "packaging" / "assets" / "app.ico")
    candidates.append(Path(__file__).resolve().parents[3] / "packaging" / "assets" / "app.ico")

    for ico_path in candidates:
        try:
            if ico_path.is_file():
                icon = QIcon(str(ico_path))
                if not icon.isNull():
                    return icon
        except OSError:
            continue
    return get_brand_icon(32, theme=tokens)


# ---------------------------------------------------------------------------
# Theme Transition Cross-Fade Overlay
# ---------------------------------------------------------------------------


def _repolish(widget: QWidget) -> None:
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)


class _ThemeTransitionOverlay(QWidget):
    """Non-interactive snapshot overlay that fades out smoothly on theme changes."""

    progress_changed = Signal(float)
    transition_finished = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("ThemeTransitionOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._snapshot: QPixmap = QPixmap()
        self._opacity: float = 0.0
        self._pre_tint_color: QColor = QColor()
        self._pre_tint_alpha: float = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.setDuration(240)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._anim.valueChanged.connect(self._on_anim_value_changed)
        self._anim.finished.connect(self._on_anim_finished)
        self.hide()

    def opacity(self) -> float:
        return self._opacity

    def _on_anim_value_changed(self, value: object) -> None:
        try:
            self._opacity = max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            self._opacity = 0.0
        self.progress_changed.emit(1.0 - self._opacity)
        self.update()

    def _on_anim_finished(self) -> None:
        self._opacity = 0.0
        self._pre_tint_alpha = 0.0
        self._pre_tint_color = QColor()
        self._snapshot = QPixmap()
        self.hide()
        self.progress_changed.emit(1.0)
        self.transition_finished.emit()

    def prepare_pre_swap(
        self, pixmap: QPixmap, tint_hex: str, initial_progress: float = 0.05
    ) -> None:
        if pixmap.isNull():
            return
        self._anim.stop()
        self._snapshot = pixmap
        self._opacity = 1.0
        self._pre_tint_color = QColor(tint_hex)
        self._pre_tint_alpha = max(0.0, min(0.25, float(initial_progress)))
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())
        self.raise_()
        self.show()
        self.progress_changed.emit(float(initial_progress))
        self.repaint()

    def start_fade(
        self,
        pixmap: QPixmap,
        duration_ms: int = 240,
        *,
        start_opacity: float = 0.92,
    ) -> None:
        if pixmap.isNull():
            self.stop_immediately()
            return
        self._anim.stop()
        self._pre_tint_alpha = 0.0
        self._pre_tint_color = QColor()
        self._snapshot = pixmap
        start_val = max(0.05, min(1.0, float(start_opacity)))
        self._opacity = start_val
        parent = self.parentWidget()
        if parent is not None:
            self.setGeometry(parent.rect())
        self.raise_()
        self.show()
        self._anim.setStartValue(start_val)
        self._anim.setEndValue(0.0)
        self._anim.setDuration(max(1, int(duration_ms)))
        self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._anim.start()
        self.progress_changed.emit(1.0 - start_val)
        self.repaint()

    def stop_immediately(self) -> None:
        self._anim.stop()
        self._opacity = 0.0
        self._pre_tint_alpha = 0.0
        self._pre_tint_color = QColor()
        self._snapshot = QPixmap()
        self.hide()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802
        if self._snapshot.isNull() or self._opacity <= 0.001:
            return
        painter = QPainter(self)
        painter.setOpacity(self._opacity)
        dpr = self._snapshot.devicePixelRatio() or 1.0
        snap_w = round(self._snapshot.width() / dpr)
        snap_h = round(self._snapshot.height() / dpr)
        if snap_w == self.width() and snap_h == self.height():
            painter.drawPixmap(0, 0, self._snapshot)
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawPixmap(self.rect(), self._snapshot)
        if self._pre_tint_alpha > 0.001 and self._pre_tint_color.isValid():
            tint = QColor(self._pre_tint_color)
            tint.setAlphaF(self._pre_tint_alpha)
            painter.setOpacity(1.0)
            painter.fillRect(self.rect(), tint)
        painter.end()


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

    def toggle_theme(self) -> None:
        new_tokens = self.theme_manager.toggle_light_dark()
        cfg = self.config_manager.config
        cfg.theme = new_tokens.name
        try:
            self.config_manager.save(cfg)
        except OSError:
            pass
        self.settings_page.sync_theme_mode(self.theme_manager.mode)

    def set_theme_animation_enabled(
        self, enabled: bool, *, duration_ms: int = 240
    ) -> None:
        self._theme_animations_enabled = bool(enabled)
        self._theme_transition_duration_ms = max(1, int(duration_ms))
        if not self._theme_animations_enabled:
            self._is_preparing_theme_transition = False
            if hasattr(self, "_transition_overlay"):
                self._transition_overlay.stop_immediately()
            self._pending_theme_snapshot = None
            self._flush_all_deferred_pages()

    def is_theme_transition_active(self) -> bool:
        return (
            hasattr(self, "_transition_overlay")
            and self._transition_overlay.isVisible()
            and self._transition_overlay.opacity() > 0.001
        )

    def defers_native_titlebar_sync(self) -> bool:
        return bool(
            self._is_preparing_theme_transition or self.is_theme_transition_active()
        )

    def apply_managed_stylesheet(self, stylesheet: str) -> None:
        self._last_managed_qss = stylesheet
        if self.styleSheet():
            self.setStyleSheet("")
        self._nav_rail.setStyleSheet(stylesheet)
        if self._is_preparing_theme_transition:
            active_key = self.current_page_key()
            for key in self._page_keys:
                page = self._page_widget(key)
                if page is None:
                    continue
                if key == active_key:
                    page.setStyleSheet(stylesheet)
                    self._deferred_qss_pages.discard(key)
                else:
                    self._deferred_qss_pages.add(key)
        else:
            self._deferred_qss_pages.clear()
            for key in self._page_keys:
                page = self._page_widget(key)
                if page is not None:
                    page.setStyleSheet(stylesheet)

    def _on_theme_about_to_change(self, new_tokens: ThemeTokens) -> None:
        if (
            self._cleaned_up
            or not self._theme_animations_enabled
            or not self.isVisible()
            or new_tokens.name == self._tokens.name
        ):
            return
        central = self.centralWidget()
        if central is None:
            return
        self._deferred_page_timer.stop()
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        size = central.size()
        snap = QPixmap(
            max(1, round(size.width() * dpr)),
            max(1, round(size.height() * dpr)),
        )
        snap.setDevicePixelRatio(dpr)
        snap.fill(Qt.GlobalColor.transparent)
        central.render(snap)
        self._transition_overlay.stop_immediately()
        self._dwm_anim_from = self._current_dwm_state
        self._dwm_anim_to = DwmFrameState.from_tokens(new_tokens)
        self._is_preparing_theme_transition = True
        self._pending_theme_snapshot = snap
        self._transition_overlay.prepare_pre_swap(
            snap, new_tokens.bg_canvas, initial_progress=0.05
        )
        central.setUpdatesEnabled(False)
        self._updates_suspended_for_theme = True

    def _on_settings_theme_changed(self, mode: ThemeMode) -> None:
        self.theme_manager.set_theme(mode)

    def _apply_theme_to_page(self, key: str, tokens: ThemeTokens) -> None:
        page = self._page_widget(key)
        if page is None:
            return
        apply_fn = getattr(page, "apply_theme", None)
        if callable(apply_fn):
            if key == "workbench":
                try:
                    apply_fn(tokens)
                except Exception:
                    pass
            else:
                apply_fn(tokens)
        if key == "settings":
            scroll_host = getattr(self.settings_page, "_scroll_host", None)
            if scroll_host is not None:
                scroll_host.setAutoFillBackground(True)

    def _flush_deferred_page(self, key: str) -> None:
        if self._cleaned_up:
            return
        if key in self._deferred_qss_pages:
            self._deferred_qss_pages.discard(key)
            page = self._page_widget(key)
            if page is not None and self._last_managed_qss:
                if page.styleSheet() != self._last_managed_qss:
                    page.setStyleSheet(self._last_managed_qss)
        if key in self._deferred_theme_pages:
            self._deferred_theme_pages.discard(key)
            self._apply_theme_to_page(key, self._tokens)

    def _flush_next_deferred_page(self) -> None:
        if self._cleaned_up:
            return
        pending = [
            k
            for k in self._page_keys
            if k in self._deferred_qss_pages or k in self._deferred_theme_pages
        ]
        if not pending:
            return
        self._flush_deferred_page(pending[0])
        if any(
            k in self._deferred_qss_pages or k in self._deferred_theme_pages
            for k in self._page_keys
        ):
            self._deferred_page_timer.start(35)

    def _flush_all_deferred_pages(self) -> None:
        if hasattr(self, "_deferred_page_timer"):
            self._deferred_page_timer.stop()
        for key in self._page_keys:
            self._flush_deferred_page(key)

    def _on_theme_transition_progress(self, progress: float) -> None:
        if self._cleaned_up:
            return
        self._current_dwm_state = interpolate_native_titlebar_theme(
            self, self._dwm_anim_from, self._dwm_anim_to, progress
        )

    def _on_theme_transition_finished(self) -> None:
        if self._cleaned_up:
            return
        if sys.platform == "win32":
            apply_win32_window_theme(self, self._tokens, force=True)
        else:
            apply_native_titlebar_theme(self, self._tokens)
        self._current_dwm_state = DwmFrameState.from_tokens(self._tokens)
        if self._deferred_qss_pages or self._deferred_theme_pages:
            self._deferred_page_timer.start(35)

    def _apply_theme(self, tokens: ThemeTokens) -> None:
        was_preparing = self._is_preparing_theme_transition
        try:
            self._tokens = tokens
            self.setWindowIcon(_resolve_shell_window_icon(tokens))
            self._brand_lbl.setPixmap(get_brand_pixmap(30, theme=tokens))
            self._refresh_nav_styles()

            mod_label = "⌘" if sys.platform == "darwin" else "Ctrl+"
            toggle_icon = "sun" if tokens.is_dark else "moon"
            toggle_tip = (
                f"切换至浅色主题 ({mod_label}Shift+T)"
                if tokens.is_dark
                else f"切换至深色主题 ({mod_label}Shift+T)"
            )
            self._theme_toggle_btn.setIcon(get_icon(toggle_icon, 18, theme=tokens))
            self._theme_toggle_btn.setToolTip(toggle_tip)

            active_key = self.current_page_key()
            if was_preparing:
                self._deferred_theme_pages.discard(active_key)
                self._apply_theme_to_page(active_key, tokens)
                for key in self._page_keys:
                    if key != active_key:
                        self._deferred_theme_pages.add(key)
                if active_key == "settings" and hasattr(self.settings_page, "_theme_segment"):
                    finish_fn = getattr(
                        self.settings_page._theme_segment,
                        "finish_pill_animation_immediately",
                        None,
                    )
                    if callable(finish_fn):
                        finish_fn()
            else:
                self._deferred_theme_pages.clear()
                for key in self._page_keys:
                    self._apply_theme_to_page(key, tokens)

            self.toast.apply_theme(tokens)
            if not was_preparing:
                apply_native_titlebar_theme(self, tokens)
                self._current_dwm_state = DwmFrameState.from_tokens(tokens)
        finally:
            self._is_preparing_theme_transition = False
            if self._updates_suspended_for_theme:
                self._updates_suspended_for_theme = False
                central = self.centralWidget()
                if central is not None:
                    central.setUpdatesEnabled(True)
            snap = self._pending_theme_snapshot
            self._pending_theme_snapshot = None
            if (
                snap is not None
                and not snap.isNull()
                and not self._cleaned_up
                and hasattr(self, "_transition_overlay")
            ):
                self._transition_overlay.start_fade(
                    snap,
                    duration_ms=self._theme_transition_duration_ms,
                    start_opacity=0.92,
                )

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
            if btn.styleSheet():
                btn.setStyleSheet("")
            _repolish(btn)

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
            for attr in ("ocr_provider", "ocr_hub_url", "ocr_hub_key", "ocr_hub_model"):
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

    # ------------------------------------------------------------------
    # Preflight & Memory-Only Password Unlock Flow
    # ------------------------------------------------------------------

    def add_files(self, paths: Sequence[str]) -> list[str]:
        """Programmatically enqueue PDF files or folders into the workbench."""
        if not paths:
            return []
        expanded: list[str] = []
        for raw in paths:
            if not raw:
                continue
            p = Path(raw)
            try:
                if p.is_dir():
                    expanded.extend(collect_pdf_paths([p]))
                    continue
            except OSError:
                pass
            expanded.append(str(raw))
        if not expanded:
            return []
        self.set_current_page("workbench")
        if hasattr(self.workbench_page, "add_files"):
            return list(self.workbench_page.add_files(expanded))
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
        apply_native_titlebar_theme(dlg, self._tokens)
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
                if used_pw in self._batch_passwords and not any(
                    v == used_pw for v in self._item_passwords.values()
                ):
                    self._batch_passwords.remove(used_pw)
                if hasattr(self.workbench_page, "set_item_password"):
                    try:
                        self.workbench_page.set_item_password(item_id, "")
                    except Exception:
                        pass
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
            f"正在强制 OCR 重转「{Path(spec.file_path).name}」",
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
                analyses = (
                    list(pf.page_analyses)
                    if (pf is not None and pf.page_analyses)
                    else None
                )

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
            self.toast.show_message("正在停止...", tone="warn")
        else:
            self._cancelled_items.add(item_id)
            self.worker_manager.cancel(item_id)
            self.toast.show_message("已取消", tone="warn")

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
            self.toast.show_message("已停止", tone="warn")
        elif fail_count == 0 and cancel_count == 0:
            self.toast.show_message(f"已完成 {ok_count} 个文件", tone="ok")
        else:
            parts = []
            if ok_count:
                parts.append(f"{ok_count} 成功")
            if fail_count:
                parts.append(f"{fail_count} 失败")
            if cancel_count:
                parts.append(f"{cancel_count} 已取消")
            tone = "warn" if ok_count > 0 else "err"
            self.toast.show_message("转换结束：" + "，".join(parts), tone=tone)

        if ok_count > 0 and first_out:
            action = self.config_manager.config.after_convert_action
            total_tasks = ok_count + fail_count + cancel_count
            if action == "open_word_single":
                if total_tasks == 1 and ok_count == 1:
                    open_file_in_os(first_out)
                else:
                    reveal_in_explorer(first_out)
            elif action == "open_dir":
                reveal_in_explorer(first_out)

    # ------------------------------------------------------------------
    # File Opening, Re-Import & Lifecycle Safety
    # ------------------------------------------------------------------

    def _on_open_source_requested(self, path: str) -> None:
        if not path:
            return
        if not open_file_in_os(path):
            self.toast.show_message(f"源 PDF 文件不存在或已被移动：{path}", tone="warn")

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
        if not self.defers_native_titlebar_sync():
            apply_native_titlebar_theme(self, self._tokens)
            self._current_dwm_state = DwmFrameState.from_tokens(self._tokens)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "toast"):
            self.toast.reposition()
        if hasattr(self, "_transition_overlay") and self._transition_overlay.isVisible():
            central = self.centralWidget()
            if central is not None:
                self._transition_overlay.setGeometry(central.rect())

    def cleanup(self) -> None:
        """Idempotently stop workers, preview thread, IPC watcher, and clear credentials."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._batch_cancel_flag.set()

        if hasattr(self, "_deferred_page_timer"):
            try:
                self._deferred_page_timer.stop()
            except Exception:
                pass
        self._deferred_qss_pages.clear()
        self._deferred_theme_pages.clear()
        self._is_preparing_theme_transition = False
        if hasattr(self, "_transition_overlay"):
            try:
                self._transition_overlay.stop_immediately()
            except Exception:
                pass
        self._pending_theme_snapshot = None
        if self._updates_suspended_for_theme:
            self._updates_suspended_for_theme = False
            central = self.centralWidget()
            if central is not None:
                try:
                    central.setUpdatesEnabled(True)
                except Exception:
                    pass
        unregister_fn = getattr(getattr(self, "theme_manager", None), "unregister_window", None)
        if callable(unregister_fn):
            try:
                unregister_fn(self)
            except Exception:
                pass

        # Stop IPC inbox timer & filesystem watcher
        if hasattr(self, "_ipc_poll_timer"):
            try:
                self._ipc_poll_timer.stop()
            except Exception:
                pass
        if hasattr(self, "_ipc_watcher"):
            try:
                watched = list(self._ipc_watcher.directories())
                if watched:
                    self._ipc_watcher.removePaths(watched)
            except Exception:
                pass

        # Scrub memory-only credentials & caches
        self._item_passwords.clear()
        self._batch_passwords.clear()
        self._locked_items.clear()
        self._preflight_cache.clear()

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

        # Synchronously join any in-flight old_wm shutdown threads from concurrency swaps
        for swap_thread in list(self._wm_swap_threads):
            if swap_thread.is_alive():
                try:
                    swap_thread.join(timeout=2.5)
                except Exception:
                    pass
        self._wm_swap_threads.clear()

        with self._batch_lock:
            batch_threads = list(self._active_batch_threads)
            self._active_batch_threads.clear()
        for bt in batch_threads:
            if bt.is_alive():
                try:
                    bt.join(timeout=1.0)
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
