        )
    elif has_cell_shading:
        # Modern shaded / zebra-striped borderless report: hide all gridlines and rely purely on fill shading
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            "</w:tblBorders>"
        )
    else:
        borders_xml = (
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="E5E5E5"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            "</w:tblBorders>"
        )
    tblPr.append(parse_xml(borders_xml))

    tblCellMar = parse_xml(
        f'<w:tblCellMar {nsdecls("w")}>'
        '<w:top w:w="60" w:type="dxa"/>'
        '<w:bottom w:w="60" w:type="dxa"/>'
        '<w:left w:w="90" w:type="dxa"/>'
        '<w:right w:w="90" w:type="dxa"/>'
        "</w:tblCellMar>"
    )
    tblPr.append(tblCellMar)

    # Build tblGrid
    tblGrid = OxmlElement("w:tblGrid")
    for w_tw in col_twips:
        gc_el = OxmlElement("w:gridCol")
        gc_el.set(qn("w:w"), str(w_tw))
        tblGrid.append(gc_el)
    tbl.append(tblGrid)

    cjk_font = options.cjk_font or "Microsoft YaHei"
    first_cell_pb_applied = False

    # Build every row strictly honoring sum(gridSpan) == n_cols and trailing w:p in every w:tc
    for r in range(n_rows):
        tr = OxmlElement("w:tr")
        trPr = OxmlElement("w:trPr")
        trPr.append(OxmlElement("w:cantSplit"))
        if r < hdr_rows:
            trPr.append(OxmlElement("w:tblHeader"))
        tr.append(trPr)

        c = 0
        while c < n_cols:
            ent = owner[r][c]
            if ent is None:
                r0, rs, cs = r, 1, 1
                is_vmerge_cont = False
                is_vmerge_start = False
                cell_data = EnhancedCell(row=r, col=c, text="")
            else:
                r0, c0, rs, cs, cell_data = ent
                is_vmerge_start = (r == r0 and rs > 1)
                is_vmerge_cont = (r > r0)

            cell_w_tw = sum(col_twips[c : min(n_cols, c + cs)])
            tc = OxmlElement("w:tc")
            tcPr = OxmlElement("w:tcPr")

            tcW = OxmlElement("w:tcW")
            tcW.set(qn("w:w"), str(cell_w_tw))
            tcW.set(qn("w:type"), "dxa")
            tcPr.append(tcW)

            if cs > 1:
                gs_el = OxmlElement("w:gridSpan")
                gs_el.set(qn("w:val"), str(cs))
                tcPr.append(gs_el)

            if is_vmerge_start:
                vm_el = OxmlElement("w:vMerge")
                vm_el.set(qn("w:val"), "restart")
                tcPr.append(vm_el)
            elif is_vmerge_cont:
                vm_el = OxmlElement("w:vMerge")
                tcPr.append(vm_el)

            # Three-line / horizontal-line table header bottom separator rule (supports multi-row headers!)
            if block.is_three_line and hdr_rows > 0:
                if r == hdr_rows - 1:
                    tcPr.append(
                        parse_xml(
                            f'<w:tcBorders {nsdecls("w")}>'
                            '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="000000"/>'
                            "</w:tcBorders>"
                        )
                    )
                elif r < hdr_rows - 1 and cs > 1 and (r0 + rs - 1) < hdr_rows - 1:
                    tcPr.append(
                        parse_xml(
                            f'<w:tcBorders {nsdecls("w")}>'
                            '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
                            "</w:tcBorders>"
                        )
                    )
            elif has_inside_h and hdr_rows > 0 and r == hdr_rows - 1:
                tcPr.append(
                    parse_xml(
                        f'<w:tcBorders {nsdecls("w")}>'
                        '<w:bottom w:val="single" w:sz="6" w:space="0" w:color="555555"/>'
                        "</w:tcBorders>"
                    )
                )

            if cell_data.bg_color and len(cell_data.bg_color) == 6:
                shd = OxmlElement("w:shd")
                shd.set(qn("w:val"), "clear")
                shd.set(qn("w:color"), "auto")
                shd.set(qn("w:fill"), cell_data.bg_color)
                tcPr.append(shd)

            vAlign = OxmlElement("w:vAlign")
            vAlign.set(qn("w:val"), "center")
            tcPr.append(vAlign)
            tc.append(tcPr)

            # Populate paragraphs (at least one w:p guaranteed as final element of w:tc!)
            text_lines = (
                [""]
                if is_vmerge_cont
                else (_sanitize_xml_text(cell_data.text).split("\n") or [""])
            )
            align_val = cell_data.alignment if cell_data.alignment in ("left", "center", "right") else "left"
            fs_half_pt = str(int(round(max(6.0, min(28.0, cell_data.font_size_pt or 10.0)) * 2)))
            cell_font_hint = getattr(cell_data, "font_name", "") or ""
            cell_color_hex = getattr(cell_data, "color_hex", None)

            for line_i, line_txt in enumerate(text_lines):
                p_el = OxmlElement("w:p")
                pPr = OxmlElement("w:pPr")
                if page_break_before and not first_cell_pb_applied and r == 0 and c == 0 and line_i == 0:
                    pPr.append(OxmlElement("w:pageBreakBefore"))
                    first_cell_pb_applied = True
                sp_el = OxmlElement("w:spacing")
                sp_el.set(qn("w:before"), "20")
                sp_el.set(qn("w:after"), "20")
                pPr.append(sp_el)
                jc = OxmlElement("w:jc")
                jc.set(qn("w:val"), align_val)
                pPr.append(jc)
                p_el.append(pPr)

                if line_txt:
                    has_astral = contains_astral_cjk(line_txt)
                    lat_f, ea_f = map_pdf_font(cell_font_hint, prefer_cjk=cjk_font, has_astral=has_astral)
                    if has_astral:
                        ea_f = astral_cjk_font_for_text(line_txt)

                    r_el = OxmlElement("w:r")
                    rPr = OxmlElement("w:rPr")
                    rFonts = OxmlElement("w:rFonts")
                    rFonts.set(qn("w:ascii"), lat_f)
                    rFonts.set(qn("w:hAnsi"), lat_f)
                    rFonts.set(qn("w:eastAsia"), ea_f)
                    rFonts.set(qn("w:cs"), lat_f)
                    rPr.append(rFonts)
                    if cell_data.bold or (r < hdr_rows and block.has_header_row):
                        rPr.append(OxmlElement("w:b"))
                    if cell_color_hex and len(cell_color_hex) == 6:
                        col_el = OxmlElement("w:color")
                        col_el.set(qn("w:val"), cell_color_hex.upper())
                        rPr.append(col_el)
                    sz = OxmlElement("w:sz")
                    sz.set(qn("w:val"), fs_half_pt)
                    szCs = OxmlElement("w:szCs")
                    szCs.set(qn("w:val"), fs_half_pt)
                    rPr.append(sz)
                    rPr.append(szCs)
                    r_el.append(rPr)

                    t_el = OxmlElement("w:t")
                    t_el.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
                    t_el.text = line_txt
                    r_el.append(t_el)
                    p_el.append(r_el)

                tc.append(p_el)

            tr.append(tc)
            c += cs

        tbl.append(tr)


