"""Three-layer PDF content stream, ExtGState, and XObject watermark stripper."""

from __future__ import annotations

from collections import Counter, defaultdict

import logging

import math

import re

import threading

from typing import Any, Sequence

import pymupdf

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
        has_low_alpha_gs = any(a <= _WM_ALPHA_THRESHOLD for a in ext_alphas.values())
        page_transform = page.transformation_matrix

        if page_wm_bboxes or page_wm_texts or has_low_alpha_gs:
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
                x_alphas = _parse_extgstate_alphas(doc, xref) or ext_alphas
                x_has_low_alpha = any(a <= _WM_ALPHA_THRESHOLD for a in x_alphas.values())
                if not (page_wm_bboxes or page_wm_texts or x_has_low_alpha):
                    continue
                xstream = doc.xref_stream(xref) or b""
                if b"BT" not in xstream:
                    continue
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
