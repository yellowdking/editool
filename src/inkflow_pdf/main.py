"""Single unified entry point for EdiTool (本地离线 PDF 转 Word 工作台).

Cold-start iron rule:
    ``sys.argv`` is dispatched BEFORE importing any ``PySide6`` module:
    - ``--worker`` -> ``inkflow_pdf.worker_entry.run_worker()`` (zero Qt overhead)
    - ``convert`` / ``--cli`` -> ``inkflow_pdf.cli.main()`` (zero Qt overhead)
    - ``--version`` -> prints version and exits 0 (zero Qt overhead)
    - ``--smoke-test`` -> fast headless GUI build + layout clipping check (<=3s)
    - ``--capture-dir <dir>`` -> renders 12 dual-theme 1200x760 PNG screenshots
    - default -> desktop GUI with High-DPI scaling, Win32 single-instance mutex,
      and global uncaught exception logging to ``%LOCALAPPDATA%\\EdiTool\\crash.log``.
"""

from __future__ import annotations

import argparse
import ctypes
from datetime import datetime
import gc
import os
from pathlib import Path
import sys
import tempfile
import threading
import traceback
from typing import Any, Optional, Sequence

from inkflow_pdf import __version__

APP_NAME = "EdiTool"
APP_SUBTITLE = "本地离线 PDF 转 Word 工作台"
APP_USER_MODEL_ID = "EdiTool.Desktop.1.1"
_ATTACH_PARENT_PROCESS = 0xFFFFFFFF


def _ensure_std_streams(*, attach_console: bool = False) -> None:
    """Ensure ``sys.stdout``/``sys.stderr`` are writable streams.

    When ``attach_console=True`` and ``sys.stdout is None`` on Windows (i.e. a
    ``console=False`` single-file EXE invoked directly from CMD/PowerShell without
    pipe redirection), attaches to the parent terminal and binds ``CONOUT$`` while
    leaving piped streams completely untouched.
    """
    if attach_console and sys.platform == "win32" and sys.stdout is None:
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.AttachConsole.argtypes = [ctypes.c_uint32]
            kernel32.AttachConsole.restype = ctypes.c_bool
            ctypes.set_last_error(0)
            attached = bool(kernel32.AttachConsole(_ATTACH_PARENT_PROCESS))
            # ERROR_ACCESS_DENIED (5) means process is already attached to a console
            if attached or ctypes.get_last_error() == 5:
                try:
                    sys.stdout = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
                except OSError:
                    pass
                if sys.stderr is None:
                    try:
                        sys.stderr = open("CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1)
                    except OSError:
                        pass
        except Exception:
            pass

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def _build_gui_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="EdiTool",
        description=(
            f"{APP_NAME} v{__version__} — {APP_SUBTITLE}\n"
            f"命令行批量转换用法: EdiTool convert <paths...> [-o <dir>] [--mode flowing|exact]"
        ),
        add_help=True,
    )
    parser.add_argument(
        "--smoke-test",
        action="store_true",
        help="快速无头构建工作台/历史/设置全部页面并执行布局零裁切自检后退出",
    )
    parser.add_argument(
        "--capture-dir",
        default="",
        help="输出浅/深双主题 × 6 场景共 12 张 1200x760 截图到指定目录后退出",
    )
    parser.add_argument(
        "files",
        nargs="*",
        help="启动时自动加入转换队列的 PDF 文件或文件夹路径",
    )
    return parser


