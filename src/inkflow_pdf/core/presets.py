"""Frozen conversion presets for InkFlow PDF.

Defines the 4 canonical presets agreed in the architecture blueprint:
- GENERAL: Balanced flowing conversion with auto OCR, native H/F, tables & watermarks.
- ACADEMIC: Like GENERAL with strict multi-column reading order preservation.
- TABLE: Like GENERAL with header/footer stripping for clean table extraction.
- SCAN: Forced offline OCR flowing output without watermark/table heuristics.
"""

from __future__ import annotations

from dataclasses import dataclass

from inkflow_pdf.core.models import (
    ConvertMode,
    ConvertOptions,
    HeaderFooterMode,
    OCRMode,
    PresetId,
)


@dataclass(frozen=True)
class PresetSpec:
    """Immutable specification of a conversion preset."""

    id: PresetId
    name_zh: str
    name_en: str
    description_zh: str
    mode: ConvertMode
    ocr_mode: OCRMode
    hf_mode: HeaderFooterMode
    keep_images: bool
    remove_watermarks: bool
    enhance_tables: bool
    merge_cross_page_tables: bool
    multi_column_strict: bool

    def to_options(self, base: ConvertOptions | None = None) -> ConvertOptions:
        """Build a ConvertOptions instance carrying this preset's parameters.

        When ``base`` is provided, non-preset fields (such as ``output_dir``,
        ``conflict_policy``, ``page_range``, ``selected_pages``, ``ocr_lang``)
        are preserved from ``base``.
        """
        if base is None:
            return ConvertOptions(
                mode=self.mode,
                preset=self.id,
                ocr_mode=self.ocr_mode,
                hf_mode=self.hf_mode,
                keep_images=self.keep_images,
                remove_watermarks=self.remove_watermarks,
                enhance_tables=self.enhance_tables,
                merge_cross_page_tables=self.merge_cross_page_tables,
                multi_column_strict=self.multi_column_strict,
            )
        return base.copy(
            mode=self.mode,
            preset=self.id,
            ocr_mode=self.ocr_mode,
            hf_mode=self.hf_mode,
            keep_images=self.keep_images,
            remove_watermarks=self.remove_watermarks,
            enhance_tables=self.enhance_tables,
            merge_cross_page_tables=self.merge_cross_page_tables,
            multi_column_strict=self.multi_column_strict,
        )


PRESETS: dict[PresetId, PresetSpec] = {
    PresetId.GENERAL: PresetSpec(
        id=PresetId.GENERAL,
        name_zh="通用文档",
        name_en="General",
        description_zh="适合公文、报告与合同：重排流式、自动 OCR、原生页眉页脚、去水印与表格增强",
        mode=ConvertMode.FLOWING,
        ocr_mode=OCRMode.AUTO,
        hf_mode=HeaderFooterMode.NATIVE,
        keep_images=True,
        remove_watermarks=True,
        enhance_tables=True,
        merge_cross_page_tables=True,
        multi_column_strict=False,
    ),
    PresetId.ACADEMIC: PresetSpec(
        id=PresetId.ACADEMIC,
        name_zh="学术论文",
        name_en="Academic",
        description_zh="适合双栏/多栏论文：严格多栏阅读顺序还原，保留图文与引用结构",
        mode=ConvertMode.FLOWING,
        ocr_mode=OCRMode.AUTO,
        hf_mode=HeaderFooterMode.NATIVE,
        keep_images=True,
        remove_watermarks=True,
        enhance_tables=True,
        merge_cross_page_tables=True,
        multi_column_strict=True,
    ),
    PresetId.TABLE: PresetSpec(
        id=PresetId.TABLE,
        name_zh="财务表格",
        name_en="Tables",
        description_zh="适合报表与三线表文档：忽略干扰页眉页脚，专注表格增强与跨页合并",
        mode=ConvertMode.FLOWING,
        ocr_mode=OCRMode.AUTO,
        hf_mode=HeaderFooterMode.IGNORE,
        keep_images=True,
        remove_watermarks=True,
        enhance_tables=True,
        merge_cross_page_tables=True,
        multi_column_strict=False,
    ),
    PresetId.SCAN: PresetSpec(
        id=PresetId.SCAN,
        name_zh="扫描件 OCR",
        name_en="Scanned OCR",
        description_zh="适合纯图扫描件与乱码 PDF：强制启用 Windows 离线 OCR 重建可编辑文本流",
        mode=ConvertMode.FLOWING,
        ocr_mode=OCRMode.FORCE,
        hf_mode=HeaderFooterMode.IGNORE,
        keep_images=True,
        remove_watermarks=False,
        enhance_tables=False,
        merge_cross_page_tables=False,
        multi_column_strict=False,
    ),
}


def get_preset(preset_id: PresetId | str) -> PresetSpec:
    """Resolve a PresetId or string key into its frozen PresetSpec."""
    if isinstance(preset_id, PresetId):
        return PRESETS[preset_id]
    try:
        key = PresetId(str(preset_id).strip().lower())
    except ValueError as exc:
        raise KeyError(f"Unknown preset: {preset_id!r}") from exc
    return PRESETS[key]


def apply_preset(
    preset_id: PresetId | str, base: ConvertOptions | None = None
) -> ConvertOptions:
    """Return ConvertOptions configured according to the requested preset."""
    return get_preset(preset_id).to_options(base=base)


def list_presets() -> list[PresetSpec]:
    """Return all built-in presets in display order."""
    return [
        PRESETS[PresetId.GENERAL],
        PRESETS[PresetId.ACADEMIC],
        PRESETS[PresetId.TABLE],
        PRESETS[PresetId.SCAN],
    ]


__all__ = [
    "PRESETS",
    "PresetSpec",
    "apply_preset",
    "get_preset",
    "list_presets",
]
