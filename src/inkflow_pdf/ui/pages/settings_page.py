"""Preferences & OCR configuration page backed by ``ConfigManager``."""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, Optional
import uuid

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from inkflow_pdf import __version__
from inkflow_pdf.core import models as core_models
from inkflow_pdf.core.config import (
    VALID_AFTER_CONVERT_ACTIONS,
    AppConfig,
    ConfigManager,
)
from inkflow_pdf.core.fs_utils import (
    get_app_data_dir,
    is_portable_mode,
    safe_remove,
    set_portable_mode,
)
from inkflow_pdf.core.models import ConflictPolicy, ConvertMode, PresetId
from inkflow_pdf.core.presets import list_presets
from inkflow_pdf.ui.contracts import ThemeMode, ThemeTokens
from inkflow_pdf.ui.icons import get_brand_pixmap, get_icon
from inkflow_pdf.ui.theme import get_theme_manager, resolve_theme_tokens
from inkflow_pdf.ui.widgets.common import (
    BannerWidget,
    CardFrame,
    Divider,
    PageHeaderBar,
    SegmentedControl,
    StatusBadge,
)

APP_NAME = "EdiTool"
APP_SUBTITLE = "PDF 转 Word"
DEFAULT_OCR_HUB_URL = ""
OCR_HUB_URL_PLACEHOLDER = "如 192.168.1.10:18620"
OCR_HUB_REPO_URL = "https://github.com/yellowdking/ocr-hub"
OCR_HUB_DOCKER_CMD = (
    "docker run -d --name ocr-hub -p 18620:18620 "
    "-v ocr-models:/opt/ocr-hub/models --restart unless-stopped bbplin/ocr-hub:latest"
)
OCR_HUB_GUIDE_HINT = (
    "默认端口 18620，启动后在上方填入 IP:18620 并点击「测试」；"
    "未设置 OCR_API_KEY 时访问密钥留空即可。"
)

_OFFICIAL_HOST_SHA256 = "c7bbc796014dcf5f41dc58d4c096d73b79f7d141e0e114ed3162a1a4d882c909"
_IPV4_TOKEN_RE = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_LEGACY_LOOPBACK_URLS = frozenset({"127.0.0.1:18620", "http://127.0.0.1:18620"})

_LANG_FRIENDLY_NAMES: dict[str, str] = {
    "zh-hans-cn": "简体中文",
    "zh-hans": "简体中文",
    "zh-cn": "简体中文",
    "zh-sg": "简体中文",
    "zh-hant-tw": "繁体中文",
    "zh-hant-hk": "繁体中文",
    "zh-hant": "繁体中文",
    "zh-tw": "繁体中文",
    "zh-hk": "繁体中文",
    "en-us": "英语",
    "en-gb": "英语",
    "en": "英语",
    "ja": "日语",
    "ja-jp": "日语",
    "ko": "韩语",
    "ko-kr": "韩语",
    "system-profile": "系统默认",
}

_OCR_MISSING_CN_HINT = "未安装中文识别语言包"
_OCR_UNAVAILABLE_HINT = "未检测到本地识别语言包"

_ALLOWED_HUB_ERRORS = frozenset(
    {
        "请填写地址",
        "未连接",
        "连接超时",
        "请求超时",
        "认证失败",
        "密钥错误",
        "禁止访问",
        "请求受限",
        "地址无效",
        "服务异常",
    }
)


def _extract_url_host(raw: str) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return ""
    if "://" in s:
        s = s.split("://", 1)[1]
    authority = s.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    host_port = authority.rsplit("@", 1)[-1]
    if host_port.startswith("[") and "]" in host_port:
        return host_port[1 : host_port.index("]")]
    return host_port.split(":", 1)[0].strip()


def _is_official_hub_url(raw_url: str) -> bool:
    s = str(raw_url or "").strip().lower()
    if not s:
        return False
    cand_host = _extract_url_host(s)
    if cand_host and hashlib.sha256(cand_host.encode("utf-8")).hexdigest() == _OFFICIAL_HOST_SHA256:
        return True
    for token in _IPV4_TOKEN_RE.findall(s):
        if hashlib.sha256(token.encode("utf-8")).hexdigest() == _OFFICIAL_HOST_SHA256:
            return True
    try:
        from inkflow_pdf.engine import ocr as _ocr_mod

        off_raw = str(getattr(_ocr_mod, "OFFICIAL_OCR_HUB_URL", "") or "")
        off_host = _extract_url_host(off_raw)
        if off_host and off_host in s:
            return True
    except Exception:
        pass
    return False


def _sanitize_custom_hub_url(raw_url: Any, provider_key: str) -> str:
    cleaned = str(raw_url or "").strip()
    if not cleaned:
        return ""
    if _is_official_hub_url(cleaned):
        return ""
    if provider_key != "ocr_hub" and cleaned.rstrip("/").lower() in _LEGACY_LOOPBACK_URLS:
        return ""
    return cleaned


@dataclass
class OcrStatusInfo:
    """Snapshot of local offline OCR availability."""

    available: bool = False
    has_chinese: bool = False
    languages: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass
class _FallbackHubProbeResult:
    """Fallback probe payload when ``engine.ocr.probe_ocr_hub`` is unavailable."""

    ok: bool = False
    latency_ms: int = 0
    message: str = ""
    version: str = ""


def probe_winrt_ocr_status() -> OcrStatusInfo:
    """Lightweight read-only probe of local offline OCR language packs."""
    if sys.platform == "darwin":
        try:
            from inkflow_pdf.engine.ocr.vision_ocr import VisionOCRBackend

            backend = VisionOCRBackend()
            try:
                avail = bool(backend.is_available())
                langs = (
                    list(backend.available_languages())
                    if hasattr(backend, "available_languages")
                    else (["zh-Hans", "zh-Hant", "en-US"] if avail else [])
                )
            finally:
                if hasattr(backend, "close"):
                    backend.close()
            has_cn = any(t.lower().startswith("zh") for t in langs)
            if avail:
                return OcrStatusInfo(
                    available=True,
                    has_chinese=has_cn,
                    languages=langs,
                    reason="" if has_cn else _OCR_MISSING_CN_HINT,
                )
        except Exception:
            pass
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )
    if sys.platform != "win32":
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )
    try:
        from winrt.windows.media.ocr import OcrEngine

        langs: list[str] = []
        for lang_obj in OcrEngine.available_recognizer_languages:
            tag = str(getattr(lang_obj, "language_tag", "") or "").strip()
            if not tag:
                continue
            try:
                if OcrEngine.is_language_supported(lang_obj):
                    langs.append(tag)
            except Exception:
                langs.append(tag)

        has_cn = any(t.lower().startswith("zh") for t in langs)
        if langs:
            return OcrStatusInfo(
                available=True,
                has_chinese=has_cn,
                languages=langs,
                reason="" if has_cn else _OCR_MISSING_CN_HINT,
            )

        try:
            if OcrEngine.try_create_from_user_profile_languages() is not None:
                return OcrStatusInfo(
                    available=True,
                    has_chinese=False,
                    languages=["system-profile"],
                    reason=_OCR_MISSING_CN_HINT,
                )
        except Exception:
            pass

        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )
    except Exception:
        return OcrStatusInfo(
            available=False,
            has_chinese=False,
            languages=[],
            reason=_OCR_UNAVAILABLE_HINT,
        )


