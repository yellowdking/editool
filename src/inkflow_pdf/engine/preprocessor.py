"""Non-destructive in-memory PDF preprocessor for InkFlow PDF.

Performs all normalization in memory (never mutates the source PDF) and outputs
a PreprocessedDoc(pdf_bytes, meta, page_analyses):
1. Subset page selection & responsive cooperative cancellation (cancel_event).
2. Sidecar extraction: TOC outline (levels 1-3), hyperlinks, AcroForm values,
   and review annotations.
3. Non-destructive 3-layer watermark removal (when options.remove_watermarks):
   - Layer 1: Delete /Subtype /Watermark annotations.
   - Layer 2: Empty pure watermark Form XObjects.
   - Layer 3: Lexical BT...ET text-showing operator stripping (Tj/TJ/'/") for
     15°-75° diagonal light/large/translucent text or repeating tiled light
     watermarks — never touches q/Q/cm stack and never uses blind body redaction.
4. Page geometry normalization:
   - Strictly purge content outside CropBox (eliminating OUTSIDE_CROP_TRAP for
     PyMuPDF, pdfplumber, and pdf2docx alike).
   - Bake rotated pages (rotation != 0) upright via show_pdf_page (never blind set_rotation(0)).
   - Proportionally downscale oversized pages (>1584pt / 22 in) to <=1500pt.
5. Header/footer detection & surgical stripping (when hf_mode in NATIVE/IGNORE).
6. Dense vector meltdown (>3000 drawings): rasterize dense graphic area at
   200 DPI PNG, store in meta.rasterized_regions, and replace vector paths safely.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
import logging
import math
from pathlib import Path
import re
import statistics
import threading
from typing import Any, Sequence

import numpy as np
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
from inkflow_pdf.engine.cjk_fonts import clean_cjk_fake_spaces

from .ir import (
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
from .preflight import (
    DENSE_VECTOR_THRESHOLD,
    FAST_TEXT_DICT_FLAGS,
    OVERSIZED_TARGET_PT,
    OVERSIZED_THRESHOLD_PT,
    _MUPDF_FATAL_KEYWORDS,
    analyze_page,
)

logger = logging.getLogger(__name__)

# Diagonal watermark angle bounds (15°-75° spec with small float tolerance)
_WM_ANGLE_MIN = 12.0
_WM_ANGLE_MAX = 78.0
_WM_LIGHT_LUM_DIAGONAL = 128.0
_WM_LIGHT_LUM_TILED = 140.0
_WM_ALPHA_THRESHOLD = 0.65

# Header/footer page-number normalization regexes
_DIGITS_RE = re.compile(r"\d+")
_STANDALONE_PAGE_NUM_RE = re.compile(
    r"^\s*(?:[-–—·•]\s*)?(?:第\s*)?\d+(?:\s*/\s*\d+|\s*页(?:\s*共\s*\d+\s*页)?)?(?:\s*[-–—·•])?\s*$"
    r"|^\s*(?:page|p\.?)\s*\d+(?:\s*(?:of|/)\s*\d+)?\s*$",
    re.IGNORECASE,
)


class ConversionCancelledError(InterruptedError):
    """Raised when cancel_event is triggered during preprocessing."""


def _check_cancel(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ConversionCancelledError("预处理已被用户取消")


# ---------------------------------------------------------------------------
# PDF Content-Stream Lexical Tokenizer & Non-Destructive Watermark Stripper
# ---------------------------------------------------------------------------

_WHITESPACE_BYTES = frozenset(b" \t\r\n\f\x00")
_DELIM_BYTES = frozenset(b"()<>[]{}/%")


def _tokenize_pdf_stream(data: bytes) -> list[tuple[str, bytes]]:
    """Tokenize a PDF content stream preserving exact raw bytes for lossless reconstruction.

    Token kinds:
      'ws', 'comment', 'str', 'hex', 'dict_open', 'dict_close',
      'arr_open', 'arr_close', 'name', 'word' (numbers / operators / keywords).
    """
    tokens: list[tuple[str, bytes]] = []
    n = len(data)
    i = 0

    while i < n:
        b = data[i]
        # Whitespace
        if b in _WHITESPACE_BYTES:
            j = i + 1
            while j < n and data[j] in _WHITESPACE_BYTES:
                j += 1
            tokens.append(("ws", data[i:j]))
            i = j
            continue

        # Comment % ... \n
        if b == 0x25:  # '%'
            j = i + 1
            while j < n and data[j] not in (0x0A, 0x0D):
                j += 1
            tokens.append(("comment", data[i:j]))
            i = j
            continue

        # Literal string (...) with balanced parens & escapes
        if b == 0x28:  # '('
            j = i + 1
            depth = 1
            while j < n and depth > 0:
                c = data[j]
                if c == 0x5C:  # backslash escape
                    j += 2
                    continue
                if c == 0x28:
                    depth += 1
                elif c == 0x29:
                    depth -= 1
                j += 1
            tokens.append(("str", data[i:j]))
            i = j
            continue

        # Dict '<<' / '>>' or hex string '<...>'
        if b == 0x3C:  # '<'
            if i + 1 < n and data[i + 1] == 0x3C:
                tokens.append(("dict_open", b"<<"))
                i += 2
            else:
                j = i + 1
                while j < n and data[j] != 0x3E:
                    j += 1
                if j < n:
                    j += 1
                tokens.append(("hex", data[i:j]))
                i = j
            continue

        if b == 0x3E:  # '>'
            if i + 1 < n and data[i + 1] == 0x3E:
                tokens.append(("dict_close", b">>"))
                i += 2
            else:
                tokens.append(("word", data[i : i + 1]))
                i += 1
            continue

        # Array brackets
        if b == 0x5B:  # '['
            tokens.append(("arr_open", b"["))
            i += 1
            continue
        if b == 0x5D:  # ']'
            tokens.append(("arr_close", b"]"))
            i += 1
            continue

        # Name /...
        if b == 0x2F:  # '/'
            j = i + 1
            while j < n and data[j] not in _WHITESPACE_BYTES and data[j] not in _DELIM_BYTES:
                j += 1
            tokens.append(("name", data[i:j]))
            i = j
            continue

        # Regular word (number, boolean, null, operator)
        j = i + 1
        while j < n and data[j] not in _WHITESPACE_BYTES and data[j] not in _DELIM_BYTES:
            j += 1
        word_bytes = data[i:j]

        # Handle inline image BI ... ID <binary> EI safely so binary payload isn't mangled
        if word_bytes == b"ID" and tokens:
            # Find 'EI' preceded by whitespace
            k = j + 1
            found_ei = -1
            while k + 2 <= n:
                idx = data.find(b"EI", k)
                if idx < 0:
                    break
                before_ok = idx > j and data[idx - 1] in _WHITESPACE_BYTES
                after_ok = idx + 2 == n or data[idx + 2] in _WHITESPACE_BYTES or data[idx + 2] in _DELIM_BYTES
                if before_ok and after_ok:
                    found_ei = idx + 2
                    break
                k = idx + 2
            if found_ei > 0:
                tokens.append(("raw", data[i:found_ei]))
                i = found_ei
                continue

        tokens.append(("word", word_bytes))
        i = j

    return tokens


def _mat_mul(
    m1: tuple[float, float, float, float, float, float],
    m2: tuple[float, float, float, float, float, float],
) -> tuple[float, float, float, float, float, float]:
    """Multiply 2D PDF affine matrices (row-vector convention: p' = p * m1 * m2)."""
    a1, b1, c1, d1, e1, f1 = m1
    a2, b2, c2, d2, e2, f2 = m2
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        e1 * a2 + f1 * c2 + e2,
        e1 * b2 + f1 * d2 + f2,
    )


def _matrix_angle_deg(m: tuple[float, float, float, float, float, float]) -> float:
    """Return text baseline angle in [0, 180) degrees from affine matrix."""
    angle = abs(math.degrees(math.atan2(m[1], m[0]))) % 180.0
    return angle


def _is_diagonal_angle(angle_deg: float) -> bool:
    return (_WM_ANGLE_MIN <= angle_deg <= _WM_ANGLE_MAX) or (
        (180.0 - _WM_ANGLE_MAX) <= angle_deg <= (180.0 - _WM_ANGLE_MIN)
    )


def _to_float(raw: bytes) -> float | None:
    try:
        return float(raw)
    except ValueError:
        return None


def _color_rgb_int_to_lum(color_int: int) -> float:
    r = (color_int >> 16) & 0xFF
    g = (color_int >> 8) & 0xFF
    b = color_int & 0xFF
    return 0.299 * r + 0.587 * g + 0.114 * b


def _parse_extgstate_alphas(doc: pymupdf.Document, page_or_xobj_xref: int) -> dict[bytes, float]:
    """Extract ExtGState /ca (non-stroking fill alpha) map {b'/GS1': 0.25} from Resources."""
    alphas: dict[bytes, float] = {}
    try:
        res_type, res_val = doc.xref_get_key(page_or_xobj_xref, "Resources/ExtGState")
        if res_type == "null":
            return alphas
        obj_str = ""
        if res_type == "dict":
            obj_str = res_val
        elif res_type == "xref":
            ref_num = int(res_val.split()[0])
            obj_str = doc.xref_object(ref_num, compressed=False)
        if not obj_str:
            return alphas

        for m in re.finditer(r"/([^\s/<>\[\]]+)\s+(\d+)\s+0\s+R", obj_str):
            gs_name = ("/" + m.group(1)).encode("latin-1", errors="ignore")
            gs_xref = int(m.group(2))
            ca_type, ca_val = doc.xref_get_key(gs_xref, "ca")
            if ca_type in ("float", "int"):
                try:
                    alphas[gs_name] = float(ca_val)
                except ValueError:
                    pass
    except Exception:
        pass
    return alphas


def _decode_pdf_literal_ascii(raw: bytes) -> str:
    """Best-effort ASCII/UTF-8 decode of a PDF literal string token '(...)'."""
    if len(raw) >= 2 and raw[0] == 0x28 and raw[-1] == 0x29:
        inner = raw[1:-1]
        inner = re.sub(rb"\\([\\()])", rb"\1", inner)
        return inner.decode("utf-8", errors="ignore")
    return ""


def _collect_watermark_candidates(
    doc: pymupdf.Document,
) -> tuple[dict[int, list[BBox]], dict[int, set[str]], set[str]]:
    """Pre-scan all pages with PyMuPDF to identify diagonal & tiled light watermark spans.

    Returns:
      - wm_bboxes_by_page: page_idx -> list of watermark span bboxes (visual coords)
      - wm_texts_by_page: page_idx -> set of watermark strings on that page
      - global_wm_texts: set of all detected watermark strings across document
    """
    wm_bboxes_by_page: dict[int, list[BBox]] = defaultdict(list)
    wm_texts_by_page: dict[int, set[str]] = defaultdict(set)
    global_wm_texts: set[str] = set()

    # Track light-colored spans across pages to detect horizontal/angled tiled watermarks
    # key = normalized text -> list of (page_idx, bbox, lum, size, is_diag)
    light_text_occurrences: dict[str, list[tuple[int, BBox, float, float, bool]]] = defaultdict(list)

    for pno in range(len(doc)):
        page = doc.load_page(pno)
        try:
            tdict = page.get_text("dict", flags=FAST_TEXT_DICT_FLAGS)
        except Exception:
            continue

        # Also inspect texttrace for opacity (alpha < 0.65)
        low_alpha_bboxes: list[BBox] = []
        try:
            for tr in page.get_texttrace():
                op = tr.get("opacity", 1.0)
                if op is not None and float(op) <= _WM_ALPHA_THRESHOLD:
                    tb = tr.get("bbox")
                    if tb and len(tb) == 4:
                        low_alpha_bboxes.append((float(tb[0]), float(tb[1]), float(tb[2]), float(tb[3])))
        except Exception:
            pass

        for block in tdict.get("blocks") or []:
            if block.get("type") != 0:
                continue
            for line in block.get("lines") or []:
                dx, dy = line.get("dir", (1.0, 0.0))
                angle = abs(math.degrees(math.atan2(float(dy), float(dx)))) % 180.0
                is_diag = _is_diagonal_angle(angle)

                for span in line.get("spans") or []:
                    txt = str(span.get("text") or "").strip()
                    if not txt:
                        continue
                    bbox_raw = span.get("bbox")
                    if not bbox_raw or len(bbox_raw) != 4:
                        continue
                    bbox: BBox = (
                        float(bbox_raw[0]),
                        float(bbox_raw[1]),
                        float(bbox_raw[2]),
                        float(bbox_raw[3]),
                    )
                    lum = _color_rgb_int_to_lum(int(span.get("color", 0)))
                    size = float(span.get("size", 10.0))

                    # Check if this span overlaps a translucent texttrace span
                    is_translucent = False
                    if low_alpha_bboxes:
                        r_s = pymupdf.Rect(bbox)
                        for ab in low_alpha_bboxes:
                            if not (r_s & pymupdf.Rect(ab)).is_empty:
                                is_translucent = True
                                break

                    # Rule 1: Diagonal 15°-75° light / large / translucent text is a watermark
                    if is_diag and (lum >= _WM_LIGHT_LUM_DIAGONAL or size >= 20.0 or is_translucent):
                        wm_bboxes_by_page[pno].append(bbox)
                        wm_texts_by_page[pno].add(txt)
                        global_wm_texts.add(txt)
                        continue

                    # Collect light or translucent short text for tiled/repeating watermark check
                    if (lum >= _WM_LIGHT_LUM_TILED or is_translucent) and 2 <= len(txt) <= 80:
                        light_text_occurrences[txt].append((pno, bbox, lum, size, is_diag))

    # Rule 2: Tiled repeating light text (>=3 times on one page at distinct coords,
    # OR repeating >=2 times per page across >=2 pages, OR >=2 diagonal repeats)
    for txt, occs in light_text_occurrences.items():
        by_page: dict[int, list[BBox]] = defaultdict(list)
        for pno, bbox, lum, size, is_diag in occs:
            by_page[pno].append(bbox)

        is_tiled_wm = False
        for pno, bboxes in by_page.items():
            if len(bboxes) >= 3:
                # Verify spatially spread (tiled) rather than adjacent table cells in one row
                ys = [b[1] for b in bboxes]
                if (max(ys) - min(ys)) > 80.0:
                    is_tiled_wm = True
                    break
        if not is_tiled_wm and len(by_page) >= 2:
            # Appears in interior (not just top/bottom 10% header/footer) across multiple pages
            # with light color & multiple positions or large size
            interior_pages = 0
            multi_occ_pages = 0
            large_light = False
            for pno, bboxes in by_page.items():
                ph = max(float(doc.load_page(pno).rect.height), 1.0)
                interior = [b for b in bboxes if 0.12 * ph <= b[1] <= 0.88 * ph]
                if interior:
                    interior_pages += 1
                if len(interior) >= 2:
                    multi_occ_pages += 1
            for _, _, lum, size, _ in occs:
                if size >= 22.0 and lum >= _WM_LIGHT_LUM_TILED:
                    large_light = True
            if multi_occ_pages >= 1 or (interior_pages >= 2 and large_light):
                is_tiled_wm = True

        if is_tiled_wm:
            global_wm_texts.add(txt)
            for pno, bbox, _, _, _ in occs:
                wm_bboxes_by_page[pno].append(bbox)
                wm_texts_by_page[pno].add(txt)

    return wm_bboxes_by_page, wm_texts_by_page, global_wm_texts


