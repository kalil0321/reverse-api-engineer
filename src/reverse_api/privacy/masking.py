"""Finds the credentials in what a browser shows, and puts their stand-ins in their place."""

from __future__ import annotations

import base64
import binascii
import html
import json
import re
from collections.abc import Callable, Iterable
from functools import lru_cache
from typing import Any
from urllib.parse import unquote_plus

from ..checks.secrets import _BEARER_RE, _JWT_RE, _PREFIX_PATTERNS, _preceding_slashes
from .json_lines import in_its_lines
from .judging import (
    commonly_names_a_password,
    holds_value,
    in_words,
    is_code,
    is_generated,
    is_literal,
    is_saved_credential,
    is_written_out,
    last_name,
    names_a_credential,
    names_a_password,
    signs_in,
)
from .multipart import WITHHELD, masked_form
from .prose import without_told
from .sign_in import SignIns, basic, recorded, without_password
from .vault import STAND_IN_RE, Found, Vault, in_every_text, spellings

_KEY_STARTS = ("AKIA", "gh", "xox", "AIza", "sk-")
_HAR_KEYS = frozenset({"url", "redirectURL", "queryString", "postData", "content"})
_COOKIE_HEADERS = frozenset({"cookie", "set-cookie", "set-cookie2"})
_AUTH_HEADERS = frozenset({"authorization", "proxy-authorization"})
_SCHEMES = frozenset({"bearer", "basic", "digest", "token", "apikey", "negotiate"})

