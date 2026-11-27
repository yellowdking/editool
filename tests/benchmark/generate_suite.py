"""Offline synthetic PDF benchmark suite generator (T01-T12 + manifest.json).

Uses ONLY ``PyMuPDF (pymupdf)``, ``Pillow``, and built-in Windows system fonts
(``C:\\Windows\\Fonts``) — zero extra dependencies and 100% deterministic output.

Usage:
    python -m tests.benchmark.generate_suite --out tests/benchmark/fixtures
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import random
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pymupdf as fitz
from PIL import Image, ImageDraw, ImageFont

# ---------------------------------------------------------------------------
# System font helpers (Windows built-in CJK + Latin fonts)
# ---------------------------------------------------------------------------

FONTS_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"

FONT_CANDIDATES: dict[str, list[str]] = {
    "yahei": ["msyh.ttc", "simsun.ttc", "simhei.ttf", "mingliub.ttc", "Deng.ttf"],
    "yahei_bold": ["msyhbd.ttc", "simhei.ttf", "msyh.ttc", "simsun.ttc", "mingliub.ttc"],
    "simhei": ["simhei.ttf", "msyhbd.ttc", "msyh.ttc", "simsun.ttc", "mingliub.ttc"],
    "simsun": ["simsun.ttc", "msyh.ttc", "simfang.ttf", "mingliub.ttc", "Deng.ttf"],
    "simfang": ["simfang.ttf", "STFANGSO.TTF", "simsun.ttc", "msyh.ttc", "mingliub.ttc"],
    "simkai": ["simkai.ttf", "STKAITI.TTF", "simsun.ttc", "msyh.ttc", "mingliub.ttc"],
    "simsun_extb": ["simsunb.ttf", "SimsunExtG.ttf", "mingliub.ttc"],
    "latin": ["arial.ttf", "segoeui.ttf", "calibri.ttf", "times.ttf", "tahoma.ttf", "verdana.ttf"],
    "latin_bold": ["arialbd.ttf", "segoeuib.ttf", "calibrib.ttf", "timesbd.ttf", "tahomabd.ttf"],
    "latin_italic": ["timesi.ttf", "ariali.ttf", "segoeuii.ttf", "calibrii.ttf"],
}

_BUILTIN_FONT_FALLBACKS: dict[str, str] = {
    "latin": "helv",
    "latin_bold": "hebo",
    "latin_italic": "tiit",
}

_FONT_CACHE: dict[str, fitz.Font] = {}


def find_font_path(role: str) -> Path | None:
    """Locate an installed Windows font file for ``role``, or return ``None`` if absent."""
    if not FONTS_DIR.is_dir():
        return None
    for name in FONT_CANDIDATES.get(role, []):
        p = FONTS_DIR / name
        if p.is_file():
            return p
    return None


def resolve_font_path(role: str) -> Path:
    """Resolve an installed Windows font file path for the requested role."""
    found = find_font_path(role)
    if found is not None:
        return found
    raise FileNotFoundError(
        f"No installed Windows font found for role {role!r} in {FONTS_DIR}"
    )


def get_fitz_font(role: str) -> fitz.Font:
    """Return a cached ``fitz.Font`` instance, safely falling back to PyMuPDF built-ins."""
    if role not in _FONT_CACHE:
        font_path = find_font_path(role)
        if font_path is not None:
            _FONT_CACHE[role] = fitz.Font(fontfile=str(font_path))
        else:
            builtin_name = _BUILTIN_FONT_FALLBACKS.get(role, "china-s")
            _FONT_CACHE[role] = fitz.Font(builtin_name)
    return _FONT_CACHE[role]


def get_pil_font(role: str, size: int) -> ImageFont.FreeTypeFont:
    """Load a Pillow TrueType font for ``role``, falling back to PyMuPDF's embedded TTF buffer."""
    font_path = find_font_path(role)
    if font_path is not None:
        return ImageFont.truetype(str(font_path), size)
    fitz_font = get_fitz_font(role)
    buf = bytes(fitz_font.buffer) if fitz_font.buffer else bytes(fitz.Font("china-s").buffer)
    return ImageFont.truetype(io.BytesIO(buf), size)


def _insert_page_font(page: fitz.Page, fontname: str, role: str) -> None:
    """Register ``fontname`` on ``page`` from system font file or PyMuPDF built-in buffer."""
    font_path = find_font_path(role)
    if font_path is not None:
        page.insert_font(fontname=fontname, fontfile=str(font_path))
    else:
        fitz_font = get_fitz_font(role)
        buf = bytes(fitz_font.buffer) if fitz_font.buffer else bytes(fitz.Font("china-s").buffer)
        page.insert_font(fontname=fontname, fontbuffer=buf)


def _wrap_text(text: str, font: fitz.Font, fontsize: float, max_width: float) -> list[str]:
    """Greedy character/word line wrapper supporting mixed CJK and Latin prose."""
    lines: list[str] = []
    for raw_para in text.split("\n"):
        if not raw_para:
            lines.append("")
            continue
        cur = ""
        i = 0
        n = len(raw_para)
        while i < n:
            ch = raw_para[i]
            # Group ASCII word tokens so English words don't break mid-word
            if ch.isascii() and (ch.isalnum() or ch in "._-/:@"):
                j = i + 1
                while j < n and raw_para[j].isascii() and (
                    raw_para[j].isalnum() or raw_para[j] in "._-/:@"
                ):
                    j += 1
                token = raw_para[i:j]
                i = j
            else:
                token = ch
                i += 1
            cand = cur + token
            if cur and font.text_length(cand, fontsize=fontsize) > max_width:
                lines.append(cur.rstrip())
                cur = token.lstrip()
            else:
                cur = cand
        if cur:
            lines.append(cur.rstrip())
    return lines


def _write_paragraph(
    page: fitz.Page,
    x: float,
    y: float,
    max_width: float,
    text: str,
    font: fitz.Font,
    fontsize: float,
    *,
    line_height: float = 1.45,
    color: tuple[float, float, float] = (0.08, 0.08, 0.08),
    align: str = "left",
    first_indent: float = 0.0,
) -> float:
    """Write a wrapped paragraph using ``TextWriter`` and return the next Y cursor."""
    tw = fitz.TextWriter(page.rect)
    cur_y = y
    step = fontsize * line_height
    lines = _wrap_text(text, font, fontsize, max_width - (first_indent if align == "left" else 0.0))
    for idx, line in enumerate(lines):
        if not line:
            cur_y += step * 0.6
            continue
        lw = font.text_length(line, fontsize=fontsize)
        if align == "center":
            lx = x + max(0.0, (max_width - lw) / 2.0)
        elif align == "right":
            lx = x + max(0.0, max_width - lw)
        else:
            lx = x + (first_indent if idx == 0 else 0.0)
        tw.append((lx, cur_y), line, font=font, fontsize=fontsize)
        cur_y += step
    tw.write_text(page, color=color)
    return cur_y


def _save_pdf_subset(
    doc: fitz.Document,
    path: Path,
    *,
    subset: bool = True,
    **save_kwargs: Any,
) -> None:
    """Subset embedded fonts to keep benchmark PDFs compact and fast, then save."""
    if subset:
        try:
            doc.subset_fonts()
        except Exception:
            pass
    save_kwargs.setdefault("garbage", 3)
    save_kwargs.setdefault("deflate", True)
    doc.save(path, **save_kwargs)


def _patch_extb_tounicode_cmap(
    doc: fitz.Document,
    extb_font: fitz.Font,
    used_chars: list[str],
) -> None:
    """Fix PyMuPDF's 5-digit hex ToUnicode entries into ISO-32000 UTF-16BE surrogate pairs.

    PyMuPDF emits 5-hex-digit values like ``<20000>`` for astral codepoints in
    ToUnicode CMaps, which parsers read as 16-bit ``<2000>``. Converting them to
    explicit UTF-16BE surrogate pairs (e.g. ``<D842DFB7>`` for ``𠮷``,
    ``<D840DC00>`` for ``𠀀``) guarantees 100% spec-compliant extraction across
    PyMuPDF, pdfplumber, pdf2docx, and Acrobat.
    """
    bf_entries: list[str] = []
    seen_gids: set[int] = set()
    for ch in used_chars:
        cp = ord(ch)
        gid = extb_font.has_glyph(cp)
        if gid <= 0 or gid in seen_gids:
            continue
        seen_gids.add(gid)
        utf16_hex = ch.encode("utf-16-be").hex().upper()
        bf_entries.append(f"<{gid:04X}> <{utf16_hex}>")
    if not bf_entries:
        return

    cmap = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Adobe-Identity-UCS def\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n"
        "<0000> <FFFF>\n"
        "endcodespacerange\n"
        f"{len(bf_entries)} beginbfchar\n"
        + "\n".join(bf_entries)
        + "\nendbfchar\n"
        "endcmap\n"
        "CMapName currentdict /CMap defineresource pop\n"
        "end\n"
        "end\n"
    ).encode("ascii")

    extb_name_compact = (extb_font.name or "").replace(" ", "")
    for page in doc:
        for finfo in page.get_fonts(full=True):
            xref, _ext, _ftype, basefont = finfo[0], finfo[1], finfo[2], finfo[3]
            bf_compact = basefont.replace(" ", "")
            if (
                "ExtB" in basefont
                or "SimSun-ExtB" in basefont
                or "ExtG" in basefont
                or "MingLiU" in basefont
                or (extb_name_compact and extb_name_compact in bf_compact)
            ):
                obj = doc.xref_object(xref)
                m = re.search(r"/ToUnicode\s+(\d+)\s+0\s+R", obj)
                if m:
                    doc.update_stream(int(m.group(1)), cmap)


# ---------------------------------------------------------------------------
# Image synthesis helpers (Pillow, deterministic)
# ---------------------------------------------------------------------------


