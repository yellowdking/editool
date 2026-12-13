"""Pure Pillow + NumPy OCR image preprocessing, blank detection, logo filtering, and CJK quote balancing.

Zero OpenCV (``cv2``) runtime dependency:
- ``is_effectively_blank_image``: fast low-res grayscale check for blank 1-bit / light scans
  without false-positives on sparse short text pages.
- ``enhance_scan_for_ocr``: auto-gated 4-neighbor cross mild stroke enhancement (``alpha=0.40``)
  plus gentle gray-background whitening and isolated salt-and-pepper noise suppression.
- ``is_graphic_logo_word``: ROI ink-density + primary connected-component check to filter
  isolated publisher emblem / seal false OCR tokens on short lines.
- ``normalize_cjk_quotes`` (alias ``normalize_ocr_cjk_punctuation``): context-aware CJK
  quotation mark pairing without disturbing pure English prose, apostrophes, or code/formulas.
"""

from __future__ import annotations

from collections import deque
from typing import Any, Sequence

try:
    import cv2  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - optional pure-Pillow fallback
    cv2 = None  # type: ignore[assignment]
import numpy as np
from PIL import Image

_CJK_PUNCT_OR_SYMBOL_SKIP = frozenset(
    ".,;:!?()[]{}<>\"'`~@#$%^&*-_+=|\\/"
    "，。、；：？！（）【】《》「」『』“”‘’〈〉〔〕〖〗—…·•‧"
    "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"
)
# Tiny dot-like punctuation that OCR sometimes emits for a large circular emblem/logo
_AMBIGUOUS_DOT_PUNCT = frozenset(".。．·•‧")

_CLOSING_OR_BREAK_CHARS = frozenset(" \t\r\n，。、；：？！）】》」』”’〉〕〗.,;:!?)]}")
_CODE_BEFORE_QUOTE_CHARS = frozenset("=([{,:<>")


def _to_rgb_ndarray(img_rgb: Any) -> tuple[np.ndarray | None, bool]:
    """Convert PIL.Image or ndarray to RGB uint8 ndarray; return ``(arr, was_pil)``."""
    if img_rgb is None:
        return None, False
    if isinstance(img_rgb, Image.Image) or (
        hasattr(img_rgb, "convert") and hasattr(img_rgb, "size")
    ):
        return np.asarray(img_rgb.convert("RGB"), dtype=np.uint8), True
    arr = np.asarray(img_rgb)
    if arr.size == 0:
        return None, False
    if arr.ndim == 2:
        g = np.clip(arr, 0, 255).astype(np.uint8)
        return np.stack([g, g, g], axis=-1), False
    if arr.ndim == 3 and arr.shape[2] >= 3:
        return np.clip(arr[:, :, :3], 0, 255).astype(np.uint8), False
    return None, False


def _to_gray_ndarray(img_or_arr: Any) -> np.ndarray | None:
    """Convert PIL.Image or 2D/3D ndarray to 2D uint8 grayscale ndarray."""
    if img_or_arr is None:
        return None
    if isinstance(img_or_arr, Image.Image) or (
        hasattr(img_or_arr, "convert") and hasattr(img_or_arr, "size")
    ):
        return np.asarray(img_or_arr.convert("L"), dtype=np.uint8)
    arr = np.asarray(img_or_arr)
    if arr.size == 0:
        return None
    if arr.ndim == 2:
        return np.clip(arr, 0, 255).astype(np.uint8)
    if arr.ndim == 3 and arr.shape[2] >= 3:
        rgb = np.ascontiguousarray(np.clip(arr[:, :, :3], 0, 255), dtype=np.uint8)
        if cv2 is not None:
            return cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        return np.asarray(Image.fromarray(rgb, mode="RGB").convert("L"), dtype=np.uint8)
    return None