def _strip_watermark_ops_from_stream(
    stream_bytes: bytes,
    extgstate_alphas: dict[bytes, float],
    page_transform: pymupdf.Matrix,
    wm_bboxes: list[BBox],
    wm_texts: set[str],
    initial_ctm: tuple[float, float, float, float, float, float] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0),
) -> tuple[bytes, int]:
    """Lexically remove ONLY watermark text-showing operators inside BT...ET blocks.

    Guarantees:
    - Never removes q, Q, cm, gs, BT, ET, Tf, Tm, Td, TD, or color operators.
    - Preserves graphics state stack 100% intact.
    - Works for both ASCII literal strings and CID hex-encoded Chinese fonts.
    """
    if not stream_bytes or b"BT" not in stream_bytes:
        return stream_bytes, 0

    tokens = _tokenize_pdf_stream(stream_bytes)
    n = len(tokens)
    out_chunks: list[bytes] = []
    removed_count = 0

    # Graphics state stack: each entry is dict(ctm, fill_lum, ca, font_size)
    gstack: list[dict[str, Any]] = [
        {
            "ctm": initial_ctm,
            "fill_lum": 0.0,  # PDF default fill color is black (0)
            "ca": 1.0,
            "font_size": 12.0,
        }
    ]
    in_text = False
    tm: tuple[float, float, float, float, float, float] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    tlm: tuple[float, float, float, float, float, float] = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    # Operand stack for the current PDF operator: list of (start_tok_idx, end_tok_idx, kind, raw_bytes)
    # Note: we emit everything up to the start of the current statement unless the operator is stripped.
    stmt_start = 0
    operands: list[tuple[int, int, str, bytes]] = []
    arr_depth = 0
    arr_start_tok = -1
    dict_depth = 0

    # Pre-expand watermark bboxes slightly for origin/baseline hit testing
    wm_rects = [
        pymupdf.Rect(b[0] - 10.0, b[1] - 10.0, b[2] + 10.0, b[3] + 10.0)
        for b in wm_bboxes
    ]

    def _emit_range(start_idx: int, end_idx: int) -> None:
        for k in range(start_idx, end_idx):
            out_chunks.append(tokens[k][1])

    def _matches_wm_position(combined: tuple[float, float, float, float, float, float]) -> bool:
        if not wm_rects:
            return False
        pt_pdf = pymupdf.Point(combined[4], combined[5])
        pt_vis = pt_pdf * page_transform
        for r in wm_rects:
            if r.contains(pt_vis):
                return True
        return False

    def _matches_wm_literal(op_slice_start: int, op_slice_end: int) -> bool:
        if not wm_texts:
            return False
        buf: list[str] = []
        for k in range(op_slice_start, op_slice_end):
            if tokens[k][0] == "str":
                buf.append(_decode_pdf_literal_ascii(tokens[k][1]))
        joined = "".join(buf).strip()
        if not joined:
            return False
        for wt in wm_texts:
            if wt and (wt in joined or joined in wt):
                return True
        return False

    i = 0
    while i < n:
        kind, raw = tokens[i]

        if kind in ("ws", "comment"):
            i += 1
            continue

        if kind == "raw":
            _emit_range(stmt_start, i + 1)
            stmt_start = i + 1
            operands.clear()
            i += 1
            continue

        if kind == "dict_open":
            dict_depth += 1
            i += 1
            continue
        if kind == "dict_close":
            dict_depth = max(0, dict_depth - 1)
            i += 1
            continue
        if dict_depth > 0:
            i += 1
            continue

        if kind == "arr_open":
            if arr_depth == 0:
                arr_start_tok = i
            arr_depth += 1
            i += 1
            continue
        if kind == "arr_close":
            arr_depth = max(0, arr_depth - 1)
            if arr_depth == 0 and arr_start_tok >= 0:
                operands.append((arr_start_tok, i + 1, "array", b""))
                arr_start_tok = -1
            i += 1
            continue
        if arr_depth > 0:
            i += 1
            continue

        # Simple operand tokens
        if kind in ("str", "hex", "name"):
            operands.append((i, i + 1, kind, raw))
            i += 1
            continue

        # Number vs Operator
        if kind == "word":
            num = _to_float(raw)
            if num is not None or raw in (b"true", b"false", b"null"):
                operands.append((i, i + 1, "num", raw))
                i += 1
                continue

            # It is a PDF operator!
            op = raw
            st = gstack[-1]
            strip_this_op = False
            replace_with_tstar = False

            if op == b"q":
                gstack.append(dict(st))
            elif op == b"Q":
                if len(gstack) > 1:
                    gstack.pop()
            elif op == b"cm" and len(operands) >= 6:
                vals = [_to_float(operands[k][3]) for k in range(-6, 0)]
                if all(v is not None for v in vals):
                    m_new = (vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])  # type: ignore[index]
                    st["ctm"] = _mat_mul(m_new, st["ctm"])
            elif op == b"gs" and len(operands) >= 1:
                gs_name = operands[-1][3]
                if gs_name in extgstate_alphas:
                    st["ca"] = extgstate_alphas[gs_name]
            elif op == b"g" and len(operands) >= 1:
                gv = _to_float(operands[-1][3])
                if gv is not None:
                    st["fill_lum"] = max(0.0, min(255.0, gv * 255.0))
            elif op == b"rg" and len(operands) >= 3:
                rv = _to_float(operands[-3][3])
                gv = _to_float(operands[-2][3])
                bv = _to_float(operands[-1][3])
                if rv is not None and gv is not None and bv is not None:
                    st["fill_lum"] = max(0.0, min(255.0, (0.299 * rv + 0.587 * gv + 0.114 * bv) * 255.0))
            elif op == b"k" and len(operands) >= 4:
                cv = _to_float(operands[-4][3])
                mv = _to_float(operands[-3][3])
                yv = _to_float(operands[-2][3])
                kv = _to_float(operands[-1][3])
                if cv is not None and mv is not None and yv is not None and kv is not None:
                    r = (1.0 - cv) * (1.0 - kv)
                    g = (1.0 - mv) * (1.0 - kv)
                    b = (1.0 - yv) * (1.0 - kv)
                    st["fill_lum"] = max(0.0, min(255.0, (0.299 * r + 0.587 * g + 0.114 * b) * 255.0))
            elif op in (b"sc", b"scn"):
                nums = [_to_float(o[3]) for o in operands if o[2] == "num"]
                nums_f = [v for v in nums if v is not None]
                if len(nums_f) == 1:
                    st["fill_lum"] = max(0.0, min(255.0, nums_f[0] * 255.0))
                elif len(nums_f) == 3:
                    st["fill_lum"] = max(
                        0.0, min(255.0, (0.299 * nums_f[0] + 0.587 * nums_f[1] + 0.114 * nums_f[2]) * 255.0)
                    )
            elif op == b"BT":
                in_text = True
                tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
                tlm = tm
            elif op == b"ET":
                in_text = False
            elif op == b"Tf" and len(operands) >= 2:
                fs = _to_float(operands[-1][3])
                if fs is not None:
                    st["font_size"] = abs(fs)
            elif op == b"Tm" and len(operands) >= 6:
                vals = [_to_float(operands[k][3]) for k in range(-6, 0)]
                if all(v is not None for v in vals):
                    tm = (vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])  # type: ignore[index]
                    tlm = tm
            elif op in (b"Td", b"TD") and len(operands) >= 2:
                tx = _to_float(operands[-2][3])
                ty = _to_float(operands[-1][3])
                if tx is not None and ty is not None:
                    tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, tx, ty), tlm)
                    tm = tlm
            elif in_text and op in (b"Tj", b"TJ", b"'", b'"'):
                combined = _mat_mul(tm, st["ctm"])
                angle = _matrix_angle_deg(combined)
                is_diag = _is_diagonal_angle(angle)
                scale_mag = math.hypot(combined[0], combined[1])
                eff_size = st["font_size"] * scale_mag
                fill_lum = st["fill_lum"]
                gs_ca = st["ca"]

                # Condition 1: Diagonal 15°-75° light / translucent / large watermark text
                cond_diag = is_diag and (
                    fill_lum >= _WM_LIGHT_LUM_DIAGONAL
                    or gs_ca <= _WM_ALPHA_THRESHOLD
                    or eff_size >= 22.0
                    or _matches_wm_position(combined)
                )
                # Condition 2: Tiled / repeating light or translucent watermark matched by PyMuPDF scan
                cond_tiled = (fill_lum >= _WM_LIGHT_LUM_TILED or gs_ca <= _WM_ALPHA_THRESHOLD) and (
                    _matches_wm_position(combined) or _matches_wm_literal(stmt_start, i)
                )

                if cond_diag or cond_tiled:
                    strip_this_op = True
                    replace_with_tstar = op in (b"'", b'"')

            if strip_this_op:
                # Preserve leading whitespace/comments before operands, skip operand(s) + text operator
                first_op_idx = operands[0][0] if operands else i
                _emit_range(stmt_start, first_op_idx)
                if replace_with_tstar:
                    out_chunks.append(b" T* ")
                removed_count += 1
            else:
                _emit_range(stmt_start, i + 1)

            stmt_start = i + 1
            operands.clear()
            i += 1
            continue

        i += 1

    if stmt_start < n:
        _emit_range(stmt_start, n)

    if removed_count == 0:
        return stream_bytes, 0
    return b"".join(out_chunks), removed_count