def _make_srgb_png(width: int = 360, height: int = 240) -> bytes:
    """Create a vibrant sRGB PNG with gradient, geometric shapes, and grid."""
    img = Image.new("RGB", (width, height), (240, 246, 255))
    draw = ImageDraw.Draw(img)
    for y in range(height):
        r = int(35 + 160 * (y / max(1, height - 1)))
        g = int(110 + 95 * (1.0 - y / max(1, height - 1)))
        b = int(215 - 60 * (y / max(1, height - 1)))
        draw.line([(0, y), (width, y)], fill=(r, g, b))
    draw.rectangle([24, 24, 150, 140], fill=(255, 196, 46), outline=(255, 255, 255), width=3)
    draw.ellipse([180, 40, 330, 190], fill=(235, 77, 75), outline=(255, 255, 255), width=3)
    draw.polygon([(90, 215), (165, 130), (240, 215)], fill=(46, 204, 113))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_rgba_transparent_png(width: int = 300, height: int = 300) -> bytes:
    """Create an RGBA PNG with transparent outer border (triggers PDF /SMask)."""
    img = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # Fully transparent margin around a vibrant circle + semi-transparent ring
    draw.ellipse([30, 30, width - 30, height - 30], fill=(37, 99, 235, 165))
    draw.ellipse([75, 75, width - 75, height - 75], fill=(249, 115, 22, 245))
    draw.rectangle([115, 115, width - 115, height - 115], fill=(255, 255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_cmyk_jpeg(width: int = 400, height: int = 200) -> bytes:
    """Create a colorful CMYK JPEG (tests CMYK -> sRGB conversion without inversion)."""
    img = Image.new("CMYK", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # 4 vivid CMYK color bands (Cyan, Magenta, Yellow, Deep Blue-Green)
    bands = [
        (210, 20, 0, 0),
        (10, 210, 30, 0),
        (0, 30, 220, 0),
        (180, 70, 0, 25),
    ]
    bw = width // len(bands)
    for idx, color in enumerate(bands):
        draw.rectangle([idx * bw, 0, (idx + 1) * bw, height], fill=color)
    draw.rectangle([20, 20, width - 20, height - 20], outline=(0, 0, 0, 180), width=4)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_huge_compressed_png(width: int = 8000, height: int = 6000) -> bytes:
    """Create a 48 MP PNG that compresses tightly on disk (~100 KB) for decompression-bomb tests."""
    # Build via 1-pixel wide gradient stretched horizontally (fast & ultra-compressible)
    strip = Image.new("RGB", (1, height))
    px = strip.load()
    for y in range(height):
        band = (y // 400) % 4
        if band == 0:
            px[0, y] = (230, 242, 255)
        elif band == 1:
            px[0, y] = (195, 220, 250)
        elif band == 2:
            px[0, y] = (245, 232, 210)
        else:
            px[0, y] = (210, 240, 225)
    img = strip.resize((width, height), resample=Image.NEAREST)
    draw = ImageDraw.Draw(img)
    draw.rectangle([100, 100, width - 100, height - 100], outline=(30, 64, 175), width=24)
    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=6)
    return buf.getvalue()


def _render_scanned_page_image(
    title: str,
    paragraphs: list[str],
    *,
    width: int = 1654,
    height: int = 2339,
    skew_deg: float = 2.0,
    add_noise: bool = True,
) -> bytes:
    """Render a crisp 200 DPI A4 simulated scanned Chinese page with slight skew."""
    img = Image.new("RGB", (width, height), (252, 252, 250))
    draw = ImageDraw.Draw(img)

    font_title = get_pil_font("simhei", 52)
    font_body = get_pil_font("yahei", 38)

    margin_x = 150
    cur_y = 180
    draw.text((margin_x, cur_y), title, fill=(15, 15, 15), font=font_title)
    cur_y += 95
    draw.line([(margin_x, cur_y), (width - margin_x, cur_y)], fill=(60, 60, 60), width=4)
    cur_y += 55

    max_px = width - 2 * margin_x
    for para in paragraphs:
        # Wrap cleanly by pixel width so OCR sees clean horizontal lines
        line = ""
        for ch in para:
            cand = line + ch
            bbox = draw.textbbox((0, 0), cand, font=font_body)
            if line and (bbox[2] - bbox[0]) > max_px:
                draw.text((margin_x, cur_y), line, fill=(20, 20, 20), font=font_body)
                cur_y += 64
                line = ch
            else:
                line = cand
        if line:
            draw.text((margin_x, cur_y), line, fill=(20, 20, 20), font=font_body)
            cur_y += 64
        cur_y += 32

    if add_noise:
        rng = random.Random(202607)
        px = img.load()
        for _ in range(2500):
            nx = rng.randint(0, width - 1)
            ny = rng.randint(0, height - 1)
            v = rng.randint(218, 244)
            # Only add mild speckle to paper background, never obscure dark ink
            if px[nx, ny][0] > 235:
                px[nx, ny] = (v, v, v)

    if abs(skew_deg) > 1e-3:
        img = img.rotate(
            skew_deg,
            resample=Image.BICUBIC,
            expand=False,
            fillcolor=(250, 250, 248),
        )

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Individual benchmark case generators (T01 - T12)
# ---------------------------------------------------------------------------


def generate_t01_cn_report(out_dir: Path) -> dict[str, Any]:
    """T01: Chinese official report with headings, styling, mixed CJK/EN, rare Ext-B chars."""
    filename = "T01_cn_report.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_hei = get_fitz_font("simhei")
    f_yahei = get_fitz_font("yahei")
    f_bold = get_fitz_font("yahei_bold")
    f_fang = get_fitz_font("simfang")
    f_italic = get_fitz_font("latin_italic")
    f_extb = get_fitz_font("simsun_extb")

    text_segments: list[str] = []
    anchors: list[str] = []

    # ---- Page 1 ----
    p1 = doc.new_page(width=595, height=842)
    margin = 56.0
    content_w = 595.0 - 2 * margin
    y = 68.0

    # Red official header
    red_title = "墨转文档工程技术年度评估报告"
    y = _write_paragraph(
        p1, margin, y, content_w, red_title, f_hei, 22,
        color=(0.78, 0.08, 0.08), align="center", line_height=1.35,
    )
    text_segments.append(red_title)
    anchors.append(red_title)

    subtitle = "文号：墨研字〔2026〕18号    签发日期：2026年11月"
    y = _write_paragraph(
        p1, margin, y + 4, content_w, subtitle, f_fang, 10.5,
        color=(0.35, 0.35, 0.35), align="center", line_height=1.4,
    )
    text_segments.append(subtitle)

    # Red horizontal divider
    p1.draw_line((margin, y + 4), (595 - margin, y + 4), color=(0.78, 0.08, 0.08), width=1.8)
    y += 28.0

    h1 = "一、总体建设目标与架构演进"
    y = _write_paragraph(p1, margin, y, content_w, h1, f_bold, 14, color=(0.1, 0.22, 0.45))
    text_segments.append(h1)
    anchors.append(h1)

    p1_body1 = (
        "面向中文办公公文、学术论文与财务报表等复杂版面文档，墨转 PDF（InkFlow PDF V1.0）"
        "构建了全离线双模式转换引擎。系统采用进程隔离架构与统一 OOXML 合规清洗层，"
        "在保证文档在 Microsoft Word 2016 及以上版本零报错打开的同时，显著提升了中文排版还原度。"
    )
    y = _write_paragraph(p1, margin, y + 4, content_w, p1_body1, f_yahei, 10.5, first_indent=21.0)
    text_segments.append(p1_body1)
    anchors.append("构建了全离线双模式转换引擎")

    h1_1 = "（一）核心技术指标与中英混排能力"
    y = _write_paragraph(p1, margin, y + 10, content_w, h1_1, f_bold, 12, color=(0.12, 0.12, 0.12))
    text_segments.append(h1_1)
    anchors.append(h1_1)

    p1_body2 = (
        "引擎全面兼容 Python 3.15 与 ISO/IEC 29500 OOXML 规范。在默认 Flowing 模式下，"
        "原生页面转换中位耗时不超过 0.50 秒/页，支持 A4、A3 横竖混排分节与 98.0% 以上字符保真率。"
    )
    y = _write_paragraph(p1, margin, y + 4, content_w, p1_body2, f_yahei, 10.5, first_indent=21.0)
    text_segments.append(p1_body2)

    # Colored accent + italic English note
    italic_line = "Technical Benchmark Note: Zero-crash OPC compliance & CJK w:eastAsia enforcement."
    y = _write_paragraph(
        p1, margin, y + 6, content_w, italic_line, f_italic, 10.5, color=(0.12, 0.34, 0.68),
    )
    text_segments.append(italic_line)
    anchors.append("Zero-crash OPC compliance")

    # Numbered list
    list_items = [
        "1. 字体映射策略：强制同步写入 w:ascii、w:hAnsi、w:eastAsia 与 w:cs 属性。",
        "2. 假空格抑制：基于字宽比消除连续汉字间异常单空格，同时保留英文词间空格。",
        "3. 边界硬拦截：页面尺寸严格钳位至 144 至 31680 twips，表格列数严控不超过 63 列。",
    ]
    y += 8
    for item in list_items:
        y = _write_paragraph(p1, margin + 12, y, content_w - 12, item, f_fang, 10.5)
        text_segments.append(item)

    # ---- Page 2 ----
    p2 = doc.new_page(width=595, height=842)
    y = 72.0

    h2 = "二、CJK 扩展 B 区生僻字与特殊字符兼容验证"
    y = _write_paragraph(p2, margin, y, content_w, h2, f_bold, 14, color=(0.1, 0.22, 0.45))
    text_segments.append(h2)
    anchors.append(h2)

    p2_intro = (
        "中文政务档案、户籍姓名与古籍数字化场景常出现 Unicode 辅助平面（CJK Extension B）生僻字。"
        "以下测试行使用系统内置 SimSun-ExtB 字体嵌入真实字形与标准 UTF-16BE ToUnicode 编码表："
    )
    y = _write_paragraph(p2, margin, y + 6, content_w, p2_intro, f_yahei, 10.5, first_indent=21.0)
    text_segments.append(p2_intro)

    # Rare Ext-B characters rendered cleanly inline via TextWriter (mixing main font + simsunb)
    has_extb = bool(f_extb.has_glyph(ord("𠮷")) > 0 and f_extb.has_glyph(ord("𠀀")) > 0)
    y += 10
    tw_rare = fitz.TextWriter(p2.rect)
    cx = margin + 16.0
    if has_extb:
        parts = [
            ("生僻字专项核验：姓氏字符「", f_yahei),
            ("𠮷", f_extb),
            ("」田先生，以及扩展区古字「", f_yahei),
            ("𠀀", f_extb),
            ("」字样均须 100% 完整保留。", f_yahei),
        ]
    else:
        parts = [
            ("生僻字专项核验：当前精简环境未预装扩展B字库，保留常规中文正文核验。", f_yahei),
        ]
    for seg_txt, seg_font in parts:
        tw_rare.append((cx, y), seg_txt, font=seg_font, fontsize=11.5)
        cx += seg_font.text_length(seg_txt, fontsize=11.5)
    tw_rare.write_text(p2, color=(0.55, 0.08, 0.08))
    rare_sentence = "".join(s for s, _ in parts)
    text_segments.append(rare_sentence)
    anchors.append("生僻字专项核验")
    y += 28.0

    h3 = "三、验收结论与发布建议"
    y = _write_paragraph(p2, margin, y + 8, content_w, h3, f_bold, 14, color=(0.1, 0.22, 0.45))
    text_segments.append(h3)
    anchors.append(h3)

    p2_outro = (
        "综合离线基准测试与静态 OOXML 校验结果，本版本已完成核心渲染、中文排印与异常容错闭环。"
        "建议按语义化版本标准发布 V1.0 便携版，并在后续迭代中持续扩充行业样本集。"
    )
    y = _write_paragraph(p2, margin, y + 6, content_w, p2_outro, f_yahei, 10.5, first_indent=21.0)
    text_segments.append(p2_outro)
    anchors.append("建议按语义化版本标准发布")

    # Subset fonts first, then patch SimSun-ExtB ToUnicode CMap for UTF-16BE surrogate pairs!
    doc.subset_fonts()
    if has_extb:
        _patch_extb_tounicode_cmap(doc, f_extb, ["𠮷", "𠀀"])

    _save_pdf_subset(doc, pdf_path, subset=False)
    doc.close()

    return {
        "id": "T01",
        "filename": filename,
        "category": "core",
        "description": "中文公文/报告（多级标题、粗斜体、着色、中英混排、CJK Ext-B 生僻字 𠮷/𠀀）",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 2,
        "expected_page_types": ["native", "native"],
        "expected_text": "\n".join(text_segments),
        "anchor_sentences": anchors,
        "extb_font_available": has_extb,
        "rare_chars": ["𠮷", "𠀀"] if has_extb else [],
        "min_cer_similarity": 0.98,
        "min_reading_order_lis": 0.95,
        "max_garbled_ratio": 0.0,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.01,
        "forbidden_tokens": [],
    }


def generate_t02_two_column(out_dir: Path) -> dict[str, Any]:
    """T02: Dual-column academic paper with full-width header/abstract, clear gutter, footnote."""
    filename = "T02_two_column.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_hei = get_fitz_font("simhei")
    f_yahei = get_fitz_font("yahei")
    f_bold = get_fitz_font("yahei_bold")
    f_latin = get_fitz_font("latin")

    margin_x = 48.0
    gutter = 31.0
    col_w = (595.0 - 2 * margin_x - gutter) / 2.0  # 234pt each
    left_x = margin_x
    right_x = margin_x + col_w + gutter
    full_w = 595.0 - 2 * margin_x

    ordered_texts: list[str] = []
    anchors: list[str] = []

    def add_seg(text: str, anchor: str | None = None) -> None:
        ordered_texts.append(text)
        if anchor:
            anchors.append(anchor)

    # ---- Page 1 ----
    p1 = doc.new_page(width=595, height=842)
    y = 58.0

    title = "面向多栏学术文献的版面阅读序重建算法研究"
    y = _write_paragraph(p1, margin_x, y, full_w, title, f_hei, 17, align="center")
    add_seg(title, "面向多栏学术文献的版面阅读序重建算法研究")

    authors = "林清扬，陈致远（智能文档工程实验室，北京 100084）"
    y = _write_paragraph(p1, margin_x, y + 4, full_w, authors, f_yahei, 9.5, align="center", color=(0.3, 0.3, 0.3))
    add_seg(authors, "林清扬，陈致远")

    abstract = (
        "摘要：双栏学术论文普遍存在通栏标题、双栏正文与跨栏图表交错排布的特征。"
        "若转换引擎仅按文本基线纵坐标排序，极易引发左右栏逐行串读。本文提出基于水平投影栏沟检测的"
        "分层 XY-Cut 阅读序重建方法，确保阅读序最长递增子序列比例稳定超过 0.95。"
    )
    y = _write_paragraph(p1, margin_x + 12, y + 8, full_w - 24, abstract, f_yahei, 9.5, line_height=1.45)
    add_seg(abstract, "本文提出基于水平投影栏沟检测的分层")

    y += 8.0
    p1.draw_line((margin_x, y), (595 - margin_x, y), color=(0.6, 0.6, 0.6), width=0.8)
    col_top_y = y + 20.0

    # P1 Left Column (anchors 4..7)
    ly = col_top_y
    l_sec1 = "1 引言与问题定义"
    ly = _write_paragraph(p1, left_x, ly, col_w, l_sec1, f_bold, 11.5)
    add_seg(l_sec1, "1 引言与问题定义")

    l_p1 = (
        "在学术出版物数字化过程中，双栏排版能够有效缩短单行视距，但在 PDF 转 Word 时却构成严峻挑战。"
        "左侧栏第一段指出，传统流式抽取工具常常把同一水平高度的左右两栏拼成一行。"
    )
    ly = _write_paragraph(p1, left_x, ly + 4, col_w, l_p1, f_yahei, 9.5, first_indent=18.0)
    add_seg(l_p1, "左侧栏第一段指出，传统流式抽取工具")

    l_p2 = (
        "左侧栏第二段进一步分析了跨栏标题与两栏分界线的几何特征。"
        "当页面中部存在宽度超过 24pt 的连续垂直空白通道时，系统即可高置信度判定双栏区域边界。"
    )
    ly = _write_paragraph(p1, left_x, ly + 8, col_w, l_p2, f_yahei, 9.5, first_indent=18.0)
    add_seg(l_p2, "左侧栏第二段进一步分析了跨栏标题")

    l_p3 = (
        "左侧栏第三段总结了段落连贯性判定规则：同一栏内行距稳定且左缩进一致的文本行应合并为完整段落，"
        "避免在 Word 中出现每行强制回车的碎片化排版问题。"
    )
    ly = _write_paragraph(p1, left_x, ly + 8, col_w, l_p3, f_yahei, 9.5, first_indent=18.0)
    add_seg(l_p3, "左侧栏第三段总结了段落连贯性判定规则")

    # P1 Right Column (anchors 8..11)
    ry = col_top_y
    r_sec2 = "2 栏沟切分与阅读序建模"
    ry = _write_paragraph(p1, right_x, ry, col_w, r_sec2, f_bold, 11.5)
    add_seg(r_sec2, "2 栏沟切分与阅读序建模")

    r_p1 = (
        "右侧栏第一段介绍自顶向下的递归切分流程：先沿水平投影谷值分离通栏区块与多栏区块，"
        "再在多栏区块内部沿垂直栏沟切分为左栏和右栏子树。"
    )
    ry = _write_paragraph(p1, right_x, ry + 4, col_w, r_p1, f_yahei, 9.5, first_indent=18.0)
    add_seg(r_p1, "右侧栏第一段介绍自顶向下的递归切分流程")

    r_p2 = (
        "右侧栏第二段验证了中英文混排场景下的字符聚类稳定性。"
        "通过将相邻字符的外接矩形按字号比例动态扩展，算法能够准确衔接中文正文与英文公式符号。"
    )
    ry = _write_paragraph(p1, right_x, ry + 8, col_w, r_p2, f_yahei, 9.5, first_indent=18.0)
    add_seg(r_p2, "右侧栏第二段验证了中英文混排场景")

    r_p3 = (
        "右侧栏第三段给出了复杂度评估：对于每页约 2000 字符的典型双栏论文，"
        "投影切分与拓扑排序总耗时不超过 12 毫秒，完全满足桌面实时转换需求。"
    )
    ry = _write_paragraph(p1, right_x, ry + 8, col_w, r_p3, f_yahei, 9.5, first_indent=18.0)
    add_seg(r_p3, "右侧栏第三段给出了复杂度评估")

    # ---- Page 2: full-width figure + two columns + bottom footnote ----
    p2 = doc.new_page(width=595, height=842)
    y2 = 58.0

    # Full-width embedded chart banner
    chart_bytes = _make_srgb_png(500, 150)
    p2.insert_image(fitz.Rect(margin_x + 40, y2, 595 - margin_x - 40, y2 + 125), stream=chart_bytes)
    y2 += 138.0

    fig_cap = "图 1 双栏文档版面重建算法与基线方法阅读序准确率对比"
    y2 = _write_paragraph(p2, margin_x, y2, full_w, fig_cap, f_bold, 9.5, align="center")
    add_seg(fig_cap, "图 1 双栏文档版面重建算法与基线方法")

    col2_top = y2 + 18.0
    ly2 = col2_top
    p2_l1 = (
        "3 实验结果分析。第二页左栏第一段展示了在 12 组离线基准样本上的评测表现，"
        "严格多栏模式下阅读顺序保真度达到 0.99，显著优于未启用栏沟切分的对照组。"
    )
    ly2 = _write_paragraph(p2, left_x, ly2, col_w, p2_l1, f_yahei, 9.5, first_indent=18.0)
    add_seg(p2_l1, "第二页左栏第一段展示了在")

    p2_l2 = (
        "第二页左栏第二段对比了跨栏图表上下方的段落衔接效果，"
        "实验表明通栏图注能够正确插入两段多栏正文之间而不会漂移到页尾。"
    )
    ly2 = _write_paragraph(p2, left_x, ly2 + 8, col_w, p2_l2, f_yahei, 9.5, first_indent=18.0)
    add_seg(p2_l2, "第二页左栏第二段对比了跨栏图表")

    ry2 = col2_top
    p2_r1 = (
        "4 结论与展望。第二页右栏第一段总结了本研究的工程价值："
        "轻量纯几何方法无需重型深度学习模型即可在离线桌面端实现高精度双栏还原。"
    )
    ry2 = _write_paragraph(p2, right_x, ry2, col_w, p2_r1, f_yahei, 9.5, first_indent=18.0)
    add_seg(p2_r1, "第二页右栏第一段总结了本研究的工程价值")

    p2_r2 = (
        "第二页右栏第二段指出未来将把该算法推广至三栏报刊及含侧边批注栏的出版物场景。"
    )
    ry2 = _write_paragraph(p2, right_x, ry2 + 8, col_w, p2_r2, f_yahei, 9.5, first_indent=18.0)
    add_seg(p2_r2, "第二页右栏第二段指出未来将把该算法")

    # Bottom footnote
    fn_y = 755.0
    p2.draw_line((margin_x, fn_y - 10), (margin_x + 180, fn_y - 10), color=(0.4, 0.4, 0.4), width=0.7)
    footnote = "脚注 1：本测试论文为离线自动化评测基准 T02 程序化生成，不含第三方版权内容。"
    _write_paragraph(p2, margin_x, fn_y, full_w, footnote, f_yahei, 8.5, color=(0.3, 0.3, 0.3))
    add_seg(footnote, "脚注 1：本测试论文为离线自动化评测基准")

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T02",
        "filename": filename,
        "category": "core",
        "description": "双栏学术论文（通栏标题+摘要+清晰双栏正文+跨栏图表+脚注+有序锚点句）",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 2,
        "expected_page_types": ["native", "native"],
        "recommended_preset": "academic",
        "expected_text": "\n".join(ordered_texts),
        "anchor_sentences": anchors,
        "min_cer_similarity": 0.95,
        "min_reading_order_lis": 0.95,
        "max_garbled_ratio": 0.0,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.01,
        "forbidden_tokens": [],
    }


def _draw_cell_text(
    page: fitz.Page,
    rect: fitz.Rect,
    text: str,
    font: fitz.Font,
    fontsize: float,
    *,
    align: str = "left",
    color: tuple[float, float, float] = (0.08, 0.08, 0.08),
    pad_x: float = 5.0,
    pad_y: float = 4.0,
) -> None:
    """Draw single- or multi-line wrapped text cleanly inside a table cell rectangle."""
    avail_w = max(10.0, rect.width - 2 * pad_x)
    lines = _wrap_text(text, font, fontsize, avail_w)
    line_h = fontsize * 1.32
    total_h = len(lines) * line_h
    start_y = rect.y0 + max(pad_y + fontsize * 0.85, (rect.height - total_h) / 2.0 + fontsize * 0.82)
    tw = fitz.TextWriter(page.rect)
    for idx, line in enumerate(lines):
        if not line:
            continue
        lw = font.text_length(line, fontsize=fontsize)
        if align == "center":
            tx = rect.x0 + max(pad_x, (rect.width - lw) / 2.0)
        elif align == "right":
            tx = rect.x1 - pad_x - lw
        else:
            tx = rect.x0 + pad_x
        ty = start_y + idx * line_h
        if ty <= rect.y1 - 1.5:
            tw.append((tx, ty), line, font=font, fontsize=fontsize)
    tw.write_text(page, color=color)


def generate_t03_tables(out_dir: Path) -> dict[str, Any]:
    """T03: 4 complex table types:
    1) Bordered merged-cell table (colspan + rowspan)
    2) Academic three-line table (no vertical borders)
    3) Multi-line cell text table
    4) Cross-page continuous same-column-width table with repeating header (P2 -> P3)
    """
    filename = "T03_tables.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")

    margin = 48.0
    full_w = 595.0 - 2 * margin
    all_texts: list[str] = []
    tables_manifest: list[dict[str, Any]] = []

    # ---- Page 1: Table 1 (Merged Grid) + Table 2 (Three-Line) ----
    p1 = doc.new_page(width=595, height=842)
    y = 56.0
    t1_title = "表 1 含水平合并与垂直合并单元格的有框线综合统计表"
    y = _write_paragraph(p1, margin, y, full_w, t1_title, f_bold, 11.5)
    all_texts.append(t1_title)
    y += 6.0

    # Table 1 geometry: 5 rows x 4 cols
    # Row 0: [业务域 | 季度核心指标 (colspan=2) | 负责人]
    # Row 1: [业务域(sub)/项目 | 第一季度 | 第二季度 | 备注]
    # Actually make rowspan clearly on Col 0 across rows 2-3 (rowspan=2) AND colspan on Row 0 cols 1-2!
    t1_xs = [48.0, 150.0, 290.0, 420.0, 547.0]
    t1_rh = [28.0, 26.0, 26.0, 26.0, 26.0]
    t1_ys = [y]
    for h in t1_rh:
        t1_ys.append(t1_ys[-1] + h)

    # Header shading
    p1.draw_rect(fitz.Rect(t1_xs[0], t1_ys[0], t1_xs[4], t1_ys[2]), fill=(0.93, 0.95, 0.99), width=0)

    # Draw outer & internal borders skipping merged internal edges
    # Horizontal lines
    for r in range(6):
        if r == 1:
            # Col 0 is merged vertically across rows 0-1 (rowspan=2), Col 3 merged rows 0-1
            p1.draw_line((t1_xs[1], t1_ys[r]), (t1_xs[3], t1_ys[r]), color=(0.15, 0.15, 0.15), width=0.8)
        elif r == 3:
            # Col 0 merged vertically across rows 2-3 (rowspan=2)
            p1.draw_line((t1_xs[1], t1_ys[r]), (t1_xs[4], t1_ys[r]), color=(0.15, 0.15, 0.15), width=0.8)
        else:
            p1.draw_line((t1_xs[0], t1_ys[r]), (t1_xs[4], t1_ys[r]), color=(0.15, 0.15, 0.15), width=0.8)
    # Vertical lines
    for c in range(5):
        if c == 2:
            # Col 1-2 merged horizontally in row 0 (colspan=2)
            p1.draw_line((t1_xs[c], t1_ys[1]), (t1_xs[c], t1_ys[5]), color=(0.15, 0.15, 0.15), width=0.8)
        else:
            p1.draw_line((t1_xs[c], t1_ys[0]), (t1_xs[c], t1_ys[5]), color=(0.15, 0.15, 0.15), width=0.8)

    t1_cells = [
        (fitz.Rect(t1_xs[0], t1_ys[0], t1_xs[1], t1_ys[2]), "业务分类", f_bold, "center"),
        (fitz.Rect(t1_xs[1], t1_ys[0], t1_xs[3], t1_ys[1]), "半年度核心吞吐指标", f_bold, "center"),
        (fitz.Rect(t1_xs[3], t1_ys[0], t1_xs[4], t1_ys[2]), "验收评级", f_bold, "center"),
        (fitz.Rect(t1_xs[1], t1_ys[1], t1_xs[2], t1_ys[2]), "Q1实测值", f_bold, "center"),
        (fitz.Rect(t1_xs[2], t1_ys[1], t1_xs[3], t1_ys[2]), "Q2实测值", f_bold, "center"),
        (fitz.Rect(t1_xs[0], t1_ys[2], t1_xs[1], t1_ys[4]), "原生引擎", f_bold, "center"),
        (fitz.Rect(t1_xs[1], t1_ys[2], t1_xs[2], t1_ys[3]), "流式 98.6%", f_yahei, "center"),
        (fitz.Rect(t1_xs[2], t1_ys[2], t1_xs[3], t1_ys[3]), "流式 99.1%", f_yahei, "center"),
        (fitz.Rect(t1_xs[3], t1_ys[2], t1_xs[4], t1_ys[3]), "A+ 达标", f_yahei, "center"),
        (fitz.Rect(t1_xs[1], t1_ys[3], t1_xs[2], t1_ys[4]), "精确 97.4%", f_yahei, "center"),
        (fitz.Rect(t1_xs[2], t1_ys[3], t1_xs[3], t1_ys[4]), "精确 98.2%", f_yahei, "center"),
        (fitz.Rect(t1_xs[3], t1_ys[3], t1_xs[4], t1_ys[4]), "A 达标", f_yahei, "center"),
        (fitz.Rect(t1_xs[0], t1_ys[4], t1_xs[1], t1_ys[5]), "扫描OCR", f_bold, "center"),
        (fitz.Rect(t1_xs[1], t1_ys[4], t1_xs[2], t1_ys[5]), "识别 92.8%", f_yahei, "center"),
        (fitz.Rect(t1_xs[2], t1_ys[4], t1_xs[3], t1_ys[5]), "识别 94.5%", f_yahei, "center"),
        (fitz.Rect(t1_xs[3], t1_ys[4], t1_xs[4], t1_ys[5]), "B+ 达标", f_yahei, "center"),
    ]
    t1_anchors: list[str] = []
    for rect, txt, fnt, al in t1_cells:
        _draw_cell_text(p1, rect, txt, fnt, 9.5, align=al)
        all_texts.append(txt)
        t1_anchors.append(txt)
    tables_manifest.append({
        "name": "T03_table1_merged",
        "kind": "bordered_merged",
        "rows": 5,
        "cols": 4,
        "has_grid_span": True,
        "has_v_merge": True,
        "anchor_cells": t1_anchors,
    })

    # ---- Table 2: Academic Three-Line Table on Page 1 ----
    y = t1_ys[-1] + 42.0
    t2_title = "表 2 学术三线表（无竖线，仅顶线、表头底线与底线）"
    y = _write_paragraph(p1, margin, y, full_w, t2_title, f_bold, 11.5)
    all_texts.append(t2_title)
    y += 8.0

    t2_xs = [48.0, 175.0, 305.0, 430.0, 547.0]
    t2_rows = [
        ["实验模型", "中文准确率", "阅读序得分", "中位耗时"],
        ["基线转换器", "91.2%", "0.78", "0.82s"],
        ["规则流式版", "96.8%", "0.94", "0.41s"],
        ["墨转增强版", "98.9%", "0.99", "0.29s"],
        ["精确版面版", "98.5%", "0.98", "0.35s"],
    ]
    t2_rh = 27.0
    t2_top = y
    t2_hdr_bottom = y + t2_rh
    t2_bottom = y + t2_rh * len(t2_rows)

    # Classic academic 3 horizontal rules only!
    p1.draw_line((t2_xs[0], t2_top), (t2_xs[-1], t2_top), color=(0.05, 0.05, 0.05), width=1.6)
    p1.draw_line((t2_xs[0], t2_hdr_bottom), (t2_xs[-1], t2_hdr_bottom), color=(0.05, 0.05, 0.05), width=0.8)
    p1.draw_line((t2_xs[0], t2_bottom), (t2_xs[-1], t2_bottom), color=(0.05, 0.05, 0.05), width=1.6)

    t2_anchors: list[str] = []
    for r_idx, row in enumerate(t2_rows):
        ry0 = t2_top + r_idx * t2_rh
        ry1 = ry0 + t2_rh
        for c_idx, val in enumerate(row):
            rect = fitz.Rect(t2_xs[c_idx], ry0, t2_xs[c_idx + 1], ry1)
            fnt = f_bold if r_idx == 0 else f_yahei
            al = "left" if c_idx == 0 else "center"
            _draw_cell_text(p1, rect, val, fnt, 9.5, align=al)
            all_texts.append(val)
            t2_anchors.append(val)
    tables_manifest.append({
        "name": "T03_table2_three_line",
        "kind": "three_line",
        "rows": len(t2_rows),
        "cols": 4,
        "has_grid_span": False,
        "has_v_merge": False,
        "anchor_cells": t2_anchors,
    })

    # ---- Page 2: Table 3 (Multi-line wrapped cell text) + Table 4 Part 1 (Cross-page) ----
    p2 = doc.new_page(width=595, height=842)
    y = 54.0
    t3_title = "表 3 多行嵌套文本说明表"
    y = _write_paragraph(p2, margin, y, full_w, t3_title, f_bold, 11.5)
    all_texts.append(t3_title)
    y += 6.0

    t3_xs = [48.0, 155.0, 395.0, 547.0]
    t3_rows = [
        ("模块编号", "功能职责与多行详细说明", "合规要求"),
        (
            "MOD-01\n预检网关",
            "负责逐页判定扫描页、隐形文本层与缺失编码表字体。\n输出结构化 PageAnalysis 供后续路由决策。",
            "分类准确率 100%\n零崩溃隔离",
        ),
        (
            "MOD-02\n表格增强",
            "融合有线格子与无框线三线表列投影检测。\n自动合并跨页同列宽连续表格并保留表头。",
            "锚点命中 >= 95%\n单表 <= 63 列",
        ),
        (
            "MOD-03\n合规清洗",
            "统一清理 XML 1.0 非法控制符与孤立代理项。\n强制补齐东亚字体与全局唯一 docPr 编号。",
            "Layer 1 零容忍\n100% 校验通过",
        ),
    ]
    t3_heights = [26.0, 58.0, 58.0, 58.0]
    t3_ys = [y]
    for h in t3_heights:
        t3_ys.append(t3_ys[-1] + h)
    p2.draw_rect(fitz.Rect(t3_xs[0], t3_ys[0], t3_xs[-1], t3_ys[1]), fill=(0.94, 0.96, 0.94), width=0)
    for ry in t3_ys:
        p2.draw_line((t3_xs[0], ry), (t3_xs[-1], ry), color=(0.2, 0.2, 0.2), width=0.8)
    for cx in t3_xs:
        p2.draw_line((cx, t3_ys[0]), (cx, t3_ys[-1]), color=(0.2, 0.2, 0.2), width=0.8)

    t3_anchors: list[str] = []
    for r_idx, row in enumerate(t3_rows):
        for c_idx, val in enumerate(row):
            rect = fitz.Rect(t3_xs[c_idx], t3_ys[r_idx], t3_xs[c_idx + 1], t3_ys[r_idx + 1])
            fnt = f_bold if r_idx == 0 else f_yahei
            al = "center" if (r_idx == 0 or c_idx == 0) else "left"
            _draw_cell_text(p2, rect, val, fnt, 9.0, align=al)
            flat = val.replace("\n", "")
            all_texts.append(flat)
            if r_idx == 0 or c_idx in (0, 2):
                t3_anchors.append(val.split("\n")[0])
    tables_manifest.append({
        "name": "T03_table3_multiline",
        "kind": "multiline_cells",
        "rows": len(t3_rows),
        "cols": 3,
        "has_grid_span": False,
        "has_v_merge": False,
        "anchor_cells": t3_anchors,
    })

    # ---- Table 4: Cross-page continuous same-column-width table (P2 bottom -> P3 top) ----
    y = t3_ys[-1] + 50.0
    t4_title = "表 4 跨页连续同列宽验收清单（第 2 页至第 3 页）"
    y = _write_paragraph(p2, margin, y, full_w, t4_title, f_bold, 11.5)
    all_texts.append(t4_title)
    y += 8.0

    t4_xs = [48.0, 120.0, 270.0, 420.0, 547.0]
    t4_header = ["序号", "检验项目", "预期阈值", "归属阶段"]
    t4_data_p2 = [
        ["CP-01", "OPC压缩包结构校验", "100% 完整", "Layer 1"],
        ["CP-02", "XML控制符零残留", "0 个违规", "Layer 1"],
        ["CP-03", "页面尺寸硬限钳位", "144-31680 twips", "Layer 1"],
        ["CP-04", "单表列数上限校验", "<= 63 列", "Layer 1"],
        ["CP-05", "单元格尾段合规性", "必含 w:p", "Layer 1"],
        ["CP-06", "图形编号全文唯一", "正整数唯一", "Layer 1"],
        ["CP-07", "关系索引无悬空引用", "0 个悬空", "Layer 1"],
        ["CP-08", "图片色彩非CMYK校验", "全转 sRGB", "Layer 1"],
        ["CP-09", "中文公文字符保真度", ">= 98.0%", "Layer 2"],
        ["CP-10", "双栏阅读顺序LIS值", ">= 0.95", "Layer 2"],
    ]
    t4_data_p3 = [
        ["CP-11", "生僻字扩展B保留率", "100% 命中", "Layer 2"],
        ["CP-12", "东亚字体显式覆盖率", ">= 95.0%", "Layer 2"],
        ["CP-13", "连续汉字假空格抑制", "< 1.0%", "Layer 2"],
        ["CP-14", "水印文本残留检测", "0 次出现", "Layer 2"],
        ["CP-15", "裁切区外陷阱词隔离", "0 次泄露", "Layer 2"],
        ["CP-16", "跨页表格行完整衔接", "16 行完整", "Layer 3"],
    ]

    def _draw_simple_grid(
        pg: fitz.Page, start_y: float, rows_data: list[list[str]], has_hdr: bool = True
    ) -> float:
        rh = 36.0
        ys = [start_y + i * rh for i in range(len(rows_data) + 1)]
        if has_hdr:
            pg.draw_rect(fitz.Rect(t4_xs[0], ys[0], t4_xs[-1], ys[1]), fill=(0.92, 0.94, 0.98), width=0)
        for ry in ys:
            pg.draw_line((t4_xs[0], ry), (t4_xs[-1], ry), color=(0.15, 0.15, 0.15), width=0.8)
        for cx in t4_xs:
            pg.draw_line((cx, ys[0]), (cx, ys[-1]), color=(0.15, 0.15, 0.15), width=0.8)
        for r_i, row in enumerate(rows_data):
            for c_i, val in enumerate(row):
                rect = fitz.Rect(t4_xs[c_i], ys[r_i], t4_xs[c_i + 1], ys[r_i + 1])
                fnt = f_bold if (has_hdr and r_i == 0) else f_yahei
                al = "center" if c_i in (0, 3) else "left"
                _draw_cell_text(pg, rect, val, fnt, 9.2, align=al)
        return ys[-1]

    # Put Table 4 Part 1 extending down near bottom of Page 2
    _draw_simple_grid(p2, y, [t4_header] + t4_data_p2, has_hdr=True)

    # Page 3: Table 4 Part 2 starting right at top of Page 3 with identical column boundaries + repeating header!
    p3 = doc.new_page(width=595, height=842)
    _draw_simple_grid(p3, 52.0, [t4_header] + t4_data_p3, has_hdr=True)

    t4_anchors: list[str] = list(t4_header)
    all_texts.extend(t4_header)
    for row in t4_data_p2 + t4_data_p3:
        all_texts.extend(row)
        t4_anchors.append(row[0])
        t4_anchors.append(row[1])

    tables_manifest.append({
        "name": "T03_table4_cross_page",
        "kind": "cross_page",
        "rows": 1 + len(t4_data_p2) + len(t4_data_p3),
        "cols": 4,
        "has_grid_span": False,
        "has_v_merge": False,
        "anchor_cells": t4_anchors,
    })

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T03",
        "filename": filename,
        "category": "core",
        "description": "4类复杂表格（有框线合并单元格、学术三线表、多行嵌套文本表、跨页连续同列宽表）",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 3,
        "expected_page_types": ["native", "native", "native"],
        "recommended_preset": "table",
        "expected_text": "\n".join(all_texts),
        "anchor_sentences": [t1_title, t2_title, t3_title, t4_title, "CP-01", "CP-10", "CP-16"],
        "expected_logical_tables": 4,
        "expected_unmerged_tables": 5,
        "accept_table_counts": [4, 5],
        "require_grid_span": True,
        "require_v_merge": True,
        "tables": tables_manifest,
        "min_cer_similarity": 0.95,
        "min_table_anchor_hit_rate": 0.95,
        "max_garbled_ratio": 0.0,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.01,
        "forbidden_tokens": [],
    }