_HEADER_LINE_RE = re.compile(r"(?m)^(?P<lead>[ \t>*<-]{0,16})(?P<name>[A-Za-z][\w-]{1,63})(?P<sep>[ \t]{0,4}:[ \t]{0,4})(?P<value>\S[^\r\n]*)")
_HEADER_SOURCE_RE = re.compile(
    r"""(?:str|string|bytes|Optional|None|dict|list)\b|[A-Z][A-Z0-9]+(?:_[A-Z0-9]+)+$|(?:[\w-]+[ =])?(?:[$<{`]|(?:process\.env|os\.environ)\b)"""
)
# A field's name and the opening quote of its value; the quotes carry backslashes when the JSON is itself in a string.
_FIELD_RE = re.compile(r"""(?<![\w.-])(?P<around>\\{0,7}["']|)(?P<name>[\w.$:-]{2,64})(?P=around)\s{0,8}:\s{0,8}(?P<q>\\{0,7}["'])""")
_NUMBER_RE = re.compile(r"""(?P<lead>(?P<q>\\{0,7}["'])(?P<name>[\w.$:-]{2,64})(?P=q)\s{0,8}:\s{0,8})(?P<value>\d{4,64})(?![\w.+-])""")
_SHORT = 2_000
_LONGEST_VALUE = 65_536
_WORD_RE = re.compile(r"[^\s,\"']+")
_NEXT_COOKIE_RE = re.compile(r"(\n|,\s{0,4}(?=[^\s;,=]{1,128}=))")
_ESCAPE_REST_RE = re.compile(r"^(?:u0022|u0027|(?:25){0,3}(?:2[0267]|3[AaFfDd]|7[Bb]))")
_ASSIGNED_RE = re.compile(
    r"""(?<![\w$"'-])(?P<name>[A-Za-z_$][\w$]{1,63}+)(?P<sep>\s{0,4}[:=]\s{0,4})(?P<q>["'`])(?P<value>[^"'`\\\n]{6,8192})(?P=q)"""
)
_PARAMETER_RE = re.compile(r"""(?m)(?P<lead>^|[?&;#]|&amp;|\\u0026)(?P<name>[\w.$\[\]%+-]{2,64})=(?P<value>[^&\s"'<>#;\\]{1,8192})""")
# A tag as HTML has it, in a text of JSON (backslashes, \\u003c) or of another tag (&lt;).
_OPENS, _CLOSES = r"(?:<|\\{1,7}u003c|&(?:amp;)?lt;)", r"(?:>|\\{1,7}u003e|&(?:amp;)?gt;)"
_TAG_RE = re.compile(rf"{_OPENS}(?:input|meta)\b(?P<inside>(?:[^<>&\\]|(?!{_OPENS}|{_CLOSES})[&\\]){{1,8192}}+){_CLOSES}", re.I)
_TAG_QUOTE = r"""\\{0,7}(?:["']|u002[27])|&(?:amp;)?(?:quot|apos|\#34|\#39|\#x27);"""
_ATTRIBUTE_RE = re.compile(
    rf"""(?P<name>[\w-]{{1,32}})\s{{0,4}}(?:=|\\{{1,7}}u003[dD])\s{{0,4}}(?:(?P<q>{_TAG_QUOTE})(?P<value>.*?)(?P=q)|(?P<bare>[^\s"'<>]+))""", re.S
)
_STARTS_A_TAG = ("<", "u003", "&lt;", "&amp;lt;")
# What may stand between a name and its value: quotes, a colon, an equals sign, a tab, and the ways they are escaped.
_BETWEEN = r"""(?:[\s"'`\\:=,()\[\]>|]|&(?:quot|\#34|\#x27|\#39);|u00(?:22|27|3[dDaA])|%(?:25){0,3}(?:2[027]|3[aAdD]|5[bB])|\bb(?=['"]))"""
_NEAR_RE = re.compile(
    rf"""(?<![\w$.-])(?P<name>(?:(?:[Aa][Pp][Ii]|[Ss]ecret) )?[\w$.-]{{2,64}}+)(?P<sep>{_BETWEEN}{{1,16}}+)"""
    r"""(?P<value>[\w+/.~!-]{16,8192}+(?:(?:=|%3[dD]|%2[bBfF])[\w+/.~!-]{0,8192}+){0,64})"""
)
_NAME_RE = re.compile(rf"""(?<![\w$.-])(?P<name>[\w$.-]{{2,64}}+){_BETWEEN}{{1,16}}+""")
_VARIABLE_RE = re.compile(r"""(?m)^(?:[\w./-]{1,256}:\d{1,9}:|[+>-])?\s{0,16}(?:export\s{1,8})?[A-Z][A-Z0-9_]{1,127}=["']?""")
# What follows a variable or a function of a program.
_CODE_RE = re.compile(r"[ \t]{1,8}=(?![=>])|=(?![=>\s]|\Z)|[(\[]|\.[A-Za-z_]")
_COOKIES_RE = re.compile(
    rf"""(?i)(?P<name>(?:set-)?cookie)s?{_BETWEEN}{{1,16}}+"""
    r"""(?P<value>[^\s=;,"'<>()]{1,128}+=[^\r\n"'\]>|]{6,8192})"""
)
_COOKIE_OPTION_RE = re.compile(r"""(?P<lead>\s(?:-b|--cookie)[ =]{1,4}(?P<q>["']))(?P<value>[^"'\r\n]{6,8192})(?P=q)""")
_USER_OPTION_RE = re.compile(r"""(?P<lead>\s(?:-u|--user|--proxy-user)[ =]{1,4}["']?[^\s:"']{1,256}:)(?P<value>[^\s"']{6,1024})""")
_COOKIE_OBJECT_RE = re.compile(r"""(?P<lead><Cookie\s(?P<name>[^\s=<>]{1,128})=)(?P<value>[^\s<>]{6,8192})""")
_COOKIE_FILE_RE = re.compile(
    r"""(?m)^(?P<lead>(?:\#HttpOnly_)?[\w.-]{1,253}\t(?:TRUE|FALSE)\t[^\t\n]{1,1024}\t(?:TRUE|FALSE)\t\d{1,16}\t(?P<name>[^\t\n]{1,256})\t)(?P<value>[^\r\n]{6,8192})"""
)
_QUOTE = r"""\\{0,7}["']"""
_NAMED_VALUE_RE = re.compile(
    rf"""\b(?P<lead>name(?:{_QUOTE})?\s{{0,4}}[:=]\s{{0,4}}{_QUOTE}(?P<name>[^"'\\\n]{{1,128}}){_QUOTE}\s{{0,64}},\s{{0,64}}(?:{_QUOTE})?value(?:{_QUOTE})?\s{{0,4}}[:=]\s{{0,4}}(?P<q>{_QUOTE}))"""
    r"""(?P<value>[^"'\\\n]{6,8192})(?P=q)(?P<cookie>[^{}]{0,200}?\bdomain)?"""
)
_VALUE_NAMED_RE = re.compile(
    rf"""\b(?P<lead>value(?:{_QUOTE})?\s{{0,4}}[:=]\s{{0,4}}(?P<q>{_QUOTE}))(?P<value>[^"'\\\n]{{6,8192}})"""
    rf"""(?P<between>(?P=q)\s{{0,64}},\s{{0,64}}(?:{_QUOTE})?name(?:{_QUOTE})?\s{{0,4}}[:=]\s{{0,4}}(?P=q)(?P<name>[^"'\\\n]{{1,128}})(?P=q))(?P<cookie>[^{{}}]{{0,200}}?\bdomain)?"""
)
_BESIDE_A_NAME = (("<Cookie ", _COOKIE_OBJECT_RE), ("\t", _COOKIE_FILE_RE), ("value", _NAMED_VALUE_RE), ("value", _VALUE_NAMED_RE))
_PASSWORD_BOX_RE = re.compile(
    r"""(?im)^(?P<lead>[^\n]{0,200}\btextbox "[^"\n]{0,80}pass(?:word|code|phrase)[^"\n]{0,80}"[^\n]{0,200}?(?:value="|\]: "?))"""
    r"""(?P<value>[^"\n]+)"""
)
# Not what follows ? or &: a parameter of an address is no cookie.
_COOKIE_PAIR_RE = re.compile(r"""(?<![\w.$%*!?&-])(?P<name>[\w.$%*!-]{1,128}+)=(?P<value>[^;,\s"'\\]{1,8192})""")


