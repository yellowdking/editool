"""Pure stdlib core enums and serializable data models for InkFlow PDF.

All models implement ``to_dict()`` and ``from_dict()`` for lossless IPC and
persistence round-tripping without any third-party dependency.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Mapping, TypeVar

T = TypeVar("T")


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _enum_from(enum_cls: type[Enum], value: Any, default: Any) -> Any:
    if isinstance(value, enum_cls):
        return value
    if value is None:
        return default
    try:
        return enum_cls(value)
    except ValueError:
        if isinstance(value, str):
            upper = value.upper()
            lower = value.lower()
            for member in enum_cls:
                if member.name == upper or str(member.value).lower() == lower:
                    return member
        return default


class ConvertMode(str, Enum):
    """Primary PDF-to-Word conversion layout strategy."""

    FLOWING = "flowing"
    EXACT = "exact"


class OCRMode(str, Enum):
    """OCR activation policy."""

    AUTO = "auto"
    FORCE = "force"
    OFF = "off"


class OCRProvider(str, Enum):
    """OCR engine routing provider."""

    AUTO = "auto"
    OFFICIAL = "official"
    OCR_HUB = "ocr_hub"
    LOCAL = "local"

    @classmethod
    def _missing_(cls, value: object) -> OCRProvider | None:
        if isinstance(value, str):
            norm = value.strip().lower()
            if norm == "custom":
                return cls.OCR_HUB
            if norm == "winrt":
                return cls.LOCAL
        return None


VALID_OCR_HUB_MODELS: tuple[str, ...] = ("accurate", "fast")
DEFAULT_OCR_HUB_URL = ""
_OFFICIAL_OCR_HUB_HOST = "43.155.231.14"


def sanitize_ocr_hub_url(value: Any) -> str:
    """Normalize custom OCR Hub URL and strip any official server host exposure."""
    if value is None:
        return ""
    cleaned = str(value).strip()
    if not cleaned or _OFFICIAL_OCR_HUB_HOST in cleaned:
        return ""
    return cleaned


def normalize_ocr_hub_model(value: Any) -> str:
    """Normalize OCR Hub recognition model tier to 'accurate' or 'fast' (default 'fast')."""
    s = str(value or "").strip().lower()
    return s if s in VALID_OCR_HUB_MODELS else "fast"


class HeaderFooterMode(str, Enum):
    """Handling policy for detected repeating headers and footers."""

    NATIVE = "native"
    IGNORE = "ignore"
    KEEP_BODY = "keep_body"


class ConflictPolicy(str, Enum):
    """Filename collision handling policy when saving output .docx."""

    AUTO_RENAME = "auto_rename"
    OVERWRITE = "overwrite"
    SKIP = "skip"


class PresetId(str, Enum):
    """Built-in conversion presets."""

    GENERAL = "general"
    ACADEMIC = "academic"
    TABLE = "table"
    SCAN = "scan"


class PageType(str, Enum):
    """Per-page content classification determined during preflight."""

    NATIVE = "native"
    SCANNED = "scanned"
    HYBRID_OCR = "hybrid_ocr"
    GARBLED = "garbled"
    VECTOR_TEXT = "vector_text"
    BLANK = "blank"


class DocKind(str, Enum):
    """Document-level classification summary."""

    NATIVE = "native"
    SCANNED = "scanned"
    HYBRID = "hybrid"
    GARBLED = "garbled"
    ENCRYPTED = "encrypted"
    CORRUPTED = "corrupted"


class QueueItemStatus(str, Enum):
    """Lifecycle status for a queued conversion item."""

    PREFLIGHTING = "preflighting"
    READY = "ready"
    LOCKED = "locked"
    INVALID = "invalid"
    QUEUED = "queued"
    CONVERTING = "converting"
    DONE = "done"
    PARTIAL = "partial"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ErrorCode(str, Enum):
    """Standardized error codes shared across engine, IPC, CLI, and UI."""

    OK = "OK"
    ERR_FILE_NOT_FOUND = "ERR_FILE_NOT_FOUND"
    ERR_EMPTY_FILE = "ERR_EMPTY_FILE"
    ERR_INVALID_PDF = "ERR_INVALID_PDF"
    ERR_PASSWORD_REQUIRED = "ERR_PASSWORD_REQUIRED"
    ERR_WRONG_PASSWORD = "ERR_WRONG_PASSWORD"
    ERR_UNSUPPORTED_DRM = "ERR_UNSUPPORTED_DRM"
    ERR_FILE_LOCKED = "ERR_FILE_LOCKED"
    ERR_DISK_FULL = "ERR_DISK_FULL"
    ERR_CANCELLED = "ERR_CANCELLED"
    ERR_WORKER_CRASH = "ERR_WORKER_CRASH"
    ERR_CONVERSION_FAILED = "ERR_CONVERSION_FAILED"
    ERR_OCR_UNAVAILABLE = "ERR_OCR_UNAVAILABLE"


_ERROR_MESSAGES_ZH: dict[ErrorCode, str] = {
    ErrorCode.OK: "成功",
    ErrorCode.ERR_FILE_NOT_FOUND: "找不到指定的 PDF 文件",
    ErrorCode.ERR_EMPTY_FILE: "PDF 文件为空（0 字节）",
    ErrorCode.ERR_INVALID_PDF: "文件已损坏或不是有效的 PDF 文档",
    ErrorCode.ERR_PASSWORD_REQUIRED: "该 PDF 已加密，请输入打开密码",
    ErrorCode.ERR_WRONG_PASSWORD: "打开密码错误，请重新输入",
    ErrorCode.ERR_UNSUPPORTED_DRM: "暂不支持此加密或 DRM 保护格式",
    ErrorCode.ERR_FILE_LOCKED: "目标 Word 文件正被占用，请关闭 Word 后重试或切换自动重命名",
    ErrorCode.ERR_DISK_FULL: "目标磁盘空间不足，无法写入 Word 文件",
    ErrorCode.ERR_CANCELLED: "转换已取消",
    ErrorCode.ERR_WORKER_CRASH: "转换工作进程异常退出，已自动恢复",
    ErrorCode.ERR_CONVERSION_FAILED: "PDF 转换失败",
    ErrorCode.ERR_OCR_UNAVAILABLE: "OCR 不可用，已降级保留页面图像",
}


def error_message_zh(code: ErrorCode | str) -> str:
    """Return user-friendly Chinese description for an ErrorCode."""
    ec = _enum_from(ErrorCode, code, ErrorCode.ERR_CONVERSION_FAILED)
    return _ERROR_MESSAGES_ZH.get(ec, "未知错误")


@dataclass
class ConvertOptions:
    """Conversion parameters.

    Note: ``page_range`` and ``selected_pages`` are strictly per-file task
    overrides (or CLI parameters); global UI settings leave them empty and
    merge per-item values into a copy at submission time.
    """

    mode: ConvertMode = ConvertMode.FLOWING
    preset: PresetId = PresetId.GENERAL
    ocr_mode: OCRMode = OCRMode.AUTO
    ocr_lang: str = "zh-Hans"
    ocr_provider: OCRProvider = OCRProvider.AUTO
    ocr_hub_url: str = DEFAULT_OCR_HUB_URL
    ocr_hub_key: str = ""
    ocr_hub_model: str = "fast"
    hf_mode: HeaderFooterMode = HeaderFooterMode.NATIVE
    keep_images: bool = True
    remove_watermarks: bool = True
    enhance_tables: bool = True
    merge_cross_page_tables: bool = True
    multi_column_strict: bool = False
    conflict_policy: ConflictPolicy = ConflictPolicy.AUTO_RENAME
    output_dir: str = ""
    page_range: str = ""
    selected_pages: list[int] | None = None
    keep_toc: bool = True
    keep_hyperlinks: bool = True
    keep_annotations: bool = True
    keep_form_values: bool = True
    dpi_ocr: int = 300
    dpi_raster: int = 200
    cjk_font: str = ""
    body_only: bool = False
    body_only_keep_toc: bool = False

    def __post_init__(self) -> None:
        self.ocr_provider = _enum_from(
            OCRProvider, self.ocr_provider, OCRProvider.AUTO
        )
        self.ocr_hub_url = sanitize_ocr_hub_url(self.ocr_hub_url)
        self.ocr_hub_key = "" if self.ocr_hub_key is None else str(self.ocr_hub_key)
        self.ocr_hub_model = normalize_ocr_hub_model(self.ocr_hub_model)

    def copy(self, **overrides: Any) -> ConvertOptions:
        """Return a shallow copy with optional field overrides."""
        data = self.to_dict()
        data.update(overrides)
        return ConvertOptions.from_dict(data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "preset": self.preset.value,
            "ocr_mode": self.ocr_mode.value,
            "ocr_lang": self.ocr_lang,
            "ocr_provider": _enum_from(
                OCRProvider, self.ocr_provider, OCRProvider.AUTO
            ).value,
            "ocr_hub_url": sanitize_ocr_hub_url(self.ocr_hub_url),
            "ocr_hub_key": "" if self.ocr_hub_key is None else str(self.ocr_hub_key),
            "ocr_hub_model": normalize_ocr_hub_model(self.ocr_hub_model),
            "hf_mode": self.hf_mode.value,
            "keep_images": bool(self.keep_images),
            "remove_watermarks": bool(self.remove_watermarks),
            "enhance_tables": bool(self.enhance_tables),
            "merge_cross_page_tables": bool(self.merge_cross_page_tables),
            "multi_column_strict": bool(self.multi_column_strict),
            "conflict_policy": self.conflict_policy.value,
            "output_dir": self.output_dir,
            "page_range": self.page_range,
            "selected_pages": (
                list(self.selected_pages) if self.selected_pages is not None else None
            ),
            "keep_toc": bool(self.keep_toc),
            "keep_hyperlinks": bool(self.keep_hyperlinks),
            "keep_annotations": bool(self.keep_annotations),
            "keep_form_values": bool(self.keep_form_values),
            "dpi_ocr": int(self.dpi_ocr),
            "dpi_raster": int(self.dpi_raster),
            "cjk_font": self.cjk_font,
            "body_only": bool(self.body_only),
            "body_only_keep_toc": bool(self.body_only_keep_toc),
        }

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize options without sensitive credentials (omits ``ocr_hub_key``)."""
        payload = self.to_dict()
        payload.pop("ocr_hub_key", None)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> ConvertOptions:
        if not data:
            return cls()
        raw_pages = data.get("selected_pages")
        selected_pages = (
            [int(p) for p in raw_pages] if isinstance(raw_pages, (list, tuple)) else None
        )
        raw_hub_url = data.get("ocr_hub_url", DEFAULT_OCR_HUB_URL)
        hub_url = sanitize_ocr_hub_url(raw_hub_url)
        raw_hub_key = data.get("ocr_hub_key", "")
        hub_key = "" if raw_hub_key is None else str(raw_hub_key)
        return cls(
            mode=_enum_from(ConvertMode, data.get("mode"), ConvertMode.FLOWING),
            preset=_enum_from(PresetId, data.get("preset"), PresetId.GENERAL),
            ocr_mode=_enum_from(OCRMode, data.get("ocr_mode"), OCRMode.AUTO),
            ocr_lang=str(data.get("ocr_lang", "zh-Hans")),
            ocr_provider=_enum_from(
                OCRProvider, data.get("ocr_provider"), OCRProvider.AUTO
            ),
            ocr_hub_url=hub_url,
            ocr_hub_key=hub_key,
            ocr_hub_model=normalize_ocr_hub_model(data.get("ocr_hub_model", "fast")),
            hf_mode=_enum_from(
                HeaderFooterMode, data.get("hf_mode"), HeaderFooterMode.NATIVE
            ),
            keep_images=bool(data.get("keep_images", True)),
            remove_watermarks=bool(data.get("remove_watermarks", True)),
            enhance_tables=bool(data.get("enhance_tables", True)),
            merge_cross_page_tables=bool(data.get("merge_cross_page_tables", True)),
            multi_column_strict=bool(data.get("multi_column_strict", False)),
            conflict_policy=_enum_from(
                ConflictPolicy, data.get("conflict_policy"), ConflictPolicy.AUTO_RENAME
            ),
            output_dir=str(data.get("output_dir", "")),
            page_range=str(data.get("page_range", "")),
            selected_pages=selected_pages,
            keep_toc=bool(data.get("keep_toc", True)),
            keep_hyperlinks=bool(data.get("keep_hyperlinks", True)),
            keep_annotations=bool(data.get("keep_annotations", True)),
            keep_form_values=bool(data.get("keep_form_values", True)),
            dpi_ocr=int(data.get("dpi_ocr", 300)),
            dpi_raster=int(data.get("dpi_raster", 200)),
            cjk_font=str(data.get("cjk_font", "")),
            body_only=bool(data.get("body_only", False)),
            body_only_keep_toc=bool(data.get("body_only_keep_toc", False)),
        )