def generate_t04_images_vectors(out_dir: Path) -> dict[str, Any]:
    """T04: sRGB PNG + RGBA Alpha/SMask PNG + CMYK JPEG + 5100 dense vector paths page."""
    filename = "T04_images_vectors.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")
    margin = 52.0
    full_w = 595.0 - 2 * margin
    texts: list[str] = []

    # ---- Page 1: 3 image types ----
    p1 = doc.new_page(width=595, height=842)
    y = 56.0
    h1 = "多媒体图像色彩空间与透明蒙版兼容测试"
    y = _write_paragraph(p1, margin, y, full_w, h1, f_bold, 15)
    texts.append(h1)

    intro = "本页包含三类典型 PDF 图像：标准 sRGB 图像、带 Alpha 透明通道（SMask）图像及 CMYK 印刷图像。"
    y = _write_paragraph(p1, margin, y + 6, full_w, intro, f_yahei, 10.5)
    texts.append(intro)

    # 1. sRGB PNG (aspect ratio 1.50 -> 240x160 pt)
    srgb_bytes = _make_srgb_png(360, 240)
    r1 = fitz.Rect(margin, y + 10, margin + 240, y + 170)
    p1.insert_image(r1, stream=srgb_bytes)
    cap1 = "图 1：标准 sRGB PNG 图像（宽高比 1.50）"
    _write_paragraph(p1, margin, r1.y1 + 14, 240, cap1, f_yahei, 9.5)
    texts.append(cap1)

    # 2. RGBA Alpha / SMask PNG (aspect ratio 1.00 -> 160x160 pt)
    rgba_bytes = _make_rgba_transparent_png(300, 300)
    r2 = fitz.Rect(margin + 280, y + 10, margin + 440, y + 170)
    p1.insert_image(r2, stream=rgba_bytes)
    cap2 = "图 2：透明通道 SMask PNG（宽高比 1.00）"
    _write_paragraph(p1, margin + 280, r2.y1 + 14, 210, cap2, f_yahei, 9.5)
    texts.append(cap2)

    # 3. CMYK JPEG (aspect ratio 2.00 -> 360x180 pt)
    cmyk_bytes = _make_cmyk_jpeg(400, 200)
    r3 = fitz.Rect(margin, r1.y1 + 65, margin + 360, r1.y1 + 245)
    p1.insert_image(r3, stream=cmyk_bytes)
    cap3 = "图 3：CMYK 色彩空间 JPEG 图像（宽高比 2.00，输出须转为 sRGB 且不反相）"
    _write_paragraph(p1, margin, r3.y1 + 16, full_w, cap3, f_yahei, 9.5)
    texts.append(cap3)

    # ---- Page 2: 5100+ dense vector drawing paths ----
    p2 = doc.new_page(width=595, height=842)
    y2 = 56.0
    h2 = "高密度矢量图形区熔断与光栅化兜底测试"
    y2 = _write_paragraph(p2, margin, y2, full_w, h2, f_bold, 15)
    texts.append(h2)

    desc2 = "下方图形区域包含超过 5000 条独立矢量路径，模拟工程图纸与高频波形图，验证引擎熔断防卡死机制。"
    y2 = _write_paragraph(p2, margin, y2 + 6, full_w, desc2, f_yahei, 10.5)
    texts.append(desc2)

    # Bounded dense vector CAD/waveform zone: Rect(60, 140, 535, 560)
    vx0, vy0, vx1, vy1 = 60.0, 145.0, 535.0, 555.0
    shape = p2.new_shape()
    shape.draw_rect(fitz.Rect(vx0, vy0, vx1, vy1))
    shape.finish(color=(0.2, 0.2, 0.2), fill=(0.98, 0.99, 1.0), width=1.0)

    # Draw 5100 individual finished vector strokes so len(page.get_drawings()) > 5000!
    rng = random.Random(202604)
    # 50x50 fine mesh (2500 horizontal micro-segments + 2600 waveform/diagonal segments = 5100+)
    cols, rows = 50, 50
    dx = (vx1 - vx0 - 20.0) / cols
    dy = (vy1 - vy0 - 20.0) / rows
    for r in range(rows):
        for c in range(cols):
            sx = vx0 + 10.0 + c * dx
            sy = vy0 + 10.0 + r * dy
            shape.draw_line((sx, sy), (sx + dx * 0.85, sy + dy * 0.85))
            shape.finish(color=(0.15, 0.35 + 0.4 * (r / rows), 0.78), width=0.45)
    # Plus 2600 dense waveform strokes
    cx_prev = vx0 + 10.0
    cy_prev = (vy0 + vy1) / 2.0
    for k in range(1, 2601):
        t = k / 2600.0
        nx = vx0 + 10.0 + t * (vx1 - vx0 - 20.0)
        ny = (vy0 + vy1) / 2.0 + math.sin(t * 95.0) * 120.0 * math.cos(t * 7.0) + rng.uniform(-3.0, 3.0)
        shape.draw_line((cx_prev, cy_prev), (nx, ny))
        shape.finish(color=(0.82, 0.18, 0.16), width=0.55)
        cx_prev, cy_prev = nx, ny
    shape.commit()

    cap_vec = "图 4：5100 条密集矢量线段区域（应触发矢量熔断光栅化嵌入，耗时受控）"
    _write_paragraph(p2, margin, vy1 + 22, full_w, cap_vec, f_yahei, 10.0)
    texts.append(cap_vec)

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T04",
        "filename": filename,
        "category": "core",
        "description": "sRGB PNG + Alpha/SMask PNG + CMYK JPEG + 单页 5100 条密集矢量路径图形区",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 2,
        "expected_page_types": ["native", "native"],
        "expected_text": "\n".join(texts),
        "anchor_sentences": [h1, cap1, cap2, cap3, h2, cap_vec],
        "expected_min_images": 3,
        "expected_images": [
            {"name": "srgb_png", "aspect_ratio": 1.50, "check_not_black": True},
            {"name": "rgba_smask_png", "aspect_ratio": 1.00, "check_not_black": True, "check_transparent_border": True},
            {"name": "cmyk_jpeg", "aspect_ratio": 2.00, "check_not_black": True},
        ],
        "dense_vector_page_index": 1,
        "dense_vector_min_drawings": 5000,
        "min_cer_similarity": 0.90,
        "max_garbled_ratio": 0.0,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.01,
        "forbidden_tokens": [],
    }