def _is_pure_watermark_xobject(
    doc: pymupdf.Document,
    xref: int,
    xobj_name: str,
    xobj_counts: Counter[int],
    total_pages: int,
) -> bool:
    """Check Layer 2 criteria: is this Form XObject exclusively a watermark?"""
    try:
        obj_str = doc.xref_object(xref, compressed=False)
    except Exception:
        return False

    # Must be a Form XObject
    if "/Subtype /Form" not in obj_str and "/Subtype/Form" not in obj_str:
        return False

    # Explicit PDF watermark markers (Acrobat / WPS / Word watermark Form XObjects)
    low_obj = obj_str.lower()
    if any(
        marker in low_obj
        for marker in ("/watermark", "adbe_compoundtype /watermark", "/subtype /watermark")
    ) or "watermark" in xobj_name.lower():
        return True

    stream = doc.xref_stream(xref) or b""
    if not stream or b"BT" not in stream:
        return False

    # Never clear an XObject that contains embedded images (could be page graphics)
    if b" Do" in stream:
        return False

    # Inspect every text-showing op inside the XObject: ONLY clear if 100% of text ops are diagonal/light
    ext_alphas = _parse_extgstate_alphas(doc, xref)
    # Extract XObject /Matrix if present
    init_ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    m_mat = re.search(
        r"/Matrix\s*\[\s*([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s+([-\d.]+)\s*\]",
        obj_str,
    )
    if m_mat:
        try:
            init_ctm = tuple(float(m_mat.group(k)) for k in range(1, 7))  # type: ignore[assignment]
        except ValueError:
            pass

    tokens = _tokenize_pdf_stream(stream)
    gstack: list[dict[str, Any]] = [{"ctm": init_ctm, "fill_lum": 0.0, "ca": 1.0, "font_size": 12.0}]
    in_text = False
    tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    tlm = tm
    ops_total = 0
    ops_wm = 0
    operands: list[tuple[str, bytes]] = []
    arr_depth = 0
    dict_depth = 0

    for kind, raw in tokens:
        if kind in ("ws", "comment", "raw"):
            continue
        if kind == "dict_open":
            dict_depth += 1
            continue
        if kind == "dict_close":
            dict_depth = max(0, dict_depth - 1)
            continue
        if dict_depth > 0:
            continue
        if kind == "arr_open":
            arr_depth += 1
            continue
        if kind == "arr_close":
            arr_depth = max(0, arr_depth - 1)
            if arr_depth == 0:
                operands.append(("array", b""))
            continue
        if arr_depth > 0:
            continue
        if kind in ("str", "hex", "name"):
            operands.append((kind, raw))
            continue
        if kind == "word":
            num = _to_float(raw)
            if num is not None or raw in (b"true", b"false", b"null"):
                operands.append(("num", raw))
                continue
            op = raw
            st = gstack[-1]
            if op == b"q":
                gstack.append(dict(st))
            elif op == b"Q" and len(gstack) > 1:
                gstack.pop()
            elif op == b"cm" and len(operands) >= 6:
                vals = [_to_float(operands[k][1]) for k in range(-6, 0)]
                if all(v is not None for v in vals):
                    st["ctm"] = _mat_mul(
                        (vals[0], vals[1], vals[2], vals[3], vals[4], vals[5]), st["ctm"]  # type: ignore[index]
                    )
            elif op == b"gs" and operands:
                if operands[-1][1] in ext_alphas:
                    st["ca"] = ext_alphas[operands[-1][1]]
            elif op == b"g" and operands:
                gv = _to_float(operands[-1][1])
                if gv is not None:
                    st["fill_lum"] = gv * 255.0
            elif op == b"rg" and len(operands) >= 3:
                rv, gv, bv = (_to_float(operands[k][1]) for k in (-3, -2, -1))
                if rv is not None and gv is not None and bv is not None:
                    st["fill_lum"] = (0.299 * rv + 0.587 * gv + 0.114 * bv) * 255.0
            elif op == b"BT":
                in_text = True
                tm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
                tlm = tm
            elif op == b"ET":
                in_text = False
            elif op == b"Tf" and len(operands) >= 2:
                fs = _to_float(operands[-1][1])
                if fs is not None:
                    st["font_size"] = abs(fs)
            elif op == b"Tm" and len(operands) >= 6:
                vals = [_to_float(operands[k][1]) for k in range(-6, 0)]
                if all(v is not None for v in vals):
                    tm = (vals[0], vals[1], vals[2], vals[3], vals[4], vals[5])  # type: ignore[index]
                    tlm = tm
            elif op in (b"Td", b"TD") and len(operands) >= 2:
                tx, ty = _to_float(operands[-2][1]), _to_float(operands[-1][1])
                if tx is not None and ty is not None:
                    tlm = _mat_mul((1.0, 0.0, 0.0, 1.0, tx, ty), tlm)
                    tm = tlm
            elif in_text and op in (b"Tj", b"TJ", b"'", b'"'):
                ops_total += 1
                combined = _mat_mul(tm, st["ctm"])
                angle = _matrix_angle_deg(combined)
                eff_size = st["font_size"] * math.hypot(combined[0], combined[1])
                is_diag = _is_diagonal_angle(angle)
                is_light = st["fill_lum"] >= _WM_LIGHT_LUM_DIAGONAL or st["ca"] <= _WM_ALPHA_THRESHOLD
                if (is_diag and (is_light or eff_size >= 20.0)) or (
                    xobj_counts[xref] >= 2 and total_pages >= 2 and is_light and is_diag
                ):
                    ops_wm += 1
            operands.clear()

    return ops_total > 0 and ops_wm == ops_total


def _remove_watermarks_three_layer(
    doc: pymupdf.Document,
    meta: PreprocessMeta,
    cancel_event: threading.Event | None,
) -> None:
    """Apply non-destructive 3-layer watermark removal directly onto in-memory doc."""
    wm_bboxes_by_page, wm_texts_by_page, global_wm_texts = _collect_watermark_candidates(doc)
    if global_wm_texts:
        meta.removed_watermark_texts.extend(sorted(global_wm_texts))

    # Count XObject reuse across pages for Layer 2
    xobj_counts: Counter[int] = Counter()
    for pno in range(len(doc)):
        try:
            for xo in doc.load_page(pno).get_xobjects():
                xobj_counts[int(xo[0])] += 1
        except Exception:
            pass

    cleared_xobjs: set[int] = set()
    stripped_xobjs: set[int] = set()
    total_removed = 0

    for pno in range(len(doc)):
        _check_cancel(cancel_event)
        page = doc.load_page(pno)

        # ---- Layer 1: Delete /Subtype /Watermark annotations ----
        try:
            annots_to_delete: list[pymupdf.Annot] = []
            for annot in page.annots() or ():
                subtype = annot.type[1] if annot.type and len(annot.type) > 1 else ""
                is_wm_annot = subtype == "Watermark"
                if not is_wm_annot and annot.xref > 0:
                    try:
                        aobj = doc.xref_object(annot.xref, compressed=False).lower()
                        if "/subtype /watermark" in aobj or "/subtype/watermark" in aobj:
                            is_wm_annot = True
                    except Exception:
                        pass
                if is_wm_annot:
                    annots_to_delete.append(annot)
            for annot in annots_to_delete:
                page.delete_annot(annot)
                total_removed += 1
        except Exception as exc:
            logger.debug("Layer 1 watermark annot cleanup warning on p%d: %s", pno, exc)

        # ---- Layer 2: Empty pure watermark Form XObjects ----
        page_xobjs: list[tuple[int, str]] = []
        try:
            for xo in page.get_xobjects():
                page_xobjs.append((int(xo[0]), str(xo[1] or "")))
        except Exception:
            pass

        for xref, xname in page_xobjs:
            if xref <= 0 or xref in cleared_xobjs:
                continue
            if _is_pure_watermark_xobject(doc, xref, xname, xobj_counts, len(doc)):
                try:
                    doc.update_stream(xref, b"")
                    cleared_xobjs.add(xref)
                    total_removed += 1
                except Exception as exc:
                    logger.debug("Layer 2 XObject %d clear failed: %s", xref, exc)

        # ---- Layer 3: Lexical BT...ET watermark text-operator stripping ----
        page_wm_bboxes = wm_bboxes_by_page.get(pno, [])
        page_wm_texts = wm_texts_by_page.get(pno, set()) | global_wm_texts
        ext_alphas = _parse_extgstate_alphas(doc, page.xref)
        page_transform = page.transformation_matrix

        # Process each content stream of the page individually (safe, preserves /Resources)
        try:
            content_xrefs = page.get_contents() or []
            for cxref in content_xrefs:
                raw_stream = doc.xref_stream(cxref) or b""
                new_stream, cnt = _strip_watermark_ops_from_stream(
                    raw_stream,
                    ext_alphas,
                    page_transform,
                    page_wm_bboxes,
                    page_wm_texts,
                )
                if cnt > 0:
                    doc.update_stream(cxref, new_stream)
                    total_removed += cnt
        except Exception as exc:
            logger.debug("Layer 3 stream strip warning on p%d: %s", pno, exc)

        # Also lexically strip non-pure Form XObjects that might contain mixed body + watermark
        for xref, _ in page_xobjs:
            if xref <= 0 or xref in cleared_xobjs or xref in stripped_xobjs:
                continue
            try:
                xobj_str = doc.xref_object(xref, compressed=False)
                if "/Subtype /Form" not in xobj_str and "/Subtype/Form" not in xobj_str:
                    continue
                xstream = doc.xref_stream(xref) or b""
                if b"BT" not in xstream:
                    continue
                x_alphas = _parse_extgstate_alphas(doc, xref) or ext_alphas
                new_xstream, cnt = _strip_watermark_ops_from_stream(
                    xstream,
                    x_alphas,
                    page_transform,
                    page_wm_bboxes,
                    page_wm_texts,
                )
                if cnt > 0:
                    doc.update_stream(xref, new_xstream)
                    stripped_xobjs.add(xref)
                    total_removed += cnt
            except Exception:
                pass

    meta.watermark_removed_count = total_removed
    if total_removed > 0:
        # Deduplicate recorded watermark texts preserving order
        seen: set[str] = set()
        deduped: list[str] = []
        for t in meta.removed_watermark_texts:
            if t not in seen:
                seen.add(t)
                deduped.append(t)
        meta.removed_watermark_texts = deduped


# ---------------------------------------------------------------------------
# Page Geometry Normalization (CropBox purge + Rotation baking + Oversized scale)
# ---------------------------------------------------------------------------


def _purge_outside_cropbox(single_doc: pymupdf.Document) -> None:
    """Physically delete text/images strictly outside CropBox before show_pdf_page baking.

    This ensures pdfplumber / pdf2docx never leak OUTSIDE_CROP_TRAP text hidden
    outside the visible CropBox clipping rectangle.
    """
    page = single_doc.load_page(0)
    mb = pymupdf.Rect(page.mediabox)
    cb = pymupdf.Rect(page.cropbox)
    orig_rot = int(page.rotation) % 360

    # Temporarily unrotate and expand CropBox to full MediaBox so outer strips are redactable
    page.set_rotation(0)
    page.set_cropbox(mb)

    # Convert unrotated PDF bottom-left rects? Wait: PyMuPDF mediabox/cropbox are ALREADY
    # in PyMuPDF top-left coordinates when rotation == 0!
    full_r = page.rect  # matches MediaBox in top-left coords
    # Compute CropBox in top-left page.rect coords:
    # PyMuPDF page.cropbox is in top-left unrotated coordinates matching page.mediabox!
    cb_rect = pymupdf.Rect(cb) & full_r
    if cb_rect.is_empty:
        page.set_cropbox(cb)
        page.set_rotation(orig_rot)
        return

    eps = 0.5
    strips = [
        # Top outer strip
        pymupdf.Rect(full_r.x0, full_r.y0, full_r.x1, cb_rect.y0 - eps),
        # Bottom outer strip
        pymupdf.Rect(full_r.x0, cb_rect.y1 + eps, full_r.x1, full_r.y1),
        # Left outer strip
        pymupdf.Rect(full_r.x0, full_r.y0, cb_rect.x0 - eps, full_r.y1),
        # Right outer strip
        pymupdf.Rect(cb_rect.x1 + eps, full_r.y0, full_r.x1, full_r.y1),
    ]
    added = False
    for strip in strips:
        if strip.width > 1.0 and strip.height > 1.0:
            page.add_redact_annot(strip, fill=None)
            added = True
    if added:
        page.apply_redactions(
            images=pymupdf.PDF_REDACT_IMAGE_REMOVE,
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
            text=pymupdf.PDF_REDACT_TEXT_REMOVE,
        )

    # Restore exact CropBox and rotation before show_pdf_page baking
    page.set_cropbox(cb)
    page.set_rotation(orig_rot)


def _normalize_geometries(
    subset_doc: pymupdf.Document,
    sel_pages: list[int],
    meta: PreprocessMeta,
    cancel_event: threading.Event | None,
) -> pymupdf.Document:
    """Normalize rotation, CropBox clipping, and oversized dimensions into a clean document.

    Fast-paths unchanged documents (zero page copies, preserving shared font/image xrefs)
    and batches contiguous unchanged page runs into single insert_pdf() calls to prevent
    shared font/image stream duplication on large PDFs.
    """
    num_pages = len(subset_doc)
    geometries: list[PageGeometry] = []
    needs_baking: list[bool] = []

    for out_idx in range(num_pages):
        _check_cancel(cancel_event)
        src_page = subset_doc.load_page(out_idx)
        source_page_idx = sel_pages[out_idx] if out_idx < len(sel_pages) else out_idx

        orig_rot = int(src_page.rotation) % 360
        mb = src_page.mediabox
        cb = src_page.cropbox
        vis_rect = src_page.rect

        was_cropped = (
            abs(float(cb.x0) - float(mb.x0)) > 1.0
            or abs(float(cb.y0) - float(mb.y0)) > 1.0
            or abs(float(cb.x1) - float(mb.x1)) > 1.0
            or abs(float(cb.y1) - float(mb.y1)) > 1.0
        )
        was_rotated = orig_rot != 0
        vw = max(1.0, float(vis_rect.width))
        vh = max(1.0, float(vis_rect.height))

        scale_factor = 1.0
        if vw > OVERSIZED_THRESHOLD_PT or vh > OVERSIZED_THRESHOLD_PT:
            scale_factor = min(OVERSIZED_TARGET_PT / vw, OVERSIZED_TARGET_PT / vh)
            meta.oversized_pages.append(out_idx)
            meta.warnings.append(
                f"第 {out_idx + 1} 页尺寸超限 ({vw:.0f}×{vh:.0f}pt)，"
                f"已按比例 {scale_factor:.3f} 等比缩放至 ≤1500pt。"
            )

        out_w = round(vw * scale_factor, 2)
        out_h = round(vh * scale_factor, 2)

        geometries.append(
            PageGeometry(
                page_index=out_idx,
                source_page_index=source_page_idx,
                width_pt=out_w,
                height_pt=out_h,
                orig_width_pt=round(vw, 2),
                orig_height_pt=round(vh, 2),
                orig_rotation=orig_rot,
                cropbox=(float(cb.x0), float(cb.y0), float(cb.x1), float(cb.y1)),
                mediabox=(float(mb.x0), float(mb.y0), float(mb.x1), float(mb.y1)),
                was_cropped=was_cropped,
                was_rotated=was_rotated,
                scale_factor=round(scale_factor, 4),
            )
        )
        needs_baking.append(was_cropped or was_rotated or scale_factor < 1.0)

    meta.page_geometries = geometries

    # Zero-copy fast path: if no page needs geometry baking, reuse subset_doc directly
    # so all shared font/image/CMap xrefs remain deduplicated.
    if not any(needs_baking):
        return subset_doc

    norm_doc = pymupdf.open()
    idx = 0
    while idx < num_pages:
        _check_cancel(cancel_event)
        if not needs_baking[idx]:
            run_start = idx
            while idx + 1 < num_pages and not needs_baking[idx + 1]:
                idx += 1
            norm_doc.insert_pdf(
                subset_doc,
                from_page=run_start,
                to_page=idx,
                links=True,
                annots=True,
            )
            idx += 1
            continue

        geom = geometries[idx]
        scratch = pymupdf.open()
        try:
            scratch.insert_pdf(subset_doc, from_page=idx, to_page=idx)
            if geom.was_cropped:
                _purge_outside_cropbox(scratch)
            new_page = norm_doc.new_page(width=geom.width_pt, height=geom.height_pt)
            # show_pdf_page honors source page's visual rotation and cropbox,
            # baking it cleanly into upright (rotation=0) coordinates of size (out_w, out_h).
            new_page.show_pdf_page(
                pymupdf.Rect(0.0, 0.0, geom.width_pt, geom.height_pt),
                scratch,
                0,
                rotate=0,
            )
        finally:
            scratch.close()
        idx += 1

    return norm_doc


# ---------------------------------------------------------------------------
# Header & Footer Detection and Surgical Stripping
# ---------------------------------------------------------------------------


def _normalize_hf_pattern(text: str) -> str:
    """Normalize digits to {N} to group repeating headers/footers and incrementing page numbers."""
    collapsed = re.sub(r"\s+", " ", text.strip())
    return _DIGITS_RE.sub("{N}", collapsed)


def _extract_first_int(text: str) -> int | None:
    m = _DIGITS_RE.search(text)
    return int(m.group(0)) if m else None


def _alignment_from_bbox(bbox: BBox, page_w: float) -> str:
    cx = (bbox[0] + bbox[2]) * 0.5
    if abs(cx - page_w * 0.5) <= page_w * 0.12:
        return "center"
    if cx < page_w * 0.4:
        return "left"
    return "right"


def _detect_and_strip_headers_footers(
    doc: pymupdf.Document,
    meta: PreprocessMeta,
    hf_mode: HeaderFooterMode,
    cancel_event: threading.Event | None,
) -> None:
    """Detect repeating/incrementing header & footer lines across >=2 pages and strip safely."""
    num_pages = len(doc)
    if hf_mode == HeaderFooterMode.KEEP_BODY or num_pages < 2:
        return

    # Collect candidate top-10% and bottom-10% lines per page
    # entry: (page_idx, text, norm_pattern, bbox, page_w, page_h)
    top_candidates: list[tuple[int, str, str, BBox, float, float]] = []
    bot_candidates: list[tuple[int, str, str, BBox, float, float]] = []
    page_all_lines: dict[int, list[BBox]] = {}

    for pno in range(num_pages):
        _check_cancel(cancel_event)
        page = doc.load_page(pno)
        pw = max(float(page.rect.width), 1.0)
        ph = max(float(page.rect.height), 1.0)
        all_line_bboxes: list[BBox] = []

        try:
            tdict = page.get_text("dict", flags=FAST_TEXT_DICT_FLAGS)
        except Exception:
            tdict = {"blocks": []}

        for block in tdict.get("blocks") or []:
            if block.get("type") != 0:
                continue
            for line in block.get("lines") or []:
                ltext = "".join(str(s.get("text") or "") for s in (line.get("spans") or [])).strip()
                if not ltext or len(ltext) > 120:
                    continue
                lb = line.get("bbox")
                if not lb or len(lb) != 4:
                    continue
                bbox: BBox = (float(lb[0]), float(lb[1]), float(lb[2]), float(lb[3]))
                all_line_bboxes.append(bbox)

                # Top 10% band (allow slight tolerance to 11% for line descenders)
                if bbox[1] <= ph * 0.10 and bbox[3] <= ph * 0.13:
                    top_candidates.append((pno, ltext, _normalize_hf_pattern(ltext), bbox, pw, ph))
                # Bottom 10% band
                elif bbox[1] >= ph * 0.87 and bbox[3] >= ph * 0.89:
                    bot_candidates.append((pno, ltext, _normalize_hf_pattern(ltext), bbox, pw, ph))

        page_all_lines[pno] = all_line_bboxes

    min_pages_required = 2 if num_pages <= 4 else max(2, int(math.ceil(num_pages * 0.4)))

    def _select_band_matches(
        candidates: list[tuple[int, str, str, BBox, float, float]],
    ) -> tuple[list[tuple[int, str, str, BBox, float, float]], str, bool, str, str, str]:
        """Return (matched_entries, static_text, has_page_num, prefix, suffix, alignment)."""
        by_pat: dict[str, list[tuple[int, str, str, BBox, float, float]]] = defaultdict(list)
        for item in candidates:
            by_pat[item[2]].append(item)

        matched: list[tuple[int, str, str, BBox, float, float]] = []
        static_texts: list[str] = []
        has_page_num = False
        pn_prefix = ""
        pn_suffix = ""
        best_align = "center"

        for pat, items in by_pat.items():
            distinct_pages = {it[0] for it in items}
            if len(distinct_pages) < min_pages_required:
                continue

            # Verify consistent vertical position (Y spread <= 18pt)
            ys = [it[3][1] for it in items]
            if max(ys) - min(ys) > 18.0:
                continue

            # Check if this pattern carries an incrementing page number
            if "{N}" in pat:
                nums_by_page = sorted(
                    ((it[0], _extract_first_int(it[1])) for it in items if _extract_first_int(it[1]) is not None),
                    key=lambda x: x[0],
                )
                nums = [x[1] for x in nums_by_page if x[1] is not None]
                is_incrementing = (
                    len(nums) >= 2
                    and len(set(nums)) >= 2
                    and all(nums[k] <= nums[k + 1] for k in range(len(nums) - 1))
                )
                is_static_same = len({it[1].strip() for it in items}) == 1

                if not is_incrementing and not is_static_same:
                    continue

                matched.extend(items)
                if is_incrementing:
                    has_page_num = True
                    # Extract prefix/suffix around first {N}
                    sample_pat = pat
                    idx_n = sample_pat.find("{N}")
                    if idx_n >= 0:
                        pn_prefix = sample_pat[:idx_n]
                        after = sample_pat[idx_n + 3 :]
                        # Strip "/ {N}" total-page suffix cleanly if present
                        pn_suffix = after.replace("{N}", str(num_pages))
                    best_align = _alignment_from_bbox(items[0][3], items[0][4])
                elif is_static_same:
                    static_texts.append(items[0][1].strip())
                    best_align = _alignment_from_bbox(items[0][3], items[0][4])
            else:
                # Exact repeating non-numeric header/footer text across pages
                matched.extend(items)
                static_texts.append(items[0][1].strip())
                best_align = _alignment_from_bbox(items[0][3], items[0][4])

        # Also catch standalone numeric page numbers in bottom/top band even if one page was skipped
        if not has_page_num:
            pn_items = [it for it in candidates if _STANDALONE_PAGE_NUM_RE.match(it[1])]
            distinct_pn_pages = {it[0] for it in pn_items}
            if len(distinct_pn_pages) >= min_pages_required:
                nums = [
                    _extract_first_int(it[1])
                    for it in sorted(pn_items, key=lambda x: x[0])
                ]
                nums_clean = [n for n in nums if n is not None]
                if len(set(nums_clean)) >= 2:
                    existing_keys = {(m[0], m[3]) for m in matched}
                    for it in pn_items:
                        if (it[0], it[3]) not in existing_keys:
                            matched.append(it)
                    has_page_num = True
                    sample_pat = pn_items[0][2]
                    idx_n = sample_pat.find("{N}")
                    if idx_n >= 0:
                        pn_prefix = sample_pat[:idx_n]
                        pn_suffix = sample_pat[idx_n + 3 :].replace("{N}", str(num_pages))
                    best_align = _alignment_from_bbox(pn_items[0][3], pn_items[0][4])

        return matched, "  ".join(static_texts).strip(), has_page_num, pn_prefix, pn_suffix, best_align

    top_matched, hdr_text, hdr_has_pn, hdr_pre, hdr_suf, hdr_align = _select_band_matches(top_candidates)
    bot_matched, ftr_text, ftr_has_pn, ftr_pre, ftr_suf, ftr_align = _select_band_matches(bot_candidates)

    spec = HeaderFooterSpec()
    strip_bboxes_by_page: dict[int, list[BBox]] = defaultdict(list)

    if top_matched:
        spec.has_header = True
        spec.header_text = hdr_text
        spec.header_alignment = hdr_align
        spec.header_y_limit_pt = round(max(m[3][3] for m in top_matched), 2)
        if hdr_has_pn:
            spec.has_page_number = True
            spec.page_number_in_header = True
            spec.page_number_prefix = hdr_pre
            spec.page_number_suffix = hdr_suf
        for m in top_matched:
            spec.header_bboxes_by_page.setdefault(m[0], []).append(m[3])
            strip_bboxes_by_page[m[0]].append(m[3])

    if bot_matched:
        spec.has_footer = True
        spec.footer_text = ftr_text
        spec.footer_alignment = ftr_align
        spec.footer_y_limit_pt = round(min(m[3][1] for m in bot_matched), 2)
        if ftr_has_pn:
            spec.has_page_number = True
            spec.page_number_in_footer = True
            if not spec.page_number_in_header:
                spec.page_number_prefix = ftr_pre
                spec.page_number_suffix = ftr_suf
        for m in bot_matched:
            spec.footer_bboxes_by_page.setdefault(m[0], []).append(m[3])
            strip_bboxes_by_page[m[0]].append(m[3])

    meta.header_footer = spec

    # Surgically redact ONLY matched header/footer bboxes without harming body text or graphics
    for pno, bboxes in strip_bboxes_by_page.items():
        _check_cancel(cancel_event)
        page = doc.load_page(pno)
        matched_set = set(bboxes)
        other_rects = [
            pymupdf.Rect(lb) for lb in page_all_lines.get(pno, []) if lb not in matched_set
        ]

        added = False
        for bb in bboxes:
            r = pymupdf.Rect(bb)
            # Safety guard: never redact a rect that overlaps non-header/footer body text
            if any(not (r & o).is_empty for o in other_rects):
                continue
            page.add_redact_annot(r, fill=None)
            added = True

        if added:
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                text=pymupdf.PDF_REDACT_TEXT_REMOVE,
            )


# ---------------------------------------------------------------------------
# Dense Vector Region Meltdown (> 3000 drawings -> 200 DPI PNG)
# ---------------------------------------------------------------------------


def _meltdown_dense_vectors(
    doc: pymupdf.Document,
    meta: PreprocessMeta,
    page_analyses: list[PageAnalysis],
    dpi_raster: int,
    cancel_event: threading.Event | None,
) -> None:
    """Detect dense vector non-text regions (>3000 paths) and rasterize them safely."""
    dpi = max(120, min(300, int(dpi_raster or 200)))

    for pno in range(len(doc)):
        _check_cancel(cancel_event)
        pa = page_analyses[pno] if pno < len(page_analyses) else None
        # Do not rasterize VECTOR_TEXT pages here — they are handled by OCR pipeline
        if pa is not None and pa.page_type == PageType.VECTOR_TEXT:
            continue

        page = doc.load_page(pno)
        try:
            drawings = page.get_drawings()
        except Exception:
            continue
        if not drawings:
            continue

        total_items = sum(len(d.get("items") or ()) for d in drawings)
        eff_count = max(len(drawings), total_items)
        if eff_count <= DENSE_VECTOR_THRESHOLD:
            continue

        page_rect = page.rect
        page_area = max(float(page_rect.width * page_rect.height), 1.0)

        # Collect drawing rects excluding full-page background frames (>90% page area)
        vec_rects: list[pymupdf.Rect] = []
        for d in drawings:
            r = d.get("rect")
            if r is None:
                continue
            dr = pymupdf.Rect(r) & page_rect
            if dr.is_empty:
                continue
            if (dr.width * dr.height) / page_area > 0.90:
                continue
            vec_rects.append(dr)

        if not vec_rects:
            vec_bbox = pymupdf.Rect(page_rect)
        else:
            vx0 = min(r.x0 for r in vec_rects)
            vy0 = min(r.y0 for r in vec_rects)
            vx1 = max(r.x1 for r in vec_rects)
            vy1 = max(r.y1 for r in vec_rects)
            # Slight padding of 2pt clamped to page rect
            vec_bbox = pymupdf.Rect(
                max(page_rect.x0, vx0 - 2.0),
                max(page_rect.y0, vy0 - 2.0),
                min(page_rect.x1, vx1 + 2.0),
                min(page_rect.y1, vy1 + 2.0),
            )

        if vec_bbox.width < 4.0 or vec_bbox.height < 4.0:
            continue

        # Render ONLY vector art (or clipped area without losing text: we preserve text via TEXT_NONE!)
        # If text overlaps vec_bbox, render clean vector layer on a temporary copy with text stripped
        # so the inserted PNG doesn't double-paint text behind real selectable text!
        try:
            has_overlapping_text = False
            for b in (page.get_text("dict", clip=vec_bbox, flags=FAST_TEXT_DICT_FLAGS).get("blocks") or []):
                if b.get("type") == 0 and b.get("lines"):
                    has_overlapping_text = True
                    break

            if has_overlapping_text:
                tmp_doc = pymupdf.open()
                try:
                    tmp_doc.insert_pdf(doc, from_page=pno, to_page=pno)
                    tp = tmp_doc.load_page(0)
                    tp.add_redact_annot(vec_bbox, fill=None)
                    tp.apply_redactions(
                        images=pymupdf.PDF_REDACT_IMAGE_NONE,
                        graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                        text=pymupdf.PDF_REDACT_TEXT_REMOVE,
                    )
                    pix = tp.get_pixmap(dpi=dpi, clip=vec_bbox, alpha=False)
                finally:
                    tmp_doc.close()
            else:
                pix = page.get_pixmap(dpi=dpi, clip=vec_bbox, alpha=False)

            png_bytes = pix.tobytes("png")
            width_px, height_px = int(pix.width), int(pix.height)
        except Exception as exc:
            meta.warnings.append(f"第 {pno + 1} 页密集矢量区光栅化失败: {exc}")
            continue

        # Remove dense vector paths inside vec_bbox WITHOUT touching any text or existing images
        try:
            page.add_redact_annot(vec_bbox, fill=None)
            page.apply_redactions(
                images=pymupdf.PDF_REDACT_IMAGE_NONE,
                graphics=pymupdf.PDF_REDACT_LINE_ART_REMOVE_IF_TOUCHED,
                text=pymupdf.PDF_REDACT_TEXT_NONE,
            )
            page.insert_image(vec_bbox, stream=png_bytes, overlay=False)
        except Exception as exc:
            meta.warnings.append(f"第 {pno + 1} 页密集矢量区替换警告: {exc}")

        region = RasterizedRegion(
            page_index=pno,
            bbox=(
                round(float(vec_bbox.x0), 2),
                round(float(vec_bbox.y0), 2),
                round(float(vec_bbox.x1), 2),
                round(float(vec_bbox.y1), 2),
            ),
            png_bytes=png_bytes,
            width_px=width_px,
            height_px=height_px,
            dpi=dpi,
            drawing_count=eff_count,
        )
        meta.rasterized_regions.setdefault(pno, []).append(region)
        meta.dense_vector_pages.append(pno)
        meta.warnings.append(
            f"第 {pno + 1} 页检测到密集矢量区（{eff_count} 条路径），已熔断光栅化为 {dpi} DPI PNG。"
        )


# ---------------------------------------------------------------------------
# Metadata Sidecar Extraction (TOC, Links, AcroForm Widgets, Annotations)
# ---------------------------------------------------------------------------


def _extract_sidecar_metadata(
    src_doc: pymupdf.Document,
    sel_pages: list[int],
    options: ConvertOptions,
    meta: PreprocessMeta,
    cancel_event: threading.Event | None,
) -> None:
    """Extract TOC (levels 1-3), hyperlinks, AcroForm values, and annotations into meta."""
    src_to_out = {src_idx: out_idx for out_idx, src_idx in enumerate(sel_pages)}

    # Source PDF metadata
    try:
        doc_meta = src_doc.metadata or {}
        meta.source_title = str(doc_meta.get("title") or "").strip()
        meta.source_author = str(doc_meta.get("author") or "").strip()
    except Exception:
        pass

    # 1. TOC outline (levels 1-3)
    if options.keep_toc:
        try:
            raw_toc = src_doc.get_toc(simple=True) or []
            for entry in raw_toc:
                if not entry or len(entry) < 3:
                    continue
                lvl = int(entry[0])
                title = str(entry[1] or "").strip()
                src_pno_1based = int(entry[2])
                if not title or lvl < 1 or lvl > 3:
                    continue
                src_pno = max(0, src_pno_1based - 1)
                if src_pno in src_to_out:
                    meta.toc.append(
                        TocSpec(
                            level=lvl,
                            title=title,
                            page_index=src_to_out[src_pno],
                            source_page_index=src_pno,
                        )
                    )
        except Exception as exc:
            logger.debug("TOC extraction warning: %s", exc)

    # 2. Per-page Links, AcroForm widgets, and Annotations (scaled to match final geometry)
    for out_idx, src_idx in enumerate(sel_pages):
        _check_cancel(cancel_event)
        page = src_doc.load_page(src_idx)
        vis_rect = page.rect
        vw = max(1.0, float(vis_rect.width))
        vh = max(1.0, float(vis_rect.height))
        scale = (
            min(OVERSIZED_TARGET_PT / vw, OVERSIZED_TARGET_PT / vh)
            if (vw > OVERSIZED_THRESHOLD_PT or vh > OVERSIZED_THRESHOLD_PT)
            else 1.0
        )

        def _scale_rect(r: pymupdf.Rect) -> BBox:
            return (
                round(float(r.x0) * scale, 2),
                round(float(r.y0) * scale, 2),
                round(float(r.x1) * scale, 2),
                round(float(r.y1) * scale, 2),
            )

        # Hyperlinks
        if options.keep_hyperlinks:
            try:
                for link in page.get_links() or ():
                    uri = str(link.get("uri") or "").strip()
                    from_rect = link.get("from")
                    if not from_rect:
                        continue
                    lr = pymupdf.Rect(from_rect) & vis_rect
                    if lr.is_empty:
                        continue
                    anchor = page.get_textbox(lr).strip()
                    anchor = re.sub(r"\s+", " ", anchor)
                    if uri:
                        meta.links.append(
                            LinkSpec(
                                page_index=out_idx,
                                bbox=_scale_rect(lr),
                                uri=uri,
                                anchor_text=anchor,
                                link_type="uri",
                            )
                        )
                    elif link.get("page") is not None:
                        tgt_src = int(link["page"])
                        if tgt_src in src_to_out:
                            meta.links.append(
                                LinkSpec(
                                    page_index=out_idx,
                                    bbox=_scale_rect(lr),
                                    uri="",
                                    anchor_text=anchor,
                                    link_type="internal",
                                    target_page=src_to_out[tgt_src],
                                )
                            )
            except Exception as exc:
                logger.debug("Link extraction warning on p%d: %s", src_idx, exc)

        # AcroForm widgets
        if options.keep_form_values:
            try:
                for widget in page.widgets() or ():
                    fname = str(getattr(widget, "field_name", "") or "").strip()
                    fval = getattr(widget, "field_value", None)
                    fval_str = "" if fval is None else str(fval).strip()
                    if not fname and not fval_str:
                        continue
                    ftype_str = str(getattr(widget, "field_type_string", "") or "text").lower()
                    if "check" in ftype_str or "radio" in ftype_str:
                        ftype = "checkbox"
                    elif "combo" in ftype_str or "list" in ftype_str:
                        ftype = "choice"
                    elif "text" in ftype_str:
                        ftype = "text"
                    else:
                        ftype = "other"
                    wr = pymupdf.Rect(widget.rect) & vis_rect if getattr(widget, "rect", None) else pymupdf.Rect()
                    meta.form_fields.append(
                        FormFieldSpec(
                            page_index=out_idx,
                            name=fname,
                            value=fval_str,
                            field_type=ftype,
                            bbox=_scale_rect(wr),
                        )
                    )
            except Exception as exc:
                logger.debug("Form field extraction warning on p%d: %s", src_idx, exc)

        # Review annotations (exclude Link, Widget, Watermark)
        if options.keep_annotations:
            try:
                for annot in page.annots() or ():
                    subtype = annot.type[1] if annot.type and len(annot.type) > 1 else ""
                    if subtype in ("Link", "Widget", "Watermark"):
                        continue
                    info = annot.info or {}
                    content = str(info.get("content") or "").strip()
                    author = str(info.get("title") or "").strip()
                    if not content:
                        continue
                    ar = pymupdf.Rect(annot.rect) & vis_rect if getattr(annot, "rect", None) else pymupdf.Rect()
                    meta.annotations.append(
                        AnnotationSpec(
                            page_index=out_idx,
                            author=author,
                            content=content,
                            annot_type=subtype or "Text",
                            bbox=_scale_rect(ar),
                        )
                    )
            except Exception as exc:
                logger.debug("Annotation extraction warning on p%d: %s", src_idx, exc)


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
        if src_doc.needs_pass:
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
                    pa = analyze_page(src_doc, src_idx)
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
        if sel_pages != list(range(total_pages)):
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
        if not (options.zones and options.zones.enabled):
            _detect_and_strip_headers_footers(norm_doc, meta, options.hf_mode, cancel_event)

        # Step 6: Dense vector meltdown (>3000 paths -> 200 DPI PNG)
        _meltdown_dense_vectors(
            norm_doc, meta, aligned_analyses, options.dpi_raster, cancel_event
        )

        _check_cancel(cancel_event)
        # garbage=4 deduplicates identical objects AND binary font/image streams;
        # explicitly clear encryption so downstream pdfplumber/pdf2docx open seamlessly.
        out_bytes = norm_doc.tobytes(
            garbage=4,
            deflate=True,
            encryption=pymupdf.PDF_ENCRYPT_NONE,
        )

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


# ---------------------------------------------------------------------------
# RecognitionZones Resolution, Double-Valley Auto-Suggest & Band Extraction
# ---------------------------------------------------------------------------

_SUGGEST_GRID_H = 400
_SUGGEST_GRID_W = 280
_ZONE_ROMAN_RE = re.compile(r"^[IVXLCDM]{1,6}$|^[ivxlcdm]{1,6}$")
_ZONE_STANDALONE_NUM_RE = re.compile(
    r"^(?P<pre>\s*(?:[-–—·•~]\s*)?(?:第\s*|page\s*|p\.?\s*)?)"
    r"(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})"
    r"(?P<suf>(?:\s*(?:页(?:\s*共\s*\d+\s*页)?|(?:/|of)\s*\d+))?(?:\s*[-–—·•~])?\s*)$",
    re.IGNORECASE,
)
_ZONE_COMP_LEAD_RE = re.compile(
    r"^(?P<pre>\s*)(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})(?P<sep>\s+)(?P<rest>\S.*)$"
)
_ZONE_COMP_TRAIL_RE = re.compile(
    r"^(?P<rest>.*\S)(?P<sep>\s+)(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})(?P<suf>\s*)$"
)


def resolve_page_zones(
    zones: RecognitionZones | None,
    source_page_index: int,
    *,
    is_landscape: bool = False,
) -> tuple[ZoneRect | None, ZoneRect | None, ZoneRect | None]:
    """Resolve parity-mirrored ``(body, header, footer)`` normalized rects for one page.

    Returns ``(None, None, None)`` when ``zones`` is ``None`` or disabled.
    """
    if zones is None or not zones.enabled:
        return (None, None, None)

    should_mirror = bool(
        zones.mirror_even_pages
        and not is_landscape
        and (int(source_page_index) % 2) != (int(zones.anchor_page_parity) % 2)
    )
    r_body = zones.body.mirrored_x() if should_mirror else zones.body
    r_hdr: ZoneRect | None = None
    if zones.header_policy == ZoneExtractPolicy.SEPARATE and zones.header is not None:
        r_hdr = zones.header.mirrored_x() if should_mirror else zones.header
    r_ftr: ZoneRect | None = None
    if zones.footer_policy == ZoneExtractPolicy.SEPARATE and zones.footer is not None:
        r_ftr = zones.footer.mirrored_x() if should_mirror else zones.footer
    return (r_body, r_hdr, r_ftr)


def zone_to_page_pt_bbox(
    rect_zone: ZoneRect | None,
    page_rect: pymupdf.Rect,
) -> BBox | None:
    """Convert normalized ``ZoneRect`` into PDF point bbox anchored to ``page_rect``."""
    if rect_zone is None:
        return None
    pw = max(float(page_rect.width), 1.0)
    ph = max(float(page_rect.height), 1.0)
    bx0, by0, bx1, by1 = rect_zone.to_pt_bbox(pw, ph)
    return (
        float(page_rect.x0) + bx0,
        float(page_rect.y0) + by0,
        float(page_rect.x0) + bx1,
        float(page_rect.y0) + by1,
    )


def _sample_evenly(items: Sequence[int], limit: int) -> list[int]:
    if len(items) <= limit:
        return list(items)
    if limit <= 1:
        return [items[0]]
    step = (len(items) - 1) / float(limit - 1)
    chosen: list[int] = []
    seen: set[int] = set()
    for i in range(limit):
        val = items[min(len(items) - 1, int(round(i * step)))]
        if val not in seen:
            seen.add(val)
            chosen.append(val)
    return chosen


