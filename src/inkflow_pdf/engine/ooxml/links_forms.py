"""TOC heading application, external/internal hyperlink wrapping, and form/annotation preservation."""

from __future__ import annotations

import copy

from docx.document import Document as DocxDocument

from docx.opc.constants import RELATIONSHIP_TYPE as RT

from docx.oxml import OxmlElement

from docx.oxml.ns import qn

from docx.shared import Pt

from docx.text.paragraph import Paragraph as DocxParagraph

from docx.text.run import Run as DocxRun

from lxml import etree

from inkflow_pdf.core.models import ConvertOptions, HeaderFooterMode

from inkflow_pdf.engine.ir import (
    BBox,
    HeaderFooterSpec,
    PreprocessMeta,
    SanitizeReport,
    WORD_MAX_PAGE_TWIPS,
    WORD_MIN_PAGE_TWIPS,
)

from .xml_utils import (
    R,
    W,
    WP,
    XML_SPACE,
    _ALLOWED_URI_SCHEMES,
    _iter_non_fallback_paragraphs,
    _normalize_match_text,
    _paragraph_own_text,
    logger,
    strip_invalid_xml_chars,
)
from .headers_bookmarks import (
    _collect_paragraphs_by_page,
    _has_explicit_page_break_run,
    _is_pure_page_break_paragraph,
)

def _apply_heading_style_to_p(doc: DocxDocument, p_elem: etree._Element, level: int) -> None:
    lvl = max(1, min(3, int(level)))
    style_name = f"Heading {lvl}"
    style_id = f"Heading{lvl}"
    try:
        st = doc.styles[style_name]
        if getattr(st, "style_id", None):
            style_id = str(st.style_id)
    except KeyError:
        pass

    ppr = p_elem.find(f"{W}pPr")
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        p_elem.insert(0, ppr)

    pstyle = ppr.find(f"{W}pStyle")
    if pstyle is None:
        pstyle = OxmlElement("w:pStyle")
        ppr.insert(0, pstyle)
    pstyle.set(qn("w:val"), style_id)

    outline = ppr.find(f"{W}outlineLvl")
    if outline is None:
        outline = OxmlElement("w:outlineLvl")
        ppr.append(outline)
    outline.set(qn("w:val"), str(lvl - 1))


def _inject_toc_headings(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
    report: SanitizeReport,
) -> None:
    if not options.keep_toc:
        return
    toc_items = list(getattr(meta, "toc", None) or getattr(meta, "toc_items", None) or [])
    if not toc_items:
        return

    body = doc.element.body
    if body is None:
        return

    paragraphs = _iter_non_fallback_paragraphs(body)
    para_infos: list[tuple[etree._Element, str]] = []
    for p_el in paragraphs:
        anc = p_el.getparent()
        in_table = False
        while anc is not None and anc is not body:
            if anc.tag == f"{W}tc":
                in_table = True
                break
            anc = anc.getparent()
        if in_table:
            continue
        norm = _normalize_match_text(_paragraph_own_text(p_el))
        if norm:
            para_infos.append((p_el, norm))

    matched_p_ids: set[int] = set()
    for item in toc_items:
        raw_title = getattr(item, "title", "") if not isinstance(item, dict) else item.get("title", "")
        raw_level = getattr(item, "level", 1) if not isinstance(item, dict) else item.get("level", 1)
        norm_title = _normalize_match_text(str(raw_title or ""))
        if not norm_title:
            continue

        target_p: etree._Element | None = None
        for p_el, norm_p in para_infos:
            if id(p_el) in matched_p_ids:
                continue
            if norm_p == norm_title:
                target_p = p_el
                break

        if target_p is None and len(norm_title) >= 3:
            for p_el, norm_p in para_infos:
                if id(p_el) in matched_p_ids:
                    continue
                if len(norm_p) > max(90, len(norm_title) + 16):
                    continue
                if norm_title in norm_p and (len(norm_title) / len(norm_p)) >= 0.65:
                    target_p = p_el
                    break
                if norm_p in norm_title and len(norm_p) >= 4 and (len(norm_p) / len(norm_title)) >= 0.75:
                    target_p = p_el
                    break

        if target_p is not None:
            _apply_heading_style_to_p(doc, target_p, int(raw_level or 1))
            matched_p_ids.add(id(target_p))
            report.headings_applied += 1


