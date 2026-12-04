"""Unit tests for InkFlow PDF UI foundation layer.

Runs cleanly under ``QT_QPA_PLATFORM=offscreen`` and verifies:
- Frozen contracts (ThemeMode, ThemeTokens, ICON_NAMES, QueueItemState, CAPTURE_SCENES)
- Paper Monochrome (Light) & Obsidian Graphite (Dark) + SYSTEM theme switching
- Zero-QtSvg pure QPainter @2x rendering for 100% of ICON_NAMES
- Safe Win11 DWM degradation & AppProxyStyle focus-rect suppression / control painting
- PreviewService hard edge clamping (120/160/1600), LRU <= 60 bound, async signals,
  Unicode/Emoji paths, encrypted PDFs, and corrupt/empty PDF isolation
- All common reusable widgets rendering, interaction, and live theme updates
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QCoreApplication, QEventLoop, QRect, QRectF, QTimer, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QPushButton,
    QRadioButton,
    QStyle,
    QStyleOption,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf.ui.contracts import (
    CAPTURE_SCENES,
    ICON_NAMES,
    PREVIEW_CACHE_MAX_PAGES,
    PREVIEW_MAX_EDGE_CANVAS,
    PREVIEW_MAX_EDGE_SELECT,
    PREVIEW_MAX_EDGE_THUMB,
    PreviewKind,
    QueueItemState,
    QueueTaskSpec,
    ThemeMode,
    ThemeTokens,
)
from inkflow_pdf.ui.icons import (
    clear_icon_cache,
    get_brand_icon,
    get_brand_pixmap,
    get_icon,
    has_icon,
    render_icon_pixmap,
)
from inkflow_pdf.ui.preview_service import PreviewService
from inkflow_pdf.ui.theme import (
    DARK_TOKENS,
    LIGHT_TOKENS,
    ThemeManager,
    build_stylesheet,
    get_mono_font,
    get_ui_font,
    resolve_theme_tokens,
)
from inkflow_pdf.ui.widgets.common import (
    BannerWidget,
    CardFrame,
    CollapsibleSection,
    Divider,
    EmptyStateWidget,
    IconButton,
    PageHeaderBar,
    SegmentedControl,
    StatusBadge,
    ToastNotification,
)
from inkflow_pdf.ui.win32_style import (
    AppProxyStyle,
    apply_win32_window_theme,
    hex_to_colorref,
    install_app_style,
    install_win32_window_styler,
    sync_win32_theme,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _count_visible_pixels(pixmap: QPixmap) -> int:
    img = pixmap.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
    raw = bytes(img.constBits())
    # Alpha byte is every 4th byte (index 3, 7, 11, ...)
    return sum(1 for a in raw[3::4] if a > 0)


def _process_until(predicate: Any, timeout_sec: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
        if predicate():
            return True
        time.sleep(0.01)
    QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 20)
    return bool(predicate())


def _create_sample_pdf(
    path: Path,
    *,
    num_pages: int = 2,
    width_pt: float = 595.0,
    height_pt: float = 842.0,
    user_pw: str = "",
    rotation: int = 0,
    crop_inset: float = 0.0,
) -> Path:
    import pymupdf

    doc = pymupdf.open()
    try:
        for i in range(num_pages):
            page = doc.new_page(width=width_pt, height=height_pt)
            page.draw_rect(
                pymupdf.Rect(24, 24, width_pt - 24, height_pt - 24),
                color=(0.2, 0.3, 0.7),
                width=2,
            )
            page.insert_text((48, 72), f"InkFlow PDF Test Page {i + 1}", fontsize=18)
            if crop_inset > 0:
                page.set_cropbox(
                    pymupdf.Rect(
                        crop_inset,
                        crop_inset,
                        width_pt - crop_inset,
                        height_pt - crop_inset,
                    )
                )
            if rotation:
                page.set_rotation(rotation)
        if user_pw:
            doc.save(
                str(path),
                encryption=pymupdf.PDF_ENCRYPT_AES_256,
                user_pw=user_pw,
                owner_pw="owner-secret",
            )
        else:
            doc.save(str(path))
    finally:
        doc.close()
    return path


# ---------------------------------------------------------------------------
# 1. Contracts & Theme System
# ---------------------------------------------------------------------------


def test_contracts_and_queue_item_scoping() -> None:
    assert CAPTURE_SCENES == (
        "01_empty",
        "02_queue_preflight",
        "03_converting",
        "04_completed_report",
        "05_preview_select",
        "06_history",
    )
    assert ThemeMode.from_value("DARK") == ThemeMode.DARK
    assert ThemeMode.from_value("light") == ThemeMode.LIGHT
    assert ThemeMode.from_value("unknown") == ThemeMode.SYSTEM

    required_token_fields = (
        "bg_canvas",
        "bg_surface",
        "bg_elevated",
        "bg_hover",
        "border",
        "border_strong",
        "text_primary",
        "text_secondary",
        "text_muted",
        "accent",
        "accent_hover",
        "accent_soft",
        "cta_bg",
        "cta_fg",
        "cta_hover",
        "badge_ok_bg",
        "badge_ok_fg",
        "badge_warn_bg",
        "badge_warn_fg",
        "badge_err_bg",
        "badge_err_fg",
        "badge_info_bg",
        "badge_info_fg",
        "progress_track",
        "progress_fill",
    )
    for tokens in (LIGHT_TOKENS, DARK_TOKENS):
        for field_name in required_token_fields:
            val = getattr(tokens, field_name)
            assert isinstance(val, str) and val.startswith("#"), f"Invalid token {field_name}={val!r}"

    from inkflow_pdf.core.models import ConvertOptions, ErrorCode, OCRMode, QueueItemStatus

    global_opts = ConvertOptions(page_range="", ocr_mode=OCRMode.AUTO)
    item = QueueItemState(
        item_id="item-1",
        file_path="C:/docs/report.pdf",
        page_count=10,
        page_range="1-3, 7",
        selected_pages=[1, 2, 3, 7],
        password="secret",
    )
    assert item.file_name == "report.pdf"
    assert item.status == QueueItemStatus.PREFLIGHTING
    assert item.error_code == ErrorCode.OK
    spec = item.to_task_spec(global_opts, output_dir="C:/out", force_ocr=True)
    assert isinstance(spec, QueueTaskSpec)
    assert spec.options is not global_opts
    assert spec.options.page_range == "1-3, 7"
    assert spec.options.selected_pages == [1, 2, 3, 7]
    assert spec.options.output_dir == "C:/out"
    assert spec.options.ocr_mode == OCRMode.FORCE
    # Global options remain strictly untouched
    assert global_opts.page_range == ""
    assert global_opts.selected_pages is None
    assert global_opts.ocr_mode == OCRMode.AUTO
    assert spec.password == "secret"
    assert spec.selected_pages == [1, 2, 3, 7]


def test_theme_manager_light_dark_system(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    assert LIGHT_TOKENS.bg_canvas == "#FAFAFA"
    assert LIGHT_TOKENS.bg_surface == "#FFFFFF"
    assert LIGHT_TOKENS.cta_bg == "#18181B"

    assert DARK_TOKENS.bg_canvas == "#111216"
    assert DARK_TOKENS.bg_surface == "#16181D"
    assert DARK_TOKENS.cta_bg == "#F4F4F5"

    mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    mgr.apply_to_app(qapp)

    emitted: list[ThemeTokens] = []
    mgr.theme_changed.connect(emitted.append)

    tokens_dark = mgr.set_theme(ThemeMode.DARK)
    assert tokens_dark.is_dark is True
    assert mgr.resolved_theme == "dark"
    assert len(emitted) == 1 and emitted[-1] is DARK_TOKENS
    assert "#111216" in qapp.styleSheet()

    tokens_light = mgr.toggle_light_dark()
    assert tokens_light.is_dark is False
    assert mgr.resolved_theme == "light"
    assert len(emitted) == 2 and emitted[-1] is LIGHT_TOKENS
    assert "#FAFAFA" in qapp.styleSheet()

    # Verify SYSTEM resolution respects registry helper
    monkeypatch.setattr("inkflow_pdf.ui.theme.detect_system_dark_mode", lambda: True)
    assert resolve_theme_tokens(ThemeMode.SYSTEM).is_dark is True
    mgr.set_theme(ThemeMode.SYSTEM)
    assert mgr.is_dark is True

    monkeypatch.setattr("inkflow_pdf.ui.theme.detect_system_dark_mode", lambda: False)
    mgr.refresh_system_theme()
    assert mgr.is_dark is False

    # Fonts & stylesheet sanity
    qss = build_stylesheet(LIGHT_TOKENS)
    assert "Microsoft YaHei UI" in qss
    assert "Cascadia Mono" in qss
    assert get_ui_font(10.0).pointSizeF() == pytest.approx(10.0)
    assert get_mono_font(9.5).fixedPitch() is True


# ---------------------------------------------------------------------------
# 2. Pure QPainter @2x Vector Icons (Zero QtSvg)
# ---------------------------------------------------------------------------


def test_all_icon_names_render_non_empty_without_qtsvg(qapp: QApplication) -> None:
    assert "PySide6.QtSvg" not in sys.modules
    clear_icon_cache()

    assert len(ICON_NAMES) >= 35
    for name in ICON_NAMES:
        assert has_icon(name), f"Missing icon spec for {name!r}"
        pm_light = render_icon_pixmap(name, size=18, theme=LIGHT_TOKENS, dpr=2.0)
        assert not pm_light.isNull(), f"Null pixmap for {name!r}"
        assert pm_light.devicePixelRatio() == pytest.approx(2.0)
        assert pm_light.width() == 36 and pm_light.height() == 36
        assert _count_visible_pixels(pm_light) > 10, f"Empty/transparent icon for {name!r}"

        icon_dark = get_icon(name, size=16, theme=DARK_TOKENS)
        assert not icon_dark.isNull()
        assert not icon_dark.pixmap(16, 16).isNull()

    # Friendly aliases
    for alias in ("close", "ocr", "preview", "refresh-cw", "pdf", "word"):
        assert has_icon(alias)
        assert _count_visible_pixels(render_icon_pixmap(alias, size=16, theme=LIGHT_TOKENS)) > 10

    # Brand mark in both themes
    for tokens in (LIGHT_TOKENS, DARK_TOKENS):
        brand_pm = get_brand_pixmap(size=28, theme=tokens, dpr=2.0)
        assert not brand_pm.isNull()
        assert _count_visible_pixels(brand_pm) > 200
        assert not get_brand_icon(size=28, theme=tokens).isNull()

    assert "PySide6.QtSvg" not in sys.modules


# ---------------------------------------------------------------------------
# 3. Win11 DWM Chrome Degradation & AppProxyStyle
# ---------------------------------------------------------------------------


def test_win32_style_and_proxy_style(qapp: QApplication) -> None:
    assert hex_to_colorref("#112233") == 0x00332211
    assert hex_to_colorref("#FFF") == 0x00FFFFFF
    with pytest.raises(ValueError):
        hex_to_colorref("not-a-color")

    proxy = install_app_style(qapp, LIGHT_TOKENS)
    assert isinstance(proxy, AppProxyStyle)
    assert proxy.theme() == "light"
    assert proxy.styleHint(QStyle.StyleHint.SH_EtchDisabledText) == 0

    # Verify PE_FrameFocusRect paints nothing
    img = QImage(32, 32, QImage.Format.Format_RGBA8888)
    img.fill(Qt.GlobalColor.transparent)
    opt = QStyleOption()
    opt.rect = QRect(2, 2, 28, 28)
    painter = QPainter(img)
    proxy.drawPrimitive(QStyle.PrimitiveElement.PE_FrameFocusRect, opt, painter, None)
    painter.end()
    assert all(b == 0 for b in bytes(img.constBits()))

    # Verify checkbox & radio painting works in both themes
    for tokens in (LIGHT_TOKENS, DARK_TOKENS):
        proxy.set_theme(tokens)
        cb = QCheckBox("启用 OCR 识别")
        cb.setChecked(True)
        rb = QRadioButton("流式编辑")
        rb.setChecked(True)
        assert not cb.grab().isNull()
        assert not rb.grab().isNull()

    # Safe degradation under offscreen platform
    win = QWidget()
    assert apply_win32_window_theme(win, DARK_TOKENS) is False
    styler = install_win32_window_styler(qapp, DARK_TOKENS)
    assert styler.tokens.is_dark is True
    assert sync_win32_theme(LIGHT_TOKENS) == 0


def test_combobox_zero_corner_artifacts_and_visible_chevron(qapp: QApplication) -> None:
    """Regression test for #49: QComboBox has clean rounded corners and crisp vector chevron."""
    mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    mgr.apply_to_app(qapp)

    host = QWidget()
    host.resize(300, 140)
    lay = QVBoxLayout(host)
    focus_sink = QPushButton("focus")
    combo = QComboBox()
    combo.addItems(["自动重命名", "覆盖已有文件", "跳过已有文件"])
    lay.addWidget(focus_sink)
    lay.addWidget(combo)
    host.show()
    focus_sink.setFocus()
    QCoreApplication.processEvents()

    # Light mode: zero dark bevel artifacts (<180 RGB) at top-right & bottom-right corners
    img_light = combo.grab().toImage()
    w, h = img_light.width(), img_light.height()
    assert w > 80 and h >= 28

    corner_dark_pixels = []
    for y in (0, 1, 2, 3, h - 4, h - 3, h - 2, h - 1):
        for x in range(w - 10, w):
            c = img_light.pixelColor(x, y)
            if min(c.red(), c.green(), c.blue()) < 180:
                corner_dark_pixels.append((x, y, c.name()))
    assert corner_dark_pixels == [], f"Unexpected dark corner pixels: {corner_dark_pixels}"

    # Light mode: crisp vector chevron rendered in the right 26px drop-down zone
    chevron_light_px = sum(
        1
        for y in range(6, h - 6)
        for x in range(w - 26, w - 2)
        if min(
            img_light.pixelColor(x, y).red(),
            img_light.pixelColor(x, y).green(),
            img_light.pixelColor(x, y).blue(),
        )
        < 210
    )
    assert chevron_light_px >= 12, f"Expected visible chevron in light mode, got {chevron_light_px}px"

    # Dark mode: crisp light-tinted vector chevron visible against dark input surface
    mgr.set_theme(ThemeMode.DARK)
    QCoreApplication.processEvents()
    img_dark = combo.grab().toImage()
    chevron_dark_px = sum(
        1
        for y in range(6, h - 6)
        for x in range(w - 26, w - 2)
        if max(
            img_dark.pixelColor(x, y).red(),
            img_dark.pixelColor(x, y).green(),
            img_dark.pixelColor(x, y).blue(),
        )
        > 80
    )
    assert chevron_dark_px >= 12, f"Expected visible chevron in dark mode, got {chevron_dark_px}px"
    host.close()


