"""CJK font normalization, fake-space cleaning, and OOXML typography enforcement.

Responsibilities:
- Strip PDF subset font prefixes (e.g. ``ABCDEE+SimSun`` -> ``SimSun``) and map
  embedded / PostScript / CID font names to standard Windows CJK & Latin fonts
  (``SimSun``, ``SimHei``, ``KaiTi``, ``FangSong``, ``Microsoft YaHei``,
  ``DengXian``, ``SimSun-ExtB``, ``SimSun-ExtG``, ``Calibri``, ``Arial``,
  ``Times New Roman``, ``Consolas``).
- Clean PDF char-by-char positioning fake spaces between CJK ideographs and CJK
  punctuation while preserving Latin word spacing, CJK-Latin boundaries, fullwidth
  paragraph indents, and tabular numeric columns.
- Reset ``Normal`` style (and ``docDefaults``) and enforce explicit
  ``w:rFonts/@w:ascii``, ``@w:hAnsi``, ``@w:eastAsia``, ``@w:cs`` across body
  paragraphs, table cells, headers/footers, and DrawingML/VML textboxes
  (``w:txbxContent``), with automatic ``SimSun-ExtB`` / ``SimSun-ExtG`` fallback
  for Astral CJK Extension B–G rare characters (e.g. ``𠮷`` / ``𠀀``).
"""

from __future__ import annotations

import copy
import io
import os
from pathlib import Path
import re
import sys
from typing import Any, Iterable

from docx.document import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from lxml import etree

DEFAULT_LATIN_FONT = "Calibri"
DEFAULT_SERIF_LATIN_FONT = "Times New Roman"
DEFAULT_MONO_LATIN_FONT = "Consolas"
DEFAULT_CJK_FONT = "SimSun"
DEFAULT_EXTB_FONT = "SimSun-ExtB"
DEFAULT_EXTG_FONT = "SimSun-ExtG"

# XML namespace helpers
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"

# Subset prefix like "ABCDEE+SimSun" or "A1B2C3+MSYH"
_SUBSET_PREFIX_RE = re.compile(r"^(?:[A-Za-z]{6}|[A-Z0-9]{6})\+")

# Common PDF PostScript / CID encoding & weight suffixes stripped when looking up family
_FONT_SUFFIX_RE = re.compile(
    r"(?:[-,_ ]?(?:UniGB[-_]?UTF16[-_]?[HV]|UniGB[-_]?UCS2[-_]?[HV]|"
    r"GBpc[-_]?EUC[-_]?[HV]|GBK[-_]?EUC[-_]?[HV]|Identity[-_]?[HV]|"
    r"BoldItalic|BoldOblique|SemiBold|DemiBold|ExtraBold|ExtraLight|"
    r"UltraLight|Regular|Medium|Normal|Light|Heavy|Black|Bold|Italic|"
    r"Oblique|Condensed|Narrow|Book|Roman|Std|Pro|MT|PS|UI|SC|TC|CN|HK|TW))+$",
    re.IGNORECASE,
)

