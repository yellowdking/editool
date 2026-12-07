"""Layer-1 OPC archive repair (pgSz clamping, w:tc repair, docPr dedup, sRGB media) and finalizer."""

from __future__ import annotations

import io

from pathlib import Path

import posixpath

import re

import zipfile

import docx

from docx.document import Document as DocxDocument

from lxml import etree

from PIL import Image

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode

from inkflow_pdf.engine.cjk_fonts import apply_cjk_typography_detailed

from inkflow_pdf.engine.ir import (
    BBox,
    HeaderFooterSpec,
    PreprocessMeta,
    SanitizeReport,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

from .xml_utils import (
    A,
    MC,
    R,
    REL,
    REQUIRED_DOCUMENT_NSMAP,
    V,
    W,
    WORD_MAX_TABLE_COLS,
    WP,
    _RASTER_EXTS,
    _paragraph_own_text,
    _sanitize_font_table_xml,
    logger,
    strip_invalid_xml_chars,
)
from .headers_bookmarks import (
    _collect_paragraphs_by_page,
    _inject_headers_footers,
    _inject_page_bookmarks,
)
from .links_forms import (
    _append_missing_forms_and_annotations,
    _inject_hyperlinks,
    _inject_toc_headings,
    _preclean_doc_xml_text_nodes,
)

# ---------------------------------------------------------------------------
# Stage 4: Layer-1 Full ZIP/OPC Word-Crash Sanitization & Auto-Repair
# ---------------------------------------------------------------------------


def _resolve_rels_path(part_name: str) -> str:
    if "/" not in part_name:
        return f"_rels/{part_name}.rels"
    directory, base = part_name.rsplit("/", 1)
    return f"{directory}/_rels/{base}.rels"


def _resolve_rel_target(rels_path: str, target: str) -> str:
    if target.startswith("/"):
        return target.lstrip("/")
    if rels_path == "_rels/.rels":
        base_dir = ""
    else:
        rels_dir = posixpath.dirname(rels_path)
        base_dir = posixpath.dirname(rels_dir)
    joined = posixpath.join(base_dir, target) if base_dir else target
    return posixpath.normpath(joined).lstrip("/")


def _ensure_document_root_namespaces(root: etree._Element) -> etree._Element:
    """Rebuild ``<w:document>`` root with complete required namespaces and ``mc:Ignorable="w14 wp14"``."""
    merged_nsmap: dict[str | None, str] = dict(root.nsmap)
    for prefix, uri in REQUIRED_DOCUMENT_NSMAP.items():
        merged_nsmap[prefix] = uri

    new_root = etree.Element(root.tag, nsmap=merged_nsmap)
    for k, v in root.attrib.items():
        new_root.set(k, v)
    new_root.set(f"{MC}Ignorable", "w14 wp14")
    for child in list(root):
        new_root.append(child)
    return new_root


def _clamp_section_pgsz(root: etree._Element, report: SanitizeReport) -> None:
    """Clamp every ``w:pgSz/@w:w`` and ``@w:h`` into ``[144, 31680]`` twips and fix ``w:orient``."""
    for pgsz in root.findall(f".//{W}pgSz"):
        w_val: int | None = None
        h_val: int | None = None
        for attr, default_twips in ((f"{W}w", 11906), (f"{W}h", 16838)):
            raw = pgsz.get(attr)
            clamped_needed = False
            try:
                val = int(raw) if raw is not None else default_twips
                if raw is None:
                    clamped_needed = True
            except ValueError:
                val = default_twips
                clamped_needed = True

            clamped = max(WORD_MIN_PAGE_TWIPS, min(WORD_MAX_PAGE_TWIPS, val))
            if clamped != val or clamped_needed:
                pgsz.set(attr, str(clamped))
                report.pgsz_clamped += 1
            if attr == f"{W}w":
                w_val = clamped
            else:
                h_val = clamped

        if w_val is not None and h_val is not None:
            if w_val > h_val:
                if (pgsz.get(f"{W}orient") or "").lower() != "landscape":
                    pgsz.set(f"{W}orient", "landscape")
            else:
                if f"{W}orient" in pgsz.attrib and pgsz.get(f"{W}orient") == "landscape":
                    del pgsz.attrib[f"{W}orient"]

        sect_pr = pgsz.getparent()
        if sect_pr is not None and w_val is not None and h_val is not None:
            pgmar = sect_pr.find(f"{W}pgMar")
            if pgmar is not None:
                for a1, a2, limit in (
                    (f"{W}left", f"{W}right", w_val),
                    (f"{W}top", f"{W}bottom", h_val),
                ):
                    try:
                        m1 = max(0, int(pgmar.get(a1, "0")))
                        m2 = max(0, int(pgmar.get(a2, "0")))
                    except ValueError:
                        continue
                    max_sum = max(0, limit - 288)
                    if m1 + m2 > max_sum and (m1 + m2) > 0:
                        scale = max_sum / float(m1 + m2)
                        pgmar.set(a1, str(int(m1 * scale)))
                        pgmar.set(a2, str(int(m2 * scale)))


def _cell_grid_span(tc: etree._Element) -> int:
    tc_pr = tc.find(f"{W}tcPr")
    if tc_pr is None:
        return 1
    gs = tc_pr.find(f"{W}gridSpan")
    if gs is None:
        return 1
    try:
        return max(1, int(gs.get(f"{W}val", "1")))
    except ValueError:
        return 1


def _set_cell_grid_span(tc: etree._Element, span: int) -> None:
    tc_pr = tc.find(f"{W}tcPr")
    if tc_pr is None:
        if span <= 1:
            return
        tc_pr = etree.Element(f"{W}tcPr")
        tc.insert(0, tc_pr)
    gs = tc_pr.find(f"{W}gridSpan")
    if span <= 1:
        if gs is not None:
            tc_pr.remove(gs)
        return
    if gs is None:
        gs = etree.SubElement(tc_pr, f"{W}gridSpan")
    gs.set(f"{W}val", str(span))


def _repair_tables(root: etree._Element, report: SanitizeReport) -> None:
    """Repair all ``w:tbl`` elements bottom-up: no 0-row tables, <=63 cols, every ``w:tc`` ends with ``w:p``."""
    for tbl in reversed(list(root.iter(f"{W}tbl"))):
        repaired_this_tbl = False

        for tr in list(tbl.findall(f"{W}tr")):
            if not tr.findall(f"{W}tc"):
                tbl.remove(tr)
                repaired_this_tbl = True

        rows = tbl.findall(f"{W}tr")
        if not rows:
            parent = tbl.getparent()
            if parent is not None:
                parent.remove(tbl)
            report.tables_repaired += 1
            continue

        for tr in rows:
            cells = tr.findall(f"{W}tc")
            used = 0
            last_kept_tc: etree._Element | None = None
            overflow_cells: list[etree._Element] = []

            for tc in cells:
                span = _cell_grid_span(tc)
                if used >= WORD_MAX_TABLE_COLS:
                    overflow_cells.append(tc)
                elif used + span > WORD_MAX_TABLE_COLS:
                    allowed = WORD_MAX_TABLE_COLS - used
                    _set_cell_grid_span(tc, allowed)
                    used = WORD_MAX_TABLE_COLS
                    last_kept_tc = tc
                    repaired_this_tbl = True
                else:
                    used += span
                    last_kept_tc = tc

            if overflow_cells and last_kept_tc is not None:
                repaired_this_tbl = True
                for extra_tc in overflow_cells:
                    for p_el in list(extra_tc.findall(f"{W}p")):
                        if _paragraph_own_text(p_el).strip():
                            extra_tc.remove(p_el)
                            last_kept_tc.append(p_el)
                    tr.remove(extra_tc)

        tbl_grid = tbl.find(f"{W}tblGrid")
        if tbl_grid is not None:
            gcols = tbl_grid.findall(f"{W}gridCol")
            if len(gcols) > WORD_MAX_TABLE_COLS:
                repaired_this_tbl = True
                extra_w = 0
                for gc_el in gcols[WORD_MAX_TABLE_COLS:]:
                    try:
                        extra_w += int(gc_el.get(f"{W}w", "0"))
                    except ValueError:
                        pass
                    tbl_grid.remove(gc_el)
                last_gc = gcols[WORD_MAX_TABLE_COLS - 1]
                try:
                    base_w = int(last_gc.get(f"{W}w", "0"))
                    if base_w + extra_w > 0:
                        last_gc.set(f"{W}w", str(base_w + extra_w))
                except ValueError:
                    pass

        for tr in tbl.findall(f"{W}tr"):
            for tc in tr.findall(f"{W}tc"):
                elem_children = [ch for ch in tc if isinstance(ch.tag, str)]
                if not elem_children or elem_children[-1].tag != f"{W}p":
                    etree.SubElement(tc, f"{W}p")
                    repaired_this_tbl = True

        if repaired_this_tbl:
            report.tables_repaired += 1


def _reindex_docpr_ids_global(
    content_roots: list[etree._Element],
    report: SanitizeReport,
) -> None:
    """Guarantee every ``wp:docPr/@id`` across document/headers/footers is a unique positive int."""
    seen: set[int] = set()
    all_docprs: list[etree._Element] = []
    for root in content_roots:
        all_docprs.extend(root.findall(f".//{WP}docPr"))

    used_valid: set[int] = set()
    for dp in all_docprs:
        raw = dp.get("id")
        try:
            val = int(raw) if raw is not None else -1
        except ValueError:
            val = -1
        if val > 0:
            used_valid.add(val)

    next_free = 1

    def _alloc_id() -> int:
        nonlocal next_free
        while next_free in used_valid or next_free in seen:
            next_free += 1
        val = next_free
        next_free += 1
        return val

    for dp in all_docprs:
        raw = dp.get("id")
        try:
            val = int(raw) if raw is not None else -1
        except ValueError:
            val = -1
        if val <= 0 or val in seen:
            new_id = _alloc_id()
            dp.set("id", str(new_id))
            if not (dp.get("name") or "").strip():
                dp.set("name", f"Object {new_id}")
            seen.add(new_id)
            report.docpr_ids_reindexed += 1
        else:
            seen.add(val)
            if not (dp.get("name") or "").strip():
                dp.set("name", f"Object {val}")


def _remove_enclosing_drawing_or_pict(el: etree._Element) -> bool:
    """Remove the nearest enclosing ``mc:AlternateContent``, ``w:drawing``, or ``w:pict``."""
    cur: etree._Element | None = el
    target: etree._Element | None = None
    while cur is not None:
        if cur.tag in (f"{MC}AlternateContent", f"{W}drawing", f"{W}pict"):
            target = cur
            if cur.tag == f"{MC}AlternateContent":
                break
        cur = cur.getparent()
    if target is not None and target.getparent() is not None:
        target.getparent().remove(target)
        return True
    return False


def _clean_dangling_rids_in_part(
    part_name: str,
    root: etree._Element,
    valid_rids: set[str],
    report: SanitizeReport,
) -> None:
    """Remove or unwrap any dangling ``r:embed``, ``r:link``, or ``r:id`` reference."""
    removed_nodes: set[int] = set()
    for el in list(root.iter()):
        if not isinstance(el.tag, str) or id(el) in removed_nodes or el.getparent() is None:
            continue
        for attr in (f"{R}embed", f"{R}link", f"{R}id"):
            rid = el.get(attr)
            if rid is None or rid in valid_rids:
                continue

            if el.tag == f"{W}hyperlink":
                parent = el.getparent()
                if parent is not None:
                    idx = list(parent).index(el)
                    for child in list(el):
                        el.remove(child)
                        parent.insert(idx, child)
                        idx += 1
                    parent.remove(el)
                    removed_nodes.add(id(el))
                    report.warnings.append(
                        f"已清理悬空超链接关系 {part_name} ({rid}) 并保留原文字"
                    )
                break
            if el.tag in (f"{W}headerReference", f"{W}footerReference"):
                parent = el.getparent()
                if parent is not None:
                    parent.remove(el)
                    removed_nodes.add(id(el))
                    report.warnings.append(f"已清理悬空页眉/页脚引用 {part_name} ({rid})")
                break
            if el.tag in (f"{A}blip", f"{V}imagedata"):
                if _remove_enclosing_drawing_or_pict(el):
                    removed_nodes.add(id(el))
                    report.warnings.append(f"已移除断链图片引用 {part_name} ({rid})")
                    break

            del el.attrib[attr]
            report.warnings.append(
                f"已清理悬空关系属性 {part_name} <{el.tag.split('}')[-1]}> ({rid})"
            )


def _sanitize_media_bytes(
    name: str,
    raw_bytes: bytes,
    report: SanitizeReport,
) -> bytes:
    """Ensure every raster media entry is Pillow-decodable and non-CMYK sRGB."""
    ext = Path(name).suffix.lower()
    if ext not in _RASTER_EXTS:
        return raw_bytes

    def _fallback_1x1() -> bytes:
        im = Image.new("RGB", (1, 1), (255, 255, 255))
        buf = io.BytesIO()
        fmt = "JPEG" if ext in (".jpg", ".jpeg") else "PNG"
        im.save(buf, format=fmt)
        return buf.getvalue()

    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            img.load()
            w_px, h_px = img.size
            if w_px <= 0 or h_px <= 0:
                report.warnings.append(f"替换无效零尺寸图片: {name}")
                return _fallback_1x1()

            orig_mode = (img.mode or "").upper()
            needs_convert = (
                "CMYK" in orig_mode
                or orig_mode not in ("RGB", "RGBA", "L", "1")
                or (ext in (".jpg", ".jpeg") and orig_mode not in ("RGB", "L"))
            )
            if not needs_convert:
                return raw_bytes

            if ext in (".jpg", ".jpeg"):
                if orig_mode in ("RGBA", "LA", "PA"):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    out_im = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    out_im = img.convert("RGB")
                buf = io.BytesIO()
                out_im.save(buf, format="JPEG", quality=92, subsampling=0)
            else:
                if orig_mode in ("RGBA", "LA", "PA"):
                    rgba = img.convert("RGBA")
                    bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
                    out_im = Image.alpha_composite(bg, rgba).convert("RGB")
                else:
                    out_im = img.convert("RGB")
                buf = io.BytesIO()
                fmt = (
                    "PNG"
                    if ext == ".png"
                    else ("BMP" if ext == ".bmp" else ("TIFF" if ext in (".tif", ".tiff") else "PNG"))
                )
                out_im.save(buf, format=fmt)

            report.cmyk_images_converted += 1
            return buf.getvalue()
    except Exception as exc:
        report.warnings.append(f"媒体图片解码失败已安全替换 ({name}): {exc}")
        return _fallback_1x1()


def sanitize_docx_bytes(
    raw_docx_bytes: bytes,
    report: SanitizeReport | None = None,
) -> bytes:
    """Execute full Layer-1 ZIP/OPC Word-Crash sanitization on raw ``.docx`` bytes."""
    rep = report if report is not None else SanitizeReport()
    entries: dict[str, bytes] = {}
    ordered_names: list[str] = []

    with zipfile.ZipFile(io.BytesIO(raw_docx_bytes), "r") as zin:
        for info in zin.infolist():
            ordered_names.append(info.filename)
            entries[info.filename] = zin.read(info.filename)

    all_entry_names = set(entries.keys())

    # 1. Decode & strip illegal XML 1.0 chars / lone surrogates across all .xml & .rels
    parsed_xml: dict[str, etree._Element] = {}
    strict_parser = etree.XMLParser(recover=False, huge_tree=True)
    recover_parser = etree.XMLParser(recover=True, huge_tree=True)

    for name in ordered_names:
        if not (name.endswith(".xml") or name.endswith(".rels")):
            continue
        raw = entries[name]
        try:
            text = raw.decode("utf-8", errors="surrogatepass")
        except Exception:
            text = raw.decode("utf-8", errors="replace")

        cleaned_text, stripped_cnt = strip_invalid_xml_chars(text)
        if stripped_cnt:
            rep.invalid_xml_chars_stripped += stripped_cnt
        cleaned_bytes = cleaned_text.encode("utf-8", errors="ignore")

        try:
            parsed_xml[name] = etree.fromstring(cleaned_bytes, parser=strict_parser)
        except etree.XMLSyntaxError as exc:
            rep.warnings.append(f"修复异常 XML 语法 ({name}): {exc}")
            recovered = etree.fromstring(cleaned_bytes, parser=recover_parser)
            if recovered is not None:
                parsed_xml[name] = recovered

    # 2. Sanitize media images (CMYK / abnormal modes -> sRGB, verify Pillow decode)
    for name in ordered_names:
        if name.startswith("word/media/") and not name.endswith("/"):
            entries[name] = _sanitize_media_bytes(name, entries[name], rep)

    # 3. Validate all .rels files and purge internal relationships pointing to missing files
    valid_rids_by_rels: dict[str, set[str]] = {}
    for name, rels_root in parsed_xml.items():
        if not name.endswith(".rels"):
            continue
        valid_ids: set[str] = set()
        for rel_el in list(rels_root.findall(f"{REL}Relationship")):
            rid = (rel_el.get("Id") or "").strip()
            target = rel_el.get("Target", "")
            tmode = rel_el.get("TargetMode", "Internal")
            if not rid:
                rels_root.remove(rel_el)
                rep.warnings.append(f"移除无 Id 关系项: {name}")
                continue
            if tmode != "External":
                target_clean = target.split("#", 1)[0]
                if target_clean:
                    resolved = _resolve_rel_target(name, target_clean)
                    if resolved not in all_entry_names:
                        rels_root.remove(rel_el)
                        rep.warnings.append(f"移除缺失目标内部关系 {name} ({rid} -> {resolved})")
                        continue
            valid_ids.add(rid)
        valid_rids_by_rels[name] = valid_ids

    # 4. Enforce word/document.xml root namespaces + mc:Ignorable="w14 wp14"
    if "word/document.xml" in parsed_xml:
        parsed_xml["word/document.xml"] = _ensure_document_root_namespaces(
            parsed_xml["word/document.xml"]
        )

    # 5. Repair page sizes, tables, docPr IDs, and dangling rIds across content parts
    content_part_names = [
        n
        for n in ordered_names
        if n in parsed_xml
        and (n == "word/document.xml" or re.fullmatch(r"word/(header|footer)\d*\.xml", n))
    ]
    for part_name in content_part_names:
        root = parsed_xml[part_name]
        if part_name == "word/document.xml":
            _clamp_section_pgsz(root, rep)
        _repair_tables(root, rep)
        rels_path = _resolve_rels_path(part_name)
        valid_rids = valid_rids_by_rels.get(rels_path, set())
        _clean_dangling_rids_in_part(part_name, root, valid_rids, rep)

    _reindex_docpr_ids_global([parsed_xml[n] for n in content_part_names], rep)

    # 5b. Enforce bidirectional Windows <-> macOS <w:altName> entries in word/fontTable.xml
    if "word/fontTable.xml" in parsed_xml:
        font_ref_roots = [parsed_xml[n] for n in content_part_names]
        if "word/styles.xml" in parsed_xml:
            font_ref_roots.append(parsed_xml["word/styles.xml"])
        _sanitize_font_table_xml(parsed_xml["word/fontTable.xml"], font_ref_roots)

    # 6. Reserialize modified XML parts and write clean ZIP archive
    for name, root in parsed_xml.items():
        entries[name] = etree.tostring(
            root,
            xml_declaration=True,
            encoding="UTF-8",
            standalone=True,
        )

    out_buf = io.BytesIO()
    with zipfile.ZipFile(out_buf, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for name in ordered_names:
            zout.writestr(name, entries[name])
    return out_buf.getvalue()


# ---------------------------------------------------------------------------
# Main Public Entry Point
# ---------------------------------------------------------------------------


def sanitize_and_finalize(
    doc: DocxDocument,
    meta: PreprocessMeta | None,
    options: ConvertOptions | None,
    output_tmp_path: Path | str,
) -> SanitizeReport:
    """Inject native metadata, enforce CJK typography, sanitize OOXML Layer-1, and save to disk."""
    report = SanitizeReport(ok=False, output_path=str(output_tmp_path))
    eff_meta = meta if meta is not None else PreprocessMeta()
    eff_opts = options if options is not None else ConvertOptions()
    out_path = Path(output_tmp_path)

    try:
        # 1. Core document properties
        if eff_meta.source_title:
            clean_title, cnt = strip_invalid_xml_chars(eff_meta.source_title)
            report.invalid_xml_chars_stripped += cnt
            if clean_title.strip():
                doc.core_properties.title = clean_title.strip()[:255]
        if eff_meta.source_author:
            clean_author, cnt = strip_invalid_xml_chars(eff_meta.source_author)
            report.invalid_xml_chars_stripped += cnt
            if clean_author.strip():
                doc.core_properties.author = clean_author.strip()[:255]

        # 2. Index pages, inject _page_N bookmarks, and inject native Word meta-structures
        page_paragraphs = _collect_paragraphs_by_page(doc)
        active_bookmarks = _inject_page_bookmarks(doc, eff_meta, page_paragraphs)
        _inject_headers_footers(doc, eff_meta, eff_opts, report)
        _inject_toc_headings(doc, eff_meta, eff_opts, report)
        _inject_hyperlinks(
            doc,
            eff_meta,
            eff_opts,
            report,
            page_paragraphs=page_paragraphs,
            active_bookmarks=active_bookmarks,
        )
        _append_missing_forms_and_annotations(
            doc,
            eff_meta,
            eff_opts,
            report,
            page_paragraphs=page_paragraphs,
        )

        # 3. Global CJK typography enforcement (covers body, tables, headers/footers, textboxes)
        cjk_warnings, runs_fixed, spaces_cleaned = getattr(__import__('sys').modules.get('inkflow_pdf.engine.ooxml_sanitizer'), 'apply_cjk_typography_detailed', apply_cjk_typography_detailed)(
            doc,
            default_cjk_font=eff_opts.cjk_font,
        )
        report.cjk_runs_fixed += runs_fixed
        report.fake_spaces_cleaned += spaces_cleaned
        report.warnings.extend(cjk_warnings)

        # 4. Pre-clean illegal XML text nodes and serialize to memory
        _preclean_doc_xml_text_nodes(doc, report)
        raw_buf = io.BytesIO()
        doc.save(raw_buf)

        # 5. Run full Layer-1 ZIP/OPC sanitization pass
        sanitized_bytes = sanitize_docx_bytes(raw_buf.getvalue(), report=report)

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(sanitized_bytes)

        # 6. Final reload self-check via python-docx
        reopened = docx.Document(str(out_path))
        _ = len(reopened.paragraphs)
        _ = len(reopened.tables)
        _ = len(reopened.sections)

        report.ok = True
        return report

    except Exception as exc:
        logger.exception("OOXML sanitization failed for %s", out_path)
        report.ok = False
        report.errors.append(f"OOXML 净化或自检失败: {exc}")
        return report
