"""Puts the values a file holds back in what the model made of it, each written as it was at that place."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass

from ..checks.secrets import _is_dotenv_style, _parse_dotenv_line
from .env_lines import each_statement, filled_line, statements
from .vault import STAND_IN_RE, Vault, spellings

# With its quotes: a number in JSON gets them with its stand-in.
_PLACE_RE = re.compile(rf"""(?P<q>\\{{0,7}}["'])(?P<quoted>{STAND_IN_RE.pattern})(?P=q)|(?P<bare>{STAND_IN_RE.pattern})""")
_AROUND = 200
_IN_AN_ADDRESS_RE = re.compile(r"""(?:://|[?&])[^\s"'<>]{0,8192}\Z""")
_IN_A_PATH_RE = re.compile(r"""/[^\s"'<>]{0,8192}\Z""")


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


def _needs_escapes(text: str, end: int, value: str) -> bool:
    """Whether an address writes the value that stands there with escapes. A path takes most as they are, and it may be a file's."""
    if _IN_AN_ADDRESS_RE.search(text, 0, end):
        return True
    return any(sign in value for sign in "/?#%") and _IN_A_PATH_RE.search(text, 0, end) is not None


def _filler(vault: Vault, held: str, shown: str) -> Callable[..., str]:
    """What replaces the stand-ins of a text by what stood at the place most like theirs.

    ``earlier`` is what the text was, when that is known: a value it did not hold, with nothing around it alike,
    is written as it is."""
    places = _places(vault, held, shown)

    def written(match: re.Match[str], earlier: str | None) -> str:
        text, quote, stand_in = match.string, match["q"] or "", match["quoted"] or match["bare"]
        before, after = text[max(match.start() - _AROUND, 0) : match.start()][::-1], text[match.end() : match.end() + _AROUND]

        def likeness(place: _Place) -> int:
            start, end = place.start, place.end
            return _alike(before, shown[max(start - _AROUND, 0) : start][::-1]) + _alike(after, shown[end : end + _AROUND])

        place = max(places.get(stand_in, []), key=likeness, default=None)
        value = vault.fill(stand_in)
        if place and earlier is not None and stand_in not in earlier and not likeness(place) and not _needs_escapes(text, match.start(), value):
            return quote + value + quote
        if place:
            return place.held if place.alone else quote + place.held + quote
        ways = [way for way in _ways(vault, stand_in) if len(way) > 3]  # a shorter one is anywhere
        return quote + next(way for way in [value, *ways, stand_in] if way in held or way == stand_in) + quote

    return lambda text, earlier=None: _PLACE_RE.sub(lambda match: written(match, earlier), text)


def put_back(vault: Vault, mask: Callable[[str], str], name: str, held: str, text: str) -> str:
    """The text the model made of a file, with the file's own values. A value the file does not hold stays hidden."""
    if not STAND_IN_RE.search(text):
        return text
    shown = mask(held)
    if not _is_dotenv_style(name):
        return _filler(vault, held, shown)(text)
    kept = {mask(line): line for line in statements(held)}
    pairs = [pair for line in statements(held) if (pair := _parse_dotenv_line(line))]
    values = "".join(f"\n{key}={value}" for key, value in pairs)
    fill = _filler(vault, values, mask(values))
    earlier = {key: mask(value) for key, value in pairs}
    whole = {(key, mask(f"{key}={value}").removeprefix(f"{key}=")) for key, value in pairs}

    def line(text: str) -> str:
        if text in kept:
            return kept[text]
        pair = _parse_dotenv_line(text)
        if pair and STAND_IN_RE.fullmatch(pair[1]) and pair not in whole:  # another line may hold it as an address writes it
            return filled_line(text, vault.fill) if pair[1] in shown else text
        lead, was = (f"\n{pair[0]}=", earlier.get(pair[0], "")) if pair else ("", None)
        return filled_line(text, lambda value: fill(lead + value, was)[len(lead) :])

    return each_statement(text, line)
