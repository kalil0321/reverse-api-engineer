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
_FIELD_BEFORE_RE = re.compile(r".*[?&][\w.%\[\]-]{1,128}=[^&]*")
_FIELD_AFTER_RE = re.compile(r"&[\w.%\[\]-]{1,128}=")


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


def _read_as(match: re.Match[str], value: str) -> Callable[[str], str] | None:
    """How an address reads what stands there, or None where a value is written as it is.

    A path may be a file's: only a sign that would cut it is escaped."""
    before = _BREAK_RE.split(match.string[max(match.start() - 8192, 0) : match.start()])[-1]
    if _FIELD_BEFORE_RE.fullmatch(before) or _FIELD_AFTER_RE.match(match.string, match.end()):
        return unquote_plus
    cuts = any(sign in value for sign in "/?#%")
    return unquote if "://" in before or (cuts and "/" in before) else None


def _writer(vault: Vault, held: str) -> Callable[[re.Match[str]], str]:
    """What replaces a stand-in new to a line of a ``.env``: its place tells how the value is written, and not the other lines."""

    def written(match: re.Match[str]) -> str:
        quote, stand_in = match["q"] or "", match["quoted"] or match["bare"]
        value = vault.fill(stand_in)
        if read := _read_as(match, value):
            value = next((way for way in _ways(vault, stand_in) if way != value and way in held and read(way) == value), value)
        elif quote.endswith('"'):
            for _ in range(quote.count("\\").bit_length() + 1):  # JSON, or JSON in a text of JSON
                value = json.dumps(value, ensure_ascii=False)[1:-1]
        return quote + value + quote

    return written


def filled_anew(vault: Vault, value: str) -> str:
    return _PLACE_RE.sub(_writer(vault, ""), value)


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


def put_back(vault: Vault, mask: Callable[[str], str], name: str, held: str, text: str) -> str:
    """The text the model made of a file, with the file's own values. A value the file does not hold stays hidden."""
    if not STAND_IN_RE.search(text):
        return text
    shown = mask(held)
    if not _is_dotenv_style(name):
        return _PLACE_RE.sub(_filler(vault, held, shown), text)
    kept = {mask(line): line for line in statements(held)}
    pairs = [pair for line in statements(held) if (pair := _parse_dotenv_line(line))]
    values = "".join(f"\n{key}={value}" for key, value in pairs)
    fill, fill_anew = _filler(vault, values, mask(values)), _writer(vault, values)

    def line(text: str) -> str:
        if text in kept:
            return kept[text]
        if not (pair := _parse_dotenv_line(text)):
            return filled_line(text, lambda value: _PLACE_RE.sub(fill, value))
        was = "".join(f"\n{key}={value}" for key, value in pairs if key == pair[0])
        lead, was_shown = f"\n{pair[0]}=", mask(was)
        fill_again = _filler(vault, was, was_shown)

        def written(match: re.Match[str]) -> str:
            if (match["quoted"] or match["bare"]) in was_shown:
                return fill_again(match)
            return match[0] if fill(match) == match[0] else fill_anew(match)

        return filled_line(text, lambda value: _PLACE_RE.sub(written, lead + value)[len(lead) :])

    return each_statement(text, line)