@dataclass
class PageAnalysis:
    """Per-page structural and text health diagnostics (0-based ``page_index``)."""

    page_index: int
    page_type: PageType = PageType.NATIVE
    width_pt: float = 595.0
    height_pt: float = 842.0
    rotation: int = 0
    has_crop_diff: bool = False
    is_oversized: bool = False
    scale_factor: float = 1.0
    char_count: int = 0
    visible_chars: int = 0
    garbled_ratio: float = 0.0
    has_missing_tounicode_fonts: bool = False
    missing_tounicode_char_ratio: float = 0.0
    image_coverage: float = 0.0
    has_invisible_text: bool = False
    drawing_count: int = 0
    is_dense_vector: bool = False
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page_index": int(self.page_index),
            "page_type": self.page_type.value,
            "width_pt": float(self.width_pt),
            "height_pt": float(self.height_pt),
            "rotation": int(self.rotation),
            "has_crop_diff": bool(self.has_crop_diff),
            "is_oversized": bool(self.is_oversized),
            "scale_factor": float(self.scale_factor),
            "char_count": int(self.char_count),
            "visible_chars": int(self.visible_chars),
            "garbled_ratio": float(self.garbled_ratio),
            "has_missing_tounicode_fonts": bool(self.has_missing_tounicode_fonts),
            "missing_tounicode_char_ratio": float(self.missing_tounicode_char_ratio),
            "image_coverage": float(self.image_coverage),
            "has_invisible_text": bool(self.has_invisible_text),
            "drawing_count": int(self.drawing_count),
            "is_dense_vector": bool(self.is_dense_vector),
            "notes": [str(n) for n in self.notes],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PageAnalysis:
        return cls(
            page_index=int(data.get("page_index", 0)),
            page_type=_enum_from(PageType, data.get("page_type"), PageType.NATIVE),
            width_pt=float(data.get("width_pt", 595.0)),
            height_pt=float(data.get("height_pt", 842.0)),
            rotation=int(data.get("rotation", 0)),
            has_crop_diff=bool(data.get("has_crop_diff", False)),
            is_oversized=bool(data.get("is_oversized", False)),
            scale_factor=float(data.get("scale_factor", 1.0)),
            char_count=int(data.get("char_count", 0)),
            visible_chars=int(data.get("visible_chars", 0)),
            garbled_ratio=float(data.get("garbled_ratio", 0.0)),
            has_missing_tounicode_fonts=bool(
                data.get("has_missing_tounicode_fonts", False)
            ),
            missing_tounicode_char_ratio=float(
                data.get("missing_tounicode_char_ratio", 0.0)
            ),
            image_coverage=float(data.get("image_coverage", 0.0)),
            has_invisible_text=bool(data.get("has_invisible_text", False)),
            drawing_count=int(data.get("drawing_count", 0)),
            is_dense_vector=bool(data.get("is_dense_vector", False)),
            notes=[str(n) for n in (data.get("notes") or [])],
        )