def _rasterize_page_ink_grid(page: pymupdf.Page) -> np.ndarray | None:
    """Build a [400, 280] boolean ink mask for a PDF page (<3ms native, p88 scanned)."""
    rect = page.rect
    pw = max(float(rect.width), 1.0)
    ph = max(float(rect.height), 1.0)
    sx = _SUGGEST_GRID_W / pw
    sy = _SUGGEST_GRID_H / ph

    mask = np.zeros((_SUGGEST_GRID_H, _SUGGEST_GRID_W), dtype=bool)
    has_native_content = False

    def _paint_bbox(bx0: float, by0: float, bx1: float, by1: float) -> None:
        gx0 = max(0, min(_SUGGEST_GRID_W - 1, int(math.floor((bx0 - float(rect.x0)) * sx))))
        gy0 = max(0, min(_SUGGEST_GRID_H - 1, int(math.floor((by0 - float(rect.y0)) * sy))))
        gx1 = max(gx0 + 1, min(_SUGGEST_GRID_W, int(math.ceil((bx1 - float(rect.x0)) * sx))))
        gy1 = max(gy0 + 1, min(_SUGGEST_GRID_H, int(math.ceil((by1 - float(rect.y0)) * sy))))
        mask[gy0:gy1, gx0:gx1] = True

    # Native fast path: text blocks + drawings (no bitmap decode)
    try:
        tdict = page.get_text("dict", clip=rect, flags=FAST_TEXT_DICT_FLAGS)
    except Exception:
        tdict = {}

    text_line_count = 0
    for blk in tdict.get("blocks") or ():
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or ():
            dvec = line.get("dir", (1.0, 0.0))
            if isinstance(dvec, (list, tuple)) and len(dvec) >= 2:
                angle = abs(math.degrees(math.atan2(float(dvec[1]), float(dvec[0])))) % 180.0
                if 15.0 <= angle <= 75.0 or 105.0 <= angle <= 165.0:
                    continue
            for sp in line.get("spans") or ():
                txt = str(sp.get("text") or "").strip()
                if not txt:
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                sr = pymupdf.Rect(sb) & rect
                if sr.is_empty:
                    continue
                _paint_bbox(float(sr.x0), float(sr.y0), float(sr.x1), float(sr.y1))
                text_line_count += 1
                has_native_content = True

    try:
        drawings = page.get_drawings() or ()
    except Exception:
        drawings = ()

    page_area = pw * ph
    drawing_hits = 0
    for d in drawings:
        if d.get("color") is None and d.get("fill") is None:
            continue
        dr = d.get("rect")
        if dr is None:
            continue
        r = pymupdf.Rect(dr) & rect
        if r.is_empty:
            continue
        if (float(r.width) * float(r.height)) / page_area > 0.85:
            continue
        _paint_bbox(float(r.x0), float(r.y0), float(r.x1), float(r.y1))
        drawing_hits += 1

    if text_line_count >= 1 or drawing_hits >= 2:
        has_native_content = True

    # Include non-background figures on native pages; if a full-page scan image exists
    # alongside only a tiny corner stamp/OCR artifact, fall through and combine with scan ink.
    has_full_page_image = False
    if has_native_content:
        try:
            for info in page.get_image_info(xrefs=False) or ():
                ib = info.get("bbox")
                if not ib or len(ib) != 4:
                    continue
                ir = pymupdf.Rect(ib) & rect
                if ir.is_empty:
                    continue
                if (float(ir.width) * float(ir.height)) / page_area > 0.72:
                    has_full_page_image = True
                    continue
                _paint_bbox(float(ir.x0), float(ir.y0), float(ir.x1), float(ir.y1))
        except Exception:
            pass
        min_native_cells = int(_SUGGEST_GRID_W * _SUGGEST_GRID_H * 0.06)
        if not (has_full_page_image and int(mask.sum()) < min_native_cells):
            return mask if int(mask.sum()) >= 8 else None

    # Scanned page path: low-res grayscale + p88 normalization + 4-side binding edge strip
    try:
        mat = pymupdf.Matrix(_SUGGEST_GRID_W / pw, _SUGGEST_GRID_H / ph)
        pix = page.get_pixmap(matrix=mat, colorspace=pymupdf.csGRAY, alpha=False)
        gray_raw = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
        if gray_raw.shape != (_SUGGEST_GRID_H, _SUGGEST_GRID_W):
            gh, gw = gray_raw.shape
            ys = np.linspace(0, max(0, gh - 1), _SUGGEST_GRID_H).astype(int)
            xs = np.linspace(0, max(0, gw - 1), _SUGGEST_GRID_W).astype(int)
            gray = gray_raw[np.ix_(ys, xs)].astype(np.float32)
        else:
            gray = gray_raw.astype(np.float32)
    except Exception:
        return None

    p88 = float(np.percentile(gray, 88))
    if p88 <= 8.0:
        return None
    ink = np.clip((p88 - gray) / max(p88 * 0.65, 1.0), 0.0, 1.0)
    scan_mask = ink >= 0.18

    # Strip dark binding borders on outer edges (single col/row black ratio > 55%)
    edge_x = max(1, int(_SUGGEST_GRID_W * 0.10))
    edge_y = max(1, int(_SUGGEST_GRID_H * 0.06))
    for x in range(edge_x):
        if float(scan_mask[:, x].mean()) > 0.55:
            scan_mask[:, x] = False
        if float(scan_mask[:, _SUGGEST_GRID_W - 1 - x].mean()) > 0.55:
            scan_mask[:, _SUGGEST_GRID_W - 1 - x] = False
    for y in range(edge_y):
        if float(scan_mask[y, :].mean()) > 0.55:
            scan_mask[y, :] = False
        if float(scan_mask[_SUGGEST_GRID_H - 1 - y, :].mean()) > 0.55:
            scan_mask[_SUGGEST_GRID_H - 1 - y, :] = False

    if has_native_content and int(mask.sum()) > 0:
        scan_mask = scan_mask | mask
    if int(scan_mask.sum()) < 16:
        return None
    return scan_mask


def _grid_x_bounds(masks: Sequence[np.ndarray], y0: int, y1: int) -> tuple[float, float] | None:
    """Compute horizontal ink envelope [x0, x1] in [0, 1] across masks in row slice [y0..y1]."""
    if not masks or y1 < y0:
        return None
    ys0 = max(0, y0)
    ys1 = min(_SUGGEST_GRID_H - 1, y1)
    if ys1 < ys0:
        return None
    col_hits = np.zeros(_SUGGEST_GRID_W, dtype=np.int32)
    for m in masks:
        col_hits += np.sum(m[ys0 : ys1 + 1, :], axis=0, dtype=np.int32)
    # Require >= 2 hits when multiple rows/pages exist to resist single-pixel dust
    min_hits = 2 if (len(masks) >= 2 or (ys1 - ys0) >= 6) and int(col_hits.max()) >= 3 else 1
    active = np.flatnonzero(col_hits >= min_hits)
    if active.size == 0:
        active = np.flatnonzero(col_hits > 0)
    if active.size == 0:
        return None
    return float(active[0]) / _SUGGEST_GRID_W, float(active[-1] + 1) / _SUGGEST_GRID_W


def suggest_recognition_zones(
    pdf_source: bytes | Path | str,
    *,
    password: str = "",
) -> RecognitionZones:
    """Auto-suggest normalized ``RecognitionZones`` via stratified ink projection (<35ms target).

    Detects top running headers and single-line bottom page numbers/footers via
    horizontal double-valley projection while keeping multi-line page-bottom
    footnotes safely inside ``body``. Also detects odd/even horizontal mirroring.
    """
    if isinstance(pdf_source, (bytes, bytearray, memoryview)):
        doc = pymupdf.open(stream=bytes(pdf_source), filetype="pdf")
    else:
        raw_bytes = Path(pdf_source).read_bytes()
        doc = pymupdf.open(stream=raw_bytes, filetype="pdf")

    try:
        if doc.needs_pass:
            if doc.authenticate(password or "") == 0:
                return RecognitionZones(enabled=True)

        total = int(doc.page_count)
        if total <= 0:
            return RecognitionZones(enabled=True)

        # Skip front/back covers when document has >= 4 pages
        if total >= 4:
            candidates = list(range(1, total - 1))
        elif total == 3:
            candidates = [1]
        else:
            candidates = list(range(total))

        # Determine dominant portrait/landscape orientation across candidate slice
        sample_dims: list[tuple[int, bool]] = []
        for idx in _sample_evenly(candidates, 12):
            r = doc.load_page(idx).rect
            sample_dims.append((idx, float(r.width) > float(r.height)))
        if sample_dims:
            land_cnt = sum(1 for _, is_l in sample_dims if is_l)
            dominant_land = land_cnt > len(sample_dims) / 2.0
        else:
            dominant_land = False

        even_pool = [i for i in candidates if i % 2 == 0]
        odd_pool = [i for i in candidates if i % 2 == 1]
        sampled_even = _sample_evenly(even_pool, 6)
        sampled_odd = _sample_evenly(odd_pool, 6)
        ordered_sample = sampled_even + sampled_odd
        # Include remaining candidates as backups if initial picks are blank/folded
        backup_pool = [i for i in candidates if i not in set(ordered_sample)]
        if total >= 3:
            backup_pool.extend([i for i in range(total) if i not in set(candidates)])

        even_masks: list[np.ndarray] = []
        odd_masks: list[np.ndarray] = []

        def _collect_page(pidx: int) -> bool:
            pg = doc.load_page(pidx)
            r = pg.rect
            if (float(r.width) > float(r.height)) != dominant_land and len(candidates) >= 3:
                return False
            grid = _rasterize_page_ink_grid(pg)
            if grid is None:
                return False
            if pidx % 2 == 0:
                even_masks.append(grid)
            else:
                odd_masks.append(grid)
            return True

        for idx in ordered_sample:
            _collect_page(idx)

        if (len(even_masks) + len(odd_masks)) < min(4, total):
            for idx in backup_pool:
                if (len(even_masks) + len(odd_masks)) >= 12:
                    break
                _collect_page(idx)

        all_masks = even_masks + odd_masks
        if not all_masks:
            return RecognitionZones(enabled=True)

        union_mask = np.any(all_masks, axis=0)
        row_has_ink = np.sum(union_mask, axis=1) >= 2
        active_rows = np.flatnonzero(row_has_ink)
        if active_rows.size == 0:
            return RecognitionZones(enabled=True)

        first_ink_y = int(active_rows[0])
        last_ink_y = int(active_rows[-1])
        row_page_hits = np.sum([np.any(m, axis=1) for m in all_masks], axis=0)
        min_valley = max(3, int(round(0.012 * _SUGGEST_GRID_H)))
        min_consensus = 2 if len(all_masks) >= 3 else 1

        # 1. Top header valley: search upward from y=0.22*H for >=0.012*H blank valley
        header_island: tuple[int, int] | None = None
        header_valley: tuple[int, int] | None = None
        y_scan_top = min(_SUGGEST_GRID_H - 1, int(round(0.22 * _SUGGEST_GRID_H)))

        # Collect blank runs inside [first_ink_y, y_scan_top]
        blank_runs_top: list[tuple[int, int]] = []
        in_blank = False
        b_start = 0
        for y in range(first_ink_y, y_scan_top + 1):
            if not row_has_ink[y]:
                if not in_blank:
                    in_blank = True
                    b_start = y
            else:
                if in_blank:
                    if (y - b_start) >= min_valley:
                        blank_runs_top.append((b_start, y - 1))
                    in_blank = False
        if in_blank and (y_scan_top + 1 - b_start) >= min_valley and y_scan_top < last_ink_y:
            # Extend blank run downward slightly to find where body ink actually resumes
            vy_end = y_scan_top
            while vy_end + 1 <= last_ink_y and not row_has_ink[vy_end + 1]:
                vy_end += 1
            if vy_end < last_ink_y:
                blank_runs_top.append((b_start, vy_end))

        # Walk valleys from bottom-most toward top; pick compact top running-header island
        for vy0, vy1 in reversed(blank_runs_top):
            island_h = vy0 - first_ink_y
            if island_h <= 0:
                continue
            if island_h <= int(round(0.060 * _SUGGEST_GRID_H)) and vy0 <= int(round(0.15 * _SUGGEST_GRID_H)):
                max_hits = int(np.max(row_page_hits[first_ink_y:vy0]))
                if max_hits >= min_consensus:
                    header_island = (first_ink_y, vy0 - 1)
                    header_valley = (vy0, vy1)
                    break

        body_top_px = (header_valley[1] + 1) if header_valley is not None else first_ink_y

        # 2. Bottom footer valley: from bottom up, locate bottom-most single-line island
        #    (height <= 0.045*H, y >= 0.85*H) with >= 0.012*H blank valley directly above it.
        #    Multi-line footnotes (> 0.045*H or above the footer valley) stay inside body!
        footer_island: tuple[int, int] | None = None
        footer_valley: tuple[int, int] | None = None

        # Walk upward from last_ink_y bridging small internal gaps < min_valley
        fy0 = last_ink_y
        y_cur = last_ink_y - 1
        while y_cur > body_top_px:
            if row_has_ink[y_cur]:
                fy0 = y_cur
                y_cur -= 1
            else:
                gap_top = y_cur
                while gap_top > body_top_px and not row_has_ink[gap_top]:
                    gap_top -= 1
                gap_len = y_cur - gap_top
                if gap_len >= min_valley:
                    island_h = last_ink_y - fy0 + 1
                    if (
                        island_h <= int(round(0.045 * _SUGGEST_GRID_H))
                        and fy0 >= int(round(0.85 * _SUGGEST_GRID_H))
                    ):
                        max_hits = int(np.max(row_page_hits[fy0 : last_ink_y + 1]))
                        if max_hits >= min_consensus:
                            footer_island = (fy0, last_ink_y)
                            footer_valley = (gap_top + 1, fy0 - 1)
                    break
                # Small gap < min_valley belongs to the same bottom island
                fy0 = gap_top
                y_cur = gap_top - 1

        body_bot_px = (footer_valley[0] - 1) if footer_valley is not None else last_ink_y
        if body_bot_px < body_top_px:
            body_top_px = first_ink_y
            body_bot_px = last_ink_y
            header_island = None
            header_valley = None
            footer_island = None
            footer_valley = None

        # 3. Horizontal body envelope per parity + mirror symmetry detection
        even_x = _grid_x_bounds(even_masks, body_top_px, body_bot_px) if even_masks else None
        odd_x = _grid_x_bounds(odd_masks, body_top_px, body_bot_px) if odd_masks else None

        mirror_even = False
        anchor_parity = 0
        if even_x is not None and odd_x is not None:
            x0_e, x1_e = even_x
            x0_o, x1_o = odd_x
            shift = abs(x0_o - x0_e)
            mirror_err = max(abs(x0_o - (1.0 - x1_e)), abs(x1_o - (1.0 - x0_e)))
            if shift >= 0.025 and mirror_err <= 0.025:
                mirror_even = True
                anchor_parity = 0
                raw_bx0 = min(x0_e, 1.0 - x1_o)
                raw_bx1 = max(x1_e, 1.0 - x0_o)
            else:
                raw_bx0 = min(x0_e, x0_o)
                raw_bx1 = max(x1_e, x1_o)
        elif even_x is not None:
            raw_bx0, raw_bx1 = even_x
        elif odd_x is not None:
            raw_bx0, raw_bx1 = odd_x
        else:
            raw_bx0, raw_bx1 = 0.08, 0.92

        pad_x = 0.012
        pad_y = 0.012
        bx0 = max(0.0, raw_bx0 - pad_x)
        bx1 = min(1.0, raw_bx1 + pad_x)
        by0 = max(0.0, (body_top_px / float(_SUGGEST_GRID_H)) - pad_y)
        by1 = min(1.0, ((body_bot_px + 1) / float(_SUGGEST_GRID_H)) + pad_y)

        if header_island is not None and header_valley is not None:
            h_gap_mid = ((header_valley[0] + header_valley[1] + 1) * 0.5) / float(_SUGGEST_GRID_H)
            by0 = max(by0, min(h_gap_mid + 0.002, body_top_px / float(_SUGGEST_GRID_H)))
        if footer_island is not None and footer_valley is not None:
            f_gap_mid = ((footer_valley[0] + footer_valley[1] + 1) * 0.5) / float(_SUGGEST_GRID_H)
            by1 = min(by1, max(f_gap_mid - 0.002, (body_bot_px + 1) / float(_SUGGEST_GRID_H)))

        body_rect = ZoneRect(x0=bx0, y0=by0, x1=bx1, y1=by1)

        def _make_band_rect(island: tuple[int, int], *, is_hdr: bool) -> ZoneRect:
            iy0, iy1 = island
            hx_even = _grid_x_bounds(even_masks, iy0, iy1) if even_masks else None
            hx_odd = _grid_x_bounds(odd_masks, iy0, iy1) if odd_masks else None
            if mirror_even and hx_even is not None and hx_odd is not None:
                rx0 = min(hx_even[0], 1.0 - hx_odd[1])
                rx1 = max(hx_even[1], 1.0 - hx_odd[0])
            elif hx_even is not None and hx_odd is not None:
                rx0 = min(hx_even[0], hx_odd[0])
                rx1 = max(hx_even[1], hx_odd[1])
            elif hx_even is not None:
                rx0, rx1 = hx_even
            elif hx_odd is not None:
                rx0, rx1 = hx_odd
            else:
                rx0, rx1 = raw_bx0, raw_bx1

            rx0 = max(0.0, min(body_rect.x0, rx0 - pad_x))
            rx1 = min(1.0, max(body_rect.x1, rx1 + pad_x))
            if is_hdr:
                ry1 = min(body_rect.y0 - 0.004, ((iy1 + 1) / float(_SUGGEST_GRID_H)) + 0.008)
                ry0 = max(0.0, min(ry1 - 0.016, (iy0 / float(_SUGGEST_GRID_H)) - 0.008))
            else:
                ry0 = max(body_rect.y1 + 0.004, (iy0 / float(_SUGGEST_GRID_H)) - 0.008)
                ry1 = min(1.0, max(ry0 + 0.016, ((iy1 + 1) / float(_SUGGEST_GRID_H)) + 0.008))
            return ZoneRect(x0=rx0, y0=ry0, x1=rx1, y1=ry1)

        hdr_rect = _make_band_rect(header_island, is_hdr=True) if header_island is not None else None
        ftr_rect = _make_band_rect(footer_island, is_hdr=False) if footer_island is not None else None

        return RecognitionZones(
            enabled=True,
            body=body_rect,
            header_policy=ZoneExtractPolicy.IGNORE,
            header=hdr_rect,
            footer_policy=ZoneExtractPolicy.IGNORE,
            footer=ftr_rect,
            mirror_even_pages=mirror_even,
            anchor_page_parity=anchor_parity,
        )
    finally:
        doc.close()


