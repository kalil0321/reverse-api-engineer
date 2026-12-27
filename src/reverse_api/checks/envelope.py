"""What an object a client printed says of itself: that the site refused, that it failed, or that it holds an answer."""

from __future__ import annotations

import json
import re
from typing import Any, NamedTuple

from .failures import why_it_failed

ERRORS = ("error", "errors")
_SAID = ("message", "msg", "detail", "details", "reason")
_STATUS = ("status", "statuscode", "httpstatus", "httpcode")
_FAILED = ("error", "fail", "failed", "failure", "denied", "forbidden", "unauthorized", "blocked")
_DATA = ("data", "items", "results", "records", "rows", "entries", "hits")
_FOUND = ("results", "records", "hits")
_COUNTS = ("count", "total", "totalcount", "totalresults", "numresults", "resultcount", "nbresults")
_SEARCHED = frozenset("q query search keyword keywords term page offset limit perpage pagesize sort sortby orderby filter".split())
# A name made of these words alone is about the request, or stands beside the answer.
_ABOUT = frozenset(
    " ".join((*ERRORS, *_SAID, *_STATUS)).split()
    + "code http success ok hint request trace correlation timestamp time date path method type instance retry after".split()
    + "count total offset limit page pages per size next previous prev cursor has more".split()
    + "meta metadata links help docs documentation support warnings related suggested suggestions recommended facets filters".split()
)
_NOTHING = ("", "null", "none", "undefined", "nan", "[object object]")


class Failure(NamedTuple):
    """The failure an answer tells of; only an ``explicit`` refusal is one whatever the user says."""

    words: str
    explicit: bool


def filled(value: Any) -> bool:
    """Whether a field holds something; a page read wrongly gives the names of nothing as text."""
    return value.strip().lower() not in _NOTHING if isinstance(value, str) else value not in (None, [], {})


def _bare(name: str) -> str:
    return re.sub(r"[^a-z]", "", name.lower())


def is_own(name: str) -> bool:
    """Whether a field may be part of the answer: `name` and `id` are, `request_id` and `next_page` are not."""
    # The words below are English: a name in another alphabet is none of them.
    if any(char.isalpha() and not char.isascii() for char in name):
        return True
    words = re.findall(r"[a-z]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", name).lower())
    return words == ["id"] or not all(word in _ABOUT or word == "id" for word in words)


def _holds(value: Any, depth: int = 0) -> bool:
    if isinstance(value, dict) and depth < 4:
        return any(_holds(held, depth + 1) for name, held in value.items() if is_own(name))
    return any(_holds(one, depth + 1) for one in value) if isinstance(value, list) and depth < 4 else filled(value)


def data_in(value: dict[str, Any], lists: dict[str, list[Any]]) -> bool | None:
    """Whether the fields that are named as the place of the answer hold something. None when there is no such field."""
    places = [held for name, held in value.items() if _bare(name) in _DATA] + [lists[path] for path in lists if is_data_list(path)]
    return any(map(_holds, places)) if places else None


def is_data_list(path: str) -> bool:
    return _bare(path.rsplit("/", 1)[-1]) in _DATA


def found_nothing(value: dict[str, Any], path: str) -> bool:
    """Whether an empty list is that of a search, and not a detail of a record."""
    *around, last = map(_bare, path.split("/"))
    if not all(name in _DATA for name in around):
        return False
    names = {_bare(name) for name in value}
    return last in _FOUND or (last in _DATA and any(value[name] == 0 for name in value if _bare(name) in _COUNTS) and not names.isdisjoint(_SEARCHED))


def _words(said: Any) -> str:
    if isinstance(said, list):
        return "; ".join(_words(one) for one in said[:3])
    if isinstance(said, dict):
        for name, value in said.items():
            if _bare(name) in (*_STATUS, "code") and re.fullmatch(r"[45]\d\d", str(value)):
                return f"HTTP {value}"
        return str(next((said[name] for name in (*_SAID, "title") if filled(said.get(name))), None) or json.dumps(said))
    return str(said)


def _refuses(words: str) -> bool:
    return why_it_failed(words) != "failed"


def failure_of(value: Any, lists: dict[str, list[Any]], depth: int = 0) -> Failure | None:
    """The failure an object tells of, unless it holds an answer. It is explicit when an error field, or the status with
    more than a number, names a refusal, and nothing beside it may be what was asked for."""
    if not isinstance(value, dict):
        return None
    full = {name: held for name, held in value.items() if filled(held)}
    if depth < 4 and len(full) == 1 and isinstance(inside := next(iter(full.values())), dict) and not full.keys() & set(ERRORS):
        return failure_of(inside, lists, depth + 1)
    # A text under a name in another alphabet may say why it failed.
    own = sum(is_own(name) for name, held in full.items() if _bare(name) or not isinstance(held, str))
    said = next((_words(held) for name, held in full.items() if _bare(name) in _SAID or (name == "title" and _refuses(str(held)))), "")
    states = [held for name, held in full.items() if _bare(name) in _STATUS]
    number, code = (next((held for held in some if re.fullmatch(r"[45]\d\d", str(held))), None) for some in (states, [value.get("code")]))
    negative = value.get("success") is False or value.get("ok") is False
    failing = negative or any(str(state).lower() in _FAILED for state in states)
    explicit = negative and not own and _refuses(said)
    if error := next((full[name] for name in ERRORS if full.get(name)), None):
        words = (said or "an error") if error is True else _words(error)
        if number or code:
            words = f"HTTP {number or code}"
        explicit = value.keys() <= set(ERRORS) or _refuses(words)
    elif number:
        words = f"status {number}{f': {said}' if said else ''}"
        explicit = _refuses(words) and "id" not in value and bool(said or not own)
    elif code or failing or (not states and _refuses(said)):
        words = f"code {code}{f': {said}' if said else ''}" if code else said or "the answer says that it failed"
    else:
        return None
    data = data_in(value, lists)
    if data:
        return None
    if data is False and (error or failing or number or code):
        return Failure(words, True)
    if data is None and any(found and all(map(is_own, path.split("/"))) for path, found in lists.items()):  # it may be the answer
        return Failure(words, False) if _refuses(words if error or number else said) else None
    return Failure(words, explicit) if explicit or own < (2 if error else 1) else None


def failure_of_each(items: list[Any]) -> Failure | None:
    """The failure of a list that holds nothing else. Records may well have a status or an error among their fields."""
    said = [failure for item in items if (failure := failure_of(item, {}))]
    return Failure(said[0].words, all(one.explicit for one in said)) if said and len(said) == len(items) else None
