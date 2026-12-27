"""Changes values of a JSON text where they stand: the agent asks for some of a file's lines by their number."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from typing import Any

_LEAF_RE = re.compile(r'"(?:[^"\\]|\\.)*+"|-?(?:\d[\d.eE+-]*|Infinity)|NaN')


def _leaves(data: Any) -> Iterator[Any]:
    """The texts and numbers of decoded JSON, keys included, in the order they are written."""
    if isinstance(data, dict):
        for key, value in data.items():
            yield key
            yield from _leaves(value)
    elif isinstance(data, list):
        for value in data:
            yield from _leaves(value)
    elif data is not None and not isinstance(data, bool):
        yield data


def in_its_lines(text: str, data: Any, shown: Any) -> str | None:
    """The text with what differs in ``shown`` replaced, or None when its values cannot be told apart."""
    held, new, marks = list(_leaves(data)), list(_leaves(shown)), list(_LEAF_RE.finditer(text))
    if not len(held) == len(new) == len(marks):  # a key written twice
        return None
    parts, kept = [], 0
    for mark, one, other in zip(marks, held, new, strict=True):
        if one != other:
            parts += [text[kept : mark.start()], json.dumps(other, ensure_ascii=text.isascii())]
            kept = mark.end()
    return "".join(parts) + text[kept:]