def _style_hyperlink_run(r_elem: etree._Element) -> None:
    rpr = r_elem.find(f"{W}rPr")
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        r_elem.insert(0, rpr)
    col = rpr.find(f"{W}color")
    if col is None:
        col = OxmlElement("w:color")
        rpr.append(col)
    col.set(qn("w:val"), "0563C1")

    u_el = rpr.find(f"{W}u")
    if u_el is None:
        u_el = OxmlElement("w:u")
        rpr.append(u_el)
    u_el.set(qn("w:val"), "single")


def _build_hyperlink_elem(
    doc: DocxDocument,
    *,
    uri: str = "",
    internal_anchor: str = "",
) -> etree._Element:
    hl = OxmlElement("w:hyperlink")
    if internal_anchor:
        hl.set(qn("w:anchor"), internal_anchor)
    else:
        r_id = doc.part.relate_to(uri, RT.HYPERLINK, is_external=True)
        hl.set(qn("r:id"), r_id)
    hl.set(qn("w:history"), "1")
    return hl


def _wrap_anchor_in_paragraph_hyperlink(
    doc: DocxDocument,
    p_elem: etree._Element,
    anchor: str,
    uri: str = "",
    *,
    internal_anchor: str = "",
) -> bool:
    """Wrap matching ``anchor`` text inside ``p_elem`` with external or internal ``w:hyperlink``."""
    if not anchor or (not uri and not internal_anchor):
        return False
    direct_runs = [ch for ch in p_elem if ch.tag == f"{W}r"]
    if not direct_runs:
        return False

    # Case A: Single run contains the exact anchor substring -> split run cleanly
    for r_el in direct_runs:
        t_nodes = r_el.findall(f"{W}t")
        if len(t_nodes) != 1 or len([c for c in r_el if c.tag != f"{W}rPr"]) != 1:
            continue
        txt = t_nodes[0].text or ""
        idx = txt.find(anchor)
        if idx < 0:
            continue

        before = txt[:idx]
        mid = txt[idx : idx + len(anchor)]
        after = txt[idx + len(anchor) :]

        base_rpr = r_el.find(f"{W}rPr")
        pos = list(p_elem).index(r_el)
        p_elem.remove(r_el)

        def _make_run(seg: str) -> etree._Element:
            nr = OxmlElement("w:r")
            if base_rpr is not None:
                nr.append(copy.deepcopy(base_rpr))
            nt = OxmlElement("w:t")
            nt.text = seg
            if seg and (seg[0].isspace() or seg[-1].isspace()):
                nt.set(XML_SPACE, "preserve")
            nr.append(nt)
            return nr

        cursor = pos
        if before:
            p_elem.insert(cursor, _make_run(before))
            cursor += 1

        hl = _build_hyperlink_elem(doc, uri=uri, internal_anchor=internal_anchor)
        mid_r = _make_run(mid)
        _style_hyperlink_run(mid_r)
        hl.append(mid_r)
        p_elem.insert(cursor, hl)
        cursor += 1

        if after:
            p_elem.insert(cursor, _make_run(after))
        return True

    # Case B: Anchor spans across consecutive direct runs
    norm_anchor = _normalize_match_text(anchor)
    run_texts = ["".join(t.text or "" for t in r.findall(f"{W}t")) for r in direct_runs]
    combined = "".join(run_texts)
    if norm_anchor and norm_anchor in _normalize_match_text(combined):
        best_span: tuple[int, int] | None = None
        for i in range(len(direct_runs)):
            acc = ""
            for j in range(i, len(direct_runs)):
                acc += _normalize_match_text(run_texts[j])
                if norm_anchor in acc:
                    if best_span is None or (j - i) < (best_span[1] - best_span[0]):
                        best_span = (i, j)
                    break
        if best_span is not None:
            i0, i1 = best_span
            target_runs = direct_runs[i0 : i1 + 1]
            parent_children = list(p_elem)
            first_pos = parent_children.index(target_runs[0])
            hl = _build_hyperlink_elem(doc, uri=uri, internal_anchor=internal_anchor)
            for tr in target_runs:
                p_elem.remove(tr)
                _style_hyperlink_run(tr)
                hl.append(tr)
            p_elem.insert(first_pos, hl)
            return True

    return False


