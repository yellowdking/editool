"""Headless 12-scene visual capture harness & layout zero-clipping auditor.

Generates 12 high-resolution ``1200x760`` PNG screenshots covering
``("light", "dark") x CAPTURE_SCENES`` using real generated multi-page Chinese &
English PDFs (rendered via ``PreviewService`` so thumbnails and canvas previews
show authentic document pages with zero blank placeholder blocks).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import gc
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Optional, Sequence

from PySide6.QtCore import QCoreApplication, QEventLoop, QPoint, QRect, Qt
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QScrollArea,
    QWidget,
)

from inkflow_pdf.core.config import ConfigManager
from inkflow_pdf.core.history import HistoryStore
from inkflow_pdf.core.models import (
    ConvertMode,
    ErrorCode,
    HistoryRecord,
    OCRMode,
    PresetId,
    QueueItemStatus,
)
from inkflow_pdf.ui.contracts import CAPTURE_SCENES, PreviewKind, ThemeMode
from inkflow_pdf.ui.main_window import (
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MainWindow,
)
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import ThemeManager

CAPTURE_THEMES: tuple[str, ...] = ("light", "dark")
CAPTURE_WIDTH: int = DEFAULT_WINDOW_WIDTH
CAPTURE_HEIGHT: int = DEFAULT_WINDOW_HEIGHT


@dataclass
class CaptureSummary:
    """Result returned by ``run_capture()``."""

    output_dir: Path
    generated_files: list[Path] = field(default_factory=list)
    clipping_issues: list[str] = field(default_factory=list)
    elapsed_sec: float = 0.0

    @property
    def ok(self) -> bool:
        return len(self.generated_files) == len(CAPTURE_THEMES) * len(CAPTURE_SCENES) and not self.clipping_issues


# ---------------------------------------------------------------------------
# Realistic Renderable Sample PDF Generator (Zero Blank White Blocks)
# ---------------------------------------------------------------------------


def _find_cjk_font_file() -> Optional[str]:
    try:
        from inkflow_pdf.engine.cjk_fonts import find_system_font

        found = find_system_font("sans")
        if found is not None:
            path = found[0] if isinstance(found, tuple) else found
            if Path(path).is_file():
                return str(path)
    except Exception:
        pass

    if sys.platform == "darwin":
        candidates: tuple[Path, ...] = (
            Path("/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc"),
            Path("/System/Library/Fonts/PingFang.ttc"),
            Path("/System/Library/Fonts/STHeiti Medium.ttc"),
            Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
            Path("/System/Library/Fonts/Supplemental/Kaiti.ttc"),
        )
    else:
        fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        candidates = (
            fonts_dir / "msyh.ttc",
            fonts_dir / "simsun.ttc",
            fonts_dir / "simhei.ttf",
            fonts_dir / "msyhbd.ttc",
            fonts_dir / "mingliub.ttc",
            fonts_dir / "Deng.ttf",
        )
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def _insert_cn_text(
    page: Any,
    point: tuple[float, float],
    text: str,
    *,
    fontsize: float,
    color: tuple[float, float, float] = (0.09, 0.09, 0.11),
    font_file: Optional[str] = None,
) -> None:
    if font_file:
        page.insert_text(
            point,
            text,
            fontsize=fontsize,
            fontname="cjk",
            fontfile=font_file,
            color=color,
        )
    else:
        page.insert_text(point, text, fontsize=fontsize, fontname="china-s", color=color)


def create_capture_sample_pdfs(work_dir: Path) -> dict[str, Path]:
    """Generate realistic multi-page Chinese/English PDFs for live preview thumbnails."""
    import pymupdf as fitz

    work_dir.mkdir(parents=True, exist_ok=True)
    font_file = _find_cjk_font_file()
    created: dict[str, Path] = {}

    # 1. Executive Chinese report (5 pages, rich typography + table + chart)
    report_pdf = work_dir / "2026年度数字化办公评估报告.pdf"
    doc = fitz.open()
    page_titles = [
        ("2026 年度数字化办公评估报告", "第一章 执行摘要与核心指标"),
        ("第二章 文档自动化流转架构", "多栏排版与语义表格重建"),
        ("第三章 财务与运营统计汇总", "核心业务指标对比表"),
        ("第四章 离线安全与合规治理", "本地隔离进程与零云端留痕"),
        ("第五章 附录与验收结论", "质量体检与后续规划"),
    ]
    for p_idx, (h1, h2) in enumerate(page_titles, start=1):
        page = doc.new_page(width=595, height=842)
        # Top accent banner
        page.draw_rect(fitz.Rect(42, 36, 553, 86), color=None, fill=(0.94, 0.95, 0.99))
        page.draw_rect(fitz.Rect(42, 36, 48, 86), color=None, fill=(0.37, 0.42, 0.82))
        _insert_cn_text(page, (60, 62), h1, fontsize=16, color=(0.06, 0.06, 0.09), font_file=font_file)
        _insert_cn_text(page, (60, 79), h2, fontsize=10, color=(0.32, 0.35, 0.48), font_file=font_file)

        # Body paragraphs
        body_lines = [
            "本报告基于本地离线文档解析引擎，全面评估年度公文、财务报表与科研论文的",
            "结构化还原质量。系统通过非破坏性去水印、严格多栏阅读序及中文排版规范，",
            "在保障隐私安全的前提下实现高保真可编辑 Word 文档输出。",
            "EdiTool v1.0 Architecture · High-Fidelity Offline Document Pipeline",
        ]
        y = 118.0
        for line in body_lines:
            _insert_cn_text(page, (50, y), line, fontsize=11, font_file=font_file)
            y += 22.0

        # Structured 4-column table
        table_top = 225.0
        row_h = 28.0
        col_xs = [50, 185, 315, 435, 545]
        headers = ["模块名称", "处理模式", "平均耗时", "验收结果"]
        rows = [
            ["中文公文排版", "可编辑流式", "0.28s / 页", "99.4% 通过"],
            ["复杂跨页表格", "智能网格增强", "0.41s / 页", "100% 合并"],
            ["倾斜扫描件", "WinRT 离线 OCR", "0.65s / 页", "95.2% 通过"],
            ["双栏科研论文", "严格阅读序", "0.35s / 页", "LIS 0.98"],
        ]
        # Header fill
        page.draw_rect(
            fitz.Rect(col_xs[0], table_top, col_xs[-1], table_top + row_h),
            color=(0.78, 0.80, 0.86),
            fill=(0.93, 0.94, 0.97),
            width=0.8,
        )
        for c_i, text in enumerate(headers):
            _insert_cn_text(
                page,
                (col_xs[c_i] + 8, table_top + 18),
                text,
                fontsize=10,
                color=(0.12, 0.14, 0.22),
                font_file=font_file,
            )
        for r_i, row in enumerate(rows, start=1):
            y0 = table_top + r_i * row_h
            bg = (0.985, 0.985, 0.992) if r_i % 2 == 0 else (1.0, 1.0, 1.0)
            page.draw_rect(
                fitz.Rect(col_xs[0], y0, col_xs[-1], y0 + row_h),
                color=(0.84, 0.85, 0.88),
                fill=bg,
                width=0.6,
            )
            for c_i, val in enumerate(row):
                _insert_cn_text(
                    page, (col_xs[c_i] + 8, y0 + 18), val, fontsize=9.8, font_file=font_file
                )
        for x in col_xs[1:-1]:
            page.draw_line(
                (x, table_top),
                (x, table_top + (len(rows) + 1) * row_h),
                color=(0.84, 0.85, 0.88),
                width=0.6,
            )

        # Clean vector bar chart area
        chart_rect = fitz.Rect(50, 410, 545, 625)
        page.draw_rect(chart_rect, color=(0.85, 0.86, 0.90), fill=(0.98, 0.985, 0.995), width=0.8)
        _insert_cn_text(
            page,
            (66, 434),
            f"图表 {p_idx}-1：各类型文档还原保真度统计 (%)",
            fontsize=10.5,
            color=(0.18, 0.20, 0.28),
            font_file=font_file,
        )
        bar_vals = [0.98, 0.95, 0.97, 0.92, 0.99]
        bar_colors = [
            (0.37, 0.42, 0.82),
            (0.24, 0.62, 0.48),
            (0.37, 0.42, 0.82),
            (0.84, 0.56, 0.16),
            (0.14, 0.15, 0.19),
        ]
        for b_i, (val, col) in enumerate(zip(bar_vals, bar_colors)):
            bx = 82 + b_i * 88
            bh = 135 * val
            page.draw_rect(
                fitz.Rect(bx, 600 - bh, bx + 48, 600),
                color=None,
                fill=col,
            )

        # Summary note box & footer
        page.draw_rect(fitz.Rect(50, 655, 545, 748), color=(0.82, 0.84, 0.92), fill=(0.96, 0.97, 1.0))
        _insert_cn_text(
            page,
            (66, 682),
            "关键发现：流式转换模式在保持段落可自由编辑的同时，表格与图文锚点准确率超过 98%。",
            fontsize=10,
            color=(0.15, 0.17, 0.25),
            font_file=font_file,
        )
        _insert_cn_text(
            page,
            (66, 706),
            "本样例由 EdiTool 自动化视觉回归框架实时渲染，用于验证缩略图与高清画布保真度。",
            fontsize=9.5,
            color=(0.35, 0.37, 0.44),
            font_file=font_file,
        )
        _insert_cn_text(
            page,
            (270, 808),
            f"第 {p_idx} / {len(page_titles)} 页",
            fontsize=9,
            color=(0.45, 0.46, 0.50),
            font_file=font_file,
        )
    doc.save(str(report_pdf))
    doc.close()
    created["report"] = report_pdf

    # 2. Dual-column academic paper (3 pages)
    paper_pdf = work_dir / "双栏论文_文档版面分析综述.pdf"
    doc = fitz.open()
    for p_idx in range(1, 4):
        page = doc.new_page(width=595, height=842)
        _insert_cn_text(
            page,
            (92, 68),
            "基于混合版面分析的离线 PDF 结构化重建方法研究",
            fontsize=15,
            color=(0.06, 0.06, 0.09),
            font_file=font_file,
        )
        page.draw_line((48, 86), (547, 86), color=(0.2, 0.2, 0.25), width=1.2)
        # Left & right columns
        for col_idx, x0 in enumerate((48, 312), start=1):
            _insert_cn_text(
                page,
                (x0, 114),
                f"{p_idx}.{col_idx} 双栏语义分块与阅读序还原",
                fontsize=11,
                color=(0.18, 0.22, 0.52),
                font_file=font_file,
            )
            for ln in range(18):
                y = 140 + ln * 24
                page.draw_rect(
                    fitz.Rect(x0, y, x0 + (225 if ln % 4 != 3 else 160), y + 8),
                    color=None,
                    fill=(0.82, 0.83, 0.86) if ln % 5 else (0.68, 0.70, 0.78),
                )
        page.draw_rect(fitz.Rect(48, 600, 547, 740), color=(0.76, 0.78, 0.84), fill=(0.95, 0.96, 0.98))
        _insert_cn_text(
            page,
            (72, 675),
            f"Figure {p_idx}: XY-Cut Dual-Column Reading Order Preservation (LIS >= 0.98)",
            fontsize=10.5,
            color=(0.24, 0.26, 0.34),
            font_file=font_file,
        )
    doc.save(str(paper_pdf))
    doc.close()
    created["paper"] = paper_pdf

    # 3. Scanned contract sample (2 pages)
    scan_pdf = work_dir / "扫描合同_技术服务协议.pdf"
    doc = fitz.open()
    for p_idx in range(1, 3):
        page = doc.new_page(width=595, height=842)
        page.draw_rect(fitz.Rect(0, 0, 595, 842), color=None, fill=(0.975, 0.97, 0.955))
        page.draw_rect(fitz.Rect(56, 62, 539, 780), color=(0.78, 0.76, 0.72), width=1.0)
        _insert_cn_text(
            page,
            (185, 112),
            f"技术服务协议（扫描件第 {p_idx} 页）",
            fontsize=15,
            color=(0.15, 0.14, 0.12),
            font_file=font_file,
        )
        for ln in range(14):
            y = 160 + ln * 34
            _insert_cn_text(
                page,
                (82, y),
                f"第 {ln + 1} 条  双方确认所有文档均在本地终端离线处理，确保商业机密安全可控。",
                fontsize=10.5,
                color=(0.20, 0.19, 0.17),
                font_file=font_file,
            )
        # Simulated red stamp seal
        page.draw_circle((448, 695), 42, color=(0.78, 0.18, 0.18), width=2.2)
        _insert_cn_text(
            page, (420, 700), "合同专用章", fontsize=11, color=(0.78, 0.18, 0.18), font_file=font_file
        )
    doc.save(str(scan_pdf))
    doc.close()
    created["scan"] = scan_pdf

    return created


def seed_capture_history(store: HistoryStore, sample_pdfs: dict[str, Path]) -> None:
    """Populate realistic conversion history entries for scene ``06_history``."""
    store.clear()
    report_src = str(sample_pdfs.get("report", Path("C:/Docs/2026年度数字化办公评估报告.pdf")))
    paper_src = str(sample_pdfs.get("paper", Path("C:/Docs/双栏论文_文档版面分析综述.pdf")))
    scan_src = str(sample_pdfs.get("scan", Path("C:/Docs/扫描合同_技术服务协议.pdf")))

    records = [
        HistoryRecord(
            task_id="hist-01",
            source_path="C:/Documents/损坏示例_截断归档.pdf",
            source_name="损坏示例_截断归档.pdf",
            output_path="",
            status=QueueItemStatus.FAILED,
            error_code=ErrorCode.ERR_INVALID_PDF,
            error_message="文件已损坏或不是有效的 PDF 文档",
            mode=ConvertMode.FLOWING,
            preset=PresetId.GENERAL,
            ocr_mode=OCRMode.AUTO,
            total_pages=0,
            converted_pages=0,
            elapsed_sec=0.14,
            created_at="2026-11-27T16:40:12+08:00",
        ),
        HistoryRecord(
            task_id="hist-02",
            source_path=scan_src,
            source_name="扫描合同_技术服务协议.pdf",
            output_path=str(Path(scan_src).with_suffix(".docx")),
            status=QueueItemStatus.PARTIAL,
            error_code=ErrorCode.OK,
            mode=ConvertMode.FLOWING,
            preset=PresetId.SCAN,
            ocr_mode=OCRMode.FORCE,
            total_pages=8,
            converted_pages=8,
            ocr_pages=8,
            tables_detected=1,
            elapsed_sec=6.4,
            output_size_bytes=524_288,
            warnings=["第 5 页倾斜 2.3° 已自动纠偏并完成离线 OCR"],
            created_at="2026-11-27T17:05:30+08:00",
        ),
        HistoryRecord(
            task_id="hist-03",
            source_path="C:/Documents/2026Q3_财务合并报表.pdf",
            source_name="2026Q3_财务合并报表.pdf",
            output_path="C:/Documents/2026Q3_财务合并报表.docx",
            status=QueueItemStatus.DONE,
            error_code=ErrorCode.OK,
            mode=ConvertMode.FLOWING,
            preset=PresetId.TABLE,
            ocr_mode=OCRMode.AUTO,
            page_range="1-12",
            total_pages=12,
            converted_pages=12,
            tables_detected=6,
            elapsed_sec=3.1,
            output_size_bytes=289_420,
            created_at="2026-11-27T18:12:45+08:00",
        ),
        HistoryRecord(
            task_id="hist-04",
            source_path=paper_src,
            source_name="双栏论文_文档版面分析综述.pdf",
            output_path=str(Path(paper_src).with_suffix(".docx")),
            status=QueueItemStatus.DONE,
            error_code=ErrorCode.OK,
            mode=ConvertMode.EXACT,
            preset=PresetId.ACADEMIC,
            ocr_mode=OCRMode.AUTO,
            total_pages=14,
            converted_pages=14,
            tables_detected=3,
            elapsed_sec=4.2,
            output_size_bytes=712_104,
            created_at="2026-11-27T19:22:08+08:00",
        ),
        HistoryRecord(
            task_id="hist-05",
            source_path=report_src,
            source_name="2026年度数字化办公评估报告.pdf",
            output_path=str(Path(report_src).with_suffix(".docx")),
            status=QueueItemStatus.DONE,
            error_code=ErrorCode.OK,
            mode=ConvertMode.FLOWING,
            preset=PresetId.GENERAL,
            ocr_mode=OCRMode.AUTO,
            total_pages=25,
            converted_pages=25,
            ocr_pages=2,
            tables_detected=4,
            elapsed_sec=5.8,
            output_size_bytes=438_910,
            created_at="2026-11-27T20:08:51+08:00",
        ),
    ]
    for rec in records:
        store.add(rec)


# ---------------------------------------------------------------------------
# Layout Zero-Clipping Auditor
# ---------------------------------------------------------------------------


def _inside_scroll_viewport(widget: QWidget) -> bool:
    parent = widget.parentWidget()
    while parent is not None:
        if isinstance(parent, QScrollArea):
            return True
        parent = parent.parentWidget()
    return False


def audit_layout_clipping(window: QWidget, *, scene_label: str = "") -> list[str]:
    """Inspect visible interactive widgets inside ``window`` for layout clipping."""
    issues: list[str] = []
    win_rect = window.rect()
    prefix = f"[{scene_label}] " if scene_label else ""

    if win_rect.width() <= 0 or win_rect.height() <= 0:
        return [f"{prefix}Window has invalid geometry {win_rect.width()}x{win_rect.height()}"]

    for child in window.findChildren(QWidget):
        if not child.isVisible():
            continue
        if isinstance(child, (QAbstractButton, QComboBox, QLineEdit)):
            w = child.width()
            h = child.height()
            name = child.objectName() or (child.text() if hasattr(child, "text") else type(child).__name__)
            if w <= 2 or h <= 2:
                issues.append(f"{prefix}Zero-sized control {type(child).__name__}({name!r}): {w}x{h}")
                continue
            # Check text buttons aren't severely squished horizontally or vertically
            if isinstance(child, QAbstractButton) and child.text().strip():
                hint = child.sizeHint()
                if hint.width() > 0 and w < int(hint.width() * 0.72):
                    issues.append(
                        f"{prefix}Clipped button width {name!r}: actual={w}px < hint={hint.width()}px"
                    )
                if hint.height() > 0 and h < int(hint.height() * 0.75):
                    issues.append(
                        f"{prefix}Clipped button height {name!r}: actual={h}px < hint={hint.height()}px"
                    )
            # Check outside main window bounds (for non-scrollable controls)
            if not _inside_scroll_viewport(child):
                top_left = child.mapTo(window, QPoint(0, 0))
                rect_in_win = QRect(top_left, child.size())
                if rect_in_win.right() > win_rect.right() + 2 or rect_in_win.bottom() > win_rect.bottom() + 2:
                    issues.append(
                        f"{prefix}Control overflows window bounds {name!r}: "
                        f"rect=({rect_in_win.x()},{rect_in_win.y()},{rect_in_win.width()}x{rect_in_win.height()}) "
                        f"win={win_rect.width()}x{win_rect.height()}"
                    )
        elif isinstance(child, QLabel) and child.property("statusBadge"):
            hint = child.sizeHint()
            if child.width() < int(hint.width() * 0.80) or child.height() < int(hint.height() * 0.75):
                issues.append(
                    f"{prefix}Clipped StatusBadge({child.text()!r}): "
                    f"actual={child.width()}x{child.height()} < hint={hint.width()}x{hint.height()}"
                )

    return issues


# ---------------------------------------------------------------------------
# Capture Execution Loop
# ---------------------------------------------------------------------------


def _pump_events(rounds: int = 8, sleep_sec: float = 0.015) -> None:
    for _ in range(rounds):
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 25)
        if sleep_sec > 0:
            time.sleep(sleep_sec)


def _warm_preview_cache(preview_service: PreviewService, sample_pdfs: dict[str, Path]) -> None:
    """Pre-render queue thumbs, page thumbs, and canvas synchronously into LRU cache."""
    for key, pdf_path in sample_pdfs.items():
        if not pdf_path.is_file():
            continue
        try:
            preview_service.render_page_sync(pdf_path, 0, kind=PreviewKind.QUEUE_THUMB)
        except Exception:
            pass
    report_pdf = sample_pdfs.get("report")
    if report_pdf and report_pdf.is_file():
        for page_idx in range(5):
            try:
                preview_service.render_page_sync(report_pdf, page_idx, kind=PreviewKind.PAGE_THUMB)
            except Exception:
                break
        try:
            preview_service.render_page_sync(report_pdf, 0, kind=PreviewKind.CANVAS)
        except Exception:
            pass


def _apply_workbench_scene(
    workbench: Any,
    scene_id: str,
    sample_pdfs: dict[str, Path],
) -> None:
    """Invoke ``workbench.apply_capture_state`` passing sample PDFs if accepted."""
    fn = getattr(workbench, "apply_capture_state", None)
    if not callable(fn):
        return

    import inspect

    sig = inspect.signature(fn)
    params = set(sig.parameters.keys())
    if "sample_pdfs" in params:
        fn(scene_id, sample_pdfs=sample_pdfs)
    elif "sample_pdf" in params:
        fn(scene_id, sample_pdf=str(sample_pdfs.get("report", "")))
    else:
        fn(scene_id)


def _can_freetype_render_cjk(font_path: Path) -> bool:
    """Verify via Pillow FreeType that ``font_path`` renders dark CJK ink (rejects Apple hvgl)."""
    try:
        from PIL import Image, ImageDraw, ImageFont

        font = ImageFont.truetype(str(font_path), 24)
        canvas = Image.new("L", (120, 40), 255)
        draw = ImageDraw.Draw(canvas)
        draw.text((6, 4), "中文测试", font=font, fill=0)
        extrema = canvas.getextrema()
        return bool(isinstance(extrema, tuple) and extrema[0] < 200)
    except ImportError:
        return True
    except Exception:
        return False


def _ensure_offscreen_fonts() -> None:
    """Ensure CJK & UI fonts are registered under Qt ``offscreen`` platform.

    Registers existing system font files (Windows ``WINDIR/Fonts`` or macOS
    FreeType-compatible system fonts via ``find_system_font`` + fallback paths),
    verifies FreeType rasterization via Pillow when available, and falls back to
    PyMuPDF's embedded ``china-s`` TrueType font buffer if no CJK family renders
    so captured screenshots never render tofu squares.
    """
    if sys.platform not in ("win32", "darwin"):
        return
    try:
        from PySide6.QtCore import QByteArray
        from PySide6.QtGui import QFontDatabase, QGuiApplication

        if QGuiApplication.platformName().lower() != "offscreen":
            return
        loaded = set(QFontDatabase.families())
        if sys.platform == "win32" and "Microsoft YaHei UI" in loaded and "Segoe UI" in loaded:
            return
        if sys.platform == "darwin" and (loaded & {"Heiti SC", "Songti SC", "STHeiti"}) and "Menlo" in loaded:
            return

        font_paths: list[Path] = []
        if sys.platform == "win32":
            fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
            if fonts_dir.is_dir():
                for fname in (
                    "msyh.ttc",
                    "msyhbd.ttc",
                    "simsun.ttc",
                    "simhei.ttf",
                    "mingliub.ttc",
                    "Deng.ttf",
                    "segoeui.ttf",
                    "seguisb.ttf",
                    "segoeuib.ttf",
                    "arial.ttf",
                    "arialbd.ttf",
                    "consola.ttf",
                    "consolab.ttf",
                    "cour.ttf",
                ):
                    font_paths.append(fonts_dir / fname)
        else:
            font_paths.extend(
                [
                    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
                    Path("/System/Library/Fonts/Supplemental/Songti.ttc"),
                    Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
                    Path("/System/Library/Fonts/Menlo.ttc"),
                    Path("/System/Library/Fonts/Supplemental/Kaiti.ttc"),
                ]
            )
            try:
                from inkflow_pdf.engine.cjk_fonts import find_system_font

                for role in ("sans", "mono", "serif"):
                    found = find_system_font(role)
                    if found is not None:
                        p = Path(found[0] if isinstance(found, tuple) else found)
                        if p.is_file() and p.name.lower() not in ("pingfang.ttc", "pingfangui.ttc"):
                            font_paths.append(p)
            except Exception:
                pass

        seen: set[Path] = set()
        cjk_rendered = False
        for fpath in font_paths:
            if fpath not in seen and fpath.is_file():
                seen.add(fpath)
                if sys.platform == "darwin" and fpath.name.lower() in ("pingfang.ttc", "pingfangui.ttc"):
                    continue
                if sys.platform == "darwin" and not cjk_rendered:
                    if _can_freetype_render_cjk(fpath):
                        cjk_rendered = True
                QFontDatabase.addApplicationFont(str(fpath))

        # Guarantee at least one FreeType-renderable CJK font family is registered
        loaded_after = set(QFontDatabase.families())
        cjk_families = {
            "Microsoft YaHei UI",
            "Microsoft YaHei",
            "Heiti SC",
            "Songti SC",
            "STHeiti",
            "Kaiti SC",
            "SimSun",
            "NSimSun",
            "SimHei",
            "DengXian",
            "MingLiU",
            "PMingLiU",
            "Droid Sans Fallback",
        }
        if not (loaded_after & cjk_families) or (sys.platform == "darwin" and not cjk_rendered):
            import pymupdf as fitz

            buf = bytes(fitz.Font("china-s").buffer)
            if buf:
                QFontDatabase.addApplicationFontFromData(QByteArray(buf))
    except Exception:
        pass


def run_capture(
    output_dir: str | Path,
    *,
    themes: Sequence[str] = CAPTURE_THEMES,
    scenes: Sequence[str] = CAPTURE_SCENES,
    app: Optional[QApplication] = None,
    workbench_page: Optional[QWidget] = None,
) -> CaptureSummary:
    """Render all ``themes x scenes`` 1200x760 PNG screenshots into ``output_dir``."""
    t0 = time.perf_counter()
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    qapp = app or QApplication.instance()
    if not isinstance(qapp, QApplication):
        qapp = QApplication(["inkflow-capture"])
    _ensure_offscreen_fonts()

    summary = CaptureSummary(output_dir=out_path)

    with tempfile.TemporaryDirectory(
        prefix="inkflow_capture_", ignore_cleanup_errors=True
    ) as tmp_str:
        tmp_root = Path(tmp_str)
        sample_pdfs = create_capture_sample_pdfs(tmp_root / "samples")

        cfg_mgr = ConfigManager(tmp_root / "config.json")
        hist_store = HistoryStore(tmp_root / "history.db")
        seed_capture_history(hist_store, sample_pdfs)

        theme_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
        theme_mgr.apply_to_app(qapp)

        preview_service = PreviewService()
        _warm_preview_cache(preview_service, sample_pdfs)

        window = MainWindow(
            config_manager=cfg_mgr,
            history_store=hist_store,
            theme_manager=theme_mgr,
            preview_service=preview_service,
            workbench_page=workbench_page,
            probe_ocr_on_init=False,
            persist_geometry=False,
        )
        window.setFixedSize(CAPTURE_WIDTH, CAPTURE_HEIGHT)
        window.show()
        _pump_events(6, 0.01)

        try:
            for theme_name in themes:
                theme_mode = ThemeMode.DARK if theme_name == "dark" else ThemeMode.LIGHT
                theme_mgr.set_theme(theme_mode, force_emit=True)
                _pump_events(4, 0.01)

                for scene_id in scenes:
                    if scene_id == "06_history":
                        window.set_current_page("history")
                        window.history_page.refresh()
                    else:
                        window.set_current_page("workbench")
                        _apply_workbench_scene(window.workbench_page, scene_id, sample_pdfs)

                    # Allow async preview signals and layouts to settle
                    _pump_events(12, 0.02)

                    label = f"{theme_name}_{scene_id}"
                    summary.clipping_issues.extend(
                        audit_layout_clipping(window, scene_label=label)
                    )

                    pixmap = window.grab()
                    if (
                        pixmap.devicePixelRatio() > 1.0
                        or pixmap.width() != CAPTURE_WIDTH
                        or pixmap.height() != CAPTURE_HEIGHT
                    ):
                        pixmap = pixmap.scaled(
                            CAPTURE_WIDTH,
                            CAPTURE_HEIGHT,
                            Qt.AspectRatioMode.IgnoreAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                        pixmap.setDevicePixelRatio(1.0)
                    target_png = out_path / f"{label}.png"
                    saved = pixmap.save(str(target_png), "PNG")
                    if not saved or not target_png.is_file():
                        raise RuntimeError(f"Failed to save capture PNG: {target_png}")
                    summary.generated_files.append(target_png)
        finally:
            window.close()
            window.cleanup()
            _pump_events(4, 0.005)
            del window, hist_store, cfg_mgr
            gc.collect()

    summary.elapsed_sec = round(time.perf_counter() - t0, 3)
    return summary


__all__ = [
    "CAPTURE_HEIGHT",
    "CAPTURE_SCENES",
    "CAPTURE_THEMES",
    "CAPTURE_WIDTH",
    "CaptureSummary",
    "audit_layout_clipping",
    "create_capture_sample_pdfs",
    "run_capture",
    "seed_capture_history",
]