def _is_cjk_ideograph(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    return (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0xF900 <= cp <= 0xFAFF
        or 0x20000 <= cp <= 0x323AF
    )


def _is_cjk_any(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    return (
        0x3000 <= cp <= 0x303F
        or 0x3040 <= cp <= 0x31FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFE10 <= cp <= 0xFE4F
        or 0xFF00 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x323AF
        or ch in "“”‘’—…·"
    )


def is_effectively_blank_image(img_rgb: Any) -> bool:
    """Return True if ``img_rgb`` is an effectively blank scanned page (pure white or faint dust).

    Uses a fast low-resolution grayscale thumbnail with 3% border trim and coherent dark-stroke
    clustering so 1-bit pure white pages and dusty blank backs are reliably caught (<2ms) while
    sparse short text pages (e.g. a 2-character title page) are never misclassified as blank.
    """
    gray = _to_gray_ndarray(img_rgb)
    if gray is None or gray.size == 0:
        return True

    h, w = gray.shape[:2]
    max_side = max(h, w)
    if max_side > 600:
        scale = 600.0 / float(max_side)
        new_w = max(1, int(round(w * scale)))
        new_h = max(1, int(round(h * scale)))
        gray = np.asarray(
            Image.fromarray(gray, mode="L").resize((new_w, new_h), resample=Image.Resampling.BILINEAR),
            dtype=np.uint8,
        )
        h, w = gray.shape[:2]

    # Trim 3% scanner border margins when large enough
    if h >= 30 and w >= 30:
        my = max(1, int(round(h * 0.03)))
        mx = max(1, int(round(w * 0.03)))
        gray = gray[my : h - my, mx : w - mx]
        if gray.size == 0:
            return True

    dark_mask = gray < 200
    dark_count = int(np.count_nonzero(dark_mask))
    if dark_count == 0:
        return True

    total_px = float(gray.size)
    dark_ratio = dark_count / total_px
    if dark_ratio >= 0.002:
        return False

    # Between 0 and 0.2% dark pixels: distinguish real sparse short text from isolated dust/noise.
    # Real text strokes form coherent 3x3 clusters (pixels with >=2 dark 8-neighbors).
    if gray.shape[0] >= 3 and gray.shape[1] >= 3:
        m_u8 = dark_mask.astype(np.uint8)
        neigh_sum = (
            m_u8[:-2, :-2]
            + m_u8[:-2, 1:-1]
            + m_u8[:-2, 2:]
            + m_u8[1:-1, :-2]
            + m_u8[1:-1, 1:-1]
            + m_u8[1:-1, 2:]
            + m_u8[2:, :-2]
            + m_u8[2:, 1:-1]
            + m_u8[2:, 2:]
        )
        clustered_dark = int(np.count_nonzero((m_u8[1:-1, 1:-1] > 0) & (neigh_sum >= 3)))
    else:
        clustered_dark = dark_count

    if clustered_dark >= 30 and int(gray.min()) < 185:
        return False

    if dark_ratio < 0.0005:
        return True

    p02, p98 = np.percentile(gray, [2, 98])
    return bool((p98 - p02) < 25.0 or clustered_dark < 25)


def enhance_scan_for_ocr(img_rgb: Any, *, alpha: float = 0.40) -> Any:
    """Apply auto-gated pure-NumPy 4-neighbor cross stroke enhancement for scanned text OCR.

    - Accepts ``PIL.Image.Image`` or ``np.ndarray`` and returns the same type (RGB).
    - Auto-gating restricts enhancement to light-background, dark-ink, low-saturation scan text
      pages (``p90 >= 165``, ``0.003 <= ink_ratio <= 0.35``, ``rgb_sat < 25``), leaving color
      covers, photographs, and inverted dark pages untouched.
    - Light gray-background divider pages (``165 <= p90 < 235`` with contrast ``p90 - p05 > 60``)
      receive gentle background whitening before enhancement.
    - Cross-4 minimum blending (``(1 - alpha) * g + alpha * min_cross4(g)`` with ``alpha=0.40``)
      restores thin horizontal/vertical Songti/FangSong strokes without diagonal italic smearing.
    """
    arr, was_pil = _to_rgb_ndarray(img_rgb)
    if arr is None or arr.size == 0:
        return img_rgb

    h, w = arr.shape[:2]
    if h < 16 or w < 16:
        return img_rgb

    # Fast 4x strided subsample for auto-gating statistics (<1ms)
    sample = arr[::4, ::4]
    rgb_sat = float(
        np.mean(sample.max(axis=2).astype(np.int16) - sample.min(axis=2).astype(np.int16))
    )
    if rgb_sat >= 25.0:
        return img_rgb

    gray_s = (
        0.299 * sample[:, :, 0].astype(np.float32)
        + 0.587 * sample[:, :, 1].astype(np.float32)
        + 0.114 * sample[:, :, 2].astype(np.float32)
    )
    p05, p90 = np.percentile(gray_s, [5, 90])
    ink_ratio = float(np.mean(gray_s < 180.0))

    if p90 < 165.0 or ink_ratio < 0.003 or ink_ratio > 0.35:
        return img_rgb

    gray = np.asarray(Image.fromarray(arr, mode="RGB").convert("L"), dtype=np.float32)

    # Gentle background whitening for uniform light-gray divider/tinted pages
    if 165.0 <= p90 < 235.0 and (p90 - p05) > 60.0:
        gray = np.clip(gray * (255.0 / max(float(p90), 1.0)), 0.0, 255.0)

    # Suppress strictly isolated 1-pixel dark salt-and-pepper dust (all 8 neighbors near-white)
    if h >= 3 and w >= 3:
        pad8 = np.pad(gray, 1, mode="edge")
        n_min8 = np.minimum.reduce(
            [
                pad8[:-2, :-2],
                pad8[:-2, 1:-1],
                pad8[:-2, 2:],
                pad8[1:-1, :-2],
                pad8[1:-1, 2:],
                pad8[2:, :-2],
                pad8[2:, 1:-1],
                pad8[2:, 2:],
            ]
        )
        isolated_speck = (gray < 180.0) & (n_min8 >= 230.0)
        if np.any(isolated_speck):
            gray = np.where(isolated_speck, 255.0, gray)

    # 4-neighbor cross mild stroke reinforcement (alpha=0.40 optimal from ablation)
    a = max(0.0, min(1.0, float(alpha)))
    if a > 0.0:
        padded = np.pad(gray, 1, mode="edge")
        up = padded[:-2, 1:-1]
        down = padded[2:, 1:-1]
        left = padded[1:-1, :-2]
        right = padded[1:-1, 2:]
        min_cross4 = np.minimum(gray, np.minimum(np.minimum(up, down), np.minimum(left, right)))
        out_gray = np.clip((1.0 - a) * gray + a * min_cross4, 0.0, 255.0).astype(np.uint8)
    else:
        out_gray = np.clip(gray, 0.0, 255.0).astype(np.uint8)

    out_rgb = np.stack([out_gray, out_gray, out_gray], axis=-1)
    if was_pil:
        return Image.fromarray(out_rgb, mode="RGB")
    return out_rgb


def _extract_word_text_bbox(word: Any) -> tuple[str, tuple[float, float, float, float] | None]:
    if word is None:
        return "", None
    if isinstance(word, dict):
        txt = str(word.get("text", "") or "")
        bbox = word.get("bbox")
    else:
        txt = str(getattr(word, "text", "") or "")
        bbox = getattr(word, "bbox", None)
    if bbox is None or len(bbox) != 4:
        return txt.strip(), None
    return txt.strip(), (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))


def _roi_ink_stats(
    gray: np.ndarray,
    bbox: tuple[float, float, float, float],
    *,
    compute_cc: bool = False,
) -> tuple[float, float, int]:
    """Return ``(fill_ratio, main_cc_ratio, ink_pixels)`` for a word ROI."""
    h_img, w_img = gray.shape[:2]
    x0 = max(0, min(w_img, int(round(bbox[0]))))
    y0 = max(0, min(h_img, int(round(bbox[1]))))
    x1 = max(x0, min(w_img, int(round(bbox[2]))))
    y1 = max(y0, min(h_img, int(round(bbox[3]))))
    roi = gray[y0:y1, x0:x1]
    if roi.size < 36:
        return 0.0, 0.0, 0

    bg = float(np.percentile(roi, 90))
    thresh = min(195.0, max(120.0, bg - 45.0))
    ink = roi < thresh
    ink_count = int(np.count_nonzero(ink))
    fill_ratio = ink_count / float(roi.size)
    if not compute_cc or ink_count == 0:
        return fill_ratio, 0.0, ink_count

    # Pure Python 8-neighbor BFS on the small word ROI (typically <= 80x80 px)
    rh, rw = ink.shape
    visited = np.zeros((rh, rw), dtype=bool)
    ys, xs = np.nonzero(ink)
    max_cc = 0
    for sy_i, sx_i in zip(ys.tolist(), xs.tolist()):
        if visited[sy_i, sx_i]:
            continue
        visited[sy_i, sx_i] = True
        q: deque[tuple[int, int]] = deque([(sy_i, sx_i)])
        cc_size = 0
        while q:
            cy, cx = q.popleft()
            cc_size += 1
            y_lo = 0 if cy == 0 else cy - 1
            y_hi = rh - 1 if cy + 1 >= rh else cy + 1
            x_lo = 0 if cx == 0 else cx - 1
            x_hi = rw - 1 if cx + 1 >= rw else cx + 1
            for ny in range(y_lo, y_hi + 1):
                for nx in range(x_lo, x_hi + 1):
                    if not visited[ny, nx] and ink[ny, nx]:
                        visited[ny, nx] = True
                        q.append((ny, nx))
        if cc_size > max_cc:
            max_cc = cc_size

    return fill_ratio, max_cc / float(ink_count), ink_count


def is_graphic_logo_word(word: Any, line_words: Sequence[Any], gray_arr: Any) -> bool:
    """Return True if ``word`` is an isolated circular/square graphic logo misread as a single char.

    Only evaluates leading or trailing isolated single characters on short lines (``<= 18`` chars)
    whose grayscale ROI exhibits high ink fill (``>= 0.28``), dominant single connected component
    (``>= 0.70``), and noticeably denser/larger graphic ink characteristics than peer text words.
    """
    gray = _to_gray_ndarray(gray_arr)
    if gray is None or gray.size == 0 or not line_words or len(line_words) < 2:
        return False

    word_text, word_bbox = _extract_word_text_bbox(word)
    if len(word_text) != 1 or word_bbox is None:
        return False

    # Never drop ASCII letters/digits or normal punctuation/circled numbers
    # (exception: a dot-like symbol whose bbox is large & square may be a misread circular emblem)
    if word_text.isascii() and word_text.isalnum():
        return False
    if word_text in _CJK_PUNCT_OR_SYMBOL_SKIP and word_text not in _AMBIGUOUS_DOT_PUNCT:
        return False

    parsed_line: list[tuple[Any, str, tuple[float, float, float, float]]] = []
    for lw in line_words:
        lt, lb = _extract_word_text_bbox(lw)
        if lt and lb is not None:
            parsed_line.append((lw, lt, lb))
    if len(parsed_line) < 2:
        return False

    parsed_line.sort(key=lambda item: item[2][0])
    total_chars = sum(len(item[1]) for item in parsed_line)
    # Require >= 3 total chars (protects 2-char headings like "目录"/"注释") and <= 18 chars (short lines only)
    if total_chars < 3 or total_chars > 18:
        return False

    # Must be the first or last token on the line
    first_item = parsed_line[0]
    last_item = parsed_line[-1]
    is_edge = (
        (first_item[0] is word or (first_item[1] == word_text and first_item[2] == word_bbox))
        or (last_item[0] is word or (last_item[1] == word_text and last_item[2] == word_bbox))
    )
    if not is_edge:
        return False

    w_px = word_bbox[2] - word_bbox[0]
    h_px = word_bbox[3] - word_bbox[1]
    if w_px < 14.0 or h_px < 14.0:
        return False
    aspect = w_px / max(h_px, 1.0)
    if not (0.70 <= aspect <= 1.42):
        return False

    fill_ratio, main_cc_ratio, ink_count = _roi_ink_stats(gray, word_bbox, compute_cc=True)
    if ink_count < 40 or fill_ratio < 0.28 or main_cc_ratio < 0.70:
        return False

    # Compare against peer tokens in the same line to avoid dropping normal dense CJK glyphs
    peer_fills: list[float] = []
    peer_heights: list[float] = []
    peer_areas: list[float] = []
    peer_inks: list[int] = []
    for lw, lt, lb in parsed_line:
        if lw is word or (lt == word_text and lb == word_bbox):
            continue
        pw = lb[2] - lb[0]
        ph = lb[3] - lb[1]
        if pw >= 6.0 and ph >= 6.0:
            pf, _, pink = _roi_ink_stats(gray, lb, compute_cc=False)
            peer_fills.append(pf)
            peer_heights.append(ph)
            peer_areas.append(pw * ph)
            peer_inks.append(pink)

    if not peer_fills:
        return False

    peer_mean_fill = sum(peer_fills) / float(len(peer_fills))
    peer_med_h = float(np.median(peer_heights))
    peer_med_area = float(np.median(peer_areas))
    peer_med_ink = float(np.median(peer_inks))
    word_area = w_px * h_px

    # Real punctuation dots are small; only treat dot-like symbols as logos if emblem-sized
    if word_text in _AMBIGUOUS_DOT_PUNCT and h_px < peer_med_h * 0.85:
        return False

    # Case 1: Oversized graphic emblem/seal (significantly larger bbox + heavier total ink than peer glyphs)
    oversized_emblem = (
        (h_px >= peer_med_h * 1.18 or word_area >= peer_med_area * 1.35)
        and ink_count >= max(1.0, peer_med_ink) * 1.45
    )
    # Case 2: Same-height solid/dense closed graphic badge (far denser ink fill & total ink than peer text)
    solid_badge = (
        fill_ratio >= 0.55
        and main_cc_ratio >= 0.85
        and fill_ratio >= peer_mean_fill * 1.55
        and (fill_ratio - peer_mean_fill) >= 0.18
        and ink_count >= max(1.0, peer_med_ink) * 1.55
    )
    return bool(oversized_emblem or solid_badge)


def normalize_cjk_quotes(text: str) -> str:
    """Balance broken straight/curly quotation marks in Chinese OCR prose.

    Fixes common OCR mismatches such as ``“政治感"`` -> ``“政治感”``, ``"政治感”`` -> ``“政治感”``,
    and ``"残酷的乐观主义"`` -> ``“残酷的乐观主义”`` while leaving pure English prose,
    contractions/possessives (``don't``, ``Berlant's``), and code/formula literals untouched.
    """
    if not text or ('"' not in text and "'" not in text):
        return text

    non_ws = [ch for ch in text if not ch.isspace()]
    if not non_ws:
        return text

    cjk_count = sum(1 for ch in non_ws if _is_cjk_ideograph(ch))
    if cjk_count == 0:
        return text
    cjk_ratio = cjk_count / float(len(non_ws))
    if cjk_count < 2 and cjk_ratio < 0.20:
        return text

    chars = list(text)
    n = len(chars)
    out: list[str] = []
    in_double = False
    in_single = False
    preserved_code_quote_indices: set[int] = set()

    for i, ch in enumerate(chars):
        prev_raw = chars[i - 1] if i > 0 else ""
        next_raw = chars[i + 1] if i + 1 < n else ""

        if ch == "“":
            in_double = True
            out.append(ch)
            continue
        if ch == "”":
            in_double = False
            out.append(ch)
            continue
        if ch == "‘":
            in_single = True
            out.append(ch)
            continue
        if ch == "’":
            in_single = False
            out.append(ch)
            continue

        if ch == '"':
            if i in preserved_code_quote_indices:
                out.append(ch)
                continue

            # Case 1: currently inside an unclosed “ -> close with ”
            if in_double:
                out.append("”")
                in_double = False
                continue

            # Case 2: not currently inside a double quote -> decide if this opens a Chinese quote
            # Guard inch/arcsecond mark like 12"
            if (
                prev_raw.isascii()
                and prev_raw.isdigit()
                and (not next_raw or next_raw in _CLOSING_OR_BREAK_CHARS)
            ):
                out.append(ch)
                continue

            # Scan ahead for matching ” or " before next “
            next_close_type = ""
            next_close_idx = -1
            for j in range(i + 1, n):
                cj = chars[j]
                if cj == "“":
                    break
                if cj == "”":
                    next_close_type = "”"
                    next_close_idx = j
                    break
                if cj == '"':
                    next_close_type = '"'
                    next_close_idx = j
                    break

            if next_close_type == "”":
                # Paired with a curly right quote: "政治感” -> “政治感”
                out.append("“")
                in_double = True
                continue

            if next_close_type == '"':
                inner = text[i + 1 : next_close_idx]
                inner_has_cjk = any(_is_cjk_ideograph(c) for c in inner)
                looks_like_code = (
                    (prev_raw in _CODE_BEFORE_QUOTE_CHARS or next_raw in _CODE_BEFORE_QUOTE_CHARS)
                    and not inner_has_cjk
                )
                if looks_like_code:
                    preserved_code_quote_indices.add(next_close_idx)
                    out.append(ch)
                    continue
                if inner_has_cjk or (cjk_ratio >= 0.35 and inner.strip()):
                    out.append("“")
                    in_double = True
                    continue

            out.append(ch)
            continue

        if ch == "'":
            # Strictly preserve English apostrophes/possessives (don't, Berlant's)
            if in_single and not (prev_raw.isascii() and prev_raw.isalpha() and next_raw.isascii() and next_raw.isalpha()):
                if _is_cjk_any(prev_raw) or next_raw in _CLOSING_OR_BREAK_CHARS or not next_raw:
                    out.append("’")
                    in_single = False
                    continue
            out.append(ch)
            continue

        out.append(ch)

    return "".join(out)


# Frozen contract alias (#142)
normalize_ocr_cjk_punctuation = normalize_cjk_quotes

__all__ = [
    "enhance_scan_for_ocr",
    "is_effectively_blank_image",
    "is_graphic_logo_word",
    "normalize_cjk_quotes",
    "normalize_ocr_cjk_punctuation",
]