# ---------------------------------------------------------------------------
# 4. PreviewService: Clamping, LRU <= 60, Async, Password, Emoji & Faults
# ---------------------------------------------------------------------------


def test_preview_service_clamps_lru_password_and_errors(qapp: QApplication, tmp_path: Path) -> None:
    # 1) Hard clamp verification on an oversized 30-inch (2160 x 1440 pt) PDF
    huge_pdf = _create_sample_pdf(tmp_path / "huge_30in.pdf", num_pages=1, width_pt=2160.0, height_pt=1440.0)
    svc = PreviewService(max_cache_pages=200)  # Must still be clamped to <= 60
    assert svc.max_cache_pages == PREVIEW_CACHE_MAX_PAGES == 60

    try:
        img_thumb = svc.render_page_sync(huge_pdf, 0, kind=PreviewKind.QUEUE_THUMB, max_edge=999)
        assert not img_thumb.isNull()
        assert max(img_thumb.width(), img_thumb.height()) <= PREVIEW_MAX_EDGE_THUMB

        img_select = svc.render_page_sync(huge_pdf, 0, kind=PreviewKind.PAGE_THUMB, max_edge=999)
        assert not img_select.isNull()
        assert max(img_select.width(), img_select.height()) <= PREVIEW_MAX_EDGE_SELECT

        img_canvas = svc.render_page_sync(huge_pdf, 0, kind=PreviewKind.CANVAS, max_edge=4000)
        assert not img_canvas.isNull()
        assert max(img_canvas.width(), img_canvas.height()) <= PREVIEW_MAX_EDGE_CANVAS

        # 2) Unicode / spaces / Emoji path
        emoji_pdf = _create_sample_pdf(tmp_path / "中文 路径(测试)_🚀.pdf", num_pages=2)
        assert svc.get_page_count(emoji_pdf) == 2
        img_emoji = svc.render_page_sync(emoji_pdf, 1, kind=PreviewKind.QUEUE_THUMB)
        assert not img_emoji.isNull()

        # 3) Encrypted PDF with missing/wrong/correct password
        locked_pdf = _create_sample_pdf(tmp_path / "locked.pdf", num_pages=1, user_pw="inkflow2026")
        ready_events: list[tuple[str, int, QImage]] = []
        fail_events: list[tuple[str, str]] = []

        svc.page_ready.connect(lambda rid, _p, pno, _k, img: ready_events.append((rid, pno, img)))
        svc.page_failed.connect(lambda rid, _p, _pno, code, _msg: fail_events.append((rid, code)))

        rid_no_pw = svc.request_page(locked_pdf, 0, kind=PreviewKind.QUEUE_THUMB, password="")
        assert _process_until(lambda: any(r == rid_no_pw for r, _ in fail_events))
        assert dict(fail_events)[rid_no_pw] == "ERR_PASSWORD_REQUIRED"

        rid_bad_pw = svc.request_page(locked_pdf, 0, kind=PreviewKind.QUEUE_THUMB, password="wrong")
        assert _process_until(lambda: any(r == rid_bad_pw for r, _ in fail_events))
        assert dict(fail_events)[rid_bad_pw] == "ERR_WRONG_PASSWORD"

        rid_ok_pw = svc.request_page(locked_pdf, 0, kind=PreviewKind.QUEUE_THUMB, password="inkflow2026")
        assert _process_until(lambda: any(r == rid_ok_pw for r, _, _ in ready_events))
        ok_img = next(img for r, _, img in ready_events if r == rid_ok_pw)
        assert not ok_img.isNull()
        assert max(ok_img.width(), ok_img.height()) <= PREVIEW_MAX_EDGE_THUMB

        # 4) Empty & corrupt files never crash the worker
        empty_pdf = tmp_path / "empty.pdf"
        empty_pdf.write_bytes(b"")
        corrupt_pdf = tmp_path / "corrupt.pdf"
        corrupt_pdf.write_bytes(b"NOT_A_REAL_PDF_STREAM_123456")

        rid_empty = svc.request_page(empty_pdf, 0, kind=PreviewKind.QUEUE_THUMB)
        rid_corrupt = svc.request_page(corrupt_pdf, 0, kind=PreviewKind.QUEUE_THUMB)
        assert _process_until(
            lambda: any(r == rid_empty for r, _ in fail_events)
            and any(r == rid_corrupt for r, _ in fail_events)
        )

        # Worker still healthy after errors -> test LRU <= 60 on 70-page PDF
        many_pdf = _create_sample_pdf(tmp_path / "many_70p.pdf", num_pages=70)
        for pno in range(70):
            img = svc.render_page_sync(many_pdf, pno, kind=PreviewKind.QUEUE_THUMB)
            assert not img.isNull()
            assert svc.cache_size <= PREVIEW_CACHE_MAX_PAGES
        assert svc.cache_size == PREVIEW_CACHE_MAX_PAGES

        # Cached lookup works and returns pixmap on GUI thread
        pm_cached = svc.get_cached_pixmap(many_pdf, 69, kind=PreviewKind.QUEUE_THUMB)
        assert pm_cached is not None and not pm_cached.isNull()
        # Evicted oldest page should no longer be in cache
        assert svc.get_cached_image(many_pdf, 0, kind=PreviewKind.QUEUE_THUMB) is None

        # Clear cache for specific file
        svc.clear_cache(many_pdf)
        assert svc.cache_size == 0

        # 5) Rotated + cropped page preserves landscape aspect after 90-deg rotation
        rot_pdf = _create_sample_pdf(
            tmp_path / "rot_crop.pdf",
            num_pages=1,
            width_pt=595.0,
            height_pt=842.0,
            rotation=90,
            crop_inset=40.0,
        )
        img_rot = svc.render_page_sync(rot_pdf, 0, kind=PreviewKind.PAGE_THUMB)
        assert not img_rot.isNull()
        assert img_rot.width() > img_rot.height()
        assert max(img_rot.width(), img_rot.height()) <= PREVIEW_MAX_EDGE_SELECT

        # 6) Async deduplication & out-of-range page safety & cancellation
        rid_dup1 = svc.request_page(emoji_pdf, 0, kind=PreviewKind.PAGE_THUMB)
        rid_dup2 = svc.request_page(emoji_pdf, 0, kind=PreviewKind.PAGE_THUMB)
        assert _process_until(
            lambda: any(r == rid_dup1 for r, _, _ in ready_events)
            and any(r == rid_dup2 for r, _, _ in ready_events)
        )

        rid_oob = svc.request_page(emoji_pdf, 99, kind=PreviewKind.QUEUE_THUMB)
        assert _process_until(lambda: any(r == rid_oob for r, _ in fail_events))
        assert dict(fail_events)[rid_oob] == "ERR_PAGE_OUT_OF_RANGE"

        assert svc.cancel_for_file(many_pdf) >= 0
        assert svc.cancel_all() >= 0
    finally:
        svc.shutdown(timeout=2.0)