def _in_fields(text: str, hide: Callable[[str, str], str | None]) -> str:
    """The text with each quoted value of a named field replaced by what ``hide`` gives for its name and value."""
    parts, at, kept = [], 0, 0
    while field := _FIELD_RE.search(text, at):
        start, quote = field.end(), field["q"]
        at = start - len(quote)  # the value may hold fields of its own
        end = start
        while (end := text.find(quote, end, start + _LONGEST_VALUE)) > start and _preceding_slashes(text, end, start) % (2 * len(quote)):
            end += len(quote)  # a quote inside the value
        if end <= start or (hidden := hide(field["name"], text[start:end])) is None:
            continue
        parts += [text[kept:start], hidden]
        at = kept = end
    return "".join(parts) + text[kept:]


def _put(match: re.Match[str], group: str | int, value: str) -> str:
    """What a pattern matched, with one of its groups replaced."""
    start = match.start()
    return match[0][: match.start(group) - start] + value + match[0][match.end(group) - start :]


def _unescaped(value: str) -> str:
    try:
        return str(json.loads(f'"{value}"'))
    except ValueError:
        return value


def _as_read(value: str) -> str:
    """An attribute's value without the escapes of the JSON, or of the page, that quotes it."""
    for _ in range(3):
        if "\\" not in value or (plain := _unescaped(value)) == value:
            break
        value = plain
    for _ in range(2):
        value = html.unescape(value)
    return value


def _as_sent(name: str, value: str) -> str:
    """A parameter's value as the client gives it to its HTTP library, which encodes it again."""
    plain = unquote_plus(value)
    if plain == value or STAND_IN_RE.search(value) or (" " in plain and not names_a_password(name)):
        return value
    return plain if value in spellings(plain) else value


def _header(name: str) -> bool:
    low = name.lower()
    return low in _COOKIE_HEADERS or low in _AUTH_HEADERS or (low.startswith("x-") and names_a_credential(low))


def _is_code(name: re.Match[str], end: int) -> bool:
    """Whether the word after a name, up to ``end``, is a program's own: ``password = password or ...``, ``(password): data = ...``."""
    text, start = name.string, name.end()
    if text[start - 1] in "\"'`":
        return False
    return text[start:end] == last_name(name["name"]) or _CODE_RE.match(text, end) is not None


@lru_cache(maxsize=4096)
def _may_name(name: str) -> bool:
    """Also ``pass``, which is a ticket elsewhere, and ``user[pass]``."""
    return names_a_credential(name) or names_a_password(last_name(name))


