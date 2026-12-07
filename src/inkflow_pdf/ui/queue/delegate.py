"""Custom card delegate rendering thumbnails, progress bars, and action pills."""

from __future__ import annotations

from typing import Any, Callable, Optional, Sequence

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)

from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QImage,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QResizeEvent,
)

from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConvertProgress,
    ConvertReport,
    DocKind,
    ErrorCode,
    FilePreflight,
    QueueItemStatus,
    error_message_zh,
)

from inkflow_pdf.ui.contracts import QueueItemState, ThemeMode, ThemeTokens

from inkflow_pdf.ui.icons import get_icon, paint_icon

from inkflow_pdf.ui.theme import (
    get_mono_font,
    get_theme_manager,
    get_ui_font,
    resolve_theme_tokens,
    ui_pt,
)

from .formatters import (
    QUEUE_ROW_HEIGHT,
    ROLE_ITEM_STATE,
    ROLE_THUMBNAIL,
    _CARD_PAD_X,
    _CARD_PAD_Y,
    _THUMB_H,
    _THUMB_W,
    _current_tokens,
    _tone_palette,
    format_done_summary,
    format_elapsed,
    format_file_size,
    preflight_badge_info,
)

# ---------------------------------------------------------------------------
# Virtualized Card Delegate
# ---------------------------------------------------------------------------


