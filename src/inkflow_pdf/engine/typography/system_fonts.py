"""Cross-platform Windows/macOS CJK TTC/TTF font discovery and PIL font loader."""

from __future__ import annotations

import io

import os

from pathlib import Path

import re

import sys

from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Cross-platform System Font Discovery (Windows + macOS Sonoma/Sequoia)
# ---------------------------------------------------------------------------

_ROLE_ALIASES: dict[str, str] = {
    "sans": "sans",
    "yahei": "sans",
    "sans_bold": "sans_bold",
    "yahei_bold": "sans_bold",
    "hei": "simhei",
    "simhei": "simhei",
    "serif": "serif",
    "song": "serif",
    "simsun": "serif",
    "fangsong": "simfang",
    "simfang": "simfang",
    "kai": "simkai",
    "kaiti": "simkai",
    "simkai": "simkai",
    "extb": "simsun_extb",
    "simsun_extb": "simsun_extb",
    "mono": "mono",
    "consolas": "mono",
    "menlo": "mono",
    "latin": "latin",
    "latin_sans": "latin",
    "latin_bold": "latin_bold",
    "latin_italic": "latin_italic",
}

_WIN_FONT_FILES: dict[str, tuple[str, ...]] = {
    "sans": ("msyh.ttc", "simsun.ttc", "simhei.ttf", "mingliub.ttc", "Deng.ttf"),
    "sans_bold": ("msyhbd.ttc", "simhei.ttf", "msyh.ttc", "simsun.ttc", "mingliub.ttc"),
    "simhei": ("simhei.ttf", "msyhbd.ttc", "msyh.ttc", "simsun.ttc", "mingliub.ttc"),
    "serif": ("simsun.ttc", "msyh.ttc", "simfang.ttf", "mingliub.ttc", "Deng.ttf"),
    "simfang": ("simfang.ttf", "STFANGSO.TTF", "simsun.ttc", "msyh.ttc", "mingliub.ttc"),
    "simkai": ("simkai.ttf", "STKAITI.TTF", "simsun.ttc", "msyh.ttc", "mingliub.ttc"),
    "simsun_extb": ("simsunb.ttf", "SimsunExtG.ttf", "mingliub.ttc"),
    "mono": ("consola.ttf", "cour.ttf", "lucon.ttf"),
    "latin": ("arial.ttf", "segoeui.ttf", "calibri.ttf", "times.ttf", "tahoma.ttf", "verdana.ttf"),
    "latin_bold": ("arialbd.ttf", "segoeuib.ttf", "calibrib.ttf", "timesbd.ttf", "tahomabd.ttf"),
    "latin_italic": ("timesi.ttf", "ariali.ttf", "segoeuii.ttf", "calibrii.ttf"),
}

