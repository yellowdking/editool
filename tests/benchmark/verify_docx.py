"""Automated Layer 1-4 DOCX quality verification and reporting for InkFlow PDF.

Enforces all non-negotiable acceptance gates without manual intervention:
- Layer 1 (100% zero-tolerance): ZIP/OPC integrity, strict lxml XML parse,
  zero illegal XML 1.0 control chars or lone UTF-16 surrogates, 144<=w:pgSz<=31680,
  no 0-row tables, logical cols <=63, every w:tc ends with w:p, unique positive
  integer wp:docPr/@id, zero dangling rId/relationships, all embedded images
  Pillow-decodable and non-CMYK, python-docx zero-exception load.
- Layer 2 (Text / Reading Order / CJK): STRICTLY SKIPS <mc:Fallback> to avoid
  double-counting Exact-mode VML fallbacks; exact Myers 1-CER similarity,
  reading-order LIS ratio, U+FFFD/PUA/cid rate, Ext-B rare char retention,
  explicit w:eastAsia coverage on CJK runs, consecutive CJK fake-space rate,
  negative trap & watermark zero-leakage checks.
- Layer 3 (Structure): Table count, anchor cell hit rate, gridSpan/vMerge,
  image count & aspect ratio error <=5% & non-black/non-inverted pixel sanity,
  section orientations, AcroForm values, annotations, hyperlinks, TOC headings.
- Layer 4 (Performance / Memory / Cancel / Isolation): Structured threshold
  evaluator and JSON + Markdown scorecard renderer.
"""

from __future__ import annotations

import argparse
import io
import json
import posixpath
import re
import unicodedata
import zipfile
from bisect import bisect_left
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator

import docx
from lxml import etree
from PIL import Image, ImageStat

# ---------------------------------------------------------------------------
# OOXML Namespaces & Constants
# ---------------------------------------------------------------------------

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
MC_NS = "http://schemas.openxmlformats.org/markup-compatibility/2006"
V_NS = "urn:schemas-microsoft-com:vml"

W = f"{{{W_NS}}}"
WP = f"{{{WP_NS}}}"
A = f"{{{A_NS}}}"
R = f"{{{R_NS}}}"
REL = f"{{{REL_NS}}}"
MC = f"{{{MC_NS}}}"
V = f"{{{V_NS}}}"

MC_FALLBACK_TAG = f"{MC}Fallback"

REQUIRED_OPC_ENTRIES = (
    "[Content_Types].xml",
    "_rels/.rels",
    "word/document.xml",
    "word/_rels/document.xml.rels",
)

WORD_MIN_TWIPS = 144
WORD_MAX_TWIPS = 31680
WORD_MAX_TABLE_COLS = 63

# Illegal XML 1.0 characters (excluding \t=0x09, \n=0x0A, \r=0x0D)
_RE_ILLEGAL_XML_CHAR = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_RE_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")
_RE_ILLEGAL_XML_ENTITY = re.compile(
    r"&#(?:0?[0-8]|1[12456789]|2[0-9]|3[01]|"
    r"x0*[0-8bBcCeEfF]|x0*1[0-9a-fA-F]|"
    r"x[dD][89a-fA-F][0-9a-fA-F]{2}|"
    r"x[fF]{3}[eEfF]);"
)
_RE_CID_TOKEN = re.compile(r"\(cid:\d+\)")
_RE_CJK_CHAR = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\U00020000-\U0002ebef]")
_RE_FAKE_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff]) (?=[\u4e00-\u9fff])")
_RE_CJK_ADJ_PAIR = re.compile(r"[\u4e00-\u9fff] ?(?=[\u4e00-\u9fff])")


# ---------------------------------------------------------------------------
# Report Data Structures
# ---------------------------------------------------------------------------


@dataclass
class Layer1Report:
    passed: bool = True
    zip_integrity_ok: bool = True
    required_entries_ok: bool = True
    xml_parse_ok: bool = True
    illegal_xml_chars_count: int = 0
    lone_surrogates_count: int = 0
    pgsz_violations: list[str] = field(default_factory=list)
    table_violations: list[str] = field(default_factory=list)
    docpr_violations: list[str] = field(default_factory=list)
    dangling_rids: list[str] = field(default_factory=list)
    media_violations: list[str] = field(default_factory=list)
    python_docx_load_ok: bool = True
    errors: list[str] = field(default_factory=list)


@dataclass
class Layer2Report:
    passed: bool = True
    extracted_char_count: int = 0
    cer_similarity: float | None = None
    min_cer_threshold: float | None = None
    p1_ocr_similarity: float | None = None
    reading_order_lis: float | None = None
    anchors_matched: int = 0
    anchors_total: int = 0
    garbled_ratio: float = 0.0
    max_garbled_threshold: float | None = None
    rare_chars_hit_rate: float | None = None
    rare_chars_missing: list[str] = field(default_factory=list)
    cjk_runs_total: int = 0
    cjk_runs_with_explicit_eastasia: int = 0
    eastasia_coverage: float | None = None
    effective_eastasia_coverage: float | None = None
    fake_space_count: int = 0
    cjk_pair_count: int = 0
    fake_space_rate: float = 0.0
    forbidden_token_hits: dict[str, int] = field(default_factory=dict)
    fallback_nodes_skipped: int = 0
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Layer3Report:
    passed: bool = True
    tables_found: int = 0
    table_shapes: list[tuple[int, int]] = field(default_factory=list)
    table_anchor_hit_rate: float | None = None
    table_anchors_missing: list[str] = field(default_factory=list)
    has_grid_span: bool = False
    has_v_merge: bool = False
    images_found: int = 0
    image_aspect_errors: list[float] = field(default_factory=list)
    image_sanity_failures: list[str] = field(default_factory=list)
    section_orientations: list[str] = field(default_factory=list)
    sections_matched: bool | None = None
    form_values_missing: list[str] = field(default_factory=list)
    annotations_missing: list[str] = field(default_factory=list)
    hyperlinks_found: list[str] = field(default_factory=list)
    hyperlinks_missing: list[str] = field(default_factory=list)
    headings_found: list[tuple[int, str]] = field(default_factory=list)
    toc_matched_count: int = 0
    failures: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Layer4Report:
    passed: bool = True
    native_median_sec_per_page: float | None = None
    t12_total_sec: float | None = None
    t12_peak_rss_mb: float | None = None
    t12_second_half_rss_delta_mb: float | None = None
    cancel_latency_sec: float | None = None
    leftover_tmp_files: int = 0
    zombie_pids: list[int] = field(default_factory=list)
    batch_good_success_rate: float | None = None
    batch_bad_structured_errors: int = 0
    batch_bad_total: int = 0
    failures: list[str] = field(default_factory=list)


@dataclass
class VerificationReport:
    case_id: str
    mode: str
    docx_path: str
    passed: bool
    layer1: Layer1Report
    layer2: Layer2Report | None = None
    layer3: Layer3Report | None = None
    failures: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Fast Exact Text Algorithms (Myers bit-parallel Levenshtein + LIS)
# ---------------------------------------------------------------------------


def _normalize_text(text: str, *, keep_spaces: bool = False) -> str:
    norm = unicodedata.normalize("NFKC", text or "")
    # Normalize common CJK punctuation variants slightly only for whitespace
    if keep_spaces:
        return re.sub(r"[ \t\r\n]+", " ", norm).strip()
    return re.sub(r"\s+", "", norm)


