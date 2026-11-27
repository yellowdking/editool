"""Versioned JSON configuration persistence for InkFlow PDF.

Stores user preferences under ``%LOCALAPPDATA%\\InkFlowPDF\\config.json`` with
atomic writes, resilient fallback on corruption, and test-injectable path
override. Enforces V1.0 conservative concurrency (default ``max_workers=1``,
manual upper bound ``2``).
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
    HeaderFooterMode,
    OCRMode,
    PresetId,
)

CONFIG_SCHEMA_VERSION = 1
MIN_WORKERS = 1
MAX_WORKERS = 2
VALID_THEMES = ("system", "light", "dark")


def _clamp_workers(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return MIN_WORKERS
    return max(MIN_WORKERS, min(MAX_WORKERS, parsed))


def _normalize_theme(value: Any) -> str:
    s = str(value or "system").strip().lower()
    return s if s in VALID_THEMES else "system"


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
    last_hf_mode: HeaderFooterMode = HeaderFooterMode.NATIVE
    keep_images: bool = True
    remove_watermarks: bool = True
    enhance_tables: bool = True
    merge_cross_page_tables: bool = True
    multi_column_strict: bool = False
    open_output_after_convert: bool = False
    window_geometry: dict[str, int] = field(default_factory=dict)
    recent_output_dirs: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.schema_version = CONFIG_SCHEMA_VERSION
        self.theme = _normalize_theme(self.theme)
        self.max_workers = _clamp_workers(self.max_workers)

    def to_convert_options(self) -> ConvertOptions:
        """Build a global ConvertOptions baseline from saved preferences."""
        output_dir = "" if self.use_source_dir else self.default_output_dir
        return ConvertOptions(
            mode=self.last_mode,
            preset=self.last_preset,
            ocr_mode=self.last_ocr_mode,
            ocr_lang=self.ocr_lang,
            hf_mode=self.last_hf_mode,
            keep_images=self.keep_images,
            remove_watermarks=self.remove_watermarks,
            enhance_tables=self.enhance_tables,
            merge_cross_page_tables=self.merge_cross_page_tables,
            multi_column_strict=self.multi_column_strict,
            conflict_policy=self.conflict_policy,
            output_dir=output_dir,
        )

    def update_from_options(self, options: ConvertOptions) -> None:
        """Remember user-selected global options (never persisting page_range)."""
        self.last_mode = options.mode
        self.last_preset = options.preset
        self.last_ocr_mode = options.ocr_mode
        self.ocr_lang = options.ocr_lang
        self.last_hf_mode = options.hf_mode
        self.keep_images = options.keep_images
        self.remove_watermarks = options.remove_watermarks
        self.enhance_tables = options.enhance_tables
        self.merge_cross_page_tables = options.merge_cross_page_tables
        self.multi_column_strict = options.multi_column_strict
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
            "last_hf_mode": self.last_hf_mode.value,
            "keep_images": bool(self.keep_images),
            "remove_watermarks": bool(self.remove_watermarks),
            "enhance_tables": bool(self.enhance_tables),
            "merge_cross_page_tables": bool(self.merge_cross_page_tables),
            "multi_column_strict": bool(self.multi_column_strict),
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
            open_output_after_convert=bool(
                data.get("open_output_after_convert", False)
            ),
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
    "VALID_THEMES",
    "load_config",
    "save_config",
]