def generate_t05_mixed_geometry(out_dir: Path) -> dict[str, Any]:
    """T05: 5-page mixed geometry:
    P1: Portrait A4 (rot=0) -> PORTRAIT
    P2: Landscape A4 (rot=0) -> LANDSCAPE
    P3: Portrait A4 with CropBox < MediaBox + OUTSIDE_CROP_TRAP -> PORTRAIT
    P4: Portrait physical A4 with rotation=90 (visually Landscape) -> LANDSCAPE
    P5: Landscape physical A4 with rotation=270 (visually Portrait) -> PORTRAIT
    """
    filename = "T05_mixed_geometry.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")

    visible_texts: list[str] = []
    anchors: list[str] = []

    # ---- P1: Portrait A4 (595x842, rot=0) ----
    p1 = doc.new_page(width=595, height=842)
    t1a = "第一页：标准纵向 A4 页面几何校验"
    t1b = "本页物理尺寸为 595×842 点，旋转角度为 0 度，在 Word 中须对应纵向分节。"
    y = _write_paragraph(p1, 56, 72, 483, t1a, f_bold, 14)
    _write_paragraph(p1, 56, y + 10, 483, t1b, f_yahei, 11)
    visible_texts.extend([t1a, t1b])
    anchors.append(t1a)

    # ---- P2: Native Landscape A4 (842x595, rot=0) ----
    p2 = doc.new_page(width=842, height=595)
    t2a = "第二页：原生横向 A4 宽幅页面校验"
    t2b = "本页物理尺寸为 842×595 点，旋转角度为 0 度，转换后必须自动插入横向分节符并设置横向纸张。"
    y = _write_paragraph(p2, 60, 72, 720, t2a, f_bold, 14)
    _write_paragraph(p2, 60, y + 10, 720, t2b, f_yahei, 11)
    visible_texts.extend([t2a, t2b])
    anchors.append(t2a)

    # ---- P3: Portrait A4 with CropBox < MediaBox + OUTSIDE_CROP_TRAP ----
    p3 = doc.new_page(width=595, height=842)
    # Write traps strictly OUTSIDE CropBox(60, 95, 535, 745) BEFORE setting CropBox
    p3.insert_text((80, 35), "OUTSIDE_CROP_TRAP TOP_BLEED_DO_NOT_EXTRACT", fontsize=12, color=(0.8, 0.1, 0.1))
    p3.insert_text((80, 805), "OUTSIDE_CROP_TRAP BOTTOM_BLEED_DO_NOT_EXTRACT", fontsize=12, color=(0.8, 0.1, 0.1))
    # Write visible text strictly INSIDE CropBox(60, 95, 535, 745)
    t3a = "第三页：裁切框裁剪与出血区隔离校验"
    t3b = "本页设置了小于媒体框的裁切框，上下出血区域埋有陷阱字符串，最终 Word 文档不得出现任何陷阱文本。"
    y = _write_paragraph(p3, 85, 160, 420, t3a, f_bold, 14)
    _write_paragraph(p3, 85, y + 10, 420, t3b, f_yahei, 11)
    p3.set_cropbox(fitz.Rect(60, 95, 535, 745))
    visible_texts.extend([t3a, t3b])
    anchors.append(t3a)

    # ---- P4: Physical Portrait A4 + rotation=90 -> Visually Landscape (842x595) ----
    p4 = doc.new_page(width=595, height=842)
    p4.set_rotation(90)
    # In PyMuPDF, after set_rotation(90), page.rect is visually (0, 0, 842, 595)!
    # TextWriter(p4.rect) + write_text(p4) places upright visual text cleanly on the rotated page!
    t4a = "第四页：九十度旋转页面视觉正向校验"
    t4b = "本页原始页面带有 Rotate 90 属性，视觉呈现为横向宽幅版面，正文须保持正向可读且不发生重叠。"
    y = _write_paragraph(p4, 60, 80, 720, t4a, f_bold, 14)
    _write_paragraph(p4, 60, y + 10, 720, t4b, f_yahei, 11)
    visible_texts.extend([t4a, t4b])
    anchors.append(t4a)

    # ---- P5: Physical Landscape A4 + rotation=270 -> Visually Portrait (595x842) ----
    p5 = doc.new_page(width=842, height=595)
    p5.set_rotation(270)
    t5a = "第五页：二百七十度旋转回归纵向校验"
    t5b = "本页原始横向媒体框配合 Rotate 270 呈现为标准纵向页面，转换后应切回纵向分节并完整保留文字。"
    y = _write_paragraph(p5, 56, 80, 483, t5a, f_bold, 14)
    _write_paragraph(p5, 56, y + 10, 483, t5b, f_yahei, 11)
    visible_texts.extend([t5a, t5b])
    anchors.append(t5a)

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T05",
        "filename": filename,
        "category": "core",
        "description": "5页几何混排（纵向A4、横向A4、CropBox<MediaBox+OUTSIDE_CROP_TRAP、rotation=90、rotation=270）",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 5,
        "expected_page_types": ["native", "native", "native", "native", "native"],
        "expected_section_orientations": ["PORTRAIT", "LANDSCAPE", "PORTRAIT", "LANDSCAPE", "PORTRAIT"],
        "expected_text": "\n".join(visible_texts),
        "anchor_sentences": anchors,
        "forbidden_tokens": ["OUTSIDE_CROP_TRAP", "TOP_BLEED_DO_NOT_EXTRACT", "BOTTOM_BLEED_DO_NOT_EXTRACT"],
        "min_cer_similarity": 0.95,
        "max_garbled_ratio": 0.0,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.01,
    }


