"""Frozen UI contracts shared across ui-foundation, ui-workspace, and ui-shell.

Pure Python stdlib module (zero PySide6 dependency at import time) defining:
- ``ThemeMode`` and ``ThemeTokens`` design-system tokens
- ``ICON_NAMES`` frozen vector icon catalog names
- ``PreviewKind`` and preview rendering clamp/cache constants
- ``QueueItemState`` and ``QueueTaskSpec`` view-model dataclasses (with strict
  per-file ``page_range`` / memory-only ``password`` scoping)
- ``CAPTURE_SCENES`` frozen 6-scene visual regression matrix
- ``WorkbenchProtocol`` documenting public methods and Qt signals between
  ``WorkbenchPage``, ``MainWindow``, and ``CaptureHarness``
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:
    from inkflow_pdf.core.models import (
        ConvertOptions,
        ConvertProgress,
        ConvertReport,
        ErrorCode,
        FilePreflight,
        QueueItemStatus,
    )


# ---------------------------------------------------------------------------
# Theme System Contracts
# ---------------------------------------------------------------------------


class ThemeMode(str, Enum):
    """User-selectable appearance mode."""

    SYSTEM = "system"
    LIGHT = "light"
    DARK = "dark"

    @classmethod
    def from_value(cls, value: str | "ThemeMode" | None) -> "ThemeMode":
        if isinstance(value, cls):
            return value
        raw = str(value or "").strip().lower()
        for member in cls:
            if member.value == raw or member.name.lower() == raw:
                return member
        return cls.SYSTEM


@dataclass(frozen=True, slots=True)
class ThemeTokens:
    """Complete immutable color & typography token set for Light / Dark themes.

    All required contract keys are exposed as attributes:
    ``bg_canvas``, ``bg_surface``, ``bg_elevated``, ``bg_hover``,
    ``border``, ``border_strong``, ``text_primary``, ``text_secondary``,
    ``text_muted``, ``accent``, ``accent_hover``, ``accent_soft``,
    ``cta_bg``, ``cta_fg``, ``cta_hover``,
    ``badge_ok_bg``, ``badge_ok_fg``, ``badge_warn_bg``, ``badge_warn_fg``,
    ``badge_err_bg``, ``badge_err_fg``, ``badge_info_bg``, ``badge_info_fg``,
    ``progress_track``, ``progress_fill``.
    """

    # Identity
    name: str
    is_dark: bool

    # Surface hierarchy
    bg_canvas: str
    bg_surface: str
    bg_elevated: str
    bg_hover: str
    bg_sidebar: str
    bg_input: str
    bg_selected: str

    # Borders
    border: str
    border_subtle: str
    border_strong: str

    # Typography colors
    text_primary: str
    text_secondary: str
    text_muted: str

    # Accent (surgical periwinkle / focus & active indicators)
    accent: str
    accent_hover: str
    accent_pressed: str
    accent_soft: str
    accent_border: str

    # Primary CTA (Ink Black in Light, Ivory in Dark)
    cta_bg: str
    cta_fg: str
    cta_hover: str
    cta_pressed: str

    # Semantic badges
    badge_ok_bg: str
    badge_ok_fg: str
    badge_ok_border: str
    badge_warn_bg: str
    badge_warn_fg: str
    badge_warn_border: str
    badge_err_bg: str
    badge_err_fg: str
    badge_err_border: str
    badge_info_bg: str
    badge_info_fg: str
    badge_info_border: str

    # Progress bar
    progress_track: str
    progress_fill: str

    # Destructive action button
    danger_bg: str
    danger_hover: str
    danger_fg: str

    # Disabled controls & scrollbars
    btn_disabled_bg: str
    btn_disabled_border: str
    btn_disabled_fg: str
    scrollbar_rest: str
    scrollbar_hover: str

    # Icon colors
    icon_default: str
    icon_hover: str
    icon_muted: str

    # Native Win11 DWM chrome colors
    win32_caption: str
    win32_border: str

    # Font stacks (CSS)
    font_ui: str
    font_mono: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Frozen Vector Icon Catalog Names (pure QPainter @2x, zero QtSvg)
# ---------------------------------------------------------------------------

ICON_NAMES: tuple[str, ...] = (
    # Navigation & Shell
    "workbench",
    "history",
    "settings",
    "sun",
    "moon",
    "monitor",
    # File & Folder Operations
    "upload",
    "download",
    "folder",
    "folder-open",
    "plus",
    "file-pdf",
    "file-word",
    "file-text",
    # PDF Capabilities & States
    "lock",
    "unlock",
    "scan",
    "sparkles",
    "table",
    "image",
    "layers",
    # Feedback & Semantic Status
    "check",
    "check-circle",
    "alert-triangle",
    "x-circle",
    "info",
    # Actions & Queue Controls
    "play",
    "stop",
    "refresh",
    "trash",
    "x",
    "clear",
    "search",
    "filter",
    "copy",
    "external-link",
    "more-horizontal",
    # Preview & Viewport
    "eye",
    "zoom-in",
    "zoom-out",
    "fit-width",
    # Disclosure & Navigation Chevrons
    "chevron-down",
    "chevron-up",
    "chevron-left",
    "chevron-right",
    "chevrons-up-down",
    # Region Selection
    "crop",
)


# ---------------------------------------------------------------------------
# Preview Service Hard Clamps & Cache Limits
# ---------------------------------------------------------------------------


class PreviewKind(str, Enum):
    """Rendering tier with hard max-edge clamp to prevent UI OOM."""

    QUEUE_THUMB = "queue_thumb"  # <= 120px
    PAGE_THUMB = "page_thumb"    # <= 160px
    CANVAS = "canvas"            # <= 1600px
    SILHOUETTE = "silhouette"    # <= 800px


PREVIEW_MAX_EDGE_THUMB: int = 120
PREVIEW_MAX_EDGE_SELECT: int = 160
PREVIEW_MAX_EDGE_CANVAS: int = 1600
PREVIEW_MAX_EDGE_SILHOUETTE: int = 800
PREVIEW_CACHE_MAX_PAGES: int = 60

PREVIEW_KIND_MAX_EDGE: dict[PreviewKind, int] = {
    PreviewKind.QUEUE_THUMB: PREVIEW_MAX_EDGE_THUMB,
    PreviewKind.PAGE_THUMB: PREVIEW_MAX_EDGE_SELECT,
    PreviewKind.CANVAS: PREVIEW_MAX_EDGE_CANVAS,
    PreviewKind.SILHOUETTE: PREVIEW_MAX_EDGE_SILHOUETTE,
}


# ---------------------------------------------------------------------------
# Visual Capture Regression Scenes (Light x 6 + Dark x 6 = 12 PNGs)
# ---------------------------------------------------------------------------

CAPTURE_SCENES: tuple[str, ...] = (
    "01_empty",
    "02_queue_preflight",
    "03_converting",
    "04_completed_report",
    "05_preview_select",
    "06_history",
)


# ---------------------------------------------------------------------------
# Queue View-Models (Strict Per-File Scope for page_range & password)
# ---------------------------------------------------------------------------


def _default_queue_status() -> Any:
    try:
        from inkflow_pdf.core.models import QueueItemStatus

        return QueueItemStatus.PREFLIGHTING
    except Exception:
        return "preflighting"


def _default_error_code() -> Any:
    try:
        from inkflow_pdf.core.models import ErrorCode

        return ErrorCode.OK
    except Exception:
        return "OK"


def _status_upper(status: Any) -> str:
    if isinstance(status, Enum):
        return str(status.name).upper()
    return str(status or "").strip().upper()


@dataclass
class QueueTaskSpec:
    """Self-contained per-file conversion task submitted by WorkbenchPage.

    ``page_range`` and ``password`` are strictly scoped to this single file;
    ``password`` MUST remain in memory only and never be persisted to disk.
    """

    item_id: str
    file_path: str
    output_dir: str = ""
    output_path: str = ""
    options: Optional[ConvertOptions] = None
    page_range: str = ""
    selected_pages: list[int] = field(default_factory=list)
    explicit_empty_pages: bool = False
    password: str = ""
    force_ocr: bool = False


@dataclass
class QueueItemState:
    """Mutable UI state for one file row in the virtualized queue model.

    Strictly owns per-file ``page_range``, ``selected_pages``, and in-memory
    ``password`` so multi-file batches never cross-contaminate page selections
    or credentials.
    """

    item_id: str
    file_path: str
    file_name: str = ""
    file_size: int = 0
    page_count: int = 0
    status: QueueItemStatus | str = field(default_factory=_default_queue_status)
    preflight: Optional[FilePreflight] = None
    page_range: str = ""
    selected_pages: list[int] = field(default_factory=list)
    explicit_empty_pages: bool = False
    password: str = ""
    progress_current: int = 0
    progress_total: int = 0
    progress_stage: str = ""
    elapsed_sec: float = 0.0
    report: Optional[ConvertReport] = None
    output_path: str = ""
    error_code: ErrorCode | str = field(default_factory=_default_error_code)
    error_message: str = ""
    zones: Optional[Any] = None

    def __post_init__(self) -> None:
        if not self.file_name and self.file_path:
            self.file_name = Path(self.file_path).name

    @property
    def status_key(self) -> str:
        """Normalized uppercase status key (e.g. ``'READY'``, ``'LOCKED'``)."""
        return _status_upper(self.status)

    @property
    def is_locked(self) -> bool:
        return self.status_key == "LOCKED"

    @property
    def is_active(self) -> bool:
        return self.status_key in ("PREFLIGHTING", "QUEUED", "CONVERTING")

    @property
    def is_terminal(self) -> bool:
        return self.status_key in ("DONE", "PARTIAL", "CANCELLED", "FAILED", "INVALID")

    @property
    def is_empty_page_selection(self) -> bool:
        """True when user explicitly cleared all pages (0/N) without re-selecting any."""
        return bool(
            self.explicit_empty_pages
            and not self.selected_pages
            and not self.page_range.strip()
        )

    @property
    def progress_ratio(self) -> float:
        if self.progress_total <= 0:
            return 1.0 if self.status_key in ("DONE", "PARTIAL") else 0.0
        return max(0.0, min(1.0, float(self.progress_current) / float(self.progress_total)))

    def to_task_spec(
        self,
        global_options: Optional[ConvertOptions] = None,
        *,
        output_dir: str = "",
        force_ocr: bool = False,
    ) -> QueueTaskSpec:
        """Clone ``global_options`` and merge this item's scoped ``page_range``."""
        is_empty = self.is_empty_page_selection
        task_opts = deepcopy(global_options) if global_options is not None else None
        if task_opts is not None:
            if hasattr(task_opts, "page_range"):
                task_opts.page_range = self.page_range
            if hasattr(task_opts, "selected_pages"):
                if is_empty:
                    task_opts.selected_pages = []
                else:
                    task_opts.selected_pages = (
                        list(self.selected_pages) if self.selected_pages else None
                    )
            if output_dir and hasattr(task_opts, "output_dir"):
                task_opts.output_dir = output_dir
            if force_ocr and hasattr(task_opts, "ocr_mode"):
                try:
                    from inkflow_pdf.core.models import OCRMode

                    task_opts.ocr_mode = OCRMode.FORCE
                except Exception:
                    pass
            if (
                self.zones is not None
                and getattr(self.zones, "enabled", False)
                and hasattr(task_opts, "zones")
            ):
                task_opts.zones = deepcopy(self.zones)
        return QueueTaskSpec(
            item_id=self.item_id,
            file_path=self.file_path,
            output_dir=output_dir,
            output_path=self.output_path,
            options=task_opts,
            page_range=self.page_range,
            selected_pages=list(self.selected_pages),
            explicit_empty_pages=is_empty,
            password=self.password,
            force_ocr=force_ocr,
        )