def _dispatch_headless_subcommand(argv: list[str]) -> Optional[int]:
    """Dispatch ``--worker``, ``convert``, ``--cli``, ``--version``, ``--help``, and ``--check-engine`` with zero Qt imports."""
    if not argv:
        return None

    first = argv[0]

    # 1. Isolated headless worker subprocess (zero PySide6 import!)
    if "--worker" in argv:
        from inkflow_pdf import worker_entry

        entry = getattr(worker_entry, "main", None) or worker_entry.run_worker
        code = entry()
        return int(code) if isinstance(code, int) else 0

    # 2. CLI mode: ``EdiTool.exe convert ...`` or ``--cli ...``
    if first == "convert":
        _ensure_std_streams(attach_console=True)
        from inkflow_pdf import cli

        return int(cli.main(argv))

    if first == "--cli":
        _ensure_std_streams(attach_console=True)
        from inkflow_pdf import cli

        return int(cli.main(argv[1:]))

    # 3. Lightweight version & help flags (zero Qt imports)
    if first in ("--version", "-V"):
        _ensure_std_streams(attach_console=True)
        sys.stdout.write(f"{APP_NAME} {__version__}\n")
        sys.stdout.flush()
        return 0

    if first in ("--help", "-h"):
        _ensure_std_streams(attach_console=True)
        parser = _build_gui_arg_parser()
        parser.print_help(file=sys.stdout)
        sys.stdout.flush()
        return 0

    # 4. Headless engine import self-check (verifies both Flowing & Exact modes + OOXML sanitizer)
    if first == "--check-engine":
        _ensure_std_streams(attach_console=True)
        try:
            from inkflow_pdf.engine import (
                cjk_fonts,
                exact_converter,
                flowing_converter,
                ooxml_sanitizer,
                pipeline,
            )

            assert callable(getattr(pipeline, "run_preflight", None))
            assert callable(getattr(pipeline, "run_conversion", None))
            assert callable(getattr(flowing_converter, "convert_flowing", None))
            assert callable(getattr(exact_converter, "convert_exact", None))
            assert callable(getattr(cjk_fonts, "apply_cjk_typography", None))
            assert callable(getattr(ooxml_sanitizer, "sanitize_and_finalize", None))
            sys.stdout.write("ENGINE_OK (flowing + exact + cjk_fonts + ooxml_sanitizer)\n")
            sys.stdout.flush()
            return 0
        except Exception:
            traceback.print_exc(file=sys.stderr)
            sys.stderr.flush()
            return 1

    return None


def _parse_gui_args(argv: list[str]) -> argparse.Namespace:
    """Parse GUI CLI arguments while safely accepting existing ``-dash.pdf``/folder paths."""
    parser = _build_gui_arg_parser()

    flag_tokens: list[str] = []
    positional_paths: list[str] = []
    idx = 0
    after_double_dash = False

    while idx < len(argv):
        tok = argv[idx]
        if after_double_dash:
            positional_paths.append(tok)
            idx += 1
            continue
        if tok == "--":
            after_double_dash = True
            idx += 1
            continue
        if tok == "--smoke-test" or tok in ("-h", "--help"):
            flag_tokens.append(tok)
            idx += 1
            continue
        if tok == "--capture-dir":
            flag_tokens.append(tok)
            if idx + 1 < len(argv):
                flag_tokens.append(argv[idx + 1])
                idx += 2
            else:
                idx += 1
            continue
        if tok.startswith("--capture-dir="):
            flag_tokens.append(tok)
            idx += 1
            continue
        if tok.startswith("-"):
            try:
                if Path(tok).exists():
                    positional_paths.append(tok)
                    idx += 1
                    continue
            except OSError:
                pass
            flag_tokens.append(tok)
            idx += 1
            continue

        positional_paths.append(tok)
        idx += 1

    if any(t in ("-h", "--help") for t in flag_tokens) or any(
        t.startswith("-") and t not in ("--smoke-test", "--capture-dir") and not t.startswith("--capture-dir=")
        for t in flag_tokens
    ):
        _ensure_std_streams(attach_console=True)

    rebuilt = list(flag_tokens)
    if positional_paths:
        rebuilt.append("--")
        rebuilt.extend(positional_paths)
    return parser.parse_args(rebuilt)


def _write_crash_log(exc_type: Any, exc_value: Any, exc_tb: Any) -> Path:
    from inkflow_pdf.core.fs_utils import RollingFileWriter, get_log_path

    log_path = get_log_path("crash.log")
    writer = RollingFileWriter(log_path)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    tb_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
    writer.write(f"\n=== [{stamp}] Uncaught Exception ({APP_NAME} v{__version__}) ===\n{tb_text}\n")
    return log_path