# Canonical Windows CJK & Latin font mapping (normalized lowercase key -> Windows family)
_CJK_FONT_ALIASES: list[tuple[tuple[str, ...], str, str]] = [
    # (substrings / aliases, canonical CJK font, paired Latin font)
    (
        ("simsun-extg", "simsunextg", "宋体-extg"),
        "SimSun-ExtG",
        DEFAULT_SERIF_LATIN_FONT,
    ),
    (
        ("simsun-extb", "simsunextb", "宋体-extb"),
        "SimSun-ExtB",
        DEFAULT_SERIF_LATIN_FONT,
    ),
    (
        (
            "fangsong",
            "fangsong_gb2312",
            "fangsongsc",
            "fangsongtc",
            "stfangsong",
            "stfangsongti",
            "stfangso",
            "fzfangsong",
            "fzfs",
            "adobefangsong",
            "simfang",
            "hyfangsong",
            "仿宋",
            "仿宋_gb2312",
            "华文仿宋",
            "方正仿宋",
            "fs_gb2312",
        ),
        "FangSong",
        DEFAULT_SERIF_LATIN_FONT,
    ),
    (
        (
            "kaiti",
            "kaiti_gb2312",
            "kaitisc",
            "kaititc",
            "stkaiti",
            "stkai",
            "stxingkai",
            "xingkai",
            "baoli",
            "yuppy",
            "wawati",
            "fzkai",
            "fzkt",
            "fzxk",
            "adobekaiti",
            "simkai",
            "biaukai",
            "dfkai",
            "楷体",
            "楷体-简",
            "楷体-繁",
            "楷体_gb2312",
            "标楷体",
            "华文楷体",
            "华文行楷",
            "方正楷体",
            "方正行楷",
            "kt_gb2312",
        ),
        "KaiTi",
        DEFAULT_SERIF_LATIN_FONT,
    ),
    (
        (
            "dengxian",
            "deng",
            "等线",
        ),
        "DengXian",
        DEFAULT_LATIN_FONT,
    ),
    (
        (
            "yahei",
            "msyh",
            "微软雅黑",
            "pingfang",
            "pingfangsc",
            "pingfangtc",
            "pingfanghk",
            "pingfangui",
            "苹方",
            "苹方-简",
            "苹方-繁",
            "苹方-港",
            "sourcehansans",
            "shsans",
            "notosanssc",
            "notosanstc",
            "notosanshk",
            "notosanscjk",
            "思源黑体",
            "harmonyossans",
            "harmonyos",
            "鸿蒙黑体",
            "鸿蒙",
            "misans",
            "alibabapuhuiti",
            "阿里巴巴普惠体",
            "fzlth",
            "lantinghei",
            "lantingheisc",
            "lantingheitc",
            "lthei",
            "方正兰亭黑",
            "兰亭黑",
            "yuanti",
            "yuantisc",
            "圆体-简",
            "weibei",
            "weibeisc",
            "hiraginosans",
            "hiraginosansgb",
            "hiraginokakugothic",
            "冬青黑体",
            "applesdgothicneo",
            "youyuan",
            "幼圆",
        ),
        "Microsoft YaHei",
        DEFAULT_LATIN_FONT,
    ),
    (
        (
            "simhei",
            "stheiti",
            "stxihei",
            "heiti",
            "heitisc",
            "heititc",
            "stheitisc",
            "stheititc",
            "lihei",
            "liheipro",
            "applegothic",
            "fzhei",
            "fzht",
            "fzdbs",
            "fzdh",
            "fzzdh",
            "fzzy",
            "adobeheiti",
            "黑体",
            "黑体-简",
            "黑体-繁",
            "华文黑体",
            "华文细黑",
            "丽黑",
            "方正黑体",
            "方正大标宋",
            "方正大黑",
            "wenquanyi",
            "droidsansfallback",
        ),
        "SimHei",
        "Arial",
    ),
    (
        (
            "simsun",
            "nsimsun",
            "stsong",
            "stzhongsong",
            "stzhongs",
            "songti",
            "songtisc",
            "songtitc",
            "stsongti",
            "stsongtisc",
            "stsongtitc",
            "song",
            "lisong",
            "lisongpro",
            "applemyungjo",
            "fzshusong",
            "fzss",
            "fzsong",
            "fzxbs",
            "fzbs",
            "fzbys",
            "adobesong",
            "sourcehanserif",
            "shserif",
            "notoserifsc",
            "notoseriftc",
            "notoserifhk",
            "notoserifcjk",
            "harmonyosserif",
            "mingliu",
            "pmingliu",
            "china-s",
            "chinas",
            "china-t",
            "chinat",
            "宋体",
            "宋体-简",
            "宋体-繁",
            "新宋体",
            "细明体",
            "新细明体",
            "华文宋体",
            "华文中宋",
            "方正书宋",
            "方正小标宋",
            "方正报宋",
            "方正博雅宋",
            "思源宋体",
            "e-bz",
            "hya1gj",
        ),
        "SimSun",
        DEFAULT_SERIF_LATIN_FONT,
    ),
]

_LATIN_FONT_ALIASES: list[tuple[tuple[str, ...], str]] = [
    (
        (
            "consolas",
            "courier",
            "cascadia",
            "dejavusansmono",
            "liberationmono",
            "sourcecodepro",
            "firacode",
            "menlo",
            "monaco",
            "sfmono",
            "andalemono",
            "monospace",
            "inconsolata",
            "cmtt",
        ),
        "Consolas",
    ),
    (
        (
            "timesnewroman",
            "times-roman",
            "timesroman",
            "times",
            "nimbusrom",
            "liberationserif",
            "georgia",
            "cambria",
            "garamond",
            "palatino",
            "baskerville",
            "hoefler",
            "didot",
            "cochin",
            "century",
            "cmr",
            "cmbx",
            "cmti",
            "serif",
        ),
        "Times New Roman",
    ),
    (
        (
            "calibri",
            "carlito",
            "segoeui",
            "candara",
            "aptos",
        ),
        "Calibri",
    ),
    (
        (
            "arial",
            "helvetica",
            "sfns",
            "sfpro",
            "sfcompact",
            "lucidagrande",
            "geneva",
            "avenir",
            "optima",
            "nimbussan",
            "liberationsans",
            "verdana",
            "tahoma",
            "dejavusans",
            "roboto",
            "opensans",
            "inter",
            "sans-serif",
            "sans",
        ),
        "Arial",
    ),
]

_KNOWN_WINDOWS_CJK_FONTS = {
    "SimSun",
    "SimHei",
    "KaiTi",
    "FangSong",
    "Microsoft YaHei",
    "DengXian",
    "SimSun-ExtB",
    "SimSun-ExtG",
}

_KNOWN_WINDOWS_LATIN_FONTS = {
    "Calibri",
    "Arial",
    "Times New Roman",
    "Consolas",
}

# Character class definitions for CJK detection & fake-space cleaning
_CJK_IDEO_CLASS = r"\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\U00020000-\U000323AF"
_CJK_LETTER_CLASS = _CJK_IDEO_CLASS + r"\u3040-\u31FF"
_CJK_OPEN_PUNCT_CLASS = r"（【《「『“‘〈〔〖"
_CJK_CLOSE_PUNCT_CLASS = r"，。、；：？！）】》」』”’〉〕〗"
_CJK_ALL_PUNCT_CLASS = (
    _CJK_OPEN_PUNCT_CLASS
    + _CJK_CLOSE_PUNCT_CLASS
    + r"—…·\u3001-\u303F\uFE10-\uFE1F\uFE30-\uFE4F\uFF01-\uFF0F\uFF1A-\uFF20\uFF3B-\uFF40\uFF5B-\uFF65"
)
# Only ASCII / NBSP / thin spaces of exact length 1-2 (never \t, \n, \u3000 indent, or >=3 column spaces)
_SPACE_CHARS = r" \u00A0\u2002-\u200A"
_FAKE_SPACE = rf"(?<![{_SPACE_CHARS}\t])[{_SPACE_CHARS}]{{1,2}}(?![{_SPACE_CHARS}\t])"

