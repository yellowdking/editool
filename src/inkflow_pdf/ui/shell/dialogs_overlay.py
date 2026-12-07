"""Batch password unlock dialog, Qt worker signal bridge, and cross-fade theme overlay."""

from __future__ import annotations

from pathlib import Path

import sys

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

from inkflow_pdf.core.fs_utils import (
    drain_ipc_inbox,
    get_exe_dir,
    get_ipc_inbox_dir,
    resolve_output_path,
)

from inkflow_pdf.ui.contracts import QueueTaskSpec, ThemeMode, ThemeTokens

from inkflow_pdf.ui.icons import get_brand_icon, get_brand_pixmap, get_icon

from inkflow_pdf.ui.theme import (
    ThemeManager,
    build_stylesheet,
    get_theme_manager,
    resolve_theme_tokens,
)

from inkflow_pdf.ui.widgets.common import BannerWidget, Divider, IconButton, ToastNotification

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