def levenshtein_distance(ref: str, hyp: str) -> int:
    """Exact Levenshtein edit distance via Myers bit-parallel algorithm (pure Python).

    Handles multi-thousand character documents in milliseconds using Python's
    arbitrary-precision integers.
    """
    if ref == hyp:
        return 0
    if not ref:
        return len(hyp)
    if not hyp:
        return len(ref)
    # Keep pattern shorter for tighter bitmask width if hugely asymmetric
    if len(ref) > len(hyp):
        ref, hyp = hyp, ref
    m = len(ref)
    peq: dict[str, int] = {}
    for idx, ch in enumerate(ref):
        peq[ch] = peq.get(ch, 0) | (1 << idx)

    mask = (1 << m) - 1
    high_bit = 1 << (m - 1)
    pv = mask
    mv = 0
    score = m

    for ch in hyp:
        eq = peq.get(ch, 0)
        xv = eq | mv
        xh = (((eq & pv) + pv) ^ pv) | eq
        ph = mv | (~(xh | pv) & mask)
        mh = pv & xh

        if ph & high_bit:
            score += 1
        elif mh & high_bit:
            score -= 1

        ph = ((ph << 1) | 1) & mask
        mh = (mh << 1) & mask
        pv = mh | (~(xv | ph) & mask)
        mv = ph & xv

    return score


def cer_similarity(expected: str, actual: str) -> float:
    """Return normalized ``max(0.0, 1.0 - CER)`` on NFKC whitespace-stripped strings."""
    ref = _normalize_text(expected, keep_spaces=False)
    hyp = _normalize_text(actual, keep_spaces=False)
    if not ref:
        return 1.0 if not hyp else 0.0
    if not hyp:
        return 0.0
    # Safety cap for extremely long stress documents (> 25k chars)
    if len(ref) > 25000 or len(hyp) > 25000:
        import difflib

        return round(difflib.SequenceMatcher(None, ref, hyp).ratio(), 5)
    dist = levenshtein_distance(ref, hyp)
    return round(max(0.0, 1.0 - dist / len(ref)), 5)