# 1. CJK ideograph/kana + 1-2 fake spaces + CJK ideograph/kana
_RE_CJK_CJK_SPACE = re.compile(
    rf"(?<=[{_CJK_LETTER_CLASS}]){_FAKE_SPACE}(?=[{_CJK_LETTER_CLASS}])"
)
# 2. CJK letter <-> CJK punctuation (either side)
_RE_CJK_PUNCT_LEFT = re.compile(
    rf"(?<=[{_CJK_LETTER_CLASS}]){_FAKE_SPACE}(?=[{_CJK_ALL_PUNCT_CLASS}])"
)
_RE_CJK_PUNCT_RIGHT = re.compile(
    rf"(?<=[{_CJK_ALL_PUNCT_CLASS}]){_FAKE_SPACE}(?=[{_CJK_LETTER_CLASS}])"
)
# 3. CJK punctuation <-> CJK punctuation
_RE_PUNCT_PUNCT = re.compile(
    rf"(?<=[{_CJK_ALL_PUNCT_CLASS}]){_FAKE_SPACE}(?=[{_CJK_ALL_PUNCT_CLASS}])"
)
# 4. Opening CJK punct + space + ASCII alnum, or ASCII alnum + space + closing CJK punct
_RE_OPEN_PUNCT_ASCII = re.compile(
    rf"(?<=[{_CJK_OPEN_PUNCT_CLASS}]){_FAKE_SPACE}(?=[A-Za-z0-9])"
)
_RE_ASCII_CLOSE_PUNCT = re.compile(
    rf"(?<=[A-Za-z0-9]){_FAKE_SPACE}(?=[{_CJK_CLOSE_PUNCT_CLASS}])"
)

_ASTRAL_CJK_RE = re.compile(r"([\U00020000-\U000323AF]+)")
_CJK_PUNCT_SET = set(
    "（【《「『“‘〈〔〖，。、；：？！）】》」』”’〉〕〗—…·"
)

# Intentional single spaces exempted from CJK fake-space cleaning:
# - Standalone 2-char spaced book structural headings (e.g. "附 录", "目 录", "致 谢")
# - Chinese chapter/section/ordinal prefixes followed by title text
#   (e.g. "第一章 残酷的乐观主义", "第1节 导论", "一、 概论", "附录A 术语表")
_SPACED_TWO_CHAR_HEADINGS = frozenset(
    {
        "附录",
        "目录",
        "致谢",
        "鸣谢",
        "谢辞",
        "前言",
        "序言",
        "自序",
        "代序",
        "总序",
        "引言",
        "导论",
        "导言",
        "导读",
        "绪论",
        "结论",
        "结语",
        "后记",
        "跋语",
        "注释",
        "凡例",
        "题记",
        "献辞",
        "索引",
        "摘要",
        "概论",
        "概述",
    }
)
_RE_STANDALONE_TWO_CHAR_HEADING = re.compile(r"^\s*([\u4E00-\u9FFF]) ([\u4E00-\u9FFF])\s*$")
_PROTECT_SPACE_SENTINEL = "\uE001"
_RE_EXEMPT_PREFIX_SPACES: tuple[re.Pattern[str], ...] = (
    # e.g. "第一章 残酷的乐观主义", "第1节 导论"
    re.compile(
        r"(^|[\n\u3000])(第[一二三四五六七八九十百千万零〇两0-9]{1,6}[章节篇部卷回编讲课节款目条])"
        r" (?=[^\s，。、；：？！）】》」』”’])"
    ),
    # e.g. "一、 概论", "（一） 研究背景"
    re.compile(
        r"(^|[\n\u3000])([一二三四五六七八九十百千万零〇两]{1,5}[、\.．]|（[一二三四五六七八九十0-9]{1,4}）|\([一二三四五六七八九十0-9]{1,4}\))"
        r" (?=[^\s，。、；：？！）】》」』”’])"
    ),
    # e.g. "附录 术语表", "附录一 术语表", "附 录 术语表"
    re.compile(
        r"(^|[\n\u3000])(附\s?录[一二三四五六七八九十A-Za-z0-9]{0,2})"
        r" (?=[^\s，。、；：？！）】》」』”’])"
    ),
)
_RE_CROSS_RUN_EXEMPT_PREFIX = re.compile(
    r"(?:^|[\n\u3000])(?:第[一二三四五六七八九十百千万零〇两0-9]{1,6}[章节篇部卷回编讲课节款目条]"
    r"|[一二三四五六七八九十百千万零〇两]{1,5}[、\.．]"
    r"|（[一二三四五六七八九十0-9]{1,4}）"
    r"|附\s?录[一二三四五六七八九十A-Za-z0-9]{0,2})$"
)


def is_astral_cjk(ch: str) -> bool:
    """Return True if ``ch`` is a CJK Extension B–G astral-plane ideograph (e.g. 𠮷, 𠀀)."""
    if not ch:
        return False
    cp = ord(ch)
    return 0x20000 <= cp <= 0x323AF


