"""Main PDF-to-Word workbench page facade (``ui.workbench``)."""

from __future__ import annotations

from .capture_mixin import (
    WorkbenchCaptureMixin,
)
from .actions_mixin import (
    WorkbenchActionsMixin,
)
from .page import (
    WorkbenchPage,
)

__all__ = [
    "WorkbenchPage",
]
