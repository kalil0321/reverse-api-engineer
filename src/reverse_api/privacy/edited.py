"""Puts the values a file holds back in what the model made of it, each written as it was at that place."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import unquote, unquote_plus

from ..checks.secrets import _is_dotenv_style, _parse_dotenv_line
from .env_lines import each_statement, filled_line, statements
from .vault import STAND_IN_RE, Vault, spellings

# With its quotes: a number in JSON gets them with its stand-in.
_PLACE_RE = re.compile(rf"""(?P<q>\\{{0,7}}["'])(?P<quoted>{STAND_IN_RE.pattern})(?P=q)|(?P<bare>{STAND_IN_RE.pattern})""")
_AROUND = 200
_BREAK_RE = re.compile(r"""[\s"'<>]""")
_FIELD = r"[\w.%\[\]-]{1,128}="
_FIELD_BEFORE_RE = re.compile(rf".*[?&]{_FIELD}([^&]*)")
_FIELD_AFTER_RE = re.compile(rf"&{_FIELD}")
_PATH_AFTER_RE = re.compile(rf"/|\?{_FIELD}")
_SETTING_BEFORE_RE = re.compile(r"\n[^=]*=")
_ONE_FIELD_RE = re.compile(rf"""(?:\n[^=]*=|["']){_FIELD}\Z""")
_ADDRESS_WITHIN_RE = re.compile(r"%(?:2f|3f|26|3d)", re.IGNORECASE)
_QUOTE_BEFORE_RE = re.compile(r"""(\\*)"[^"]*\Z""")


@dataclass
class _Place:
    """Where the model saw a stand-in, and what the file has there. ``alone`` when the file has no quotes around it."""

    start: int
    end: int
    held: str
    alone: bool


def _ways(vault: Vault, stand_in: str) -> list[str]:
    value = vault.fill(stand_in)
    return [stand_in] if value == stand_in else [*sorted({value, *spellings(value)}, key=len, reverse=True), stand_in]


def _places(vault: Vault, held: str, shown: str) -> dict[str, list[_Place]]:
    """The places of each stand-in in the text the model saw, as far as the file can be followed in it."""
    found: dict[str, list[_Place]] = {}
    seen = at = 0
    for match in _PLACE_RE.finditer(shown):
        between, quote, stand_in = shown[seen : match.start()], match["q"] or "", match["quoted"] or match["bare"]
        at += len(between)
        if not held.startswith(between, at - len(between)):
            break
        for way in _ways(vault, stand_in):
            alone = way.isdigit() and not held.startswith(quote, at)
            written = way if alone else quote + way + quote
            if held.startswith(written, at):
                found.setdefault(stand_in, []).append(_Place(match.start(), match.end(), way, alone))
                at += len(written)
                break
        else:
            break
        seen = match.end()
    return found


def _alike(one: str, other: str) -> int:
    return len(os.path.commonprefix([one, other]))


def _readings(match: re.Match[str], value: str) -> list[Callable[[str], str]]:
    """How an address may read what stands there, or nothing where a value is written as it is.

    A path may be a file's: only a sign that would cut it is escaped."""
    before = _BREAK_RE.split(match.string[max(match.start() - 8192, 0) : match.start()])[-1]
    if "://" in value and (not before or _SETTING_BEFORE_RE.fullmatch(match.string, 0, match.start())):
        return []  # an address of its own, whatever is added to it
    if (field := _FIELD_BEFORE_RE.fullmatch(before)) and _ADDRESS_WITHIN_RE.search(field[1]):
        return [lambda way: unquote_plus(unquote_plus(way)), unquote_plus]
    if field or _FIELD_AFTER_RE.match(match.string, match.end()):
        return [unquote_plus]
    in_a_path = "/" in before or _PATH_AFTER_RE.match(match.string, match.end())
    return [unquote] if "://" in before or (in_a_path and any(sign in value for sign in "/?#%")) else []


def _is_one_field(match: re.Match[str]) -> bool:
    """Whether a value or a string is one field and what stands there. It may be a form, or a cookie."""
    before, after = match.string[: match.start()], match.string[match.end() : match.end() + 1]
    return after in ("", '"', "'", "\\") and _ONE_FIELD_RE.search(before) is not None and "cookie" not in before[-60:].lower()


def _json_depth(match: re.Match[str], start: int) -> int:
    """How many times JSON escapes what stands there, in a value that starts at this place: a text of JSON may hold JSON."""
    if (quote := match["q"] or "").endswith('"'):
        return quote.count("\\").bit_length() + 1
    if not match.string[start:].lstrip().startswith(("{", "[")) or not (before := _QUOTE_BEFORE_RE.search(match.string, start, match.start())):
        return 0
    try:
        json.loads(match.string[start:])
    except ValueError:
        return 0
    return len(before[1]).bit_length() + 1


def _by_place(vault: Vault, held: str, match: re.Match[str], start: int = 0) -> str:
    """What replaces a stand-in of a ``.env``, in a value that starts at this place: what is around it tells how a value is written."""
    quote, stand_in = match["q"] or "", match["quoted"] or match["bare"]
    value = vault.fill(stand_in)
    if readings := _readings(match, value):
        ways = [way for way in _ways(vault, stand_in) if way != value and way in held]
        value = next((way for read in readings for way in ways if read(way) == value), value)
    for _ in range(_json_depth(match, start)):
        value = json.dumps(value, ensure_ascii=False)[1:-1]
    return quote + value + quote


def filled_anew(vault: Vault, value: str) -> str:
    return _PLACE_RE.sub(lambda match: _by_place(vault, "", match), value)


def _filler(vault: Vault, held: str, shown: str) -> Callable[[re.Match[str]], str]:
    """What replaces the stand-ins of a text by what stood at the place most like theirs."""
    places = _places(vault, held, shown)

    def written(match: re.Match[str]) -> str:
        text, quote, stand_in = match.string, match["q"] or "", match["quoted"] or match["bare"]
        before, after = text[max(match.start() - _AROUND, 0) : match.start()][::-1], text[match.end() : match.end() + _AROUND]

        def likeness(place: _Place) -> int:
            start, end = place.start, place.end
            return _alike(before, shown[max(start - _AROUND, 0) : start][::-1]) + _alike(after, shown[end : end + _AROUND])

        if place := max(places.get(stand_in, []), key=likeness, default=None):
            return place.held if place.alone else quote + place.held + quote
        ways = [way for way in _ways(vault, stand_in) if len(way) > 3]  # a shorter one is anywhere
        return quote + next(way for way in [vault.fill(stand_in), *ways, stand_in] if way in held or way == stand_in) + quote

    return written


@dataclass
class _Setting:
    """A line of a ``.env``: what the model saw after its name, and the places of the values in it."""

    key: str
    shown: str
    places: list[_Place]


def _setting(vault: Vault, held: str, shown: str) -> _Setting | None:
    """What a line of the file, and the same line as the model saw it, tell about its values."""
    from ..checks.secrets import _parse_dotenv_line

    pair, seen = _parse_dotenv_line(held), _parse_dotenv_line(shown)
    if not pair or not seen:
        return None
    return _Setting(pair[0], seen[1], [place for places in _places(vault, pair[1], seen[1]).values() for place in places])


def _as_there(vault: Vault, settings: list[_Setting], keys: set[str], key: str, match: re.Match[str], start: int) -> str | None:
    """What the file has for a value after the same text, as in a line that was edited, copied or renamed."""
    ways = _ways(vault, match["quoted"] or match["bare"])
    before, after = match.string[start : match.start()], match.string[match.end() :]
    found = []
    for setting in settings:
        own = setting.key == key
        for place in setting.places:
            there = setting.shown[: place.start]
            alike = _alike(before[::-1], there[::-1])
            # A whole value has nothing around it: only its name tells that it is the same.
            same = before == there and (before or (after == setting.shown[place.end :] and (after or own or setting.key not in keys)))
            if place.held in ways and (same or alike >= 8):
                found.append((before == there and after == setting.shown[place.end :], alike, own, place))
    if not found:
        return None
    place = max(found, key=lambda one: one[:3])[3]
    quote = "" if place.alone else match["q"] or ""
    return quote + place.held + quote


def put_back(vault: Vault, mask: Callable[[str], str], name: str, held: str, text: str) -> str:
    """The text the model made of a file, with the file's own values. A value the file does not hold stays hidden."""
    if not STAND_IN_RE.search(text):
        return text
    shown = mask(held)
    if not _is_dotenv_style(name):
        return _PLACE_RE.sub(_filler(vault, held, shown), text)
    lines = statements(held)
    if len(seen := statements(shown)) != len(lines):
        seen = [mask(line) for line in lines]
    kept = {mask(line): line for line in lines} | dict(zip(seen, lines, strict=True))
    values = "".join(f"\n{key}={value}" for key, value in filter(None, map(_parse_dotenv_line, lines)))
    fill = _filler(vault, values, vault.without_known(values))  # a value hidden whole would hide how it spells another
    settings = [setting for line, one in zip(lines, seen, strict=True) if (setting := _setting(vault, line, one))]
    keys = {pair[0] for line in statements(text) if (pair := _parse_dotenv_line(line))}

    def line(text: str) -> str:
        if text in kept:
            return kept[text]
        if not (pair := _parse_dotenv_line(text)):
            return filled_line(text, lambda value: _PLACE_RE.sub(fill, value))
        lead = f"\n{pair[0]}="

        def written(match: re.Match[str]) -> str:
            if (there := _as_there(vault, settings, keys, pair[0], match, len(lead))) is not None:
                return there
            alike = fill(match)  # the stand-in itself when the file does not hold the value
            is_a_form = _is_one_field(match) and vault.fill(match[0]) == unquote_plus(alike) != alike
            if is_a_form or alike == match[0] or (match["q"] and alike.isdigit()):
                return alike
            return _by_place(vault, values, match, len(lead))

        return filled_line(text, lambda value: _PLACE_RE.sub(written, lead + value)[len(lead) :])

    return each_statement(text, line)