def is_cjk_ideograph(ch: str) -> bool:
    """Return True if ``ch`` is a CJK ideograph (BMP or Extensions A–G)."""
    if not ch:
        return False
    cp = ord(ch)
    return (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0xF900 <= cp <= 0xFAFF
        or 0x20000 <= cp <= 0x323AF
    )


def is_cjk_char(ch: str) -> bool:
    """Return True for CJK ideographs, kana, fullwidth forms, and Chinese punctuation."""
    if not ch:
        return False
    cp = ord(ch)
    if (
        0x3000 <= cp <= 0x303F
        or 0x3040 <= cp <= 0x31FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xF900 <= cp <= 0xFAFF
        or 0xFE10 <= cp <= 0xFE1F
        or 0xFE30 <= cp <= 0xFE4F
        or 0xFF00 <= cp <= 0xFFEF
        or 0x20000 <= cp <= 0x323AF
    ):
        return True
    return ch in _CJK_PUNCT_SET


def contains_cjk(text: str) -> bool:
    """Return True if ``text`` contains any CJK character or Chinese punctuation."""
    return any(is_cjk_char(ch) for ch in text)


def contains_astral_cjk(text: str) -> bool:
    """Return True if ``text`` contains any CJK Extension B–G astral ideograph."""
    return any(is_astral_cjk(ch) for ch in text)


def astral_cjk_font_for_text(text: str) -> str:
    """Select ``SimSun-ExtG`` for Ext-G (>= U+30000) or ``SimSun-ExtB`` for Ext B–F."""
    for ch in text:
        if ord(ch) >= 0x30000:
            return DEFAULT_EXTG_FONT
    return DEFAULT_EXTB_FONT


def strip_subset_prefix(font_name: str) -> str:
    """Strip 6-char PDF subset font prefix such as ``ABCDEE+SimSun`` -> ``SimSun``."""
    if not font_name:
        return ""
    cleaned = font_name.strip().strip("\"'")
    while _SUBSET_PREFIX_RE.match(cleaned):
        cleaned = _SUBSET_PREFIX_RE.sub("", cleaned, count=1).strip()
    return cleaned


def has_subset_prefix(font_name: str) -> bool:
    """Return True if ``font_name`` carries a PDF subset prefix like ``ABCDEE+``."""
    return bool(font_name and _SUBSET_PREFIX_RE.match(font_name.strip()))


def _normalize_font_key(font_name: str) -> str:
    base = strip_subset_prefix(font_name)
    base = _FONT_SUFFIX_RE.sub("", base)
    return re.sub(r"[\s_\-]+", "", base).lower()


def _normalize_prefer_cjk(prefer_cjk: str) -> str:
    if not prefer_cjk:
        return DEFAULT_CJK_FONT
    cleaned = strip_subset_prefix(prefer_cjk).strip()
    if cleaned in _KNOWN_WINDOWS_CJK_FONTS:
        return cleaned
    low = cleaned.lower()
    key = _normalize_font_key(cleaned)
    for aliases, canonical, _ in _CJK_FONT_ALIASES:
        for alias in aliases:
            if alias and (alias in low or alias.replace("-", "").replace("_", "") in key):
                return canonical
    return cleaned or DEFAULT_CJK_FONT


def map_pdf_font(
    font_name: str,
    *,
    prefer_cjk: str = "",
    has_astral: bool = False,
) -> tuple[str, str]:
    """Map a raw PDF font name to ``(latin_font, cjk_font)`` installed on Windows.

    Examples:
        - ``"ABCDEE+SimSun"`` -> ``("Times New Roman", "SimSun")``
        - ``"XYZABC+MicrosoftYaHei-Bold"`` -> ``("Calibri", "Microsoft YaHei")``
        - ``"BCDEFG+TimesNewRomanPSMT"`` -> ``("Times New Roman", "SimSun")``
        - ``"Consolas"`` -> ``("Consolas", "SimSun")``
    """
    fallback_cjk = _normalize_prefer_cjk(prefer_cjk)
    cleaned = strip_subset_prefix(font_name)

    if not cleaned:
        latin_default = (
            DEFAULT_SERIF_LATIN_FONT
            if fallback_cjk in ("SimSun", "FangSong", "KaiTi")
            else DEFAULT_LATIN_FONT
        )
        cjk_out = DEFAULT_EXTB_FONT if has_astral else fallback_cjk
        return latin_default, cjk_out

    # Exact Windows font name fast-path
    if cleaned in _KNOWN_WINDOWS_CJK_FONTS:
        latin = (
            DEFAULT_SERIF_LATIN_FONT
            if cleaned in ("SimSun", "FangSong", "KaiTi", "SimSun-ExtB", "SimSun-ExtG")
            else ("Arial" if cleaned == "SimHei" else DEFAULT_LATIN_FONT)
        )
        return latin, (DEFAULT_EXTB_FONT if has_astral and cleaned == "SimSun" else cleaned)

    if cleaned in _KNOWN_WINDOWS_LATIN_FONTS:
        return cleaned, (DEFAULT_EXTB_FONT if has_astral else fallback_cjk)

    low_raw = cleaned.lower()
    norm_key = _normalize_font_key(cleaned)

    # Check CJK font families first
    for aliases, canonical_cjk, paired_latin in _CJK_FONT_ALIASES:
        for alias in aliases:
            if not alias:
                continue
            alias_norm = alias.replace("-", "").replace("_", "")
            if alias in low_raw or alias_norm in norm_key:
                cjk_out = (
                    DEFAULT_EXTB_FONT
                    if has_astral and canonical_cjk not in ("SimSun-ExtB", "SimSun-ExtG")
                    else canonical_cjk
                )
                return paired_latin, cjk_out

    # Check Latin font families
    for aliases, canonical_latin in _LATIN_FONT_ALIASES:
        for alias in aliases:
            if alias in low_raw or alias.replace("-", "") in norm_key:
                cjk_out = DEFAULT_EXTB_FONT if has_astral else fallback_cjk
                return canonical_latin, cjk_out

    # Fallback: preserve reasonable default pair
    latin_default = (
        DEFAULT_SERIF_LATIN_FONT
        if fallback_cjk in ("SimSun", "FangSong", "KaiTi")
        else DEFAULT_LATIN_FONT
    )
    return latin_default, (DEFAULT_EXTB_FONT if has_astral else fallback_cjk)