def generate_t06_watermark_hf(out_dir: Path) -> dict[str, Any]:
    """T06: 4-page doc with consistent header, incrementing page numbers, diagonal + tiled watermarks."""
    filename = "T06_watermark_hf.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")
    f_hei = get_fitz_font("simhei")

    header_text = "墨转PDF技术规范文档 · 内部评审版"
    wm_big = "内部机密水印 CONFIDENTIAL_WM"
    wm_tile = "禁止外传 DO_NOT_COPY"

    body_texts: list[str] = []
    anchors: list[str] = []

    page_paragraphs = [
        (
            "第一章 去水印非破坏性清洗原则",
            "在企业合同与内部评审文档中，页面背景往往叠加斜向大字水印与平铺防泄密水印。"
            "若直接对整页采用粗暴覆盖或删块策略，容易误删与水印坐标重叠的正文文字。"
            "墨转引擎通过词法级识别倾斜角度与低不透明度特征，精准剔除水印对象而不损伤正文。",
            "同时，连续多页顶部与底部固定位置的页眉和递增页码应当被剥离出正文流，"
            "并写入 Word 原生页眉页脚区域，确保正文段落跨页编辑自然流畅。",
        ),
        (
            "第二章 页眉页脚检测与域代码映射",
            "当文档页数不少于三页且顶部边缘重复出现一致文本时，预检模块将其标记为原生页眉候选。"
            "对于底部呈现递增自然数序列的页码标记，系统自动映射为 Word 原生 PAGE 域代码。",
            "在流式模式下，页眉页脚不会穿插打断正文段落；用户也可按需选择忽略页眉页脚以获取纯净文本。",
        ),
        (
            "第三章 平铺水印与透明度特征识别",
            "除了居中的 40 度大字斜向水印之外，部分办公系统还会生成九宫格平铺浅色水印。"
            "通过联合分析字体倾角、灰度亮度与跨页重复频次，三层过滤管线能够同步清除两类水印。",
            "本测试文档每一页均同时嵌入斜向主水印与平铺小水印，用来检验正文召回率与零残留门禁。",
        ),
        (
            "第四章 水印过滤与正文保真联合验收",
            "自动化验收脚本会严格校验本测试集转换后的正文文本相似度是否达到 98.0% 以上，"
            "并核查正文区域内是否完全清除了所有水印特征词，确保高召回与零污染同时成立。",
            "若出现任意一次水印残留或正文缺失，质量门禁将直接判定失败并回溯预处理模块定位根因。",
        ),
    ]

    num_pages = len(page_paragraphs)
    for idx, (heading, p_a, p_b) in enumerate(page_paragraphs, start=1):
        pg = doc.new_page(width=595, height=842)

        # 1. Diagonal large light-gray watermark (38 deg) & tiled 30 deg light watermarks FIRST (behind body)
        # Use insert_text with morph rotation matrix + light gray fill_opacity so PDF content stream has real rotation cm!
        _insert_page_font(pg, "wmzh", "simhei")
        center = fitz.Point(297.5, 421.0)
        pg.insert_text(
            fitz.Point(105, 435),
            wm_big,
            fontname="wmzh",
            fontsize=34,
            color=(0.82, 0.82, 0.82),
            fill_opacity=0.25,
            morph=(center, fitz.Matrix(38)),
        )
        # Tiled light-gray angled small watermarks (2x3 grid)
        for tx in (110, 340):
            for ty in (210, 440, 660):
                pivot = fitz.Point(tx + 60, ty)
                pg.insert_text(
                    fitz.Point(tx, ty),
                    wm_tile,
                    fontname="wmzh",
                    fontsize=14,
                    color=(0.85, 0.85, 0.85),
                    fill_opacity=0.22,
                    morph=(pivot, fitz.Matrix(28)),
                )

        # 2. Consistent Header (top 34pt)
        _write_paragraph(pg, 56, 36, 483, header_text, f_yahei, 9.0, color=(0.45, 0.45, 0.45), align="center")
        pg.draw_line((56, 48), (539, 48), color=(0.75, 0.75, 0.75), width=0.5)

        # 3. Clean Body Text
        y = 105.0
        y = _write_paragraph(pg, 56, y, 483, heading, f_bold, 14, color=(0.1, 0.18, 0.35))
        y = _write_paragraph(pg, 56, y + 10, 483, p_a, f_yahei, 11.0, first_indent=22.0, line_height=1.55)
        y = _write_paragraph(pg, 56, y + 12, 483, p_b, f_yahei, 11.0, first_indent=22.0, line_height=1.55)
        body_texts.extend([heading, p_a, p_b])
        anchors.append(heading)

        # 4. Incrementing Footer (bottom 806pt)
        pg.draw_line((56, 792), (539, 792), color=(0.75, 0.75, 0.75), width=0.5)
        footer_text = f"第 {idx} 页 / 共 {num_pages} 页"
        _write_paragraph(pg, 56, 808, 483, footer_text, f_yahei, 9.0, color=(0.45, 0.45, 0.45), align="center")

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T06",
        "filename": filename,
        "category": "core",
        "description": "4页含一致页眉+递增页码+38°斜向大字浅色水印+平铺浅色水印",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": num_pages,
        "expected_page_types": ["native"] * num_pages,
        "expected_text": "\n".join(body_texts),
        "anchor_sentences": anchors,
        "header_text": header_text,
        "footer_pattern": r"第\s*\d+\s*页",
        "forbidden_tokens": ["内部机密水印", "CONFIDENTIAL_WM", "禁止外传", "DO_NOT_COPY"],
        "min_cer_similarity": 0.98,
        "max_garbled_ratio": 0.0,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.01,
    }


