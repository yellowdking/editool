"""State 0 centered drag-and-drop canvas for EdiTool (本地离线 PDF 转 Word 工作台).

Features:
- Clean dashed rounded card painted at @2x antialiasing (zero emoji)
- Pure vector upload icon inside a subtle circular/squircle well
- Drag-and-drop support for individual PDF files and recursive folder scanning
  with automatic case-insensitive deduplication
- Live drag hover visual feedback and full Paper Monochrome / Obsidian Graphite
  theme switching via ``apply_theme``
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, Optional, Sequence

from PySide6.QtCore import QRectF, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QDragEnterEvent, QDragLeaveEvent, QDropEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_icon, render_icon_pixmap
from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens


def _repolish(widget: QWidget) -> None:
    st = widget.style()
    if st is not None:
        st.unpolish(widget)
        st.polish(widget)


def _current_tokens(theme: Optional[ThemeTokens | ThemeMode | str] = None) -> ThemeTokens:
    if theme is not None:
        return resolve_theme_tokens(theme)
    mgr = get_theme_manager()
    if mgr is not None:
        return mgr.tokens
    return resolve_theme_tokens(ThemeMode.LIGHT)


def normalize_pdf_key(path: str | Path) -> str:
    """Return a normalized deduplication key for a filesystem path."""
    raw = str(path or "").strip()
    if not raw:
        return ""
    try:
        resolved = str(Path(raw).resolve())
    except OSError:
        resolved = os.path.abspath(raw)
    return os.path.normcase(os.path.normpath(resolved))


def collect_pdf_paths(
    inputs: Sequence[str | Path] | Iterable[str | Path],
    *,
    existing_keys: Optional[set[str]] = None,
) -> list[str]:
    """Collect and deduplicate ``.pdf`` paths from files and nested folders.

    Folder traversal is deterministic (sorted directories and filenames).
    """
    seen: set[str] = set(existing_keys) if existing_keys else set()
    collected: list[str] = []

    def _try_add(file_path: Path) -> None:
        if file_path.suffix.lower() != ".pdf":
            return
        key = normalize_pdf_key(file_path)
        if not key or key in seen:
            return
        seen.add(key)
        collected.append(str(file_path))

    for raw in inputs:
        if not raw:
            continue
        p = Path(raw)
        try:
            if p.is_dir():
                for root, dirs, files in os.walk(p):
                    dirs.sort(key=lambda s: s.lower())
                    files.sort(key=lambda s: s.lower())
                    root_path = Path(root)
                    for fname in files:
                        if fname.lower().endswith(".pdf"):
                            _try_add(root_path / fname)
            elif p.is_file():
                _try_add(p)
            elif p.suffix.lower() == ".pdf":
                # Keep non-existent explicit .pdf paths (e.g. unit tests or preflight error items)
                _try_add(p)
        except OSError:
            if p.suffix.lower() == ".pdf":
                _try_add(p)

    return collected


def has_acceptable_drop_urls(urls: Sequence[object]) -> bool:
    """Return True if any dragged URL is a local folder or ``.pdf`` file."""
    for url in urls:
        is_local = getattr(url, "isLocalFile", None)
        to_local = getattr(url, "toLocalFile", None)
        if callable(is_local) and callable(to_local) and is_local():
            local = str(to_local() or "")
            if not local:
                continue
            p = Path(local)
            try:
                if p.is_dir() or p.suffix.lower() == ".pdf":
                    return True
            except OSError:
                if p.suffix.lower() == ".pdf":
                    return True
    return False


class _FeaturePill(QFrame):
    """Restrained micro-capsule displaying a vector icon and crisp Chinese selling point."""

    def __init__(
        self,
        icon_name: str,
        label: str,
        *,
        theme: ThemeTokens,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._tokens = theme
        self.setObjectName("DropFeaturePill")
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)

        row = QHBoxLayout(self)
        row.setContentsMargins(10, 5, 11, 5)
        row.setSpacing(6)

        self._icon_lbl = QLabel(self)
        self._icon_lbl.setFixedSize(14, 14)
        self._icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(self._icon_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._text_lbl = QLabel(label, self)
        self._text_lbl.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        row.addWidget(self._text_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self.apply_theme(theme)

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens
        self.setStyleSheet(
            f"QFrame#DropFeaturePill {{"
            f" background-color: {tokens.bg_elevated};"
            f" border: 1px solid {tokens.border};"
            f" border-radius: 13px;"
            f"}}"
        )
        self._text_lbl.setStyleSheet(
            f"color: {tokens.text_secondary}; font-size: 12px; font-weight: 500;"
        )
        self._icon_lbl.setPixmap(
            render_icon_pixmap(self._icon_name, 13, tokens.accent, stroke_width=1.65)
        )


class _DashedDropCard(QFrame):
    """Custom-painted antialiased dashed rounded card for crisp high-DPI visuals."""

    def __init__(self, tokens: ThemeTokens, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("DropZoneCard")
        self._tokens = tokens
        self._drag_active = False
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    def set_drag_active(self, active: bool) -> None:
        flag = bool(active)
        if flag != self._drag_active:
            self._drag_active = flag
            self.setProperty("dragActive", flag)
            self.update()

    def apply_theme(self, tokens: ThemeTokens) -> None:
        self._tokens = tokens
        self.update()

    def paintEvent(self, _event: object) -> None:
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
            bg = QColor(self._tokens.accent_soft if self._drag_active else self._tokens.bg_surface)
            border = QColor(self._tokens.accent if self._drag_active else self._tokens.border_strong)

            pen = QPen(border, 1.5, Qt.PenStyle.CustomDashLine)
            pen.setDashPattern([5.0, 4.0])
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)

            painter.setBrush(QBrush(bg))
            painter.setPen(pen)
            painter.drawRoundedRect(rect, 16.0, 16.0)
        finally:
            painter.end()


class DropZoneWidget(QWidget):
    """State 0 full-canvas drag-and-drop entry widget for EdiTool.

    Signals:
        files_dropped(list[str]): Deduplicated ``.pdf`` paths extracted from a drop.
        select_files_clicked(): Emitted when the primary "选择 PDF 文件" button is clicked.
        select_folder_clicked(): Emitted when the secondary "选择文件夹" button is clicked.
    """

    files_dropped = Signal(list)
    select_files_clicked = Signal()
    select_folder_clicked = Signal()

    def __init__(
        self,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._drag_active = False
        self.setAcceptDrops(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 24, 24, 24)
        outer.setSpacing(0)
        outer.addStretch(1)

        center_row = QHBoxLayout()
        center_row.setContentsMargins(0, 0, 0, 0)
        center_row.addStretch(1)

        self._card = _DashedDropCard(self._tokens, self)
        self._card.setMinimumWidth(410)
        self._card.setMaximumWidth(580)
        self._card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        card_lay = QVBoxLayout(self._card)
        card_lay.setContentsMargins(36, 42, 36, 36)
        card_lay.setSpacing(0)
        card_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        # Icon well
        self._icon_well = QFrame(self._card)
        self._icon_well.setObjectName("DropIconWell")
        self._icon_well.setFixedSize(60, 60)
        well_lay = QVBoxLayout(self._icon_well)
        well_lay.setContentsMargins(0, 0, 0, 0)
        well_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._icon_label = QLabel(self._icon_well)
        self._icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        well_lay.addWidget(self._icon_label)
        card_lay.addWidget(self._icon_well, 0, Qt.AlignmentFlag.AlignHCenter)
        card_lay.addSpacing(18)

        # Primary headline
        self._title_label = QLabel("拖入 PDF 文件或文件夹开始转换", self._card)
        self._title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._title_label.setWordWrap(True)
        card_lay.addWidget(self._title_label)
        card_lay.addSpacing(8)

        # Privacy & offline subheadline
        self._subtitle_label = QLabel(
            "EdiTool · 本地离线 PDF 转 Word 工作台（文档不离本机）",
            self._card,
        )
        self._subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._subtitle_label.setWordWrap(True)
        card_lay.addWidget(self._subtitle_label)
        card_lay.addSpacing(24)

        # Primary & secondary CTA buttons
        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 0, 0, 0)
        btn_row.setSpacing(12)
        btn_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._btn_select_files = QPushButton("选择 PDF 文件", self._card)
        self._btn_select_files.setObjectName("DropSelectFilesBtn")
        self._btn_select_files.setProperty("variant", "primary")
        self._btn_select_files.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_select_files.setMinimumHeight(38)
        self._btn_select_files.setMinimumWidth(148)
        self._btn_select_files.setIconSize(QSize(16, 16))
        self._btn_select_files.clicked.connect(self.select_files_clicked.emit)
        btn_row.addWidget(self._btn_select_files)

        self._btn_select_folder = QPushButton("选择文件夹", self._card)
        self._btn_select_folder.setObjectName("DropSelectFolderBtn")
        self._btn_select_folder.setProperty("variant", "outline")
        self._btn_select_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_select_folder.setMinimumHeight(38)
        self._btn_select_folder.setMinimumWidth(128)
        self._btn_select_folder.setIconSize(QSize(16, 16))
        self._btn_select_folder.clicked.connect(self.select_folder_clicked.emit)
        btn_row.addWidget(self._btn_select_folder)

        card_lay.addLayout(btn_row)
        card_lay.addSpacing(26)

        # Subtle horizontal divider line inside card
        self._sep = QFrame(self._card)
        self._sep.setFixedHeight(1)
        self._sep.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        card_lay.addWidget(self._sep)
        card_lay.addSpacing(18)

        # 3 restrained micro-feature pills
        pills_row = QHBoxLayout()
        pills_row.setContentsMargins(0, 0, 0, 0)
        pills_row.setSpacing(10)
        pills_row.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._pills: list[_FeaturePill] = [
            _FeaturePill("sparkles", "精准排版", theme=self._tokens, parent=self._card),
            _FeaturePill("layers", "批量队列", theme=self._tokens, parent=self._card),
            _FeaturePill("scan", "智能预检", theme=self._tokens, parent=self._card),
        ]
        for pill in self._pills:
            pills_row.addWidget(pill)
        card_lay.addLayout(pills_row)

        center_row.addWidget(self._card, 1)
        center_row.addStretch(1)
        outer.addLayout(center_row)
        outer.addStretch(1)

        self.apply_theme(self._tokens)

    @property
    def drag_active(self) -> bool:
        return self._drag_active

    @property
    def select_files_button(self) -> QPushButton:
        return self._btn_select_files

    @property
    def select_folder_button(self) -> QPushButton:
        return self._btn_select_folder

    def _set_drag_active(self, active: bool) -> None:
        flag = bool(active)
        if flag == self._drag_active:
            return
        self._drag_active = flag
        self._card.set_drag_active(flag)
        self._refresh_visuals()

    def _refresh_visuals(self) -> None:
        t = self._tokens
        if self._drag_active:
            well_bg = t.accent_soft
            well_border = t.accent
            icon_col = t.accent
        else:
            well_bg = t.bg_elevated
            well_border = t.border
            icon_col = t.text_primary

        self._icon_well.setStyleSheet(
            f"QFrame#DropIconWell {{"
            f" background-color: {well_bg};"
            f" border: 1px solid {well_border};"
            f" border-radius: 16px;"
            f"}}"
        )
        self._icon_label.setPixmap(render_icon_pixmap("upload", 26, icon_col, stroke_width=1.7))
        self._title_label.setStyleSheet(
            f"color: {t.text_primary}; font-size: 18px; font-weight: 700;"
        )
        self._subtitle_label.setStyleSheet(
            f"color: {t.text_secondary}; font-size: 13px; font-weight: 400;"
        )
        self._sep.setStyleSheet(f"background-color: {t.border_subtle}; border: none;")

        self._btn_select_files.setIcon(get_icon("plus", 15, t.cta_fg, theme=t))
        self._btn_select_folder.setIcon(get_icon("folder-open", 15, t.text_primary, theme=t))
        for pill in self._pills:
            pill.apply_theme(t)

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self._card.apply_theme(self._tokens)
        self._refresh_visuals()
        _repolish(self._btn_select_files)
        _repolish(self._btn_select_folder)

    # ------------------------------------------------------------------
    # Drag & Drop Events
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime is not None and mime.hasUrls() and has_acceptable_drop_urls(mime.urls()):
            self._set_drag_active(True)
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._set_drag_active(False)
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._set_drag_active(False)
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            event.ignore()
            return

        raw_paths: list[str] = []
        for url in mime.urls():
            if url.isLocalFile():
                local = url.toLocalFile()
                if local:
                    raw_paths.append(local)

        pdfs = collect_pdf_paths(raw_paths)
        if pdfs:
            event.acceptProposedAction()
            self.files_dropped.emit(pdfs)
        else:
            event.ignore()


__all__ = [
    "DropZoneWidget",
    "collect_pdf_paths",
    "has_acceptable_drop_urls",
    "normalize_pdf_key",
]
