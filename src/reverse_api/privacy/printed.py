"""What a command prints with no name beside it, when the command itself names a credential."""

from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

from .judging import is_generated, names_a_credential

if TYPE_CHECKING:
    from .masking import Masker

_CAPTURE_WORDS = (".har", "/har/", "/messages/")
_WORD_RE = re.compile(r"(?<![\w$-])[A-Za-z_$][\w$-]{2,63}+")
# A session is most often the HTTP client's own: requests.Session().
_COMMON_NAMES = frozenset({"session", "sessions", "auth", "cookies", "pass"})
# A value that stands by itself: between spaces, quotes or brackets, and no part of an address, a path or a number.
_ALONE_RE = re.compile(r"""(?<![^\s"'`=:,(\[{<>])(?P<value>[\w+/~-][\w+/.~-]{30,4096}+={0,2})(?![^\s"'`,;)\]}<>])""")
_LABEL_RE = re.compile(r"""(?P<label>[\w$.-]{1,64})["'`]?\s{0,4}[:=]\s{0,4}[\[({]{0,3}\s{0,4}["'`]?$""")
_OTHER_LABEL_RE = re.compile(
    r"""(?i)(?:ids?|keys?_?hash|hash(?:es)?|sha\d*|md5|digest|checksum|integrity|etag|commit|tree|parent|index|cursor|next|prev|previous|page|after|before"""
    r"""|version|build|url|uri|href|src|link|path|file|image|slug|query|name|title|text|ref|sku|code|key|handle)$"""
)
# The public key of a page's captcha.
_PUBLIC_RE = re.compile(r"6L[\w-]{38}")
_FEW = 5
"""More of them are the records of a list, not the credentials of a page."""


ALL, ALONE = "--all", "--alone"
"""What more to mask in what a command prints: all a site's page may hold, and values with no name beside them."""


def options_for(command: str, given: str = "") -> list[str]:
    """How to mask what a tool answers, by the command it was given and the rest of what it was given."""
    names = {name for name in _WORD_RE.findall(command) if name.lower() not in _COMMON_NAMES}
    # A Windows path has backslashes, two of each in JSON.
    reads_a_capture = any(word in re.sub(r"\\+", "/", text.lower()) for word in _CAPTURE_WORDS for text in (command, given))
    return [*([ALL] if reads_a_capture else []), *([ALONE] if any(names_a_credential(name) for name in names) else [])]


def _reads_as_text(value: str) -> bool:
    """Whether it is text in base64, such as the identifier of a record or where a list goes on."""
    try:
        plain = base64.b64decode(value.replace("-", "+").replace("_", "/") + "=" * (-len(value) % 4), validate=True)
    except (binascii.Error, ValueError):
        return False
    return sum(32 <= byte < 127 for byte in plain) >= len(plain) * 0.9


def _is_drawn(value: str) -> bool:
    """Whether it is drawn from small letters, capitals and digits: a hash or a UUID has one case, a slug has words."""
    kinds = any(c.islower() for c in value), any(c.isupper() for c in value), any(c.isdigit() for c in value)
    if not all(kinds) or _PUBLIC_RE.fullmatch(value) or value.count("/") * 12 > len(value):
        return False
    return is_generated(value) and not _reads_as_text(value)


def without_values_alone(text: str, hide: Callable[[str, str], str]) -> str:
    """The text without the generated values that stand by themselves, unless a label says they are something else."""
    found = {}
    for match in _ALONE_RE.finditer(text):
        label = _LABEL_RE.search(text, max(match.start() - 80, 0), match.start())
        if _is_drawn(match["value"]) and not (label and _OTHER_LABEL_RE.search(label["label"])):
            found[match.start()] = match
    if not found or len({match["value"] for match in found.values()}) > _FEW:
        return text
    parts, kept = [], 0
    for start, match in found.items():
        parts += [text[kept:start], hide(match["value"], "printed")]
        kept = match.end()
    return "".join(parts) + text[kept:]


def mask_for(masker: Masker, options: list[str]) -> Callable[[str], str]:
    """What masks a tool's answer, with the options from ``options_for``."""
    mask = masker.text if ALL in options else masker.known
    if ALONE not in options:
        return mask
    return lambda text: without_values_alone(mask(text), masker.vault.hide)
