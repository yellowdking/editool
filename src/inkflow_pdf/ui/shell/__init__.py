"""Application main window shell, smooth theme transition, and worker coordinator facade (``ui.shell``)."""

from __future__ import annotations

from .os_actions import (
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
from .dialogs_overlay import (
    PasswordUnlockDialog,
)
from .theme_mixin import (
    MainWindowThemeMixin,
)
from .worker_mixin import (
    MainWindowWorkerMixin,
)
from .window import (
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