@dataclass
class FilePreflight:
    """Document-level preflight analysis result."""

    file_path: str
    file_name: str = ""
    file_size: int = 0
    page_count: int = 0
    doc_kind: DocKind = DocKind.NATIVE
    error_code: ErrorCode = ErrorCode.OK
    error_message: str = ""
    is_encrypted: bool = False
    needs_password: bool = False
    password_accepted: bool = True
    is_full_scan: bool = False
    scanned_pages: int = 0
    garbled_pages: int = 0
    native_pages: int = 0
    hybrid_ocr_pages: int = 0
    vector_text_pages: int = 0
    blank_pages: int = 0
    rotated_pages: int = 0
    oversized_pages: int = 0
    dense_vector_pages: int = 0
    has_toc: bool = False
    has_forms: bool = False
    has_annotations: bool = False
    looks_like_book: bool = False
    recommended_preset: PresetId = PresetId.GENERAL
    recommended_mode: ConvertMode = ConvertMode.FLOWING
    warnings: list[str] = field(default_factory=list)
    page_analyses: list[PageAnalysis] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.file_name and self.file_path:
            self.file_name = os.path.basename(self.file_path)

    @property
    def is_ok(self) -> bool:
        return self.error_code == ErrorCode.OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "file_name": self.file_name,
            "file_size": int(self.file_size),
            "page_count": int(self.page_count),
            "doc_kind": self.doc_kind.value,
            "error_code": self.error_code.value,
            "error_message": self.error_message,
            "is_encrypted": bool(self.is_encrypted),
            "needs_password": bool(self.needs_password),
            "password_accepted": bool(self.password_accepted),
            "is_full_scan": bool(self.is_full_scan),
            "scanned_pages": int(self.scanned_pages),
            "garbled_pages": int(self.garbled_pages),
            "native_pages": int(self.native_pages),
            "hybrid_ocr_pages": int(self.hybrid_ocr_pages),
            "vector_text_pages": int(self.vector_text_pages),
            "blank_pages": int(self.blank_pages),
            "rotated_pages": int(self.rotated_pages),
            "oversized_pages": int(self.oversized_pages),
            "dense_vector_pages": int(self.dense_vector_pages),
            "has_toc": bool(self.has_toc),
            "has_forms": bool(self.has_forms),
            "has_annotations": bool(self.has_annotations),
            "looks_like_book": bool(self.looks_like_book),
            "recommended_preset": self.recommended_preset.value,
            "recommended_mode": self.recommended_mode.value,
            "warnings": [str(w) for w in self.warnings],
            "page_analyses": [p.to_dict() for p in self.page_analyses],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FilePreflight:
        raw_analyses = data.get("page_analyses") or []
        return cls(
            file_path=str(data.get("file_path", "")),
            file_name=str(data.get("file_name", "")),
            file_size=int(data.get("file_size", 0)),
            page_count=int(data.get("page_count", 0)),
            doc_kind=_enum_from(DocKind, data.get("doc_kind"), DocKind.NATIVE),
            error_code=_enum_from(ErrorCode, data.get("error_code"), ErrorCode.OK),
            error_message=str(data.get("error_message", "")),
            is_encrypted=bool(data.get("is_encrypted", False)),
            needs_password=bool(data.get("needs_password", False)),
            password_accepted=bool(data.get("password_accepted", True)),
            is_full_scan=bool(data.get("is_full_scan", False)),
            scanned_pages=int(data.get("scanned_pages", 0)),
            garbled_pages=int(data.get("garbled_pages", 0)),
            native_pages=int(data.get("native_pages", 0)),
            hybrid_ocr_pages=int(data.get("hybrid_ocr_pages", 0)),
            vector_text_pages=int(data.get("vector_text_pages", 0)),
            blank_pages=int(data.get("blank_pages", 0)),
            rotated_pages=int(data.get("rotated_pages", 0)),
            oversized_pages=int(data.get("oversized_pages", 0)),
            dense_vector_pages=int(data.get("dense_vector_pages", 0)),
            has_toc=bool(data.get("has_toc", False)),
            has_forms=bool(data.get("has_forms", False)),
            has_annotations=bool(data.get("has_annotations", False)),
            looks_like_book=bool(data.get("looks_like_book", False)),
            recommended_preset=_enum_from(
                PresetId, data.get("recommended_preset"), PresetId.GENERAL
            ),
            recommended_mode=_enum_from(
                ConvertMode, data.get("recommended_mode"), ConvertMode.FLOWING
            ),
            warnings=[str(w) for w in (data.get("warnings") or [])],
            page_analyses=[
                PageAnalysis.from_dict(p)
                for p in raw_analyses
                if isinstance(p, Mapping)
            ],
        )