def _write_image_to_doc(
    doc: Document,
    block: ImageBlock,
    geom: PageGeometry,
    *,
    page_break_before: bool = False,
) -> bool:
    """Embed an ImageBlock cleanly into the single Document preserving exact aspect ratio."""
    if not block.image_bytes:
        return False

    printable_w = max(72.0, geom.width_pt - min(geom.margin_left_pt, 72.0) - min(geom.margin_right_pt, 72.0))
    printable_h = max(72.0, geom.height_pt - min(geom.margin_top_pt, 72.0) - min(geom.margin_bottom_pt, 72.0) - 12.0)

    disp_w = float(block.width_pt or 0.0)
    disp_h = float(block.height_pt or 0.0)
    if (disp_w <= 1.0 or disp_h <= 1.0) and block.width_px > 0 and block.height_px > 0:
        disp_w = float(block.width_px) * 72.0 / 200.0
        disp_h = float(block.height_px) * 72.0 / 200.0
    if disp_w <= 1.0 or disp_h <= 1.0:
        disp_w, disp_h = printable_w * 0.8, printable_h * 0.5

    # Strictly proportional scaling to guarantee aspect ratio error < 0.2%
    scale = min(1.0, printable_w / disp_w, printable_h / disp_h)
    final_w = disp_w * scale
    final_h = disp_h * scale
    if min(final_w, final_h) < 8.0:
        up = 8.0 / max(0.1, min(final_w, final_h))
        final_w *= up
        final_h *= up

    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p.paragraph_format.space_before = Pt(2)
    p.paragraph_format.space_after = Pt(4)
    if page_break_before:
        p.paragraph_format.page_break_before = True

    run = p.add_run()
    bio = io.BytesIO(block.image_bytes)
    try:
        run.add_picture(bio, width=Pt(final_w), height=Pt(final_h))
        return True
    finally:
        bio.close()


