t_looks_like_book(page_count, analyses, toc_entries)

        # Document-level classification
        non_blank = len(analyses) - blank_pages
        if garbled_pages > 0:
            doc_kind = DocKind.GARBLED
        elif non_blank > 0 and (scanned_pages + vector_text_pages) == non_blank:
            doc_kind = DocKind.SCANNED
        elif (scanned_pages + hybrid_ocr_pages + vector_text_pages) > 0 and (
            native_pages > 0 or hybrid_ocr_pages > 0
        ):
            doc_kind = DocKind.HYBRID
        elif scanned_pages > 0:
            doc_kind = DocKind.SCANNED
        else:
            doc_kind = DocKind.NATIVE

        recommended_preset = (
            PresetId.SCAN
            if doc_kind in (DocKind.SCANNED, DocKind.GARBLED)
            else PresetId.GENERAL
        )

        warnings = build_preflight_warnings(analyses)

        return FilePreflight(
            file_path=path_str,
            file_size=file_size,
            page_count=page_count,
            doc_kind=doc_kind,
            error_code=ErrorCode.OK,
            error_message="",
            is_encrypted=is_encrypted,
            needs_password=False,
            password_accepted=True,
            is_full_scan=bool(full_scan or scan_count >= page_count),
            scanned_pages=scanned_pages,
            garbled_pages=garbled_pages,
            native_pages=native_pages,
            hybrid_ocr_pages=hybrid_ocr_pages,
            vector_text_pages=vector_text_pages,
            blank_pages=blank_pages,
            rotated_pages=rotated_pages,
            oversized_pages=oversized_pages,
            dense_vector_pages=dense_vector_pages,
            has_toc=has_toc,
            has_forms=has_forms,
            has_annotations=has_annotations,
            looks_like_book=looks_like_book,
            recommended_preset=recommended_preset,
            recommended_mode=ConvertMode.FLOWING,
            warnings=warnings,
            page_analyses=analyses,
        )
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass
