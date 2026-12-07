"""PDF font alias tables, CJK Unicode character classifiers, and subset prefix normalizers."""

from __future__ import annotations

import re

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
