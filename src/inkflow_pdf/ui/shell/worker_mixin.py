"""Subprocess WorkerManager preflight/conversion orchestration, history recording, and cleanup."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from pathlib import Path

import sys

import threading

import time

from typing import Any, Optional, Sequence

from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QColor,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPaintEvent,
    QPixmap,
    QResizeEvent,
    QShortcut,
    QShowEvent,
)

from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.core.fs_utils import (
    drain_ipc_inbox,
    get_exe_dir,
    get_ipc_inbox_dir,
    resolve_output_path,
)

from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertOptions,
    ConvertProgress,
    ConvertReport,
    ErrorCode,
    FilePreflight,
    OCRMode,
    QueueItemStatus,
    error_message_zh,
)

from inkflow_pdf.ui.contracts import QueueTaskSpec, ThemeMode, ThemeTokens

from inkflow_pdf.ui.widgets.drop_zone import collect_pdf_paths

from inkflow_pdf.ui.win32_style import (
    DwmFrameState,
    apply_native_titlebar_theme,
    apply_win32_window_theme,
    interpolate_native_titlebar_theme,
)

from .os_actions import (
    open_file_in_os,
    reveal_in_explorer,
)
from .dialogs_overlay import (
    PasswordUnlockDialog,
)

class MainWindowWorkerMixin:
    """Subprocess WorkerManager preflight/conversion orchestration, history recording, and cleanup."""


    # ------------------------------------------------------------------
    # Preflight & Memory-Only Password Unlock Flow
    # ------------------------------------------------------------------

    def add_files(self, paths: Sequence[str]) -> list[str]:
        """Programmatically enqueue PDF files or folders into the workbench."""
        if not paths:
            return []
        expanded: list[str] = []
        for raw in paths:
            if not raw:
                continue
            p = Path(raw)
            try:
                if p.is_dir():
                    expanded.extend(collect_pdf_paths([p]))
                    continue
            except OSError:
                pass
            expanded.append(str(raw))
        if not expanded:
            return []
        self.set_current_page("workbench")
        if hasattr(self.workbench_page, "add_files"):
            return list(self.workbench_page.add_files(expanded))
        return []

    def prompt_unlock_password(
        self,
        item_id: str,
        file_path: str,
        *,
        error_hint: str = "",
    ) -> Optional[tuple[str, bool]]:
        """Open modal password dialog for an encrypted PDF (never persists to disk)."""
        dlg = PasswordUnlockDialog(
            Path(file_path).name or file_path,
            error_hint=error_hint,
            theme=self._tokens,
            parent=self,
        )
        apply_native_titlebar_theme(dlg, self._tokens)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        pw = dlg.password()
        apply_batch = dlg.apply_to_batch()
        if not pw:
            return None

        self._item_passwords[item_id] = pw
        if apply_batch and pw not in self._batch_passwords:
            self._batch_passwords.append(pw)

        if hasattr(self.workbench_page, "submit_password"):
            self.workbench_page.submit_password(
                item_id, pw, apply_to_other_locked=apply_batch
            )
        else:
            self._submit_preflight(item_id, file_path, pw)
            if apply_batch:
                for other_id, other_path in list(self._locked_items.items()):
                    if other_id != item_id:
                        self._submit_preflight(other_id, other_path, pw)
        return pw, apply_batch

    def _on_unlock_requested(self, item_id: str, file_path: str) -> None:
        self.prompt_unlock_password(item_id, file_path)

    def _on_preflight_requested(self, item_id: str, file_path: str, password: str) -> None:
        if not item_id or not file_path:
            return
        if password:
            self._item_passwords[item_id] = password
            self._submit_preflight(item_id, file_path, password)
            return

        # If this item is already known to be locked and user triggered unlock without inline pw,
        # pop up the friendly password dialog (with batch unlock option).
        if item_id in self._locked_items:
            self.prompt_unlock_password(item_id, file_path)
            return

        effective_pw = self._item_passwords.get(item_id, "")
        self._submit_preflight(item_id, file_path, effective_pw)

    def _submit_preflight(self, item_id: str, file_path: str, password: str) -> None:
        if self._cleaned_up:
            return

        def _worker() -> None:
            used_pw = password
            try:
                pf = self.worker_manager.preflight(file_path, password=used_pw, full_scan=False)
                # Auto-try session batch passwords if needed
                if pf.needs_password and not used_pw and self._batch_passwords:
                    for cand_pw in list(self._batch_passwords):
                        retry_pf = self.worker_manager.preflight(
                            file_path, password=cand_pw, full_scan=False
                        )
                        if not retry_pf.needs_password and retry_pf.password_accepted:
                            pf = retry_pf
                            used_pw = cand_pw
                            break
            except Exception as exc:
                pf = FilePreflight(
                    file_path=file_path,
                    error_code=ErrorCode.ERR_WORKER_CRASH,
                    error_message=f"预检失败：{exc}",
                )
            if not self._cleaned_up:
                self._bridge.preflight_done.emit(item_id, file_path, pf, used_pw)

        try:
            self._preflight_pool.submit(_worker)
        except RuntimeError:
            pass

    def _on_preflight_done(
        self,
        item_id: str,
        file_path: str,
        preflight: FilePreflight,
        used_pw: str,
    ) -> None:
        if self._cleaned_up:
            return
        self._preflight_cache[item_id] = preflight

        if preflight.needs_password or preflight.error_code in (
            ErrorCode.ERR_PASSWORD_REQUIRED,
            ErrorCode.ERR_WRONG_PASSWORD,
        ):
            self._locked_items[item_id] = file_path
            if preflight.error_code == ErrorCode.ERR_WRONG_PASSWORD and used_pw:
                self._item_passwords.pop(item_id, None)
                if used_pw in self._batch_passwords and not any(
                    v == used_pw for v in self._item_passwords.values()
                ):
                    self._batch_passwords.remove(used_pw)
                if hasattr(self.workbench_page, "set_item_password"):
                    try:
                        self.workbench_page.set_item_password(item_id, "")
                    except Exception:
                        pass
                self.toast.show_message(
                    f"「{Path(file_path).name}」密码不正确，请重新输入", tone="err"
                )
        else:
            self._locked_items.pop(item_id, None)
            if used_pw:
                self._item_passwords[item_id] = used_pw
                if hasattr(self.workbench_page, "set_item_password"):
                    try:
                        self.workbench_page.set_item_password(item_id, used_pw)
                    except Exception:
                        pass

        if hasattr(self.workbench_page, "update_item_preflight"):
            self.workbench_page.update_item_preflight(item_id, preflight)

    # ------------------------------------------------------------------
    # Conversion Batch & Single-File Force OCR Orchestration
    # ------------------------------------------------------------------

    def _on_start_requested(self, tasks: list[QueueTaskSpec]) -> None:
        if not tasks:
            self.toast.show_message("请先添加至少一个就绪的 PDF 文件", tone="warn")
            return

        # Persist current global options (never page_range or passwords)
        global_opts: ConvertOptions
        try:
            global_opts = self.workbench_page.get_global_options()
            if not isinstance(global_opts, ConvertOptions):
                global_opts = self.config_manager.config.to_convert_options()
        except Exception:
            global_opts = self.config_manager.config.to_convert_options()

        try:
            cfg = self.config_manager.config
            cfg.update_from_options(global_opts)
            self.config_manager.save(cfg)
        except OSError:
            pass

        self._launch_tasks(tasks, global_opts)

    def _on_retry_ocr_requested(self, spec: QueueTaskSpec) -> None:
        if not isinstance(spec, QueueTaskSpec) or not spec.file_path:
            return
        try:
            base_opts = self.workbench_page.get_global_options()
            if not isinstance(base_opts, ConvertOptions):
                base_opts = self.config_manager.config.to_convert_options()
        except Exception:
            base_opts = self.config_manager.config.to_convert_options()

        # Force OCR re-run must NEVER overwrite an existing .docx
        ocr_opts = (spec.options.copy() if isinstance(spec.options, ConvertOptions) else base_opts.copy())
        ocr_opts.ocr_mode = OCRMode.FORCE
        ocr_opts.conflict_policy = ConflictPolicy.AUTO_RENAME
        if spec.output_dir:
            ocr_opts.output_dir = spec.output_dir
        ocr_opts.page_range = spec.page_range
        ocr_opts.selected_pages = list(spec.selected_pages) if spec.selected_pages else None

        forced_spec = QueueTaskSpec(
            item_id=spec.item_id,
            file_path=spec.file_path,
            output_dir=spec.output_dir or ocr_opts.output_dir,
            output_path="",
            options=ocr_opts,
            page_range=spec.page_range,
            selected_pages=list(spec.selected_pages),
            password=spec.password or self._item_passwords.get(spec.item_id, ""),
            force_ocr=True,
        )
        self.toast.show_message(
            f"正在强制 OCR 重转「{Path(spec.file_path).name}」",
            tone="info",
        )
        if hasattr(self.workbench_page, "mark_item_queued"):
            try:
                self.workbench_page.mark_item_queued(spec.item_id)
            except Exception:
                pass
        if hasattr(self.workbench_page, "set_batch_running"):
            try:
                self.workbench_page.set_batch_running(True)
            except Exception:
                pass
        self._launch_tasks([forced_spec], ocr_opts)

    def _launch_tasks(
        self,
        tasks: Sequence[QueueTaskSpec],
        global_opts: ConvertOptions,
    ) -> None:
        prepared: list[tuple[QueueTaskSpec, ConvertOptions, str]] = []
        for task in tasks:
            opts = (
                task.options.copy()
                if isinstance(task.options, ConvertOptions)
                else global_opts.copy()
            )
            opts.page_range = task.page_range or opts.page_range
            if task.selected_pages:
                opts.selected_pages = list(task.selected_pages)
            if task.output_dir:
                opts.output_dir = task.output_dir
            if task.force_ocr:
                opts.ocr_mode = OCRMode.FORCE
                opts.conflict_policy = ConflictPolicy.AUTO_RENAME
            pw = task.password or self._item_passwords.get(task.item_id, "")
            prepared.append((task, opts, pw))

        self._batch_cancel_flag.clear()
        self._cancelled_items.clear()
        self._is_converting = True

        concurrency = max(1, min(2, int(self.worker_manager.max_workers)))

        def _run_batch() -> None:
            ok_count = 0
            fail_count = 0
            cancel_count = 0
            first_out = ""
            stats_lock = threading.Lock()

            def _execute_one(entry: tuple[QueueTaskSpec, ConvertOptions, str]) -> None:
                nonlocal ok_count, fail_count, cancel_count, first_out
                task, opts, pw = entry
                item_id = task.item_id

                if self._cleaned_up or self._batch_cancel_flag.is_set() or item_id in self._cancelled_items:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path="",
                        status=QueueItemStatus.CANCELLED,
                        error_code=ErrorCode.ERR_CANCELLED,
                        error_message=error_message_zh(ErrorCode.ERR_CANCELLED),
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                    )
                    with stats_lock:
                        cancel_count += 1
                    if not self._cleaned_up:
                        self._bridge.task_done.emit(item_id, rep, opts.page_range)
                    return

                t0 = time.perf_counter()
                try:
                    out_path, skipped = resolve_output_path(
                        task.file_path,
                        output_dir=opts.output_dir,
                        conflict_policy=opts.conflict_policy,
                    )
                except OSError as exc:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path="",
                        status=QueueItemStatus.FAILED,
                        error_code=ErrorCode.ERR_CONVERSION_FAILED,
                        error_message=f"无法创建输出路径：{exc}",
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                        elapsed_sec=round(time.perf_counter() - t0, 3),
                    )
                    with stats_lock:
                        fail_count += 1
                    if not self._cleaned_up:
                        self._bridge.task_done.emit(item_id, rep, opts.page_range)
                    return

                if skipped:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path=str(out_path),
                        status=QueueItemStatus.DONE,
                        error_code=ErrorCode.OK,
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                        warnings=["目标文件已存在，按「跳过已有」策略保留原文件"],
                        elapsed_sec=round(time.perf_counter() - t0, 3),
                    )
                    with stats_lock:
                        ok_count += 1
                        if not first_out:
                            first_out = str(out_path)
                    if not self._cleaned_up:
                        self._bridge.task_done.emit(item_id, rep, opts.page_range)
                    return

                pf = self._preflight_cache.get(item_id)
                analyses = (
                    list(pf.page_analyses)
                    if (pf is not None and pf.page_analyses)
                    else None
                )

                def _on_prog(prog: ConvertProgress) -> None:
                    if not self._cleaned_up:
                        self._bridge.progress_ready.emit(item_id, prog)

                try:
                    rep = self.worker_manager.convert(
                        task_id=item_id,
                        pdf_path=task.file_path,
                        output_path=out_path,
                        options=opts,
                        password=pw,
                        page_analyses=analyses,
                        on_progress=_on_prog,
                    )
                except Exception as exc:
                    rep = ConvertReport(
                        task_id=item_id,
                        source_path=task.file_path,
                        output_path="",
                        status=QueueItemStatus.FAILED,
                        error_code=ErrorCode.ERR_WORKER_CRASH,
                        error_message=str(exc) or error_message_zh(ErrorCode.ERR_WORKER_CRASH),
                        mode=opts.mode,
                        preset=opts.preset,
                        ocr_mode=opts.ocr_mode,
                        elapsed_sec=round(time.perf_counter() - t0, 3),
                    )

                with stats_lock:
                    if rep.status == QueueItemStatus.CANCELLED:
                        cancel_count += 1
                    elif rep.is_success:
                        ok_count += 1
                        if not first_out and rep.output_path:
                            first_out = rep.output_path
                    else:
                        fail_count += 1

                if not self._cleaned_up:
                    self._bridge.task_done.emit(item_id, rep, opts.page_range)

            if concurrency <= 1 or len(prepared) <= 1:
                for entry in prepared:
                    _execute_one(entry)
            else:
                with ThreadPoolExecutor(
                    max_workers=concurrency, thread_name_prefix="inkflow-batch"
                ) as pool:
                    list(pool.map(_execute_one, prepared))

            if not self._cleaned_up:
                self._bridge.batch_done.emit(ok_count, fail_count, cancel_count, first_out)

        thread = threading.Thread(target=_run_batch, name="inkflow-batch-runner", daemon=True)
        with self._batch_lock:
            self._active_batch_threads = [t for t in self._active_batch_threads if t.is_alive()]
            self._active_batch_threads.append(thread)
        thread.start()

    def _on_cancel_requested(self, item_id: str) -> None:
        if not item_id:
            self._batch_cancel_flag.set()
            self.worker_manager.cancel_all()
            self.toast.show_message("正在停止...", tone="warn")
        else:
            self._cancelled_items.add(item_id)
            self.worker_manager.cancel(item_id)
            self.toast.show_message("已取消", tone="warn")

    def _on_progress_ready(self, item_id: str, progress: ConvertProgress) -> None:
        if self._cleaned_up:
            return
        if hasattr(self.workbench_page, "update_item_progress"):
            self.workbench_page.update_item_progress(item_id, progress)

    def _on_task_done(self, item_id: str, report: ConvertReport, page_range: str) -> None:
        if self._cleaned_up:
            return
        if hasattr(self.workbench_page, "update_item_done"):
            self.workbench_page.update_item_done(item_id, report)

        if report.status in (
            QueueItemStatus.DONE,
            QueueItemStatus.PARTIAL,
            QueueItemStatus.FAILED,
        ):
            try:
                self.history_store.add_report(report, page_range=page_range)
                if self.current_page_key() == "history":
                    self.history_page.refresh()
            except Exception:
                pass

    def _on_batch_done(
        self,
        ok_count: int,
        fail_count: int,
        cancel_count: int,
        first_out: str,
    ) -> None:
        self._is_converting = False
        if self._cleaned_up:
            return

        if cancel_count > 0 and ok_count == 0 and fail_count == 0:
            self.toast.show_message("已停止", tone="warn")
        elif fail_count == 0 and cancel_count == 0:
            self.toast.show_message(f"已完成 {ok_count} 个文件", tone="ok")
        else:
            parts = []
            if ok_count:
                parts.append(f"{ok_count} 成功")
            if fail_count:
                parts.append(f"{fail_count} 失败")
            if cancel_count:
                parts.append(f"{cancel_count} 已取消")
            tone = "warn" if ok_count > 0 else "err"
            self.toast.show_message("转换结束：" + "，".join(parts), tone=tone)

        if ok_count > 0 and first_out:
            action = self.config_manager.config.after_convert_action
            total_tasks = ok_count + fail_count + cancel_count
            if action == "open_word_single":
                if total_tasks == 1 and ok_count == 1:
                    getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'open_file_in_os', open_file_in_os)(first_out)
                else:
                    getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'reveal_in_explorer', reveal_in_explorer)(first_out)
            elif action == "open_dir":
                getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'reveal_in_explorer', reveal_in_explorer)(first_out)

    # ------------------------------------------------------------------
    # File Opening, Re-Import & Lifecycle Safety
    # ------------------------------------------------------------------

    def _on_open_source_requested(self, path: str) -> None:
        if not path:
            return
        if not getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'open_file_in_os', open_file_in_os)(path):
            self.toast.show_message(f"源 PDF 文件不存在或已被移动：{path}", tone="warn")

    def _on_open_output_requested(self, path: str) -> None:
        if not path:
            return
        target = Path(path)
        if target.is_dir():
            ok = getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'open_file_in_os', open_file_in_os)(target)
        else:
            ok = getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'open_file_in_os', open_file_in_os)(target)
        if not ok:
            self.toast.show_message(f"文件不存在或已被移动：{path}", tone="warn")

    def _on_locate_file_requested(self, path: str) -> None:
        if not path:
            return
        if not getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'reveal_in_explorer', reveal_in_explorer)(path):
            self.toast.show_message(f"路径不存在：{path}", tone="warn")

    def _on_open_data_dir(self, path: str) -> None:
        if not getattr(sys.modules.get('inkflow_pdf.ui.main_window'), 'open_file_in_os', open_file_in_os)(path):
            self.toast.show_message(f"无法打开目录：{path}", tone="warn")

    def _on_reimport_from_history(self, source_path: str) -> None:
        if not source_path or not Path(source_path).is_file():
            self.toast.show_message("原 PDF 文件已不存在或被移动", tone="warn")
            return
        self.set_current_page("workbench")
        added = self.add_files([source_path])
        if added:
            self.toast.show_message(f"已重新导入「{Path(source_path).name}」", tone="ok")
        else:
            self.toast.show_message(f"「{Path(source_path).name}」已在当前队列中", tone="info")

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if not self.defers_native_titlebar_sync():
            apply_native_titlebar_theme(self, self._tokens)
            self._current_dwm_state = DwmFrameState.from_tokens(self._tokens)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        if hasattr(self, "toast"):
            self.toast.reposition()
        if hasattr(self, "_transition_overlay") and self._transition_overlay.isVisible():
            central = self.centralWidget()
            if central is not None:
                self._transition_overlay.setGeometry(central.rect())

    def cleanup(self) -> None:
        """Idempotently stop workers, preview thread, IPC watcher, and clear credentials."""
        if self._cleaned_up:
            return
        self._cleaned_up = True
        self._batch_cancel_flag.set()

        if hasattr(self, "_deferred_page_timer"):
            try:
                self._deferred_page_timer.stop()
            except Exception:
                pass
        self._deferred_qss_pages.clear()
        self._deferred_theme_pages.clear()
        self._is_preparing_theme_transition = False
        if hasattr(self, "_transition_overlay"):
            try:
                self._transition_overlay.stop_immediately()
            except Exception:
                pass
        self._pending_theme_snapshot = None
        if self._updates_suspended_for_theme:
            self._updates_suspended_for_theme = False
            central = self.centralWidget()
            if central is not None:
                try:
                    central.setUpdatesEnabled(True)
                except Exception:
                    pass
        unregister_fn = getattr(getattr(self, "theme_manager", None), "unregister_window", None)
        if callable(unregister_fn):
            try:
                unregister_fn(self)
            except Exception:
                pass

        # Stop IPC inbox timer & filesystem watcher
        if hasattr(self, "_ipc_poll_timer"):
            try:
                self._ipc_poll_timer.stop()
            except Exception:
                pass
        if hasattr(self, "_ipc_watcher"):
            try:
                watched = list(self._ipc_watcher.directories())
                if watched:
                    self._ipc_watcher.removePaths(watched)
            except Exception:
                pass

        # Scrub memory-only credentials & caches
        self._item_passwords.clear()
        self._batch_passwords.clear()
        self._locked_items.clear()
        self._preflight_cache.clear()

        if self._persist_geometry and not self.isMinimized():
            try:
                cfg = self.config_manager.config
                cfg.window_geometry = {
                    "width": int(self.width()),
                    "height": int(self.height()),
                }
                self.config_manager.save(cfg)
            except OSError:
                pass

        try:
            self._preflight_pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass

        try:
            self.worker_manager.shutdown(timeout=2.0)
        except Exception:
            pass

        # Synchronously join any in-flight old_wm shutdown threads from concurrency swaps
        for swap_thread in list(self._wm_swap_threads):
            if swap_thread.is_alive():
                try:
                    swap_thread.join(timeout=2.5)
                except Exception:
                    pass
        self._wm_swap_threads.clear()

        with self._batch_lock:
            batch_threads = list(self._active_batch_threads)
            self._active_batch_threads.clear()
        for bt in batch_threads:
            if bt.is_alive():
                try:
                    bt.join(timeout=1.0)
                except Exception:
                    pass

        try:
            self.preview_service.shutdown(timeout=2.0)
        except Exception:
            pass

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        self.cleanup()
        super().closeEvent(event)