def _existing_hyperlink_uris(doc: DocxDocument) -> set[str]:
    uris: set[str] = set()
    body = doc.element.body
    if body is None:
        return uris
    rels = doc.part.rels
    for hl in body.iter(f"{W}hyperlink"):
        rid = hl.get(f"{R}id")
        if rid and rid in rels:
            rel = rels[rid]
            if getattr(rel, "is_external", False) and getattr(rel, "target_ref", ""):
                uris.add(str(rel.target_ref))
    return uris


def _paragraphs_for_source_page(
    page_idx: int,
    page_paragraphs: dict[int, list[etree._Element]],
    all_paragraphs: list[etree._Element],
) -> list[etree._Element]:
    """Return non-fallback paragraphs prioritized on ``page_idx`` first, then remaining document."""
    roots_on_page = page_paragraphs.get(page_idx, [])
    prioritized: list[etree._Element] = []
    seen_ids: set[int] = set()
    for p_root in roots_on_page:
        for p_el in _iter_non_fallback_paragraphs(p_root):
            if id(p_el) not in seen_ids:
                seen_ids.add(id(p_el))
                prioritized.append(p_el)
    for p_el in all_paragraphs:
        if id(p_el) not in seen_ids:
            prioritized.append(p_el)
    return prioritized


def _inject_hyperlinks(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
    report: SanitizeReport,
    *,
    page_paragraphs: dict[int, list[etree._Element]] | None = None,
    active_bookmarks: set[str] | None = None,
) -> None:
    if not options.keep_hyperlinks or not meta.links:
        return
    body = doc.element.body
    if body is None:
        return

    page_map = page_paragraphs if page_paragraphs is not None else {}
    bookmarks = active_bookmarks if active_bookmarks is not None else set()
    existing_uris = _existing_hyperlink_uris(doc)
    all_paragraphs = _iter_non_fallback_paragraphs(body)
    unmatched_external: list[tuple[str, str]] = []
    seen_ext_targets: set[str] = set()
    seen_int_keys: set[tuple[int, str, str]] = set()

    for link in meta.links:
        ltype = str(
            getattr(link, "link_type", "uri") if not isinstance(link, dict) else link.get("link_type", "uri")
        ).strip().lower()
        uri = str(getattr(link, "uri", "") if not isinstance(link, dict) else link.get("uri", "")).strip()
        anchor = str(
            getattr(link, "anchor_text", "") if not isinstance(link, dict) else link.get("anchor_text", "")
        ).strip()
        src_page = int(
            getattr(link, "page_index", 0) if not isinstance(link, dict) else link.get("page_index", 0)
        )
        tgt_page = (
            getattr(link, "target_page", None) if not isinstance(link, dict) else link.get("target_page", None)
        )

        # ---- Branch 1: Internal bookmark jump (#_page_N) ----
        if ltype == "internal" or uri.startswith("#"):
            bm_target = ""
            if uri.startswith("#") and len(uri) > 1:
                bm_target, _ = strip_invalid_xml_chars(uri[1:].strip())
            elif tgt_page is not None:
                try:
                    t_idx = int(tgt_page)
                    if t_idx >= 0:
                        bm_target = f"_page_{t_idx + 1}"
                except (TypeError, ValueError):
                    bm_target = ""

            anchor_clean, _ = strip_invalid_xml_chars(anchor)
            if not bm_target or not anchor_clean:
                continue
            if bookmarks and bm_target not in bookmarks:
                continue

            int_key = (src_page, anchor_clean, bm_target)
            if int_key in seen_int_keys:
                continue

            search_ps = _paragraphs_for_source_page(src_page, page_map, all_paragraphs)
            injected_int = False
            for p_el in search_ps:
                if _wrap_anchor_in_paragraph_hyperlink(
                    doc, p_el, anchor_clean, internal_anchor=bm_target
                ):
                    injected_int = True
                    break

            if injected_int:
                seen_int_keys.add(int_key)
                report.hyperlinks_injected += 1
            elif src_page in page_map and page_map[src_page]:
                # Fallback when synthetic PreprocessMeta link anchor isn't yet in page text
                seen_int_keys.add(int_key)
                host_p = doc.add_paragraph()
                hl = _build_hyperlink_elem(doc, internal_anchor=bm_target)
                r_el = OxmlElement("w:r")
                _style_hyperlink_run(r_el)
                t_el = OxmlElement("w:t")
                t_el.text = anchor_clean
                if anchor_clean[0].isspace() or anchor_clean[-1].isspace():
                    t_el.set(XML_SPACE, "preserve")
                r_el.append(t_el)
                hl.append(r_el)
                host_p._p.append(hl)
                # Place right after the last element on src_page so it stays on its own page
                last_src_p = page_map[src_page][-1]
                parent = last_src_p.getparent()
                if parent is body:
                    body.remove(host_p._p)
                    body.insert(list(body).index(last_src_p) + 1, host_p._p)
                    page_map[src_page].append(host_p._p)
                report.hyperlinks_injected += 1
            continue

        # ---- Branch 2: External URI hyperlink ----
        if ltype != "uri" or not uri:
            continue
        if not uri.lower().startswith(_ALLOWED_URI_SCHEMES):
            continue
        if uri in existing_uris or uri in seen_ext_targets:
            continue

        uri_clean, _ = strip_invalid_xml_chars(uri)
        anchor_clean, _ = strip_invalid_xml_chars(anchor)
        candidates = [c for c in (anchor_clean, uri_clean) if c]
        search_ps = _paragraphs_for_source_page(src_page, page_map, all_paragraphs)

        injected = False
        for cand in candidates:
            for p_el in search_ps:
                if _wrap_anchor_in_paragraph_hyperlink(doc, p_el, cand, uri=uri_clean):
                    injected = True
                    break
            if injected:
                break

        if injected:
            seen_ext_targets.add(uri_clean)
            existing_uris.add(uri_clean)
            report.hyperlinks_injected += 1
        else:
            seen_ext_targets.add(uri_clean)
            unmatched_external.append((anchor_clean or uri_clean, uri_clean))

    if unmatched_external:
        hdr_p = doc.add_paragraph()
        hdr_r = hdr_p.add_run("参考超链接")
        hdr_r.bold = True
        hdr_r.font.size = Pt(10.5)
        for label, uri_clean in unmatched_external:
            p = doc.add_paragraph()
            hl = _build_hyperlink_elem(doc, uri=uri_clean)
            r_el = OxmlElement("w:r")
            _style_hyperlink_run(r_el)
            t_el = OxmlElement("w:t")
            t_el.text = label
            if label and (label[0].isspace() or label[-1].isspace()):
                t_el.set(XML_SPACE, "preserve")
            r_el.append(t_el)
            hl.append(r_el)
            p._p.append(hl)
            report.hyperlinks_injected += 1


