"""Workbench layout constants, synthetic visual capture fixtures, and password dialog."""

from __future__ import annotations

import sys

import tempfile

from pathlib import Path

from typing import Any, Optional, Sequence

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

from inkflow_pdf.ui.contracts import (
    PreviewKind,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    ThemeTokens,
)

from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens

_DEFAULT_CONFIG_RIGHT_WIDTH: int = 362
_DEFAULT_PREVIEW_RIGHT_WIDTH: int = 496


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


def _find_windows_cjk_font() -> Optional[str]:
    try:
        from inkflow_pdf.engine.cjk_fonts import find_system_font

        found = find_system_font("sans")
        if found is not None:
            path = found[0] if isinstance(found, tuple) else found
            if Path(path).is_file():
                return str(path)
    except Exception:
        pass

    candidates = (
        (
            "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Supplemental/Songti.ttc",
            "/System/Library/Fonts/Supplemental/Kaiti.ttc",
        )
        if sys.platform == "darwin"
        else (
            r"C:\Windows\Fonts\msyh.ttc",
            r"C:\Windows\Fonts\msyh.ttf",
            r"C:\Windows\Fonts\simhei.ttf",
            r"C:\Windows\Fonts\simsun.ttc",
        )
    )
    for candidate in candidates:
        if Path(candidate).is_file():
            return candidate
    return None