# ---------------------------------------------------------------------------
# 5. Common Reusable Widgets
# ---------------------------------------------------------------------------


def test_common_widgets_render_and_theme_switch(qapp: QApplication) -> None:
    mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    mgr.apply_to_app(qapp)

    host = QWidget()
    host.resize(640, 560)
    lay = QVBoxLayout(host)

    header = PageHeaderBar("转换工作台", "支持批量拖拽与逐页 OCR 预检")
    badge = StatusBadge("就绪", tone="ok")
    header.add_meta_widget(badge)
    icon_btn = IconButton("settings", tooltip="打开设置", theme=LIGHT_TOKENS)
    header.add_action_widget(icon_btn)
    lay.addWidget(header)

    seg = SegmentedControl(
        [("flowing", "流式编辑", "file-word"), ("exact", "版面保真", "layers")],
        current="flowing",
        theme=LIGHT_TOKENS,
    )
    seg_events: list[str] = []
    seg.current_changed.connect(seg_events.append)
    seg.set_current_key("exact", emit=True)
    assert seg.current_key() == "exact"
    assert seg_events == ["exact"]
    lay.addWidget(seg)

    card = CardFrame("文档预检摘要", "已检测到 2 页扫描件", interactive=True)
    card.add_widget(QLabel("示例卡片内容"))
    lay.addWidget(card)

    collapsible = CollapsibleSection("高级选项", expanded=False, summary="已开启去水印", theme=LIGHT_TOKENS)
    collapsible.add_widget(QLabel("表格跨页合并"))
    toggled_states: list[bool] = []
    collapsible.toggled.connect(toggled_states.append)
    assert collapsible.is_expanded() is False
    collapsible.set_expanded(True, emit=True)
    assert collapsible.is_expanded() is True
    assert toggled_states == [True]
    lay.addWidget(collapsible)

    banner = BannerWidget("检测到扫描页，将自动启用 Windows 离线 OCR", tone="warn", action_text="查看详情", dismissible=True)
    lay.addWidget(banner)

    lay.addWidget(Divider(Qt.Orientation.Horizontal))

    empty = EmptyStateWidget("upload", "拖入 PDF 开始转换", "支持多文件与加密文件解锁", theme=LIGHT_TOKENS)
    empty.add_action("选择 PDF 文件", variant="primary", icon_name="plus")
    lay.addWidget(empty)

    toast = ToastNotification(host, theme=LIGHT_TOKENS)
    toast.show_message("已添加 3 个 PDF 文件", tone="ok", duration_ms=0)

    # Render in Light then switch to Dark
    host.show()
    QCoreApplication.processEvents()
    pm_light = host.grab()
    assert not pm_light.isNull() and pm_light.width() >= 640

    dark_tokens = mgr.set_theme(ThemeMode.DARK)
    for w in (badge, icon_btn, seg, collapsible, banner, empty, toast):
        w.apply_theme(dark_tokens)
    badge.set_badge("转换失败", tone="err")
    assert badge.tone == "err"

    QCoreApplication.processEvents()
    pm_dark = host.grab()
    assert not pm_dark.isNull() and pm_dark.width() >= 640
    host.close()