def _install_crash_handler() -> None:
    """Persist uncaught exceptions to ``%LOCALAPPDATA%\\EdiTool\\crash.log``."""

    def _handle_exception(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc_value, exc_tb)
            return
        log_path = _write_crash_log(exc_type, exc_value, exc_tb)
        try:
            if sys.stderr is not None:
                traceback.print_exception(exc_type, exc_value, exc_tb, file=sys.stderr)
        except Exception:
            pass

        # Show friendly dialog only on interactive platforms (never hang headless/offscreen)
        try:
            from PySide6.QtGui import QGuiApplication
            from PySide6.QtWidgets import QApplication, QMessageBox

            if (
                QApplication.instance() is not None
                and QGuiApplication.platformName().lower() != "offscreen"
            ):
                QMessageBox.critical(
                    None,
                    f"{APP_NAME} — 程序遇到异常",
                    f"抱歉，程序遇到了未预期的错误。\n\n"
                    f"错误摘要：{exc_value}\n"
                    f"详细日志已保存至：\n{log_path}",
                )
        except Exception:
            pass

    def _handle_thread_exception(args: threading.ExceptHookArgs) -> None:
        _write_crash_log(args.exc_type, args.exc_value, args.exc_traceback)

    sys.excepthook = _handle_exception
    threading.excepthook = _handle_thread_exception


def _register_offscreen_windows_fonts() -> None:
    """Register core Windows UI/CJK/Mono fonts when running under Qt ``offscreen``."""
    if sys.platform != "win32":
        return
    try:
        from PySide6.QtGui import QFontDatabase, QGuiApplication

        if QGuiApplication.platformName().lower() != "offscreen":
            return
        fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        for fname in (
            "msyh.ttc",
            "msyhbd.ttc",
            "segoeui.ttf",
            "seguisb.ttf",
            "segoeuib.ttf",
            "consola.ttf",
            "consolab.ttf",
        ):
            fpath = fonts_dir / fname
            if fpath.is_file():
                QFontDatabase.addApplicationFont(str(fpath))
    except Exception:
        pass


def _set_windows_app_user_model_id() -> None:
    """Bind explicit Windows taskbar AppUserModelID for crisp single-file EXE grouping."""
    if sys.platform != "win32":
        return
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [ctypes.c_wchar_p]
        shell32.SetCurrentProcessExplicitAppUserModelID.restype = ctypes.c_long
        shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _resolve_window_icon() -> Any:
    """Load multi-size ``packaging/assets/app.ico`` if present, else fallback vector icon."""
    from PySide6.QtGui import QIcon

    from inkflow_pdf.core.fs_utils import get_exe_dir
    from inkflow_pdf.ui.icons import get_brand_icon

    candidates: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        mp = Path(meipass)
        candidates.append(mp / "packaging" / "assets" / "app.ico")
        candidates.append(mp / "app.ico")
    exe_dir = get_exe_dir()
    candidates.append(exe_dir / "packaging" / "assets" / "app.ico")
    candidates.append(Path(__file__).resolve().parents[2] / "packaging" / "assets" / "app.ico")

    for ico_path in candidates:
        try:
            if ico_path.is_file():
                icon = QIcon(str(ico_path))
                if not icon.isNull():
                    return icon
        except OSError:
            continue
    return get_brand_icon(32)


def _create_qapplication(argv: Sequence[str]) -> Any:
    _set_windows_app_user_model_id()

    if (
        sys.platform == "win32"
        and os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
        and "QT_QPA_FONTDIR" not in os.environ
    ):
        fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        if fonts_dir.is_dir():
            os.environ["QT_QPA_FONTDIR"] = str(fonts_dir)

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        _register_offscreen_windows_fonts()
        return existing

    # Windows High-DPI fractional scaling support (must be called before QApplication())
    try:
        QGuiApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
        )
    except Exception:
        pass

    app = QApplication(list(argv) or ["EdiTool"])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(__version__)
    try:
        app.setWindowIcon(_resolve_window_icon())
    except Exception:
        pass
    _register_offscreen_windows_fonts()
    return app