class QueueItemDelegate(QStyledItemDelegate):
    """High-craft custom card renderer with pixel-exact inline action hotzones."""

    def __init__(
        self,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        thumb_requester: Optional[Callable[[QueueItemState], None]] = None,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._tokens = _current_tokens(theme)
        self._thumb_requester = thumb_requester
        self._hovered_row: int = -1
        self._hovered_action: str = ""
        self._preview_active: bool = False
        self._ui_font = get_ui_font(ui_pt(9.5))
        self._title_font = get_ui_font(ui_pt(9.5), QFont.Weight.DemiBold)
        self._badge_font = get_ui_font(ui_pt(8.2), QFont.Weight.DemiBold)
        self._btn_font = get_ui_font(ui_pt(8.2), QFont.Weight.Medium)
        self._meta_font = get_mono_font(ui_pt(8.5))
        self._summary_font = get_ui_font(ui_pt(8.5), QFont.Weight.Medium)

    def apply_theme(self, theme: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(theme)

    def set_hover_state(self, row: int, action: str) -> bool:
        changed = (row != self._hovered_row) or (action != self._hovered_action)
        self._hovered_row = row
        self._hovered_action = action
        return changed

    def set_preview_active(self, active: bool) -> bool:
        flag = bool(active)
        changed = flag != self._preview_active
        self._preview_active = flag
        return changed

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        w = option.rect.width() if option.rect.width() > 0 else 560
        return QSize(w, QUEUE_ROW_HEIGHT)

    # ------------------------------------------------------------------
    # Shared Deterministic Layout & Hit-Testing Geometry
    # ------------------------------------------------------------------

    def _card_rect(self, item_rect: QRect) -> QRect:
        return item_rect.adjusted(_CARD_PAD_X, _CARD_PAD_Y, -_CARD_PAD_X, -_CARD_PAD_Y)

    def compute_hotzones(self, item_rect: QRect, item: QueueItemState) -> dict[str, QRect]:
        """Compute exact hit-test rectangles for all inline buttons on one row."""
        card = self._card_rect(item_rect)
        zones: dict[str, QRect] = {}
        status = item.status_key

        # Top-right compact icon buttons (22x22)
        icon_size = 22
        top_y = card.top() + 8
        rx = card.right() - 10

        # Remove button (always present unless actively converting)
        if status != "CONVERTING":
            rx -= icon_size
            zones["remove"] = QRect(rx, top_y, icon_size, icon_size)
            rx -= 4

        # Second top-right utility icon: retry (for failed/cancelled) or preview (for ready/done)
        if status in ("FAILED", "CANCELLED"):
            rx -= icon_size
            zones["retry"] = QRect(rx, top_y, icon_size, icon_size)
        elif status not in ("INVALID", "PREFLIGHTING"):
            rx -= icon_size
            zones["preview"] = QRect(rx, top_y, icon_size, icon_size)

        # Row 3 bottom action pills
        row3_y = card.bottom() - 25
        pill_h = 20
        fm_btn = QFontMetrics(self._btn_font)
        content_left = card.left() + 12 + _THUMB_W + 12

        if status in ("DONE", "PARTIAL"):
            specs = [
                ("force_ocr", "强制OCR重转"),
                ("report", "体检报告"),
                ("reveal", "定位"),
                ("open_word", "打开 Word"),
            ]
            bx = card.right() - 10
            for key, label in specs:
                bw = fm_btn.horizontalAdvance(label) + 16
                bx -= bw
                if bx < content_left + 90:
                    break
                zones[key] = QRect(bx, row3_y, bw, pill_h)
                bx -= 5
        elif status == "LOCKED":
            label = "输入密码解锁"
            bw = fm_btn.horizontalAdvance(label) + 30
            zones["unlock"] = QRect(content_left, row3_y, bw, pill_h)
        elif status in ("FAILED", "CANCELLED"):
            lbl_retry = "重试转换"
            bw_retry = fm_btn.horizontalAdvance(lbl_retry) + 18
            zones["retry_pill"] = QRect(content_left, row3_y, bw_retry, pill_h)
            if item.error_code != ErrorCode.ERR_INVALID_PDF and item.error_code != ErrorCode.ERR_EMPTY_FILE:
                lbl_ocr = "强制OCR重转"
                bw_ocr = fm_btn.horizontalAdvance(lbl_ocr) + 18
                zones["force_ocr"] = QRect(content_left + bw_retry + 6, row3_y, bw_ocr, pill_h)
        elif status == "READY":
            label = "选页预览"
            bw = fm_btn.horizontalAdvance(label) + 16
            bx = card.right() - 10 - bw
            if bx > content_left + 120:
                zones["preview_pill"] = QRect(bx, row3_y, bw, pill_h)

        return zones

    def hit_test_action(self, item_rect: QRect, item: QueueItemState, pos: QPoint) -> str:
        for action, rect in self.compute_hotzones(item_rect, item).items():
            if rect.contains(pos):
                return action
        return ""

    # ------------------------------------------------------------------
    # Painting
    # ------------------------------------------------------------------

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex,
    ) -> None:
        item = index.data(ROLE_ITEM_STATE)
        if not isinstance(item, QueueItemState):
            return

        t = self._tokens
        row = index.row()
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = row == self._hovered_row
        hovered_action = self._hovered_action if is_hovered else ""

        card = self._card_rect(option.rect)
        hotzones = self.compute_hotzones(option.rect, item)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # 1. Card surface & border
        if is_selected:
            bg = QColor(t.accent_soft if not t.is_dark else t.bg_selected)
            border = QColor(t.accent_border)
        elif is_hovered:
            bg = QColor(t.bg_hover)
            border = QColor(t.border_strong)
        else:
            bg = QColor(t.bg_surface)
            border = QColor(t.border)

        card_f = QRectF(card).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(border, 1.0))
        painter.drawRoundedRect(card_f, 10.0, 10.0)

        # Left accent indicator on selected card
        if is_selected:
            accent_bar = QRectF(card.left() + 1.5, card.top() + 10.0, 3.0, card.height() - 20.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(t.accent)))
            painter.drawRoundedRect(accent_bar, 1.5, 1.5)

        # 2. First-page micro-thumbnail (44x58)
        thumb_rect = QRect(
            card.left() + 12,
            card.top() + (card.height() - _THUMB_H) // 2,
            _THUMB_W,
            _THUMB_H,
        )
        thumb_pm = index.data(ROLE_THUMBNAIL)
        self._paint_thumbnail(painter, thumb_rect, item, thumb_pm)

        # Trigger lazy load for valid unlocked items missing a thumbnail
        if (
            (thumb_pm is None or (isinstance(thumb_pm, QPixmap) and thumb_pm.isNull()))
            and self._thumb_requester is not None
            and item.status_key not in ("LOCKED", "INVALID")
            and item.file_path
        ):
            self._thumb_requester(item)

        # 3. Top-right utility icon buttons
        right_edge_row1 = card.right() - 10
        for util_key, icon_name in (("remove", "x"), ("retry", "refresh"), ("preview", "eye")):
            rect = hotzones.get(util_key)
            if rect is None:
                continue
            right_edge_row1 = min(right_edge_row1, rect.left() - 6)
            btn_hovered = hovered_action == util_key
            if btn_hovered:
                fill_col = QColor(t.badge_err_bg if util_key == "remove" else t.bg_elevated)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(fill_col))
                painter.drawRoundedRect(QRectF(rect), 5.0, 5.0)
            if util_key == "remove" and btn_hovered:
                ic_col = t.badge_err_fg
            elif btn_hovered:
                ic_col = t.text_primary
            elif is_hovered or is_selected:
                ic_col = t.icon_default
            else:
                ic_col = t.icon_muted
            paint_icon(painter, icon_name, QRectF(rect).adjusted(4, 4, -4, -4), ic_col, stroke_width=1.6)

        content_left = thumb_rect.right() + 12

        # 4. Row 1: Elided filename + semantic preflight capsule badge
        badge_text, badge_tone = preflight_badge_info(item)
        fm_badge = QFontMetrics(self._badge_font)
        badge_w = fm_badge.horizontalAdvance(badge_text) + 16
        badge_h = 20

        fm_title = QFontMetrics(self._title_font)
        avail_for_title = max(60, right_edge_row1 - content_left - badge_w - 8)
        elided_name = fm_title.elidedText(item.file_name, Qt.TextElideMode.ElideRight, avail_for_title)
        title_actual_w = min(avail_for_title, fm_title.horizontalAdvance(elided_name))

        row1_rect = QRect(content_left, card.top() + 8, avail_for_title, 22)
        painter.setFont(self._title_font)
        painter.setPen(QColor(t.text_primary))
        painter.drawText(row1_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, elided_name)

        badge_x = min(content_left + title_actual_w + 8, right_edge_row1 - badge_w)
        badge_rect = QRect(badge_x, card.top() + 9, badge_w, badge_h)
        self._paint_pill(painter, badge_rect, badge_text, badge_tone, self._badge_font)

        # 5. Row 2: Monospace file size / page count / page range / error hint
        row2_y = card.top() + 31
        row2_w = max(80, card.right() - 12 - content_left)
        meta_parts: list[str] = []
        if item.file_size > 0:
            meta_parts.append(format_file_size(item.file_size))
        if item.page_count > 0:
            meta_parts.append(f"{item.page_count} 页")
        if item.is_empty_page_selection:
            meta_parts.append("已选 0 页")
        elif item.page_range:
            meta_parts.append(f"页码 {item.page_range}")
        if item.zones is not None and getattr(item.zones, "enabled", False):
            meta_parts.append("区域")

        status = item.status_key
        extra_text = ""
        extra_color = QColor(t.text_muted)
        if status == "LOCKED":
            extra_text = item.error_message or "请输入打开密码"
            extra_color = QColor(t.badge_warn_fg)
        elif status in ("INVALID", "FAILED"):
            extra_text = item.error_message or error_message_zh(item.error_code)
            extra_color = QColor(t.badge_err_fg)
        elif status == "QUEUED":
            extra_text = "排队中"
            extra_color = QColor(t.text_secondary)
        elif status == "CANCELLED":
            extra_text = "已取消"
            extra_color = QColor(t.text_muted)

        painter.setFont(self._meta_font)
        fm_meta = QFontMetrics(self._meta_font)
        base_meta = " · ".join(meta_parts)
        cur_x = content_left
        if base_meta:
            painter.setPen(QColor(t.text_secondary))
            base_w = min(row2_w, fm_meta.horizontalAdvance(base_meta))
            painter.drawText(
                QRect(cur_x, row2_y, base_w + 2, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                base_meta,
            )
            cur_x += base_w + 8

        if extra_text and cur_x < card.right() - 24:
            rem_w = card.right() - 12 - cur_x
            painter.setFont(self._summary_font)
            fm_extra = QFontMetrics(self._summary_font)
            prefix_sep = "· " if base_meta else ""
            elided_extra = fm_extra.elidedText(prefix_sep + extra_text, Qt.TextElideMode.ElideRight, rem_w)
            painter.setPen(extra_color)
            painter.drawText(
                QRect(cur_x, row2_y, rem_w, 18),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                elided_extra,
            )

        # 6. Row 3: State-specific progress bar, summary + hotzone pills, or unlock CTA
        row3_y = card.bottom() - 25
        if status == "CONVERTING":
            self._paint_converting_row(painter, content_left, card.right() - 12, row3_y, item)
        elif status in ("DONE", "PARTIAL"):
            self._paint_completed_row(painter, content_left, row3_y, item, hotzones, hovered_action)
        elif status == "LOCKED":
            unlock_rect = hotzones.get("unlock")
            if unlock_rect is not None:
                self._paint_action_pill(
                    painter,
                    unlock_rect,
                    "输入密码解锁",
                    tone="warn",
                    icon_name="lock",
                    hovered=(hovered_action == "unlock"),
                )
        elif status in ("FAILED", "CANCELLED"):
            if "retry_pill" in hotzones:
                self._paint_action_pill(
                    painter,
                    hotzones["retry_pill"],
                    "重试转换",
                    tone="neutral",
                    hovered=(hovered_action == "retry_pill"),
                )
            if "force_ocr" in hotzones:
                self._paint_action_pill(
                    painter,
                    hotzones["force_ocr"],
                    "强制OCR重转",
                    tone="info",
                    hovered=(hovered_action == "force_ocr"),
                )
        else:
            # READY / QUEUED / PREFLIGHTING / INVALID subtle guidance
            preview_rect = hotzones.get("preview_pill")
            hint_right = (preview_rect.left() - 8) if preview_rect is not None else (card.right() - 12)
            hint = self._ready_hint_text(item)
            if hint and hint_right > content_left + 40:
                painter.setFont(self._summary_font)
                fm_h = QFontMetrics(self._summary_font)
                elided_hint = fm_h.elidedText(hint, Qt.TextElideMode.ElideRight, hint_right - content_left)
                hint_col = QColor(t.badge_warn_fg if item.is_empty_page_selection else t.text_muted)
                painter.setPen(hint_col)
                painter.drawText(
                    QRect(content_left, row3_y, hint_right - content_left, 20),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    elided_hint,
                )
            if preview_rect is not None:
                pill_lbl = "退出预览" if (is_selected and self._preview_active) else "选页预览"
                self._paint_action_pill(
                    painter,
                    preview_rect,
                    pill_lbl,
                    tone="neutral",
                    hovered=(hovered_action == "preview_pill"),
                )

        painter.restore()

    def _ready_hint_text(self, item: QueueItemState) -> str:
        status = item.status_key
        if status == "PREFLIGHTING":
            return "预检中"
        if status == "INVALID":
            return "文件异常"
        if status == "QUEUED":
            return "排队中"
        if item.is_empty_page_selection:
            return "请至少勾选 1 页"
        return "就绪"

    def _paint_thumbnail(
        self,
        painter: QPainter,
        rect: QRect,
        item: QueueItemState,
        thumb_pm: Any,
    ) -> None:
        t = self._tokens
        rf = QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5)
        status = item.status_key

        if status == "LOCKED":
            bg, fg, bd = _tone_palette(t, "warn")
            painter.setBrush(QBrush(bg))
            painter.setPen(QPen(bd, 1.0))
            painter.drawRoundedRect(rf, 5.0, 5.0)
            paint_icon(painter, "lock", QRectF(rect).adjusted(11, 18, -11, -18), fg, stroke_width=1.7)
            return

        if status == "INVALID":
            bg, fg, bd = _tone_palette(t, "err")
            painter.setBrush(QBrush(bg))
            painter.setPen(QPen(bd, 1.0))
            painter.drawRoundedRect(rf, 5.0, 5.0)
            paint_icon(painter, "x-circle", QRectF(rect).adjusted(11, 18, -11, -18), fg, stroke_width=1.7)
            return

        painter.setBrush(QBrush(QColor(t.bg_elevated)))
        painter.setPen(QPen(QColor(t.border), 1.0))
        painter.drawRoundedRect(rf, 5.0, 5.0)

        if isinstance(thumb_pm, QPixmap) and not thumb_pm.isNull():
            inner = rect.adjusted(2, 2, -2, -2)
            dpr = max(
                1.0,
                float(painter.device().devicePixelRatioF()) if painter.device() is not None else 1.0,
            )
            phys_size = QSize(
                max(1, int(round(inner.width() * dpr))),
                max(1, int(round(inner.height() * dpr))),
            )
            scaled = thumb_pm.scaled(
                phys_size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            scaled.setDevicePixelRatio(dpr)
            logical_w = int(round(scaled.width() / dpr))
            logical_h = int(round(scaled.height() / dpr))
            tx = inner.left() + (inner.width() - logical_w) // 2
            ty = inner.top() + (inner.height() - logical_h) // 2
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(inner), 3.5, 3.5)
            painter.save()
            painter.setClipPath(clip)
            painter.drawPixmap(QRect(tx, ty, logical_w, logical_h), scaled)
            painter.restore()
        else:
            paint_icon(
                painter,
                "file-pdf",
                QRectF(rect).adjusted(11, 18, -11, -18),
                t.icon_muted,
                stroke_width=1.5,
            )

    def _paint_pill(
        self,
        painter: QPainter,
        rect: QRect,
        text: str,
        tone: str,
        font: QFont,
    ) -> None:
        bg, fg, bd = _tone_palette(self._tokens, tone)
        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 9.5, 9.5)
        painter.setFont(font)
        painter.setPen(fg)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_action_pill(
        self,
        painter: QPainter,
        rect: QRect,
        text: str,
        *,
        tone: str = "neutral",
        icon_name: str = "",
        hovered: bool = False,
    ) -> None:
        t = self._tokens
        if tone == "neutral":
            bg = QColor(t.bg_hover if hovered else t.bg_elevated)
            fg = QColor(t.text_primary if hovered else t.text_secondary)
            bd = QColor(t.border_strong if hovered else t.border)
        else:
            bg, fg, bd = _tone_palette(t, tone)
            if hovered:
                bd = QColor(fg)

        painter.setBrush(QBrush(bg))
        painter.setPen(QPen(bd, 1.0))
        painter.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 6.0, 6.0)

        painter.setFont(self._btn_font)
        painter.setPen(fg)
        if icon_name:
            ic_rect = QRectF(rect.left() + 7, rect.top() + 4, 12, 12)
            paint_icon(painter, icon_name, ic_rect, fg, stroke_width=1.6)
            text_rect = QRect(rect.left() + 21, rect.top(), rect.width() - 25, rect.height())
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)
        else:
            painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_converting_row(
        self,
        painter: QPainter,
        left_x: int,
        right_x: int,
        y: int,
        item: QueueItemState,
    ) -> None:
        t = self._tokens
        total = item.progress_total or item.page_count
        cur = item.progress_current
        if total > 0:
            prog_text = f"第 {cur}/{total} 页 · {format_elapsed(item.elapsed_sec)}"
        else:
            prog_text = f"处理中 · {format_elapsed(item.elapsed_sec)}"

        painter.setFont(self._meta_font)
        fm = QFontMetrics(self._meta_font)
        text_w = fm.horizontalAdvance(prog_text) + 6

        bar_right = right_x - text_w - 10
        bar_w = max(80, bar_right - left_x)
        bar_h = 6
        bar_y = y + 7

        # Track
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor(t.progress_track)))
        painter.drawRoundedRect(QRectF(left_x, bar_y, bar_w, bar_h), 3.0, 3.0)

        # Fill
        ratio = item.progress_ratio
        fill_w = max(6.0, bar_w * ratio) if ratio > 0 else min(28.0, bar_w * 0.12)
        painter.setBrush(QBrush(QColor(t.progress_fill)))
        painter.drawRoundedRect(QRectF(left_x, bar_y, min(bar_w, fill_w), bar_h), 3.0, 3.0)

        # Right-aligned mono page & elapsed text
        painter.setPen(QColor(t.accent))
        painter.drawText(
            QRect(right_x - text_w, y, text_w, 20),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            prog_text,
        )

    def _paint_completed_row(
        self,
        painter: QPainter,
        left_x: int,
        y: int,
        item: QueueItemState,
        hotzones: dict[str, QRect],
        hovered_action: str,
    ) -> None:
        t = self._tokens
        action_specs = (
            ("open_word", "打开 Word", "ok"),
            ("reveal", "定位", "neutral"),
            ("report", "体检报告", "info"),
            ("force_ocr", "强制OCR重转", "neutral"),
        )
        leftmost_btn = 10_000
        for key, label, tone in action_specs:
            rect = hotzones.get(key)
            if rect is not None:
                leftmost_btn = min(leftmost_btn, rect.left())
                self._paint_action_pill(
                    painter,
                    rect,
                    label,
                    tone=tone,
                    hovered=(hovered_action == key),
                )

        summary_right = leftmost_btn - 8 if leftmost_btn < 10_000 else left_x + 260
        avail = max(40, summary_right - left_x)
        summary = format_done_summary(item)
        painter.setFont(self._summary_font)
        fm = QFontMetrics(self._summary_font)
        elided = fm.elidedText(summary, Qt.TextElideMode.ElideRight, avail)
        fg = QColor(t.badge_ok_fg if item.status_key == "DONE" else t.badge_warn_fg)
        painter.setPen(fg)
        painter.drawText(
            QRect(left_x, y, avail, 20),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided,
        )