def test_preview_service_silhouette_and_auto_suggest(qapp: QApplication, tmp_path: Path) -> None:
    import pymupdf
    from inkflow_pdf.core.models import PageAnalysis, PageType, RecognitionZones
    from inkflow_pdf.ui.contracts import PREVIEW_MAX_EDGE_SILHOUETTE

    pdf_path = tmp_path / "book_16p.pdf"
    doc = pymupdf.open()
    try:
        for i in range(16):
            # Page 3 is landscape spread; Page 4 is blank; rest are portrait with header/body/footer
            if i == 3:
                page = doc.new_page(width=842, height=595)
            else:
                page = doc.new_page(width=595, height=842)
            if i != 4:
                page.insert_text((72, 42), f"Chapter {i + 1} Header", fontsize=10)
                for line in range(10):
                    page.insert_text((72, 140 + line * 48), f"Body content line {line + 1} on page {i + 1}", fontsize=13)
                page.insert_text((280, 810), f"- {i + 1} -", fontsize=10)
        doc.save(str(pdf_path))
    finally:
        doc.close()

    analyses = [
        PageAnalysis(
            page_index=i,
            width_pt=842.0 if i == 3 else 595.0,
            height_pt=595.0 if i == 3 else 842.0,
            page_type=PageType.BLANK if i == 4 else PageType.NATIVE,
        )
        for i in range(16)
    ]

    svc = PreviewService()
    try:
        t0 = time.perf_counter()
        img_light = svc.render_page_sync(
            pdf_path,
            0,
            kind=PreviewKind.SILHOUETTE,
            is_dark=False,
            page_analyses=analyses,
        )
        elapsed = time.perf_counter() - t0
        assert not img_light.isNull()
        assert max(img_light.width(), img_light.height()) <= PREVIEW_MAX_EDGE_SILHOUETTE
        assert elapsed < 3.0

        img_dark = svc.render_page_sync(
            pdf_path,
            0,
            kind=PreviewKind.SILHOUETTE,
            is_dark=True,
            page_analyses=analyses,
        )
        assert not img_dark.isNull()
        assert max(img_dark.width(), img_dark.height()) <= PREVIEW_MAX_EDGE_SILHOUETTE
        # Light paper corner vs dark canvas corner
        assert img_light.pixelColor(2, 2).lightness() > 200
        assert img_dark.pixelColor(2, 2).lightness() < 60

        sil_events: list[tuple[str, str, QImage, object]] = []
        svc.silhouette_ready.connect(
            lambda rid, iid, _fp, img, zones: sil_events.append((rid, iid, img, zones))
        )
        rid = svc.request_silhouette_and_suggestion(
            "item-sil-1",
            pdf_path,
            password="",
            page_analyses=analyses,
            is_dark=False,
        )
        assert _process_until(lambda: any(r == rid for r, _, _, _ in sil_events))
        _, iid, sil_img, suggested = next(e for e in sil_events if e[0] == rid)
        assert iid == "item-sil-1"
        assert not sil_img.isNull()
        assert isinstance(suggested, RecognitionZones)
        assert 0.0 <= suggested.body.x0 < suggested.body.x1 <= 1.0
        assert 0.0 <= suggested.body.y0 < suggested.body.y1 <= 1.0
    finally:
        svc.shutdown(timeout=2.0)