def generate_t07_hybrid_scan(out_dir: Path) -> dict[str, Any]:
    """T07: 3-page hybrid PDF:
    P1: Pure image 2-degree tilted crisp Chinese scanned page (SCANNED)
    P2: Pure digital native text page (NATIVE)
    P3: Image background + Tr=3 invisible text layer (HYBRID_OCR)
    """
    filename = "T07_hybrid_scan.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")

    # ---- Page 1: SCANNED (pure image, 2 deg tilt, crisp black text) ----
    p1_title = "扫描件离线识别测试报告"
    p1_paras = [
        "本页为模拟扫描仪采集的纯图像页面，整体带有二度微倾斜角度与轻微纸张底纹。",
        "墨转桌面端内置离线识别引擎，能够在无网络环境下自动纠偏并还原可编辑中文段落。",
        "项目编号二零二六零七，验收标准要求中文识别字符相似度达到百分之九十以上。",
    ]
    p1_img = _render_scanned_page_image(p1_title, p1_paras, skew_deg=2.0, add_noise=True)
    p1 = doc.new_page(width=595, height=842)
    p1.insert_image(fitz.Rect(0, 0, 595, 842), stream=p1_img)
    p1_expected = "\n".join([p1_title] + p1_paras)

    # ---- Page 2: NATIVE ----
    p2 = doc.new_page(width=595, height=842)
    p2_h = "第二页：原生数字文本混合页校验"
    p2_b = (
        "与第一页的纯图扫描件不同，本页为标准原生数字文本页。逐页预检分类器必须准确将其归类为原生页，"
        "直接走高保真原生文本提取路径，避免无谓消耗离线识别算力。"
    )
    y = _write_paragraph(p2, 56, 76, 483, p2_h, f_bold, 14)
    _write_paragraph(p2, 56, y + 12, 483, p2_b, f_yahei, 11, first_indent=22.0)
    p2_expected = f"{p2_h}\n{p2_b}"

    # ---- Page 3: HYBRID_OCR (full-page image + Tr=3 invisible text layer) ----
    p3_title = "第三页双层隐形文本层校验"
    p3_paras = [
        "本页底图为整页扫描图像，同时在图像上方叠加了渲染模式为三的隐形文本层。",
        "预检分类器应当识别出双层扫描页特征，转换输出不得出现文字重影或空白缺失。",
    ]
    p3_img = _render_scanned_page_image(p3_title, p3_paras, skew_deg=0.0, add_noise=False)
    p3 = doc.new_page(width=595, height=842)
    p3.insert_image(fitz.Rect(0, 0, 595, 842), stream=p3_img)
    # Overlay Tr=3 invisible text layer aligned with rendered lines
    _insert_page_font(p3, "invzh", "yahei")
    p3.insert_text((54, 82), p3_title, fontname="invzh", fontsize=17, render_mode=3)
    p3.insert_text((54, 148), p3_paras[0], fontname="invzh", fontsize=12, render_mode=3)
    p3.insert_text((54, 198), p3_paras[1], fontname="invzh", fontsize=12, render_mode=3)
    p3_expected = "\n".join([p3_title] + p3_paras)

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T07",
        "filename": filename,
        "category": "core",
        "description": "3页混合文档（P1 2°微倾斜纯图扫描、P2 原生文字、P3 Tr=3 隐形文本层双层页）",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 3,
        "expected_page_types": ["scanned", "native", "hybrid_ocr"],
        "page_expected_texts": [p1_expected, p2_expected, p3_expected],
        "expected_text": "\n".join([p1_expected, p2_expected, p3_expected]),
        "anchor_sentences": [p1_title, p2_h, p3_title],
        "min_p1_ocr_similarity": 0.90,
        "max_ocr_garbled_ratio": 0.005,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.02,
        "forbidden_tokens": [],
    }


def generate_t08_missing_tounicode(out_dir: Path) -> dict[str, Any]:
    """T08: Visually crisp Chinese page with missing /ToUnicode (Identity-H) + broken PUA/FFFD ToUnicode.

    Triggers BOTH garbled detection channels:
    - Channel 1: U+FFFD / PUA ratio > 3%
    - Channel 2: Non-standard Identity-H font missing /ToUnicode covering > 10% chars
    While rendering 100% readable visual glyphs so OCR fallback recovers clean text!
    """
    filename = "T08_missing_tounicode.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    # Pick two distinct CJK fonts so Part 1 (stripped /ToUnicode) and Part 2 (broken CMap -> FFFD/PUA)
    # remain separate font xrefs even on English Windows Server where simhei.ttf / simkai.ttf are absent!
    f_hei = get_fitz_font("simhei")
    p1_font_path = find_font_path("simhei")
    f_kai: fitz.Font | None = None
    for alt_role in ("simkai", "simsun", "simfang", "yahei", "yahei_bold"):
        alt_path = find_font_path(alt_role)
        if alt_path is not None and alt_path != p1_font_path:
            f_kai = fitz.Font(fontfile=str(alt_path))
            break
    if f_kai is None:
        base_buf = bytes(fitz.Font("china-s").buffer)
        # Pad 4 zero bytes when reusing built-in china-s so MuPDF allocates a distinct font xref
        f_kai = fitz.Font(fontbuffer=base_buf + b"\x00\x00\x00\x00") if p1_font_path is None else fitz.Font("china-s")

    p = doc.new_page(width=595, height=842)
    part1_lines = [
        "缺失编码表乱码拦截测试文档",
        "本段落字体字典刻意移除了字符映射表，肉眼浏览清晰但直接提取呈乱码。",
        "预检引擎必须百分百检出编码异常，并自动降级离线识别或发出告警。",
    ]
    part2_lines = [
        "补充校验行包含损坏编码映射，直接提取将产生替换符与私有区乱码。",
    ]

    y = 90.0
    for idx, line in enumerate(part1_lines):
        fs = 18 if idx == 0 else 13
        y = _write_paragraph(p, 56, y, 483, line, f_hei, fs, line_height=1.7)
        y += 12.0

    # Record exact xrefs created for Part 1 BEFORE writing Part 2 (preserved across doc.subset_fonts())
    part1_xrefs = {int(finfo[0]) for finfo in p.get_fonts(full=True)}

    y += 10.0
    for line in part2_lines:
        y = _write_paragraph(p, 56, y, 483, line, f_kai, 13, line_height=1.7)

    part2_xrefs = {int(finfo[0]) for finfo in p.get_fonts(full=True)} - part1_xrefs

    # Subset first so font size is compact, then corrupt font dictionaries by exact xref:
    # 1) Completely remove /ToUnicode from Part 1 font (Identity-H with no /ToUnicode)
    # 2) Rewrite Part 2 font's /ToUnicode CMap using explicit beginbfchar -> U+FFFD / PUA U+E001
    doc.subset_fonts()

    kai_bfchars: list[str] = []
    seen_kai_gids: set[int] = set()
    for idx_ch, ch in enumerate("".join(part2_lines)):
        gid = f_kai.has_glyph(ord(ch))
        if gid > 0 and gid not in seen_kai_gids:
            seen_kai_gids.add(gid)
            dest = "FFFD" if (idx_ch % 2 == 0) else "E001"
            kai_bfchars.append(f"<{gid:04X}> <{dest}>")

    bad_cmap = (
        "/CIDInit /ProcSet findresource begin\n"
        "12 dict begin\n"
        "begincmap\n"
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
        "/CMapName /Broken-CMap def\n"
        "/CMapType 2 def\n"
        "1 begincodespacerange\n"
        "<0000> <FFFF>\n"
        "endcodespacerange\n"
        f"{len(kai_bfchars)} beginbfchar\n"
        + "\n".join(kai_bfchars)
        + "\nendbfchar\n"
        "endcmap\n"
        "CMapName currentdict /CMap defineresource pop\n"
        "end\n"
        "end\n"
    ).encode("ascii")

    for finfo in p.get_fonts(full=True):
        xref = int(finfo[0])
        obj = doc.xref_object(xref)
        if xref in part1_xrefs:
            new_obj = re.sub(r"/ToUnicode\s+\d+\s+0\s+R", "", obj)
            doc.update_object(xref, new_obj)
        elif xref in part2_xrefs and kai_bfchars:
            m = re.search(r"/ToUnicode\s+(\d+)\s+0\s+R", obj)
            if m:
                doc.update_stream(int(m.group(1)), bad_cmap)

    _save_pdf_subset(doc, pdf_path, subset=False)
    doc.close()

    visual_expected = "\n".join(part1_lines + part2_lines)
    return {
        "id": "T08",
        "filename": filename,
        "category": "core",
        "description": "缺失 /ToUnicode（Identity-H）+ 损坏映射表乱码页（双通道门控 + OCR 兜底测试）",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 1,
        "expected_page_types": ["garbled"],
        "expected_doc_kind": "garbled",
        "expected_visual_text": visual_expected,
        "expected_text": visual_expected,
        "anchor_sentences": ["缺失编码表乱码拦截测试文档"],
        "must_detect_garbled": True,
        "min_ocr_fallback_similarity": 0.85,
        "forbidden_tokens": [],
    }


