"""Top-level in-memory PDF preprocessing pipeline (preprocess_pdf)."""

from __future__ import annotations

from dataclasses import dataclass, field, replace

from pathlib import Path

import sys
import threading

import pymupdf

from inkflow_pdf.core.models import (
    ConvertOptions,
    ErrorCode,
    HeaderFooterMode,
    PageAnalysis,
    PageType,
    RecognitionZones,
    ZoneExtractPolicy,
    ZoneRect,
)

from inkflow_pdf.core.page_range import parse_page_range_zero_based

from ..ir import (
    AnnotationSpec,
    BBox,
    FormFieldSpec,
    HeaderFooterSpec,
    LinkSpec,
    PageGeometry,
    PreprocessedDoc,
    PreprocessMeta,
    RasterizedRegion,
    TocSpec,
)

from ..preflight import (
    DENSE_VECTOR_THRESHOLD,
    FAST_TEXT_DICT_FLAGS,
    OVERSIZED_TARGET_PT,
    OVERSIZED_THRESHOLD_PT,
    _MUPDF_FATAL_KEYWORDS,
    analyze_page,
)

from .watermarks import (
    _check_cancel,
    _remove_watermarks_three_layer,
)
from .cleaning import (
    _detect_and_strip_headers_footers,
    _extract_sidecar_metadata,
    _meltdown_dense_vectors,
    _normalize_geometries,
)

# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


def _resolve_selected_pages(
    total_pages: int,
    selected_pages: list[int] | None,
    options: ConvertOptions,
) -> list[int]:
    """Resolve 0-based deduplicated sorted list of pages to convert."""
    if selected_pages is not None and len(selected_pages) > 0:
        valid = sorted({int(p) for p in selected_pages if 0 <= int(p) < total_pages})
        return valid if valid else list(range(total_pages))

    if options.selected_pages:
        valid = sorted({int(p) for p in options.selected_pages if 0 <= int(p) < total_pages})
        if valid:
            return valid

    if options.page_range and options.page_range.strip():
        return parse_page_range_zero_based(options.page_range, total_pages)

    return list(range(total_pages))


