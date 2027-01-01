"""Mask form parts without changing their framing or the line endings in their values."""

from __future__ import annotations

import re
from collections.abc import Callable
from email import policy
from email.parser import HeaderParser

from .judging import names_a_credential, signs_in

WITHHELD = "[multipart body withheld]"
_START = re.compile(r"(?im)^--([^\r\n]{1,70})\r?\n(?=content-disposition:\s*form-data\b)")
_STREAM_FIELD = re.compile(r"(?im)^content-disposition:\s*form-data\b")
_DISPOSITION = re.compile(r'(?im)(?:^|\\n|")content-disposition:\s*form-data\s*;')
_HEADERS_END = re.compile(r"\r?\n\r?\n")


def unfinished(text: str) -> re.Pattern[str] | None:
    """The closing line to wait for when a stream has only given the start of a form."""
    if "form-data" not in text.lower():
        return None
    at = 0
    while field := _STREAM_FIELD.search(text, at):
        first = _START.search(text, at, field.end())
        boundary = re.escape(first[1]) if first else r"[^\r\n]{1,70}"
        closing = re.compile(rf"(?m)^--{boundary}--[ \t]*(?:\r?\n|\Z)")
        if not (end := closing.search(text, field.end())):
            return closing
        at = end.end()
    return None


def masked_form(
    text: str,
    hide: Callable[[str, str], str],
    mime: str = "",
    fields: list[tuple[str, str]] | None = None,
    also: Callable[[str, str], bool] | None = None,
) -> str:
    """Use the declared boundary in a recording, or the first delimiter in a printed form. ``fields`` gets each name and value."""
    if not mime and ("form-data" not in text.lower() or not _DISPOSITION.search(text) or ("\n" not in text and r"\n" not in text)):
        return text
    try:
        parser = HeaderParser(policy=policy.default)
        if mime:
            content = parser.parsestr(f"Content-Type: {mime}\n\n")
            boundary = content.get_boundary()
            if not boundary or content["Content-Type"].defects or not text.startswith("--" + boundary):
                return WITHHELD
            start = 0
        elif first := _START.search(text):
            boundary, start = first[1], first.start()
        else:
            return WITHHELD if _HEADERS_END.search(text) or r"\n" in text else text
        delimiter = re.compile(rf"(?m)^--{re.escape(boundary)}(--)?[ \t]*(?:\r?\n|\Z)")
        marks = iter(delimiter.finditer(text, start))
        opening = next(marks, None)
        if not opening or opening.start() != start or opening[1]:
            return WITHHELD
        parts: list[str] = []
        kept = 0
        for closing in marks:
            end = closing.start() - (2 if text.startswith("\r\n", closing.start() - 2) else 1)
            sep = _HEADERS_END.search(text, opening.end(), end)
            if not sep:
                return WITHHELD
            headers = parser.parsestr(text[opening.end() : sep.end()])
            name = headers.get_param("name", header="content-disposition")
            if (
                headers.defects or headers.get_content_disposition() != "form-data" or not isinstance(name, str) or not name
                or len(headers.get_all("content-disposition", [])) != 1 or headers.get_content_maintype() == "multipart"
                or "Content-Transfer-Encoding" in headers or headers["Content-Disposition"].defects
            ):
                return WITHHELD
            value = text[sep.end() : end]
            if fields is not None:
                fields.append((name, value))
            if names_a_credential(name) or signs_in(name, value) or (also is not None and also(name, value)):
                parts.extend((text[kept : sep.end()], hide(value, name)))
                kept = end
            if closing[1]:
                if (mime and text[closing.end() :].strip()) or _DISPOSITION.search(text, closing.end()):
                    return WITHHELD
                return "".join(parts) + text[kept:]
            opening = closing
    except (ValueError, IndexError, KeyError, RecursionError):
        return WITHHELD
    return WITHHELD