# ---------------------------------------------------------------------------
# WorkbenchPage Public Contract (Methods & Signals)
# ---------------------------------------------------------------------------


@runtime_checkable
class WorkbenchProtocol(Protocol):
    """Contract between ``WorkbenchPage`` (dev-ui-workspace) and ``MainWindow`` /
    ``CaptureHarness`` (dev-ui-shell-pkg).

    Required Qt Signals on ``WorkbenchPage`` (exact names & payload conventions):
    - ``start_requested = Signal(list)``
        Payload: ``list[QueueTaskSpec]`` — per-file conversion tasks ready to run.
    - ``cancel_requested = Signal(str)``
        Payload: ``str`` — target ``item_id``, or ``""`` to cancel the active batch.
    - ``preflight_requested = Signal(str, str, str)``
        Payload: ``(item_id, file_path, password)`` — request async preflight/unlock.
    - ``retry_ocr_requested = Signal(object)``
        Payload: ``QueueTaskSpec`` — single-file re-run with ``force_ocr=True``.
    - ``open_output_requested = Signal(str)``
        Payload: ``str`` — output ``.docx`` path (or containing directory) to reveal/open.

    Required Public Methods on ``WorkbenchPage``:
    - ``add_files(paths: Sequence[str]) -> list[str]``
        Add PDF files (deduplicating already queued paths), return newly added ``item_id``s.
    - ``set_global_options(options: ConvertOptions) -> None``
        Push global conversion config (mode, preset, OCR, header/footer, etc.) into the right panel.
    - ``get_global_options() -> ConvertOptions``
        Return the current global ``ConvertOptions`` (without per-file ``page_range``).
    - ``update_item_preflight(item_id: str, preflight: FilePreflight) -> None``
        Apply preflight results (page count, doc_kind, locked/invalid status, warnings).
    - ``update_item_progress(item_id: str, progress: ConvertProgress) -> None``
        Update live page progress, stage label, and elapsed seconds.
    - ``update_item_done(item_id: str, report: ConvertReport) -> None``
        Mark item ``DONE`` / ``PARTIAL`` / ``FAILED`` / ``CANCELLED`` and display quality summary.
    - ``apply_capture_state(scene_id: str) -> None``
        Populate deterministic synthetic state for ``CAPTURE_SCENES`` headless visual capture.
    - ``apply_theme(tokens: ThemeTokens) -> None``
        Re-tint custom delegates, icons, and dynamic widgets on Light/Dark switch.
    """

    # Signals (Qt Signal descriptors on concrete QWidget subclass)
    start_requested: Any
    cancel_requested: Any
    preflight_requested: Any
    retry_ocr_requested: Any
    open_output_requested: Any

    def add_files(self, paths: Sequence[str]) -> list[str]: ...

    def set_global_options(self, options: Any) -> None: ...

    def get_global_options(self) -> Any: ...

    def update_item_preflight(self, item_id: str, preflight: Any) -> None: ...

    def update_item_progress(self, item_id: str, progress: Any) -> None: ...

    def update_item_done(self, item_id: str, report: Any) -> None: ...

    def apply_capture_state(self, scene_id: str) -> None: ...

    def apply_theme(self, tokens: ThemeTokens) -> None: ...
