"""BookPageRole enum and CJK/English book structure regex patterns."""

from __future__ import annotations

from enum import Enum

import re

class BookPageRole(str, Enum):
    """Semantic structural role of a book page."""

    COVER = "cover"
    BACK_COVER = "back_cover"
    SPINE_JACKET = "spine_jacket"
    BLANK = "blank"
    TITLE_PAGE = "title_page"
    COPYRIGHT = "copyright"
    TOC = "toc"
    FRONT_MATTER = "front_matter"
    CHAPTER_DIVIDER = "chapter_divider"
    BODY = "body"
    NOTES_REFS = "notes_refs"
    BACK_MATTER = "back_matter"


# ---------------------------------------------------------------------------
# Generic Lexical & Structural Patterns (No Hardcoded Book / Publisher Names)
# ---------------------------------------------------------------------------

_SPINE_JACKET_TOC_RE = re.compile(
    r"(?:书脊|护封|封套|腰封|勒口|环衬|spine|dust\s*jacket|jacket|endpaper|book\s*flap)",
    re.IGNORECASE,
)
_BACK_COVER_TOC_RE = re.compile(
    r"^(?:外?封底|内封底|后封面|封三|封四|back\s*cover|inside\s*back\s*cover|rear\s*cover)$",
    re.IGNORECASE,
)
_COVER_TOC_RE = re.compile(
    r"^(?:外?封面|内封面|前封面|封一|封二|封面图|cover|front\s*cover|inside\s*front\s*cover)$",
    re.IGNORECASE,
)
_COPYRIGHT_TOC_RE = re.compile(
    r"(?:版权页|版权信息|版权|copyright|colophon)",
    re.IGNORECASE,
)
_TITLE_PAGE_TOC_RE = re.compile(
    r"^(?:扉页|书名页|内封|主书名页|副书名页|title\s*page|half\s*title)$",
    re.IGNORECASE,
)
_TOC_HEADING_RE = re.compile(
    r"^(?:总?目录|目\s*次|contents|table\s*of\s*contents)$",
    re.IGNORECASE,
)

# Copyright / CIP page independent feature groups (score >= 3 triggers COPYRIGHT)
_COPYRIGHT_KEYWORD_GROUPS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:isbn|issn|标准书号|统一书号|书号)", re.IGNORECASE),
    re.compile(r"(?:图书在版编目|在版编目|\bcip\b|cataloging[- ]in[- ]publication|library\s*of\s*congress)", re.IGNORECASE),
    re.compile(r"(?:出版发行|出版社出版|published\s+by|出版者)", re.IGNORECASE),
    re.compile(r"(?:责任编辑|策划编辑|特约编辑|文字编辑|装帧设计|封面设计|责任印制|责任校对|监制)"),
    re.compile(r"(?:印张|开本)"),
    re.compile(r"(?:字数|千字)"),
    re.compile(r"(?:定价|书价)"),
    re.compile(r"(?:版次|印次|第\d+版|第\d+次印刷|first\s+edition|first\s+published)", re.IGNORECASE),
    re.compile(r"(?:版权所有|翻印必究|侵权必究|copyright|all\s+rights\s+reserved|©)", re.IGNORECASE),
    re.compile(r"(?:印刷厂|印刷有限公司|印务|装订|经销|新华书店|发行部)"),
    re.compile(r"(?:社址|邮编|邮政编码|客服电话|发行电话|举报电话|质量监督)"),
)

_PUBLISHER_CUE_RE = re.compile(
    r"(?:出版社|出版公司|出版集团|印书馆|书局|出版中心|press|publishing|publishers)",
    re.IGNORECASE,
)
_AUTHOR_TRANSLATOR_CUE_RE = re.compile(
    r"(?:[\[（(][美英法德日俄意西澳加韩荷瑞挪奥比中港台][\]）)]"
    r"|[著译编校辑]\s*$"
    r"|编著|主编|副主编|编译|译注|审校"
    r"|translated\s+by|edited\s+by|by\s+[A-Z][a-z]+)",
    re.IGNORECASE,
)

_FRONT_MATTER_HEADING_RE = re.compile(
    r"^(?:致谢|鸣谢|谢辞|感谢|前言|序|序言|自序|代序|总序|再版序|新版序|中文版序|"
    r"译者序|译序|译前言|推荐序|导读|译者导读|献辞|献词|题献|凡例|体例说明|出版说明|"
    r"编者按|内容简介|内容提要|作者简介|译者简介|文前|前记|"
    r"acknowledgments?|acknowledgements?|preface|foreword|dedication|"
    r"translator['’]?s?\s*(?:note|preface)|editor['’]?s?\s*note|about\s+the\s+author)$",
    re.IGNORECASE,
)