def generate_t09_acroform_links_toc(out_dir: Path) -> dict[str, Any]:
    """T09: AcroForm filled text & checkbox widgets, annotations, HTTPS hyperlinks, 1-3 level TOC."""
    filename = "T09_acroform_links_toc.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")
    f_latin = get_fitz_font("latin")
    margin = 54.0
    full_w = 595.0 - 2 * margin
    texts: list[str] = []

    # ---- Page 1: Level 1 & 2 headings + AcroForm widgets + FreeText annot + Link 1 ----
    p1 = doc.new_page(width=595, height=842)
    y = 60.0

    h1 = "第一章 项目申报总览"
    y = _write_paragraph(p1, margin, y, full_w, h1, f_bold, 16)
    texts.append(h1)

    h1_1 = "1.1 基本填报信息"
    y = _write_paragraph(p1, margin, y + 8, full_w, h1_1, f_bold, 13)
    texts.append(h1_1)

    intro = "以下字段通过标准 PDF AcroForm 交互表单域填写，转换后必须保留全部填报值："
    y = _write_paragraph(p1, margin, y + 6, full_w, intro, f_yahei, 10.5)
    texts.append(intro)

    form_fields = [
        ("applicant_name", "申报人姓名：", "张明远"),
        ("department", "所属部门：", "智能文档研发部"),
        ("project_code", "项目编号：", "INKFLOW-2026-009"),
        ("budget_amount", "预算金额：", "128,500.00"),
    ]
    y += 12.0
    for fname, label, val in form_fields:
        _write_paragraph(p1, margin, y + 14, 110, label, f_bold, 10.5)
        texts.append(f"{label}{val}")
        w = fitz.Widget()
        w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        w.field_name = fname
        w.field_value = val
        w.rect = fitz.Rect(margin + 115, y, margin + 390, y + 24)
        w.border_color = (0.4, 0.4, 0.4)
        w.fill_color = (0.97, 0.98, 1.0)
        w.text_fontsize = 10.5
        w.text_color = (0.05, 0.05, 0.05)
        p1.add_widget(w)
        y += 34.0

    # Checked checkbox
    cb_label = "合规审核确认："
    _write_paragraph(p1, margin, y + 14, 140, cb_label, f_bold, 10.5)
    texts.append(cb_label)
    cb = fitz.Widget()
    cb.field_type = fitz.PDF_WIDGET_TYPE_CHECKBOX
    cb.field_name = "approved_flag"
    cb.field_value = True
    cb.rect = fitz.Rect(margin + 145, y + 2, margin + 163, y + 20)
    cb.border_color = (0.2, 0.2, 0.2)
    p1.add_widget(cb)
    y += 42.0

    # Link 1 on Page 1
    uri1 = "https://github.com/inkflow-pdf/docs"
    link1_label = "在线技术文档参考：InkFlow PDF Documentation"
    link1_y = y + 12
    _write_paragraph(p1, margin, link1_y, full_w, link1_label, f_yahei, 10.5, color=(0.05, 0.35, 0.80))
    p1.insert_link({
        "kind": fitz.LINK_URI,
        "from": fitz.Rect(margin, link1_y - 12, margin + 310, link1_y + 6),
        "uri": uri1,
    })
    texts.append(link1_label)

    # Sticky-note text annotation on Page 1
    annot1_text = "审批意见：同意按期拨付项目预算。"
    annot1 = p1.add_text_annot(fitz.Point(470, 260), annot1_text)
    annot1.set_info(title="审核员")
    annot1.update()

    # ---- Page 2: Level 1, 2, 3 headings + Link 2 + FreeText annotation ----
    p2 = doc.new_page(width=595, height=842)
    y2 = 60.0

    h2 = "第二章 技术方案与参考链接"
    y2 = _write_paragraph(p2, margin, y2, full_w, h2, f_bold, 16)
    texts.append(h2)

    h2_1 = "2.1 架构参考规范"
    y2 = _write_paragraph(p2, margin, y2 + 8, full_w, h2_1, f_bold, 13)
    texts.append(h2_1)

    h2_1_1 = "2.1.1 OOXML 兼容细则"
    y2 = _write_paragraph(p2, margin, y2 + 8, full_w, h2_1_1, f_bold, 11.5)
    texts.append(h2_1_1)

    p2_body = "系统严格遵循 ISO/IEC 29500 标准并保留外部超链接、三级书签导航大纲及审阅批注内容。"
    y2 = _write_paragraph(p2, margin, y2 + 8, full_w, p2_body, f_yahei, 10.5)
    texts.append(p2_body)

    uri2 = "https://example.org/ooxml-spec"
    link2_label = "规范标准链接：OOXML Specification Portal"
    link2_y = y2 + 16
    _write_paragraph(p2, margin, link2_y, full_w, link2_label, f_yahei, 10.5, color=(0.05, 0.35, 0.80))
    p2.insert_link({
        "kind": fitz.LINK_URI,
        "from": fitz.Rect(margin, link2_y - 12, margin + 290, link2_y + 6),
        "uri": uri2,
    })
    texts.append(link2_label)

    # FreeText annotation (ASCII/Unicode safe)
    annot2_text = "批注核验：已确认报销明细与合同条款一致。"
    ft_annot = p2.add_text_annot(fitz.Point(470, 210), annot2_text)
    ft_annot.set_info(title="复核员")
    ft_annot.update()

    # ---- Page 3: Level 1 heading ----
    p3 = doc.new_page(width=595, height=842)
    y3 = 60.0
    h3 = "第三章 验收结论"
    y3 = _write_paragraph(p3, margin, y3, full_w, h3, f_bold, 16)
    texts.append(h3)
    p3_body = "全部表单填报值、批注意见、超链接地址与三级大纲书签均已完成构造，可用于端到端结构保真度检验。"
    _write_paragraph(p3, margin, y3 + 10, full_w, p3_body, f_yahei, 10.5)
    texts.append(p3_body)

    # 3-level PDF TOC / Outline
    toc = [
        [1, h1, 1],
        [2, h1_1, 1],
        [1, h2, 2],
        [2, h2_1, 2],
        [3, h2_1_1, 2],
        [1, h3, 3],
    ]
    doc.set_toc(toc)

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T09",
        "filename": filename,
        "category": "core",
        "description": "AcroForm 填报字段值、批注、真实 URL 超链接与 1-3 级 PDF 书签大纲",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": 3,
        "expected_page_types": ["native", "native", "native"],
        "expected_text": "\n".join(texts),
        "anchor_sentences": [h1, h1_1, h2, h2_1, h2_1_1, h3],
        "expected_form_values": ["张明远", "智能文档研发部", "INKFLOW-2026-009", "128,500.00"],
        "expected_annotations": ["审批意见：同意按期拨付项目预算", "批注核验：已确认报销明细与合同条款一致"],
        "expected_hyperlinks": [uri1, uri2],
        "expected_toc": [
            {"level": lvl, "title": ttl, "page": pg} for lvl, ttl, pg in toc
        ],
        "min_cer_similarity": 0.90,
        "max_garbled_ratio": 0.0,
        "min_eastasia_coverage": 0.95,
        "max_fake_space_rate": 0.01,
        "forbidden_tokens": [],
    }


def generate_t10_encrypted(out_dir: Path) -> dict[str, dict[str, Any]]:
    """T10a (owner-only), T10b (user pw 'inkflow2026'), T10c (wrong pw negative case)."""
    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")

    def _make_encrypted(filename: str, title: str, body: str, user_pw: str, owner_pw: str) -> str:
        doc = fitz.open()
        p = doc.new_page(width=595, height=842)
        y = _write_paragraph(p, 56, 76, 483, title, f_bold, 15)
        _write_paragraph(p, 56, y + 12, 483, body, f_yahei, 11)
        _save_pdf_subset(
            doc,
            out_dir / filename,
            encryption=fitz.PDF_ENCRYPT_AES_256,
            owner_pw=owner_pw,
            user_pw=user_pw,
            permissions=fitz.PDF_PERM_ACCESSIBILITY,
        )
        doc.close()
        return f"{title}\n{body}"

    t10a_txt = _make_encrypted(
        "T10a_owner_only.pdf",
        "仅权限密码受限文档测试",
        "本文件采用 AES-256 仅设置权限密码，无打开密码，引擎应以空密码自动解锁并正常转换。",
        user_pw="",
        owner_pw="OwnerSecret#2026",
    )
    t10b_txt = _make_encrypted(
        "T10b_user_pw.pdf",
        "打开密码加密文档测试",
        "本文件受 AES-256 打开密码保护，输入正确密码 inkflow2026 后须完整还原全部中文正文。",
        user_pw="inkflow2026",
        owner_pw="OwnerSecret#2026",
    )
    t10c_txt = _make_encrypted(
        "T10c_wrong_pw.pdf",
        "错误密码拦截负向测试",
        "本文件用于验证提供错误密码时返回结构化 ERR_WRONG_PASSWORD 且绝不崩溃。",
        user_pw="RealSecret#2026",
        owner_pw="OwnerSecret#2026",
    )

    return {
        "T10a": {
            "id": "T10a",
            "filename": "T10a_owner_only.pdf",
            "category": "encrypted",
            "description": "仅权限密码（AES-256，空打开密码可读）",
            "password": "",
            "expected_ok": True,
            "expected_error_code": "OK",
            "expected_pages": 1,
            "expected_text": t10a_txt,
            "min_cer_similarity": 0.95,
            "max_garbled_ratio": 0.0,
            "min_eastasia_coverage": 0.95,
            "max_fake_space_rate": 0.01,
            "forbidden_tokens": [],
        },
        "T10b": {
            "id": "T10b",
            "filename": "T10b_user_pw.pdf",
            "category": "encrypted",
            "description": "打开密码加密 PDF（密码 inkflow2026）",
            "password": "inkflow2026",
            "expected_ok": True,
            "expected_error_code": "OK",
            "expected_no_password_error_code": "ERR_PASSWORD_REQUIRED",
            "expected_pages": 1,
            "expected_text": t10b_txt,
            "min_cer_similarity": 0.95,
            "max_garbled_ratio": 0.0,
            "min_eastasia_coverage": 0.95,
            "max_fake_space_rate": 0.01,
            "forbidden_tokens": [],
        },
        "T10c": {
            "id": "T10c",
            "filename": "T10c_wrong_pw.pdf",
            "category": "encrypted",
            "description": "错误密码负向用例（期望返回 ERR_WRONG_PASSWORD）",
            "password": "wrong_password_123",
            "correct_password": "RealSecret#2026",
            "expected_ok": False,
            "expected_error_code": "ERR_WRONG_PASSWORD",
            "expected_pages": 1,
            "expected_text": t10c_txt,
        },
    }