@dataclass
class ConvertProgress:
    """Real-time progress snapshot emitted during conversion."""

    task_id: str
    current_page: int = 0
    total_pages: int = 0
    percent: float = 0.0
    stage: str = ""
    message: str = ""
    elapsed_sec: float = 0.0
    rss_mb: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "current_page": int(self.current_page),
            "total_pages": int(self.total_pages),
            "percent": float(self.percent),
            "stage": self.stage,
            "message": self.message,
            "elapsed_sec": float(self.elapsed_sec),
            "rss_mb": float(self.rss_mb),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConvertProgress:
        return cls(
            task_id=str(data.get("task_id", "")),
            current_page=int(data.get("current_page", 0)),
            total_pages=int(data.get("total_pages", 0)),
            percent=float(data.get("percent", 0.0)),
            stage=str(data.get("stage", "")),
            message=str(data.get("message", "")),
            elapsed_sec=float(data.get("elapsed_sec", 0.0)),
            rss_mb=float(data.get("rss_mb", 0.0)),
        )


@dataclass
class ConvertReport:
    """Final per-file conversion outcome and diagnostic metrics."""

    task_id: str = ""
    source_path: str = ""
    output_path: str = ""
    status: QueueItemStatus = QueueItemStatus.DONE
    error_code: ErrorCode = ErrorCode.OK
    error_message: str = ""
    mode: ConvertMode = ConvertMode.FLOWING
    preset: PresetId = PresetId.GENERAL
    ocr_mode: OCRMode = OCRMode.AUTO
    total_pages: int = 0
    converted_pages: int = 0
    ocr_pages: int = 0
    fallback_image_pages: int = 0
    skipped_non_body_pages: int = 0
    failed_pages: list[int] = field(default_factory=list)
    tables_detected: int = 0
    tables_merged: int = 0
    images_extracted: int = 0
    watermarks_removed: int = 0
    hyperlinks_restored: int = 0
    headings_restored: int = 0
    elapsed_sec: float = 0.0
    peak_rss_mb: float = 0.0
    output_size_bytes: int = 0
    warnings: list[str] = field(default_factory=list)
    sanitized: bool = False
    created_at: str = field(default_factory=utc_now_iso)

    @property
    def is_success(self) -> bool:
        return self.status in (QueueItemStatus.DONE, QueueItemStatus.PARTIAL) and (
            self.error_code == ErrorCode.OK
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "source_path": self.source_path,
            "output_path": self.output_path,
            "status": self.status.value,
            "error_code": self.error_code.value,
            "error_message": self.error_message,
            "mode": self.mode.value,
            "preset": self.preset.value,
            "ocr_mode": self.ocr_mode.value,
            "total_pages": int(self.total_pages),
            "converted_pages": int(self.converted_pages),
            "ocr_pages": int(self.ocr_pages),
            "fallback_image_pages": int(self.fallback_image_pages),
            "skipped_non_body_pages": int(self.skipped_non_body_pages),
            "failed_pages": [int(p) for p in self.failed_pages],
            "tables_detected": int(self.tables_detected),
            "tables_merged": int(self.tables_merged),
            "images_extracted": int(self.images_extracted),
            "watermarks_removed": int(self.watermarks_removed),
            "hyperlinks_restored": int(self.hyperlinks_restored),
            "headings_restored": int(self.headings_restored),
            "elapsed_sec": float(self.elapsed_sec),
            "peak_rss_mb": float(self.peak_rss_mb),
            "output_size_bytes": int(self.output_size_bytes),
            "warnings": [str(w) for w in self.warnings],
            "sanitized": bool(self.sanitized),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConvertReport:
        return cls(
            task_id=str(data.get("task_id", "")),
            source_path=str(data.get("source_path", "")),
            output_path=str(data.get("output_path", "")),
            status=_enum_from(
                QueueItemStatus, data.get("status"), QueueItemStatus.FAILED
            ),
            error_code=_enum_from(ErrorCode, data.get("error_code"), ErrorCode.OK),
            error_message=str(data.get("error_message", "")),
            mode=_enum_from(ConvertMode, data.get("mode"), ConvertMode.FLOWING),
            preset=_enum_from(PresetId, data.get("preset"), PresetId.GENERAL),
            ocr_mode=_enum_from(OCRMode, data.get("ocr_mode"), OCRMode.AUTO),
            total_pages=int(data.get("total_pages", 0)),
            converted_pages=int(data.get("converted_pages", 0)),
            ocr_pages=int(data.get("ocr_pages", 0)),
            fallback_image_pages=int(data.get("fallback_image_pages", 0)),
            skipped_non_body_pages=int(data.get("skipped_non_body_pages", 0)),
            failed_pages=[int(p) for p in (data.get("failed_pages") or [])],
            tables_detected=int(data.get("tables_detected", 0)),
            tables_merged=int(data.get("tables_merged", 0)),
            images_extracted=int(data.get("images_extracted", 0)),
            watermarks_removed=int(data.get("watermarks_removed", 0)),
            hyperlinks_restored=int(data.get("hyperlinks_restored", 0)),
            headings_restored=int(data.get("headings_restored", 0)),
            elapsed_sec=float(data.get("elapsed_sec", 0.0)),
            peak_rss_mb=float(data.get("peak_rss_mb", 0.0)),
            output_size_bytes=int(data.get("output_size_bytes", 0)),
            warnings=[str(w) for w in (data.get("warnings") or [])],
            sanitized=bool(data.get("sanitized", False)),
            created_at=str(data.get("created_at") or utc_now_iso()),
        )


@dataclass
class HistoryRecord:
    """Persisted conversion history entry (never stores passwords or doc text)."""

    id: int | None = None
    task_id: str = ""
    source_path: str = ""
    source_name: str = ""
    output_path: str = ""
    status: QueueItemStatus = QueueItemStatus.DONE
    error_code: ErrorCode = ErrorCode.OK
    error_message: str = ""
    mode: ConvertMode = ConvertMode.FLOWING
    preset: PresetId = PresetId.GENERAL
    ocr_mode: OCRMode = OCRMode.AUTO
    page_range: str = ""
    total_pages: int = 0
    converted_pages: int = 0
    ocr_pages: int = 0
    tables_detected: int = 0
    elapsed_sec: float = 0.0
    output_size_bytes: int = 0
    warnings: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now_iso)

    def __post_init__(self) -> None:
        if not self.source_name and self.source_path:
            self.source_name = os.path.basename(self.source_path)

    @classmethod
    def from_report(
        cls, report: ConvertReport, page_range: str = ""
    ) -> HistoryRecord:
        return cls(
            task_id=report.task_id,
            source_path=report.source_path,
            source_name=os.path.basename(report.source_path) if report.source_path else "",
            output_path=report.output_path,
            status=report.status,
            error_code=report.error_code,
            error_message=report.error_message,
            mode=report.mode,
            preset=report.preset,
            ocr_mode=report.ocr_mode,
            page_range=page_range,
            total_pages=report.total_pages,
            converted_pages=report.converted_pages,
            ocr_pages=report.ocr_pages,
            tables_detected=report.tables_detected,
            elapsed_sec=report.elapsed_sec,
            output_size_bytes=report.output_size_bytes,
            warnings=list(report.warnings),
            created_at=report.created_at or utc_now_iso(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "source_path": self.source_path,
            "source_name": self.source_name,
            "output_path": self.output_path,
            "status": self.status.value,
            "error_code": self.error_code.value,
            "error_message": self.error_message,
            "mode": self.mode.value,
            "preset": self.preset.value,
            "ocr_mode": self.ocr_mode.value,
            "page_range": self.page_range,
            "total_pages": int(self.total_pages),
            "converted_pages": int(self.converted_pages),
            "ocr_pages": int(self.ocr_pages),
            "tables_detected": int(self.tables_detected),
            "elapsed_sec": float(self.elapsed_sec),
            "output_size_bytes": int(self.output_size_bytes),
            "warnings": [str(w) for w in self.warnings],
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> HistoryRecord:
        raw_id = data.get("id")
        return cls(
            id=int(raw_id) if raw_id is not None else None,
            task_id=str(data.get("task_id", "")),
            source_path=str(data.get("source_path", "")),
            source_name=str(data.get("source_name", "")),
            output_path=str(data.get("output_path", "")),
            status=_enum_from(
                QueueItemStatus, data.get("status"), QueueItemStatus.DONE
            ),
            error_code=_enum_from(ErrorCode, data.get("error_code"), ErrorCode.OK),
            error_message=str(data.get("error_message", "")),
            mode=_enum_from(ConvertMode, data.get("mode"), ConvertMode.FLOWING),
            preset=_enum_from(PresetId, data.get("preset"), PresetId.GENERAL),
            ocr_mode=_enum_from(OCRMode, data.get("ocr_mode"), OCRMode.AUTO),
            page_range=str(data.get("page_range", "")),
            total_pages=int(data.get("total_pages", 0)),
            converted_pages=int(data.get("converted_pages", 0)),
            ocr_pages=int(data.get("ocr_pages", 0)),
            tables_detected=int(data.get("tables_detected", 0)),
            elapsed_sec=float(data.get("elapsed_sec", 0.0)),
            output_size_bytes=int(data.get("output_size_bytes", 0)),
            warnings=[str(w) for w in (data.get("warnings") or [])],
            created_at=str(data.get("created_at") or utc_now_iso()),
        )


__all__ = [
    "ConflictPolicy",
    "ConvertMode",
    "ConvertOptions",
    "ConvertProgress",
    "ConvertReport",
    "DEFAULT_OCR_HUB_URL",
    "DocKind",
    "ErrorCode",
    "FilePreflight",
    "HeaderFooterMode",
    "HistoryRecord",
    "OCRMode",
    "OCRProvider",
    "PageAnalysis",
    "PageType",
    "PresetId",
    "QueueItemStatus",
    "VALID_OCR_HUB_MODELS",
    "error_message_zh",
    "normalize_ocr_hub_model",
    "sanitize_ocr_hub_url",
    "utc_now_iso",
]
