"""Finds the credentials a text shows without a field of their own: a sentence, a private key, the address of a database."""

from __future__ import annotations

import re
from collections.abc import Callable

from .judging import holds_value, is_generated, is_told

Hide = Callable[[str, str], str]

_E = r"(?:é|e|\\{1,7}u00e9|&eacute;|&\#233;)"
_E_GRAVE = r"(?:è|e|\\{1,7}u00e8|&egrave;|&\#232;)"
_OF = r"(?:de\s|d(?:['’]|\\{1,7}u(?:0027|2019)|&(?:\#39|\#x27|apos|rsquo);)\s?)"
_IS = r"\b(?:is|est)\b"
# What stands between the name of a credential and its value on a page: tags, quotes, a colon, a verb.
_GAP = rf"""(?P<gap>(?:\s|&nbsp;|\\{{1,7}}[nrt"/]|<[^<>]{{1,200}}>|\\{{1,7}}u003c[^<>\\]{{1,200}}\\{{1,7}}u003e|[:"'`*“”«»]|{_IS}){{1,16}}+)"""
_KEY_RE = re.compile(
    rf"""(?i)(?<![\w$.-])(?:(?:api|access|secret|private|auth|licen[sc]e)[\s_-](?:key|token|secret)|token|secret|jeton(?:\s{_OF}\w{{2,20}})?"""
    rf"""|cl{_E}\s(?:{_OF})?(?:api|acc{_E_GRAVE}s|secr{_E_GRAVE}te|priv{_E}e)){_GAP}(?P<value>[\w+/.~=-]{{16,512}})"""
)
_PASSWORD_RE = re.compile(rf"""(?i)(?<![\w$.-])(?:password|passphrase|passcode|mot\sde\spasse|mdp){_GAP}(?P<value>[^\s"'`<>\\,«»“”]{{6,128}})""")
_ONE_TIME = (
    rf"""(?:(?:verification|security|log-?in|sign-?in|one-time|single-use|confirmation|authentication)\s(?:pass)?code|one-time\spassword"""
    rf"""|code\s{_OF}(?:v{_E}rification|s{_E}curit{_E}|connexion|confirmation|validation|authentification))"""
)
_CODE = r"(?P<value>\d{4,8}|\d{3}[ -]\d{3})(?![\w-]|[.,:]\d)"
_CODE_RE = re.compile(rf"(?i)(?<![\w$.-])(?:{_ONE_TIME}|your\scode|votre\scode|otp){_GAP}{_CODE}")
_CODE_FIRST_RE = re.compile(rf"(?i)(?<![\w.,:/-]){_CODE}\s(?:is\syour|est\svotre)\s(?:[\w.-]{{1,24}}\s){{0,2}}{_ONE_TIME}")
_LINKED_RE = re.compile(rf"(?i):|{_IS}")
# What each of these patterns starts with, in lowercase: a new alternative needs its start here too.
_KEY_STARTS = ("api", "access", "secret", "private", "auth", "licen", "token", "jeton", "cle", "clé", "cl\\", "cl&")
_PASSWORD_STARTS = ("password", "passphrase", "passcode", "mot", "mdp")
_CODE_STARTS = (
    "verification", "security", "login", "log-in", "signin", "sign-in", "one-time", "single-use", "confirmation", "authentication",
    "code", "your", "votre", "otp",
)
# "12345678 is your" and "123 456 est votre": how far before the last word the code may start.
_CODE_BEFORE = range(8, 14)

# Up to the quote or the dashes that end it, or to where the text was cut.
_PRIVATE_KEY_RE = re.compile(r"""-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY(?: BLOCK)?-----(?P<body>.{16,16384}?)(?=-----|["'`<]|\Z)""", re.S)
_KEY_LINE_RE = re.compile(r"(?:(?<![\w+/=\\])|\\{1,7}[nr])(?P<value>(?:[A-Za-z0-9+]|\\{0,7}/){6,}={0,2})(?![\w+/=:,-])")
_ESCAPED_SLASH_RE = re.compile(r"\\+/")
_IN_ADDRESS_RE = re.compile(
    r"""(?<=[A-Za-z0-9]):(?:\\{0,7}/){2}(?P<user>[^\s/@:"'<>\\]{0,256}):(?P<value>[^\s/@"'<>\\]{1,256})@(?=[\w\[])"""
)


def _put(match: re.Match[str], value: str) -> str:
    start = match.start()
    return match[0][: match.start("value") - start] + value + match[0][match.end("value") - start :]


def _sub_near(pattern: re.Pattern[str], words: tuple[str, ...], put: Callable[[re.Match[str]], str], text: str, before: range = range(1)) -> str:
    """``pattern.sub``, tried only ``before`` one of the words: finding these takes far less than trying the pattern at every letter."""
    low = text.lower()
    if len(low) != len(text) or "ſ" in low or "ı" in low:  # also an s and an i to the pattern, but not to lower()
        return pattern.sub(put, text)
    starts: set[int] = set()
    for word in words:
        at = low.find(word)
        while at >= 0:
            starts.update(at - back for back in before)
            at = low.find(word, at + 1)
    parts, kept = [], 0
    for start in sorted(starts):
        if start >= kept and (match := pattern.match(text, start)):
            parts += [text[kept:start], put(match)]
            kept = match.end()
    return "".join(parts) + text[kept:] if parts else text


def _private_key(match: re.Match[str], hide: Hide) -> str:
    """Line by line: each keeps its place, however the text writes the end of a line."""
    lines = [_ESCAPED_SLASH_RE.sub("/", line["value"]) for line in _KEY_LINE_RE.finditer(match["body"])]
    if not any(is_generated(line.lstrip("/")) for line in lines):
        return match[0]
    body = _KEY_LINE_RE.sub(lambda m: _put(m, hide(_ESCAPED_SLASH_RE.sub("/", m["value"]), "private_key")), match["body"])
    return match[0][: match.start("body") - match.start()] + body


def without_told(text: str, hide: Hide, sits: Callable[[str], bool], *, literal: bool = False) -> str:
    """``literal`` when the text may be code, whose variables and examples stay; ``sits`` tells a value from them."""

    def key(m: re.Match[str]) -> str:
        value = m["value"].rstrip(".")
        return _put(m, hide(value, "api_key") + m["value"][len(value) :]) if is_generated(value) else m[0]

    def password(m: re.Match[str]) -> str:
        value = m["value"].rstrip(".;:)")
        spoken = re.search(_IS, m["gap"], re.I) is not None
        if not (_LINKED_RE.search(m["gap"]) and is_told(value, spoken=spoken)):
            return m[0]
        return _put(m, hide(value, "password") + m["value"][len(value) :])

    def address(m: re.Match[str]) -> str:
        value = m["value"]
        return _put(m, hide(value, "password")) if (sits(value) if literal else holds_value("password", value)) else m[0]

    def code(m: re.Match[str]) -> str:
        return _put(m, hide(m["value"], "code")) if "gap" not in m.groupdict() or _LINKED_RE.search(m["gap"]) else m[0]

    if "PRIVATE KEY" in text:
        text = _PRIVATE_KEY_RE.sub(lambda m: _private_key(m, hide), text)
    if "@" in text:
        text = _IN_ADDRESS_RE.sub(address, text)
    text = _sub_near(_KEY_RE, _KEY_STARTS, key, text)
    text = _sub_near(_PASSWORD_RE, _PASSWORD_STARTS, password, text)
    if not literal:
        text = _sub_near(_CODE_RE, _CODE_STARTS, code, text)
        text = _sub_near(_CODE_FIRST_RE, ("your", "votre"), code, text, _CODE_BEFORE)
    return text