class Masker:
    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self.sign_ins = SignIns(vault)
        self._short: dict[str, str] = {}

    def _json_text(self, text: str, change: Callable[[Any], Any]) -> str | None:
        if text.lstrip()[:1] not in ("{", "[", '"'):
            return None
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return None
        shown = change(data)
        if data == shown:
            return text
        # Keep the file's spacing and escapes if the exact replacements give the same data.
        original = self.vault.without_known(text)
        try:
            if original != text and json.loads(original) == shown:
                return original
        except ValueError:
            pass
        written = in_its_lines(text, data, shown) if "\n" in text.strip() else None
        return written or text.replace(text.strip(), json.dumps(shown, ensure_ascii=text.isascii()), 1)

    def _sits(self, value: str) -> bool:
        """Whether what stands in a credential's place is one, in a text that may be code."""
        return is_literal(value) or self.vault.knows(value)

    def _signs_in(self, name: str, value: str) -> bool:
        """Whether a field holds a password that was learnt, however common it is."""
        return _may_name(name) and self.vault.knows(value)

    def cookies(self, value: str, *, literal: bool = False) -> str:
        """A Cookie header: the names stay, and the values too short to be a credential.

        ``literal`` when the text may be code, whose variables stay."""
        parts = []
        for part in value.split(";"):
            name, eq, held = part.partition("=")
            bare = held.strip().strip('"')
            hides = len(bare) >= 6 and (not literal or self._sits(bare))
            parts.append(name + eq + (held.replace(bare, self.vault.hide(bare, name.strip()), 1) if hides else held))
        return ";".join(parts)

    def set_cookie(self, value: str, *, literal: bool = False) -> str:
        """Set-Cookie headers, one a line or joined by commas: the attributes stay."""
        parts = _NEXT_COOKIE_RE.split(value)
        for at in range(0, len(parts), 2):
            pair, mark, attributes = parts[at].partition(";")
            parts[at] = self.cookies(pair, literal=literal) + mark + attributes
        return "".join(parts)

    def header(self, name: str, value: str, *, literal: bool = False) -> str:
        low = name.lower().lstrip(":")
        if low == "cookie":
            return self.cookies(value, literal=literal)
        if low in _COOKIE_HEADERS:
            return self.set_cookie(value, literal=literal)
        if low in _AUTH_HEADERS:
            scheme, space, credential = value.strip().partition(" ")
            if not space and not self._sits(scheme) and (value[-1:].isspace() or scheme.lower() in _SCHEMES):  # "Bearer " + token
                return value
            credential = credential if space else scheme
            if scheme.lower() == "basic" and not literal:
                self.sign_ins.learn(basic(credential))
            if literal and not any(self._sits(word) for word in _WORD_RE.findall(credential)):
                return value
            return scheme + space + self.vault.hide(credential, low) if space else self.vault.hide(scheme, low)
        if names_a_credential(low) and (low.startswith("x-") or holds_value(low, value)):
            return self.vault.hide(value, low) if not literal or self._sits(value) else value
        return value if literal else self._recognized(value)

    def known(self, text: str) -> str:
        """A text the site did not write alone, such as a command's output: the code in it stays as it is."""
        bare = text.strip()
        if bare and self.vault.knows(bare):
            return text.replace(bare, self.vault.hide(bare, "printed"), 1)
        if (shown := self._json_text(text, lambda data: self.without_known(self._json(data, "", False, literal=True)))) is not None:
            return shown
        text = masked_form(text, self.vault.hide, also=self._signs_in)
        # A saved credential may hold fields: it goes whole, before they are looked for.
        text = self.vault.without_known(text, phrases=True, also=self._plain_known(text))
        return str(self.without_known(self._sure(text, literal=True)))

    def _printed_header(self, name: str, value: str) -> str:
        return self.header(name, value, literal=_HEADER_SOURCE_RE.match(value) is not None)

    def _sure(self, text: str, *, literal: bool = False) -> str:
        """Without what is a credential by its own form, or by where it stands."""
        hide = self.vault.hide

        def field(name: str, value: str) -> str | None:
            if _header(name):
                return self._printed_header(name, value)
            plain = _unescaped(value)
            return hide(plain, name) if names_a_credential(name) and (self.vault.knows(plain) or is_written_out(name, plain)) else None

        def parameter(m: re.Match[str]) -> str:
            name, value = m["name"], m["value"]
            return _put(m, "value", hide(_as_sent(name, value), name)) if signs_in(name, value) else m[0]

        def line(m: re.Match[str]) -> str:
            name, value = m["name"], m["value"]
            if not _header(name):
                return m[0]
            return _put(m, "value", self._printed_header(name, value) if literal else self.header(name, value))

        def cookie(m: re.Match[str]) -> str:
            """A value beside a name, in what may be a cookie of the browser."""
            groups = m.groupdict()
            named = names_a_credential(m["name"]) and holds_value(m["name"], m["value"])
            is_cookie = "cookie" not in groups or groups["cookie"]
            return _put(m, "value", hide(m["value"], m["name"])) if (named or is_cookie) and (not literal or self._sits(m["value"])) else m[0]

        text = without_told(text, hide, self._sits, literal=literal)
        if "eyJ" in text:
            text = _JWT_RE.sub(lambda m: hide(m[0], "jwt"), text)
        text = _NUMBER_RE.sub(lambda m: self._number(m, literal), text)
        if "bearer" in text.lower():
            text = _BEARER_RE.sub(lambda m: _put(m, 1, hide(m[1], "bearer")) if is_literal(m[1]) else m[0], text)
        if any(start in text for start in _KEY_STARTS):
            for _, pattern in _PREFIX_PATTERNS:
                text = pattern.sub(lambda m: hide(m[0], "key"), text)
        text = _HEADER_LINE_RE.sub(line, text)
        if literal:
            text = _in_fields(text, field)
            text = _PARAMETER_RE.sub(parameter, text)
        if "ookie" in text or "OOKIE" in text:
            text = _COOKIES_RE.sub(lambda m: _put(m, "value", self.header(m["name"], m["value"], literal=True)), text)
        if "-b" in text or "--cookie" in text:
            text = _COOKIE_OPTION_RE.sub(lambda m: _put(m, "value", self.cookies(m["value"], literal=True)), text)
        if "-u" in text:
            text = _USER_OPTION_RE.sub(lambda m: _put(m, "value", hide(m["value"], "password")) if self._sits(m["value"]) else m[0], text)
        for sign, pattern in _BESIDE_A_NAME:
            if sign in text:
                text = pattern.sub(cookie, text)
        if any(start in text for start in _STARTS_A_TAG):
            text = _TAG_RE.sub(lambda m: self._tag(m, literal), text)
        return _NEAR_RE.sub(self._near, text)

    def without_known(self, value: Any) -> Any:
        """A text or decoded JSON without the values known from elsewhere, found late or early."""
        plain = self.vault.has_plain

        def change(text: str) -> str:
            if (shown := self._json_text(text, lambda data: in_every_text(data, change))) is not None:
                return shown
            return self.vault.without_known(text, also=self._plain_known(text) if plain else (), up_to_date=True)

        return in_every_text(value, change)

    def _without_passwords(self, text: str) -> str:
        """The text without the known passwords that are no plain word: what looks for fields would cut one."""
        if not self.vault.holds_phrase(text):
            return text
        return self.vault.without_known(text, phrases=True, also=self._plain_known(text), up_to_date=True)

    def _plain_known(self, text: str) -> list[Found]:
        """Where known values that are common words, such as a password made of them, stand as a credential."""
        if len(text) < 6 or not self.vault.may_hold_plain(text):
            return []
        # A text holds many names and few known values: judging a name comes last.
        places = {m.end(): m for m in _NAME_RE.finditer(text) if self.vault.plain_at(text, m.end()) and _may_name(m["name"])}
        found: list[Found] = []
        for start in sorted({*places, *(m.end() for m in _VARIABLE_RE.finditer(text))}):
            if (not found or start >= found[-1][1]) and (plain := self.vault.plain_at(text, start)):
                if start not in places or not _is_code(places[start], plain[0]):
                    found.append((start, *plain))
        return found

    def _number(self, match: re.Match[str], literal: bool) -> str:
        hidden = self._hidden_number(match["name"], match["value"], literal)
        return match[0] if hidden is None else match["lead"] + match["q"] + hidden + match["q"]

    def _hidden_number(self, name: str, value: str, literal: bool = False) -> str | None:
        """The stand-in for a number such as a PIN, under a credential's name."""
        named = names_a_credential(name) or commonly_names_a_password(in_words(name))
        is_one = named and is_saved_credential(name, value) and (is_code(name, value) or not (literal or len(value) < 6))
        return self.vault.hide(value, name) if is_one or self._signs_in(name, value) else None

    def _near(self, match: re.Match[str]) -> str:
        """A generated value right after the name of a credential, whatever the format."""
        name, value = match["name"], match["value"]
        if not names_a_credential(name) or not is_generated(value):
            return match[0]
        return _put(match, "value", self.vault.hide(value, _ESCAPE_REST_RE.sub("", name)))

    def text(self, text: str, *, cookies: bool = False) -> str:
        """What a page or a request holds, in any format. ``cookies`` when a script read the page's cookies."""
        return str(self.without_known(self._recognized(text, cookies=cookies)))

    def _recognized(self, text: str, *, cookies: bool = False) -> str:
        """A recording repeats the same headers and addresses in each request."""
        if len(text) < 6:
            return text
        cache = len(text) <= _SHORT and not cookies
        if cache and text in self._short:
            return self._short[text]
        masked = self._json_text(text, lambda data: self._json(data, "", cookies))
        if masked is None:
            masked = self._read(self._without_passwords(text), cookies)
        if cache:
            if len(self._short) > 20_000:
                self._short.clear()
            self._short[text] = masked
        return masked

    def _read(self, text: str, cookies: bool) -> str:
        def field(name: str, value: str) -> str | None:
            if _header(name):
                return self.header(name, value)
            return self.vault.hide(_unescaped(value), name) if names_a_credential(name) and holds_value(name, value) else None

        def assigned(m: re.Match[str]) -> str:
            if not (names_a_credential(m["name"]) and holds_value(m["name"], m["value"])):
                return m[0]
            return f"{m['name']}{m['sep']}{m['q']}{self.vault.hide(m['value'], m['name'])}{m['q']}"

        def parameter(m: re.Match[str]) -> str:
            name, value = unquote_plus(m["name"]), m["value"]
            if self._signs_in(name, plain := unquote_plus(value)):
                return _put(m, "value", self.vault.hide(plain, name))
            if signs_in(name, value) or (names_a_credential(name) and holds_value(name, value)):
                return _put(m, "value", self.vault.hide(_as_sent(name, value), name))
            return m[0]

        text = _in_fields(masked_form(text, self.vault.hide, also=self._signs_in), field)
        text = _ASSIGNED_RE.sub(assigned, text)
        text = _PARAMETER_RE.sub(parameter, text)
        if 'textbox "' in text:
            text = _PASSWORD_BOX_RE.sub(lambda m: m["lead"] + self.vault.hide(m["value"], "password"), text)
        if cookies:
            text = _COOKIE_PAIR_RE.sub(lambda m: f"{m['name']}={self.vault.hide(m['value'], m['name'])}" if len(m["value"]) >= 6 else m[0], text)
        return self._sure(text)

    def _tag(self, match: re.Match[str], literal: bool) -> str:
        """A page's own field for a token: ``<meta name="csrf-token" content="...">``."""
        found = {m["name"].lower(): m for m in _ATTRIBUTE_RE.finditer(match["inside"])}
        attributes = {name: _as_read(m["value"] or m["bare"] or "") for name, m in found.items()}
        name = next((attributes[key] for key in ("name", "id", "property", "http-equiv") if attributes.get(key)), "")
        held = next((key for key in ("content", "value") if attributes.get(key)), None)
        if held is None:
            return match[0]
        value, kind = attributes[held], "password" if attributes.get("type", "").lower() == "password" else name
        if literal and not self._sits(value):
            return match[0]
        if not signs_in(kind, value) and not (names_a_credential(kind) and holds_value(kind, value)):
            return match[0]
        inside = _put(found[held], "value" if found[held]["value"] else "bare", self.vault.hide(value, name or kind))
        start, end = found[held].span()
        return _put(match, "inside", match["inside"][:start] + inside + match["inside"][end:])

    def json(self, value: Any, *, cookies: bool = False) -> Any:
        """Decoded JSON, its shape unchanged."""
        return self.without_known(self._json(value, "", cookies))

    def _json(self, value: Any, name: str, cookies: bool, *, literal: bool = False) -> Any:
        low = name.lower()
        if isinstance(value, dict):
            item = {k: self._json(v, k, cookies, literal=literal) for k, v in value.items()}
            if isinstance(value.get("name"), str) and isinstance(value.get("value"), str):
                key, held = value["name"], value["value"]
                if cookies or low.endswith("cookies") or "domain" in value:
                    item["value"] = self.vault.hide(held, key) if len(held) >= 6 else held
                elif _header(key) or low.endswith("headers"):
                    item["value"] = self.header(key, held)
                elif names_a_credential(key) or self._signs_in(key, held):
                    item["value"] = self._json(held, key, cookies, literal=literal)
            return item
        if isinstance(value, list):
            return [self._json(v, name, cookies, literal=literal) for v in value]
        if isinstance(value, int) and not isinstance(value, bool):
            return value if (hidden := self._hidden_number(name, str(value), literal)) is None else hidden
        if not isinstance(value, str):
            return value
        if _header(name) and (low not in _AUTH_HEADERS or "=" in value or len(value.split()) <= 2):
            return self._printed_header(name, value) if literal else self.header(name, value)
        if name and self._signs_in(name, value):
            return self.vault.hide(value, name)
        if name and names_a_credential(name):
            if not literal and holds_value(name, value, decoded=True):
                return self.vault.hide(value, name)
            if literal and (self.vault.knows(value) or is_written_out(name, value) or is_generated(value)):
                return self.vault.hide(value, name)
        return self.known(value) if literal else self._recognized(value, cookies=cookies)

    def _message(self, message: dict[str, Any]) -> None:
        for key in message.keys() - _HAR_KEYS:
            message[key] = self._json(message[key], key, False)
        if isinstance(message.get("url"), str):
            message["url"] = self._recognized(message["url"])
        if isinstance(message.get("redirectURL"), str):
            message["redirectURL"] = self._recognized(message["redirectURL"])
        passwords = self.sign_ins.learn(recorded(message), str(message.get("url")))
        for parameter in message.get("queryString") or []:
            self._parameter(parameter)
        for content in (message.get("postData"), message.get("content")):
            if not isinstance(content, dict):
                continue
            for parameter in content.get("params") or []:
                self._parameter(parameter)
            if isinstance(content.get("text"), str):
                if str(content.get("mimeType")).lower().startswith(("text/css", "font/")):
                    continue
                content["text"] = self._body(
                    content["text"], content.get("encoding") == "base64", str(content.get("mimeType")), passwords
                )

    def _parameter(self, parameter: Any) -> None:
        if isinstance(parameter, dict) and isinstance(parameter.get("value"), str):
            name, value = str(parameter.get("name")), parameter["value"]
            hidden = signs_in(name, value) or self._signs_in(name, value) or (names_a_credential(name) and holds_value(name, value))
            parameter["value"] = self.vault.hide(value, name) if hidden else self._recognized(value)

    def _body(self, text: str, encoded: bool, mime: str, passwords: Iterable[str] = ()) -> str:
        def scrub(plain: str) -> str:
            shown = self._recognized(plain)
            for password in passwords:
                shown = without_password(shown, password, self.vault.hide(password, "password"))
            return shown

        if not mime.lower().startswith("multipart/"):
            return self._in_base64(text, scrub) if encoded else scrub(text)
        if encoded:
            try:
                text = base64.b64decode(text, validate=True).decode()
            except (binascii.Error, ValueError):
                return base64.b64encode(WITHHELD.encode()).decode()
        shown = scrub(masked_form(text, self.vault.hide, mime, also=self._signs_in))
        return base64.b64encode(shown.encode()).decode() if encoded else shown

    def _in_base64(self, text: str, mask: Callable[[str], str]) -> str:
        try:
            plain = base64.b64decode(text, validate=True).decode("utf-8")
        except (binascii.Error, ValueError):
            return text  # an image or another file
        return base64.b64encode(mask(plain).encode("utf-8", "surrogatepass")).decode()

    def _late(self, content: dict[str, Any]) -> None:
        """A body whose known values a search of its text would miss or break: in base64, or a number alone."""
        is_json = "json" in str(content.get("mimeType"))

        def mask(text: str) -> str:
            shown = str(self.without_known(text))
            return json.dumps(shown.strip()) if is_json and shown != text and text.strip().isdigit() else shown

        if content.get("encoding") == "base64":
            content["text"] = self._in_base64(content["text"], mask)
        elif is_json and content["text"].strip().isdigit():
            content["text"] = mask(content["text"])

    def har(self, har: Any) -> str:
        """A recording, as text. A second pass takes the values found late out of the entries that came before."""
        log = har.get("log") or {}
        for key in log.keys() - {"entries"}:
            log[key] = self._json(log[key], key, False)
        for entry in log.get("entries") or []:
            for key in entry.keys() - {"request", "response"}:
                entry[key] = self._json(entry[key], key, False)
            for side in ("request", "response"):
                if isinstance(entry.get(side), dict):
                    self._message(entry[side])
        return self.har_again(har)

    def har_again(self, har: Any) -> str:
        """A masked recording without the values that something else told since."""
        for entry in (har.get("log") or {}).get("entries") or []:
            for content in ((entry.get("request") or {}).get("postData"), (entry.get("response") or {}).get("content")):
                if isinstance(content, dict) and isinstance(content.get("text"), str):
                    self._late(content)
        return json.dumps(self.without_known(har), ensure_ascii=False)
