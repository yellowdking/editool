"""Robust bidirectional PDF page range parser and formatter.

Supports 1-based expressions such as ``"1-5, 8, 12-15"`` (also tolerating
Chinese commas ``，``, enumeration commas ``、``, semicolons, and en/em/tilde
dashes), deduplicates and sorts pages, enforces document bounds, and formats
page sets back into compact canonical strings.
"""

from __future__ import annotations

import re
from typing import Iterable

_SEP_RE = re.compile(r"[,，、;；]+")
_DASH_TRANS = str.maketrans({"–": "-", "—": "-", "－": "-", "~": "-", "～": "-"})
_INT_RE = re.compile(r"^\d+$")


class PageRangeError(ValueError):
    """Raised when a page range expression is syntactically or semantically invalid."""


def parse_page_range(expr: str | None, total_pages: int) -> list[int]:
    """Parse a 1-based page range string into a sorted unique list of 1-based pages.

    Empty/whitespace-only expressions or ``"all"`` / ``"全部"`` return all pages
    ``[1, ..., total_pages]``.

    Args:
        expr: User-entered page range string (e.g. ``"1-5, 8, 12-15"``).
        total_pages: Total page count of the PDF (must be >= 0).

    Returns:
        Sorted deduplicated list of 1-based page numbers.

    Raises:
        PageRangeError: On invalid syntax, out-of-bounds pages, or reversed ranges.
    """
    if total_pages < 0:
        raise PageRangeError(f"总页数不能为负数: {total_pages}")

    cleaned = (expr or "").strip()
    if not cleaned or cleaned.lower() == "all" or cleaned == "全部":
        return list(range(1, total_pages + 1))

    if total_pages == 0:
        raise PageRangeError("文档共 0 页，无法选择页码范围")

    normalized = cleaned.translate(_DASH_TRANS)
    tokens = _SEP_RE.split(normalized)
    pages: set[int] = set()

    for raw_token in tokens:
        token = raw_token.strip()
        if not token:
            continue

        if "-" in token:
            parts = token.split("-")
            if len(parts) != 2:
                raise PageRangeError(f"无效的页码区间: '{raw_token.strip()}'")
            left, right = parts[0].strip(), parts[1].strip()
            if not _INT_RE.match(left) or not _INT_RE.match(right):
                raise PageRangeError(f"无效的页码区间: '{raw_token.strip()}'")
            start, end = int(left), int(right)
            if start < 1 or end < 1:
                raise PageRangeError(f"页码必须从 1 开始: '{raw_token.strip()}'")
            if start > end:
                raise PageRangeError(
                    f"起始页不能大于结束页: '{start}-{end}'"
                )
            if end > total_pages:
                raise PageRangeError(
                    f"页码 {end} 超出文档总页数 {total_pages}"
                )
            pages.update(range(start, end + 1))
        else:
            if not _INT_RE.match(token):
                raise PageRangeError(f"无效的页码: '{token}'")
            page = int(token)
            if page < 1:
                raise PageRangeError(f"页码必须从 1 开始: '{token}'")
            if page > total_pages:
                raise PageRangeError(
                    f"页码 {page} 超出文档总页数 {total_pages}"
                )
            pages.add(page)

    if not pages:
        raise PageRangeError("未包含任何有效页码")

    return sorted(pages)


def parse_page_range_zero_based(expr: str | None, total_pages: int) -> list[int]:
    """Parse a 1-based page range string into sorted unique 0-based page indices."""
    return [p - 1 for p in parse_page_range(expr, total_pages)]


def format_page_range(
    pages: Iterable[int],
    total_pages: int | None = None,
    *,
    collapse_all: bool = False,
) -> str:
    """Format 1-based page numbers into a compact canonical string like ``"1-5, 8, 12-15"``.

    Args:
        pages: Iterable of 1-based page numbers (duplicates and unsorted input OK).
        total_pages: Optional total page count used with ``collapse_all`` or bounds check.
        collapse_all: If True and ``pages`` covers ``1..total_pages``, return ``""``.

    Returns:
        Compact page range string, or ``""`` if empty (or collapsed all).
    """
    unique = sorted({int(p) for p in pages})
    if not unique:
        return ""
    if unique[0] < 1:
        raise PageRangeError(f"页码必须从 1 开始: {unique[0]}")
    if total_pages is not None and total_pages > 0 and unique[-1] > total_pages:
        raise PageRangeError(
            f"页码 {unique[-1]} 超出文档总页数 {total_pages}"
        )
    if (
        collapse_all
        and total_pages is not None
        and total_pages > 0
        and len(unique) == total_pages
        and unique[0] == 1
        and unique[-1] == total_pages
    ):
        return ""

    ranges: list[str] = []
    start = prev = unique[0]
    for p in unique[1:]:
        if p == prev + 1:
            prev = p
        else:
            ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = p
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    return ", ".join(ranges)


def validate_page_range(expr: str | None, total_pages: int) -> tuple[bool, str]:
    """Validate a page range expression without raising.

    Returns ``(True, "")`` when valid, or ``(False, error_message)`` otherwise.
    """
    try:
        parse_page_range(expr, total_pages)
        return True, ""
    except PageRangeError as exc:
        return False, str(exc)


__all__ = [
    "PageRangeError",
    "format_page_range",
    "parse_page_range",
    "parse_page_range_zero_based",
    "validate_page_range",
]
