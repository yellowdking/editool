"""Application main window shell, smooth theme transition, and worker coordinator facade (``ui.shell``)."""

from __future__ import annotations

from inkflow_pdf.ui.shell.os_actions import (
    APP_NAME,
    APP_SUBTITLE,
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    NAV_RAIL_WIDTH,
    open_file_in_os,
    reveal_in_explorer,
)
from inkflow_pdf.ui.shell.dialogs_overlay import (
    PasswordUnlockDialog,
    _ThemeTransitionOverlay,
    _WorkerBridge,
    _repolish,
    _resolve_shell_window_icon,
)
from inkflow_pdf.ui.shell.theme_mixin import (
    MainWindowThemeMixin,
)
from inkflow_pdf.ui.shell.worker_mixin import (
    MainWindowWorkerMixin,
)
from inkflow_pdf.ui.shell.window import (
    MainWindow,
)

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