def test_theme_manager_scoped_windows_about_to_change_and_cache(qapp: QApplication) -> None:
    from dataclasses import replace

    # build_stylesheet caches standard tokens and isolates custom ThemeTokens
    qss_light_1 = build_stylesheet(LIGHT_TOKENS)
    qss_light_2 = build_stylesheet(LIGHT_TOKENS)
    assert qss_light_1 is qss_light_2
    custom_tokens = replace(LIGHT_TOKENS, bg_canvas="#EFEFEF", accent="#123456")
    qss_custom = build_stylesheet(custom_tokens)
    assert "#EFEFEF" in qss_custom
    assert "#123456" in qss_custom
    assert qss_custom != qss_light_1

    # Scoped ThemeManager with register_window clears qapp.styleSheet() and updates window directly
    mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    mgr.apply_to_app(qapp)
    assert "#FAFAFA" in qapp.styleSheet()

    win = QWidget()
    events: list[tuple[str, str]] = []
    mgr.theme_about_to_change.connect(lambda t: events.append(("about", t.name)))
    mgr.theme_changed.connect(lambda t: events.append(("changed", t.name)))

    mgr.register_window(win)
    assert qapp.styleSheet() == ""
    assert "#FAFAFA" in win.styleSheet()

    mgr.set_theme(ThemeMode.DARK)
    assert events == [("about", "dark"), ("changed", "dark")]
    assert qapp.styleSheet() == ""
    assert "#111216" in win.styleSheet()

    mgr.unregister_window(win)
    win.close()

    # Standalone ThemeManager without registered windows still updates qapp.styleSheet()
    standalone_mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    standalone_mgr.apply_to_app(qapp)
    assert "#FAFAFA" in qapp.styleSheet()
    standalone_mgr.set_theme(ThemeMode.DARK)
    assert "#111216" in qapp.styleSheet()