def compute_reading_order_lis(
    anchors: list[str],
    body_text: str,
) -> tuple[float, int]:
    """Return ``(lis_ratio, matched_count)`` for ordered anchor sentences in body_text."""
    if not anchors:
        return 1.0, 0
    norm_body = _normalize_text(body_text, keep_spaces=False)
    if not norm_body:
        return 0.0, 0

    positions: list[int] = []
    for anchor in anchors:
        na = _normalize_text(anchor, keep_spaces=False)
        if not na:
            continue
        pos = norm_body.find(na)
        if pos == -1 and len(na) >= 10:
            # Fallback: try leading 8 chars or middle 8 chars in case of minor punctuation variance
            for sub in (na[:8], na[-8:], na[len(na) // 4 : len(na) // 4 + 8]):
                if len(sub) >= 6:
                    p2 = norm_body.find(sub)
                    if p2 != -1:
                        pos = p2
                        break
        if pos != -1:
            positions.append(pos)

    if not positions:
        return 0.0, 0

    # Strict Longest Increasing Subsequence length (O(k log k))
    tails: list[int] = []
    for p in positions:
        i = bisect_left(tails, p)
        if i == len(tails):
            tails.append(p)
        else:
            tails[i] = p

    return round(len(tails) / len(anchors), 5), len(positions)


# ---------------------------------------------------------------------------
# XML Helpers (strictly skipping <mc:Fallback> for content extraction)
# ---------------------------------------------------------------------------


def _iter_skip_fallback(
    elem: etree._Element,
    counter: list[int] | None = None,
) -> Iterator[etree._Element]:
    """Pre-order traversal yielding all elements EXCEPT ``<mc:Fallback>`` subtrees."""
    if elem.tag == MC_FALLBACK_TAG:
        if counter is not None:
            counter[0] += 1
        return
    yield elem
    for child in elem:
        if isinstance(child.tag, str):
            yield from _iter_skip_fallback(child, counter)


def _extract_paragraph_text_no_fallback(p_elem: etree._Element) -> str:
    """Extract text inside a ``w:p`` element, strictly skipping ``<mc:Fallback>``."""
    parts: list[str] = []
    for node in _iter_skip_fallback(p_elem):
        tag = node.tag
        if tag == f"{W}t" and node.text:
            parts.append(node.text)
        elif tag == f"{W}tab":
            parts.append("\t")
        elif tag in (f"{W}br", f"{W}cr"):
            parts.append("\n")
    return "".join(parts)


def _extract_document_text_no_fallback(
    root: etree._Element,
) -> tuple[str, list[str], int]:
    """Extract full text & per-paragraph strings skipping ``<mc:Fallback>``."""
    skipped = [0]
    paragraphs: list[str] = []

    def _walk(elem: etree._Element) -> None:
        if elem.tag == MC_FALLBACK_TAG:
            skipped[0] += 1
            return
        if elem.tag == f"{W}p":
            # Extract direct run text (note: a w:p can also contain an mc:AlternateContent
            # wrapping a textbox with nested w:p elements! Walk carefully to avoid double-counting.)
            own_parts: list[str] = []
            nested_ps: list[etree._Element] = []

            def _collect_p(node: etree._Element) -> None:
                if node.tag == MC_FALLBACK_TAG:
                    skipped[0] += 1
                    return
                if node is not elem and node.tag == f"{W}p":
                    nested_ps.append(node)
                    return
                if node.tag == f"{W}t" and node.text:
                    own_parts.append(node.text)
                elif node.tag == f"{W}tab":
                    own_parts.append("\t")
                elif node.tag in (f"{W}br", f"{W}cr"):
                    own_parts.append("\n")
                for ch in node:
                    if isinstance(ch.tag, str):
                        _collect_p(ch)

            _collect_p(elem)
            own_str = "".join(own_parts)
            if own_str:
                paragraphs.append(own_str)
            for np in nested_ps:
                _walk(np)
            return

        for ch in elem:
            if isinstance(ch.tag, str):
                _walk(ch)

    _walk(root)
    return "\n".join(paragraphs), paragraphs, skipped[0]


def _resolve_rels_path(part_name: str) -> str:
    """Return the OPC ``.rels`` path for a given part path inside the ZIP."""
    if "/" not in part_name:
        return f"_rels/{part_name}.rels"
    directory, base = part_name.rsplit("/", 1)
    return f"{directory}/_rels/{base}.rels"


def _resolve_rel_target(rels_path: str, target: str) -> str:
    """Resolve an internal OPC Relationship Target relative to its owning part."""
    if target.startswith("/"):
        return target.lstrip("/")
    # rels_path is like "_rels/.rels" (owner dir "") or "word/_rels/document.xml.rels" (owner dir "word")
    if rels_path == "_rels/.rels":
        base_dir = ""
    else:
        rels_dir = posixpath.dirname(rels_path)  # e.g. "word/_rels"
        base_dir = posixpath.dirname(rels_dir)  # e.g. "word"
    joined = posixpath.join(base_dir, target) if base_dir else target
    return posixpath.normpath(joined).lstrip("/")


# ---------------------------------------------------------------------------
# Layer 1: Zero-Tolerance OPC & Word-Crash Linter
# ---------------------------------------------------------------------------


def check_layer1_opc(docx_path: str | Path) -> Layer1Report:
    """Execute 100% zero-tolerance Layer 1 OPC & Word-Crash Linter on a ``.docx``."""
    rep = Layer1Report()
    path = Path(docx_path)
    if not path.is_file() or path.stat().st_size == 0:
        rep.passed = False
        rep.zip_integrity_ok = False
        rep.errors.append(f"DOCX file missing or empty: {path}")
        return rep

    # 1. ZIP integrity & required OPC entries
    try:
        zf = zipfile.ZipFile(path, "r")
    except Exception as exc:
        rep.passed = False
        rep.zip_integrity_ok = False
        rep.errors.append(f"Invalid ZIP archive: {exc}")
        return rep

    with zf:
        bad_member = zf.testzip()
        if bad_member is not None:
            rep.zip_integrity_ok = False
            rep.errors.append(f"Corrupted ZIP CRC in member: {bad_member}")

        names = set(zf.namelist())
        missing_req = [req for req in REQUIRED_OPC_ENTRIES if req not in names]
        if missing_req:
            rep.required_entries_ok = False
            rep.errors.append(f"Missing required OPC entries: {missing_req}")

        # 2. Strict XML parse + zero illegal XML 1.0 chars & lone surrogates
        parsed_xml: dict[str, etree._Element] = {}
        strict_parser = etree.XMLParser(recover=False, huge_tree=True)

        for name in sorted(names):
            if not (name.endswith(".xml") or name.endswith(".rels")):
                continue
            raw_bytes = zf.read(name)
            try:
                text = raw_bytes.decode("utf-8", errors="strict")
            except UnicodeDecodeError as exc:
                rep.xml_parse_ok = False
                rep.errors.append(f"Invalid UTF-8 in {name}: {exc}")
                continue

            bad_ctrl = _RE_ILLEGAL_XML_CHAR.findall(text)
            bad_ent = _RE_ILLEGAL_XML_ENTITY.findall(text)
            bad_surr = _RE_LONE_SURROGATE.findall(text)
            if bad_ctrl or bad_ent:
                cnt = len(bad_ctrl) + len(bad_ent)
                rep.illegal_xml_chars_count += cnt
                rep.errors.append(
                    f"Illegal XML 1.0 control chars ({cnt}) in {name}: "
                    f"{[repr(c) for c in (bad_ctrl + bad_ent)[:5]]}"
                )
            if bad_surr:
                rep.lone_surrogates_count += len(bad_surr)
                rep.errors.append(f"Lone UTF-16 surrogates ({len(bad_surr)}) in {name}")

            try:
                parsed_xml[name] = etree.fromstring(raw_bytes, parser=strict_parser)
            except etree.XMLSyntaxError as exc:
                rep.xml_parse_ok = False
                rep.errors.append(f"XML syntax error in {name}: {exc}")

        # 3. Relationships integrity (all .rels internal targets exist in ZIP)
        rels_maps: dict[str, dict[str, tuple[str, str]]] = {}
        for name, root in parsed_xml.items():
            if not name.endswith(".rels"):
                continue
            rmap: dict[str, tuple[str, str]] = {}
            for rel_el in root.findall(f"{REL}Relationship"):
                rid = rel_el.get("Id", "")
                target = rel_el.get("Target", "")
                tmode = rel_el.get("TargetMode", "Internal")
                if not rid:
                    rep.dangling_rids.append(f"{name}: empty Relationship Id")
                    continue
                rmap[rid] = (target, tmode)
                if tmode != "External":
                    # Strip optional fragment like #anchor
                    target_clean = target.split("#", 1)[0]
                    if target_clean:
                        resolved = _resolve_rel_target(name, target_clean)
                        if resolved not in names:
                            rep.dangling_rids.append(
                                f"{name} ({rid}): missing target '{resolved}' (raw='{target}')"
                            )
            rels_maps[name] = rmap

        # 4. Inspect word/document.xml + headers/footers for Word-Crash rules
        global_docpr_ids: dict[int, list[str]] = {}
        content_parts = [
            n
            for n in sorted(parsed_xml)
            if n == "word/document.xml"
            or re.fullmatch(r"word/(header|footer)\d*\.xml", n)
        ]

        for part_name in content_parts:
            root = parsed_xml[part_name]
            part_rels = rels_maps.get(_resolve_rels_path(part_name), {})

            # 4a. Page size bounds: 144 <= w:pgSz/@w:w, @w:h <= 31680 twips
            if part_name == "word/document.xml":
                pgsz_elems = root.findall(f".//{W}pgSz")
                if not pgsz_elems:
                    rep.pgsz_violations.append("word/document.xml has no w:pgSz element")
                for idx, pgsz in enumerate(pgsz_elems):
                    for attr in (f"{W}w", f"{W}h"):
                        raw_val = pgsz.get(attr)
                        if raw_val is None:
                            rep.pgsz_violations.append(
                                f"pgSz[{idx}] missing {attr.split('}')[-1]}"
                            )
                            continue
                        try:
                            val = int(raw_val)
                        except ValueError:
                            rep.pgsz_violations.append(
                                f"pgSz[{idx}] non-integer {attr.split('}')[-1]}={raw_val!r}"
                            )
                            continue
                        if not (WORD_MIN_TWIPS <= val <= WORD_MAX_TWIPS):
                            rep.pgsz_violations.append(
                                f"pgSz[{idx}] out of bounds {attr.split('}')[-1]}={val} "
                                f"(must be in [{WORD_MIN_TWIPS}, {WORD_MAX_TWIPS}])"
                            )

            # 4b. Table hard limits: rows>=1, cols<=63, every w:tc ends with w:p
            for t_idx, tbl in enumerate(root.findall(f".//{W}tbl")):
                rows = tbl.findall(f"{W}tr")
                if not rows:
                    rep.table_violations.append(f"{part_name} tbl[{t_idx}] has 0 rows")
                tbl_grid = tbl.find(f"{W}tblGrid")
                if tbl_grid is not None:
                    grid_cols = tbl_grid.findall(f"{W}gridCol")
                    if len(grid_cols) > WORD_MAX_TABLE_COLS:
                        rep.table_violations.append(
                            f"{part_name} tbl[{t_idx}] tblGrid has {len(grid_cols)} cols (>63)"
                        )
                for r_idx, tr in enumerate(rows):
                    cells = tr.findall(f"{W}tc")
                    if not cells:
                        rep.table_violations.append(
                            f"{part_name} tbl[{t_idx}] tr[{r_idx}] has 0 cells"
                        )
                    logical_cols = 0
                    for c_idx, tc in enumerate(cells):
                        tc_pr = tc.find(f"{W}tcPr")
                        span = 1
                        if tc_pr is not None:
                            gs = tc_pr.find(f"{W}gridSpan")
                            if gs is not None:
                                try:
                                    span = max(1, int(gs.get(f"{W}val", "1")))
                                except ValueError:
                                    span = 1
                        logical_cols += span

                        # Every w:tc MUST end with a direct <w:p> child element!
                        elem_children = [ch for ch in tc if isinstance(ch.tag, str)]
                        if not elem_children or elem_children[-1].tag != f"{W}p":
                            last_tag = elem_children[-1].tag if elem_children else "<empty>"
                            rep.table_violations.append(
                                f"{part_name} tbl[{t_idx}] tr[{r_idx}] tc[{c_idx}] "
                                f"does not end with w:p (last={last_tag})"
                            )
                    if logical_cols > WORD_MAX_TABLE_COLS:
                        rep.table_violations.append(
                            f"{part_name} tbl[{t_idx}] tr[{r_idx}] has {logical_cols} logical cols (>63)"
                        )

            # 4c. Unique positive integer wp:docPr/@id
            for dp_idx, dp in enumerate(root.findall(f".//{WP}docPr")):
                raw_id = dp.get("id")
                if raw_id is None or not raw_id.strip():
                    rep.docpr_violations.append(f"{part_name} docPr[{dp_idx}] missing @id")
                    continue
                try:
                    val = int(raw_id)
                except ValueError:
                    rep.docpr_violations.append(
                        f"{part_name} docPr[{dp_idx}] non-integer id={raw_id!r}"
                    )
                    continue
                if val <= 0:
                    rep.docpr_violations.append(
                        f"{part_name} docPr[{dp_idx}] non-positive id={val}"
                    )
                    continue
                global_docpr_ids.setdefault(val, []).append(f"{part_name}[{dp_idx}]")

            # 4d. Check every r:embed / r:link / r:id reference resolves in part's .rels
            for el in root.iter():
                if not isinstance(el.tag, str):
                    continue
                for attr_name in (f"{R}embed", f"{R}link", f"{R}id"):
                    rid = el.get(attr_name)
                    if rid is not None and rid not in part_rels:
                        rep.dangling_rids.append(
                            f"{part_name} <{el.tag.split('}')[-1]} {attr_name.split('}')[-1]}={rid!r}> "
                            f"not found in {_resolve_rels_path(part_name)}"
                        )

        for docpr_id, locs in global_docpr_ids.items():
            if len(locs) > 1:
                rep.docpr_violations.append(
                    f"Duplicate wp:docPr/@id={docpr_id} at {locs}"
                )

        # 5. Embedded media decodable via Pillow & non-CMYK
        for name in sorted(names):
            if not name.startswith("word/media/") or name.endswith("/"):
                continue
            img_bytes = zf.read(name)
            try:
                with Image.open(io.BytesIO(img_bytes)) as img:
                    img.load()
                    w_px, h_px = img.size
                    mode_str = (img.mode or "").upper()
                    if w_px <= 0 or h_px <= 0:
                        rep.media_violations.append(f"{name}: invalid size {w_px}x{h_px}")
                    if "CMYK" in mode_str:
                        rep.media_violations.append(f"{name}: forbidden CMYK mode ({img.mode})")
            except Exception as exc:
                rep.media_violations.append(f"{name}: Pillow decode failed: {exc}")

    # 6. python-docx zero-exception load
    try:
        d = docx.Document(str(path))
        _ = len(d.paragraphs)
        _ = len(d.tables)
        _ = len(d.sections)
    except Exception as exc:
        rep.python_docx_load_ok = False
        rep.errors.append(f"python-docx load failed: {exc}")

    # Summarize pass/fail
    all_issues = (
        rep.errors
        + rep.pgsz_violations
        + rep.table_violations
        + rep.docpr_violations
        + rep.dangling_rids
        + rep.media_violations
    )
    rep.passed = (
        rep.zip_integrity_ok
        and rep.required_entries_ok
        and rep.xml_parse_ok
        and rep.illegal_xml_chars_count == 0
        and rep.lone_surrogates_count == 0
        and rep.python_docx_load_ok
        and not all_issues
    )
    return rep


# ---------------------------------------------------------------------------
# Layer 2: Text Fidelity, Reading Order & CJK Gate (Skipping <mc:Fallback>)
# ---------------------------------------------------------------------------


def _style_has_eastasia(styles_root: etree._Element | None) -> tuple[bool, set[str]]:
    """Inspect word/styles.xml for docDefaults / style-level w:eastAsia settings."""
    if styles_root is None:
        return False, set()
    default_ea = False
    rpr_def = styles_root.find(f".//{W}docDefaults/{W}rPrDefault/{W}rPr/{W}rFonts")
    if rpr_def is not None and (rpr_def.get(f"{W}eastAsia") or "").strip():
        default_ea = True
    styled_ids: set[str] = set()
    for st in styles_root.findall(f"{W}style"):
        sid = st.get(f"{W}styleId", "")
        rfonts = st.find(f"{W}rPr/{W}rFonts")
        if rfonts is not None and (rfonts.get(f"{W}eastAsia") or "").strip():
            styled_ids.add(sid)
    return default_ea, styled_ids


def _count_garbled_chars(text: str) -> tuple[int, int]:
    """Return ``(garbled_count, visible_count)`` for U+FFFD, PUA, and (cid:N)."""
    vis = re.sub(r"\s+", "", text)
    if not vis:
        return 0, 0
    cid_hits = len(_RE_CID_TOKEN.findall(vis))
    bad = cid_hits
    for ch in vis:
        cp = ord(ch)
        if (
            cp == 0xFFFD
            or (0xE000 <= cp <= 0xF8FF)
            or (0xF0000 <= cp <= 0xFFFFD)
            or (0x100000 <= cp <= 0x10FFFD)
            or (cp < 0x20 and cp not in (0x09, 0x0A, 0x0D))
        ):
            bad += 1
    return bad, len(vis)


def check_layer2_text(
    docx_path: str | Path,
    case_manifest: dict[str, Any],
    *,
    mode: str = "flowing",
) -> Layer2Report:
    """Evaluate Layer 2 text fidelity, reading order, CJK quality, and negative traps."""
    rep = Layer2Report()
    path = Path(docx_path)
    parser = etree.XMLParser(recover=False, huge_tree=True)

    with zipfile.ZipFile(path, "r") as zf:
        doc_root = etree.fromstring(zf.read("word/document.xml"), parser=parser)
        styles_root = (
            etree.fromstring(zf.read("word/styles.xml"), parser=parser)
            if "word/styles.xml" in zf.namelist()
            else None
        )
        hf_texts: list[str] = []
        for name in sorted(zf.namelist()):
            if re.fullmatch(r"word/(header|footer)\d*\.xml", name):
                hf_root = etree.fromstring(zf.read(name), parser=parser)
                hf_t, _, _ = _extract_document_text_no_fallback(hf_root)
                if hf_t:
                    hf_texts.append(hf_t)

    body_text, paragraphs, skipped_fb = _extract_document_text_no_fallback(doc_root)
    rep.fallback_nodes_skipped = skipped_fb
    norm_body = _normalize_text(body_text, keep_spaces=False)
    rep.extracted_char_count = len(norm_body)

    # 1. Overall 1-CER similarity
    expected_text = case_manifest.get("expected_text")
    min_cer = case_manifest.get("min_cer_similarity")
    if expected_text:
        rep.cer_similarity = cer_similarity(expected_text, body_text)
        rep.min_cer_threshold = min_cer
        if min_cer is not None and rep.cer_similarity < float(min_cer):
            rep.failures.append(
                f"1-CER similarity {rep.cer_similarity:.4f} < gate {float(min_cer):.4f}"
            )

    # 1b. Per-page OCR check for T07-P1 if specified
    min_p1_ocr = case_manifest.get("min_p1_ocr_similarity")
    page_texts = case_manifest.get("page_expected_texts")
    if min_p1_ocr is not None and isinstance(page_texts, list) and page_texts:
        p1_expected = page_texts[0]
        # Slice text before Page 2 anchor if present, otherwise evaluate full body window
        p2_anchors = case_manifest.get("anchor_sentences") or []
        p1_candidate = body_text
        if len(p2_anchors) >= 2:
            norm_p2_anchor = _normalize_text(p2_anchors[1], keep_spaces=False)
            idx_p2 = norm_body.find(norm_p2_anchor[:8])
            if idx_p2 > 0:
                p1_candidate = norm_body[:idx_p2]
        rep.p1_ocr_similarity = cer_similarity(p1_expected, p1_candidate)
        if rep.p1_ocr_similarity < float(min_p1_ocr):
            rep.failures.append(
                f"T07-P1 OCR 1-CER {rep.p1_ocr_similarity:.4f} < gate {float(min_p1_ocr):.4f}"
            )

    # 2. Reading Order LIS Ratio
    anchors = case_manifest.get("anchor_sentences") or []
    if anchors:
        lis, matched = compute_reading_order_lis(anchors, body_text)
        rep.reading_order_lis = lis
        rep.anchors_matched = matched
        rep.anchors_total = len(anchors)
        min_lis = case_manifest.get("min_reading_order_lis")
        if min_lis is not None and lis < float(min_lis):
            rep.failures.append(
                f"Reading order LIS {lis:.4f} ({matched}/{len(anchors)}) < gate {float(min_lis):.4f}"
            )

    # 3. Garbled / U+FFFD / PUA / cid rate
    bad_cnt, vis_cnt = _count_garbled_chars(body_text)
    rep.garbled_ratio = round(bad_cnt / vis_cnt, 6) if vis_cnt > 0 else 0.0
    max_garbled = case_manifest.get("max_garbled_ratio")
    if max_garbled is None:
        max_garbled = case_manifest.get("max_ocr_garbled_ratio")
    rep.max_garbled_threshold = max_garbled
    if max_garbled is not None and rep.garbled_ratio > float(max_garbled):
        rep.failures.append(
            f"Garbled U+FFFD/PUA/cid ratio {rep.garbled_ratio:.5f} > gate {float(max_garbled):.5f}"
        )

    # 4. Rare CJK Ext-B chars (𠮷, 𠀀) 100% retention
    rare_chars = case_manifest.get("rare_chars") or []
    if rare_chars:
        missing = [ch for ch in rare_chars if ch not in body_text]
        rep.rare_chars_missing = missing
        rep.rare_chars_hit_rate = round((len(rare_chars) - len(missing)) / len(rare_chars), 4)
        if missing:
            rep.failures.append(f"Missing rare CJK Ext-B characters: {missing}")

    # 5. CJK Run w:eastAsia coverage (strictly skipping <mc:Fallback>)
    default_ea, styled_ea = _style_has_eastasia(styles_root)
    cjk_runs = 0
    explicit_ea = 0
    effective_ea = 0
    for elem in _iter_skip_fallback(doc_root):
        if elem.tag != f"{W}r":
            continue
        run_txt = "".join(t.text or "" for t in elem.findall(f"{W}t"))
        if not run_txt or not _RE_CJK_CHAR.search(run_txt):
            continue
        cjk_runs += 1
        rfonts = elem.find(f"{W}rPr/{W}rFonts")
        has_explicit = bool(rfonts is not None and (rfonts.get(f"{W}eastAsia") or "").strip())
        if has_explicit:
            explicit_ea += 1
            effective_ea += 1
        else:
            # Check inherited paragraph style or docDefaults
            parent_p = elem.getparent()
            while parent_p is not None and parent_p.tag != f"{W}p":
                parent_p = parent_p.getparent()
            pstyle = None
            if parent_p is not None:
                ps_el = parent_p.find(f"{W}pPr/{W}pStyle")
                if ps_el is not None:
                    pstyle = ps_el.get(f"{W}val")
            if default_ea or (pstyle and pstyle in styled_ea) or "Normal" in styled_ea:
                effective_ea += 1

    rep.cjk_runs_total = cjk_runs
    rep.cjk_runs_with_explicit_eastasia = explicit_ea
    if cjk_runs > 0:
        rep.eastasia_coverage = round(explicit_ea / cjk_runs, 4)
        rep.effective_eastasia_coverage = round(effective_ea / cjk_runs, 4)
        min_ea = case_manifest.get("min_eastasia_coverage")
        if min_ea is not None and rep.eastasia_coverage < float(min_ea):
            rep.failures.append(
                f"CJK run explicit w:eastAsia coverage {rep.eastasia_coverage:.4f} "
                f"({explicit_ea}/{cjk_runs}) < gate {float(min_ea):.4f}"
            )

    # 6. Consecutive CJK fake space rate
    fake_spaces = 0
    cjk_pairs = 0
    for para in paragraphs:
        fake_spaces += len(_RE_FAKE_CJK_SPACE.findall(para))
        cjk_pairs += len(_RE_CJK_ADJ_PAIR.findall(para))
    rep.fake_space_count = fake_spaces
    rep.cjk_pair_count = cjk_pairs
    rep.fake_space_rate = round(fake_spaces / cjk_pairs, 5) if cjk_pairs > 0 else 0.0
    max_fake = case_manifest.get("max_fake_space_rate")
    if max_fake is not None and rep.fake_space_rate >= float(max_fake):
        rep.failures.append(
            f"Consecutive CJK fake space rate {rep.fake_space_rate:.5f} "
            f"({fake_spaces}/{cjk_pairs}) >= gate {float(max_fake):.5f}"
        )

    # 7. Forbidden / negative trap tokens (watermarks in T06, OUTSIDE_CROP_TRAP in T05)
    forbidden = case_manifest.get("forbidden_tokens") or []
    combined_all = body_text + "\n" + "\n".join(hf_texts)
    for tok in forbidden:
        # Check both raw and whitespace-stripped normalized text
        norm_tok = _normalize_text(tok, keep_spaces=False)
        hits = combined_all.count(tok)
        if hits == 0 and norm_tok:
            hits = _normalize_text(combined_all, keep_spaces=False).count(norm_tok)
        rep.forbidden_token_hits[tok] = hits
        if hits > 0:
            rep.failures.append(f"Forbidden token {tok!r} leaked {hits} time(s)")

    rep.passed = len(rep.failures) == 0
    return rep


# ---------------------------------------------------------------------------
# Layer 3: Structural Fidelity (Tables, Images, Sections, Forms, Annots, Links, TOC)
# ---------------------------------------------------------------------------


def _extract_tables_no_fallback(
    doc_root: etree._Element,
) -> tuple[list[dict[str, Any]], bool, bool]:
    """Extract all w:tbl metrics skipping ``<mc:Fallback>``."""
    tables: list[dict[str, Any]] = []
    any_grid_span = False
    any_v_merge = False

    for elem in _iter_skip_fallback(doc_root):
        if elem.tag != f"{W}tbl":
            continue
        rows = elem.findall(f"{W}tr")
        max_cols = 0
        cell_texts: list[str] = []
        for tr in rows:
            logical_c = 0
            for tc in tr.findall(f"{W}tc"):
                tc_pr = tc.find(f"{W}tcPr")
                span = 1
                if tc_pr is not None:
                    gs = tc_pr.find(f"{W}gridSpan")
                    if gs is not None:
                        try:
                            span = max(1, int(gs.get(f"{W}val", "1")))
                        except ValueError:
                            span = 1
                        if span > 1:
                            any_grid_span = True
                    vm = tc_pr.find(f"{W}vMerge")
                    if vm is not None:
                        any_v_merge = True
                logical_c += span
                # Extract cell text cleanly
                c_parts = [
                    _extract_paragraph_text_no_fallback(p)
                    for p in tc.findall(f"{W}p")
                ]
                cell_texts.append("".join(c_parts))
            max_cols = max(max_cols, logical_c)
        tables.append(
            {
                "rows": len(rows),
                "cols": max_cols,
                "cell_texts": cell_texts,
            }
        )
    return tables, any_grid_span, any_v_merge


def _extract_section_orientations(doc_root: etree._Element) -> tuple[list[str], list[str]]:
    """Return ``(orientations, errors)`` for all w:sectPr elements in document order."""
    body = doc_root.find(f"{W}body")
    if body is None:
        return [], ["Missing w:body"]
    sect_prs: list[etree._Element] = []
    for child in body:
        if child.tag == f"{W}p":
            sp = child.find(f"{W}pPr/{W}sectPr")
            if sp is not None:
                sect_prs.append(sp)
        elif child.tag == f"{W}sectPr":
            sect_prs.append(child)

    orientations: list[str] = []
    errors: list[str] = []
    for idx, sp in enumerate(sect_prs):
        pgsz = sp.find(f"{W}pgSz")
        if pgsz is None:
            errors.append(f"section[{idx}] missing w:pgSz")
            orientations.append("UNKNOWN")
            continue
        w_val = int(pgsz.get(f"{W}w", "0"))
        h_val = int(pgsz.get(f"{W}h", "0"))
        orient_attr = (pgsz.get(f"{W}orient") or "").lower()
        if w_val > h_val:
            orientations.append("LANDSCAPE")
            if orient_attr != "landscape":
                errors.append(
                    f"section[{idx}] has w({w_val})>h({h_val}) without w:orient='landscape'"
                )
        else:
            orientations.append("PORTRAIT")
    return orientations, errors


def check_layer3_structure(
    docx_path: str | Path,
    case_manifest: dict[str, Any],
    *,
    mode: str = "flowing",
) -> Layer3Report:
    """Evaluate Layer 3 structural fidelity: tables, images, sections, forms, links, TOC."""
    rep = Layer3Report()
    path = Path(docx_path)
    parser = etree.XMLParser(recover=False, huge_tree=True)

    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        doc_root = etree.fromstring(zf.read("word/document.xml"), parser=parser)
        doc_rels_root = (
            etree.fromstring(zf.read("word/_rels/document.xml.rels"), parser=parser)
            if "word/_rels/document.xml.rels" in names
            else None
        )
        comments_text = ""
        if "word/comments.xml" in names:
            c_root = etree.fromstring(zf.read("word/comments.xml"), parser=parser)
            comments_text, _, _ = _extract_document_text_no_fallback(c_root)

        rels_by_id: dict[str, tuple[str, str]] = {}
        if doc_rels_root is not None:
            for rel_el in doc_rels_root.findall(f"{REL}Relationship"):
                rid = rel_el.get("Id", "")
                if rid:
                    rels_by_id[rid] = (
                        rel_el.get("Target", ""),
                        rel_el.get("TargetMode", "Internal"),
                    )

        # ---- 1. Tables ----
        tables, has_gs, has_vm = _extract_tables_no_fallback(doc_root)
        rep.tables_found = len(tables)
        rep.table_shapes = [(t["rows"], t["cols"]) for t in tables]
        rep.has_grid_span = has_gs
        rep.has_v_merge = has_vm

        # In Exact mode, tables may be positioned via textboxes or native tables;
        # enforce table gates strictly in Flowing mode (and report in Exact mode).
        enforce_tables = mode == "flowing"
        accept_counts = case_manifest.get("accept_table_counts")
        exp_logical = case_manifest.get("expected_logical_tables")
        if accept_counts is not None or exp_logical is not None:
            valid_counts = set(accept_counts or [exp_logical])
            if rep.tables_found not in valid_counts:
                msg = f"Detected {rep.tables_found} tables, expected one of {sorted(valid_counts)}"
                if enforce_tables:
                    rep.failures.append(msg)
                else:
                    rep.notes.append(f"[{mode}] {msg}")

        if case_manifest.get("require_grid_span") and not has_gs:
            msg = "Missing w:gridSpan merged cells in table output"
            (rep.failures if enforce_tables else rep.notes).append(msg)
        if case_manifest.get("require_v_merge") and not has_vm:
            msg = "Missing w:vMerge merged cells in table output"
            (rep.failures if enforce_tables else rep.notes).append(msg)

        tables_spec = case_manifest.get("tables") or []
        if tables_spec:
            all_cell_blob = "\n".join(
                _normalize_text(ct, keep_spaces=False)
                for t in tables
                for ct in t["cell_texts"]
            )
            all_anchors: list[str] = []
            for tspec in tables_spec:
                all_anchors.extend(tspec.get("anchor_cells") or [])
            missing_anchors: list[str] = []
            for anc in all_anchors:
                n_anc = _normalize_text(anc, keep_spaces=False)
                if n_anc and n_anc not in all_cell_blob:
                    missing_anchors.append(anc)
            rep.table_anchors_missing = missing_anchors
            if all_anchors:
                hit_rate = round((len(all_anchors) - len(missing_anchors)) / len(all_anchors), 4)
                rep.table_anchor_hit_rate = hit_rate
                min_hit = float(case_manifest.get("min_table_anchor_hit_rate", 0.95))
                if hit_rate < min_hit:
                    msg = (
                        f"Table anchor cell hit rate {hit_rate:.4f} "
                        f"({len(all_anchors) - len(missing_anchors)}/{len(all_anchors)}) < gate {min_hit:.4f}"
                    )
                    (rep.failures if enforce_tables else rep.notes).append(msg)

        # ---- 2. Images (aspect ratio <= 5%, non-black / non-inverted pixel sanity) ----
        actual_images: list[dict[str, Any]] = []
        seen_media_refs: list[tuple[str, float | None]] = []
        for elem in _iter_skip_fallback(doc_root):
            if elem.tag != f"{W}drawing":
                continue
            ext_el = elem.find(f".//{WP}extent")
            disp_ar: float | None = None
            if ext_el is not None:
                try:
                    cx = int(ext_el.get("cx", "0"))
                    cy = int(ext_el.get("cy", "0"))
                    if cx > 0 and cy > 0:
                        disp_ar = cx / cy
                except ValueError:
                    pass
            for blip in elem.findall(f".//{A}blip"):
                rid = blip.get(f"{R}embed")
                if rid and rid in rels_by_id:
                    target, tmode = rels_by_id[rid]
                    if tmode != "External":
                        resolved = _resolve_rel_target("word/_rels/document.xml.rels", target)
                        if resolved in names:
                            seen_media_refs.append((resolved, disp_ar))

        for media_path, disp_ar in seen_media_refs:
            raw = zf.read(media_path)
            with Image.open(io.BytesIO(raw)) as img:
                img.load()
                w_px, h_px = img.size
                pix_ar = w_px / max(1, h_px)
                rgb = img.convert("RGB")
                stat = ImageStat.Stat(rgb)
                mean_lum = sum(stat.mean) / 3.0
                max_std = max(stat.stddev)
                # Inspect 4 corner pixels to catch black-background SMask failure
                corners = [
                    rgb.getpixel((0, 0)),
                    rgb.getpixel((w_px - 1, 0)),
                    rgb.getpixel((0, h_px - 1)),
                    rgb.getpixel((w_px - 1, h_px - 1)),
                ]
                has_alpha = img.mode in ("RGBA", "LA", "PA")
                corner_avg = sum(sum(c) / 3.0 for c in corners) / 4.0
                actual_images.append(
                    {
                        "media": media_path,
                        "pix_ar": pix_ar,
                        "disp_ar": disp_ar or pix_ar,
                        "mean_lum": mean_lum,
                        "max_std": max_std,
                        "has_alpha": has_alpha,
                        "corner_avg": corner_avg,
                    }
                )

        rep.images_found = len(actual_images)
        min_imgs = case_manifest.get("expected_min_images")
        if min_imgs is not None and rep.images_found < int(min_imgs):
            rep.failures.append(f"Found {rep.images_found} images, expected >= {int(min_imgs)}")

        exp_imgs = case_manifest.get("expected_images") or []
        for eimg in exp_imgs:
            target_ar = float(eimg["aspect_ratio"])
            if not actual_images:
                rep.image_sanity_failures.append(f"No embedded images for expected {eimg['name']}")
                continue
            # Best match by aspect ratio (either display extent or pixel ratio)
            best = min(
                actual_images,
                key=lambda a: min(
                    abs(a["disp_ar"] - target_ar) / target_ar,
                    abs(a["pix_ar"] - target_ar) / target_ar,
                ),
            )
            rel_err = min(
                abs(best["disp_ar"] - target_ar) / target_ar,
                abs(best["pix_ar"] - target_ar) / target_ar,
            )
            rep.image_aspect_errors.append(round(rel_err, 4))
            if rel_err > 0.05:
                rep.image_sanity_failures.append(
                    f"Image {eimg['name']} aspect ratio error {rel_err:.2%} > 5% "
                    f"(expected {target_ar:.2f}, got disp={best['disp_ar']:.2f}/pix={best['pix_ar']:.2f})"
                )
            if eimg.get("check_not_black") and (best["mean_lum"] < 5.0 or best["max_std"] < 4.0):
                rep.image_sanity_failures.append(
                    f"Image {eimg['name']} appears blank or solid black "
                    f"(mean={best['mean_lum']:.1f}, std={best['max_std']:.1f})"
                )
            if eimg.get("check_transparent_border"):
                # Transparent outer border must either retain alpha OR be composited onto light/white (not black!)
                if not best["has_alpha"] and best["corner_avg"] < 25.0:
                    rep.image_sanity_failures.append(
                        f"Transparent image {eimg['name']} rendered with black border "
                        f"(corner brightness={best['corner_avg']:.1f}, no alpha)"
                    )
        rep.failures.extend(rep.image_sanity_failures)

        # ---- 3. Sections & Page Orientations (T05) ----
        orientations, sec_errs = _extract_section_orientations(doc_root)
        rep.section_orientations = orientations
        rep.failures.extend(sec_errs)

        exp_orients = case_manifest.get("expected_section_orientations")
        if exp_orients:
            matched = orientations == exp_orients
            rep.sections_matched = matched
            if not matched:
                rep.failures.append(
                    f"Section orientations mismatch: got {orientations}, expected {exp_orients}"
                )

        # ---- 4. AcroForm values, Annotations, Hyperlinks & TOC (T09) ----
        body_text, _, _ = _extract_document_text_no_fallback(doc_root)
        norm_body = _normalize_text(body_text, keep_spaces=False)
        norm_body_and_comments = _normalize_text(body_text + "\n" + comments_text, keep_spaces=False)

        for fv in case_manifest.get("expected_form_values") or []:
            if _normalize_text(fv, keep_spaces=False) not in norm_body:
                rep.form_values_missing.append(fv)
        if rep.form_values_missing:
            rep.failures.append(f"Missing AcroForm field values: {rep.form_values_missing}")

        for ann in case_manifest.get("expected_annotations") or []:
            if _normalize_text(ann, keep_spaces=False) not in norm_body_and_comments:
                rep.annotations_missing.append(ann)
        if rep.annotations_missing:
            rep.failures.append(f"Missing PDF annotations: {rep.annotations_missing}")

        exp_links = case_manifest.get("expected_hyperlinks") or []
        if exp_links:
            found_uris: list[str] = []
            for el in _iter_skip_fallback(doc_root):
                if el.tag == f"{W}hyperlink":
                    rid = el.get(f"{R}id")
                    if rid and rid in rels_by_id:
                        target, tmode = rels_by_id[rid]
                        if tmode == "External" and target:
                            found_uris.append(target)
            # Also collect instrText HYPERLINK field URLs if used
            for el in _iter_skip_fallback(doc_root):
                if el.tag == f"{W}instrText" and el.text and "HYPERLINK" in el.text:
                    for m in re.findall(r'HYPERLINK\s+"([^"]+)"', el.text):
                        found_uris.append(m)
            rep.hyperlinks_found = sorted(set(found_uris))
            missing_links = [u for u in exp_links if u not in rep.hyperlinks_found]
            rep.hyperlinks_missing = missing_links
            if missing_links:
                rep.failures.append(f"Missing external hyperlinks: {missing_links}")

        exp_toc = case_manifest.get("expected_toc") or []
        if exp_toc:
            headings: list[tuple[int, str]] = []
            for el in _iter_skip_fallback(doc_root):
                if el.tag != f"{W}p":
                    continue
                lvl: int | None = None
                ppr = el.find(f"{W}pPr")
                if ppr is not None:
                    ps = ppr.find(f"{W}pStyle")
                    if ps is not None:
                        val = ps.get(f"{W}val", "")
                        m_h = re.fullmatch(r"(?:Heading|标题)\s*([1-6])", val, flags=re.IGNORECASE)
                        if m_h:
                            lvl = int(m_h.group(1))
                    if lvl is None:
                        ol = ppr.find(f"{W}outlineLvl")
                        if ol is not None:
                            try:
                                lvl = int(ol.get(f"{W}val", "9")) + 1
                            except ValueError:
                                pass
                if lvl is not None and 1 <= lvl <= 3:
                    htxt = _extract_paragraph_text_no_fallback(el).strip()
                    if htxt:
                        headings.append((lvl, htxt))
            rep.headings_found = headings
            norm_headings = [_normalize_text(t, keep_spaces=False) for _, t in headings]
            matched_toc = sum(
                1
                for item in exp_toc
                if any(
                    _normalize_text(item["title"], keep_spaces=False) in nh
                    for nh in norm_headings
                )
            )
            rep.toc_matched_count = matched_toc
            if enforce_tables and matched_toc == 0:
                rep.failures.append(
                    f"No TOC headings mapped to Heading 1-3 (expected {len(exp_toc)} TOC entries)"
                )

    rep.passed = len(rep.failures) == 0
    return rep


# ---------------------------------------------------------------------------
# Layer 4: Performance, Memory, Cancellation & Batch Isolation Gate
# ---------------------------------------------------------------------------


def evaluate_layer4_metrics(metrics: dict[str, Any]) -> Layer4Report:
    """Evaluate Layer 4 performance, memory, cancellation, and batch isolation thresholds."""
    rep = Layer4Report()
    rep.native_median_sec_per_page = metrics.get("native_median_sec_per_page")
    rep.t12_total_sec = metrics.get("t12_total_sec")
    rep.t12_peak_rss_mb = metrics.get("t12_peak_rss_mb")
    rep.t12_second_half_rss_delta_mb = metrics.get("t12_second_half_rss_delta_mb")
    rep.cancel_latency_sec = metrics.get("cancel_latency_sec")
    rep.leftover_tmp_files = int(metrics.get("leftover_tmp_files", 0))
    rep.zombie_pids = list(metrics.get("zombie_pids") or [])
    rep.batch_good_success_rate = metrics.get("batch_good_success_rate")
    rep.batch_bad_structured_errors = int(metrics.get("batch_bad_structured_errors", 0))
    rep.batch_bad_total = int(metrics.get("batch_bad_total", 0))

    if rep.native_median_sec_per_page is not None and rep.native_median_sec_per_page > 0.5:
        rep.failures.append(
            f"Native median time {rep.native_median_sec_per_page:.3f}s/page > 0.500s/page"
        )
    if rep.t12_total_sec is not None and rep.t12_total_sec > 60.0:
        rep.failures.append(f"T12 total elapsed {rep.t12_total_sec:.2f}s > 60.0s")
    if rep.t12_peak_rss_mb is not None and rep.t12_peak_rss_mb > 600.0:
        rep.failures.append(f"T12 peak RSS {rep.t12_peak_rss_mb:.1f}MB > 600.0MB")
    if (
        rep.t12_second_half_rss_delta_mb is not None
        and rep.t12_second_half_rss_delta_mb >= 100.0
    ):
        rep.failures.append(
            f"T12 second-60-page RSS delta {rep.t12_second_half_rss_delta_mb:.1f}MB >= 100.0MB"
        )
    if rep.cancel_latency_sec is not None and rep.cancel_latency_sec > 2.0:
        rep.failures.append(f"30% cancel latency {rep.cancel_latency_sec:.3f}s > 2.0s")
    if rep.leftover_tmp_files > 0:
        rep.failures.append(f"Leftover .tmp files after cancel: {rep.leftover_tmp_files}")
    if rep.zombie_pids:
        rep.failures.append(f"Zombie worker PIDs still alive: {rep.zombie_pids}")
    if rep.batch_good_success_rate is not None and rep.batch_good_success_rate < 1.0:
        rep.failures.append(
            f"Mixed batch good-file success rate {rep.batch_good_success_rate:.2%} < 100%"
        )
    if rep.batch_bad_total > 0 and rep.batch_bad_structured_errors < rep.batch_bad_total:
        rep.failures.append(
            f"Mixed batch bad-file structured errors {rep.batch_bad_structured_errors}/{rep.batch_bad_total}"
        )

    rep.passed = len(rep.failures) == 0
    return rep


# ---------------------------------------------------------------------------
# Unified Entry Point & Markdown/JSON Report Formatting
# ---------------------------------------------------------------------------


def verify_docx(
    docx_path: str | Path,
    case_manifest: dict[str, Any] | None = None,
    *,
    case_id: str = "",
    mode: str = "flowing",
) -> VerificationReport:
    """Run Layer 1 (+ Layer 2 & Layer 3 when manifest provided) verification on one ``.docx``."""
    cid = case_id or (case_manifest or {}).get("id", Path(docx_path).stem)
    l1 = check_layer1_opc(docx_path)
    failures: list[str] = []
    if not l1.passed:
        failures.extend(
            f"[L1] {e}"
            for e in (
                l1.errors
                + l1.pgsz_violations
                + l1.table_violations
                + l1.docpr_violations
                + l1.dangling_rids
                + l1.media_violations
            )
        )
        return VerificationReport(
            case_id=cid,
            mode=mode,
            docx_path=str(docx_path),
            passed=False,
            layer1=l1,
            failures=failures,
        )

    l2: Layer2Report | None = None
    l3: Layer3Report | None = None
    if case_manifest is not None:
        l2 = check_layer2_text(docx_path, case_manifest, mode=mode)
        failures.extend(f"[L2] {e}" for e in l2.failures)
        l3 = check_layer3_structure(docx_path, case_manifest, mode=mode)
        failures.extend(f"[L3] {e}" for e in l3.failures)

    passed = l1.passed and (l2 is None or l2.passed) and (l3 is None or l3.passed)
    return VerificationReport(
        case_id=cid,
        mode=mode,
        docx_path=str(docx_path),
        passed=passed,
        layer1=l1,
        layer2=l2,
        layer3=l3,
        failures=failures,
    )


def format_markdown_report(
    reports: list[VerificationReport],
    layer4: Layer4Report | None = None,
) -> str:
    """Render a concise GitHub-flavored Markdown acceptance scorecard."""
    lines = [
        "# InkFlow PDF Automated Benchmark Verification Report",
        "",
        f"- Total cases verified: **{len(reports)}**",
        f"- Passed: **{sum(1 for r in reports if r.passed)}** / **{len(reports)}**",
        "",
        "| Case | Mode | Result | L1 OPC | 1-CER | LIS | EastAsia | FakeSp | Tables | Images | Failures |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        status = "PASS" if r.passed else "FAIL"
        l1_s = "OK" if r.layer1.passed else "FAIL"
        cer_s = f"{r.layer2.cer_similarity:.3f}" if (r.layer2 and r.layer2.cer_similarity is not None) else "-"
        lis_s = f"{r.layer2.reading_order_lis:.3f}" if (r.layer2 and r.layer2.reading_order_lis is not None) else "-"
        ea_s = f"{r.layer2.eastasia_coverage:.2%}" if (r.layer2 and r.layer2.eastasia_coverage is not None) else "-"
        fs_s = f"{r.layer2.fake_space_rate:.2%}" if r.layer2 else "-"
        tb_s = str(r.layer3.tables_found) if r.layer3 else "-"
        im_s = str(r.layer3.images_found) if r.layer3 else "-"
        err_s = "; ".join(r.failures[:2]) if r.failures else "-"
        lines.append(
            f"| {r.case_id} | {r.mode} | **{status}** | {l1_s} | {cer_s} | {lis_s} | "
            f"{ea_s} | {fs_s} | {tb_s} | {im_s} | {err_s} |"
        )

    if layer4 is not None:
        lines.extend(
            [
                "",
                "## Layer 4: Performance, Memory, Cancellation & Isolation",
                "",
                f"- Overall: **{'PASS' if layer4.passed else 'FAIL'}**",
                f"- Native median sec/page: `{layer4.native_median_sec_per_page}` (gate <= 0.50s)",
                f"- T12 total sec: `{layer4.t12_total_sec}` (gate <= 60.0s)",
                f"- T12 peak RSS MB: `{layer4.t12_peak_rss_mb}` (gate <= 600.0 MB)",
                f"- T12 2nd-half RSS delta MB: `{layer4.t12_second_half_rss_delta_mb}` (gate < 100.0 MB)",
                f"- Cancel latency sec: `{layer4.cancel_latency_sec}` (gate <= 2.0s), leftover `.tmp`: `{layer4.leftover_tmp_files}`, zombie PIDs: `{layer4.zombie_pids}`",
                f"- Mixed batch good success rate: `{layer4.batch_good_success_rate}` (gate 100%), bad structured errors: `{layer4.batch_bad_structured_errors}/{layer4.batch_bad_total}`",
            ]
        )
        if layer4.failures:
            lines.append("- Layer 4 Failures:")
            for f in layer4.failures:
                lines.append(f"  - {f}")

    failed_reports = [r for r in reports if not r.passed]
    if failed_reports:
        lines.extend(["", "## Failure Details", ""])
        for r in failed_reports:
            lines.append(f"### {r.case_id} ({r.mode})")
            for f in r.failures:
                lines.append(f"- {f}")

    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify converted .docx file(s) against InkFlow PDF Layer 1-4 gates."
    )
    parser.add_argument("--docx", help="Single .docx file path to verify.")
    parser.add_argument("--dir", help="Directory containing converted .docx files to verify.")
    parser.add_argument("--manifest", help="Path to benchmark manifest.json.")
    parser.add_argument("--case", default="", help="Case ID in manifest.json (for --docx).")
    parser.add_argument("--mode", default="flowing", choices=["flowing", "exact"])
    parser.add_argument("--json-out", default="", help="Optional path to write JSON report.")
    parser.add_argument("--md-out", default="", help="Optional path to write Markdown report.")
    args = parser.parse_args(argv)

    manifest_cases: dict[str, Any] = {}
    if args.manifest:
        mdata = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        manifest_cases = mdata.get("cases", {})

    reports: list[VerificationReport] = []
    if args.docx:
        case_meta = manifest_cases.get(args.case) if args.case else None
        reports.append(
            verify_docx(args.docx, case_meta, case_id=args.case, mode=args.mode)
        )
    elif args.dir:
        out_dir = Path(args.dir)
        for cid, meta in manifest_cases.items():
            if not meta.get("expected_ok"):
                continue
            stem = Path(meta["filename"]).stem
            candidate = out_dir / f"{stem}.docx"
            if candidate.is_file():
                reports.append(verify_docx(candidate, meta, case_id=cid, mode=args.mode))
    else:
        parser.error("Must specify --docx or --dir")

    md = format_markdown_report(reports)
    print(md)
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps([r.to_dict() for r in reports], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    if args.md_out:
        Path(args.md_out).write_text(md, encoding="utf-8")

    return 0 if all(r.passed for r in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
