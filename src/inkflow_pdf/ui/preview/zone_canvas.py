"""Interactive PDF page canvas supporting zoom and body/header/footer rubber-band zones."""

from __future__ import annotations

from copy import deepcopy

from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    Signal,
)

from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QNativeGestureEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QWheelEvent,
)

from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertReport,
    DocKind,
    ErrorCode,
    OCRMode,
    PageAnalysis,
    PageType,
    PresetId,
    QueueItemStatus,
    RecognitionZones,
    ZoneExtractPolicy,
    ZoneRect,
    error_message_zh,
)

from inkflow_pdf.ui.contracts import PreviewKind, QueueItemState, ThemeMode, ThemeTokens

from inkflow_pdf.ui.theme import (
    get_mono_font,
    get_theme_manager,
    get_ui_font,
    resolve_theme_tokens,
    ui_pt,
)

from .thumbs import (
    _current_tokens,
)
from .cards import (
    _EDGE_HIT_PAD,
    _HANDLE_CURSORS,
    _HANDLE_HIT_PAD,
    _HANDLE_RADIUS,
    _ZONE_GAP,
    _ZONE_MIN_H,
    _ZONE_MIN_W,
    _ZONE_SNAP_EPS,
    _clamp,
)

class PdfZoneCanvas(QWidget):
    """Pure-QPainter page & interactive 3-zone recognition overlay canvas.

    Zero native child handles (no child QWidgets, no ``winId()``, no ``WA_NativeWindow``).
    Supports DPR-scaled pixmap rendering, non-edit subtle dashed preview, and
    edit-mode scrim mask + draggable 8-handle boxes for ``正文``, ``页眉``, ``页脚``.
    """

    zones_committed = Signal(object)
    edit_exit_requested = Signal()

    def __init__(
        self,
        text: str = "",
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._text: str = text
        self._display_pixmap: Optional[QPixmap] = None
        self._zones: Optional[RecognitionZones] = None
        self._edit_mode: bool = False
        self._use_silhouette: bool = False
        self._page_parity: int = 0  # 0-based page_index % 2
        self._selected_zone: str = "body"
        self._alignment: Qt.AlignmentFlag = Qt.AlignmentFlag.AlignCenter

        self._drag_zone: str = ""
        self._drag_mode: str = ""  # "move" or handle key ("tl","t","tr","r","br","b","bl","l")
        self._drag_start_pos: QPointF = QPointF()
        self._drag_start_rect: Optional[ZoneRect] = None
        self._drag_dirty: bool = False

        self._add_header_rect: QRectF = QRectF()
        self._add_footer_rect: QRectF = QRectF()
        self._close_tag_rects: dict[str, QRectF] = {}

        self._tag_font = get_ui_font(ui_pt(8.0), QFont.Weight.DemiBold)
        self._msg_font = get_ui_font(ui_pt(9.0))

        self.setObjectName("PdfCanvasLabel")
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        self.setMinimumSize(180, 140)

    # ------------------------------------------------------------------
    # QLabel-compatible text / pixmap surface API
    # ------------------------------------------------------------------

    def text(self) -> str:
        return self._text

    def setText(self, text: str) -> None:
        self._text = str(text or "")
        if self._text:
            self._display_pixmap = None
        self.update()

    def pixmap(self) -> QPixmap:
        return self._display_pixmap if self._display_pixmap is not None else QPixmap()

    def setPixmap(self, pm: QPixmap) -> None:
        if pm is None or pm.isNull():
            self._display_pixmap = None
        else:
            self._display_pixmap = pm
            self._text = ""
        self.update()

    def setAlignment(self, align: Qt.AlignmentFlag) -> None:
        self._alignment = align

    def set_display_pixmap(self, pm: QPixmap, logical_size: QSize) -> None:
        self._display_pixmap = pm
        self._text = ""
        self.setFixedSize(max(1, logical_size.width()), max(1, logical_size.height()))
        self.update()

    # ------------------------------------------------------------------
    # Zone Configuration API
    # ------------------------------------------------------------------

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)
        self.update()

    def edit_mode(self) -> bool:
        return self._edit_mode

    def set_edit_mode(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag == self._edit_mode:
            return
        self._edit_mode = flag
        self._drag_zone = ""
        self._drag_mode = ""
        if flag and self._zones is None:
            self._zones = RecognitionZones(enabled=True)
        if not flag:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()

    def set_use_silhouette(self, use_sil: bool) -> None:
        self._use_silhouette = bool(use_sil)
        self.update()

    def set_page_parity(self, page_index: int) -> None:
        self._page_parity = int(page_index) % 2
        self.update()

    def zones(self) -> Optional[RecognitionZones]:
        return deepcopy(self._zones) if self._zones is not None else None

    def set_zones(self, zones: Optional[RecognitionZones]) -> None:
        self._zones = deepcopy(zones) if zones is not None else None
        if self._zones is not None and self._selected_zone not in ("body", "header", "footer"):
            self._selected_zone = "body"
        if self._selected_zone == "header" and not self._is_header_active():
            self._selected_zone = "body"
        if self._selected_zone == "footer" and not self._is_footer_active():
            self._selected_zone = "body"
        self.update()

    def _is_header_active(self) -> bool:
        z = self._zones
        return bool(z is not None and z.header_policy == ZoneExtractPolicy.SEPARATE and z.header is not None)

    def _is_footer_active(self) -> bool:
        z = self._zones
        return bool(z is not None and z.footer_policy == ZoneExtractPolicy.SEPARATE and z.footer is not None)

    def _should_mirror_display(self) -> bool:
        z = self._zones
        return bool(
            z is not None
            and z.mirror_even_pages
            and not self._use_silhouette
            and (self._page_parity != int(z.anchor_page_parity) % 2)
        )

    def _display_rect_norm(self, rect: ZoneRect) -> ZoneRect:
        return rect.mirrored_x() if self._should_mirror_display() else rect

    def _store_rect_norm(self, disp_rect: ZoneRect) -> ZoneRect:
        return disp_rect.mirrored_x() if self._should_mirror_display() else disp_rect

    def _ensure_zones_obj(self) -> RecognitionZones:
        if self._zones is None:
            self._zones = RecognitionZones(enabled=True)
        return self._zones

    def activate_header(self, enabled: bool, *, emit_commit: bool = True) -> None:
        z = self._ensure_zones_obj()
        z.enabled = True
        if enabled:
            if z.header is None:
                body = z.body
                if body.y0 < 0.06:
                    new_by0 = min(0.075, max(body.y0, body.y1 - _ZONE_MIN_H))
                    z.body = ZoneRect(body.x0, new_by0, body.x1, body.y1)
                    body = z.body
                hy1 = max(_ZONE_MIN_H + 0.008, body.y0 - _ZONE_GAP)
                hy0 = max(0.01, hy1 - 0.055)
                if hy1 - hy0 < _ZONE_MIN_H:
                    hy0 = max(0.0, hy1 - _ZONE_MIN_H)
                z.header = ZoneRect(body.x0, hy0, body.x1, hy1)
            else:
                if z.header.y1 > z.body.y0 - _ZONE_GAP:
                    z.header = ZoneRect(
                        z.header.x0,
                        min(z.header.y0, z.body.y0 - _ZONE_GAP - _ZONE_MIN_H),
                        z.header.x1,
                        z.body.y0 - _ZONE_GAP,
                    )
            z.header_policy = ZoneExtractPolicy.SEPARATE
            self._selected_zone = "header"
        else:
            z.header_policy = ZoneExtractPolicy.IGNORE
            z.header = None
            if self._selected_zone == "header":
                self._selected_zone = "body"
        self.update()
        if emit_commit:
            self.zones_committed.emit(deepcopy(z))

    def activate_footer(self, enabled: bool, *, emit_commit: bool = True) -> None:
        z = self._ensure_zones_obj()
        z.enabled = True
        if enabled:
            if z.footer is None:
                body = z.body
                if body.y1 > 0.94:
                    new_by1 = max(0.925, min(body.y1, body.y0 + _ZONE_MIN_H))
                    z.body = ZoneRect(body.x0, body.y0, body.x1, new_by1)
                    body = z.body
                fy0 = min(1.0 - _ZONE_MIN_H - 0.008, body.y1 + _ZONE_GAP)
                fy1 = min(0.99, fy0 + 0.055)
                if fy1 - fy0 < _ZONE_MIN_H:
                    fy1 = min(1.0, fy0 + _ZONE_MIN_H)
                z.footer = ZoneRect(body.x0, fy0, body.x1, fy1)
            else:
                if z.footer.y0 < z.body.y1 + _ZONE_GAP:
                    z.footer = ZoneRect(
                        z.footer.x0,
                        z.body.y1 + _ZONE_GAP,
                        z.footer.x1,
                        max(z.footer.y1, z.body.y1 + _ZONE_GAP + _ZONE_MIN_H),
                    )
            z.footer_policy = ZoneExtractPolicy.SEPARATE
            self._selected_zone = "footer"
        else:
            z.footer_policy = ZoneExtractPolicy.IGNORE
            z.footer = None
            if self._selected_zone == "footer":
                self._selected_zone = "body"
        self.update()
        if emit_commit:
            self.zones_committed.emit(deepcopy(z))

    # ------------------------------------------------------------------
    # Pixel Geometry & Hit-Testing Helpers
    # ------------------------------------------------------------------

    def _page_rect_f(self) -> QRectF:
        return QRectF(0.0, 0.0, float(max(1, self.width())), float(max(1, self.height())))

    def _norm_to_px_rect(self, norm_rect: ZoneRect) -> QRectF:
        pr = self._page_rect_f()
        disp = self._display_rect_norm(norm_rect)
        return QRectF(
            disp.x0 * pr.width(),
            disp.y0 * pr.height(),
            max(1.0, (disp.x1 - disp.x0) * pr.width()),
            max(1.0, (disp.y1 - disp.y0) * pr.height()),
        )

    def zone_rect_px(self, zone_key: str) -> QRectF:
        """Return pixel ``QRectF`` for ``'body'``, ``'header'``, or ``'footer'``."""
        z = self._zones
        if z is None:
            return QRectF()
        if zone_key == "body":
            return self._norm_to_px_rect(z.body)
        if zone_key == "header" and self._is_header_active() and z.header is not None:
            return self._norm_to_px_rect(z.header)
        if zone_key == "footer" and self._is_footer_active() and z.footer is not None:
            return self._norm_to_px_rect(z.footer)
        return QRectF()

    @staticmethod
    def _handle_points(r: QRectF) -> dict[str, QPointF]:
        cx = r.center().x()
        cy = r.center().y()
        return {
            "tl": QPointF(r.left(), r.top()),
            "t": QPointF(cx, r.top()),
            "tr": QPointF(r.right(), r.top()),
            "r": QPointF(r.right(), cy),
            "br": QPointF(r.right(), r.bottom()),
            "b": QPointF(cx, r.bottom()),
            "bl": QPointF(r.left(), r.bottom()),
            "l": QPointF(r.left(), cy),
        }

    def handle_rects(self, zone_key: str) -> dict[str, QRectF]:
        """Return hit-testable 8-handle ``QRectF``s for ``zone_key``."""
        r = self.zone_rect_px(zone_key)
        if r.isNull():
            return {}
        pad = _HANDLE_HIT_PAD
        return {
            k: QRectF(pt.x() - pad, pt.y() - pad, pad * 2.0, pad * 2.0)
            for k, pt in self._handle_points(r).items()
        }

    def add_header_pill_rect(self) -> QRectF:
        if not self._edit_mode or self._is_header_active():
            return QRectF()
        body_px = self.zone_rect_px("body")
        pr = self._page_rect_f()
        pill_w, pill_h = 64.0, 22.0
        px = max(4.0, (pr.width() - pill_w) * 0.5)
        avail_top = max(0.0, body_px.top())
        py = max(4.0, min(avail_top - pill_h - 3.0, (avail_top - pill_h) * 0.5))
        return QRectF(px, py, pill_w, pill_h)

    def add_footer_pill_rect(self) -> QRectF:
        if not self._edit_mode or self._is_footer_active():
            return QRectF()
        body_px = self.zone_rect_px("body")
        pr = self._page_rect_f()
        pill_w, pill_h = 64.0, 22.0
        px = max(4.0, (pr.width() - pill_w) * 0.5)
        bot_start = body_px.bottom()
        avail_bot = max(0.0, pr.height() - bot_start)
        py = min(pr.height() - pill_h - 4.0, max(bot_start + 3.0, bot_start + (avail_bot - pill_h) * 0.5))
        return QRectF(px, py, pill_w, pill_h)

    def close_tag_rect(self, zone_key: str) -> QRectF:
        return self._close_tag_rects.get(zone_key, QRectF())

    def _zone_colors(self) -> dict[str, QColor]:
        if self._tokens.is_dark:
            return {
                "body": QColor("#818CF8"),
                "header": QColor("#2DD4BF"),
                "footer": QColor("#FBBF24"),
            }
        return {
            "body": QColor("#4F46E5"),
            "header": QColor("#0D9488"),
            "footer": QColor("#D97706"),
        }

    def _active_zone_order(self) -> list[str]:
        order: list[str] = []
        if self._selected_zone in ("header", "footer", "body"):
            if self._selected_zone == "body" or (
                self._selected_zone == "header" and self._is_header_active()
            ) or (self._selected_zone == "footer" and self._is_footer_active()):
                order.append(self._selected_zone)
        for key in ("header", "footer", "body"):
            if key in order:
                continue
            if key == "body":
                order.append(key)
            elif key == "header" and self._is_header_active():
                order.append(key)
            elif key == "footer" and self._is_footer_active():
                order.append(key)
        return order

    def _hit_test(self, pos: QPointF) -> tuple[str, str]:
        """Return ``(kind, target)`` for mouse hover/click at ``pos``."""
        if not self._edit_mode or self._zones is None:
            return "", ""

        for key in ("header", "footer"):
            cr = self._close_tag_rects.get(key)
            if cr is not None and not cr.isNull() and cr.contains(pos):
                return "close", key

        hdr_pill = self.add_header_pill_rect()
        if not hdr_pill.isNull() and hdr_pill.contains(pos):
            return "add", "header"

        ftr_pill = self.add_footer_pill_rect()
        if not ftr_pill.isNull() and ftr_pill.contains(pos):
            return "add", "footer"

        order = self._active_zone_order()
        # 1) Nearest 8 corner/edge handle within ±7px hit area
        best_handle: Optional[tuple[float, int, str]] = None
        for rank, zkey in enumerate(order):
            r = self.zone_rect_px(zkey)
            if r.isNull():
                continue
            for hkey, hpt in self._handle_points(r).items():
                dx = abs(pos.x() - hpt.x())
                dy = abs(pos.y() - hpt.y())
                if dx <= _HANDLE_HIT_PAD and dy <= _HANDLE_HIT_PAD:
                    dist2 = dx * dx + dy * dy
                    cand = (dist2, rank, f"{zkey}:{hkey}")
                    if best_handle is None or (cand[0], cand[1]) < (best_handle[0], best_handle[1]):
                        best_handle = cand
        if best_handle is not None:
            return "handle", best_handle[2]

        # 2) Nearest edge line within ±5px
        best_edge: Optional[tuple[float, int, str]] = None
        for rank, zkey in enumerate(order):
            r = self.zone_rect_px(zkey)
            if r.isNull():
                continue
            in_x = (r.left() - _EDGE_HIT_PAD) <= pos.x() <= (r.right() + _EDGE_HIT_PAD)
            in_y = (r.top() - _EDGE_HIT_PAD) <= pos.y() <= (r.bottom() + _EDGE_HIT_PAD)
            edge_candidates: list[tuple[float, str]] = []
            if in_x and abs(pos.y() - r.top()) <= _EDGE_HIT_PAD:
                edge_candidates.append((abs(pos.y() - r.top()), f"{zkey}:t"))
            if in_x and abs(pos.y() - r.bottom()) <= _EDGE_HIT_PAD:
                edge_candidates.append((abs(pos.y() - r.bottom()), f"{zkey}:b"))
            if in_y and abs(pos.x() - r.left()) <= _EDGE_HIT_PAD:
                edge_candidates.append((abs(pos.x() - r.left()), f"{zkey}:l"))
            if in_y and abs(pos.x() - r.right()) <= _EDGE_HIT_PAD:
                edge_candidates.append((abs(pos.x() - r.right()), f"{zkey}:r"))
            for dist, target in edge_candidates:
                cand = (dist, rank, target)
                if best_edge is None or (cand[0], cand[1]) < (best_edge[0], best_edge[1]):
                    best_edge = cand
        if best_edge is not None:
            return "handle", best_edge[2]

        # 3) Interior move
        for zkey in order:
            r = self.zone_rect_px(zkey)
            if not r.isNull() and r.contains(pos):
                return "handle", f"{zkey}:move"

        return "", ""

    def _y_bounds_for_zone(self, zone_key: str) -> tuple[float, float]:
        z = self._zones
        if z is None:
            return (0.0, 1.0)
        if zone_key == "header":
            return (0.0, max(_ZONE_MIN_H, z.body.y0 - _ZONE_GAP))
        if zone_key == "footer":
            return (min(1.0 - _ZONE_MIN_H, z.body.y1 + _ZONE_GAP), 1.0)
        min_y = (z.header.y1 + _ZONE_GAP) if (self._is_header_active() and z.header is not None) else 0.0
        max_y = (z.footer.y0 - _ZONE_GAP) if (self._is_footer_active() and z.footer is not None) else 1.0
        return (min_y, max(min_y + _ZONE_MIN_H, max_y))

    def _apply_snap_x(self, zone_key: str, x0: float, x1: float) -> tuple[float, float]:
        z = self._zones
        if z is None:
            return x0, x1
        ref_rects: list[ZoneRect] = []
        if zone_key != "body":
            ref_rects.append(self._display_rect_norm(z.body))
        else:
            if self._is_header_active() and z.header is not None:
                ref_rects.append(self._display_rect_norm(z.header))
            if self._is_footer_active() and z.footer is not None:
                ref_rects.append(self._display_rect_norm(z.footer))
        for ref in ref_rects:
            if abs(x0 - ref.x0) <= _ZONE_SNAP_EPS:
                x0 = ref.x0
            if abs(x1 - ref.x1) <= _ZONE_SNAP_EPS:
                x1 = ref.x1
        return x0, x1

    def _update_dragged_rect(self, zone_key: str, mode: str, r0: ZoneRect, dx: float, dy: float) -> ZoneRect:
        min_y, max_y = self._y_bounds_for_zone(zone_key)
        if mode == "move":
            w = r0.x1 - r0.x0
            h = min(r0.y1 - r0.y0, max(0.015, max_y - min_y))
            nx0 = _clamp(r0.x0 + dx, 0.0, 1.0 - w)
            ny0 = _clamp(r0.y0 + dy, min_y, max_y - h)
            nx1 = nx0 + w
            ny1 = ny0 + h
            return ZoneRect(round(nx0, 4), round(ny0, 4), round(nx1, 4), round(ny1, 4))

        nx0, ny0, nx1, ny1 = r0.x0, r0.y0, r0.x1, r0.y1
        if "l" in mode:
            nx0 = _clamp(r0.x0 + dx, 0.0, nx1 - _ZONE_MIN_W)
        if "r" in mode:
            nx1 = _clamp(r0.x1 + dx, nx0 + _ZONE_MIN_W, 1.0)
        if "t" in mode:
            ny0 = _clamp(r0.y0 + dy, min_y, ny1 - _ZONE_MIN_H)
        if "b" in mode:
            ny1 = _clamp(r0.y1 + dy, ny0 + _ZONE_MIN_H, max_y)

        if "l" in mode or "r" in mode:
            sx0, sx1 = self._apply_snap_x(zone_key, nx0, nx1)
            if sx1 - sx0 >= _ZONE_MIN_W:
                nx0, nx1 = sx0, sx1

        return ZoneRect(round(nx0, 4), round(ny0, 4), round(nx1, 4), round(ny1, 4))

    def _set_zone_display_rect(self, zone_key: str, disp_rect: ZoneRect) -> None:
        z = self._ensure_zones_obj()
        stored = self._store_rect_norm(disp_rect)
        if zone_key == "body":
            z.body = stored
        elif zone_key == "header":
            z.header = stored
        elif zone_key == "footer":
            z.footer = stored

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._edit_mode and self._zones is not None:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
            pos = event.position()
            kind, target = self._hit_test(pos)
            if kind == "close":
                if target == "header":
                    self.activate_header(False)
                elif target == "footer":
                    self.activate_footer(False)
                event.accept()
                return
            if kind == "add":
                if target == "header":
                    self.activate_header(True)
                elif target == "footer":
                    self.activate_footer(True)
                event.accept()
                return
            if kind == "handle":
                zkey, mode = target.split(":", 1)
                self._selected_zone = zkey
                raw = (
                    self._zones.body
                    if zkey == "body"
                    else (self._zones.header if zkey == "header" else self._zones.footer)
                )
                if raw is not None:
                    self._drag_zone = zkey
                    self._drag_mode = mode
                    self._drag_start_pos = pos
                    self._drag_start_rect = self._display_rect_norm(raw)
                    self._drag_dirty = False
                    self.update()
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._drag_zone and self._drag_start_rect is not None and self._zones is not None:
            pr = self._page_rect_f()
            dx = (pos.x() - self._drag_start_pos.x()) / max(1.0, pr.width())
            dy = (pos.y() - self._drag_start_pos.y()) / max(1.0, pr.height())
            new_disp = self._update_dragged_rect(
                self._drag_zone, self._drag_mode, self._drag_start_rect, dx, dy
            )
            self._set_zone_display_rect(self._drag_zone, new_disp)
            self._drag_dirty = True
            self.update()
            event.accept()
            return

        if self._edit_mode:
            kind, target = self._hit_test(pos)
            if kind in ("add", "close"):
                self.setCursor(Qt.CursorShape.PointingHandCursor)
            elif kind == "handle":
                _, mode = target.split(":", 1)
                self.setCursor(_HANDLE_CURSORS.get(mode, Qt.CursorShape.ArrowCursor))
            else:
                self.setCursor(Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._drag_zone:
            was_dirty = self._drag_dirty
            self._drag_zone = ""
            self._drag_mode = ""
            self._drag_start_rect = None
            self._drag_dirty = False
            if was_dirty and self._zones is not None:
                self._zones.enabled = True
                self.zones_committed.emit(deepcopy(self._zones))
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        if not self._drag_zone:
            self.setCursor(Qt.CursorShape.ArrowCursor)
        super().leaveEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self._edit_mode:
            super().keyPressEvent(event)
            return

        key = event.key()
        if key == Qt.Key.Key_Escape:
            self.edit_exit_requested.emit()
            event.accept()
            return

        if self._zones is not None and key in (
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_Left,
            Qt.Key.Key_Right,
        ):
            step = 0.01 if (event.modifiers() & Qt.KeyboardModifier.ShiftModifier) else 0.002
            dx = -step if key == Qt.Key.Key_Left else (step if key == Qt.Key.Key_Right else 0.0)
            dy = -step if key == Qt.Key.Key_Up else (step if key == Qt.Key.Key_Down else 0.0)
            zkey = self._selected_zone
            if zkey == "header" and not self._is_header_active():
                zkey = "body"
            elif zkey == "footer" and not self._is_footer_active():
                zkey = "body"
            raw = (
                self._zones.body
                if zkey == "body"
                else (self._zones.header if zkey == "header" else self._zones.footer)
            )
            if raw is not None:
                disp = self._display_rect_norm(raw)
                moved = self._update_dragged_rect(zkey, "move", disp, dx, dy)
                self._set_zone_display_rect(zkey, moved)
                self._zones.enabled = True
                self.update()
                self.zones_committed.emit(deepcopy(self._zones))
                event.accept()
                return

        super().keyPressEvent(event)

    # ------------------------------------------------------------------
    # Pure QPainter Rendering
    # ------------------------------------------------------------------

    def paintEvent(self, _event: QPaintEvent) -> None:
        t = self._tokens
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

        rect_f = QRectF(self.rect())
        bg_col = QColor("#FFFFFF" if not t.is_dark else t.bg_elevated)
        painter.fillRect(rect_f, bg_col)

        if self._display_pixmap is not None and not self._display_pixmap.isNull():
            painter.drawPixmap(self.rect(), self._display_pixmap)
        elif self._text:
            painter.setFont(self._msg_font)
            painter.setPen(QColor(t.text_muted))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._text)

        self._close_tag_rects.clear()
        z = self._zones
        if z is not None:
            colors = self._zone_colors()
            if not self._edit_mode:
                if z.enabled:
                    for zkey in ("body", "header", "footer"):
                        zr = self.zone_rect_px(zkey)
                        if zr.isNull():
                            continue
                        col = QColor(colors[zkey])
                        col.setAlpha(115)
                        pen = QPen(col, 1.0, Qt.PenStyle.DashLine)
                        painter.setPen(pen)
                        painter.setBrush(Qt.BrushStyle.NoBrush)
                        painter.drawRect(zr.adjusted(0.5, 0.5, -0.5, -0.5))
            else:
                # Edit mode: semi-transparent outer mask leaving active zones clear
                outer = QPainterPath()
                outer.addRect(rect_f)
                inner = QPainterPath()
                body_px = self.zone_rect_px("body")
                if not body_px.isNull():
                    inner.addRect(body_px)
                hdr_px = self.zone_rect_px("header")
                if not hdr_px.isNull():
                    inner.addRect(hdr_px)
                ftr_px = self.zone_rect_px("footer")
                if not ftr_px.isNull():
                    inner.addRect(ftr_px)
                scrim_path = outer.subtracted(inner)
                scrim_alpha = 107 if t.is_dark else 56
                painter.fillPath(scrim_path, QColor(0, 0, 0, scrim_alpha))

                # Unactivated + 页眉 / + 页脚 dashed pills inside outer mask
                if hdr_px.isNull():
                    self._paint_add_pill(painter, self.add_header_pill_rect(), "+ 页眉", colors["header"])
                if ftr_px.isNull():
                    self._paint_add_pill(painter, self.add_footer_pill_rect(), "+ 页脚", colors["footer"])

                # Active zone boxes (draw unselected first, selected on top)
                labels = {"body": "正文", "header": "页眉", "footer": "页脚"}
                draw_order = [k for k in ("body", "header", "footer") if k != self._selected_zone]
                draw_order.append(self._selected_zone)
                for zkey in draw_order:
                    zr = self.zone_rect_px(zkey)
                    if zr.isNull():
                        continue
                    self._paint_zone_box(
                        painter,
                        zkey,
                        zr,
                        colors[zkey],
                        labels[zkey],
                        closable=(zkey in ("header", "footer")),
                        selected=(zkey == self._selected_zone),
                    )

        # Crisp 1px outer frame border
        painter.setPen(QPen(QColor(t.border), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect_f.adjusted(0.5, 0.5, -0.5, -0.5))
        painter.end()

    def _paint_add_pill(self, painter: QPainter, pill_rect: QRectF, text: str, color: QColor) -> None:
        if pill_rect.isNull():
            return
        t = self._tokens
        fill = QColor(t.bg_surface)
        fill.setAlpha(215 if not t.is_dark else 200)
        pen = QPen(color, 1.0, Qt.PenStyle.DashLine)
        painter.setBrush(QBrush(fill))
        painter.setPen(pen)
        painter.drawRoundedRect(pill_rect, 10.0, 10.0)
        painter.setFont(self._tag_font)
        painter.setPen(color)
        painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_zone_box(
        self,
        painter: QPainter,
        zone_key: str,
        rect_f: QRectF,
        color: QColor,
        label: str,
        *,
        closable: bool,
        selected: bool,
    ) -> None:
        t = self._tokens
        box = rect_f.adjusted(0.75, 0.75, -0.75, -0.75)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(color, 2.0 if selected else 1.5))
        painter.drawRect(box)

        # 8 rounded handles
        handle_fill = QColor("#FFFFFF" if not t.is_dark else t.bg_surface)
        painter.setBrush(QBrush(handle_fill))
        painter.setPen(QPen(color, 1.5))
        for pt in self._handle_points(box).values():
            painter.drawEllipse(pt, _HANDLE_RADIUS, _HANDLE_RADIUS)

        # Minimal micro-tag pill: place header tag at top-right to avoid colliding with body top-left tag
        tag_text = f"{label} ×" if closable else label
        painter.setFont(self._tag_font)
        fm = QFontMetrics(self._tag_font)
        tw = fm.horizontalAdvance(tag_text) + 12.0
        th = 18.0
        raw_tx = (box.right() - tw - 4.0) if zone_key == "header" else (box.left() + 4.0)
        tx = max(2.0, min(float(self.width()) - tw - 2.0, raw_tx))
        ty = box.top() - th - 2.0
        if ty < 2.0:
            ty = min(float(self.height()) - th - 2.0, box.top() + 4.0)
        tag_rect = QRectF(tx, ty, tw, th)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(color))
        painter.drawRoundedRect(tag_rect, 4.0, 4.0)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(tag_rect, Qt.AlignmentFlag.AlignCenter, tag_text)

        if closable:
            close_w = max(14.0, fm.horizontalAdvance("×") + 8.0)
            self._close_tag_rects[zone_key] = QRectF(
                tag_rect.right() - close_w,
                tag_rect.top(),
                close_w,
                tag_rect.height(),
            )