def _select_proximal_run_for_annotation(
    doc: DocxDocument,
    page_idx: int,
    bbox: BBox,
    page_paragraphs: dict[int, list[etree._Element]],
    meta: PreprocessMeta,
    fallback_order_idx: int = 0,
) -> tuple[DocxRun, etree._Element]:
    """Select (or create) a ``DocxRun`` on the paragraph nearest to ``(page_idx, bbox)``."""
    cands = page_paragraphs.get(page_idx)
    if not cands:
        sorted_keys = sorted(page_paragraphs.keys())
        if sorted_keys:
            nearest_k = min(sorted_keys, key=lambda k: abs(k - page_idx))
            cands = page_paragraphs[nearest_k]
    if not cands:
        p_new = doc.paragraphs[0] if doc.paragraphs else doc.add_paragraph()
        cands = [p_new._p]
        page_paragraphs[0] = cands

    geoms = getattr(meta, "page_geometries", None) or []
    page_h = float(geoms[page_idx].height_pt) if 0 <= page_idx < len(geoms) and geoms[page_idx].height_pt > 0 else 842.0
    has_y = bool(bbox and len(bbox) == 4 and (float(bbox[1]) > 0.0 or float(bbox[3]) > 0.0))
    ay = (float(bbox[1]) + float(bbox[3])) * 0.5 if has_y else -1.0

    # Filter out empty pure-break paragraphs when real content paragraphs exist on the page
    non_empty_cands = [
        p_el
        for p_el in cands
        if p_el.find(f"{W}r") is not None and not _is_pure_page_break_paragraph(p_el)
    ]
    pool = non_empty_cands if non_empty_cands else cands

    if len(pool) > 1:
        if ay >= 0.0:
            rel = max(0.0, min(1.0, ay / max(1.0, page_h)))
            p_pos = int(round(rel * (len(pool) - 1)))
        else:
            p_pos = min(fallback_order_idx, len(pool) - 1)
        target_p_el = pool[p_pos]
    else:
        target_p_el = pool[0]

    # Pick closest direct <w:r> child (in Exact mode, <wp:positionV>/<wp:posOffset> gives exact Y!)
    direct_runs = [
        ch
        for ch in target_p_el
        if ch.tag == f"{W}r" and ch.find(f"{W}commentReference") is None
    ]
    chosen_r_el: etree._Element | None = None
    if direct_runs:
        if ay >= 0.0 and len(direct_runs) > 1:
            best_dist = float("inf")
            for r_el in direct_runs:
                pos_v_off = r_el.find(f".//{WP}positionV/{WP}posOffset")
                if pos_v_off is not None and pos_v_off.text:
                    try:
                        ry_pt = int(pos_v_off.text) / 12700.0
                        dist = abs(ry_pt - ay)
                        if dist < best_dist:
                            best_dist = dist
                            chosen_r_el = r_el
                    except ValueError:
                        pass
        if chosen_r_el is None:
            chosen_r_el = direct_runs[min(fallback_order_idx, len(direct_runs) - 1)]

    p_proxy = DocxParagraph(target_p_el, doc._body)
    if chosen_r_el is None:
        return p_proxy.add_run(""), target_p_el
    return DocxRun(chosen_r_el, p_proxy), target_p_el