def _run_smoke_test(app: Any) -> int:
    """Fast headless/offscreen GUI smoke test verifying all 3 pages and zero clipping."""
    from PySide6.QtCore import QCoreApplication, QEventLoop

    from inkflow_pdf.core.config import ConfigManager
    from inkflow_pdf.core.history import HistoryStore
    from inkflow_pdf.ui.capture_harness import audit_layout_clipping
    from inkflow_pdf.ui.contracts import ThemeMode
    from inkflow_pdf.ui.main_window import (
        DEFAULT_WINDOW_HEIGHT,
        DEFAULT_WINDOW_WIDTH,
        MainWindow,
    )
    from inkflow_pdf.ui.theme import ThemeManager

    with tempfile.TemporaryDirectory(
        prefix="inkflow_smoke_", ignore_cleanup_errors=True
    ) as tmp_str:
        tmp_dir = Path(tmp_str)
        cfg_mgr = ConfigManager(tmp_dir / "config.json")
        hist_store = HistoryStore(tmp_dir / "history.db")
        theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=app)
        theme_mgr.apply_to_app(app)

        window = MainWindow(
            config_manager=cfg_mgr,
            history_store=hist_store,
            theme_manager=theme_mgr,
            probe_ocr_on_init=False,
            persist_geometry=False,
        )
        window.resize(DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)
        window.show()

        issues: list[str] = []
        try:
            for page_key in ("workbench", "history", "settings"):
                window.set_current_page(page_key)
                QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
                issues.extend(audit_layout_clipping(window, scene_label=f"smoke_{page_key}"))

            # Verify dark theme switch cleanly repaints without exception
            theme_mgr.set_theme(ThemeMode.DARK)
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
            issues.extend(audit_layout_clipping(window, scene_label="smoke_dark_settings"))

            window.set_current_page("workbench")
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        finally:
            window.close()
            window.cleanup()
            QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
            del window, hist_store, cfg_mgr
            gc.collect()

    if issues:
        _ensure_std_streams()
        sys.stderr.write("Smoke-test layout clipping detected:\n" + "\n".join(issues) + "\n")
        sys.stderr.flush()
        return 1
    return 0


def _run_capture_mode(app: Any, capture_dir: str) -> int:
    from inkflow_pdf.ui.capture_harness import run_capture

    summary = run_capture(capture_dir, app=app)
    if summary.clipping_issues:
        _ensure_std_streams()
        sys.stderr.write(
            "Capture layout clipping issues:\n" + "\n".join(summary.clipping_issues) + "\n"
        )
        sys.stderr.flush()
        return 1
    return 0 if summary.ok else 1


def _run_interactive_gui(app: Any, initial_files: list[str]) -> int:
    from PySide6.QtGui import QGuiApplication

    from inkflow_pdf.core.config import ConfigManager
    from inkflow_pdf.core.fs_utils import SingleInstanceLock, enqueue_ipc_paths
    from inkflow_pdf.core.history import HistoryStore
    from inkflow_pdf.ui.main_window import MainWindow
    from inkflow_pdf.ui.theme import ThemeManager

    initial_paths: list[str] = []
    for raw_p in initial_files:
        if not raw_p:
            continue
        try:
            if Path(raw_p).exists():
                initial_paths.append(raw_p)
        except OSError:
            continue

    lock = SingleInstanceLock()
    if not lock.acquire():
        is_offscreen = (
            os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
            or QGuiApplication.platformName().lower() == "offscreen"
        )
        if is_offscreen and not initial_paths:
            _ensure_std_streams()
            sys.stderr.write(f"{APP_NAME} is already running.\n")
            sys.stderr.flush()
            return 2
        try:
            enqueue_ipc_paths(initial_paths, focus_only=not initial_paths)
        except OSError:
            pass
        return 0

    _install_crash_handler()
    window: Optional[MainWindow] = None
    try:
        cfg_mgr = ConfigManager()
        hist_store = HistoryStore()
        theme_mgr = ThemeManager(mode=cfg_mgr.config.theme, app=app)
        theme_mgr.apply_to_app(app)

        window = MainWindow(
            config_manager=cfg_mgr,
            history_store=hist_store,
            theme_manager=theme_mgr,
            probe_ocr_on_init=True,
            persist_geometry=True,
        )
        window.show()

        if initial_paths:
            added = window.add_files(initial_paths)
            if added:
                window.toast.show_message(f"已导入 {len(added)} 个 PDF 文件", tone="ok")

        return int(app.exec())
    finally:
        if window is not None:
            window.cleanup()
        lock.release()


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Unified main entry point (dispatches worker/CLI before importing PySide6)."""
    raw_args = list(sys.argv[1:] if argv is None else argv)

    # CRITICAL: Cold-start fast path with ZERO PySide6 imports
    headless_code = _dispatch_headless_subcommand(raw_args)
    if headless_code is not None:
        return headless_code

    try:
        parsed = _parse_gui_args(raw_args)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else 2

    app = _create_qapplication(["EdiTool", *raw_args])

    if parsed.smoke_test:
        return _run_smoke_test(app)

    if parsed.capture_dir:
        return _run_capture_mode(app, parsed.capture_dir)

    return _run_interactive_gui(app, list(parsed.files or []))


if __name__ == "__main__":
    raise SystemExit(main())