def generate_t11_traps(out_dir: Path) -> dict[str, dict[str, Any]]:
    """T11a-f: empty, fake header, truncated, 30-inch oversized (+ctrl chars), unicode/emoji path, huge pixel image."""
    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")

    # T11a: 0-byte empty file
    f_a = "T11a_empty.pdf"
    (out_dir / f_a).write_bytes(b"")

    # T11b: Corrupted header fake PDF (real PNG renamed to .pdf)
    f_b = "T11b_fake_header.pdf"
    (out_dir / f_b).write_bytes(_make_srgb_png(120, 80))

    # T11c: Truncated PDF stream (valid %PDF-1.7 header, cut mid-stream, no xref/%%EOF)
    f_c = "T11c_truncated.pdf"
    (out_dir / f_c).write_bytes(
        b"%PDF-1.7\n"
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
        b"3 0 obj\n<< /Type /Page /Parent 2 0 R /Contents 4 0 R >>\nendobj\n"
        b"4 0 obj\n<< /Length 99999 >>\nstream\nBT /F1 12 Tf (TRUNCATED_MID_STREAM"
    )

    # T11d: 30-inch x 24-inch oversized poster (2160 x 1728 pt > 22 in / 1584 pt Word hard limit!)
    # Also inject 3 ASCII control chars (\x07, \x0b, \x1f) into a raw PDF text operator to test OOXML XML sanitizer!
    # Keep total visible chars >= 150 so 3 control chars stay strictly < 3% (classified as NATIVE, not GARBLED!).
    f_d = "T11d_oversized_30in.pdf"
    doc_d = fitz.open()
    p_d = doc_d.new_page(width=2160, height=1728)  # 30in x 24in!
    t11d_h = "三十英寸超大海报页面尺寸钳位测试"
    t11d_b = (
        "本页原始尺寸为 30×24 英寸（2160×1728pt），超出 Word 22 英寸硬限，转换后必须等比缩放至 31680 twips 以内。"
        "同时本页在原生文本流中嵌入了三个非法控制字符，用于验证净化器能够在不触发误判乱码的前提下将其彻底清除并保留全部正常正文内容。"
    )
    y = _write_paragraph(p_d, 100, 140, 1900, t11d_h, f_bold, 36)
    _write_paragraph(p_d, 100, y + 30, 1900, t11d_b, f_yahei, 24)
    # Inject raw control characters in an ASCII Helvetica text stream so sanitizer must strip them
    p_d.insert_text((100, 480), "CTRL_TEST_SAFE_START", fontsize=18)
    # Patch stream to include \x07, \x0b, \x1f control bytes inside the hex-encoded or literal PDF string
    contents_xrefs = p_d.get_contents()
    if contents_xrefs:
        last_xref = contents_xrefs[-1]
        raw_stream = doc_d.xref_stream(last_xref)
        orig_hex = b"CTRL_TEST_SAFE_START".hex().encode("ascii")
        ctrl_hex = b"CTRL_TEST\x07\x0b\x1fSAFE_END".hex().encode("ascii")
        if orig_hex in raw_stream.lower():
            patched = re.sub(
                orig_hex,
                ctrl_hex,
                raw_stream,
                flags=re.IGNORECASE,
            )
        else:
            patched = raw_stream.replace(
                b"CTRL_TEST_SAFE_START",
                b"CTRL_TEST\\007\\013\\037SAFE_END",
            )
        doc_d.update_stream(last_xref, patched)
    _save_pdf_subset(doc_d, out_dir / f_d)
    doc_d.close()

    # T11e: Unicode + spaces + parentheses + emoji filename
    f_e = "中文 路径(测试)_🚀.pdf"
    doc_e = fitz.open()
    p_e = doc_e.new_page(width=595, height=842)
    t11e_h = "非ASCII空格与表情符号路径兼容测试"
    t11e_b = "本文件使用含中文、空格、圆括号与火箭表情符号的文件名，验证 Windows 路径中转与原子写盘稳定性。"
    y = _write_paragraph(p_e, 56, 80, 483, t11e_h, f_bold, 15)
    _write_paragraph(p_e, 56, y + 12, 483, t11e_b, f_yahei, 11)
    _save_pdf_subset(doc_e, out_dir / f_e)
    doc_e.close()

    # T11f: Huge pixel image page (8000x6000 = 48 MP compressed PNG)
    f_f = "T11f_huge_image.pdf"
    doc_f = fitz.open()
    p_f = doc_f.new_page(width=595, height=842)
    t11f_h = "超大像素图像解码保护测试"
    t11f_b = "下方嵌入一张 8000×6000（4800 万像素）高压缩比图像，验证解码内存保护与非崩溃落盘。"
    y = _write_paragraph(p_f, 56, 60, 483, t11f_h, f_bold, 14)
    y = _write_paragraph(p_f, 56, y + 8, 483, t11f_b, f_yahei, 10.5)
    huge_png = _make_huge_compressed_png(8000, 6000)
    p_f.insert_image(fitz.Rect(56, y + 20, 536, y + 380), stream=huge_png)
    _save_pdf_subset(doc_f, out_dir / f_f)
    doc_f.close()

    return {
        "T11a": {
            "id": "T11a",
            "filename": f_a,
            "category": "resilience",
            "description": "0字节空文件",
            "expected_ok": False,
            "expected_error_code": "ERR_EMPTY_FILE",
        },
        "T11b": {
            "id": "T11b",
            "filename": f_b,
            "category": "resilience",
            "description": "损坏头伪 PDF（PNG 改后缀 .pdf）",
            "expected_ok": False,
            "expected_error_code": "ERR_INVALID_PDF",
        },
        "T11c": {
            "id": "T11c",
            "filename": f_c,
            "category": "resilience",
            "description": "截断流 PDF（无 xref 与 %%EOF）",
            "expected_ok": False,
            "expected_error_code": "ERR_INVALID_PDF",
        },
        "T11d": {
            "id": "T11d",
            "filename": f_d,
            "category": "resilience",
            "description": "30英寸超大页（2160x1728pt）+ 非法 XML 控制符",
            "expected_ok": True,
            "expected_error_code": "OK",
            "expected_pages": 1,
            "expected_text": f"{t11d_h}\n{t11d_b}\nCTRL_TESTSAFE_END",
            "must_scale_page": True,
            "min_cer_similarity": 0.90,
            "max_garbled_ratio": 0.0,
            "forbidden_tokens": [],
        },
        "T11e": {
            "id": "T11e",
            "filename": f_e,
            "category": "resilience",
            "description": "含中文、空格、括号与 Emoji 路径（中文 路径(测试)_🚀.pdf）",
            "expected_ok": True,
            "expected_error_code": "OK",
            "expected_pages": 1,
            "expected_text": f"{t11e_h}\n{t11e_b}",
            "min_cer_similarity": 0.95,
            "max_garbled_ratio": 0.0,
            "min_eastasia_coverage": 0.95,
            "max_fake_space_rate": 0.01,
            "forbidden_tokens": [],
        },
        "T11f": {
            "id": "T11f",
            "filename": f_f,
            "category": "resilience",
            "description": "超大像素压缩图页（8000x6000 = 48MP PNG）",
            "expected_ok": True,
            "expected_error_code": "OK",
            "expected_pages": 1,
            "expected_text": f"{t11f_h}\n{t11f_b}",
            "expected_min_images": 1,
            "min_cer_similarity": 0.90,
            "max_garbled_ratio": 0.0,
            "forbidden_tokens": [],
        },
    }


def generate_t12_stress_120p(out_dir: Path, pages: int = 120) -> dict[str, Any]:
    """T12: 120-page realistic mixed text/table/image stress document."""
    filename = "T12_stress_120p.pdf"
    pdf_path = out_dir / filename
    doc = fitz.open()

    f_bold = get_fitz_font("yahei_bold")
    f_yahei = get_fitz_font("yahei")

    # Reuse 3 pre-rendered medium sRGB PNG images across pages for fast generation & realistic layout
    media_pool = [
        _make_srgb_png(320, 180),
        _make_srgb_png(280, 180),
        _make_srgb_png(360, 160),
    ]
    sample_anchors: list[str] = []
    anchor_pages = {1, 30, 60, 90, pages}

    # Pre-register font once per page via TextWriter (fast & deduplicated by garbage=3!)
    for idx in range(1, pages + 1):
        pg = doc.new_page(width=595, height=842)
        y = 58.0
        marker = f"压测章节 第 {idx:03d} 页 / 共 {pages} 页"
        y = _write_paragraph(pg, 52, y, 491, marker, f_bold, 13, color=(0.1, 0.22, 0.45))
        if idx in anchor_pages:
            sample_anchors.append(marker)

        p_a = (
            f"第 {idx:03d} 页压力测试正文：本页面用于验证大规模长文档批处理转换过程中的内存水位稳定性、"
            f"子进程流式页级进度上报单调性以及中途强制取消响应速度。"
            f"连续页面循环混排中文段落、统计表格与嵌入式图像，模拟真实行业长报告负载。"
        )
        y = _write_paragraph(pg, 52, y + 6, 491, p_a, f_yahei, 10.0, first_indent=20.0)

        p_b = (
            f"本页数据校验摘要：批次编号 STRESS-{idx:03d}，目标峰值内存不超过 600 MB，"
            f"后六十页净内存增长严格控制在 100 MB 以内，总耗时不超过 60 秒。"
        )
        y = _write_paragraph(pg, 52, y + 6, 491, p_b, f_yahei, 10.0, first_indent=20.0)

        # Every 2nd page: include a compact 4x4 bordered table
        if idx % 2 == 0:
            y += 12.0
            xs = [52.0, 140.0, 275.0, 410.0, 543.0]
            rh = 24.0
            t_rows = [
                ["编号", "压测维度", "目标门禁", "状态"],
                [f"M{idx:03d}-1", "页均耗时", "<= 0.5s", "监控中"],
                [f"M{idx:03d}-2", "内存峰值", "<= 600MB", "监控中"],
                [f"M{idx:03d}-3", "取消延迟", "<= 2.0s", "监控中"],
            ]
            ys = [y + r * rh for r in range(len(t_rows) + 1)]
            pg.draw_rect(fitz.Rect(xs[0], ys[0], xs[-1], ys[1]), fill=(0.93, 0.95, 0.99), width=0)
            for ry in ys:
                pg.draw_line((xs[0], ry), (xs[-1], ry), color=(0.25, 0.25, 0.25), width=0.6)
            for cx in xs:
                pg.draw_line((cx, ys[0]), (cx, ys[-1]), color=(0.25, 0.25, 0.25), width=0.6)
            for r_i, row in enumerate(t_rows):
                for c_i, val in enumerate(row):
                    _draw_cell_text(
                        pg,
                        fitz.Rect(xs[c_i], ys[r_i], xs[c_i + 1], ys[r_i + 1]),
                        val,
                        f_bold if r_i == 0 else f_yahei,
                        8.8,
                        align="center",
                    )
            y = ys[-1] + 14.0

        # Every 3rd page: embed a medium sRGB image
        if idx % 3 == 0:
            img_stream = media_pool[(idx // 3) % len(media_pool)]
            pg.insert_image(fitz.Rect(52, y + 10, 310, y + 155), stream=img_stream)
            _write_paragraph(pg, 52, y + 172, 400, f"图 {idx:03d}：长文档压测周期嵌入示意图", f_yahei, 9.0)

    _save_pdf_subset(doc, pdf_path)
    doc.close()

    return {
        "id": "T12",
        "filename": filename,
        "category": "stress",
        "description": f"{pages}页真实图文/表格混合压测文档（性能/RSS/30%取消）",
        "expected_ok": True,
        "expected_error_code": "OK",
        "expected_pages": pages,
        "anchor_sentences": sample_anchors,
        "max_total_elapsed_sec": 60.0,
        "max_peak_rss_mb": 600.0,
        "max_second_half_rss_delta_mb": 100.0,
        "max_cancel_latency_sec": 2.0,
        "forbidden_tokens": [],
    }


# ---------------------------------------------------------------------------
# Suite orchestrator & CLI
# ---------------------------------------------------------------------------


def generate_all(
    output_dir: str | Path,
    *,
    include_stress: bool = True,
    stress_pages: int = 120,
) -> dict[str, Any]:
    """Generate the complete T01-T12 offline benchmark suite and write ``manifest.json``."""
    out_path = Path(output_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    cases: dict[str, Any] = {}
    cases["T01"] = generate_t01_cn_report(out_path)
    cases["T02"] = generate_t02_two_column(out_path)
    cases["T03"] = generate_t03_tables(out_path)
    cases["T04"] = generate_t04_images_vectors(out_path)
    cases["T05"] = generate_t05_mixed_geometry(out_path)
    cases["T06"] = generate_t06_watermark_hf(out_path)
    cases["T07"] = generate_t07_hybrid_scan(out_path)
    cases["T08"] = generate_t08_missing_tounicode(out_path)
    cases["T09"] = generate_t09_acroform_links_toc(out_path)
    cases.update(generate_t10_encrypted(out_path))
    cases.update(generate_t11_traps(out_path))
    if include_stress:
        cases["T12"] = generate_t12_stress_120p(out_path, pages=stress_pages)

    # Record actual byte sizes for every generated file
    for cid, meta in cases.items():
        fp = out_path / meta["filename"]
        meta["file_size_bytes"] = fp.stat().st_size if fp.exists() else 0

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generation_elapsed_sec": round(time.perf_counter() - t0, 3),
        "output_dir": str(out_path),
        "case_count": len(cases),
        "cases": cases,
    }

    manifest_path = out_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return manifest


def load_manifest(fixtures_dir: str | Path) -> dict[str, Any]:
    """Load ``manifest.json`` from a generated benchmark fixtures directory."""
    p = Path(fixtures_dir) / "manifest.json"
    return json.loads(p.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate InkFlow PDF offline synthetic benchmark suite (T01-T12 + manifest.json)."
    )
    default_out = Path(__file__).resolve().parent / "fixtures"
    parser.add_argument(
        "out_dir_pos",
        nargs="?",
        default=None,
        help="Optional positional output directory (overrides --out when provided).",
    )
    parser.add_argument(
        "--out",
        default=str(default_out),
        help=f"Output directory for generated PDFs and manifest.json (default: {default_out})",
    )
    parser.add_argument(
        "--skip-stress",
        action="store_true",
        help="Skip generating T12_stress_120p.pdf (useful for quick smoke checks).",
    )
    parser.add_argument(
        "--stress-pages",
        type=int,
        default=120,
        help="Number of pages for T12_stress_120p.pdf (default: 120).",
    )
    args = parser.parse_args(argv)

    manifest = generate_all(
        args.out_dir_pos or args.out,
        include_stress=not args.skip_stress,
        stress_pages=args.stress_pages,
    )
    print(
        f"Generated {manifest['case_count']} benchmark files into {manifest['output_dir']} "
        f"in {manifest['generation_elapsed_sec']:.2f}s"
    )
    for cid, meta in manifest["cases"].items():
        print(f"  - {cid:4s} | {meta['filename']:28s} | {meta['file_size_bytes']:>9,d} B | {meta['description']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
