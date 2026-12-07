"""Custom recognition zone editing controller and preflight report formatter."""

from __future__ import annotations

from copy import deepcopy

from pathlib import Path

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

from inkflow_pdf.core.presets import PRESETS

from inkflow_pdf.ui.icons import get_icon, paint_icon, render_icon_pixmap

from inkflow_pdf.ui.widgets.queue_list import format_elapsed, format_file_size, preflight_badge_info

from .thumbs import (
    extract_warning_page_number,
)
from .cards import (
    _WarningRowCard,
)

class PreviewZoneReportMixin:
    """Custom recognition zone editing controller and preflight report formatter."""


    # ------------------------------------------------------------------
    # Recognition Zones Editing & Silhouette Logic
    # ------------------------------------------------------------------

    def _active_item_zones(self) -> Optional[RecognitionZones]:
        if self._item is not None and self._item.zones is not None:
            return self._item.zones
        return self._draft_zones

    def _sync_item_zones_to_canvas(self) -> None:
        item = self._item
        has_active = bool(item is not None and item.zones is not None and getattr(item.zones, "enabled", False))
        self._btn_zone_edit.set_has_zones(has_active)
        self._canvas.set_zones(self._active_item_zones())
        self._sync_zone_bar_buttons()

    def _sync_zone_bar_buttons(self) -> None:
        z = self._canvas.zones()
        hdr_on = bool(z is not None and z.header_policy == ZoneExtractPolicy.SEPARATE and z.header is not None)
        ftr_on = bool(z is not None and z.footer_policy == ZoneExtractPolicy.SEPARATE and z.footer is not None)
        self._btn_zone_header.setChecked(hdr_on)
        self._btn_zone_footer.setChecked(ftr_on)
        self._btn_zone_silhouette.setChecked(self._use_silhouette)

    def _on_zone_edit_toggled(self, checked: bool) -> None:
        self._apply_zone_edit_state(checked)

    def _apply_zone_edit_state(self, enabled: bool) -> None:
        flag = bool(enabled) and self._item is not None and not self._item.is_locked and self._item.status_key != "INVALID"
        self._zone_edit_mode = flag
        self._zone_bar.setVisible(flag)
        self._btn_zone_edit.setIcon(
            get_icon("crop", 13, self._tokens.accent if flag else self._tokens.text_secondary, theme=self._tokens)
        )
        self._canvas.set_use_silhouette(self._use_silhouette)
        self._canvas.set_edit_mode(flag)
        if flag:
            self._btn_zone_silhouette.blockSignals(True)
            self._btn_zone_silhouette.setChecked(self._use_silhouette)
            self._btn_zone_silhouette.blockSignals(False)
            self._sync_item_zones_to_canvas()
            if self._use_silhouette or (self._item is not None and self._item.zones is None and self._draft_zones is None):
                self._request_silhouette()
        else:
            self._sync_item_zones_to_canvas()
        self._apply_canvas_pixmap()

    def _request_silhouette(self) -> None:
        item = self._item
        if item is None or item.is_locked or self._preview_service is None:
            return
        if not item.file_path or not Path(item.file_path).is_file():
            return
        pa = item.preflight.page_analyses if item.preflight is not None else None
        self._pending_silhouette_req_id = self._preview_service.request_silhouette_and_suggestion(
            item.item_id,
            item.file_path,
            password=item.password,
            page_analyses=pa,
            is_dark=self._tokens.is_dark,
        )

    def _on_silhouette_ready(
        self,
        req_id: str,
        item_id: str,
        file_path: str,
        qimage: object,
        suggested_zones: object,
    ) -> None:
        if self._item is None or self._item.item_id != item_id or self._item.file_path != file_path:
            return
        if self._pending_silhouette_req_id and req_id != self._pending_silhouette_req_id:
            pass
        if isinstance(qimage, QImage) and not qimage.isNull():
            self._silhouette_pixmap = QPixmap.fromImage(qimage)
        if (
            self._item.zones is None
            and self._draft_zones is None
            and isinstance(suggested_zones, RecognitionZones)
        ):
            self._draft_zones = deepcopy(suggested_zones)
            self._draft_zones.enabled = True
            if self._zone_edit_mode:
                self._canvas.set_zones(self._draft_zones)
                self._sync_zone_bar_buttons()
        if self._zone_edit_mode and self._use_silhouette:
            self._apply_canvas_pixmap()

    def _on_silhouette_failed(
        self,
        _req_id: str,
        item_id: str,
        _file_path: str,
        _error_code: str,
        _error_message: str,
    ) -> None:
        if self._item is not None and self._item.item_id == item_id:
            self._pending_silhouette_req_id = ""

    def _on_zone_header_clicked(self) -> None:
        self._canvas.activate_header(self._btn_zone_header.isChecked())

    def _on_zone_footer_clicked(self) -> None:
        self._canvas.activate_footer(self._btn_zone_footer.isChecked())

    def _on_zone_silhouette_toggled(self, checked: bool) -> None:
        self._use_silhouette = bool(checked)
        self._canvas.set_use_silhouette(self._use_silhouette)
        if self._use_silhouette and self._silhouette_pixmap is None:
            self._request_silhouette()
        self._apply_canvas_pixmap()

    def _on_zone_reset_clicked(self) -> None:
        item = self._item
        if item is None:
            return
        self._draft_zones = None
        item.zones = None
        self._btn_zone_edit.set_has_zones(False)
        self._canvas.set_zones(RecognitionZones(enabled=True) if self._zone_edit_mode else None)
        self._sync_zone_bar_buttons()
        if self._zone_edit_mode:
            self._request_silhouette()
        self.zones_changed.emit(item.item_id, None)
        self.toast_requested.emit("已重置", "info")

    def _on_zone_apply_all_clicked(self) -> None:
        z = self._canvas.zones()
        if z is None:
            return
        committed = deepcopy(z)
        committed.enabled = True
        self.apply_zones_to_all_requested.emit(committed)

    def _on_canvas_zones_committed(self, zones_obj: object) -> None:
        item = self._item
        if item is None or not isinstance(zones_obj, RecognitionZones):
            return
        committed = deepcopy(zones_obj)
        committed.enabled = True
        self._draft_zones = deepcopy(committed)
        item.zones = deepcopy(committed)
        self._btn_zone_edit.set_has_zones(True)
        self._sync_zone_bar_buttons()
        self.zones_changed.emit(item.item_id, committed)

    def eventFilter(self, watched: object, event: QEvent) -> bool:
        etype = event.type()
        if etype == QEvent.Type.NativeGesture and isinstance(event, QNativeGestureEvent):
            if watched in (self._canvas_scroll, self._canvas_scroll.viewport()):
                if event.gestureType() == Qt.NativeGestureType.ZoomNativeGesture:
                    if (
                        self.current_subtab == "pages"
                        and self._item is not None
                        and not self._item.is_locked
                        and self._item.page_count > 0
                        and self._pages_state_stack.currentIndex() == 3
                    ):
                        delta = float(event.value())
                        if abs(delta) > 1e-4:
                            self._step_zoom(delta)
                            event.accept()
                            return True
        elif etype == QEvent.Type.Wheel and isinstance(event, QWheelEvent):
            if watched in (self._canvas_scroll, self._canvas_scroll.viewport()):
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    if self._handle_ctrl_wheel(event):
                        return True
        elif etype == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            if watched in (self._canvas_scroll, self._canvas_scroll.viewport(), self._thumb_list):
                if self._handle_preview_key_event(event):
                    return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self._handle_preview_key_event(event):
            return
        super().keyPressEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if (event.modifiers() & Qt.KeyboardModifier.ControlModifier) and self._handle_ctrl_wheel(event):
            return
        super().wheelEvent(event)

    # ------------------------------------------------------------------
    # Quality Inspection Sub-view Logic
    # ------------------------------------------------------------------

    def _clear_warning_rows(self) -> None:
        self._warning_buttons.clear()
        while self._warnings_list_lay.count() > 0:
            child = self._warnings_list_lay.takeAt(0)
            w = child.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()

    def _refresh_report_view(self) -> None:
        item = self._item
        if item is None or (item.report is None and item.preflight is None):
            self._recommended_preset = None
            self._current_warnings = []
            self._book_recommend_card.setVisible(False)
            self._tile_skipped_non_body.setVisible(False)
            self._report_state_stack.setCurrentIndex(0)
            return

        self._report_state_stack.setCurrentIndex(1)
        self._clear_warning_rows()
        rep = item.report
        pf = item.preflight

        self._rep_title_lbl.setText(item.file_name)
        self._rep_title_lbl.setToolTip(item.file_path)

        # Compute extracted char count estimate from preflight page_analyses
        total_chars = 0
        if pf is not None and pf.page_analyses:
            total_chars = sum(max(pa.visible_chars, pa.char_count) for pa in pf.page_analyses)

        if rep is not None:
            self._recommended_preset = None
            self._btn_apply_preset.setVisible(False)
            self._book_recommend_card.setVisible(False)
            status_map = {
                "DONE": ("转换完成", "ok"),
                "PARTIAL": ("部分完成", "warn"),
                "FAILED": ("转换失败", "err"),
                "CANCELLED": ("已取消", "neutral"),
            }
            st_lbl, st_tone = status_map.get(item.status_key, ("已完成", "ok"))
            self._rep_status_badge.set_badge(st_lbl, st_tone)

            mode_zh = "流式文档" if rep.mode == ConvertMode.FLOWING else "精准版面"
            preset_zh = PRESETS[rep.preset].name_zh if rep.preset in PRESETS else rep.preset.value
            size_str = format_file_size(rep.output_size_bytes) if rep.output_size_bytes > 0 else "—"
            skipped_non_body = int(getattr(rep, "skipped_non_body_pages", 0) or 0)
            meta_parts = [f"模式：{mode_zh}", f"预设：{preset_zh}", f"输出：{size_str}"]
            if rep.watermarks_removed > 0:
                meta_parts.append(f"去水印 {rep.watermarks_removed} 处")
            if skipped_non_body > 0:
                meta_parts.append(f"已过滤非正文页：{skipped_non_body} 页")
            self._rep_meta_lbl.setText(" · ".join(meta_parts))

            has_output = bool(rep.output_path or item.output_path) and item.status_key in ("DONE", "PARTIAL")
            self._rep_actions_row.setVisible(has_output)
            self._rep_diag_row.setVisible(True)

            self._tile_elapsed.set_value(format_elapsed(rep.elapsed_sec))
            t_pages = rep.total_pages or item.page_count
            c_pages = rep.converted_pages or (t_pages if item.status_key in ("DONE", "PARTIAL") else 0)
            self._tile_pages.set_value(f"{c_pages} / {t_pages} 页" if t_pages else f"{c_pages} 页")

            rep_chars = int(getattr(rep, "extracted_chars", 0) or 0) or total_chars
            self._tile_chars.set_value(f"{rep_chars:,} 字" if rep_chars > 0 else "—")

            tbl_str = f"{rep.tables_detected} 个"
            if rep.tables_merged > 0:
                tbl_str += f" (合{rep.tables_merged})"
            self._tile_tables.set_value(tbl_str)
            self._tile_images.set_value(f"{rep.images_extracted} 张")
            self._tile_ocr.set_value(f"{rep.ocr_pages} 页")

            if skipped_non_body > 0:
                self._tile_skipped_non_body.set_value(f"{skipped_non_body} 页")
                self._tile_skipped_non_body.setVisible(True)
            else:
                self._tile_skipped_non_body.setVisible(False)

            warnings = list(rep.warnings)
            for fp in rep.failed_pages:
                warnings.append(f"第 {fp} 页转换失败，已降级或跳过")
            if item.status_key == "FAILED" and (item.error_message or rep.error_message):
                err_txt = item.error_message or rep.error_message
                if err_txt not in warnings:
                    warnings.insert(0, err_txt)
            self._current_warnings = [str(w).strip() for w in warnings if str(w).strip()]
            self._populate_warnings(self._current_warnings)
            self._btn_force_ocr.setVisible(item.status_key != "INVALID")
        else:
            # Preflight-only summary before conversion
            assert pf is not None
            self._rep_status_badge.set_badge("待转换", "info")
            self._rep_actions_row.setVisible(False)
            self._rep_diag_row.setVisible(True)
            self._tile_skipped_non_body.setVisible(False)
            self._recommended_preset = pf.recommended_preset
            preset_zh = PRESETS[pf.recommended_preset].name_zh
            self._rep_meta_lbl.setText(f"推荐预设：{preset_zh}")
            self._sync_apply_preset_button()
            self._sync_book_recommend_banner()
            self._tile_elapsed.set_value("待转换")
            self._tile_pages.set_value(f"{pf.page_count} 页")
            self._tile_chars.set_value(f"{total_chars:,} 字" if total_chars > 0 else "—")
            self._tile_tables.set_value("—")
            self._tile_images.set_value("—")
            need_ocr = pf.scanned_pages + pf.garbled_pages + pf.hybrid_ocr_pages
            self._tile_ocr.set_value(f"预计 {need_ocr} 页" if need_ocr > 0 else "0 页")

            pf_warnings = list(pf.warnings)
            for pa in pf.page_analyses:
                for note in pa.notes:
                    pf_warnings.append(f"第 {pa.page_index + 1} 页：{note}")
            if item.status_key in ("INVALID", "LOCKED") and item.error_message:
                pf_warnings.insert(0, item.error_message)
            self._current_warnings = [str(w).strip() for w in pf_warnings if str(w).strip()]
            self._populate_warnings(self._current_warnings)
            self._btn_force_ocr.setVisible(not item.is_locked and item.status_key != "INVALID")

    def _sync_apply_preset_button(self) -> None:
        item = self._item
        rec = self._recommended_preset
        if (
            item is None
            or item.report is not None
            or item.is_locked
            or item.status_key == "INVALID"
            or rec is None
            or rec not in PRESETS
        ):
            self._btn_apply_preset.setVisible(False)
            return
        preset_zh = PRESETS[rec].name_zh
        self._btn_apply_preset.setText("套用推荐预设")
        self._btn_apply_preset.setToolTip(f"切换为「{preset_zh}」")
        self._btn_apply_preset.setVisible(True)

    def _sync_book_recommend_banner(self) -> None:
        item = self._item
        if (
            item is None
            or item.report is not None
            or item.preflight is None
            or item.is_locked
            or item.status_key == "INVALID"
            or self._body_only_enabled
        ):
            self._book_recommend_card.setVisible(False)
            return
        looks_like_book = bool(getattr(item.preflight, "looks_like_book", False))
        self._book_recommend_card.setVisible(looks_like_book)

    def build_report_summary_text(self) -> str:
        """Format structured diagnostic summary covering preflight, done, and failed states."""
        item = self._item
        if item is None:
            return ""
        rep = item.report
        pf = item.preflight
        lines: list[str] = ["【EdiTool 质量体检摘要】", f"文件：{item.file_name}"]
        if item.file_path:
            lines.append(f"源路径：{item.file_path}")

        total_chars = 0
        if pf is not None and pf.page_analyses:
            total_chars = sum(max(pa.visible_chars, pa.char_count) for pa in pf.page_analyses)

        if rep is not None:
            status_zh = {
                "DONE": "转换完成",
                "PARTIAL": "部分完成",
                "FAILED": "转换失败",
                "CANCELLED": "已取消",
            }.get(item.status_key, item.status_key)
            lines.append(f"状态：{status_zh}")
            out_path = rep.output_path or item.output_path
            if out_path:
                lines.append(f"输出路径：{out_path}")
            mode_zh = "可编辑流式" if rep.mode == ConvertMode.FLOWING else "精准版面"
            preset_zh = PRESETS[rep.preset].name_zh if rep.preset in PRESETS else rep.preset.value
            lines.append(f"配置：模式={mode_zh} · 预设={preset_zh}")
            t_pages = rep.total_pages or item.page_count
            c_pages = rep.converted_pages or (t_pages if item.status_key in ("DONE", "PARTIAL") else 0)
            rep_chars = int(getattr(rep, "extracted_chars", 0) or 0) or total_chars
            skipped_non_body = int(getattr(rep, "skipped_non_body_pages", 0) or 0)
            metrics = [
                f"耗时 {format_elapsed(rep.elapsed_sec)}",
                f"页数 {c_pages}/{t_pages} 页" if t_pages else f"页数 {c_pages} 页",
                f"表格 {rep.tables_detected} 个" + (f"（合并 {rep.tables_merged}）" if rep.tables_merged > 0 else ""),
                f"图片 {rep.images_extracted} 张",
                f"OCR {rep.ocr_pages} 页",
            ]
            if rep_chars > 0:
                metrics.insert(2, f"字数 {rep_chars:,} 字")
            if skipped_non_body > 0:
                metrics.append(f"已过滤非正文页：{skipped_non_body} 页")
            if rep.output_size_bytes > 0:
                metrics.append(f"输出体积 {format_file_size(rep.output_size_bytes)}")
            lines.append("核心指标：" + " · ".join(metrics))
            if item.status_key == "FAILED":
                err_msg = item.error_message or rep.error_message or error_message_zh(rep.error_code)
                if err_msg:
                    lines.append(f"失败原因：{err_msg}")
        elif pf is not None:
            badge_txt, _ = preflight_badge_info(item)
            preset_zh = PRESETS[pf.recommended_preset].name_zh if pf.recommended_preset in PRESETS else ""
            lines.append(f"状态：待转换（预检诊断 · {badge_txt}）")
            need_ocr = pf.scanned_pages + pf.garbled_pages + pf.hybrid_ocr_pages
            pf_metrics = [
                f"总页数 {pf.page_count} 页",
                f"原生 {pf.native_pages} 页",
                f"预计需 OCR {need_ocr} 页",
            ]
            if total_chars > 0:
                pf_metrics.append(f"预计字数 {total_chars:,} 字")
            if preset_zh:
                pf_metrics.append(f"推荐预设「{preset_zh}」")
            if bool(getattr(pf, "looks_like_book", False)):
                pf_metrics.append("检测到书籍版式")
            lines.append("预检指标：" + " · ".join(pf_metrics))
        else:
            lines.append(f"状态：{item.status_key}")
            if item.error_message:
                lines.append(f"提示：{item.error_message}")

        if self._current_warnings:
            lines.append(f"逐页提示（共 {len(self._current_warnings)} 条）：")
            for warn in self._current_warnings:
                lines.append(f"- {warn}")
        else:
            lines.append("逐页提示：无异常告警")

        return "\n".join(lines)

    def copy_report_summary(self) -> str:
        """Copy formatted diagnostic summary to OS clipboard and emit toast feedback."""
        summary = self.build_report_summary_text()
        if not summary:
            return ""
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(summary)
        self.toast_requested.emit("已复制质量体检摘要", "ok")
        return summary

    def _on_apply_preset_clicked(self) -> None:
        if self._recommended_preset is None or self._recommended_preset not in PRESETS:
            return
        preset_zh = PRESETS[self._recommended_preset].name_zh
        self.apply_preset_requested.emit(self._recommended_preset)
        self.toast_requested.emit(f"已套用「{preset_zh}」", "ok")

    def _on_enable_body_only_clicked(self) -> None:
        self.enable_body_only_requested.emit()
        self.toast_requested.emit("已开启专注正文", "ok")

    def _populate_warnings(self, warnings: Sequence[str]) -> None:
        t = self._tokens
        cleaned = [str(w).strip() for w in warnings if str(w).strip()]
        if not cleaned:
            ok_lbl = QLabel("无异常告警", self._warnings_card)
            ok_lbl.setWordWrap(True)
            ok_lbl.setStyleSheet(
                f"color: {t.badge_ok_fg}; background-color: {t.badge_ok_bg};"
                f" border: 1px solid {t.badge_ok_border}; border-radius: 7px;"
                f" padding: 8px 10px; font-size: 12px;"
            )
            self._warnings_list_lay.addWidget(ok_lbl)
            self._warnings_hint_lbl.setVisible(False)
            return

        self._warnings_hint_lbl.setVisible(True)
        for text in cleaned:
            pno = extract_warning_page_number(text)
            card = _WarningRowCard(
                text,
                page_num=pno,
                theme=t,
                parent=self._warnings_card,
            )
            if pno is not None:
                card.clicked.connect(lambda *_args, p=pno: self._jump_from_warning(p))
            self._warnings_list_lay.addWidget(card)
            self._warning_buttons.append(card)

    def _jump_from_warning(self, page_num: int) -> None:
        self.set_subtab("pages")
        self.jump_to_page(page_num)

    # ------------------------------------------------------------------
    # Button Slots & Theme Updates
    # ------------------------------------------------------------------

    def _on_unlock_clicked(self) -> None:
        if self._item is not None:
            self.unlock_requested.emit(self._item.item_id)

    def _on_force_ocr_clicked(self) -> None:
        if self._item is not None:
            self.force_ocr_requested.emit(self._item.item_id)

    def _on_open_output_clicked(self) -> None:
        if self._item is None:
            return
        path = (self._item.report.output_path if self._item.report else "") or self._item.output_path
        if path:
            self.open_output_requested.emit(path)

    def _on_reveal_output_clicked(self) -> None:
        if self._item is None:
            return
        path = (self._item.report.output_path if self._item.report else "") or self._item.output_path
        if path:
            self.reveal_output_requested.emit(path)