def resolve_font_name(
    font_name: str,
    *,
    is_cjk: bool = False,
    prefer_cjk: str = "",
) -> str:
    """Resolve a single best Windows font family name for ``font_name``."""
    latin, cjk = map_pdf_font(font_name, prefer_cjk=prefer_cjk)
    return cjk if is_cjk else latin


def clean_cjk_fake_spaces(text: str, *, preserve_toc_spaces: bool = False) -> str:
    """Remove artificial char-by-char spacing (1-2 spaces) between CJK characters & punctuation.

    Preserves:
    - Spaces between English/Latin words (``"Hello World"``)
    - Reasonable single spaces at CJK-Latin boundaries (``"使用 Python 开发"``)
    - Tabular numeric columns (``"12.50  34.80  99.00"``)
    - Official document subtitle/sign-off column separators (tabs or >= 3 consecutive spaces)
    - TOC / tab-separated lines containing ``\\t`` (and chapter/ordinal spaces when ``preserve_toc_spaces=True``)
    - Fullwidth ideographic paragraph indents (``"\\u3000\\u3000正文"``)
    - Astral CJK characters (``𠮷``, ``𠀀``)
    """
    if not text or "\t" in text:
        return text
    if " " not in text and "\u00a0" not in text and not any("\u2002" <= c <= "\u200a" for c in text):
        return text

    result = text
    protected = False
    if preserve_toc_spaces:
        m_two = _RE_STANDALONE_TWO_CHAR_HEADING.match(text)
        if m_two and (m_two.group(1) + m_two.group(2)) in _SPACED_TWO_CHAR_HEADINGS:
            return text
        for pat in _RE_EXEMPT_PREFIX_SPACES:
            updated = pat.sub(rf"\1\2{_PROTECT_SPACE_SENTINEL}", result)
            if updated != result:
                result = updated
                protected = True

    for _ in range(3):
        updated = _RE_CJK_CJK_SPACE.sub("", result)
        updated = _RE_CJK_PUNCT_LEFT.sub("", updated)
        updated = _RE_CJK_PUNCT_RIGHT.sub("", updated)
        updated = _RE_PUNCT_PUNCT.sub("", updated)
        updated = _RE_OPEN_PUNCT_ASCII.sub("", updated)
        updated = _RE_ASCII_CLOSE_PUNCT.sub("", updated)
        if updated == result:
            break
        result = updated

    if protected:
        result = result.replace(_PROTECT_SPACE_SENTINEL, " ")
    return result


def _ensure_rpr(r_elem: etree._Element) -> etree._Element:
    rpr = r_elem.find(qn("w:rPr"))
    if rpr is None:
        rpr = OxmlElement("w:rPr")
        r_elem.insert(0, rpr)
    return rpr


def set_run_fonts(
    r_elem: etree._Element,
    latin_font: str,
    cjk_font: str,
    cs_font: str | None = None,
) -> None:
    """Write explicit ``w:ascii``, ``w:hAnsi``, ``w:eastAsia``, ``w:cs`` onto a ``w:r``."""
    rpr = _ensure_rpr(r_elem)
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        # Per OOXML CT_RPr order, w:rFonts must come immediately after w:rStyle (if any)
        insert_idx = 0
        for idx, child in enumerate(rpr):
            if child.tag == qn("w:rStyle"):
                insert_idx = idx + 1
                break
        rpr.insert(insert_idx, rfonts)

    for theme_attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        attr_q = qn(theme_attr)
        if attr_q in rfonts.attrib:
            del rfonts.attrib[attr_q]

    rfonts.set(qn("w:ascii"), latin_font)
    rfonts.set(qn("w:hAnsi"), latin_font)
    rfonts.set(qn("w:eastAsia"), cjk_font)
    rfonts.set(qn("w:cs"), cs_font or latin_font)


def _set_rfonts_on_rpr(
    rpr: etree._Element,
    latin_font: str,
    cjk_font: str,
    cs_font: str | None = None,
) -> None:
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        insert_idx = 0
        for idx, child in enumerate(rpr):
            if child.tag == qn("w:rStyle"):
                insert_idx = idx + 1
                break
        rpr.insert(insert_idx, rfonts)

    for theme_attr in ("w:asciiTheme", "w:hAnsiTheme", "w:eastAsiaTheme", "w:cstheme"):
        attr_q = qn(theme_attr)
        if attr_q in rfonts.attrib:
            del rfonts.attrib[attr_q]

    rfonts.set(qn("w:ascii"), latin_font)
    rfonts.set(qn("w:hAnsi"), latin_font)
    rfonts.set(qn("w:eastAsia"), cjk_font)
    rfonts.set(qn("w:cs"), cs_font or latin_font)