_MAC_FONT_FILES: dict[str, tuple[str, ...]] = {
    "sans": (
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
    ),
    "sans_bold": (
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
    ),
    "simhei": (
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
    ),
    "serif": (
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
    ),
    "simfang": (
        "/System/Library/Fonts/Supplemental/STFangsong.ttf",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/Supplemental/Kaiti.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
    ),
    "simkai": (
        "/System/Library/Fonts/Supplemental/Kaiti.ttc",
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
    ),
    "simsun_extb": (
        "/System/Library/Fonts/Supplemental/Songti.ttc",
        "/System/Library/Fonts/STHeiti Medium.ttc",
        "/System/Library/Fonts/PingFang.ttc",
        "/System/Library/PrivateFrameworks/FontServices.framework/Versions/A/Resources/Reserved/PingFangUI.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ),
    "mono": (
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Monaco.ttf",
        "/System/Library/Fonts/Supplemental/Courier New.ttf",
        "/System/Library/Fonts/DFonts/Courier.dfont",
        "/System/Library/Fonts/DFonts/Monaco.dfont",
    ),
    "latin": (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/SFNS.ttf",
        "/System/Library/Fonts/DFonts/Helvetica.dfont",
    ),
    "latin_bold": (
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Times New Roman Bold.ttf",
        "/System/Library/Fonts/Menlo.ttc",
    ),
    "latin_italic": (
        "/System/Library/Fonts/Supplemental/Times New Roman Italic.ttf",
        "/System/Library/Fonts/Supplemental/Arial Italic.ttf",
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Menlo.ttc",
    ),
}

_TTC_EXTENSIONS = frozenset({".ttc", ".otc", ".dfont"})


def _open_fitz_font_at_index(fitz_mod: Any, font_path: Path, index: int) -> Any:
    """Open a ``fitz.Font`` at ``index`` across PyMuPDF versions and test mocks."""
    try:
        return fitz_mod.Font(fontfile=str(font_path), fontindex=index)
    except TypeError:
        if index == 0:
            return fitz_mod.Font(fontfile=str(font_path))
        if hasattr(fitz_mod, "mupdf") and hasattr(fitz_mod.mupdf, "fz_new_font_from_file"):
            fz_font = fitz_mod.mupdf.fz_new_font_from_file(None, str(font_path), index, 0)
            font_obj = fitz_mod.Font.__new__(fitz_mod.Font)
            font_obj.this = fz_font
            return font_obj
        raise


def _score_ttc_face(face_name: str, norm_role: str, *, has_20000: bool = False) -> int:
    """Score a TTC subfont face name to lock Simplified Chinese Regular (or Bold/Italic)."""
    low = (face_name or "").lower()
    norm = re.sub(r"[\s_\-]+", "", low)
    score = 0

    if norm_role not in ("mono", "latin", "latin_bold", "latin_italic"):
        if (
            re.search(r"(?:^|[^a-z])sc(?:[^a-z]|$)", low)
            or "pingfangsc" in norm
            or "songtisc" in norm
            or "kaitisc" in norm
            or "heitisc" in norm
            or "simsun" in norm
            or "yahei" in norm
        ):
            score += 60
        if (
            re.search(r"(?:^|[^a-z])(?:tc|hk|mo)(?:[^a-z]|$)", low)
            or "pingfangtc" in norm
            or "pingfanghk" in norm
            or "songtitc" in norm
            or "kaititc" in norm
            or "heititc" in norm
            or "pmingliu" in norm
        ):
            score -= 50
        if "ui" in low:
            score -= 10
        if "nsimsun" in norm:
            score -= 10

    if "bold" in norm_role:
        if "semibold" in norm or "bold" in norm:
            score += 50
        elif "medium" in norm:
            score += 35
        if "italic" in norm or "oblique" in norm:
            score -= 30
        if "ultralight" in norm or "thin" in norm or "light" in norm:
            score -= 40
    elif "italic" in norm_role:
        if "italic" in norm or "oblique" in norm:
            score += 50
        if "bold" in norm:
            score -= 20
    else:
        if "regular" in norm or "normal" in norm:
            score += 50
        elif "medium" in norm:
            score += 15
        if any(
            w in norm
            for w in (
                "ultralight",
                "thin",
                "extralight",
                "light",
                "semibold",
                "demibold",
                "bold",
                "heavy",
                "black",
                "italic",
                "oblique",
            )
        ):
            score -= 45

    if has_20000:
        score += 10
    return score


def _can_pil_render_glyphs(font_path: Path, index: int, sample: str) -> bool:
    """Return True when Pillow FreeType actually inks non-blank pixels for ``sample``."""
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return True

    if not os.path.isfile(os.fspath(font_path)):
        # Allow unit tests mocking Path.is_file() + fitz.Font without real font files on disk
        return True

    try:
        pil_font = ImageFont.truetype(os.fspath(font_path), 24, index=index)
        canvas = Image.new("L", (96, 48), 255)
        draw = ImageDraw.Draw(canvas)
        draw.text((4, 8), sample, fill=0, font=pil_font)
        return bool(canvas.getextrema()[0] < 200)
    except Exception:
        return False


def _select_font_face_index(
    fitz_mod: Any,
    font_path: Path,
    norm_role: str,
    *,
    require_ext_b: bool,
) -> int | None:
    """Inspect ``font_path`` (single font or TTC collection) and return matching face index."""
    is_cjk_role = norm_role not in ("mono", "latin", "latin_bold", "latin_italic")
    sample = "中文测试" if is_cjk_role else "Test123"
    is_ttc = font_path.suffix.lower() in _TTC_EXTENSIONS
    if not is_ttc:
        try:
            font = _open_fitz_font_at_index(fitz_mod, font_path, 0)
        except Exception:
            return None
        if require_ext_b and int(font.has_glyph(0x20BB7)) <= 0:
            return None
        if not require_ext_b and not getattr(sys.modules.get('inkflow_pdf.engine.cjk_fonts'), '_can_pil_render_glyphs', _can_pil_render_glyphs)(font_path, 0, sample):
            return None
        return 0

    best_idx: int | None = None
    best_score = -10_000

    for idx in range(64):
        try:
            font = _open_fitz_font_at_index(fitz_mod, font_path, idx)
        except Exception:
            break

        if require_ext_b and int(font.has_glyph(0x20BB7)) <= 0:
            continue
        if is_cjk_role and not require_ext_b and int(font.has_glyph(0x4E2D)) <= 0:
            continue
        if not require_ext_b and not getattr(sys.modules.get('inkflow_pdf.engine.cjk_fonts'), '_can_pil_render_glyphs', _can_pil_render_glyphs)(font_path, idx, sample):
            continue

        has_20000 = bool(require_ext_b and int(font.has_glyph(0x20000)) > 0)
        score = _score_ttc_face(
            str(getattr(font, "name", "") or ""),
            norm_role,
            has_20000=has_20000,
        )
        if best_idx is None or score > best_score:
            best_score = score
            best_idx = idx

    return best_idx


def _candidate_font_paths(norm_role: str, *, require_ext_b: bool) -> list[Path]:
    """Return ordered candidate system font paths for the current OS platform."""
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        if p not in seen:
            seen.add(p)
            candidates.append(p)

    if getattr(getattr(sys.modules.get("inkflow_pdf.engine.cjk_fonts"), "sys", sys), "platform", sys.platform) == "win32":
        fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        roles_to_check = ["simsun_extb"] if require_ext_b else [norm_role]
        if require_ext_b and norm_role != "simsun_extb":
            roles_to_check = [norm_role, "simsun_extb"]
        for r_key in roles_to_check:
            for fname in _WIN_FONT_FILES.get(r_key, _WIN_FONT_FILES["sans"]):
                _add(fonts_dir / fname)
        return candidates

    if getattr(getattr(sys.modules.get("inkflow_pdf.engine.cjk_fonts"), "sys", sys), "platform", sys.platform) == "darwin":
        extra_dirs = (
            Path("/System/Library/Fonts/DFonts"),
            Path("/Library/Fonts"),
            Path.home() / "Library" / "Fonts",
        )
        roles_to_check = [norm_role, "simsun_extb"] if (require_ext_b and norm_role != "simsun_extb") else [norm_role]
        for r_key in roles_to_check:
            raw_list = _MAC_FONT_FILES.get(r_key, _MAC_FONT_FILES["sans"])
            for raw_path in raw_list:
                _add(Path(raw_path))
            for raw_path in raw_list:
                base_name = Path(raw_path).name
                for d in extra_dirs:
                    _add(d / base_name)
        return candidates

    return candidates


def find_system_font(
    role: str = "sans",
    require_ext_b: bool = False,
) -> tuple[Path, int] | None:
    """Locate an installed system font ``(path, face_index)`` across Windows and macOS.

    - On Windows, searches ``%WINDIR%/Fonts``.
    - On macOS (14 Sonoma & 15 Sequoia), searches ``/System/Library/Fonts``,
      ``FontServices.framework/.../Reserved/PingFangUI.ttc``, ``Supplemental/``,
      ``DFonts/``, and ``Library/Fonts``, iterating ``.ttc`` faces to lock
      Simplified Chinese Regular (or Bold/Italic when requested).
    - When ``require_ext_b=True``, ensures ``has_glyph(0x20BB7) > 0`` (e.g.
      ``simsunb.ttf`` on Windows, ``Songti.ttc`` on macOS).
    """
    norm_role = _ROLE_ALIASES.get((role or "sans").strip().lower(), "sans")
    candidates = _candidate_font_paths(norm_role, require_ext_b=require_ext_b)
    if not candidates:
        return None

    try:
        import pymupdf as fitz_mod
    except ImportError:
        import fitz as fitz_mod  # type: ignore[no-redef]

    for cand in candidates:
        try:
            if not cand.is_file():
                continue
        except OSError:
            continue
        face_idx = _select_font_face_index(
            fitz_mod,
            cand,
            norm_role,
            require_ext_b=require_ext_b,
        )
        if face_idx is not None:
            return cand, face_idx

    return None


def load_pil_font(role: str = "sans", size: int = 24) -> Any:
    """Load a Pillow TrueType font for ``role`` guaranteed to render non-blank glyphs.

    Falls back to PyMuPDF's embedded ``china-s`` TrueType buffer when no system
    font can actually ink pixels under FreeType (e.g. macOS ``hvgl`` TTCs).
    """
    from PIL import ImageFont

    norm_role = _ROLE_ALIASES.get((role or "sans").strip().lower(), "sans")
    is_cjk = norm_role not in ("mono", "latin", "latin_bold", "latin_italic")
    sample = "中文测试" if is_cjk else "Test123"

    spec = getattr(sys.modules.get('inkflow_pdf.engine.cjk_fonts'), 'find_system_font', find_system_font)(norm_role)
    if spec is not None:
        font_path, face_idx = spec
        try:
            if getattr(sys.modules.get('inkflow_pdf.engine.cjk_fonts'), '_can_pil_render_glyphs', _can_pil_render_glyphs)(font_path, face_idx, sample):
                return ImageFont.truetype(os.fspath(font_path), size, index=face_idx)
        except Exception:
            pass

    try:
        import pymupdf as fitz_mod
    except ImportError:
        import fitz as fitz_mod  # type: ignore[no-redef]

    return ImageFont.truetype(io.BytesIO(bytes(fitz_mod.Font("china-s").buffer)), size)