def _append_missing_forms_and_annotations(
    doc: DocxDocument,
    meta: PreprocessMeta,
    options: ConvertOptions,
    report: SanitizeReport,
    *,
    page_paragraphs: dict[int, list[etree._Element]] | None = None,
) -> None:
    body = doc.element.body
    if body is None:
        return

    page_map = page_paragraphs if page_paragraphs is not None else _collect_paragraphs_by_page(doc)

    existing_parts = [
        _paragraph_own_text(p_el) for p_el in _iter_non_fallback_paragraphs(body)
    ]
    norm_existing = _normalize_match_text("\n".join(existing_parts))

    # 1. Missing AcroForm field values (skip redundant internal boolean checkbox flags)
    if options.keep_form_values and meta.form_fields:
        missing_forms: list[tuple[int, str, str]] = []
        seen_vals: set[str] = set()
        _bool_vals = {"yes", "no", "on", "off", "true", "false", "1", "0"}
        for ff in meta.form_fields:
            f_page = int(
                getattr(ff, "page_index", 0) if not isinstance(ff, dict) else ff.get("page_index", 0)
            )
            name = str(getattr(ff, "name", "") if not isinstance(ff, dict) else ff.get("name", "")).strip()
            val = str(getattr(ff, "value", "") if not isinstance(ff, dict) else ff.get("value", "")).strip()
            ftype = str(
                getattr(ff, "field_type", "text")
                if not isinstance(ff, dict)
                else ff.get("field_type", "text")
            ).strip().lower()
            val, _ = strip_invalid_xml_chars(val)
            name, _ = strip_invalid_xml_chars(name)
            if not val:
                continue
            if ftype == "checkbox" and val.lower() in _bool_vals:
                continue
            norm_val = _normalize_match_text(val)
            if not norm_val or norm_val in norm_existing or norm_val in seen_vals:
                continue
            seen_vals.add(norm_val)
            missing_forms.append((f_page, name, val))

        for f_page, fname, fval in missing_forms:
            p_item = doc.add_paragraph()
            line = f"{fname}：{fval}" if fname else fval
            r_item = p_item.add_run(line)
            r_item.font.size = Pt(10.0)
            # Keep form field on its corresponding page when possible
            if f_page in page_map and page_map[f_page]:
                last_p = page_map[f_page][-1]
                if last_p.getparent() is body and last_p is not p_item._p:
                    ppr_last = last_p.find(f"{W}pPr")
                    has_end_break = (
                        (ppr_last is not None and ppr_last.find(f"{W}sectPr") is not None)
                        or _has_explicit_page_break_run(last_p)
                    )
                    if not has_end_break:
                        body.remove(p_item._p)
                        body.insert(list(body).index(last_p) + 1, p_item._p)
                        page_map[f_page].append(p_item._p)
            report.forms_appended += 1
            norm_existing += _normalize_match_text(line)

    # 2. Missing PDF annotations / comments -> mount on corresponding page's proximal paragraph!
    if options.keep_annotations and meta.annotations:
        missing_annots: list[tuple[int, str, str, BBox]] = []
        seen_annots: set[str] = set()
        for ann in meta.annotations:
            page_i = int(getattr(ann, "page_index", 0) if not isinstance(ann, dict) else ann.get("page_index", 0))
            author = str(getattr(ann, "author", "") if not isinstance(ann, dict) else ann.get("author", "")).strip()
            content = str(getattr(ann, "content", "") if not isinstance(ann, dict) else ann.get("content", "")).strip()
            raw_bb = getattr(ann, "bbox", (0.0, 0.0, 0.0, 0.0)) if not isinstance(ann, dict) else ann.get("bbox", (0.0, 0.0, 0.0, 0.0))
            bb: BBox = (
                (float(raw_bb[0]), float(raw_bb[1]), float(raw_bb[2]), float(raw_bb[3]))
                if isinstance(raw_bb, (tuple, list)) and len(raw_bb) == 4
                else (0.0, 0.0, 0.0, 0.0)
            )
            author, _ = strip_invalid_xml_chars(author)
            content, _ = strip_invalid_xml_chars(content)
            if not content:
                continue
            norm_c = _normalize_match_text(content)
            if not norm_c or norm_c in norm_existing or norm_c in seen_annots:
                continue
            seen_annots.add(norm_c)
            missing_annots.append((page_i, author, content, bb))

        if missing_annots:
            can_native_comment = hasattr(doc, "add_comment")
            per_page_counter: dict[int, int] = {}

            for page_i, author, content, bb in missing_annots:
                local_idx = per_page_counter.get(page_i, 0)
                per_page_counter[page_i] = local_idx + 1

                if can_native_comment:
                    try:
                        target_run, _ = _select_proximal_run_for_annotation(
                            doc, page_i, bb, page_map, meta, fallback_order_idx=local_idx
                        )
                        doc.add_comment(
                            runs=[target_run],
                            text=content,
                            author=author or "PDF批注",
                        )
                        report.annotations_appended += 1
                        continue
                    except Exception as exc:
                        logger.debug("Native add_comment fallback to paragraph: %s", exc)

                p_item = doc.add_paragraph()
                prefix = f"[第 {page_i + 1} 页" + (f" · {author}] " if author else "] ")
                r_item = p_item.add_run(prefix + content)
                r_item.font.size = Pt(9.5)
                if page_i in page_map and page_map[page_i]:
                    last_p = page_map[page_i][-1]
                    if last_p.getparent() is body and last_p is not p_item._p:
                        body.remove(p_item._p)
                        body.insert(list(body).index(last_p) + 1, p_item._p)
                        page_map[page_i].append(p_item._p)
                report.annotations_appended += 1


def _preclean_doc_xml_text_nodes(doc: DocxDocument, report: SanitizeReport) -> None:
    """Strip illegal XML 1.0 chars from in-memory text nodes prior to ZIP serialization."""
    roots: list[etree._Element] = []
    if doc.element is not None:
        roots.append(doc.element)
    for sec in doc.sections:
        for attr in (
            "header",
            "footer",
            "first_page_header",
            "first_page_footer",
            "even_page_header",
            "even_page_footer",
        ):
            hf = getattr(sec, attr, None)
            if hf is not None and getattr(hf, "_element", None) is not None:
                roots.append(hf._element)

    for root in roots:
        for el in root.iter():
            if el.text:
                cleaned, cnt = strip_invalid_xml_chars(el.text)
                if cnt:
                    el.text = cleaned
                    report.invalid_xml_chars_stripped += cnt
            if el.tail:
                cleaned, cnt = strip_invalid_xml_chars(el.tail)
                if cnt:
                    el.tail = cleaned
                    report.invalid_xml_chars_stripped += cnt