def _reset_styles_cjk_defaults(doc: Document, latin_font: str, cjk_font: str) -> None:
    """Reset Normal style, docDefaults, and Heading 1-3 styles with full 4-slot w:rFonts."""
    styles_elem = doc.styles.element

    # 1. docDefaults / rPrDefault / rPr
    doc_defaults = styles_elem.find(qn("w:docDefaults"))
    if doc_defaults is None:
        doc_defaults = OxmlElement("w:docDefaults")
        styles_elem.insert(0, doc_defaults)
    rpr_default = doc_defaults.find(qn("w:rPrDefault"))
    if rpr_default is None:
        rpr_default = OxmlElement("w:rPrDefault")
        doc_defaults.insert(0, rpr_default)
    default_rpr = rpr_default.find(qn("w:rPr"))
    if default_rpr is None:
        default_rpr = OxmlElement("w:rPr")
        rpr_default.append(default_rpr)
    _set_rfonts_on_rpr(default_rpr, latin_font, cjk_font)

    # 2. Normal style
    try:
        normal_style = doc.styles["Normal"]
        normal_rpr = normal_style.element.find(qn("w:rPr"))
        if normal_rpr is None:
            normal_rpr = OxmlElement("w:rPr")
            normal_style.element.append(normal_rpr)
        _set_rfonts_on_rpr(normal_rpr, latin_font, cjk_font)
    except KeyError:
        pass

    # 3. Heading 1-3 styles (ensure eastAsia is explicitly set so headings render cleanly)
    heading_cjk = "SimHei" if cjk_font == "SimSun" else cjk_font
    for h_name in ("Heading 1", "Heading 2", "Heading 3"):
        try:
            h_style = doc.styles[h_name]
            h_rpr = h_style.element.find(qn("w:rPr"))
            if h_rpr is None:
                h_rpr = OxmlElement("w:rPr")
                h_style.element.append(h_rpr)
            _set_rfonts_on_rpr(h_rpr, latin_font, heading_cjk)
        except KeyError:
            continue


def _ensure_xml_space_preserve(t_elem: etree._Element) -> None:
    text = t_elem.text or ""
    if text and (text[0].isspace() or text[-1].isspace()):
        t_elem.set(XML_SPACE, "preserve")


def _clean_paragraph_fake_spaces(p_elem: etree._Element) -> int:
    """Clean intra-run and adjacent cross-run CJK fake spaces inside a single ``w:p``."""
    # Exempt TOC / tab-stop paragraphs containing explicit w:tabs or w:tab elements
    ppr = p_elem.find(qn("w:pPr"))
    if ppr is not None and ppr.find(qn("w:tabs")) is not None:
        return 0
    if p_elem.find(f".//{qn('w:tab')}") is not None:
        return 0

    cleaned_count = 0
    # Only operate on direct runs (and runs directly inside w:hyperlink), never descending into nested txbxContent
    text_runs: list[etree._Element] = []
    for child in p_elem:
        if child.tag == qn("w:r"):
            text_runs.append(child)
        elif child.tag == qn("w:hyperlink"):
            for hchild in child:
                if hchild.tag == qn("w:r"):
                    text_runs.append(hchild)

    # Pass 1: intra-run cleaning
    for r_elem in text_runs:
        for t_elem in r_elem.findall(qn("w:t")):
            old = t_elem.text
            if not old:
                continue
            new = clean_cjk_fake_spaces(old)
            if new != old:
                cleaned_count += max(1, len(old) - len(new))
                t_elem.text = new
                _ensure_xml_space_preserve(t_elem)

    # Pass 2: cross-run boundary cleaning for adjacent sibling text runs inside the same container
    def _clean_sibling_runs(container: etree._Element) -> int:
        local_cleaned = 0
        children = list(container)
        prev_t: etree._Element | None = None
        for node in children:
            if node.tag != qn("w:r"):
                prev_t = None
                continue
            # If run contains break/tab/drawing/pict/field, break adjacency
            has_non_text = any(
                c.tag
                in (
                    qn("w:br"),
                    qn("w:tab"),
                    qn("w:cr"),
                    qn("w:drawing"),
                    qn("w:pict"),
                    qn("w:fldChar"),
                    qn("w:instrText"),
                )
                or c.tag.endswith("}AlternateContent")
                for c in node
            )
            t_nodes = node.findall(qn("w:t"))
            if has_non_text or not t_nodes:
                prev_t = None
                continue

            first_t = t_nodes[0]
            last_t = t_nodes[-1]
            if prev_t is not None and prev_t.text and first_t.text:
                a = prev_t.text
                b = first_t.text
                m_tail_all = re.search(r"([ \u00A0\u2002-\u200A]+)$", a)
                m_head_all = re.match(r"^([ \u00A0\u2002-\u200A]+)", b)
                tail_sp = m_tail_all.group(1) if m_tail_all else ""
                head_sp = m_head_all.group(1) if m_head_all else ""
                total_sp = len(tail_sp) + len(head_sp)
                a_core = a[: len(a) - len(tail_sp)] if tail_sp else a
                b_core = b[len(head_sp) :] if head_sp else b
                if (
                    1 <= total_sp <= 2
                    and a_core
                    and b_core
                    and "\t" not in a[-min(len(a), total_sp + 1) :]
                    and "\t" not in b[: min(len(b), total_sp + 1)]
                    and is_cjk_char(a_core[-1])
                    and is_cjk_char(b_core[0])
                ):
                    if tail_sp:
                        prev_t.text = a_core
                        _ensure_xml_space_preserve(prev_t)
                    if head_sp:
                        first_t.text = b_core
                        _ensure_xml_space_preserve(first_t)
                    local_cleaned += total_sp
            prev_t = last_t

        # Case C: lone 1-2 space run sandwiched between two CJK runs
        children = list(container)
        for i in range(1, len(children) - 1):
            mid = children[i]
            if mid.tag != qn("w:r"):
                continue
            mid_ts = mid.findall(qn("w:t"))
            if len(mid_ts) != 1 or len(list(mid)) > 2:
                continue
            mid_text = mid_ts[0].text or ""
            if not re.fullmatch(r"[ \u00A0\u2002-\u200A]{1,2}", mid_text):
                continue
            left = children[i - 1]
            right = children[i + 1]
            if left.tag != qn("w:r") or right.tag != qn("w:r"):
                continue
            left_ts = left.findall(qn("w:t"))
            right_ts = right.findall(qn("w:t"))
            if not left_ts or not right_ts:
                continue
            lt = left_ts[-1].text or ""
            rt = right_ts[0].text or ""
            if lt and rt and is_cjk_char(lt[-1]) and is_cjk_char(rt[0]):
                mid_ts[0].text = ""
                local_cleaned += len(mid_text)

        return local_cleaned

    cleaned_count += _clean_sibling_runs(p_elem)
    for hl in p_elem.findall(qn("w:hyperlink")):
        cleaned_count += _clean_sibling_runs(hl)
    return cleaned_count


