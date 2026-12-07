"""Main PDF-to-Word workbench page facade (``ui.workbench``)."""

from __future__ import annotations

from inkflow_pdf.ui.workbench.samples_dialogs import (
    _DEFAULT_CONFIG_RIGHT_WIDTH,
    _DEFAULT_PREVIEW_RIGHT_WIDTH,
    _PasswordPromptDialog,
    _current_tokens,
    _ensure_capture_sample_pdfs,
    _find_windows_cjk_font,
    _repolish,
)
from inkflow_pdf.ui.workbench.capture_mixin import (
    WorkbenchCaptureMixin,
)
from inkflow_pdf.ui.workbench.actions_mixin import (
    WorkbenchActionsMixin,
)
from inkflow_pdf.ui.workbench.page import (
    WorkbenchPage,
)

__all__ = [
    "WorkbenchPage",
]