@dataclass
class ExtractedBandRecord:
    """Extracted single-page header or footer text, alignment, rule, and positioned fragments."""

    page_index: int
    source_page_index: int
    text: str = ""
    left: str = ""
    right: str = ""
    has_rule: bool = False
    font_size_pt: float = 9.0
    alignment: str = "center"
    items: list[dict[str, Any]] = field(default_factory=list)


def _join_band_fragments(frags: Sequence[tuple[float, float, str, float]]) -> str:
    """Join sorted (x0, x1, text, fs) fragments on a header/footer row without CJK fake spaces."""
    if not frags:
        return ""
    parts: list[str] = []
    prev_x1: float | None = None
    prev_ch = ""
    prev_fs = 9.0
    for fx0, fx1, txt, fs in frags:
        s = txt.strip()
        if not s:
            continue
        if parts and prev_x1 is not None:
            gap = fx0 - prev_x1
            curr_ch = s[0]
            prev_cjk = "\u4e00" <= prev_ch <= "\u9fff"
            curr_cjk = "\u4e00" <= curr_ch <= "\u9fff"
            if prev_cjk and curr_cjk:
                if gap > max(prev_fs, fs) * 0.9:
                    parts.append(" ")
            elif prev_cjk or curr_cjk:
                if gap > max(prev_fs, fs) * 0.45:
                    parts.append(" ")
            else:
                if gap > max(prev_fs, fs) * 0.16:
                    parts.append(" ")
        parts.append(s)
        prev_x1 = fx1
        prev_ch = s[-1]
        prev_fs = fs
    return clean_cjk_fake_spaces("".join(parts)).strip()


def _split_band_row_left_right(
    frags: list[tuple[float, float, str, float]],
    band_bbox: BBox,
) -> tuple[str, str, str, str]:
    """Return ``(full_text, left_text, right_text, alignment)`` using ``gap > 0.15 * zone_w``."""
    if not frags:
        return "", "", "", "center"
    frags.sort(key=lambda f: f[0])
    zone_w = max(1.0, float(band_bbox[2]) - float(band_bbox[0]))
    best_gap = 0.0
    best_idx = -1
    for i in range(len(frags) - 1):
        gap = frags[i + 1][0] - frags[i][1]
        if gap > best_gap:
            best_gap = gap
            best_idx = i + 1

    if best_idx > 0 and best_gap > 0.15 * zone_w:
        left_txt = _join_band_fragments(frags[:best_idx])
        right_txt = _join_band_fragments(frags[best_idx:])
        if left_txt and right_txt:
            return f"{left_txt}\t{right_txt}", left_txt, right_txt, "left"

    full_txt = _join_band_fragments(frags)
    tx0 = min(f[0] for f in frags)
    tx1 = max(f[1] for f in frags)
    cx = (tx0 + tx1) * 0.5
    band_cx = (float(band_bbox[0]) + float(band_bbox[2])) * 0.5
    if abs(cx - band_cx) <= zone_w * 0.12:
        align = "center"
    elif cx < band_cx:
        align = "left"
    else:
        align = "right"
    return full_txt, "", "", align


def extract_native_band_record(
    fitz_page: pymupdf.Page,
    band_bbox: BBox | None,
    *,
    page_index: int,
    source_page_index: int,
    is_header: bool,
) -> ExtractedBandRecord:
    """Extract header or footer text, left/right tab split, font size, and rule from native PDF."""
    if band_bbox is None:
        return ExtractedBandRecord(page_index=page_index, source_page_index=source_page_index)

    clip_r = pymupdf.Rect(band_bbox) & fitz_page.rect
    if clip_r.is_empty:
        return ExtractedBandRecord(page_index=page_index, source_page_index=source_page_index)

    raw_frags: list[dict[str, Any]] = []
    sizes: list[float] = []
    try:
        tdict = fitz_page.get_text("dict", clip=fitz_page.rect, flags=FAST_TEXT_DICT_FLAGS)
    except Exception:
        tdict = {}

    for blk in tdict.get("blocks") or ():
        if blk.get("type") != 0:
            continue
        for line in blk.get("lines") or ():
            for sp in line.get("spans") or ():
                txt = clean_cjk_fake_spaces(str(sp.get("text") or "")).strip()
                if not txt:
                    continue
                sb = sp.get("bbox")
                if not sb or len(sb) != 4:
                    continue
                cx = (float(sb[0]) + float(sb[2])) * 0.5
                cy = (float(sb[1]) + float(sb[3])) * 0.5
                if not (band_bbox[0] <= cx <= band_bbox[2] and band_bbox[1] <= cy <= band_bbox[3]):
                    continue
                fs = round(max(5.0, min(28.0, float(sp.get("size", 9.0) or 9.0))), 1)
                sizes.append(fs)
                raw_frags.append(
                    {
                        "bbox": (float(sb[0]), float(sb[1]), float(sb[2]), float(sb[3])),
                        "text": txt,
                        "size_pt": fs,
                        "font": str(sp.get("font") or ""),
                        "bold": bool(int(sp.get("flags", 0)) & 16),
                        "italic": bool(int(sp.get("flags", 0)) & 2),
                        "color": sp.get("color"),
                    }
                )

    has_rule = False
    zone_w = max(1.0, float(band_bbox[2]) - float(band_bbox[0]))
    if is_header:
        try:
            for d in fitz_page.get_drawings() or ():
                if d.get("color") is None and d.get("fill") is None:
                    continue
                for item in d.get("items") or ():
                    if not item:
                        continue
                    if item[0] == "l" and len(item) >= 3:
                        p1, p2 = item[1], item[2]
                        ly = (float(p1.y) + float(p2.y)) * 0.5
                        lw = abs(float(p2.x) - float(p1.x))
                        if (
                            abs(float(p2.y) - float(p1.y)) <= 2.2
                            and lw >= zone_w * 0.25
                            and (band_bbox[1] + 2.0) <= ly <= (band_bbox[3] + 6.0)
                        ):
                            has_rule = True
                            break
                    elif item[0] == "re" and len(item) >= 2:
                        rr = pymupdf.Rect(item[1])
                        ly = (float(rr.y0) + float(rr.y1)) * 0.5
                        if (
                            rr.height <= 3.0
                            and rr.width >= zone_w * 0.25
                            and (band_bbox[1] + 2.0) <= ly <= (band_bbox[3] + 6.0)
                        ):
                            has_rule = True
                            break
                if has_rule:
                    break
        except Exception:
            pass

    if not raw_frags:
        return ExtractedBandRecord(
            page_index=page_index,
            source_page_index=source_page_index,
            has_rule=has_rule,
        )

    med_fs = round(float(statistics.median(sizes)), 1) if sizes else 9.0
    # Group into visual rows; take primary row(s)
    raw_frags.sort(key=lambda f: ((f["bbox"][1] + f["bbox"][3]) * 0.5, f["bbox"][0]))
    rows: list[list[dict[str, Any]]] = [[raw_frags[0]]]
    for fr in raw_frags[1:]:
        prev_r = rows[-1]
        py0 = min(x["bbox"][1] for x in prev_r)
        py1 = max(x["bbox"][3] for x in prev_r)
        ov = min(py1, fr["bbox"][3]) - max(py0, fr["bbox"][1])
        min_h = max(2.0, min(py1 - py0, fr["bbox"][3] - fr["bbox"][1]))
        if ov >= min_h * 0.40:
            prev_r.append(fr)
        else:
            rows.append([fr])

    if len(rows) == 1:
        row_tuples = [(f["bbox"][0], f["bbox"][2], f["text"], f["size_pt"]) for f in rows[0]]
        full_txt, left_txt, right_txt, align = _split_band_row_left_right(row_tuples, band_bbox)
    else:
        row_texts: list[str] = []
        for r_list in rows:
            rt = [(f["bbox"][0], f["bbox"][2], f["text"], f["size_pt"]) for f in r_list]
            ft, _, _, _ = _split_band_row_left_right(rt, band_bbox)
            if ft:
                row_texts.append(ft)
        full_txt = " ".join(row_texts).strip()
        left_txt, right_txt, align = "", "", "center"

    return ExtractedBandRecord(
        page_index=page_index,
        source_page_index=source_page_index,
        text=full_txt,
        left=left_txt,
        right=right_txt,
        has_rule=has_rule,
        font_size_pt=med_fs,
        alignment=align,
        items=raw_frags,
    )


def detect_image_header_rule(upright_rgb: Any, header_rect: ZoneRect | None) -> bool:
    """Detect horizontal rule near bottom of header strip on scanned page image (pure NumPy)."""
    if upright_rgb is None or header_rect is None:
        return False
    try:
        arr = np.asarray(upright_rgb)
        if arr.ndim < 2 or arr.size == 0:
            return False
        h, w = arr.shape[:2]
        px0, py0, px1, py1 = header_rect.to_px_bbox(w, h)
        # Inspect lower half of header crop (+ a few pixels below) for a dark horizontal line
        y_top = max(py0, py0 + int((py1 - py0) * 0.45))
        y_bot = min(h, py1 + max(4, int(round(h * 0.008))))
        if y_bot <= y_top or px1 <= px0 + 10:
            return False
        strip = arr[y_top:y_bot, px0:px1]
        if strip.ndim == 3:
            gray = 0.299 * strip[:, :, 0] + 0.587 * strip[:, :, 1] + 0.114 * strip[:, :, 2]
        else:
            gray = strip.astype(np.float32)
        dark = gray < 165.0
        row_ratios = np.mean(dark, axis=1)
        return bool(np.any(row_ratios >= 0.30))
    except Exception:
        return False