def test_segmented_control_pill_animation_and_text_visibility(qapp: QApplication) -> None:
    mgr = ThemeManager(mode=ThemeMode.LIGHT, app=qapp)
    mgr.apply_to_app(qapp)

    host = QWidget()
    host.resize(420, 100)
    lay = QVBoxLayout(host)
    seg = SegmentedControl(
        [("config", "转换配置"), ("preview", "页面预览"), ("advanced", "高级选项")],
        current="config",
        theme=LIGHT_TOKENS,
        parent=host,
    )
    lay.addWidget(seg)
    host.show()
    QCoreApplication.processEvents()

    btn_a = seg.button("config")
    btn_c = seg.button("advanced")
    assert btn_a is not None and btn_c is not None
    start_rect = QRectF(btn_a.geometry())
    target_rect = QRectF(btn_c.geometry())
    assert seg.pill_rect() == start_rect
    assert target_rect.x() > start_rect.x() + 40.0

    # Enable animation explicitly under offscreen and trigger click transition
    seg.set_animation_enabled(True)
    observed_x: list[float] = []
    btn_c.click()

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        QCoreApplication.processEvents(QEventLoop.ProcessEventsFlag.AllEvents, 5)
        cur_x = seg.pill_rect().x()
        observed_x.append(cur_x)
        if seg.pill_rect() == target_rect:
            break
        time.sleep(0.008)

    assert seg.pill_rect() == target_rect
    assert any(start_rect.x() < x < target_rect.x() for x in observed_x), (
        f"Expected intermediate pill x between {start_rect.x()} and {target_rect.x()}, got {observed_x}"
    )

    # Verify checked button text remains visible above the painted pill
    QCoreApplication.processEvents()
    img = seg.grab().toImage()
    g_c = btn_c.geometry()
    dark_text_pixels = sum(
        1
        for y in range(g_c.top() + 4, g_c.bottom() - 4)
        for x in range(g_c.left() + 8, g_c.right() - 8)
        if max(img.pixelColor(x, y).red(), img.pixelColor(x, y).green(), img.pixelColor(x, y).blue()) < 100
    )
    assert dark_text_pixels >= 15, f"Expected visible button label pixels above pill, got {dark_text_pixels}"

    host.close()