def _ensure_capture_sample_pdfs() -> dict[str, Path]:
    """Generate crisp multi-page real PDFs for deterministic visual captures."""
    out_dir = Path(tempfile.gettempdir()) / "inkflow_capture_samples_v1"
    out_dir.mkdir(parents=True, exist_ok=True)

    specs: tuple[tuple[str, str, int, str], ...] = (
        ("report", "2026年度工作总结报告.pdf", 6, "report"),
        ("scan", "扫描合同_财务审批单.pdf", 5, "scan"),
        ("academic", "学术论文_多栏排版研究.pdf", 6, "academic"),
        ("garbled", "旧版字体编码样本.pdf", 4, "garbled"),
    )

    result: dict[str, Path] = {}
    missing = [s for s in specs if not (out_dir / s[1]).is_file()]
    for key, fname, _pages, _style in specs:
        result[key] = out_dir / fname

    if not missing:
        return result

    try:
        import fitz  # PyMuPDF
    except Exception:
        return result

    cjk_font = _find_windows_cjk_font()

    for _key, fname, num_pages, style in missing:
        pdf_path = out_dir / fname
        doc = fitz.open()
        try:
            for p_idx in range(num_pages):
                page = doc.new_page(width=595, height=842)
                if cjk_font:
                    try:
                        page.insert_font(fontname="cjk", fontfile=cjk_font)
                        font_name = "cjk"
                    except Exception:
                        font_name = "helv"
                else:
                    font_name = "helv"

                # Subtle page framing header band
                if style == "report":
                    page.draw_rect(fitz.Rect(0, 0, 595, 76), color=None, fill=(0.95, 0.96, 0.99))
                    page.draw_rect(fitz.Rect(48, 74, 547, 76), color=None, fill=(0.37, 0.42, 0.82))
                    title = (
                        f"2026 年度数字化运营与质量总结报告 · 第 {p_idx + 1} 页"
                        if font_name == "cjk"
                        else f"2026 Annual Operations Summary - Page {p_idx + 1}"
                    )
                    page.insert_text((48, 48), title, fontname=font_name, fontsize=16, color=(0.08, 0.09, 0.14))

                    # Body paragraphs
                    y = 112.0
                    sub = (
                        f"{p_idx + 1}. 核心经营指标与流程转化复盘"
                        if font_name == "cjk"
                        else f"{p_idx + 1}. Core KPI & Workflow Conversion Review"
                    )
                    page.insert_text((48, y), sub, fontname=font_name, fontsize=13, color=(0.15, 0.16, 0.22))
                    y += 24
                    lines = (
                        [
                            "本季度数字化文档处理吞吐量较上季度提升 42.6%，中文公文与多栏学术",
                            "文献的段落重排准确率稳定达到 98.4% 以上，复杂合并单元格跨页表实现",
                            "自动识别与表头续写，显著降低了财务与法务部门二次排版成本。",
                            "全部业务模块均已完成标准化归档，数据核验流程符合质量考核要求。",
                        ]
                        if font_name == "cjk"
                        else [
                            "Offline PDF conversion throughput increased by 42.6% this quarter.",
                            "Paragraph reflow fidelity reached 98.4% across multi-column documents.",
                            "Complex cross-page tables and merged headers are automatically preserved.",
                        ]
                    )
                    for line in lines:
                        page.insert_text((48, y), line, fontname=font_name, fontsize=10.5, color=(0.24, 0.25, 0.30))
                        y += 19

                    # Crisp structured table block
                    y += 16
                    tbl_rect = fitz.Rect(48, y, 547, y + 170)
                    page.draw_rect(tbl_rect, color=(0.76, 0.78, 0.84), width=1.0)
                    page.draw_rect(fitz.Rect(48, y, 547, y + 32), color=None, fill=(0.93, 0.94, 0.98))
                    cols = [48, 210, 330, 440, 547]
                    for cx in cols[1:-1]:
                        page.draw_line((cx, y), (cx, y + 170), color=(0.82, 0.84, 0.88), width=0.8)
                    rows_data = (
                        [
                            ("文档类型", "样本页数", "识别准确率", "平均耗时"),
                            ("中文公文排版", "128 页", "99.1%", "0.24 s/页"),
                            ("学术双栏论文", "96 页", "97.6%", "0.38 s/页"),
                            ("跨页财务三线表", "64 页", "96.8%", "0.41 s/页"),
                            ("混合扫描 OCR 件", "42 页", "94.5%", "0.86 s/页"),
                        ]
                        if font_name == "cjk"
                        else [
                            ("Category", "Pages", "Accuracy", "Latency"),
                            ("Native Report", "128", "99.1%", "0.24 s/p"),
                            ("Academic 2-Col", "96", "97.6%", "0.38 s/p"),
                            ("Financial Table", "64", "96.8%", "0.41 s/p"),
                            ("Hybrid OCR", "42", "94.5%", "0.86 s/p"),
                        ]
                    )
                    for r_idx, r_vals in enumerate(rows_data):
                        ry = y + r_idx * 34
                        if r_idx > 0:
                            page.draw_line((48, ry), (547, ry), color=(0.84, 0.85, 0.89), width=0.7)
                        for c_idx, cell_txt in enumerate(r_vals):
                            page.insert_text(
                                (cols[c_idx] + 10, ry + 21),
                                cell_txt,
                                fontname=font_name,
                                fontsize=9.8 if r_idx == 0 else 9.5,
                                color=(0.12, 0.14, 0.22) if r_idx == 0 else (0.28, 0.30, 0.36),
                            )

                    # Visual chart bars at bottom half
                    cy = y + 210
                    bar_colors = [
                        (0.37, 0.42, 0.82),
                        (0.24, 0.62, 0.44),
                        (0.85, 0.56, 0.14),
                        (0.45, 0.48, 0.60),
                    ]
                    bar_heights = [110, 145, 128, 162]
                    page.draw_rect(fitz.Rect(48, cy, 547, cy + 200), color=(0.86, 0.87, 0.90), fill=(0.985, 0.987, 0.995), width=0.8)
                    for b_i, (bh, bc) in enumerate(zip(bar_heights, bar_colors)):
                        bx = 98 + b_i * 112
                        by = cy + 178 - bh
                        page.draw_rect(fitz.Rect(bx, by, bx + 54, cy + 178), color=None, fill=bc)

                elif style == "academic":
                    title = (
                        f"基于版面图神经网络的双栏文档重排研究 ({p_idx + 1})"
                        if font_name == "cjk"
                        else f"Layout-Aware Multi-Column Reflow Study ({p_idx + 1})"
                    )
                    page.insert_text((48, 56), title, fontname=font_name, fontsize=14, color=(0.1, 0.1, 0.14))
                    page.draw_line((48, 68), (547, 68), color=(0.2, 0.2, 0.25), width=1.0)
                    # Two-column academic text blocks
                    for col_x in (48, 308):
                        for row_i in range(24):
                            ry = 98 + row_i * 26
                            w_bar = 224 if (row_i % 5 != 4) else 156
                            page.draw_rect(fitz.Rect(col_x, ry, col_x + w_bar, ry + 8), color=None, fill=(0.76, 0.78, 0.82))
                            page.draw_rect(fitz.Rect(col_x, ry + 12, col_x + min(w_bar, 200), ry + 17), color=None, fill=(0.85, 0.87, 0.90))
                elif style == "scan":
                    # Warm slightly aged scanned contract look with red stamp accent
                    page.draw_rect(fitz.Rect(0, 0, 595, 842), color=None, fill=(0.985, 0.978, 0.955))
                    page.draw_rect(fitz.Rect(42, 42, 553, 800), color=(0.65, 0.62, 0.56), width=1.2)
                    title = (
                        f"财务采购合同与审批单（扫描存档 · 第 {p_idx + 1} 页）"
                        if font_name == "cjk"
                        else f"Scanned Financial Approval Form - Page {p_idx + 1}"
                    )
                    page.insert_text((64, 86), title, fontname=font_name, fontsize=14, color=(0.22, 0.20, 0.18))
                    for row_i in range(12):
                        ry = 130 + row_i * 44
                        page.draw_rect(fitz.Rect(64, ry, 530, ry + 32), color=(0.78, 0.75, 0.70), width=0.8)
                        page.draw_rect(fitz.Rect(78, ry + 12, 240 + (row_i % 3) * 60, ry + 20), color=None, fill=(0.55, 0.53, 0.49))
                    # Red seal stamp circle
                    page.draw_circle((465, 700), 42, color=(0.82, 0.20, 0.18), width=2.4)
                    page.draw_circle((465, 700), 34, color=(0.82, 0.20, 0.18), width=1.0)
                else:
                    # Garbled font diagnostic sample
                    page.draw_rect(fitz.Rect(48, 48, 547, 108), color=(0.88, 0.72, 0.72), fill=(0.99, 0.95, 0.95), width=1.0)
                    title = (
                        f"历史归档编码异常文档 · 第 {p_idx + 1} 页"
                        if font_name == "cjk"
                        else f"Legacy Font Encoding Sample - Page {p_idx + 1}"
                    )
                    page.insert_text((64, 84), title, fontname=font_name, fontsize=13.5, color=(0.62, 0.16, 0.16))
                    for row_i in range(18):
                        ry = 138 + row_i * 32
                        page.draw_rect(fitz.Rect(48, ry, 500 - (row_i % 4) * 35, ry + 10), color=None, fill=(0.72, 0.73, 0.78))

                # Footer page number
                page.insert_text((275, 816), f"- {p_idx + 1} / {num_pages} -", fontname="helv", fontsize=9, color=(0.48, 0.50, 0.56))
            doc.save(str(pdf_path))
        finally:
            doc.close()

    return result


class _PasswordPromptDialog(QDialog):
    """Lightweight fallback password dialog when WorkbenchPage runs standalone."""

    def __init__(
        self,
        file_name: str,
        *,
        has_other_locked: bool = False,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("解锁 PDF")
        self.setMinimumWidth(360)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(10)

        title = QLabel(file_name, self)
        title.setWordWrap(True)
        lay.addWidget(title)

        self._edit = QLineEdit(self)
        self._edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._edit.setPlaceholderText("输入打开密码")
        lay.addWidget(self._edit)

        self._chk_batch = QCheckBox("应用到同批加密文件", self)
        self._chk_batch.setVisible(has_other_locked)
        lay.addWidget(self._chk_batch)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel,
            parent=self,
        )
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("解锁")
            ok_btn.setProperty("variant", "primary")
        cancel_btn = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_btn is not None:
            cancel_btn.setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def password(self) -> str:
        return self._edit.text()

    def apply_to_others(self) -> bool:
        return self._chk_batch.isVisible() and self._chk_batch.isChecked()