def extract_ocr_band_record(
    ocr_res: Any,
    band_pt_bbox: BBox | None,
    page_w_pt: float,
    page_h_pt: float,
    *,
    page_index: int,
    source_page_index: int,
    has_rule: bool = False,
) -> ExtractedBandRecord:
    """Extract header or footer record from full-page-coordinate ``OCRPageResult``."""
    if ocr_res is None or band_pt_bbox is None or getattr(ocr_res, "is_empty", True):
        return ExtractedBandRecord(
            page_index=page_index,
            source_page_index=source_page_index,
            has_rule=has_rule,
        )

    img_w = max(1, int(getattr(ocr_res, "image_width", 0) or 1))
    img_h = max(1, int(getattr(ocr_res, "image_height", 0) or 1))
    sx = float(page_w_pt) / float(img_w)
    sy = float(page_h_pt) / float(img_h)
    zone_w = max(1.0, float(band_pt_bbox[2]) - float(band_pt_bbox[0]))

    raw_frags: list[dict[str, Any]] = []
    sizes: list[float] = []

    for line in getattr(ocr_res, "lines", None) or ():
        ltxt = clean_cjk_fake_spaces(str(getattr(line, "text", "") or "")).strip()
        if not ltxt:
            continue
        words = getattr(line, "words", None) or []
        if len(words) >= 2:
            # Split words across wide horizontal gaps (> 0.15 * zone_w) to preserve left/right!
            sorted_w = sorted(words, key=lambda w: float(w.bbox[0]))
            clusters: list[list[Any]] = [[sorted_w[0]]]
            for w in sorted_w[1:]:
                prev_w = clusters[-1][-1]
                gap_pt = (float(w.bbox[0]) - float(prev_w.bbox[2])) * sx
                if gap_pt > zone_w * 0.15:
                    clusters.append([w])
                else:
                    clusters[-1].append(w)
            for cl in clusters:
                cx0 = min(float(w.bbox[0]) for w in cl) * sx
                cy0 = min(float(w.bbox[1]) for w in cl) * sy
                cx1 = max(float(w.bbox[2]) for w in cl) * sx
                cy1 = max(float(w.bbox[3]) for w in cl) * sy
                ctxt = _join_band_fragments(
                    [(float(w.bbox[0]) * sx, float(w.bbox[2]) * sx, str(w.text or ""), max(6.0, (float(w.bbox[3]) - float(w.bbox[1])) * sy * 0.78)) for w in cl]
                )
                if not ctxt:
                    continue
                fs = round(max(6.0, min(28.0, (cy1 - cy0) * 0.78)), 1)
                sizes.append(fs)
                raw_frags.append({"bbox": (cx0, cy0, cx1, cy1), "text": ctxt, "size_pt": fs})
        else:
            lb = line.bbox
            lx0, ly0, lx1, ly1 = float(lb[0]) * sx, float(lb[1]) * sy, float(lb[2]) * sx, float(lb[3]) * sy
            fs = round(max(6.0, min(28.0, (ly1 - ly0) * 0.78)), 1)
            sizes.append(fs)
            raw_frags.append({"bbox": (lx0, ly0, lx1, ly1), "text": ltxt, "size_pt": fs})

    if not raw_frags:
        return ExtractedBandRecord(
            page_index=page_index,
            source_page_index=source_page_index,
            has_rule=has_rule,
        )

    med_fs = round(float(statistics.median(sizes)), 1) if sizes else 9.0
    raw_frags.sort(key=lambda f: ((f["bbox"][1] + f["bbox"][3]) * 0.5, f["bbox"][0]))
    row_tuples = [(f["bbox"][0], f["bbox"][2], f["text"], f["size_pt"]) for f in raw_frags]
    full_txt, left_txt, right_txt, align = _split_band_row_left_right(row_tuples, band_pt_bbox)

    return ExtractedBandRecord(
        page_index=page_index,
        source_page_index=source_page_index,
        text=full_txt,
        left=left_txt,
        right=right_txt,
        has_rule=has_rule,
        font_size_pt=med_fs,
        alignment=align,
        items=raw_frags,
    )


def _roman_to_int(token: str) -> int | None:
    s = token.strip().upper()
    if not s or not _ZONE_ROMAN_RE.match(s):
        return None
    vals = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
    tot = 0
    prev = 0
    for ch in reversed(s):
        v = vals.get(ch, 0)
        if v < prev:
            tot -= v
        else:
            tot += v
            prev = v
    return tot if 1 <= tot <= 200 else None


def _parse_band_page_num(text: str) -> tuple[str | None, int | None, str]:
    """Parse Arabic/Roman page number from a band slot and return ``(kind, val, templated_text)``."""
    s = (text or "").strip()
    if not s or len(s) > 80:
        return None, None, s

    m = _ZONE_STANDALONE_NUM_RE.match(s)
    if m:
        tok = m.group("num")
        if tok.isdigit():
            return "arabic", int(tok), f"{m.group('pre')}{{PAGE}}{m.group('suf')}".strip()
        rv = _roman_to_int(tok)
        if rv is not None:
            return "roman", rv, f"{m.group('pre')}{{PAGE}}{m.group('suf')}".strip()

    m_lead = _ZONE_COMP_LEAD_RE.match(s)
    if m_lead:
        tok = m_lead.group("num")
        if tok.isdigit():
            return "arabic", int(tok), f"{{PAGE}}{m_lead.group('sep')}{m_lead.group('rest')}".strip()
        rv = _roman_to_int(tok)
        if rv is not None and len(tok) <= 5:
            return "roman", rv, f"{{PAGE}}{m_lead.group('sep')}{m_lead.group('rest')}".strip()

    m_trail = _ZONE_COMP_TRAIL_RE.match(s)
    if m_trail:
        tok = m_trail.group("num")
        if tok.isdigit():
            return "arabic", int(tok), f"{m_trail.group('rest')}{m_trail.group('sep')}{{PAGE}}".strip()
        rv = _roman_to_int(tok)
        if rv is not None and len(tok) <= 5:
            return "roman", rv, f"{m_trail.group('rest')}{m_trail.group('sep')}{{PAGE}}".strip()

    return None, None, s


def _text_similarity_jaccard(a: str, b: str) -> float:
    sa = {c for c in re.sub(r"\s+", "", a).lower() if c.isalnum() or "\u4e00" <= c <= "\u9fff"}
    sb = {c for c in re.sub(r"\s+", "", b).lower() if c.isalnum() or "\u4e00" <= c <= "\u9fff"}
    if not sa and not sb:
        return 1.0
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(len(sa | sb))


def _synthesize_single_band(
    records: Sequence[ExtractedBandRecord],
) -> dict[str, Any]:
    """Merge extracted records for one band (header or footer) into odd/even templates & page num."""
    non_empty = [r for r in records if (r.text or "").strip()]
    if not non_empty:
        return {"has_content": False}

    # Check each slot ('left', 'right', 'text') for incrementing page numbers
    has_pn = False
    pn_start: int | None = None
    templated: dict[int, tuple[str, str, str, str]] = {}  # page_index -> (full, left, right, align)

    for rec in non_empty:
        templated[rec.page_index] = (rec.text, rec.left, rec.right, rec.alignment)

    for slot_name in ("right", "left", "text"):
        parsed_seq: list[tuple[int, str, int, str]] = []
        for rec in sorted(non_empty, key=lambda r: r.page_index):
            if slot_name in ("left", "right") and not (rec.left or rec.right):
                continue
            if slot_name == "text" and (rec.left or rec.right):
                continue
            raw_val = getattr(rec, slot_name, "")
            if not raw_val:
                continue
            kind, val, tmpl = _parse_band_page_num(raw_val)
            if kind is not None and val is not None:
                parsed_seq.append((rec.page_index, kind, val, tmpl))

        is_inc_seq = False
        if len(parsed_seq) >= 2:
            vals = [x[2] for x in parsed_seq]
            inc_pairs = sum(1 for i in range(1, len(vals)) if vals[i] > vals[i - 1])
            if len(set(vals)) >= 2 and inc_pairs >= max(1, (len(vals) - 1) // 2):
                is_inc_seq = True
        elif len(non_empty) == 1 and len(parsed_seq) == 1:
            # Single-page PDF with standalone page number token
            raw_slot = getattr(non_empty[0], slot_name, "")
            if _ZONE_STANDALONE_NUM_RE.match(raw_slot.strip()):
                is_inc_seq = True

        if is_inc_seq:
            has_pn = True
            p0, _, v0, _ = parsed_seq[0]
            pn_start = max(1, v0 - p0)
            by_p = {p: tmpl for p, _, _, tmpl in parsed_seq}
            for rec in non_empty:
                if rec.page_index not in by_p:
                    continue
                tmpl = by_p[rec.page_index]
                cur_full, cur_l, cur_r, cur_a = templated[rec.page_index]
                if slot_name == "left":
                    cur_l = tmpl
                    cur_full = f"{cur_l}\t{cur_r}" if cur_r else cur_l
                elif slot_name == "right":
                    cur_r = tmpl
                    cur_full = f"{cur_l}\t{cur_r}" if cur_l else cur_r
                else:
                    cur_full = tmpl
                templated[rec.page_index] = (cur_full, cur_l, cur_r, cur_a)
            break

    start_base = pn_start if pn_start is not None else 1
    odd_items: list[tuple[str, str, str, str]] = []
    even_items: list[tuple[str, str, str, str]] = []
    for rec in non_empty:
        tup = templated[rec.page_index]
        word_pnum = start_base + rec.page_index
        if word_pnum % 2 == 1:
            odd_items.append(tup)
        else:
            even_items.append(tup)

    def _most_common_tup(items: list[tuple[str, str, str, str]]) -> tuple[str, str, str, str]:
        if not items:
            return ("", "", "", "center")
        return Counter(items).most_common(1)[0][0]

    odd_best = _most_common_tup(odd_items)
    even_best = _most_common_tup(even_items)

    if not odd_items and even_items:
        odd_best = even_best
    if not even_items and odd_items:
        even_best = odd_best

    odd_even_diff = False
    if odd_items and even_items:
        o_txt = re.sub(r"\s+", " ", odd_best[0]).strip()
        e_txt = re.sub(r"\s+", " ", even_best[0]).strip()
        swapped_tabs = bool(
            (odd_best[1] or odd_best[2])
            and (even_best[1] or even_best[2])
            and (
                _text_similarity_jaccard(odd_best[1], even_best[1]) < 0.78
                or _text_similarity_jaccard(odd_best[2], even_best[2]) < 0.78
            )
        )
        if o_txt != e_txt and (_text_similarity_jaccard(o_txt, e_txt) < 0.78 or swapped_tabs):
            odd_even_diff = True

    has_rule = any(r.has_rule for r in non_empty)
    return {
        "has_content": True,
        "odd": odd_best,
        "even": even_best,
        "odd_even_different": odd_even_diff,
        "has_page_number": has_pn,
        "page_num_start": pn_start,
        "has_rule": has_rule,
    }


def synthesize_header_footer_spec(
    header_records: Sequence[ExtractedBandRecord],
    footer_records: Sequence[ExtractedBandRecord],
    *,
    has_header_policy: bool,
    has_footer_policy: bool,
    first_page_has_header: bool = True,
) -> HeaderFooterSpec:
    """Merge per-page extracted header/footer records into ``HeaderFooterSpec``."""
    spec = HeaderFooterSpec()
    hdr_info = _synthesize_single_band(header_records) if has_header_policy else {"has_content": False}
    ftr_info = _synthesize_single_band(footer_records) if has_footer_policy else {"has_content": False}

    if hdr_info.get("has_content"):
        o_txt, o_l, o_r, o_align = hdr_info["odd"]
        e_txt, e_l, e_r, _ = hdr_info["even"]
        spec.has_header = True
        spec.header_text = o_txt
        spec.header_left = o_l
        spec.header_right = o_r
        spec.header_alignment = o_align
        spec.has_header_rule = bool(hdr_info.get("has_rule", False))
        if hdr_info.get("odd_even_different"):
            spec.odd_even_different = True
            spec.even_header_text = e_txt
            spec.even_header_left = e_l
            spec.even_header_right = e_r
        if hdr_info.get("has_page_number"):
            spec.has_page_number = True
            spec.page_number_in_header = True
            if hdr_info.get("page_num_start") is not None:
                spec.page_num_start = int(hdr_info["page_num_start"])
        if not first_page_has_header:
            spec.different_first_page = True

    if ftr_info.get("has_content"):
        o_txt, o_l, o_r, o_align = ftr_info["odd"]
        e_txt, e_l, e_r, _ = ftr_info["even"]
        spec.has_footer = True
        spec.footer_text = o_txt
        spec.footer_left = o_l
        spec.footer_right = o_r
        spec.footer_alignment = o_align
        if ftr_info.get("odd_even_different"):
            spec.odd_even_different = True
            spec.even_footer_text = e_txt
            spec.even_footer_left = e_l
            spec.even_footer_right = e_r
        if ftr_info.get("has_page_number"):
            spec.has_page_number = True
            spec.page_number_in_footer = True
            if ftr_info.get("page_num_start") is not None and spec.page_num_start is None:
                spec.page_num_start = int(ftr_info["page_num_start"])

    # If odd_even_different was set by one band, ensure the other band also mirrors into even_*
    if spec.odd_even_different:
        if spec.has_header and not spec.even_header_text:
            spec.even_header_text = spec.header_text
            spec.even_header_left = spec.header_left
            spec.even_header_right = spec.header_right
        if spec.has_footer and not spec.even_footer_text:
            spec.even_footer_text = spec.footer_text
            spec.even_footer_left = spec.footer_left
            spec.even_footer_right = spec.footer_right

    return spec