def preprocess_pdf(
    pdf_path: str | Path,
    options: ConvertOptions,
    password: str = "",
    selected_pages: list[int] | None = None,
    page_analyses: list[PageAnalysis] | None = None,
    cancel_event: threading.Event | None = None,
) -> PreprocessedDoc:
    """Non-destructively preprocess a PDF in memory for downstream Flowing/Exact conversion."""
    _check_cancel(cancel_event)

    path_str = str(pdf_path)
    raw_bytes = Path(pdf_path).read_bytes()
    src_doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
    subset_doc: pymupdf.Document | None = None
    norm_doc: pymupdf.Document | None = None

    try:
        was_encrypted = bool(src_doc.needs_pass)
        if was_encrypted:
            if src_doc.authenticate(password or "") == 0:
                raise PermissionError("PDF 密码错误或未提供打开密码")

        total_pages = int(src_doc.page_count)
        sel_pages = _resolve_selected_pages(total_pages, selected_pages, options)

        meta = PreprocessMeta(
            source_path=path_str,
            original_page_count=total_pages,
            selected_pages=list(sel_pages),
        )

        # Incrementally reuse caller-provided page_analyses by 0-based source page_index,
        # scanning ONLY selected_pages missing from src_analysis_map!
        tail_chunk = raw_bytes[-4096:] if len(raw_bytes) > 4096 else raw_bytes
        has_eof_marker = b"%%EOF" in tail_chunk

        src_analysis_map: dict[int, PageAnalysis] = {}
        if page_analyses:
            for pa in page_analyses:
                src_analysis_map[int(pa.page_index)] = pa

        aligned_analyses: list[PageAnalysis] = []
        for out_idx, src_idx in enumerate(sel_pages):
            _check_cancel(cancel_event)
            pa = src_analysis_map.get(src_idx)
            if pa is None:
                pymupdf.TOOLS.reset_mupdf_warnings()
                try:
                    pa = getattr(sys.modules.get('inkflow_pdf.engine.preprocessor'), 'analyze_page', analyze_page)(src_doc, src_idx)
                except Exception as exc:
                    err = ValueError(f"第 {src_idx + 1} 页解析失败: {exc}")
                    err.error_code = ErrorCode.ERR_INVALID_PDF  # type: ignore[attr-defined]
                    raise err from exc
                page_warn = (pymupdf.TOOLS.mupdf_warnings() or "").lower()
                if not has_eof_marker and any(kw in page_warn for kw in _MUPDF_FATAL_KEYWORDS):
                    err = ValueError("页面内容流损坏或截断")
                    err.error_code = ErrorCode.ERR_INVALID_PDF  # type: ignore[attr-defined]
                    raise err
            aligned_analyses.append(replace(pa, page_index=out_idx))

        # Step 1: Extract sidecar metadata (TOC, Links, Forms, Annotations)
        _extract_sidecar_metadata(src_doc, sel_pages, options, meta, cancel_event)

        # Step 2: Build working in-memory subset PDF WITHOUT per-page insert_pdf() duplication.
        # src_doc is already an in-memory buffer copy; selecting in-place preserves all shared
        # font, CMap, and image xrefs across all pages (critical for 100+ page RSS budgets).
        is_subset = sel_pages != list(range(total_pages))
        if is_subset:
            src_doc.select(sel_pages)
        subset_doc = src_doc

        # Step 3: Non-destructive 3-layer watermark removal (before show_pdf_page wrapping)
        if options.remove_watermarks:
            _remove_watermarks_three_layer(subset_doc, meta, cancel_event)

        # Step 4: Page geometry normalization (CropBox purge + Rotation baking + Oversized scale)
        norm_doc = _normalize_geometries(subset_doc, sel_pages, meta, cancel_event)

        # Sync normalized geometry back into aligned_analyses
        for out_idx, geom in enumerate(meta.page_geometries):
            if out_idx < len(aligned_analyses):
                aligned_analyses[out_idx] = replace(
                    aligned_analyses[out_idx],
                    page_index=out_idx,
                    width_pt=geom.width_pt,
                    height_pt=geom.height_pt,
                    rotation=0,
                    has_crop_diff=False,
                    scale_factor=geom.scale_factor,
                )

        # Step 5: Header & footer detection and surgical stripping (upright coords)
        # Skip 40% blind heuristic stripping when custom RecognitionZones are active;
        # downstream converters perform exact spatial cropping and R_hdr/R_ftr synthesis.
        hf_stripped = False
        if not (options.zones and options.zones.enabled):
            hf_stripped = bool(
                _detect_and_strip_headers_footers(norm_doc, meta, options.hf_mode, cancel_event)
            )

        # Step 6: Dense vector meltdown (>3000 paths -> 200 DPI PNG)
        _meltdown_dense_vectors(
            norm_doc, meta, aligned_analyses, options.dpi_raster, cancel_event
        )

        _check_cancel(cancel_event)
        doc_modified = (
            was_encrypted
            or is_subset
            or meta.watermark_removed_count > 0
            or (norm_doc is not subset_doc)
            or hf_stripped
            or len(meta.rasterized_regions) > 0
        )
        if doc_modified:
            out_bytes = norm_doc.tobytes(
                garbage=2 if norm_doc is not subset_doc else 1,
                deflate=False,
                encryption=pymupdf.PDF_ENCRYPT_NONE,
            )
        else:
            out_bytes = raw_bytes

        return PreprocessedDoc(
            pdf_bytes=out_bytes,
            meta=meta,
            page_analyses=aligned_analyses,
        )
    finally:
        closed_ids: set[int] = set()
        for d in (norm_doc, subset_doc, src_doc):
            if d is not None and id(d) not in closed_ids:
                closed_ids.add(id(d))
                try:
                    d.close()
                except Exception:
                    pass
