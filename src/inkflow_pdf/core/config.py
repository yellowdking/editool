"""Versioned JSON configuration persistence for EdiTool.

Stores user preferences under ``%LOCALAPPDATA%\\EdiTool\\config.json`` (or
``EdiTool_Data\\config.json`` when ``portable.flag`` is active) with atomic
writes, resilient fallback on corruption, and test-injectable path override.
Enforces conservative concurrency (default ``max_workers=1``, upper bound ``2``).
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from inkflow_pdf.core.fs_utils import get_app_data_dir, safe_remove
from inkflow_pdf.core.models import (
    ConflictPolicy,
    ConvertMode,
    ConvertOptions,
    DEFAULT_OCR_HUB_URL,
    HeaderFooterMode,
    OCRMode,
    OCRProvider,
    PresetId,
    VALID_OCR_HUB_MODELS,
    normalize_ocr_hub_model,
    sanitize_ocr_hub_url,
)

CONFIG_SCHEMA_VERSION = 1
MIN_WORKERS = 1
MAX_WORKERS = 2
VALID_THEMES = ("system", "light", "dark")
VALID_AFTER_CONVERT_ACTIONS = ("none", "open_word_single", "open_dir")
_LEGACY_DEFAULT_OCR_HUB_URLS = ("127.0.0.1:18620", "http://127.0.0.1:18620")


def _clamp_workers(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return MIN_WORKERS
    return max(MIN_WORKERS, min(MAX_WORKERS, parsed))


def _normalize_theme(value: Any) -> str:
    s = str(value or "system").strip().lower()
    return s if s in VALID_THEMES else "system"


def _normalize_after_convert_action(value: Any, fallback: str = "none") -> str:
    s = str(value or "").strip().lower()
    return s if s in VALID_AFTER_CONVERT_ACTIONS else fallback


def _enum_parse(enum_cls: Any, value: Any, default: Any) -> Any:
    if isinstance(value, enum_cls):
        return value
    if value is None:
        return default
    try:
        return enum_cls(str(value).strip().lower())
    except ValueError:
        return default


@dataclass
class AppConfig:
    """User-persisted application settings."""

    schema_version: int = CONFIG_SCHEMA_VERSION
    theme: str = "system"
    max_workers: int = 1
    default_output_dir: str = ""
    use_source_dir: bool = True
    conflict_policy: ConflictPolicy = ConflictPolicy.AUTO_RENAME
    last_preset: PresetId = PresetId.GENERAL
    last_mode: ConvertMode = ConvertMode.FLOWING
    last_ocr_mode: OCRMode = OCRMode.AUTO
    ocr_lang: str = "zh-Hans"
    ocr_provider: OCRProvider = OCRProvider.AUTO
    ocr_hub_url: str = DEFAULT_OCR_HUB_URL
    ocr_hub_key: str = ""
    ocr_hub_model: str = "fast"
    last_hf_mode: HeaderFooterMode = HeaderFooterMode.NATIVE
    keep_images: bool = True
    remove_watermarks: bool = True
    enhance_tables: bool = True
    merge_cross_page_tables: bool = True
    multi_column_strict: bool = False
    body_only: bool = False
    body_only_keep_toc: bool = False
    after_convert_action: str = "none"
    open_output_after_convert: bool = False
    window_geometry: dict[str, int] = field(default_factory=dict)
    recent_output_dirs: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        object.__setattr__(self, "schema_version", CONFIG_SCHEMA_VERSION)
        object.__setattr__(self, "theme", _normalize_theme(self.theme))
        object.__setattr__(self, "max_workers", _clamp_workers(self.max_workers))
        object.__setattr__(
            self,
            "ocr_provider",
            _enum_parse(OCRProvider, self.ocr_provider, OCRProvider.AUTO),
        )
        object.__setattr__(
            self,
            "ocr_hub_url",
            sanitize_ocr_hub_url(self.ocr_hub_url),
        )
        object.__setattr__(
            self,
            "ocr_hub_key",
            "" if self.ocr_hub_key is None else str(self.ocr_hub_key),
        )
        object.__setattr__(
            self,
            "ocr_hub_model",
            normalize_ocr_hub_model(self.ocr_hub_model),
        )

        norm_action = _normalize_after_convert_action(self.after_convert_action, fallback="")
        legacy_bool = bool(self.open_output_after_convert)
        if not norm_action:
            norm_action = "open_dir" if legacy_bool else "none"
        elif norm_action == "none" and legacy_bool:
            norm_action = "open_dir"
        object.__setattr__(self, "after_convert_action", norm_action)
        object.__setattr__(self, "open_output_after_convert", norm_action != "none")
        object.__setattr__(self, "_initialized", True)

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_initialized", False):
            if name == "ocr_provider":
                object.__setattr__(
                    self,
                    "ocr_provider",
                    _enum_parse(OCRProvider, value, OCRProvider.AUTO),
                )
                return
            if name == "ocr_hub_url":
                object.__setattr__(
                    self,
                    "ocr_hub_url",
                    sanitize_ocr_hub_url(value),
                )
                return
            if name == "ocr_hub_key":
                object.__setattr__(
                    self,
                    "ocr_hub_key",
                    "" if value is None else str(value),
                )
                return
            if name == "ocr_hub_model":
                object.__setattr__(
                    self,
                    "ocr_hub_model",
                    normalize_ocr_hub_model(value),
                )
                return
            if name == "after_convert_action":
                norm = _normalize_after_convert_action(value, fallback="none")
                object.__setattr__(self, "after_convert_action", norm)
                object.__setattr__(self, "open_output_after_convert", norm != "none")
                return
            if name == "open_output_after_convert":
                flag = bool(value)
                object.__setattr__(self, "open_output_after_convert", flag)
                cur_action = getattr(self, "after_convert_action", "none")
                if not flag:
                    object.__setattr__(self, "after_convert_action", "none")
                elif cur_action == "none":
                    object.__setattr__(self, "after_convert_action", "open_dir")
                return
        object.__setattr__(self, name, value)

    def to_convert_options(self) -> ConvertOptions:
        """Build a global ConvertOptions baseline from saved preferences."""
        output_dir = "" if self.use_source_dir else self.default_output_dir
        return ConvertOptions(
            mode=self.last_mode,
            preset=self.last_preset,
            ocr_mode=self.last_ocr_mode,
            ocr_lang=self.ocr_lang,
            ocr_provider=self.ocr_provider,
            ocr_hub_url=self.ocr_hub_url,
            ocr_hub_key=self.ocr_hub_key,
            ocr_hub_model=self.ocr_hub_model,
            hf_mode=self.last_hf_mode,
            keep_images=self.keep_images,
            remove_watermarks=self.remove_watermarks,
            enhance_tables=self.enhance_tables,
            merge_cross_page_tables=self.merge_cross_page_tables,
            multi_column_strict=self.multi_column_strict,
            body_only=self.body_only,
            body_only_keep_toc=self.body_only_keep_toc,
            conflict_policy=self.conflict_policy,
            output_dir=output_dir,
        )

    def update_from_options(self, options: ConvertOptions) -> None:
        """Remember user-selected global options (never persisting page_range)."""
        self.last_mode = options.mode
        self.last_preset = options.preset
        self.last_ocr_mode = options.ocr_mode
        self.ocr_lang = options.ocr_lang
        self.ocr_provider = options.ocr_provider
        self.ocr_hub_url = options.ocr_hub_url
        self.ocr_hub_key = options.ocr_hub_key
        self.ocr_hub_model = options.ocr_hub_model
        self.last_hf_mode = options.hf_mode
        self.keep_images = options.keep_images
        self.remove_watermarks = options.remove_watermarks
        self.enhance_tables = options.enhance_tables
        self.merge_cross_page_tables = options.merge_cross_page_tables
        self.multi_column_strict = options.multi_column_strict
        self.body_only = bool(options.body_only)
        self.body_only_keep_toc = bool(options.body_only_keep_toc)
        self.conflict_policy = options.conflict_policy
        if options.output_dir:
            self.use_source_dir = False
            self.default_output_dir = options.output_dir
            self.record_recent_output_dir(options.output_dir)
        else:
            self.use_source_dir = True

    def record_recent_output_dir(self, path: str, limit: int = 8) -> None:
        cleaned = path.strip()
        if not cleaned:
            return
        deduped = [cleaned] + [p for p in self.recent_output_dirs if p != cleaned]
        self.recent_output_dirs = deduped[:limit]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "theme": self.theme,
            "max_workers": self.max_workers,
            "default_output_dir": self.default_output_dir,
            "use_source_dir": bool(self.use_source_dir),
            "conflict_policy": self.conflict_policy.value,
            "last_preset": self.last_preset.value,
            "last_mode": self.last_mode.value,
            "last_ocr_mode": self.last_ocr_mode.value,
            "ocr_lang": self.ocr_lang,
            "ocr_provider": _enum_parse(
                OCRProvider, self.ocr_provider, OCRProvider.AUTO
            ).value,
            "ocr_hub_url": sanitize_ocr_hub_url(self.ocr_hub_url),
            "ocr_hub_key": self.ocr_hub_key,
            "ocr_hub_model": normalize_ocr_hub_model(self.ocr_hub_model),
            "last_hf_mode": self.last_hf_mode.value,
            "keep_images": bool(self.keep_images),
            "remove_watermarks": bool(self.remove_watermarks),
            "enhance_tables": bool(self.enhance_tables),
            "merge_cross_page_tables": bool(self.merge_cross_page_tables),
            "multi_column_strict": bool(self.multi_column_strict),
            "body_only": bool(self.body_only),
            "body_only_keep_toc": bool(self.body_only_keep_toc),
            "after_convert_action": _normalize_after_convert_action(self.after_convert_action),
            "open_output_after_convert": bool(self.open_output_after_convert),
            "window_geometry": {
                str(k): int(v) for k, v in self.window_geometry.items()
            },
            "recent_output_dirs": [str(d) for d in self.recent_output_dirs],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> AppConfig:
        if not data or not isinstance(data, Mapping):
            return cls()

        raw_geom = data.get("window_geometry")
        geom: dict[str, int] = {}
        if isinstance(raw_geom, Mapping):
            for k, v in raw_geom.items():
                try:
                    geom[str(k)] = int(v)
                except (TypeError, ValueError):
                    continue

        raw_recent = data.get("recent_output_dirs")
        recent = (
            [str(x) for x in raw_recent if isinstance(x, str) and x.strip()][:8]
            if isinstance(raw_recent, list)
            else []
        )

        legacy_open = bool(data.get("open_output_after_convert", False))
        if "after_convert_action" in data and data.get("after_convert_action") is not None:
            action = _normalize_after_convert_action(
                data.get("after_convert_action"),
                fallback="open_dir" if legacy_open else "none",
            )
            open_after = action != "none"
        else:
            action = "open_dir" if legacy_open else "none"
            open_after = legacy_open

        parsed_provider = _enum_parse(
            OCRProvider, data.get("ocr_provider"), OCRProvider.AUTO
        )
        raw_hub_url = data.get("ocr_hub_url", DEFAULT_OCR_HUB_URL)
        hub_url = sanitize_ocr_hub_url(raw_hub_url)
        if (
            parsed_provider != OCRProvider.OCR_HUB
            and hub_url.strip().rstrip("/").lower() in _LEGACY_DEFAULT_OCR_HUB_URLS
        ):
            hub_url = ""
        raw_hub_key = data.get("ocr_hub_key", "")
        hub_key = "" if raw_hub_key is None else str(raw_hub_key)

        return cls(
            schema_version=CONFIG_SCHEMA_VERSION,
            theme=_normalize_theme(data.get("theme", "system")),
            max_workers=_clamp_workers(data.get("max_workers", 1)),
            default_output_dir=str(data.get("default_output_dir", "")),
            use_source_dir=bool(data.get("use_source_dir", True)),
            conflict_policy=_enum_parse(
                ConflictPolicy,
                data.get("conflict_policy"),
                ConflictPolicy.AUTO_RENAME,
            ),
            last_preset=_enum_parse(
                PresetId, data.get("last_preset"), PresetId.GENERAL
            ),
            last_mode=_enum_parse(
                ConvertMode, data.get("last_mode"), ConvertMode.FLOWING
            ),
            last_ocr_mode=_enum_parse(
                OCRMode, data.get("last_ocr_mode"), OCRMode.AUTO
            ),
            ocr_lang=str(data.get("ocr_lang", "zh-Hans")),
            ocr_provider=parsed_provider,
            ocr_hub_url=hub_url,
            ocr_hub_key=hub_key,
            ocr_hub_model=normalize_ocr_hub_model(data.get("ocr_hub_model", "fast")),
            last_hf_mode=_enum_parse(
                HeaderFooterMode,
                data.get("last_hf_mode"),
                HeaderFooterMode.NATIVE,
            ),
            keep_images=bool(data.get("keep_images", True)),
            remove_watermarks=bool(data.get("remove_watermarks", True)),
            enhance_tables=bool(data.get("enhance_tables", True)),
            merge_cross_page_tables=bool(data.get("merge_cross_page_tables", True)),
            multi_column_strict=bool(data.get("multi_column_strict", False)),
            body_only=bool(data.get("body_only", False)),
            body_only_keep_toc=bool(data.get("body_only_keep_toc", False)),
            after_convert_action=action,
            open_output_after_convert=open_after,
            window_geometry=geom,
            recent_output_dirs=recent,
        )


class ConfigManager:
    """Manages loading and atomic saving of ``config.json``."""

    def __init__(self, config_path: str | Path | None = None) -> None:
        if config_path is not None:
            self.path = Path(config_path)
        else:
            self.path = get_app_data_dir() / "config.json"
        self._config: AppConfig | None = None

    @property
    def config(self) -> AppConfig:
        if self._config is None:
            self._config = self.load()
        return self._config

    def load(self) -> AppConfig:
        if not self.path.exists():
            self._config = AppConfig()
            return self._config
        try:
            raw = self.path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
            if not isinstance(parsed, dict):
                raise ValueError("config root must be JSON object")
            self._config = AppConfig.from_dict(parsed)
        except (OSError, ValueError, json.JSONDecodeError):
            # Back up unreadable config rather than crashing startup
            try:
                backup = self.path.with_suffix(".json.bak")
                os.replace(self.path, backup)
            except OSError:
                pass
            self._config = AppConfig()
        return self._config

    def save(self, config: AppConfig | None = None) -> Path:
        cfg = config if config is not None else self.config
        cfg.schema_version = CONFIG_SCHEMA_VERSION
        cfg.max_workers = _clamp_workers(cfg.max_workers)
        cfg.theme = _normalize_theme(cfg.theme)
        self._config = cfg

        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.parent / f"~inkflow_cfg_{uuid.uuid4().hex[:8]}.tmp"
        payload = json.dumps(cfg.to_dict(), ensure_ascii=False, indent=2) + "\n"
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            safe_remove(tmp)
            raise
        return self.path

    def update(self, **kwargs: Any) -> AppConfig:
        cfg = self.config
        merged = cfg.to_dict()
        if "open_output_after_convert" in kwargs and "after_convert_action" not in kwargs:
            flag = bool(kwargs["open_output_after_convert"])
            if not flag:
                merged["after_convert_action"] = "none"
            elif merged.get("after_convert_action", "none") == "none":
                merged["after_convert_action"] = "open_dir"
        elif "after_convert_action" in kwargs and "open_output_after_convert" not in kwargs:
            norm = _normalize_after_convert_action(kwargs["after_convert_action"])
            merged["open_output_after_convert"] = norm != "none"
        merged.update(kwargs)
        updated = AppConfig.from_dict(merged)
        self.save(updated)
        return updated

    def reset(self) -> AppConfig:
        fresh = AppConfig()
        self.save(fresh)
        return fresh


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load AppConfig from disk (or defaults if absent)."""
    return ConfigManager(config_path).load()


def save_config(config: AppConfig, config_path: str | Path | None = None) -> Path:
    """Atomically save AppConfig to disk."""
    return ConfigManager(config_path).save(config)


__all__ = [
    "AppConfig",
    "CONFIG_SCHEMA_VERSION",
    "ConfigManager",
    "MAX_WORKERS",
    "MIN_WORKERS",
    "VALID_AFTER_CONVERT_ACTIONS",
    "VALID_OCR_HUB_MODELS",
    "VALID_THEMES",
    "load_config",
    "save_config",
]