def probe_ocr_hub(
    url: str = "",
    api_key: str = "",
    timeout: float = 6.0,
    *,
    use_official: bool = False,
) -> Any:
    """Invoke ``inkflow_pdf.engine.ocr.probe_ocr_hub`` with strict custom vs official routing."""
    cleaned = str(url or "").strip()
    if not use_official:
        if not cleaned or _is_official_hub_url(cleaned):
            return _FallbackHubProbeResult(ok=False, latency_ms=0, message="请填写地址")

    ocr_mod: Any = None
    hub_mod: Any = None
    fn: Any = None
    try:
        from inkflow_pdf.engine import ocr as _ocr_mod

        ocr_mod = _ocr_mod
        fn = getattr(ocr_mod, "probe_ocr_hub", None)
        if fn is None or use_official:
            try:
                from inkflow_pdf.engine.ocr import ocr_hub as _hub_mod  # type: ignore[import-not-found]

                hub_mod = _hub_mod
                if fn is None:
                    fn = getattr(hub_mod, "probe_ocr_hub", None)
            except Exception:
                hub_mod = None
    except Exception:
        return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")

    if use_official:
        if callable(fn):
            try:
                return fn("", api_key="", timeout=timeout, use_official=True)
            except TypeError:
                official_target = str(
                    os.environ.get("EDITOOL_OCR_HUB_URL")
                    or os.environ.get("OCR_HUB_URL")
                    or getattr(ocr_mod, "OFFICIAL_OCR_HUB_URL", "")
                    or getattr(hub_mod, "OFFICIAL_OCR_HUB_URL", "")
                    or ""
                ).strip()
                fn_mod = str(getattr(fn, "__module__", "") or "")
                if not official_target and fn_mod.startswith("inkflow_pdf.engine.ocr"):
                    return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")
                try:
                    return fn(official_target, api_key="", timeout=timeout)
                except Exception:
                    return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")
            except Exception:
                return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")
        return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")

    if callable(fn):
        try:
            return fn(cleaned, api_key=api_key, timeout=timeout, use_official=False)
        except TypeError:
            try:
                return fn(cleaned, api_key=api_key, timeout=timeout)
            except Exception:
                return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")
        except Exception:
            return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")

    if "://" in cleaned:
        scheme, _, rest = cleaned.partition("://")
        if scheme.lower() not in ("http", "https", "ocrhub", "ocrhubs") or not rest.strip("/"):
            return _FallbackHubProbeResult(ok=False, latency_ms=0, message="地址无效")
    elif cleaned.startswith(":"):
        return _FallbackHubProbeResult(ok=False, latency_ms=0, message="地址无效")

    return _FallbackHubProbeResult(ok=False, latency_ms=0, message="未连接")


def _format_hub_probe_text(ok: bool, latency_ms: int, raw_message: str) -> str:
    """Normalize OCR Hub probe results to concise minimalist status text."""
    if ok:
        return f"已连通 {max(0, int(latency_ms))}ms"

    msg = str(raw_message or "").strip()
    if msg in _ALLOWED_HUB_ERRORS:
        return msg

    lower = msg.lower()
    if "超时" in msg or "timeout" in lower or "timed out" in lower:
        return "连接超时"
    if "认证" in msg or "密钥" in msg or "401" in lower or "auth" in lower or "signature" in lower:
        return "认证失败"
    if "禁止" in msg or "403" in lower or "forbidden" in lower:
        return "禁止访问"
    if "受限" in msg or "频繁" in msg or "429" in lower or "rate" in lower:
        return "请求受限"
    if "地址" in msg or "无效" in msg or "invalid" in lower or "url" in lower:
        return "地址无效"
    if "异常" in msg or "500" in lower or "502" in lower or "503" in lower:
        return "服务异常"
    return "未连接"


def _current_tokens(theme: Optional[ThemeTokens | ThemeMode | str] = None) -> ThemeTokens:
    if theme is not None:
        return resolve_theme_tokens(theme)
    mgr = get_theme_manager()
    if mgr is not None:
        return mgr.tokens
    return resolve_theme_tokens(ThemeMode.LIGHT)


def _format_lang_tag(tag: str) -> str:
    norm = str(tag or "").strip().lower()
    if not norm:
        return ""
    if norm in _LANG_FRIENDLY_NAMES:
        return _LANG_FRIENDLY_NAMES[norm]
    if norm.startswith(("zh-hant", "zh-tw", "zh-hk", "zh-mo")):
        return "繁体中文"
    if norm.startswith("zh"):
        return "简体中文"
    if norm.startswith("en"):
        return "英语"
    if norm.startswith("ja"):
        return "日语"
    if norm.startswith("ko"):
        return "韩语"
    if norm.startswith("fr"):
        return "法语"
    if norm.startswith("de"):
        return "德语"
    if norm.startswith("es"):
        return "西班牙语"
    if norm.startswith("ru"):
        return "俄语"
    return "其他语言"


def _normalize_provider_key(raw: Any) -> str:
    val = getattr(raw, "value", raw)
    s = str(val or "auto").strip().lower()
    if s == "winrt":
        return "local"
    if s == "custom":
        return "ocr_hub"
    return s if s in ("auto", "official", "ocr_hub", "local") else "auto"


def _normalize_hub_model(raw: Any) -> str:
    s = str(raw or "fast").strip().lower()
    return s if s in ("accurate", "fast") else "fast"