def test_win32_dwm_frame_state_interpolation_and_defer_sync(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    from PySide6.QtWidgets import QMainWindow
    from inkflow_pdf.ui import win32_style as ws

    # 1. lerp_hex_color at 0.0 / 0.5 / 1.0, out-of-bounds clamp, and 3-digit hex
    assert ws.lerp_hex_color("#000000", "#FFFFFF", 0.0) == "#000000"
    assert ws.lerp_hex_color("#000000", "#FFFFFF", 1.0) == "#FFFFFF"
    assert ws.lerp_hex_color("#000000", "#FEFEFE", 0.5) == "#7F7F7F"
    assert ws.lerp_hex_color("#112233", "#AABBCC", -0.5) == "#112233"
    assert ws.lerp_hex_color("#112233", "#AABBCC", 1.5) == "#AABBCC"
    assert ws.lerp_hex_color("#000", "#FFF", 1.0) == "#FFFFFF"

    # 2. DwmFrameState.from_tokens
    light_state = ws.DwmFrameState.from_tokens(LIGHT_TOKENS)
    dark_state = ws.DwmFrameState.from_tokens(DARK_TOKENS)
    assert light_state.caption == LIGHT_TOKENS.win32_caption
    assert light_state.border == LIGHT_TOKENS.win32_border
    assert light_state.text == LIGHT_TOKENS.text_primary
    assert light_state.is_dark is False
    assert dark_state.caption == DARK_TOKENS.win32_caption
    assert dark_state.border == DARK_TOKENS.win32_border
    assert dark_state.text == DARK_TOKENS.text_primary
    assert dark_state.is_dark is True

    # 3. Mock Win11 native platform + dwmapi/user32 to verify interpolation & dark flip
    dwm_calls: list[tuple[int, int, int]] = []

    class _FakeDwmApi:
        def DwmSetWindowAttribute(
            self, hwnd: int, attr: int, ptr: object, size: int
        ) -> int:
            val = int(ctypes.cast(ptr, ctypes.POINTER(ctypes.c_uint32)).contents.value)
            dwm_calls.append((int(hwnd), int(attr), val))
            return 0

    class _FakeUser32:
        def IsWindow(self, hwnd: int) -> bool:
            return bool(hwnd)

        def SetWindowPos(self, *args: object) -> bool:
            return True

    monkeypatch.setattr(ws, "is_windows_native_platform", lambda: True)
    monkeypatch.setattr(ws, "_get_windows_build", lambda: 22631)
    monkeypatch.setattr(ws, "_load_win32_dlls", lambda: (_FakeDwmApi(), _FakeUser32()))
    monkeypatch.setattr(ws, "_LAST_APPLIED_DWM_THEME", {})
    monkeypatch.setattr(ws, "_LAST_APPLIED_DWM_STATE", {})

    class _DeferrableWindow(QMainWindow):
        def __init__(self) -> None:
            super().__init__()
            self.defer_sync = False

        def defers_native_titlebar_sync(self) -> bool:
            return self.defer_sync

    win = _DeferrableWindow()
    win.show()
    QCoreApplication.processEvents()
    hwnd = int(win.winId())

    try:
        assert ws.apply_win32_window_theme(win, LIGHT_TOKENS, force=True) is True
        dwm_calls.clear()

        # Progress 0.25 (< 0.5): caption/border interpolate, dark mode NOT flipped
        s_25 = ws.interpolate_win32_window_theme(win, light_state, dark_state, 0.25)
        assert s_25.is_dark is False
        assert s_25.caption == ws.lerp_hex_color(light_state.caption, dark_state.caption, 0.25)
        assert s_25.border == ws.lerp_hex_color(light_state.border, dark_state.border, 0.25)
        attrs_25 = {attr: val for _, attr, val in dwm_calls}
        assert ws.DWMWA_USE_IMMERSIVE_DARK_MODE not in attrs_25
        assert attrs_25[ws.DWMWA_CAPTION_COLOR] == hex_to_colorref(s_25.caption)
        assert attrs_25[ws.DWMWA_BORDER_COLOR] == hex_to_colorref(s_25.border)
        assert hwnd not in ws._LAST_APPLIED_DWM_THEME

        # Progress 0.60 (>= 0.5): dark mode flips AND caption/border continue interpolating
        dwm_calls.clear()
        s_60 = ws.interpolate_win32_window_theme(win, light_state, dark_state, 0.60)
        assert s_60.is_dark is True
        attrs_60 = {attr: val for _, attr, val in dwm_calls}
        assert attrs_60[ws.DWMWA_USE_IMMERSIVE_DARK_MODE] == 1
        assert attrs_60[ws.DWMWA_CAPTION_COLOR] == hex_to_colorref(s_60.caption)
        assert attrs_60[ws.DWMWA_BORDER_COLOR] == hex_to_colorref(s_60.border)

        # Progress 1.0: reaches exact dark state
        dwm_calls.clear()
        s_100 = ws.interpolate_win32_window_theme(win, light_state, dark_state, 1.0)
        assert s_100 == dark_state
        attrs_100 = {attr: val for _, attr, val in dwm_calls}
        assert attrs_100[ws.DWMWA_CAPTION_COLOR] == hex_to_colorref(dark_state.caption)
        assert attrs_100[ws.DWMWA_BORDER_COLOR] == hex_to_colorref(dark_state.border)

        # 4. sync_win32_theme skips windows with defers_native_titlebar_sync() == True
        styler = install_win32_window_styler(qapp, DARK_TOKENS)
        assert styler is not None
        dwm_calls.clear()
        win.defer_sync = True
        synced_deferred = sync_win32_theme(LIGHT_TOKENS)
        assert not any(h == hwnd for h, _, _ in dwm_calls)
        if sys.platform == "darwin":
            assert synced_deferred == 0

        win.defer_sync = False
        synced_now = sync_win32_theme(LIGHT_TOKENS)
        if sys.platform != "darwin":
            assert synced_now >= 1
            assert any(h == hwnd for h, _, _ in dwm_calls)
    finally:
        win.close()