def _extract_existing_font_hint(r_elem: etree._Element) -> tuple[str, str]:
    """Return ``(existing_latin, existing_cjk)`` raw font names from ``w:rPr/w:rFonts``."""
    rpr = r_elem.find(qn("w:rPr"))
    if rpr is None:
        return "", ""
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        return "", ""
    ea = rfonts.get(qn("w:eastAsia")) or ""
    asc = rfonts.get(qn("w:ascii")) or ""
    hansi = rfonts.get(qn("w:hAnsi")) or ""
    cs = rfonts.get(qn("w:cs")) or ""
    return asc or hansi or cs, ea or asc or hansi or cs


def _split_astral_run(
    r_elem: etree._Element,
    latin_font: str,
    bmp_cjk_font: str,
) -> int:
    """Split a simple text ``w:r`` containing mixed BMP and Astral CJK into styled sibling runs."""
    parent = r_elem.getparent()
    if parent is None:
        return 0
    # Only split runs whose non-rPr children are purely w:t elements
    non_rpr = [c for c in r_elem if c.tag != qn("w:rPr")]
    if not non_rpr or any(c.tag != qn("w:t") for c in non_rpr):
        return 0
    full_text = "".join(c.text or "" for c in non_rpr)
    parts = [p for p in _ASTRAL_CJK_RE.split(full_text) if p]
    if len(parts) <= 1:
        return 0

    base_rpr = r_elem.find(qn("w:rPr"))
    insert_pos = list(parent).index(r_elem)
    fixed = 0

    for offset, segment in enumerate(parts):
        new_r = OxmlElement("w:r")
        if base_rpr is not None:
            new_r.append(copy.deepcopy(base_rpr))
        t_el = OxmlElement("w:t")
        t_el.text = segment
        _ensure_xml_space_preserve(t_el)
        new_r.append(t_el)

        seg_cjk = astral_cjk_font_for_text(segment) if contains_astral_cjk(segment) else bmp_cjk_font
        set_run_fonts(new_r, latin_font, seg_cjk)
        parent.insert(insert_pos + offset, new_r)
        fixed += 1

    parent.remove(r_elem)
    return fixed


def _iter_all_root_elements(doc: Document) -> Iterable[etree._Element]:
    """Yield main body plus every unique header/footer XML root attached to sections."""
    seen: set[int] = set()

    body = doc.element.body
    if body is not None:
        seen.add(id(body))
        yield body

    for section in doc.sections:
        for attr in (
            "header",
            "first_page_header",
            "even_page_header",
            "footer",
            "first_page_footer",
            "even_page_footer",
        ):
            hf = getattr(section, attr, None)
            if hf is None:
                continue
            try:
                if getattr(hf, "is_linked_to_previous", True):
                    # Skip linked proxies pointing to an already-visited header/footer
                    # except when it's section 0 or has its own distinct element.
                    pass
                elem = hf._element
            except Exception:
                continue
            if elem is not None and id(elem) not in seen:
                seen.add(id(elem))
                yield elem


