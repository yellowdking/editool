"""Queue action handlers, recognition zone workflows, task spec builder, and drag-and-drop."""

from __future__ import annotations

from copy import deepcopy

from pathlib import Path

from typing import Any, Optional, Sequence

from PySide6.QtGui import QDragEnterEvent, QDragLeaveEvent, QDropEvent, QImage

from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    DocKind,
    ErrorCode,
    FilePreflight,
    OCRMode,
    PageAnalysis,
    PageType,
    PresetId,
    QueueItemStatus,
)

from inkflow_pdf.core.page_range import PageRangeError, format_page_range, parse_page_range

from inkflow_pdf.ui.contracts import (
    PreviewKind,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    ThemeTokens,
)

from inkflow_pdf.ui.widgets.drop_zone import (
    DropZoneWidget,
    collect_pdf_paths,
    has_acceptable_drop_urls,
)

from .samples_dialogs import (
    _PasswordPromptDialog,
    _repolish,
)

class WorkbenchActionsMixin:
    """Queue action handlers, recognition zone workflows, task spec builder, and drag-and-drop."""


    # ------------------------------------------------------------------
    # Internal Event Wiring & Bidirectional Sync
    # ------------------------------------------------------------------

    def _on_right_tab_changed(self, key: str) -> None:
        is_preview = key == "preview"
        self._right_stack.setCurrentIndex(1 if is_preview else 0)
        self._quick_bar.set_preview_active(is_preview)
        self._queue_view.set_preview_active(is_preview)
        total_w = self._splitter.width()
        if total_w > 780:
            cur_sizes = self._splitter.sizes()
            if len(cur_sizes) == 2:
                if is_preview:
                    target_r = min(520, max(440, int(total_w * 0.44)))
                    target_l = max(440, total_w - target_r)
                else:
                    target_r = min(380, max(340, self._config_right_w))
                    target_l = max(440, total_w - target_r)
                self._splitter.setSizes([target_l, target_r])

    def _sync_view_state(self) -> None:
        items = self._queue_model.items()
        total = len(items)
        empty = total == 0
        self._left_stack.setCurrentIndex(0 if empty else 1)
        self._queue_view.set_batch_running(self._is_batch_running)

        locked_cnt = sum(1 for it in items if it.is_locked)
        done_cnt = sum(1 for it in items if it.status_key in ("DONE", "PARTIAL"))
        abnormal_cnt = sum(
            1 for it in items if it.status_key in ("FAILED", "INVALID", "CANCELLED")
        )
        empty_pages_cnt = sum(
            1
            for it in items
            if it.is_empty_page_selection
            and not it.is_locked
            and it.status_key != "INVALID"
        )
        convertible_cnt = sum(
            1
            for it in items
            if it.status_key in ("READY", "FAILED", "CANCELLED", "DONE", "PARTIAL")
            and not it.is_locked
            and not it.is_empty_page_selection
        )

        # Stats badge
        parts = [f"{total} 项"]
        if locked_cnt > 0:
            parts.append(f"{locked_cnt} 加密")
        elif done_cnt > 0:
            parts.append(f"{done_cnt} 完成")
        badge_tone = "warn" if locked_cnt > 0 else ("ok" if done_cnt == total and total > 0 else "neutral")
        self._queue_stats_badge.set_badge(" · ".join(parts), badge_tone)

        self._btn_clear_done.setVisible(done_cnt > 0 and not self._is_batch_running)
        self._btn_clear_failed.setVisible(abnormal_cnt > 0 and not self._is_batch_running)
        self._btn_clear_all.setEnabled(total > 0 and not self._is_batch_running)

        self._config_panel.set_queue_summary(
            convertible_cnt,
            total,
            locked_count=locked_cnt,
            empty_pages_count=empty_pages_cnt,
        )
        self._preview_panel.set_queue_count(total)

    def _refresh_global_progress(self, active_item: Optional[QueueItemState]) -> None:
        items = self._queue_model.items()
        eligible = [it for it in items if it.status_key not in ("LOCKED", "INVALID")]
        if not eligible:
            return
        total = len(eligible)
        done_units = 0.0
        completed_count = 0
        current_name = active_item.file_name if active_item is not None else ""
        for it in eligible:
            st = it.status_key
            if st in ("DONE", "PARTIAL", "FAILED", "CANCELLED"):
                done_units += 1.0
                completed_count += 1
            elif st == "CONVERTING":
                done_units += it.progress_ratio
                if not current_name:
                    current_name = it.file_name

        pct = (done_units / float(total)) * 100.0
        idx_disp = min(total, completed_count + 1)
        status_txt = f"正在转换 {idx_disp}/{total}" + (f" · {current_name}" if current_name else "")
        self._config_panel.set_converting(
            True,
            progress_pct=pct,
            status_text=status_txt,
            elapsed_sec=self._batch_elapsed_sec,
            show_progress_bar=True,
        )

    def _persist_global_options(self, options: ConvertOptions) -> None:
        if self._config_manager is None:
            return
        cfg_obj = getattr(self._config_manager, "config", None)
        if cfg_obj is None:
            return
        try:
            update_fn = getattr(cfg_obj, "update_from_options", None)
            if callable(update_fn):
                update_fn(options)
            if hasattr(cfg_obj, "body_only"):
                cfg_obj.body_only = bool(getattr(options, "body_only", False))
            if hasattr(cfg_obj, "body_only_keep_toc"):
                cfg_obj.body_only_keep_toc = bool(getattr(options, "body_only_keep_toc", False))
            save_fn = getattr(self._config_manager, "save", None)
            if callable(save_fn):
                save_fn(cfg_obj)
        except Exception:
            pass

    def _on_global_options_changed(self, options: ConvertOptions) -> None:
        self._preview_panel.set_current_preset(options.preset)
        self._preview_panel.set_body_only_enabled(bool(getattr(options, "body_only", False)))
        self._persist_global_options(options)
        self.options_changed.emit(options)

    def _on_after_convert_action_changed(self, action: str) -> None:
        if self._config_manager is not None:
            cfg_obj = getattr(self._config_manager, "config", None)
            if cfg_obj is not None and hasattr(cfg_obj, "after_convert_action"):
                try:
                    cfg_obj.after_convert_action = action
                    self._config_manager.save(cfg_obj)
                except Exception:
                    pass
        self.after_convert_action_changed.emit(action)

    def _on_apply_recommended_preset(self, preset_id: object) -> None:
        if isinstance(preset_id, PresetId):
            self._config_panel.select_preset(preset_id, emit=True)
            self._preview_panel.set_current_preset(preset_id)

    def _on_enable_body_only_requested(self) -> None:
        self._config_panel.set_body_only(True, emit=True)
        self._preview_panel.set_body_only_enabled(True)

    def _emit_toast(self, message: str, tone: str = "info") -> None:
        if message:
            self.toast_requested.emit(message, tone)

    def _on_queue_item_selected(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id) if item_id else None
        self._quick_bar.set_item(item)
        self._preview_panel.set_item(item)

    def _on_queue_action(self, item_id: str, action: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return

        if action == "remove":
            if item.status_key == "CONVERTING":
                return
            removed = self._queue_model.remove_item(item_id)
            if removed is not None:
                self._preview_service.cancel_for_file(removed.file_path)
                self._requested_queue_thumbs.discard(item_id)
            if self._queue_model.rowCount() > 0:
                cur_id = self._queue_view.selected_item_id()
                if not cur_id:
                    first = self._queue_model.item_at(0)
                    if first is not None:
                        self._queue_view.select_item_id(first.item_id)
            else:
                self._quick_bar.set_item(None)
                self._preview_panel.set_item(None)
            self._sync_view_state()
            if removed is not None:
                self.items_removed.emit([removed.item_id])
            return

        if action in ("move_up", "move_down"):
            if self._is_batch_running or item.is_active:
                return
            delta = -1 if action == "move_up" else 1
            if self._queue_model.move_item(item_id, delta):
                self._queue_view.select_item_id(item_id)
            return

        if action == "preview":
            if (
                self.current_right_tab() == "preview"
                and self._preview_panel.current_subtab == "pages"
                and self._queue_view.selected_item_id() == item_id
            ):
                self.set_right_tab("config")
            else:
                self._open_preview_for_item(item_id)
            return

        if action == "edit_zones":
            self._open_zones_for_item(item_id)
            return

        if action == "report":
            self._queue_view.select_item_id(item_id)
            self._preview_panel.set_item(item, subtab="report")
            self.set_right_tab("preview")
            return

        if action == "open_word":
            out_path = (item.report.output_path if item.report else "") or item.output_path
            if out_path:
                self.open_output_requested.emit(out_path)
            return

        if action == "open_source":
            if item.file_path:
                if self._has_receivers("open_source_requested(QString)"):
                    self.open_source_requested.emit(item.file_path)
                else:
                    self.open_source_requested.emit(item.file_path)
                    if self._has_receivers("open_output_requested(QString)"):
                        self.open_output_requested.emit(item.file_path)
            return

        if action == "reveal":
            out_path = (item.report.output_path if item.report else "") or item.output_path
            has_done_out = item.status_key in ("DONE", "PARTIAL") and bool(out_path)
            target_path = out_path if has_done_out else item.file_path
            if target_path:
                self._emit_reveal_output(target_path)
            return

        if action == "copy_path":
            out_path = (item.report.output_path if item.report else "") or item.output_path
            has_done_out = item.status_key in ("DONE", "PARTIAL") and bool(out_path)
            target_path = out_path if has_done_out else item.file_path
            if target_path:
                cb = QApplication.clipboard()
                if cb is not None:
                    cb.setText(target_path)
                label = "输出文件路径" if has_done_out else "源 PDF 路径"
                self._emit_toast(f"已复制{label}到剪贴板", "ok")
            return

        if action == "force_ocr":
            self._emit_force_ocr(item_id)
            return

        if action == "unlock":
            self._trigger_unlock_flow(item_id)
            return

        if action == "retry":
            if item.is_empty_page_selection:
                self._emit_toast(f"「{item.file_name}」未选择页面，请至少勾选 1 页", "warn")
                return
            spec = self._build_task_spec(item, force_ocr=False)
            self._is_batch_running = True
            self.mark_item_queued(item_id)
            self._config_panel.set_converting(
                True,
                progress_pct=0.0,
                status_text=f"正在重试 · {item.file_name}",
                elapsed_sec=0.0,
                show_progress_bar=True,
            )
            self.start_requested.emit([spec])

    def _on_quickbar_page_range_changed(
        self,
        item_id: str,
        page_range: str,
        selected_pages: list[int],
    ) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        item.explicit_empty_pages = False
        item.page_range = page_range
        item.selected_pages = list(selected_pages)
        self._queue_model.notify_item_changed(item_id)
        self._preview_panel.sync_item_selection(item_id, page_range, selected_pages)
        self._sync_view_state()

    def _on_preview_page_selection_changed(
        self,
        item_id: str,
        page_range: str,
        selected_pages: list[int],
    ) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        item.explicit_empty_pages = bool(not page_range.strip() and len(selected_pages) == 0)
        item.page_range = page_range
        item.selected_pages = list(selected_pages)
        self._queue_model.notify_item_changed(item_id)
        self._quick_bar.sync_page_range_from_preview(item_id, page_range, selected_pages)
        self._sync_view_state()

    def _on_quickbar_unlock_submitted(self, item_id: str, password: str) -> None:
        if password:
            self.submit_password(item_id, password, apply_to_other_locked=False)
        else:
            self._trigger_unlock_flow(item_id)

    def _trigger_unlock_flow(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        if self._has_receivers("unlock_dialog_requested(QString,QString)"):
            self.unlock_dialog_requested.emit(item.item_id, item.file_path)
            return
        # Built-in fallback dialog when running standalone
        other_locked = any(it.item_id != item_id and it.is_locked for it in self._queue_model.items())
        dlg = _PasswordPromptDialog(item.file_name, has_other_locked=other_locked, parent=self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.submit_password(item_id, dlg.password(), apply_to_other_locked=dlg.apply_to_others())

    def _open_preview_for_item(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        self._queue_view.select_item_id(item_id)
        self._preview_panel.set_item(item, subtab="pages")
        self.set_right_tab("preview")

    def _open_zones_for_item(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None or item.is_locked or item.status_key == "INVALID":
            return
        self._queue_view.select_item_id(item_id)
        self._preview_panel.set_item(item, subtab="pages")
        self.set_right_tab("preview")
        self._preview_panel.set_zone_edit_mode(True)

    def _on_open_zones_requested(self) -> None:
        item_id = self._queue_view.selected_item_id()
        item = self._queue_model.item_by_id(item_id) if item_id else None
        if item is None or item.is_locked or item.status_key == "INVALID":
            for cand in self._queue_model.items():
                if not cand.is_locked and cand.status_key != "INVALID":
                    item = cand
                    break
        if item is None:
            self.set_right_tab("preview")
            return
        self._open_zones_for_item(item.item_id)

    def _on_item_zones_changed(self, item_id: str, zones: object) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None:
            return
        item.zones = deepcopy(zones) if zones is not None else None
        self._queue_model.notify_item_changed(item_id)

    def _on_apply_zones_to_all_requested(self, zones: object) -> None:
        items = self._queue_model.items()
        if not items or zones is None:
            return
        template = deepcopy(zones)
        if hasattr(template, "enabled"):
            template.enabled = True
        count = 0
        for it in items:
            it.zones = deepcopy(template)
            self._queue_model.notify_item_changed(it.item_id)
            count += 1
        cur_id = self._queue_view.selected_item_id()
        if cur_id:
            cur_item = self._queue_model.item_by_id(cur_id)
            if cur_item is not None:
                self._preview_panel.refresh_item(cur_item)
        self._emit_toast(f"已应用到 {count} 个文件", "ok")

    def _build_task_spec(self, item: QueueItemState, *, force_ocr: bool = False) -> QueueTaskSpec:
        global_opts = self.get_global_options()
        spec = item.to_task_spec(
            global_opts,
            output_dir=global_opts.output_dir,
            force_ocr=force_ocr,
        )
        if spec.options is not None:
            for attr in (
                "body_only",
                "body_only_keep_toc",
                "ocr_provider",
                "ocr_model",
            ):
                if hasattr(global_opts, attr):
                    setattr(spec.options, attr, getattr(global_opts, attr))
        return spec

    def _on_start_clicked(self) -> None:
        all_items = self._queue_model.items()
        if not all_items:
            self._emit_toast("请先添加要转换的 PDF 文件", "warn")
            return

        specs: list[QueueTaskSpec] = []
        empty_items: list[QueueItemState] = []
        invalid_range_items: list[QueueItemState] = []

        for it in all_items:
            if it.status_key in ("READY", "FAILED", "CANCELLED", "DONE", "PARTIAL") and not it.is_locked:
                if it.is_empty_page_selection:
                    empty_items.append(it)
                    continue
                # Validate selected pages for items with custom ranges
                if it.page_range.strip() and it.page_count > 0:
                    try:
                        pages = parse_page_range(it.page_range, it.page_count)
                        it.selected_pages = pages
                        it.page_range = format_page_range(pages, total_pages=it.page_count, collapse_all=True)
                    except PageRangeError:
                        invalid_range_items.append(it)
                        continue
                specs.append(self._build_task_spec(it, force_ocr=False))

        if not specs:
            if empty_items:
                self._emit_toast(
                    f"「{empty_items[0].file_name}」未选择页面，请至少勾选 1 页",
                    "warn",
                )
            elif invalid_range_items:
                self._emit_toast(
                    f"「{invalid_range_items[0].file_name}」页码范围格式有误，请检查",
                    "err",
                )
            elif any(it.is_locked for it in all_items):
                self._emit_toast("请先输入密码解锁加密 PDF 文件", "warn")
            return

        if empty_items:
            self._emit_toast(
                f"已跳过未选页文件「{empty_items[0].file_name}」（请至少勾选 1 页）",
                "warn",
            )

        self._is_batch_running = True
        self._batch_total_items = len(specs)
        self._batch_elapsed_sec = 0.0
        for spec in specs:
            self.mark_item_queued(spec.item_id)

        self._config_panel.set_converting(
            True,
            progress_pct=0.0,
            status_text=f"正在准备转换 {len(specs)} 个文件...",
            elapsed_sec=0.0,
            show_progress_bar=True,
        )
        self.start_requested.emit(specs)

    def _on_stop_clicked(self) -> None:
        self.cancel_requested.emit("")

    def _emit_force_ocr(self, item_id: str) -> None:
        item = self._queue_model.item_by_id(item_id)
        if item is None or item.is_locked or item.status_key == "INVALID":
            return
        if item.is_empty_page_selection:
            self._emit_toast(f"「{item.file_name}」未选择页面，请至少勾选 1 页", "warn")
            return
        spec = self._build_task_spec(item, force_ocr=True)
        self.retry_ocr_requested.emit(spec)

    def _emit_reveal_output(self, output_path: str) -> None:
        if self._has_receivers("reveal_output_requested(QString)"):
            self.reveal_output_requested.emit(output_path)
        else:
            parent_dir = str(Path(output_path).parent)
            self.open_output_requested.emit(parent_dir)

    def _has_receivers(self, signature: str) -> bool:
        try:
            from PySide6.QtCore import SIGNAL

            if self.receivers(SIGNAL(signature)) > 0:
                return True
        except Exception:
            pass
        try:
            sig_name = signature.split("(", 1)[0].strip()
            meta = self.metaObject()
            for idx in range(meta.methodCount()):
                method = meta.method(idx)
                if bytes(method.name()).decode("utf-8", errors="ignore") == sig_name:
                    return bool(self.isSignalConnected(method))
        except Exception:
            pass
        return False

    def _clear_completed_items(self) -> None:
        removed = self._queue_model.clear_completed()
        self._finalize_bulk_removed(removed)

    def _clear_failed_items(self) -> list[str]:
        removed = self._queue_model.clear_failed()
        return self._finalize_bulk_removed(removed)

    def _finalize_bulk_removed(self, removed: Sequence[QueueItemState]) -> list[str]:
        if not removed:
            return []
        for it in removed:
            self._preview_service.cancel_for_file(it.file_path)
            self._requested_queue_thumbs.discard(it.item_id)
        if self._queue_model.rowCount() == 0:
            self._quick_bar.set_item(None)
            self._preview_panel.set_item(None)
        elif not self._queue_view.selected_item_id():
            first = self._queue_model.item_at(0)
            if first is not None:
                self._queue_view.select_item_id(first.item_id)
        self._sync_view_state()
        removed_ids = [it.item_id for it in removed]
        self.items_removed.emit(removed_ids)
        return removed_ids

    # ------------------------------------------------------------------
    # Queue Lazy Thumbnail Loading
    # ------------------------------------------------------------------

    def _request_queue_thumbnail(self, item: QueueItemState) -> None:
        if not item.file_path or item.is_locked or item.status_key == "INVALID":
            return
        cached = self._preview_service.get_cached_image(
            item.file_path,
            0,
            kind=PreviewKind.QUEUE_THUMB,
            password=item.password,
        )
        if cached is not None:
            self._queue_model.set_thumbnail(item.item_id, cached)
            self._requested_queue_thumbs.add(item.item_id)
            return
        if item.item_id in self._requested_queue_thumbs:
            return
        if not Path(item.file_path).is_file():
            return
        self._requested_queue_thumbs.add(item.item_id)
        self._preview_service.request_page(
            item.file_path,
            0,
            kind=PreviewKind.QUEUE_THUMB,
            password=item.password,
        )

    def _on_queue_thumb_ready(
        self,
        _req_id: str,
        file_path: str,
        page_index: int,
        kind: object,
        qimage: object,
    ) -> None:
        if kind != PreviewKind.QUEUE_THUMB or page_index != 0:
            return
        if not isinstance(qimage, QImage) or qimage.isNull():
            return
        for it in self._queue_model.items():
            if it.file_path == file_path:
                self._queue_model.set_thumbnail(it.item_id, qimage)

    # ------------------------------------------------------------------
    # File / Folder Pickers & Whole-Window Drag-Drop
    # ------------------------------------------------------------------

    def _pick_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "选择要转换的 PDF 文件",
            "",
            "PDF 文档 (*.pdf);;所有文件 (*.*)",
        )
        if files:
            self.add_files(files)

    def _pick_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "选择包含 PDF 的文件夹", "")
        if folder:
            self.add_files([folder])

    def _apply_queue_drag_style(self) -> None:
        want = bool(self._drag_overlay_active)
        if self._queue_container.property("dragHover") != want:
            self._queue_container.setProperty("dragHover", want)
            _repolish(self._queue_container)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        mime = event.mimeData()
        if mime is not None and mime.hasUrls() and has_acceptable_drop_urls(mime.urls()):
            self._drag_overlay_active = True
            self._apply_queue_drag_style()
            event.acceptProposedAction()
            return
        event.ignore()

    def dragLeaveEvent(self, event: QDragLeaveEvent) -> None:
        self._drag_overlay_active = False
        self._apply_queue_drag_style()
        super().dragLeaveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:
        self._drag_overlay_active = False
        self._apply_queue_drag_style()
        mime = event.mimeData()
        if mime is None or not mime.hasUrls():
            event.ignore()
            return
        raw_paths = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and u.toLocalFile()]
        added = self.add_files(raw_paths)
        if added:
            event.acceptProposedAction()
        else:
            event.ignore()