def _write_page_ir_to_doc(
    doc: Document,
    page_ir: PageIR,
    options: ConvertOptions,
    stats: ConvertStats,
    *,
    need_page_break_before: bool = False,
) -> bool:
    """Write all blocks of a PageIR into the single main Document. Returns True if anything emitted."""
    emitted_any = False
    pending_pb = need_page_break_before

    for block in page_ir.blocks:
        if isinstance(block, ParagraphBlock):
            _write_paragraph_to_doc(
                doc,
                block,
                options,
                page_break_before=pending_pb,
                geom=page_ir.geometry,
            )
            pending_pb = False
            emitted_any = True
        elif isinstance(block, TableBlock):
            _write_table_to_doc(doc, block, page_ir.geometry, options, page_break_before=pending_pb)
            stats.tables_detected += 1
            pending_pb = False
            emitted_any = True
        elif isinstance(block, ImageBlock):
            if _write_image_to_doc(doc, block, page_ir.geometry, page_break_before=pending_pb):
                stats.images_embedded += 1
                pending_pb = False
                emitted_any = True

    return emitted_any


# ---------------------------------------------------------------------------
# Document Body Font Size Calibration
# ---------------------------------------------------------------------------


def _estimate_document_body_font_size(fitz_doc: pymupdf.Document) -> float:
    """Sample up to 15 pages to estimate median body font size for consistent heading detection."""
    sample_sizes: list[float] = []
    limit = min(fitz_doc.page_count, 15)
    for idx in range(limit):
        try:
            page = fitz_doc.load_page(idx)
            tdict = page.get_text("dict", clip=page.rect, flags=_FAST_TEXT_DICT_FLAGS)
            for blk in tdict.get("blocks") or []:
                if blk.get("type") != 0:
                    continue
                for line in blk.get("lines") or []:
                    for sp in line.get("spans") or []:
                        txt = str(sp.get("text") or "").strip()
                        if len(txt) >= 3:
                            sz = float(sp.get("size", 0.0) or 0.0)
                            if 6.0 <= sz <= 24.0:
                                sample_sizes.append(round(sz, 1))
        except Exception:
            continue
        if len(sample_sizes) >= 400:
            break
    if not sample_sizes:
        return 10.5
    return float(statistics.median(sample_sizes))


def _compute_non_table_text_y_bounds(
    fitz_page: pymupdf.Page,
    tables: Sequence[EnhancedTable],
    hf_bboxes: Sequence[BBox],
) -> tuple[float | None, float | None]:
    """Return (min_y, max_y) of body text outside tables and headers/footers on this page."""
    suppress = [t.bbox for t in tables] + list(hf_bboxes)
    min_y: float | None = None
    max_y: float | None = None
    try:
        tdict = fitz_page.get_text("dict", clip=fitz_page.rect, flags=_FAST_TEXT_DICT_FLAGS)
    except Exception:
        return None, None
    for blk in tdict.get("blocks") or []:
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or []:
            for sp in line.get("spans") or []:
                if not str(sp.get("text") or "").strip():
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                cx = (float(sb[0]) + float(sb[2])) * 0.5
                cy = (float(sb[1]) + float(sb[3])) * 0.5
                if _point_in_any_bbox(cx, cy, suppress, pad=2.0):
                    continue
                if min_y is None or float(sb[1]) < min_y:
                    min_y = float(sb[1])
                if max_y is None or float(sb[3]) > max_y:
                    max_y = float(sb[3])
    return min_y, max_y


