"""Shell window geometry constants and cross-platform OS open/reveal helpers."""

from __future__ import annotations

import os

from pathlib import Path

import subprocess

import sys

APP_NAME = "EdiTool"
APP_SUBTITLE = "PDF 转 Word"

DEFAULT_WINDOW_WIDTH = 1200
DEFAULT_WINDOW_HEIGHT = 760
MIN_WINDOW_WIDTH = 960
MIN_WINDOW_HEIGHT = 640
NAV_RAIL_WIDTH = 56


# ---------------------------------------------------------------------------
# OS File Helpers
# ---------------------------------------------------------------------------


def open_file_in_os(path: str | Path) -> bool:
    """Open a file or folder with the OS default application."""
    target = Path(path)
    if not str(path).strip() or not target.exists():
        return False
    try:
        if sys.platform == "win32":
            os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.run(["open", str(target)], check=False, timeout=5)
        else:
            subprocess.run(["xdg-open", str(target)], check=False, timeout=5)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def reveal_in_explorer(path: str | Path) -> bool:
    """Highlight ``path`` in Windows Explorer or macOS Finder (or open parent directory)."""
    if not str(path).strip():
        return False
    target = Path(path)
    if target.is_dir():
        return open_file_in_os(target)
    if target.is_file():
        if sys.platform == "win32":
            try:
                subprocess.Popen(["explorer", f"/select,{os.path.normpath(str(target))}"])
                return True
            except OSError:
                return open_file_in_os(target.parent)
        if sys.platform == "darwin":
            try:
                subprocess.run(["open", "-R", str(target)], check=False, timeout=5)
                return True
            except (OSError, subprocess.SubprocessError):
                return open_file_in_os(target.parent)
        return open_file_in_os(target.parent)
    if target.parent.is_dir():
        return open_file_in_os(target.parent)
    return False