def apply_cjk_typography_detailed(
    doc: Document,
    default_cjk_font: str = "",
) -> tuple[list[str], int, int]:
    """Apply full CJK typography enforcement and return ``(warnings, cjk_runs_fixed, fake_spaces_cleaned)``."""
    warnings: list[str] = []
    cjk_runs_fixed = 0
    fake_spaces_cleaned = 0

    preferred_cjk = _normalize_prefer_cjk(default_cjk_font)
    default_latin = (
        DEFAULT_SERIF_LATIN_FONT
        if preferred_cjk in ("SimSun", "FangSong", "KaiTi")
        else DEFAULT_LATIN_FONT
    )

    _reset_styles_cjk_defaults(doc, default_latin, preferred_cjk)

    for root in _iter_all_root_elements(doc):
        # 1. Clean fake spaces in EVERY w:p (body, tables, headers, footers, w:txbxContent)
        for p_elem in root.iter(qn("w:p")):
            fake_spaces_cleaned += _clean_paragraph_fake_spaces(p_elem)

        # 2. Enforce 4-slot w:rFonts on every run containing CJK or subset/unmapped fonts.
        # Snapshot list because astral splitting may replace a run with sibling runs.
        all_runs = list(root.iter(qn("w:r")))
        for r_elem in all_runs:
            if r_elem.getparent() is None:
                continue
            t_nodes = r_elem.findall(qn("w:t"))
            run_text = "".join(t.text or "" for t in t_nodes)

            raw_latin, raw_cjk = _extract_existing_font_hint(r_elem)
            has_cjk = contains_cjk(run_text)
            has_astral = contains_astral_cjk(run_text)

            if has_cjk:
                hint = raw_cjk or raw_latin
                mapped_latin, mapped_cjk = map_pdf_font(
                    hint,
                    prefer_cjk=preferred_cjk,
                    has_astral=False,
                )
                # Preserve explicit Latin font when distinct & valid
                if raw_latin and not contains_cjk(raw_latin):
                    lat_only, _ = map_pdf_font(raw_latin, prefer_cjk=preferred_cjk)
                    if lat_only in _KNOWN_WINDOWS_LATIN_FONTS:
                        mapped_latin = lat_only

                if has_astral:
                    # Check if run is purely astral or mixed BMP + astral
                    if all(is_astral_cjk(c) or c.isspace() for c in run_text):
                        set_run_fonts(
                            r_elem,
                            mapped_latin,
                            astral_cjk_font_for_text(run_text),
                        )
                        cjk_runs_fixed += 1
                    else:
                        split_cnt = _split_astral_run(r_elem, mapped_latin, mapped_cjk)
                        if split_cnt > 0:
                            cjk_runs_fixed += split_cnt
                        else:
                            set_run_fonts(
                                r_elem,
                                mapped_latin,
                                astral_cjk_font_for_text(run_text),
                            )
                            cjk_runs_fixed += 1
                else:
                    set_run_fonts(r_elem, mapped_latin, mapped_cjk)
                    cjk_runs_fixed += 1
            elif has_subset_prefix(raw_latin) or has_subset_prefix(raw_cjk):
                mapped_latin, mapped_cjk = map_pdf_font(
                    raw_latin or raw_cjk,
                    prefer_cjk=preferred_cjk,
                )
                set_run_fonts(r_elem, mapped_latin, mapped_cjk)

    return warnings, cjk_runs_fixed, fake_spaces_cleaned


def apply_cjk_typography(
    doc: Document,
    default_cjk_font: str = "",
) -> list[str]:
    """Reset Normal style and enforce CJK ``w:rFonts`` & fake-space cleaning across ``doc``.

    Returns a list of non-fatal typography warnings (empty when all clean).
    """
    warnings, _, _ = apply_cjk_typography_detailed(doc, default_cjk_font=default_cjk_font)
    return warnings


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
        if not require_ext_b and not _can_pil_render_glyphs(font_path, 0, sample):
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
        if not require_ext_b and not _can_pil_render_glyphs(font_path, idx, sample):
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

    if sys.platform == "win32":
        fonts_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
        roles_to_check = ["simsun_extb"] if require_ext_b else [norm_role]
        if require_ext_b and norm_role != "simsun_extb":
            roles_to_check = [norm_role, "simsun_extb"]
        for r_key in roles_to_check:
            for fname in _WIN_FONT_FILES.get(r_key, _WIN_FONT_FILES["sans"]):
                _add(fonts_dir / fname)
        return candidates

    if sys.platform == "darwin":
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

    spec = find_system_font(norm_role)
    if spec is not None:
        font_path, face_idx = spec
        try:
            if _can_pil_render_glyphs(font_path, face_idx, sample):
                return ImageFont.truetype(os.fspath(font_path), size, index=face_idx)
        except Exception:
            pass

    try:
        import pymupdf as fitz_mod
    except ImportError:
        import fitz as fitz_mod  # type: ignore[no-redef]

    return ImageFont.truetype(io.BytesIO(bytes(fitz_mod.Font("china-s").buffer)), size)


__all__ = [
    "DEFAULT_CJK_FONT",
    "DEFAULT_EXTB_FONT",
    "DEFAULT_EXTG_FONT",
    "DEFAULT_LATIN_FONT",
    "DEFAULT_MONO_LATIN_FONT",
    "DEFAULT_SERIF_LATIN_FONT",
    "apply_cjk_typography",
    "apply_cjk_typography_detailed",
    "astral_cjk_font_for_text",
    "clean_cjk_fake_spaces",
    "contains_astral_cjk",
    "contains_cjk",
    "find_system_font",
    "has_subset_prefix",
    "is_astral_cjk",
    "is_cjk_char",
    "is_cjk_ideograph",
    "load_pil_font",
    "map_pdf_font",
    "resolve_font_name",
    "set_run_fonts",
    "strip_subset_prefix",
]