class SettingsPage(QWidget):
    """Scrollable card-based settings page synced with ``ConfigManager``."""

    config_changed = Signal(object)  # AppConfig
    theme_mode_changed = Signal(object)  # ThemeMode
    max_workers_changed = Signal(int)
    after_convert_action_changed = Signal(str)
    portable_mode_changed = Signal(bool, str)
    toast_requested = Signal(str, str)
    open_data_dir_requested = Signal(str)
    ocr_hub_probed = Signal(bool, str)
    _hub_probe_finished = Signal(int, bool, int, str)

    def __init__(
        self,
        config_manager: Optional[ConfigManager] = None,
        *,
        theme: Optional[ThemeTokens | ThemeMode | str] = None,
        probe_ocr_on_init: bool = True,
        parent: Optional[QWidget] = None,
    ) -> None:
        super().__init__(parent)
        self._config_manager = config_manager or ConfigManager()
        self._tokens = _current_tokens(theme)
        self._loading = False
        self._ocr_status = OcrStatusInfo()
        self._ocr_status_checked = False
        self._hub_probe_seq = 0

        self._copy_feedback_timer = QTimer(self)
        self._copy_feedback_timer.setSingleShot(True)
        self._copy_feedback_timer.timeout.connect(self._reset_copy_cmd_button)

        self._hub_probe_finished.connect(self._on_hub_probe_finished)

        self._build_ui()
        self.load_from_config(self._config_manager.config)
        self.refresh_portable_status()
        if probe_ocr_on_init:
            self.refresh_ocr_status()

    @property
    def config_manager(self) -> ConfigManager:
        return self._config_manager

    @property
    def ocr_status(self) -> OcrStatusInfo:
        return self._ocr_status

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._header = PageHeaderBar(
            "设置",
            subtitle="",
            parent=self,
        )
        root.addWidget(self._header)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)

        self._scroll_host = QWidget(self._scroll)
        self._scroll_host.setObjectName("SettingsScrollHost")
        self._scroll_host.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._scroll_host.setAutoFillBackground(True)
        outer_row = QHBoxLayout(self._scroll_host)
        outer_row.setContentsMargins(24, 18, 24, 24)
        outer_row.setSpacing(0)

        self._cards_container = QWidget(self._scroll_host)
        self._cards_container.setObjectName("SettingsCardsContainer")
        self._cards_container.setMaximumWidth(860)
        self._cards_container.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )

        col = QVBoxLayout(self._cards_container)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(14)

        self._cards: list[CardFrame] = [
            self._build_appearance_card(col, self._cards_container),
            self._build_defaults_card(col, self._cards_container),
            self._build_performance_card(col, self._cards_container),
            self._build_ocr_card(col, self._cards_container),
            self._build_storage_about_card(col, self._cards_container),
        ]
        col.addStretch(1)

        outer_row.addWidget(self._cards_container, 1)
        outer_row.addStretch(0)

        self._scroll.setWidget(self._scroll_host)
        root.addWidget(self._scroll, 1)

    # ------------------------------------------------------------------
    # Card Builders (strict parent=card, zero WA_NativeWindow)
    # ------------------------------------------------------------------

    def _build_appearance_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("外观", "", parent=parent)
        self._theme_segment = SegmentedControl(
            [
                (ThemeMode.SYSTEM.value, "跟随系统", "monitor"),
                (ThemeMode.LIGHT.value, "浅色", "sun"),
                (ThemeMode.DARK.value, "深色", "moon"),
            ],
            current=ThemeMode.SYSTEM.value,
            theme=self._tokens,
            parent=card,
        )
        self._theme_segment.current_changed.connect(self._on_theme_selected)
        card.add_widget(self._theme_segment)
        parent_layout.addWidget(card)
        return card

    def _build_defaults_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("默认策略", "", parent=parent)
        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        grid.setColumnMinimumWidth(0, 118)
        grid.setColumnStretch(1, 1)

        # Row 0: output dir strategy
        lbl_out = QLabel("输出位置", card)
        lbl_out.setProperty("role", "subtitle")
        self._out_mode_segment = SegmentedControl(
            [("source", "原文件目录"), ("custom", "指定目录")],
            current="source",
            theme=self._tokens,
            parent=card,
        )
        self._out_mode_segment.current_changed.connect(self._on_output_mode_changed)
        grid.addWidget(lbl_out, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._out_mode_segment, 0, 1)

        # Row 1: custom output directory picker
        lbl_dir = QLabel("输出目录", card)
        lbl_dir.setProperty("role", "subtitle")
        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.setSpacing(8)
        self._out_dir_edit = QLineEdit(card)
        self._out_dir_edit.setPlaceholderText("默认与源文件同目录")
        self._out_dir_edit.editingFinished.connect(self._on_control_changed)
        dir_row.addWidget(self._out_dir_edit, 1)

        self._browse_dir_btn = QPushButton("选择目录", card)
        self._browse_dir_btn.setProperty("size", "sm")
        self._browse_dir_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._browse_dir_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._browse_dir_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._browse_dir_btn.setIconSize(QSize(14, 14))
        self._browse_dir_btn.clicked.connect(self._on_browse_output_dir)
        dir_row.addWidget(self._browse_dir_btn, 0)

        grid.addWidget(lbl_dir, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addLayout(dir_row, 1, 1)

        # Row 2: conflict policy
        lbl_conflict = QLabel("同名文件", card)
        lbl_conflict.setProperty("role", "subtitle")
        self._conflict_combo = QComboBox(card)
        self._conflict_combo.addItem("自动重命名", ConflictPolicy.AUTO_RENAME.value)
        self._conflict_combo.addItem("覆盖已有文件", ConflictPolicy.OVERWRITE.value)
        self._conflict_combo.addItem("跳过已有文件", ConflictPolicy.SKIP.value)
        self._conflict_combo.currentIndexChanged.connect(self._on_control_changed)
        grid.addWidget(lbl_conflict, 2, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._conflict_combo, 2, 1)

        # Row 3: default convert mode
        lbl_mode = QLabel("转换模式", card)
        lbl_mode.setProperty("role", "subtitle")
        self._mode_segment = SegmentedControl(
            [
                (ConvertMode.FLOWING.value, "流式文档"),
                (ConvertMode.EXACT.value, "精准版面"),
            ],
            current=ConvertMode.FLOWING.value,
            theme=self._tokens,
            parent=card,
        )
        self._mode_segment.current_changed.connect(self._on_control_changed)
        grid.addWidget(lbl_mode, 3, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._mode_segment, 3, 1)

        # Row 4: default preset
        lbl_preset = QLabel("场景预设", card)
        lbl_preset.setProperty("role", "subtitle")
        self._preset_combo = QComboBox(card)
        for spec in list_presets():
            self._preset_combo.addItem(spec.name_zh, spec.id.value)
        self._preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        grid.addWidget(lbl_preset, 4, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._preset_combo, 4, 1)

        # Row 5: three-state post-conversion action
        lbl_after = QLabel("完成后", card)
        lbl_after.setProperty("role", "subtitle")
        self._after_action_combo = QComboBox(card)
        self._after_action_combo.addItem("无", "none")
        self._after_action_combo.addItem("打开文档", "open_word_single")
        self._after_action_combo.addItem("打开目录", "open_dir")
        self._after_action_combo.currentIndexChanged.connect(self._on_after_action_changed)
        grid.addWidget(lbl_after, 5, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._after_action_combo, 5, 1)

        card.add_layout(grid)
        parent_layout.addWidget(card)
        return card

    def _build_performance_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("并发", "", parent=parent)
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(14)

        lbl = QLabel("并发数", card)
        lbl.setProperty("role", "subtitle")
        lbl.setMinimumWidth(118)
        row.addWidget(lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._workers_segment = SegmentedControl(
            [
                ("1", "1"),
                ("2", "2"),
            ],
            current="1",
            theme=self._tokens,
            parent=card,
        )
        self._workers_segment.current_changed.connect(self._on_workers_changed)
        row.addWidget(self._workers_segment, 1)
        card.add_layout(row)

        parent_layout.addWidget(card)
        return card

    def _build_ocr_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("OCR", "", parent=parent)

        grid = QGridLayout()
        grid.setContentsMargins(0, 2, 0, 0)
        grid.setHorizontalSpacing(14)
        grid.setVerticalSpacing(10)
        grid.setColumnMinimumWidth(0, 118)
        grid.setColumnStretch(1, 1)

        # Row 0: OCR provider selector (4-state minimalist controls)
        self._lbl_ocr_provider = QLabel("识别引擎", card)
        self._lbl_ocr_provider.setProperty("role", "subtitle")
        self._ocr_provider_segment = SegmentedControl(
            [
                ("auto", "自动"),
                ("official", "官方服务"),
                ("ocr_hub", "自定义"),
                ("local", "本地离线"),
            ],
            current="auto",
            theme=self._tokens,
            parent=card,
        )
        self._ocr_provider_segment.current_changed.connect(self._on_ocr_provider_changed)
        grid.addWidget(self._lbl_ocr_provider, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._ocr_provider_segment, 0, 1)

        # Row 1: Official node label OR custom endpoint + async connectivity test
        self._lbl_ocr_hub_url = QLabel("服务节点", card)
        self._lbl_ocr_hub_url.setProperty("role", "subtitle")
        hub_url_row = QHBoxLayout()
        hub_url_row.setContentsMargins(0, 0, 0, 0)
        hub_url_row.setSpacing(8)

        self._ocr_official_lbl = QLabel("官方默认", card)
        self._ocr_official_lbl.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        hub_url_row.addWidget(self._ocr_official_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_hub_url_edit = QLineEdit(card)
        self._ocr_hub_url_edit.setText("")
        self._ocr_hub_url_edit.setPlaceholderText(OCR_HUB_URL_PLACEHOLDER)
        self._ocr_hub_url_edit.textChanged.connect(self._on_ocr_hub_url_text_changed)
        self._ocr_hub_url_edit.editingFinished.connect(self._on_control_changed)
        hub_url_row.addWidget(self._ocr_hub_url_edit, 1)

        self._ocr_hub_test_btn = QPushButton("测试", card)
        self._ocr_hub_test_btn.setProperty("size", "sm")
        self._ocr_hub_test_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ocr_hub_test_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._ocr_hub_test_btn.clicked.connect(self._on_ocr_hub_test_clicked)
        hub_url_row.addWidget(self._ocr_hub_test_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_hub_status_badge = StatusBadge("", tone="neutral", parent=card)
        self._ocr_hub_status_badge.setVisible(False)
        hub_url_row.addWidget(self._ocr_hub_status_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_official_spacer = QWidget(card)
        self._ocr_official_spacer.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._ocr_official_spacer.setFixedHeight(1)
        self._ocr_official_spacer.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, True
        )
        hub_url_row.addWidget(self._ocr_official_spacer, 1)

        grid.addWidget(self._lbl_ocr_hub_url, 1, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addLayout(hub_url_row, 1, 1)

        # Row 2: Custom OCR Hub access key (strictly hidden on auto/official/local)
        self._lbl_ocr_hub_key = QLabel("访问密钥", card)
        self._lbl_ocr_hub_key.setProperty("role", "subtitle")
        self._ocr_hub_key_edit = QLineEdit(card)
        self._ocr_hub_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._ocr_hub_key_edit.setPlaceholderText("选填")
        self._ocr_hub_key_edit.editingFinished.connect(self._on_control_changed)
        grid.addWidget(self._lbl_ocr_hub_key, 2, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._ocr_hub_key_edit, 2, 1)

        # Row 3: Preferred local language selector
        self._lbl_ocr_lang = QLabel("识别语种", card)
        self._lbl_ocr_lang.setProperty("role", "subtitle")
        self._ocr_lang_combo = QComboBox(card)
        self._ocr_lang_combo.addItem("简体中文", "zh-Hans")
        self._ocr_lang_combo.addItem("繁体中文", "zh-Hant")
        self._ocr_lang_combo.addItem("英语", "en-US")
        self._ocr_lang_combo.currentIndexChanged.connect(self._on_control_changed)
        grid.addWidget(self._lbl_ocr_lang, 3, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self._ocr_lang_combo, 3, 1)

        # Row 4: Local status badge + recheck button
        self._lbl_ocr_local = QLabel("本地状态", card)
        self._lbl_ocr_local.setProperty("role", "subtitle")
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(8)

        self._ocr_badge = StatusBadge("检测中...", tone="neutral", parent=card)
        status_row.addWidget(self._ocr_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_langs_lbl = QLabel("", card)
        self._ocr_langs_lbl.setProperty("role", "muted")
        self._ocr_langs_lbl.setWordWrap(True)
        status_row.addWidget(self._ocr_langs_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_recheck_btn = QPushButton("检测", card)
        self._ocr_recheck_btn.setProperty("size", "sm")
        self._ocr_recheck_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ocr_recheck_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._ocr_recheck_btn.setIcon(get_icon("refresh", 13, theme=self._tokens))
        self._ocr_recheck_btn.setIconSize(QSize(13, 13))
        self._ocr_recheck_btn.clicked.connect(self._on_ocr_recheck_clicked)
        status_row.addWidget(self._ocr_recheck_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        grid.addWidget(self._lbl_ocr_local, 4, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addLayout(status_row, 4, 1)

        card.add_layout(grid)

        # Self-hosted OCR Hub setup guide (strictly visible ONLY in custom 'ocr_hub' mode)
        self._ocr_hub_guide_box = QFrame(card)
        self._ocr_hub_guide_box.setObjectName("OcrHubGuideBox")
        self._ocr_hub_guide_box.setProperty("summaryStrip", True)
        self._ocr_hub_guide_box.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        guide_lay = QVBoxLayout(self._ocr_hub_guide_box)
        guide_lay.setContentsMargins(12, 10, 12, 10)
        guide_lay.setSpacing(8)

        guide_hdr = QHBoxLayout()
        guide_hdr.setContentsMargins(0, 0, 0, 0)
        guide_hdr.setSpacing(10)

        self._ocr_guide_title_lbl = QLabel("自定义服务端搭建说明", self._ocr_hub_guide_box)
        self._ocr_guide_title_lbl.setProperty("role", "section")
        guide_hdr.addWidget(self._ocr_guide_title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        guide_hdr.addStretch(1)

        self._ocr_guide_repo_lbl = QLabel(self._ocr_hub_guide_box)
        self._ocr_guide_repo_lbl.setProperty("role", "subtitle")
        self._ocr_guide_repo_lbl.setTextFormat(Qt.TextFormat.RichText)
        self._ocr_guide_repo_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction
        )
        self._ocr_guide_repo_lbl.setOpenExternalLinks(True)
        self._ocr_guide_repo_lbl.setCursor(Qt.CursorShape.PointingHandCursor)
        guide_hdr.addWidget(self._ocr_guide_repo_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        guide_lay.addLayout(guide_hdr)

        self._ocr_guide_cmd_frame = QFrame(self._ocr_hub_guide_box)
        self._ocr_guide_cmd_frame.setObjectName("OcrHubCmdFrame")
        self._ocr_guide_cmd_frame.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        cmd_lay = QHBoxLayout(self._ocr_guide_cmd_frame)
        cmd_lay.setContentsMargins(10, 7, 8, 7)
        cmd_lay.setSpacing(10)

        self._ocr_guide_cmd_lbl = QLabel(OCR_HUB_DOCKER_CMD, self._ocr_guide_cmd_frame)
        self._ocr_guide_cmd_lbl.setProperty("mono", True)
        self._ocr_guide_cmd_lbl.setProperty("role", "subtitle")
        self._ocr_guide_cmd_lbl.setWordWrap(True)
        self._ocr_guide_cmd_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self._ocr_guide_cmd_lbl.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        cmd_lay.addWidget(self._ocr_guide_cmd_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._ocr_copy_cmd_btn = QPushButton("复制命令", self._ocr_guide_cmd_frame)
        self._ocr_copy_cmd_btn.setProperty("size", "sm")
        self._ocr_copy_cmd_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._ocr_copy_cmd_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._ocr_copy_cmd_btn.setIcon(get_icon("copy", 13, theme=self._tokens))
        self._ocr_copy_cmd_btn.setIconSize(QSize(13, 13))
        self._ocr_copy_cmd_btn.clicked.connect(self._on_copy_ocr_docker_cmd)
        cmd_lay.addWidget(self._ocr_copy_cmd_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        guide_lay.addWidget(self._ocr_guide_cmd_frame)

        self._ocr_guide_hint_lbl = QLabel(OCR_HUB_GUIDE_HINT, self._ocr_hub_guide_box)
        self._ocr_guide_hint_lbl.setProperty("role", "subtitle")
        self._ocr_guide_hint_lbl.setWordWrap(True)
        guide_lay.addWidget(self._ocr_guide_hint_lbl)

        self._refresh_ocr_guide_theme()
        self._ocr_hub_guide_box.setVisible(False)
        card.add_widget(self._ocr_hub_guide_box)

        # Concise missing-language-pack banner (strictly hidden when ready!)
        self._ocr_banner = BannerWidget(
            "",
            tone="warn",
            action_text="语言设置",
            theme=self._tokens,
            parent=card,
        )
        self._ocr_banner.setVisible(False)
        self._ocr_banner.action_clicked.connect(self._on_open_windows_lang_settings)
        card.add_widget(self._ocr_banner)

        parent_layout.addWidget(card)
        return card

    def _build_storage_about_card(self, parent_layout: QVBoxLayout, parent: QWidget) -> CardFrame:
        card = CardFrame("数据与关于", "", parent=parent)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(10)

        lbl_mode = QLabel("运行模式", card)
        lbl_mode.setProperty("role", "subtitle")
        lbl_mode.setMinimumWidth(118)
        mode_row.addWidget(lbl_mode, 0, Qt.AlignmentFlag.AlignVCenter)

        self._portable_badge = StatusBadge("本地模式", tone="neutral", parent=card)
        mode_row.addWidget(self._portable_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        mode_row.addStretch(1)

        self._portable_toggle_btn = QPushButton("开启便携模式", card)
        self._portable_toggle_btn.setProperty("size", "sm")
        self._portable_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._portable_toggle_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._portable_toggle_btn.clicked.connect(self._on_portable_toggle_clicked)
        mode_row.addWidget(self._portable_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        card.add_layout(mode_row)

        self._portable_banner = BannerWidget(
            "",
            tone="info",
            theme=self._tokens,
            parent=card,
        )
        self._portable_banner.setVisible(False)
        card.add_widget(self._portable_banner)

        dir_row = QHBoxLayout()
        dir_row.setContentsMargins(0, 0, 0, 0)
        dir_row.setSpacing(10)

        lbl_data = QLabel("数据目录", card)
        lbl_data.setProperty("role", "subtitle")
        lbl_data.setMinimumWidth(118)
        dir_row.addWidget(lbl_data, 0, Qt.AlignmentFlag.AlignVCenter)

        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl = QLabel(self._data_dir_path, card)
        self._data_path_lbl.setProperty("mono", True)
        self._data_path_lbl.setProperty("role", "subtitle")
        self._data_path_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._data_path_lbl.setWordWrap(True)
        dir_row.addWidget(self._data_path_lbl, 1, Qt.AlignmentFlag.AlignVCenter)

        self._open_data_btn = QPushButton("打开目录", card)
        self._open_data_btn.setProperty("size", "sm")
        self._open_data_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_data_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._open_data_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._open_data_btn.setIconSize(QSize(14, 14))
        self._open_data_btn.clicked.connect(self._on_open_data_dir)
        dir_row.addWidget(self._open_data_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        self._reset_btn = QPushButton("恢复默认", card)
        self._reset_btn.setProperty("size", "sm")
        self._reset_btn.setProperty("variant", "ghost")
        self._reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._reset_btn.clicked.connect(self._on_reset_defaults)
        dir_row.addWidget(self._reset_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        card.add_layout(dir_row)
        card.add_widget(Divider(Qt.Orientation.Horizontal, card))

        # Minimalist brand + version only
        about_row = QHBoxLayout()
        about_row.setContentsMargins(0, 2, 0, 0)
        about_row.setSpacing(10)

        self._brand_lbl = QLabel(card)
        self._brand_lbl.setFixedSize(30, 30)
        self._brand_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._brand_lbl.setPixmap(get_brand_pixmap(28, theme=self._tokens))
        about_row.addWidget(self._brand_lbl, 0, Qt.AlignmentFlag.AlignVCenter)

        self._about_title_lbl = QLabel(f"{APP_NAME} v{__version__}", card)
        self._about_title_lbl.setProperty("role", "section")
        about_row.addWidget(self._about_title_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        about_row.addStretch(1)

        card.add_layout(about_row)

        parent_layout.addWidget(card)
        return card

    # ------------------------------------------------------------------
    # State Sync & Persistence
    # ------------------------------------------------------------------

    def _hydrate_ocr_fields_fallback(self, cfg: AppConfig) -> None:
        """Compat shim when ``AppConfig`` has not yet defined ``ocr_provider`` or ``OFFICIAL``."""
        raw_disk: dict[str, Any] = {}
        try:
            if self._config_manager.path.is_file():
                loaded = json.loads(self._config_manager.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw_disk = loaded
        except (OSError, ValueError, json.JSONDecodeError):
            raw_disk = {}

        if not hasattr(cfg, "ocr_provider"):
            prov_key = _normalize_provider_key(raw_disk.get("ocr_provider", "auto"))
            setattr(cfg, "ocr_provider", prov_key)
            setattr(
                cfg,
                "ocr_hub_url",
                _sanitize_custom_hub_url(raw_disk.get("ocr_hub_url", ""), prov_key),
            )
            setattr(cfg, "ocr_hub_key", str(raw_disk.get("ocr_hub_key", "") or ""))
            setattr(cfg, "ocr_hub_model", _normalize_hub_model(raw_disk.get("ocr_hub_model", "fast")))
            return

        ocr_provider_cls = getattr(core_models, "OCRProvider", None)
        if ocr_provider_cls is not None and getattr(ocr_provider_cls, "OFFICIAL", None) is None:
            disk_prov = _normalize_provider_key(raw_disk.get("ocr_provider", ""))
            if disk_prov == "official":
                object.__setattr__(cfg, "_ui_ocr_provider_override", "official")

    def _persist_ocr_fields_fallback(self, cfg: AppConfig, provider_key: str) -> None:
        """Persist OCR Hub keys into ``config.json`` even before ``AppConfig`` ``OFFICIAL`` upgrade."""
        try:
            serialized = cfg.to_dict()
        except Exception:
            return
        ocr_provider_cls = getattr(core_models, "OCRProvider", None)
        needs_official_shim = (
            provider_key == "official"
            and ocr_provider_cls is not None
            and getattr(ocr_provider_cls, "OFFICIAL", None) is None
        )
        if "ocr_provider" in serialized and not needs_official_shim:
            return
        try:
            path = self._config_manager.path
            data: dict[str, Any] = dict(serialized)
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            data["ocr_provider"] = provider_key
            data["ocr_hub_url"] = _sanitize_custom_hub_url(
                getattr(cfg, "ocr_hub_url", ""), "ocr_hub"
            )
            data["ocr_hub_key"] = str(getattr(cfg, "ocr_hub_key", "") or "")
            data["ocr_hub_model"] = _normalize_hub_model(getattr(cfg, "ocr_hub_model", "fast"))

            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.parent / f"~inkflow_cfg_{uuid.uuid4().hex[:8]}.tmp"
            payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            try:
                tmp.write_text(payload, encoding="utf-8")
                os.replace(tmp, path)
            except Exception:
                safe_remove(tmp)
        except (OSError, ValueError):
            pass

    def load_from_config(self, cfg: AppConfig) -> None:
        self._hydrate_ocr_fields_fallback(cfg)
        self._loading = True
        try:
            self._theme_segment.set_current_key(cfg.theme, emit=False)
            out_key = "source" if cfg.use_source_dir else "custom"
            self._out_mode_segment.set_current_key(out_key, emit=False)
            self._out_dir_edit.setText(cfg.default_output_dir)
            self._sync_output_dir_enabled(not cfg.use_source_dir)

            self._set_combo_by_data(self._conflict_combo, cfg.conflict_policy.value)
            self._mode_segment.set_current_key(cfg.last_mode.value, emit=False)
            self._set_combo_by_data(self._preset_combo, cfg.last_preset.value)
            self._set_combo_by_data(self._after_action_combo, cfg.after_convert_action)

            self._workers_segment.set_current_key(str(cfg.max_workers), emit=False)

            raw_prov = getattr(cfg, "_ui_ocr_provider_override", None) or getattr(
                cfg, "ocr_provider", "auto"
            )
            provider_key = _normalize_provider_key(raw_prov)
            self._ocr_provider_segment.set_current_key(provider_key, emit=False)

            raw_hub_url = str(getattr(cfg, "ocr_hub_url", "") or "")
            hub_url = _sanitize_custom_hub_url(raw_hub_url, provider_key)
            if hub_url != raw_hub_url:
                setattr(cfg, "ocr_hub_url", hub_url)
            self._ocr_hub_url_edit.setText(hub_url)
            self._ocr_hub_key_edit.setText(str(getattr(cfg, "ocr_hub_key", "") or ""))

            self._set_combo_by_data(self._ocr_lang_combo, cfg.ocr_lang)
            self._clear_hub_probe_badge()
            self._sync_ocr_provider_visibility(provider_key)
        finally:
            self._loading = False

    def sync_theme_mode(self, mode: ThemeMode | str) -> None:
        """Keep the theme segmented control aligned when toggled from the nav rail."""
        parsed = ThemeMode.from_value(mode)
        self._theme_segment.set_current_key(parsed.value, emit=False)

    def sync_after_convert_action(self, action: str) -> None:
        """Keep the post-convert action dropdown aligned with Workbench ConfigPanel."""
        norm = action if action in VALID_AFTER_CONVERT_ACTIONS else "none"
        self._after_action_combo.blockSignals(True)
        self._set_combo_by_data(self._after_action_combo, norm)
        self._after_action_combo.blockSignals(False)

    def refresh_portable_status(self) -> bool:
        """Refresh the running mode badge, button text, and effective data path."""
        portable = is_portable_mode()
        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl.setText(self._data_dir_path)

        if portable:
            self._portable_badge.set_badge("便携模式", tone="ok")
            self._portable_toggle_btn.setText("切回本地模式")
            self._portable_toggle_btn.setToolTip("切回本地目录")
        else:
            self._portable_badge.set_badge("本地模式", tone="neutral")
            self._portable_toggle_btn.setText("开启便携模式")
            self._portable_toggle_btn.setToolTip("配置与历史保存到程序目录")
        return portable

    def apply_portable_mode(self, enabled: bool) -> tuple[bool, Path, str]:
        """Switch portable mode on/off with write-permission guard and concise feedback."""
        ok, target_dir, msg = set_portable_mode(
            enabled,
            current_config_path=self._config_manager.path,
        )
        clean_msg = msg.replace("portable.flag ", "").replace("portable.flag", "便携")
        self.refresh_portable_status()
        tone = "ok" if ok else "warn"
        self._portable_banner.set_banner(clean_msg, tone=tone, action_text="")
        self._portable_banner.setVisible(True)
        self.toast_requested.emit(clean_msg, tone)
        if ok:
            self.portable_mode_changed.emit(bool(enabled), str(target_dir))
        return ok, target_dir, clean_msg

    def toggle_portable_mode(self) -> tuple[bool, Path, str]:
        """Toggle between standard local mode and portable mode."""
        return self.apply_portable_mode(not is_portable_mode())

    def _clear_hub_probe_badge(self) -> None:
        self._hub_probe_seq += 1
        self._ocr_hub_test_btn.setEnabled(True)
        self._ocr_hub_status_badge.set_badge("", tone="neutral")
        self._ocr_hub_status_badge.setVisible(False)

    def _is_hub_rows_visible(self) -> bool:
        return _normalize_provider_key(self._ocr_provider_segment.current_key()) in (
            "auto",
            "official",
            "ocr_hub",
        )

    def _is_local_rows_visible(self) -> bool:
        return _normalize_provider_key(self._ocr_provider_segment.current_key()) in (
            "auto",
            "local",
        )

    def _sync_ocr_provider_visibility(self, provider_key: str) -> None:
        key = _normalize_provider_key(provider_key)
        show_official_node = key in ("auto", "official")
        show_custom_hub = key == "ocr_hub"
        show_hub_row = show_official_node or show_custom_hub
        show_local = key in ("auto", "local")

        self._lbl_ocr_hub_url.setText("服务地址" if show_custom_hub else "服务节点")
        self._lbl_ocr_hub_url.setVisible(show_hub_row)
        self._ocr_official_lbl.setVisible(show_official_node)
        self._ocr_official_spacer.setVisible(show_official_node)
        self._ocr_hub_url_edit.setVisible(show_custom_hub)
        self._ocr_hub_test_btn.setVisible(show_hub_row)
        self._ocr_hub_status_badge.setVisible(
            show_hub_row and bool(self._ocr_hub_status_badge.text())
        )

        self._lbl_ocr_hub_key.setVisible(show_custom_hub)
        self._ocr_hub_key_edit.setVisible(show_custom_hub)
        self._ocr_hub_guide_box.setVisible(show_custom_hub)

        for w in (
            self._lbl_ocr_lang,
            self._ocr_lang_combo,
            self._lbl_ocr_local,
            self._ocr_badge,
            self._ocr_langs_lbl,
            self._ocr_recheck_btn,
        ):
            w.setVisible(show_local)

        show_missing_banner = (
            show_local
            and self._ocr_status_checked
            and not (self._ocr_status.available and self._ocr_status.has_chinese)
        )
        self._ocr_banner.setVisible(show_missing_banner)

    def _refresh_ocr_guide_theme(self) -> None:
        t = self._tokens
        self._ocr_guide_repo_lbl.setText(
            f'项目仓库：<a href="{OCR_HUB_REPO_URL}" '
            f'style="color: {t.accent}; text-decoration: none;">'
            f"{OCR_HUB_REPO_URL}</a>"
        )
        self._ocr_guide_cmd_frame.setStyleSheet(
            f"QFrame#OcrHubCmdFrame {{"
            f" background-color: {t.bg_surface};"
            f" border: 1px solid {t.border};"
            f" border-radius: 6px;"
            f" }}"
        )
        icon_name = "check" if self._ocr_copy_cmd_btn.text() == "已复制" else "copy"
        self._ocr_copy_cmd_btn.setIcon(get_icon(icon_name, 13, theme=t))

    def test_ocr_hub(self) -> None:
        """Run asynchronous OCR Hub connectivity & auth probe off the GUI thread."""
        if not self._loading:
            self._save_from_controls()

        provider_key = _normalize_provider_key(self._ocr_provider_segment.current_key())
        if provider_key == "ocr_hub":
            raw_input = _sanitize_custom_hub_url(self._ocr_hub_url_edit.text(), "ocr_hub")
            if not raw_input:
                self._hub_probe_seq += 1
                self._ocr_hub_test_btn.setEnabled(True)
                self._ocr_hub_status_badge.set_badge("请填写地址", tone="warn")
                self._ocr_hub_status_badge.setVisible(self._is_hub_rows_visible())
                self.ocr_hub_probed.emit(False, "请填写地址")
                return
            target_url = raw_input
            api_key = self._ocr_hub_key_edit.text()
            use_official = False
        else:
            target_url = ""
            api_key = ""
            use_official = True

        self._hub_probe_seq += 1
        req_id = self._hub_probe_seq

        self._ocr_hub_test_btn.setEnabled(False)
        self._ocr_hub_status_badge.set_badge("测试中...", tone="neutral")
        self._ocr_hub_status_badge.setVisible(self._is_hub_rows_visible())

        def _worker() -> None:
            try:
                try:
                    res = probe_ocr_hub(
                        target_url,
                        api_key=api_key,
                        timeout=6.0,
                        use_official=use_official,
                    )
                except TypeError:
                    res = probe_ocr_hub(target_url, api_key=api_key, timeout=6.0)
                ok = bool(getattr(res, "ok", False))
                ms = max(0, int(getattr(res, "latency_ms", 0) or 0))
                raw_msg = str(getattr(res, "message", "") or "")
            except Exception:
                ok = False
                ms = 0
                raw_msg = "未连接"
            display = _format_hub_probe_text(ok, ms, raw_msg)
            try:
                self._hub_probe_finished.emit(req_id, ok, ms, display)
            except RuntimeError:
                pass

        thread = threading.Thread(
            target=_worker,
            name="editool-ocr-hub-probe",
            daemon=True,
        )
        thread.start()

    def _on_hub_probe_finished(
        self,
        req_id: int,
        ok: bool,
        _latency_ms: int,
        display_text: str,
    ) -> None:
        if req_id != self._hub_probe_seq:
            return
        self._ocr_hub_test_btn.setEnabled(True)
        self._ocr_hub_status_badge.set_badge(display_text, tone="ok" if ok else "err")
        self._ocr_hub_status_badge.setVisible(self._is_hub_rows_visible())
        self.ocr_hub_probed.emit(ok, display_text)

    def refresh_ocr_status(self, status: Optional[OcrStatusInfo] = None) -> OcrStatusInfo:
        info = status if isinstance(status, OcrStatusInfo) else probe_winrt_ocr_status()
        self._ocr_status = info
        self._ocr_status_checked = True

        dedup_langs = list(
            dict.fromkeys(
                label for label in (_format_lang_tag(t) for t in info.languages) if label
            )
        )
        formatted = "、".join(dedup_langs)
        show_local = self._is_local_rows_visible()

        if info.available and info.has_chinese:
            self._ocr_badge.set_badge("已就绪", tone="ok")
            self._ocr_langs_lbl.setText(formatted)
            self._ocr_banner.setVisible(False)
        elif info.available:
            self._ocr_badge.set_badge("缺少中文包", tone="warn")
            self._ocr_langs_lbl.setText(formatted)
            self._ocr_banner.set_banner(
                _OCR_MISSING_CN_HINT,
                tone="warn",
                action_text="语言设置" if sys.platform == "win32" else "",
            )
            self._ocr_banner.setVisible(show_local)
        else:
            self._ocr_badge.set_badge("不可用", tone="warn")
            self._ocr_langs_lbl.setText("")
            self._ocr_banner.set_banner(
                _OCR_UNAVAILABLE_HINT,
                tone="warn",
                action_text="语言设置" if sys.platform == "win32" else "",
            )
            self._ocr_banner.setVisible(show_local)
        return info

    def apply_theme(self, tokens: ThemeTokens | ThemeMode | str) -> None:
        self._tokens = _current_tokens(tokens)
        self._theme_segment.apply_theme(self._tokens)
        self._out_mode_segment.apply_theme(self._tokens)
        self._mode_segment.apply_theme(self._tokens)
        self._workers_segment.apply_theme(self._tokens)
        self._ocr_provider_segment.apply_theme(self._tokens)
        self._ocr_hub_status_badge.apply_theme(self._tokens)
        self._ocr_badge.apply_theme(self._tokens)
        self._ocr_banner.apply_theme(self._tokens)
        self._portable_badge.apply_theme(self._tokens)
        self._portable_banner.apply_theme(self._tokens)
        self._browse_dir_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._ocr_recheck_btn.setIcon(get_icon("refresh", 13, theme=self._tokens))
        self._open_data_btn.setIcon(get_icon("folder-open", 14, theme=self._tokens))
        self._brand_lbl.setPixmap(get_brand_pixmap(28, theme=self._tokens))
        self._refresh_ocr_guide_theme()

    # ------------------------------------------------------------------
    # Internal Handlers
    # ------------------------------------------------------------------

    @staticmethod
    def _set_combo_by_data(combo: QComboBox, value: str) -> None:
        idx = combo.findData(value)
        if idx >= 0:
            combo.setCurrentIndex(idx)

    def _sync_output_dir_enabled(self, custom_enabled: bool) -> None:
        self._out_dir_edit.setEnabled(custom_enabled)
        self._browse_dir_btn.setEnabled(custom_enabled)

    def _on_control_changed(self, *_args: object) -> None:
        if not self._loading:
            self._save_from_controls()

    def _on_ocr_hub_url_text_changed(self, *_args: object) -> None:
        if not self._loading and self._ocr_hub_status_badge.text() == "请填写地址":
            if self._ocr_hub_url_edit.text().strip():
                self._clear_hub_probe_badge()

    def _on_copy_ocr_docker_cmd(self, *_args: object) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(OCR_HUB_DOCKER_CMD)
        self._ocr_copy_cmd_btn.setText("已复制")
        self._ocr_copy_cmd_btn.setIcon(get_icon("check", 13, theme=self._tokens))
        self._copy_feedback_timer.start(1600)
        self.toast_requested.emit("已复制", "ok")

    def _reset_copy_cmd_button(self) -> None:
        self._ocr_copy_cmd_btn.setText("复制命令")
        self._ocr_copy_cmd_btn.setIcon(get_icon("copy", 13, theme=self._tokens))

    def _on_ocr_hub_test_clicked(self, *_args: object) -> None:
        self.test_ocr_hub()

    def _on_ocr_recheck_clicked(self, *_args: object) -> None:
        self.refresh_ocr_status()

    def _on_theme_selected(self, key: str) -> None:
        if self._loading:
            return
        mode = ThemeMode.from_value(key)
        self._save_from_controls()
        self.theme_mode_changed.emit(mode)

    def _on_output_mode_changed(self, key: str) -> None:
        self._sync_output_dir_enabled(key == "custom")
        if not self._loading:
            self._save_from_controls()

    def _on_browse_output_dir(self, *_args: object) -> None:
        start_dir = self._out_dir_edit.text().strip() or str(Path.home())
        chosen = QFileDialog.getExistingDirectory(self, "选择输出目录", start_dir)
        if chosen:
            self._out_dir_edit.setText(chosen)
            self._out_mode_segment.set_current_key("custom", emit=False)
            self._sync_output_dir_enabled(True)
            self._save_from_controls()

    def _on_preset_changed(self, *_args: object) -> None:
        if not self._loading:
            self._save_from_controls()

    def _on_after_action_changed(self, *_args: object) -> None:
        if self._loading:
            return
        cfg = self._save_from_controls()
        self.after_convert_action_changed.emit(cfg.after_convert_action)

    def _on_portable_toggle_clicked(self, *_args: object) -> None:
        self.toggle_portable_mode()

    def _on_workers_changed(self, key: str) -> None:
        workers = 2 if key == "2" else 1
        if not self._loading:
            self._save_from_controls()
            self.max_workers_changed.emit(workers)

    def _on_ocr_provider_changed(self, key: str) -> None:
        self._clear_hub_probe_badge()
        self._sync_ocr_provider_visibility(key)
        if not self._loading:
            self._save_from_controls()

    def _save_from_controls(self) -> AppConfig:
        if self._loading:
            return self._config_manager.config
        cfg = self._config_manager.config
        cfg.theme = self._theme_segment.current_key()
        cfg.use_source_dir = self._out_mode_segment.current_key() != "custom"
        cfg.default_output_dir = self._out_dir_edit.text().strip()
        if not cfg.use_source_dir and cfg.default_output_dir:
            cfg.record_recent_output_dir(cfg.default_output_dir)
        cfg.conflict_policy = ConflictPolicy(
            str(self._conflict_combo.currentData() or ConflictPolicy.AUTO_RENAME.value)
        )
        cfg.last_mode = ConvertMode(self._mode_segment.current_key())
        cfg.last_preset = PresetId(
            str(self._preset_combo.currentData() or PresetId.GENERAL.value)
        )
        cfg.after_convert_action = str(self._after_action_combo.currentData() or "none")
        cfg.max_workers = 2 if self._workers_segment.current_key() == "2" else 1
        cfg.ocr_lang = str(self._ocr_lang_combo.currentData() or "zh-Hans")

        provider_key = _normalize_provider_key(self._ocr_provider_segment.current_key())
        ocr_provider_cls = getattr(core_models, "OCRProvider", None)
        if ocr_provider_cls is not None:
            try:
                setattr(cfg, "ocr_provider", ocr_provider_cls(provider_key))
                object.__setattr__(cfg, "_ui_ocr_provider_override", None)
            except ValueError:
                setattr(cfg, "ocr_provider", ocr_provider_cls("auto"))
                object.__setattr__(
                    cfg,
                    "_ui_ocr_provider_override",
                    provider_key if provider_key == "official" else None,
                )
        else:
            setattr(cfg, "ocr_provider", provider_key)

        sanitized_url = _sanitize_custom_hub_url(self._ocr_hub_url_edit.text(), "ocr_hub")
        if sanitized_url != self._ocr_hub_url_edit.text().strip():
            self._ocr_hub_url_edit.setText(sanitized_url)
        setattr(cfg, "ocr_hub_url", sanitized_url)
        setattr(cfg, "ocr_hub_key", self._ocr_hub_key_edit.text())

        self._config_manager.save(cfg)
        self._persist_ocr_fields_fallback(cfg, provider_key)
        self.config_changed.emit(cfg)
        return cfg

    def _on_open_data_dir(self, *_args: object) -> None:
        self._data_dir_path = str(get_app_data_dir())
        self._data_path_lbl.setText(self._data_dir_path)
        self.open_data_dir_requested.emit(self._data_dir_path)

    def _on_reset_defaults(self, *_args: object) -> None:
        fresh = self._config_manager.reset()
        self.load_from_config(fresh)
        self.theme_mode_changed.emit(ThemeMode.from_value(fresh.theme))
        self.max_workers_changed.emit(fresh.max_workers)
        self.after_convert_action_changed.emit(fresh.after_convert_action)
        self.config_changed.emit(fresh)

    @staticmethod
    def _on_open_windows_lang_settings(*_args: object) -> None:
        if sys.platform == "win32":
            try:
                os.startfile("ms-settings:regionlanguage")  # type: ignore[attr-defined]
            except OSError:
                pass


__all__ = [
    "DEFAULT_OCR_HUB_URL",
    "OCR_HUB_DOCKER_CMD",
    "OCR_HUB_REPO_URL",
    "OCR_HUB_URL_PLACEHOLDER",
    "OcrStatusInfo",
    "SettingsPage",
    "probe_ocr_hub",
    "probe_winrt_ocr_status",
]