_BODY_START_HEADING_RE = re.compile(
    r"^(?:导论|绪论|引言|引论|总论|正文|"
    r"第[一1][章节篇部卷回编]|"
    r"chapter\s*(?:1|i|one)\b|part\s*(?:1|i|one)\b|introduction|prologue)",
    re.IGNORECASE,
)

_CHAPTER_PREFIX_ONLY_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千万零〇0-9]{1,5}[章节篇部卷回编]|"
    r"(?:chapter|part|section|book)\s*(?:[0-9]{1,3}|[ivxlcdm]{1,6}|one|two|three|four|five|six|seven|eight|nine|ten))$",
    re.IGNORECASE,
)

_CHAPTER_HEADING_RE = re.compile(
    r"^(?:第[一二三四五六七八九十百千万零〇0-9]{1,5}[章节篇部卷回编]\b|"
    r"第[一二三四五六七八九十百千万零〇0-9]{1,5}[章节篇部卷回编]|"
    r"(?:chapter|part|section|book)\s*(?:[0-9]{1,3}|[ivxlcdm]{1,6})\b|"
    r"(?:导论|绪论|引言|引论|结语|结论|尾声|总论|introduction|conclusion|epilogue)(?:$|[:：\s]))",
    re.IGNORECASE,
)

_NOTES_REFS_HEADING_RE = re.compile(
    r"^(?:注释|尾注|脚注|参考文献|参考书目|引用文献|征引文献|文献目录|索引|术语表|"
    r"附录(?:[A-Z0-9一二三四五六七八九十]*)?|"
    r"notes|endnotes|references|bibliography|works\s*cited|index|glossary|appendix(?:\s*[A-Z0-9]+)?)$",
    re.IGNORECASE,
)

_BACK_MATTER_HEADING_RE = re.compile(
    r"^(?:后记|跋|译后记|编后记|译者后记|作者后记|出版后记|致谢|鸣谢|版权说明|"
    r"延伸阅读|书目推荐|相关书目|封底文字|作者简介|译者简介|"
    r"afterword|postscript|colophon|acknowledgments?|acknowledgements?|about\s+the\s+author)$",
    re.IGNORECASE,
)

_ROMAN_NUM_RE = re.compile(r"^[IVXLCDM]{1,6}$|^[ivxlcdm]{1,6}$")
_ARABIC_NUM_RE = re.compile(r"^\d{1,4}$")
_STANDALONE_PAGE_NUM_RE = re.compile(
    r"^\s*(?:[-—–·•~]\s*)?"
    r"(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6}|第\s*\d{1,4}\s*页|page\s*\d{1,4}(?:\s*/\s*\d{1,4})?)"
    r"\s*(?:[-—–·•~]\s*)?$",
    re.IGNORECASE,
)
_COMPOSITE_LEADING_NUM_RE = re.compile(
    r"^\s*(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})(?:\s+|(?<=0\d{2})(?=[\u4e00-\u9fff]))(?P<label>.+?)\s*$"
)
_COMPOSITE_TRAILING_NUM_RE = re.compile(
    r"^\s*(?P<label>.+?)(?:\s+|(?=0\d{2}$))(?P<num>\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s*$"
)
_TOC_ENTRY_LINE_RE = re.compile(
    r"(?:\t\s*(?:\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s*$"
    r"|(?:[.·…]{2,}|\s{2,})\s*(?:\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s*$"
    r"|^\s*(?:\d{1,4}|[IVXLCDM]{1,6}|[ivxlcdm]{1,6})\s{2,}\S+)"
)
_FOOTNOTE_START_RE = re.compile(
    r"^(?:[\u2460-\u2473\u3251-\u325f\u32b1-\u32bf\u2776-\u277f]"
    r"|\[\d{1,3}\]\s*\S"
    r"|(?:译注|原注|编者注|作者注|注\s*\d*|Note\s*\d*)[：:\s])",
    re.IGNORECASE,
)
_LIST_OR_CLAUSE_START_RE = re.compile(
    r"^(?:[•●▪■◆◇○►▶✓✔★☆]\s*"
    r"|[-–—\*]\s+"
    r"|[\u2460-\u2473\u2474-\u249b\u3220-\u3229]\s*"
    r"|\d{1,3}(?:\.\d{1,3}){0,2}[.、)）]\s*"
    r"|[（(]\d{1,3}[)）]\s*"
    r"|[一二三四五六七八九十]+[、.．]\s*"
    r"|[（(][一二三四五六七八九十]+[)）]\s*"
    r"|第[一二三四五六七八九十百千0-9]+[章节条款篇部])"
)
_SENTENCE_END_PUNCT = set("。！？.!?;；…")
_CLOSING_WRAPPER_PUNCT = set("”’\"'）】》」』)>")