# ---------------------------------------------------------------------------
# Public Entry Point
# ---------------------------------------------------------------------------


class _LazyPlumberPool:
    """Lazily opens pdfplumber only when actually needed and recycles it every N pages to cap RSS."""

    def __init__(self, pdf_bytes: bytes, recycle_every: int = 12) -> None:
        self._pdf_bytes = pdf_bytes
        self._recycle_every = max(4, int(recycle_every))
        self._doc: Any = None
        self._failed = False
        self._uses = 0

    def get(self) -> Any | None:
        if self._failed:
            return None
        if self._doc is not None and self._uses >= self._recycle_every:
            self.close()
        if self._doc is None:
            try:
                self._doc = pdfplumber.open(io.BytesIO(self._pdf_bytes))
                self._uses = 0
            except Exception as exc:
                logger.debug("Lazy pdfplumber open failed: %s", exc)
                self._failed = True
                return None
        self._uses += 1
        return self._doc

    def close(self) -> None:
        if self._doc is not None:
            release_pdfplumber_caches(self._doc)
            try:
                self._doc.close()
            except Exception:
                pass
            self._doc = None
            self._uses = 0
            gc.collect()


def convert_flowing(
    pre: PreprocessedDoc,
    options: ConvertOptions,
    ocr: OCRBackend | None = None,
    on_progress: Callable[[ConvertProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[Document, ConvertStats]:
    """Convert a PreprocessedDoc into an editable flowing Word Document.

    Operates strictly on a single ``docx.Document()`` instance to guarantee
    intact OOXML relationship IDs across mixed native, complex-table, and OCR pages.
    """
    t0 = time.perf_counter()
    doc = Document()
    stats = ConvertStats(watermarks_removed=pre.meta.watermark_removed_count)

    def _check_cancel() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise FlowingCancelledError("流式转换已被用户取消")

    def _emit(page_num: int, total: int, pct: float, stage: str, msg: str) -> None:
        if on_progress is None:
            return
        try:
            on_progress(
                ConvertProgress(
                    task_id="",
                    current_page=page_num,
                    total_pages=total,
                    percent=round(pct, 1),
                    stage=stage,
                    message=msg,
                    elapsed_sec=round(time.perf_counter() - t0, 3),
                )
            )
        except Exception:
            pass

    fitz_doc = pymupdf.open(stream=pre.pdf_bytes, filetype="pdf")
    plumber_pool = _LazyPlumberPool(pre.pdf_bytes, recycle_every=12)

    try:
        total_pages = int(fitz_doc.page_count)
        stats.total_pages = total_pages
        if total_pages == 0:
            stats.elapsed_sec = round(time.perf_counter() - t0, 3)
            return doc, stats

        body_fs = _estimate_document_body_font_size(fitz_doc)

        # Phase 1: Lightweight table pre-pass across native pages (enables cross-page merging!)
        tables_by_page: dict[int, list[EnhancedTable]] = {}
        page_text_bounds: dict[int, tuple[float | None, float | None]] = {}

        if options.enhance_tables:
            for pno in range(total_pages):
                _check_cancel()
                analysis = _get_page_analysis(pre, pno)
                if (
                    analysis.page_type == PageType.BLANK
                    or _should_use_ocr(analysis, options)
                    or _should_image_fallback_directly(analysis, options)
                ):
                    continue

                fitz_page = fitz_doc.load_page(pno)
                try:
                    found = detect_and_enhance_tables(
                        pre.pdf_bytes,
                        pno,
                        options,
                        fitz_doc=fitz_doc,
                        plumber_factory=plumber_pool.get,
                    )
                except Exception as exc:
                    logger.debug("Table detection error on p%d: %s", pno, exc)
                    found = []

                if found:
                    tables_by_page[pno] = found
                    hf_bb: list[BBox] = []
                    if options.hf_mode != HeaderFooterMode.KEEP_BODY:
                        hf_bb.extend(pre.meta.header_footer.header_bboxes_by_page.get(pno, []))
                        hf_bb.extend(pre.meta.header_footer.footer_bboxes_by_page.get(pno, []))
                    page_text_bounds[pno] = _compute_non_table_text_y_bounds(fitz_page, found, hf_bb)

                if (pno + 1) % 20 == 0:
                    pymupdf.TOOLS.store_shrink(100)
                    gc.collect()

            # Release pdfplumber immediately after table pre-pass to free memory before page writing
            plumber_pool.close()

            if tables_by_page and options.merge_cross_page_tables:
                tables_by_page, merged_cnt = merge_cross_page_tables(
                    tables_by_page,
                    pre.meta.page_geometries,
                    enabled=True,
                    page_text_bounds=page_text_bounds,
                )
                stats.tables_merged = merged_cnt

        # Compute document-wide median page dimensions & TOC bookmarks for Pass A/B filtering
        all_w: list[float] = []
        all_h: list[float] = []
        if pre.meta.page_geometries:
            for g in pre.meta.page_geometries:
                if g.width_pt > 1.0 and g.height_pt > 1.0:
                    all_w.append(float(g.width_pt))
                    all_h.append(float(g.height_pt))
        else:
            for idx in range(total_pages):
                r = fitz_doc.load_page(idx).rect
                all_w.append(float(r.width))
                all_h.append(float(r.height))
        median_w = float(statistics.median(all_w)) if all_w else 595.28
        median_h = float(statistics.median(all_h)) if all_h else 841.89

        toc_titles_by_page: dict[int, list[str]] = {}
        for toc_item in getattr(pre.meta, "toc", None) or []:
            t_str = str(getattr(toc_item, "title", "") or "").strip()
            t_pidx = int(getattr(toc_item, "page_index", -1))
            if t_str and t_pidx >= 0:
                toc_titles_by_page.setdefault(t_pidx, []).append(t_str)

        body_only = bool(getattr(options, "body_only", False))
        ocr_candidate_count = sum(
            1 for pno in range(total_pages) if _should_use_ocr(_get_page_analysis(pre, pno), options)
        )
        # Use lightweight text-only PageIR buffering when body_only=True or multi-page OCR book
        # (pure native docs with body_only=False keep the zero-overhead direct streaming path for T12 RSS)
        use_book_buffer = body_only or (ocr_candidate_count >= 2)

        def _starts_with_table_cont(pno_i: int) -> bool:
            ptbls = tables_by_page.get(pno_i, [])
            return (
                bool(ptbls)
                and ptbls[0].continued_from_prev
                and (
                    page_text_bounds.get(pno_i, (None, None))[0] is None
                    or (page_text_bounds[pno_i][0] or 0) > ptbls[0].bbox[3]
                )
            )

        if use_book_buffer:
            # Phase 2 (Buffered Book Path): lightweight PageIR collection -> Pass B refinement -> single Document write
            buffered_pages: list[PageIR] = []

            for pno in range(total_pages):
                _check_cancel()
                fitz_page = fitz_doc.load_page(pno)
                geom = _get_page_geometry(pre, pno, fitz_page)
                analysis = _get_page_analysis(pre, pno)
                page_tables = tables_by_page.get(pno, [])
                p_toc_titles = toc_titles_by_page.get(pno, [])

                try:
                    if analysis.page_type == PageType.BLANK:
                        stats.blank_pages += 1
                        if body_only:
                            stats.skipped_non_body_pages += 1
                        else:
                            stats.converted_pages += 1
                        _emit(
                            pno + 1,
                            total_pages,
                            (pno + 1) / total_pages * 90.0,
                            "flowing",
                            f"第 {pno + 1}/{total_pages} 页（空白页）",
                        )
                        continue

                    if _should_use_ocr(analysis, options):
                        page_ir, _used_ocr = _process_ocr_page_to_ir(
                            fitz_page,
                            pno,
                            geom,
                            analysis,
                            options,
                            ocr,
                            pre.pdf_bytes,
                            total_pages=total_pages,
                            median_w=median_w,
                            median_h=median_h,
                            toc_titles=p_toc_titles,
                        )
                        if page_ir.source_kind == "blank_scan":
                            stats.blank_pages += 1
                            if body_only:
                                stats.skipped_non_body_pages += 1
                            else:
                                stats.converted_pages += 1
                        elif page_ir.source_kind == "skipped_pre_ocr":
                            stats.skipped_non_body_pages += 1
                        else:
                            buffered_pages.append(page_ir)

                    elif _should_image_fallback_directly(analysis, options):
                        if body_only:
                            skip_pre, _ = should_skip_page_before_ocr(
                                page_index=pno,
                                total_pages=total_pages,
                                geom=geom,
                                median_w=median_w,
                                median_h=median_h,
                                img_rgb=None,
                                toc_titles=p_toc_titles,
                                options=options,
                            )
                            if skip_pre:
                                stats.skipped_non_body_pages += 1
                                continue
                        warn = (
                            f"第 {pno + 1} 页为{'乱码/缺字库' if analysis.page_type == PageType.GARBLED else '扫描/转曲'}页"
                            "且已关闭 OCR，已降级保留高清页面图像。"
                        )
                        pil_fb = _render_page_rgb(
                            fitz_page, dpi=options.dpi_raster, pdf_bytes=pre.pdf_bytes, page_index=pno
                        )
                        try:
                            if _is_blank_scan_image(pil_fb):
                                stats.blank_pages += 1
                                if body_only:
                                    stats.skipped_non_body_pages += 1
                                else:
                                    stats.converted_pages += 1
                                continue
                            if body_only:
                                skip_vis, _ = should_skip_page_before_ocr(
                                    page_index=pno,
                                    total_pages=total_pages,
                                    geom=geom,
                                    median_w=median_w,
                                    median_h=median_h,
                                    img_rgb=pil_fb,
                                    toc_titles=p_toc_titles,
                                    options=options,
                                )
                                if skip_vis:
                                    stats.skipped_non_body_pages += 1
                                    continue
                            buffered_pages.append(_make_image_fallback_from_pil(pil_fb, pno, geom, warn))
                        finally:
                            pil_fb.close()

                    else:
                        # NATIVE (or clean HYBRID_OCR) page under body_only / mixed book mode
                        if body_only:
                            skip_pre, _ = should_skip_page_before_ocr(
                                page_index=pno,
                                total_pages=total_pages,
                                geom=geom,
                                median_w=median_w,
                                median_h=median_h,
                                img_rgb=None,
                                toc_titles=p_toc_titles,
                                options=options,
                            )
                            if skip_pre:
                                stats.skipped_non_body_pages += 1
                                continue
                        try:
                            page_ir = _parse_native_page_to_ir(
                                fitz_doc,
                                fitz_page,
                                pno,
                                geom,
                                analysis,
                                pre,
                                options,
                                page_tables,
                                body_fs,
                            )
                        except Exception as parse_exc:
                            logger.warning("Native parse failed on p%d, degrading to plain text: %s", pno, parse_exc)
                            stats.warnings.append(f"第 {pno + 1} 页版面解析异常（{parse_exc}），已降级为纯文本直出。")
                            page_ir = _parse_plain_fallback_to_ir(fitz_page, pno, geom)
                        buffered_pages.append(page_ir)

                except FlowingCancelledError:
                    raise
                except Exception as page_exc:
                    logger.warning("Page %d conversion failed, falling back to page image: %s", pno + 1, page_exc)
                    try:
                        fb_warn = f"第 {pno + 1} 页转换异常（{page_exc}），已自动降级为高清页图嵌入。"
                        fb_ir = _make_image_fallback_ir(
                            fitz_page, pno, geom, options.dpi_raster, pre.pdf_bytes, fb_warn
                        )
                        buffered_pages.append(fb_ir)
                    except Exception as fatal_exc:
                        stats.page_errors[pno] = str(fatal_exc)
                        stats.warnings.append(f"第 {pno + 1} 页降级嵌入失败: {fatal_exc}")

                _emit(
                    pno + 1,
                    total_pages,
                    (pno + 1) / total_pages * 90.0,
                    "flowing",
                    f"已完成第 {pno + 1}/{total_pages} 页",
                )

                if (pno + 1) % 15 == 0:
                    pymupdf.TOOLS.store_shrink(100)
                    gc.collect()

            _check_cancel()
            refined_pages, pass_b_skipped = filter_and_refine_ocr_pages(buffered_pages, pre.meta, options)
            stats.skipped_non_body_pages += pass_b_skipped
            buffered_pages.clear()

            prev_geom = None
            prev_emitted = False
            section_initialized = False

            for page_ir in refined_pages:
                _check_cancel()
                if page_ir.source_kind == "ocr":
                    stats.ocr_pages += 1
                elif page_ir.source_kind == "image_fallback":
                    stats.fallback_pages += 1
                elif page_ir.source_kind == "native":
                    stats.native_pages += 1
                stats.warnings.extend(page_ir.warnings)
                stats.converted_pages += 1

                if not page_ir.blocks:
                    continue

                need_pb = False
                if not section_initialized:
                    _apply_section_geometry(doc.sections[0], page_ir.geometry)
                    section_initialized = True
                else:
                    assert prev_geom is not None
                    if _needs_new_section(prev_geom, page_ir.geometry):
                        new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                        _apply_section_geometry(new_sec, page_ir.geometry)
                        need_pb = False
                    else:
                        suppress_pb = bool(getattr(page_ir, "_suppress_page_break", False))
                        need_pb = prev_emitted and not suppress_pb and not _starts_with_table_cont(page_ir.page_index)

                prev_geom = page_ir.geometry
                emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                prev_emitted = prev_emitted or emitted

            refined_pages.clear()
            _emit(total_pages, total_pages, 100.0, "flowing", f"已完成全部 {total_pages} 页")

        else:
            # Phase 2 (Direct Streaming Path): zero-buffer per-page conversion for native / single-OCR docs
            prev_geom = None
            prev_emitted = False

            for pno in range(total_pages):
                _check_cancel()
                fitz_page = fitz_doc.load_page(pno)
                geom = _get_page_geometry(pre, pno, fitz_page)
                analysis = _get_page_analysis(pre, pno)
                page_tables = tables_by_page.get(pno, [])

                # Configure section geometry (first page uses sections[0]; geometry change adds section break)
                need_pb = False
                if pno == 0:
                    _apply_section_geometry(doc.sections[0], geom)
                else:
                    assert prev_geom is not None
                    if _needs_new_section(prev_geom, geom):
                        new_sec = doc.add_section(WD_SECTION.NEW_PAGE)
                        _apply_section_geometry(new_sec, geom)
                        need_pb = False
                    else:
                        need_pb = prev_emitted and not _starts_with_table_cont(pno)

                prev_geom = geom

                # Route by PageType & OCR policy, isolating every single-page exception
                try:
                    if analysis.page_type == PageType.BLANK:
                        stats.blank_pages += 1
                        stats.converted_pages += 1
                        _emit(pno + 1, total_pages, (pno + 1) / total_pages * 100.0, "flowing", f"第 {pno + 1}/{total_pages} 页（空白页）")
                        continue

                    if _should_use_ocr(analysis, options):
                        page_ir, used_ocr = _process_ocr_page_to_ir(
                            fitz_page,
                            pno,
                            geom,
                            analysis,
                            options,
                            ocr,
                            pre.pdf_bytes,
                            total_pages=total_pages,
                            median_w=median_w,
                            median_h=median_h,
                            toc_titles=toc_titles_by_page.get(pno, []),
                        )
                        if page_ir.source_kind == "blank_scan":
                            stats.blank_pages += 1
                            stats.converted_pages += 1
                        else:
                            emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                            if used_ocr:
                                stats.ocr_pages += 1
                            else:
                                stats.fallback_pages += 1
                            stats.warnings.extend(page_ir.warnings)
                            stats.converted_pages += 1
                            prev_emitted = prev_emitted or emitted

                    elif _should_image_fallback_directly(analysis, options):
                        warn = (
                            f"第 {pno + 1} 页为{'乱码/缺字库' if analysis.page_type == PageType.GARBLED else '扫描/转曲'}页"
                            "且已关闭 OCR，已降级保留高清页面图像。"
                        )
                        pil_fb = _render_page_rgb(
                            fitz_page, dpi=options.dpi_raster, pdf_bytes=pre.pdf_bytes, page_index=pno
                        )
                        try:
                            if _is_blank_scan_image(pil_fb):
                                stats.blank_pages += 1
                                stats.converted_pages += 1
                            else:
                                page_ir = _make_image_fallback_from_pil(pil_fb, pno, geom, warn)
                                emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                                stats.fallback_pages += 1
                                stats.warnings.extend(page_ir.warnings)
                                stats.converted_pages += 1
                                prev_emitted = prev_emitted or emitted
                        finally:
                            pil_fb.close()

                    else:
                        # NATIVE (or clean HYBRID_OCR) page: parse in memory first so failures never pollute doc
                        try:
                            page_ir = _parse_native_page_to_ir(
                                fitz_doc,
                                fitz_page,
                                pno,
                                geom,
                                analysis,
                                pre,
                                options,
                                page_tables,
                                body_fs,
                            )
                        except Exception as parse_exc:
                            logger.warning("Native parse failed on p%d, degrading to plain text: %s", pno, parse_exc)
                            stats.warnings.append(f"第 {pno + 1} 页版面解析异常（{parse_exc}），已降级为纯文本直出。")
                            page_ir = _parse_plain_fallback_to_ir(fitz_page, pno, geom)

                        emitted = _write_page_ir_to_doc(doc, page_ir, options, stats, need_page_break_before=need_pb)
                        stats.native_pages += 1
                        stats.warnings.extend(page_ir.warnings)
                        stats.converted_pages += 1
                        prev_emitted = prev_emitted or emitted

                except FlowingCancelledError:
                    raise
                except Exception as page_exc:
                    # Last-resort isolation: render page as image so main Document stays valid and complete
                    logger.warning("Page %d conversion failed, falling back to page image: %s", pno + 1, page_exc)
                    try:
                        fb_warn = f"第 {pno + 1} 页转换异常（{page_exc}），已自动降级为高清页图嵌入。"
                        fb_ir = _make_image_fallback_ir(
                            fitz_page, pno, geom, options.dpi_raster, pre.pdf_bytes, fb_warn
                        )
                        emitted = _write_page_ir_to_doc(doc, fb_ir, options, stats, need_page_break_before=need_pb)
                        stats.fallback_pages += 1
                        stats.warnings.append(fb_warn)
                        stats.converted_pages += 1
                        prev_emitted = prev_emitted or emitted
                    except Exception as fatal_exc:
                        stats.page_errors[pno] = str(fatal_exc)
                        stats.warnings.append(f"第 {pno + 1} 页降级嵌入失败: {fatal_exc}")

                _emit(
                    pno + 1,
                    total_pages,
                    (pno + 1) / total_pages * 100.0,
                    "flowing",
                    f"已完成第 {pno + 1}/{total_pages} 页",
                )

                # Periodic memory cleanup for large documents (T12 120-page RSS < 100MB delta)
                if (pno + 1) % 15 == 0:
                    pymupdf.TOOLS.store_shrink(100)
                    gc.collect()

        # Ensure non-empty body so Word always opens cleanly even on all-blank PDFs
        if not prev_emitted and len(doc.paragraphs) == 0 and len(doc.tables) == 0:
            doc.add_paragraph("")

        stats.elapsed_sec = round(time.perf_counter() - t0, 3)
        return doc, stats
    finally:
        plumber_pool.close()
        try:
            fitz_doc.close()
        except Exception:
            pass
        pymupdf.TOOLS.store_shrink(100)
        gc.collect()


__all__ = [
    "FlowingCancelledError",
    "convert_flowing",
]
