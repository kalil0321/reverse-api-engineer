"""What an isolated run's model sees of captured traffic: its structure, never its values.

Methods, routes, header, cookie and field names and the types of values are kept. Every value is replaced: header
values by a placeholder, query and body values by their type, path segments that look like data by a typed parameter,
and the literals of GraphQL documents by placeholders. What cannot be parsed is left out, never passed through.

The literals kept are fixed vocabulary: media types, authorization schemes, ``XMLHttpRequest``, and persisted-query
hashes (a hash checked against its document when the document is there).

A name is kept when it reads as structure. Names that look like data (ids, emails, long digit or hex runs, base64-like
tokens) and names equal to a credential value seen anywhere in the capture are replaced. A name spelled like a word
cannot be told from data by its spelling: a username as a lowercase path segment, a person's name as a JSON key or a
custom header name stays, unless three or more of them answer with the same shape and so read as a parameter.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urlsplit

from .isolation import IsolationError, origin_of

MAX_OBSERVATIONS = 200
MAX_ROUTES = 2_000  # distinct routes read before parameters are inferred
MAX_DEPTH = 8
MAX_KEYS = 64
MAX_ITEMS = 20
MAX_NAMES = 64  # header, cookie, query and form names per observation
MAX_SEGMENTS = 24
MAX_UNION = 6
MAX_OPERATIONS = 20
MAX_SCRIPTS = 5
MAX_BODY_CHARS = 2_000_000
MAX_DOCUMENT_CHARS = 20_000
MAX_OUTPUT_CHARS = 400_000

_UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_DIGIT_RUN = re.compile(r"\d{4,}")
_HEX_RUN = re.compile(r"[0-9a-fA-F]{12,}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})?")
_INTEGER = re.compile(r"-?\d{1,64}")
_NUMBER = re.compile(r"-?\d{1,64}\.\d{1,64}")
_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_.$:\[\]-]{0,63}")
_SEGMENT = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,39}")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")
_SUBTYPE = re.compile(r"[a-z0-9][a-z0-9.+-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_GRAPHQL_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")
_OPERATIONS = ("query", "mutation", "subscription")
_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"}
# Registered subtypes, and the common unregistered ones; any other is left out, since a made-up subtype could carry a value.
_SUBTYPES = {
    "json", "xml", "html", "plain", "csv", "css", "javascript", "ecmascript", "x-www-form-urlencoded", "form-data",
    "octet-stream", "pdf", "graphql", "graphql-response+json", "ld+json", "problem+json", "hal+json", "x-ndjson",
    "ndjson", "event-stream", "protobuf", "x-protobuf", "grpc", "grpc-web+proto", "grpc-web", "msgpack", "x-msgpack",
    "cbor", "zip", "gzip", "jpeg", "png", "gif", "webp", "avif", "svg+xml", "x-icon", "vnd.microsoft.icon", "mpeg",
    "mp4", "webm", "ogg", "wav", "woff", "woff2", "ttf", "otf", "font-woff", "markdown", "yaml", "x-yaml", "rss+xml",
    "atom+xml", "xhtml+xml", "wasm", "manifest+json", "json-patch+json", "merge-patch+json", "x-amz-json-1.1",
    "jxl", "apng", "signed-exchange", "x-javascript", "text", "mixed", "related", "alternative", "byteranges",
}
_TOP_TYPES = {"application", "text", "image", "audio", "video", "font", "multipart", "message", "model"}
_AUTH_SCHEMES = {"basic": "Basic", "bearer": "Bearer", "token": "Token", "digest": "Digest", "bot": "Bot", "dpop": "DPoP"}
_SECRET_NAME = re.compile(r"token|key|secret|auth|session|csrf|xsrf|sig|pass|jwt|bearer|credential|nonce|cookie|otp|pin\b", re.I)

# Headers a browser adds on its own: they tell a client nothing it needs, and some carry where the user came from.
_NOISE = {
    "accept-encoding",
    "accept-language",
    "cache-control",
    "connection",
    "content-length",
    "dnt",
    "host",
    "origin",
    "pragma",
    "priority",
    "referer",
    "te",
    "upgrade-insecure-requests",
    "user-agent",
    "date",
    "etag",
    "expires",
    "last-modified",
    "age",
    "vary",
    "server",
    "via",
    "alt-svc",
    "nel",
    "report-to",
    "content-security-policy",
    "strict-transport-security",
    "x-content-type-options",
    "x-frame-options",
    "x-xss-protection",
    "accept-ranges",
    "transfer-encoding",
    "keep-alive",
    "if-none-match",
    "if-modified-since",
    "content-encoding",
    "permissions-policy",
}
_NOISE_PREFIXES = ("sec-", "access-control-", "cf-", "x-amz-cf-", "cross-origin-", "x-cache")
_STATIC_MEDIA = ("image/", "font/", "video/", "audio/", "text/css", "application/wasm", "application/font")
_STATIC_SUFFIXES = (
    ".js",
    ".mjs",
    ".css",
    ".map",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".mp4",
    ".webm",
    ".mp3",
    ".wasm",
)


def _has_control(text: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)


def _hex_run(text: str) -> bool:
    """A run of 12 or more hex digits with a digit in it: a hash or an id, not a word such as 'feedbackface'."""
    return any(any(c.isdigit() for c in m.group(0)) for m in _HEX_RUN.finditer(text))


def _opaque(text: str) -> bool:
    """A base64-like token: two or more each of digits, capitals and small letters over 8 characters or more, or base64
    padding."""
    if text.endswith("="):
        return True
    digits, upper, lower = (sum(test(c) for c in text) for test in (str.isdigit, str.isupper, str.islower))
    return len(text) >= 8 and digits >= 2 and upper >= 2 and lower >= 2


def _is_email(text: str) -> bool:
    if text.count("@") != 1 or len(text) > 254 or any(c.isspace() for c in text):
        return False
    local, _, domain = text.partition("@")
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".")


_CAMEL_WORD = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
_PART = re.compile(r"[_.$:\[\]-]+")


def _random(part: str) -> bool:
    """A generated id or token such as a nanoid, base32 or base62 string: digits and letters alternating, camelCase
    words too short to be words, or 10 letters or more with too few vowels for a word. Names such as ``sha256Hash``
    and ``getUserV2Profile`` are words."""
    if len(part) < 8:
        return False
    if len(re.findall(r"(?<=[A-Za-z])\d|(?<=\d)[A-Za-z]", part)) >= 4:
        return True
    words = _CAMEL_WORD.findall(part)
    if len(part) >= 10 and words and len(part) / len(words) < 3:
        return True
    letters = [c for c in part.lower() if c.isalpha()]
    return len(letters) >= 10 and sum(c in "aeiouy" for c in letters) / len(letters) < 0.2


def _datum(text: str) -> bool:
    """Whether a name reads as data rather than structure."""
    if bool(_DIGIT_RUN.search(text)) or _hex_run(text) or sum(c.isdigit() for c in text) > 3 or _opaque(text):
        return True
    return any(_random(part) for part in _PART.split(text))


def media(value: object) -> str | None:
    """A media type, lowercased and without parameters, when it is one; vendor and unknown types that look like data are not."""
    if not isinstance(value, str):
        return None
    raw = value.split(";", 1)[0].strip()
    found = raw.lower()
    if found == "*/*":
        return found
    top, slash, sub = found.partition("/")
    if not slash or top not in _TOP_TYPES:
        return None
    if sub == "*":
        return found
    if not _SUBTYPE.fullmatch(sub) or _datum(raw.partition("/")[2]):  # its case tells a base64 token from a word
        return None
    if sub in _SUBTYPES or (sub.startswith("vnd.") and all(re.fullmatch(r"[a-z]+", w) for w in re.split(r"[.+-]", sub[4:]) if w)):
        return found
    return None


def _media_list(value: str) -> list[str]:
    """The media types of an Accept header, split on commas outside quoted parameters."""
    items: list[str] = []
    current: list[str] = []
    quoted = escaped = False
    for ch in value[:4096]:
        if escaped:
            escaped = False
        elif ch == "\\" and quoted:
            escaped = True
        elif ch == '"':
            quoted = not quoted
        elif ch == "," and not quoted:
            items.append("".join(current))
            current = []
            continue
        current.append(ch)
    items.append("".join(current))
    found: list[str] = []
    for item in items:
        if (kind := media(item)) and kind not in found:
            found.append(kind)
    return found[:8]


# Common field words that only contain a secret's name, such as "auth" in "author". Any word not listed counts as a secret's.
_PLAIN_WORDS = re.compile(r"authors?|keywords?|design(?:s|ers?)?|assign(?:ed|ees?|ments?)?|insights?|signals?|passengers?", re.I)
_AUTHORIZATION = re.compile(r"authori[sz]a")
_NOT_LETTER = re.compile(r"[^a-z]")


def _secret_name(name: object) -> bool:
    """Whether a name says it holds a secret. Only whole words are plain: ``author_key`` and ``authorkey`` are secrets."""
    if not isinstance(name, str) or not _SECRET_NAME.search(name):  # most names stop here, before the slower split
        return False
    if _AUTHORIZATION.search(_NOT_LETTER.sub("", name.lower())):  # "authorization" split into words by case or a separator
        return True
    return bool(_SECRET_NAME.search(_CAMEL_WORD.sub(lambda m: " " if _PLAIN_WORDS.fullmatch(m[0]) else m[0], name)))


def kind(text: str, depth: int = 0, shaper: _Shaper | None = None) -> Any:
    """The type of a value given as text, or the shape of JSON given as text."""
    value = text.strip()
    if not value:
        return "empty"
    low = value.lower()
    if low in ("true", "false"):
        return "boolean"
    if low == "null":
        return "null"
    if _INTEGER.fullmatch(value):
        return "integer"
    if _NUMBER.fullmatch(value):
        return "number"
    if _UUID.fullmatch(value):
        return "uuid"
    if _is_email(value):
        return "email"
    if _DATETIME.fullmatch(value):
        return "date-time"
    if _DATE.fullmatch(value):
        return "date"
    if low.startswith(("http://", "https://")):
        return "url"
    if value[0] in "{[" and depth < MAX_DEPTH and len(value) <= MAX_BODY_CHARS:
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            return "string"
        return (shaper or _Shaper(set())).schema(parsed, depth + 1)
    return "string"


def merge(a: Any, b: Any) -> Any:
    """One shape for two, whatever their order: objects keep the keys of both, a null takes the other's shape, and
    other differences become a union of types."""
    if a == b:
        return a
    if a == "null" and not isinstance(b, str):
        return b
    if b == "null" and not isinstance(a, str):
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for key, value in b.items():
            if key in out:
                out[key] = merge(out[key], value)
            elif len([k for k in out if k != "..."]) < MAX_KEYS:
                out[key] = value
            else:
                out["..."] = "more keys"
        return out
    if isinstance(a, list) and isinstance(b, list):
        if not a or not b:
            return a or b
        return [merge(a[0], b[0])]
    if isinstance(a, str) and isinstance(b, str) and "mixed" not in (a, b):
        union = sorted(set(a.split("|")) | set(b.split("|")))
        return "|".join(union) if len(union) <= MAX_UNION else "mixed"
    return "mixed"


def _tokens(document: str) -> list[tuple[str, str]] | None:
    """A GraphQL document's tokens, or None when it does not lex: an unterminated string, a stray character."""
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(document)
    while i < n:
        c = document[i]
        if c in " \t\n\r,﻿":
            i += 1
        elif c == "#":
            # A comment ends at a line terminator, \r alone included.
            ends = [e for e in (document.find("\n", i), document.find("\r", i)) if e >= 0]
            i = min(ends) if ends else n
        elif document.startswith("...", i):
            tokens.append(("punct", "..."))
            i += 3
        elif c in "!$&()[]{}:=@|":
            tokens.append(("punct", c))
            i += 1
        elif c == "_" or (c.isascii() and c.isalpha()):
            j = i + 1
            while j < n and (document[j] == "_" or (document[j].isascii() and document[j].isalnum())):
                j += 1
            tokens.append(("name", document[i:j]))
            i = j
        elif c == "-" or (c.isascii() and c.isdigit()):
            j = i + 1 if c == "-" else i
            start = j
            while j < n and document[j].isascii() and document[j].isdigit():
                j += 1
            if j == start:
                return None
            if j < n and document[j] == ".":
                j += 1
                while j < n and document[j].isascii() and document[j].isdigit():
                    j += 1
            if j < n and document[j] in "eE":
                j += 1
                if j < n and document[j] in "+-":
                    j += 1
                while j < n and document[j].isascii() and document[j].isdigit():
                    j += 1
            tokens.append(("number", ""))
            i = j
        elif document.startswith('"""', i):
            j = i + 3
            while True:
                end = document.find('"""', j)
                if end < 0:
                    return None
                if document[end - 1] == "\\":  # \""" is an escaped triple quote inside a block string
                    j = end + 3
                    continue
                break
            tokens.append(("string", ""))
            i = end + 3
        elif c == '"':
            j = i + 1
            while j < n and document[j] != '"':
                if document[j] in "\n\r":
                    return None
                j += 2 if document[j] == "\\" else 1
            if j >= n:
                return None
            tokens.append(("string", ""))
            i = j + 1
        else:
            return None
    return tokens


class _GraphQL:
    """A GraphQL document rebuilt from its tokens: names kept when they read as structure, every literal in a value
    position (arguments, variable defaults, list and object values) replaced by a placeholder of its kind."""

    def __init__(self, tokens: list[tuple[str, str]], shaper: _Shaper) -> None:
        self.t, self.i, self.shaper = tokens, 0, shaper
        self.out: list[str] = []
        self.renamed: dict[str, str] = {}
        self.operations: list[str] = []

    def name(self, text: str) -> str:
        if self.shaper.safe(text) and _GRAPHQL_NAME.fullmatch(text):
            return text
        return self.renamed.setdefault(text, f"_name{len(self.renamed) + 1}")

    def at(self, k: int = 0) -> tuple[str, str]:
        if self.i + k >= len(self.t):
            raise ValueError("unexpected end")
        return self.t[self.i + k]

    def expect(self, text: str) -> None:
        if self.at()[1] != text:
            raise ValueError(f"expected {text}")
        self.i += 1

    def value(self) -> str:
        kind_, text = self.at()
        self.i += 1
        if text == "$":
            k, var = self.at()
            if k != "name":
                raise ValueError("a variable has a name")
            self.i += 1
            return "$" + self.name(var)
        if kind_ == "string":
            return '"<string>"'
        if kind_ == "number":
            return "0"
        if kind_ == "name":
            return "null" if text == "null" else "false" if text in ("true", "false") else "ENUM"
        if text == "[":
            items = []
            while self.at()[1] != "]":
                items.append(self.value())
            self.i += 1
            return "[" + " ".join(items) + "]"
        if text == "{":
            fields = []
            while self.at()[1] != "}":
                k, field = self.at()
                if k != "name":
                    raise ValueError("an object field has a name")
                self.i += 1
                self.expect(":")
                fields.append(f"{self.name(field)}: {self.value()}")
            self.i += 1
            return "{" + ", ".join(fields) + "}"
        raise ValueError("not a value")

    def arguments(self) -> str:
        self.expect("(")
        parts = []
        if self.at()[1] == "$":
            while self.at()[1] != ")":
                self.expect("$")
                k, var = self.at()
                if k != "name":
                    raise ValueError("a variable has a name")
                self.i += 1
                self.expect(":")
                type_ = []
                while self.at()[0] == "name" or self.at()[1] in ("[", "]", "!"):
                    k, text = self.at()
                    type_.append(self.name(text) if k == "name" else text)
                    self.i += 1
                default = ""
                if self.at()[1] == "=":
                    self.i += 1
                    default = " = " + self.value()
                parts.append(f"${self.name(var)}: {''.join(type_)}{default}{self.directives()}")
        else:
            while self.at()[1] != ")":
                k, arg = self.at()
                if k != "name":
                    raise ValueError("an argument has a name")
                self.i += 1
                self.expect(":")
                parts.append(f"{self.name(arg)}: {self.value()}")
        self.i += 1
        return "(" + ", ".join(parts) + ")"

    def directives(self) -> str:
        out = ""
        while self.i < len(self.t) and self.at()[1] == "@":
            self.i += 1
            k, name = self.at()
            if k != "name":
                raise ValueError("a directive has a name")
            self.i += 1
            out += " @" + self.name(name)
            if self.i < len(self.t) and self.at()[1] == "(":
                out += self.arguments()
        return out

    def document(self) -> str:
        first = self.t[0] if self.t else ("", "")
        if not (first[1] == "{" or (first[0] == "name" and first[1] in (*_OPERATIONS, "fragment"))):
            raise ValueError("not a GraphQL document")
        if self.t[-1][1] != "}":
            raise ValueError("a GraphQL document ends with a selection set")  # so "query alice" from a search box is text
        depth = 0
        while self.i < len(self.t):
            k, text = self.at()
            if text == "(":
                arguments = self.arguments()
                if self.out:
                    self.out[-1] += arguments
                else:
                    self.out.append(arguments)
                continue
            if text == "@":
                self.out.append(self.directives().strip())
                continue
            self.i += 1
            if text == "$":
                raise ValueError("a variable outside arguments")
            if text == "{":
                depth += 1
            elif text == "}":
                depth -= 1
                if depth < 0:
                    raise ValueError("unbalanced braces")
            if k == "name":
                if depth == 0 and text in _OPERATIONS and self.i < len(self.t) and self.at()[0] == "name":
                    self.operations.append(self.name(self.at()[1]))
                self.out.append(self.name(text))
            elif k in ("string", "number"):
                raise ValueError("a literal outside a value")
            else:
                self.out.append(text)
        if depth != 0:
            raise ValueError("unbalanced braces")
        return " ".join(self.out)


class _Scripts(HTMLParser):
    """The JSON a page carries in script tags, such as Next.js's __NEXT_DATA__: often where its data is."""

    def __init__(self, shaper: _Shaper) -> None:
        super().__init__(convert_charrefs=True)
        self.shaper, self.reading = shaper, False
        self.found: list[dict[str, Any]] = []
        self.id: str | None = None
        self.data: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script" or len(self.found) >= MAX_SCRIPTS * 4:
            return
        values = dict(attrs)
        if (values.get("type") or "").strip().lower() in ("application/json", "application/ld+json"):
            self.reading, self.id, self.data = True, values.get("id"), []

    def handle_data(self, data: str) -> None:
        if self.reading:
            self.data.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag != "script" or not self.reading:
            return
        self.reading = False
        try:
            value = json.loads("".join(self.data))
        except (ValueError, RecursionError):
            return
        script_id = self.shaper.name(self.id, "<id>") if self.id is not None else None
        self.found.append({"id": script_id, "schema": self.shaper.schema(value)})


class _Shaper:
    def __init__(self, blocked: set[str]) -> None:
        self.blocked = {b.lower() for b in blocked}
        """Credential values seen in the capture, in the spellings a name could take, lowercased: no name that holds
        one comes out."""
        self.lengths = sorted({len(b) for b in self.blocked})

    def holds_credential(self, text: str) -> bool:
        """Whether ``text`` contains a credential: its slices of each length a credential has, looked up, so the cost
        grows with the name's length, not with how many credentials the capture holds."""
        low = text.lower()
        for length in self.lengths:
            if length > len(low):
                break
            if any(low[i : i + length] in self.blocked for i in range(len(low) - length + 1)):
                return True
        return False

    def origin(self, origin: str) -> str:
        """An origin with each host label that reads as data, such as a hex id or a credential, made a ``{host}``
        parameter. An IP address stays: the client needs it, and it names no one."""
        scheme, _, rest = origin.partition("://")
        host, colon, port = rest.rpartition(":") if not rest.endswith("]") and rest.count(":") == 1 else (rest, "", "")
        if host.startswith("[") or re.fullmatch(r"[\d.]+", host):
            return origin
        labels = ["{host}" if _hex_run(label) or _datum(label) or self.holds_credential(label) else label for label in host.split(".")]
        return f"{scheme}://{'.'.join(labels)}{colon}{port}"

    def safe(self, name: object, pattern: re.Pattern[str] = _NAME) -> bool:
        if not isinstance(name, str) or not pattern.fullmatch(name) or _datum(name):
            return False
        return not self.holds_credential(name)

    def media(self, value: object) -> str | None:
        found = media(value)
        return None if found is None or self.holds_credential(found) else found

    def header_value(self, name: str, value: str) -> str:
        if name == "content-type":
            return self.media(value) or "<VALUE>"
        if name == "accept":
            return ", ".join(m for m in _media_list(value) if not self.holds_credential(m)) or "<VALUE>"
        return _header_value(name, value)

    def name(self, name: object, stand_in: str) -> str:
        return name if isinstance(name, str) and self.safe(name) else stand_in

    def segment(self, raw: str) -> str:
        text = unquote(raw)
        if not text:
            return ""
        if _has_control(text):
            return "{segment}"
        if _INTEGER.fullmatch(text):
            # One or two digits identify no one and are often an API version, as in Algolia's /1/indexes.
            return text if len(text) <= 2 and text.isdigit() else "{int}"
        if _UUID.fullmatch(text):
            return "{uuid}"
        if _is_email(text):
            return "{email}"
        if _hex_run(text):
            return "{hex}"
        if _opaque(text) or self.holds_credential(text) or self.holds_credential(raw):
            return "{token}"
        if _SEGMENT.fullmatch(text) and not _datum(text):
            return text
        return "{segment}"

    def schema(self, value: Any, depth: int = 0, key: object = None, opaque: bool = False) -> Any:
        """The shape of a JSON value, with every value replaced by its type. What a credential's field holds is opaque:
        its keys are not shown and JSON inside its strings is not read."""
        opaque = opaque or _secret_name(key)
        if depth >= MAX_DEPTH:
            return "..."
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int):
            return "integer"
        if isinstance(value, float):
            return "number"
        if value is None:
            return "null"
        if isinstance(value, str):
            if opaque:
                return "string"
            found = kind(value, depth, self)
            if not isinstance(found, str):
                return {"json": found}
            # A JSON string of digits is still a string to a client; only its formats are worth naming.
            return "string" if found in ("integer", "number", "boolean", "null", "empty") else found
        if isinstance(value, list):
            if not value:
                return []
            merged: Any = None
            for item in value[:MAX_ITEMS]:
                shaped = self.schema(item, depth + 1, key, opaque)
                merged = shaped if merged is None else merge(merged, shaped)
            return [merged]
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for count, (k, item) in enumerate(value.items()):
                if count >= MAX_KEYS:
                    out["..."] = f"{len(value) - MAX_KEYS} more keys"
                    break
                name = "<key>" if opaque else self.name(k, "<key>")
                shaped = self.schema(item, depth + 1, k, opaque)
                out[name] = merge(out[name], shaped) if name in out else shaped
            return out
        return "unknown"

    def graphql(self, value: dict[str, Any]) -> dict[str, Any] | None:
        """One operation of a GraphQL request, or None when the request is not one."""
        query, hashed = value.get("query"), _persisted(value)
        document = self.document(query) if isinstance(query, str) else None
        if document is None and not (hashed and query is None):
            return None
        operation: dict[str, Any] = {}
        if document is not None:
            operation["document"] = document["text"]
            name = value.get("operationName")
            if isinstance(name, str) and name in document["names"]:
                operation["operationName"] = name
        if "variables" in value:
            operation["variables"] = self.schema(value["variables"])
        if hashed and (query is None or hashlib.sha256(str(query).encode()).hexdigest() == hashed):
            operation["persistedQuery"] = {"sha256Hash": hashed}
        return operation

    def document(self, text: str) -> dict[str, Any] | None:
        if len(text) > MAX_DOCUMENT_CHARS:
            return None
        tokens = _tokens(text)
        if not tokens:
            return None
        rebuilt = _GraphQL(tokens, self)
        try:
            out = rebuilt.document()
        except (ValueError, IndexError, RecursionError):
            return None
        return {"text": out, "names": [n for n in rebuilt.operations if not n.startswith("_name")]}

    def headers(self, headers: object) -> tuple[dict[str, str], set[str]]:
        """Header names with placeholder values, and the cookie names they carry."""
        out: dict[str, str] = {}
        cookies: set[str] = set()
        for header in headers if isinstance(headers, list) else []:
            if not isinstance(header, dict):
                continue
            name, value = header.get("name"), header.get("value")
            if not isinstance(name, str) or not isinstance(value, str) or not _TOKEN.fullmatch(name):
                continue
            low = name.lower()
            if low in _NOISE or low.startswith(_NOISE_PREFIXES):
                continue
            if low == "cookie":
                cookies |= {self.name(n, "<cookie>") for n in _cookie_header_names(value)}
                out["cookie"] = "<COOKIE>"
            elif low == "set-cookie":
                cookies |= {self.name(n, "<cookie>") for n in _set_cookie_names(value)}
                out["set-cookie"] = "<COOKIE>"
            elif len(out) < MAX_NAMES:
                out[low if self.safe(name) else "<header>"] = self.header_value(low, value)
        return out, set(list(cookies)[:MAX_NAMES])

    def cookies(self, cookies: object) -> set[str]:
        if not isinstance(cookies, list):
            return set()
        names = (c.get("name") for c in cookies[:MAX_NAMES] if isinstance(c, dict))
        return {self.name(n, "<cookie>") for n in names if isinstance(n, str) and _TOKEN.fullmatch(n)}

    def fields(self, pairs: Iterable[tuple[str, str]], stand_in: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            name = self.name(key, stand_in)
            found = "string" if _secret_name(key) else kind(value, 0, self)
            if name in out:
                out[name] = merge(out[name], found)
            elif len(out) < MAX_NAMES:
                out[name] = found
        return out

    def query(self, query: str) -> dict[str, Any]:
        pairs = parse_qsl(query, keep_blank_values=True)[: MAX_NAMES * 4]
        values = dict(pairs)
        out: dict[str, Any] = {}
        for key, value in pairs:
            name = self.name(key, "<param>")
            found: Any
            if key == "query" and (document := self.document(value)):
                found = {"graphql": document["text"]}
            elif key in ("variables", "extensions") and not _secret_name(key):
                try:
                    parsed = json.loads(value)
                except (ValueError, RecursionError):
                    found = kind(value, 0, self)
                else:
                    hashed = _persisted({"extensions": parsed}) if key == "extensions" else None
                    if hashed and ("query" not in values or hashlib.sha256(values["query"].encode()).hexdigest() == hashed):
                        found = {"persistedQuery": {"sha256Hash": hashed}}
                    else:
                        found = self.schema(parsed)
            else:
                found = "string" if _secret_name(key) else kind(value, 0, self)
            if name in out:
                out[name] = merge(out[name], found)
            elif len(out) < MAX_NAMES:
                out[name] = found
        return out

    def body(self, content: object, *, request: bool, mime: str | None = None, params: object = None) -> dict[str, Any] | None:
        if not isinstance(content, dict):
            return None
        mime = self.media(content.get("mimeType")) or self.media(mime) or ""
        if isinstance(params, list) and params:
            fields: dict[str, Any] = {}
            for param in params[: MAX_NAMES * 4]:
                if not isinstance(param, dict):
                    continue
                name = self.name(param.get("name"), "<field>")
                value = param.get("value")
                if param.get("fileName") is not None:
                    found: Any = "file"
                elif _secret_name(param.get("name")):
                    found = "string"
                else:
                    found = kind(value if isinstance(value, str) else "", 0, self)
                fields[name] = merge(fields[name], found) if name in fields else found
            return {"type": "form", "fields": fields}
        text = content.get("text")
        if not isinstance(text, str) or not text:
            return None
        if content.get("encoding") == "base64":
            if len(text) > MAX_BODY_CHARS * 4 // 3 + 4:
                return {"type": "omitted", "reason": "too large"}
            try:
                text = base64.b64decode(text, validate=True).decode("utf-8")
            except (binascii.Error, ValueError, UnicodeDecodeError):
                return {"type": "omitted", "reason": "binary"}
        if len(text) > MAX_BODY_CHARS:
            return {"type": "omitted", "reason": "too large"}
        if mime == "application/x-www-form-urlencoded":
            return {"type": "form", "fields": self.fields(parse_qsl(text, keep_blank_values=True)[: MAX_NAMES * 4], "<field>")}
        if request and mime == "application/graphql":
            document = self.document(text)
            if document is None:
                return {"type": "omitted", "reason": "unparseable GraphQL"}
            return {"type": "graphql", "operations": [{"document": document["text"]}]}
        if mime.endswith(("/json", "+json")) or (mime in ("", "text/plain") and text.lstrip()[:1] in ("{", "[")):
            try:
                value = json.loads(text)
            except (ValueError, RecursionError):
                return {"type": "omitted", "reason": "unparseable JSON"}
            return self.json_body(value, request=request)
        if mime == "text/html":
            scripts = _Scripts(self)
            try:
                scripts.feed(text)
                scripts.close()
            except (AssertionError, ValueError):
                pass
            return {"type": "html", "embedded_json": _merge_scripts(scripts.found)}
        if mime.startswith("text/"):
            return {"type": "text", "media": mime}
        return {"type": "omitted", "reason": mime or "unsupported media type"}

    def json_body(self, value: Any, *, request: bool) -> dict[str, Any]:
        if request and isinstance(value, dict) and (operation := self.graphql(value)) is not None:
            return {"type": "graphql", "operations": [operation]}
        if request and isinstance(value, list) and value and all(isinstance(v, dict) for v in value[:MAX_OPERATIONS]):
            operations = [self.graphql(v) for v in value[:MAX_OPERATIONS]]
            if all(o is not None for o in operations):
                return {"type": "graphql", "operations": operations}
        return {"type": "json", "schema": self.schema(value)}


def _header_value(name: str, value: str) -> str:
    if name == "content-type":
        return media(value) or "<VALUE>"
    if name == "accept":
        return ", ".join(_media_list(value)) or "<VALUE>"
    if name == "x-requested-with" and value == "XMLHttpRequest":
        return value
    if name in ("authorization", "proxy-authorization"):
        scheme, space, _ = value.strip().partition(" ")
        canonical = _AUTH_SCHEMES.get(scheme.lower())
        return f"{canonical} <CREDENTIAL>" if canonical and space else "<CREDENTIAL>"
    if _secret_name(name):
        return "<SECRET>"
    return "<VALUE>"


def _cookie_header_names(value: str) -> list[str]:
    """The names in a Cookie header. Quotes or line breaks make it ambiguous: then the HAR's cookie list says."""
    if '"' in value or "\n" in value or "\r" in value:
        return []
    names = []
    for part in value.split(";"):
        name, eq, _ = part.strip().partition("=")
        if eq and _TOKEN.fullmatch(name):
            names.append(name)
    return names


def _set_cookie_names(value: str) -> list[str]:
    """The names of Set-Cookie lines, one cookie a line; a continuation line makes the header ambiguous."""
    names = []
    for line in value.split("\n"):
        line = line.rstrip("\r")
        if not line:
            continue
        if line[0] in " \t" or '"' in line.split(";", 1)[0]:
            return []
        name, eq, _ = line.split(";", 1)[0].partition("=")
        if eq and _TOKEN.fullmatch(name.strip()):
            names.append(name.strip())
    return names


def _persisted(value: dict[str, Any]) -> str | None:
    """The hash of a persisted query: it names the query, the same for every user of the site."""
    extensions = value.get("extensions")
    persisted = extensions.get("persistedQuery") if isinstance(extensions, dict) else None
    hashed = persisted.get("sha256Hash") if isinstance(persisted, dict) else None
    return hashed if isinstance(hashed, str) and _SHA256.fullmatch(hashed) else None


def _spellings(value: str) -> set[str]:
    raw = value.encode("utf-8", "surrogatepass")  # a HAR may hold a lone surrogate, a valid JSON escape
    spellings = {value, value.lower(), quote(raw, safe=""), quote_plus(raw)}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        encoded = encode(raw).decode()
        spellings |= {encoded, encoded.rstrip("=")}
    return {s for s in spellings if s}


_GRAPHQL_STRING_ARGUMENT = re.compile(r'([_A-Za-z][_0-9A-Za-z]{0,63})\s*:\s*"((?:[^"\\\n]|\\.){0,4096})"')


class _Credentials:
    """Every credential value in the capture, in the spellings a name could take. A credential is the value of an
    Authorization header or a cookie, or of a header, parameter, field or GraphQL argument whose name says it holds a
    secret, wherever it is: requests and responses, URLs, forms, JSON nested in strings, base64 bodies, page scripts."""

    def __init__(self) -> None:
        self.found: set[str] = set()

    def add(self, value: object) -> None:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            value = str(value)
        if isinstance(value, str):
            text = value.strip().strip('"').strip()
            if len(text) >= 6:
                self.found |= _spellings(text)

    def everything(self, value: Any, depth: int = 0) -> None:
        """Every leaf under a field that holds a secret, its keys included."""
        if depth > MAX_DEPTH:
            return
        if isinstance(value, dict):
            for k, v in list(value.items())[: MAX_KEYS * 4]:
                self.add(k)
                self.everything(v, depth + 1)
        elif isinstance(value, list):
            for v in value[: MAX_ITEMS * 4]:
                self.everything(v, depth + 1)
        else:
            self.add(value)

    def json(self, value: Any, key: object = None, depth: int = 0) -> None:
        if depth > MAX_DEPTH:
            return
        if _secret_name(key):
            self.everything(value)
            return
        if isinstance(value, dict):
            for k, v in list(value.items())[: MAX_KEYS * 4]:
                self.json(v, k, depth + 1)
        elif isinstance(value, list):
            for v in value[: MAX_ITEMS * 4]:
                self.json(v, key, depth + 1)
        elif isinstance(value, str):
            self.text(value, depth + 1)

    def text(self, text: object, depth: int = 0) -> None:
        """A body, a parameter or a string: JSON, a form, a GraphQL document or a page, as it parses."""
        if not isinstance(text, str) or len(text) > MAX_BODY_CHARS or depth > MAX_DEPTH or len(text) < 6:
            return
        head = text.lstrip()[:1]
        if head in ("{", "["):
            try:
                self.json(json.loads(text), None, depth + 1)
                return
            except (ValueError, RecursionError):
                pass
        if "=" in text and "<" not in text:
            for key, value in parse_qsl(text, keep_blank_values=True)[: MAX_NAMES * 16]:
                if _secret_name(key):
                    self.add(value)
                elif value[:1] in ("{", "["):
                    self.text(value, depth + 1)
        if '"' in text and ":" in text:
            for name, value in _GRAPHQL_STRING_ARGUMENT.findall(text[:MAX_DOCUMENT_CHARS * 4]):
                if _secret_name(name):
                    self.add(value)
        if "<script" in text[:MAX_BODY_CHARS].lower():
            scripts = _ScriptText()
            try:
                scripts.feed(text)
                scripts.close()
            except (AssertionError, ValueError):
                pass
            for body in scripts.bodies:
                self.text(body, depth + 1)

    def header(self, name: str, value: str) -> None:
        if name in ("authorization", "proxy-authorization"):
            scheme, _, credential = value.strip().partition(" ")
            self.add(value)
            self.add(credential)
            if scheme.lower() == "basic":
                try:
                    user, _, password = base64.b64decode(credential.strip(), validate=True).decode("utf-8").partition(":")
                except (binascii.Error, ValueError, UnicodeDecodeError):
                    return
                self.add(user)
                self.add(password)
        elif name == "cookie":
            for part in value.split(";"):
                self.add(part.partition("=")[2])
        elif name == "set-cookie":
            for line in value.split("\n"):
                self.add(line.split(";", 1)[0].partition("=")[2])
        elif _secret_name(name):
            self.add(value)

    def message(self, message: dict[str, Any]) -> None:
        headers = message.get("headers")
        for header in headers if isinstance(headers, list) else []:
            if isinstance(header, dict) and isinstance(header.get("name"), str) and isinstance(header.get("value"), str):
                self.header(header["name"].lower(), header["value"])
        cookies = message.get("cookies")
        for cookie in cookies if isinstance(cookies, list) else []:
            if isinstance(cookie, dict):
                self.add(cookie.get("value"))
        for content in (message.get("postData"), message.get("content")):
            if not isinstance(content, dict):
                continue
            params = content.get("params")
            for param in params if isinstance(params, list) else []:
                if isinstance(param, dict) and _secret_name(param.get("name")):
                    self.add(param.get("value"))
            text = content.get("text")
            if content.get("encoding") == "base64" and isinstance(text, str) and len(text) <= MAX_BODY_CHARS * 4 // 3 + 4:
                try:
                    text = base64.b64decode(text, validate=True).decode("utf-8")
                except (binascii.Error, ValueError, UnicodeDecodeError):
                    text = None
            self.text(text)
        url = message.get("url")
        if isinstance(url, str):
            try:
                query = urlsplit(url).query
            except ValueError:
                query = ""
            for key, value in parse_qsl(query, keep_blank_values=True)[: MAX_NAMES * 16]:
                if _secret_name(key):
                    self.add(value)
                else:
                    self.text(value)


class _ScriptText(HTMLParser):
    """The text of a page's script tags, whatever their type."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.bodies: list[str] = []
        self.reading = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "script" and len(self.bodies) < MAX_SCRIPTS * 4:
            self.reading = True
            self.bodies.append("")

    def handle_data(self, data: str) -> None:
        if self.reading:
            self.bodies[-1] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self.reading = False


def _credentials(entries: list[Any]) -> set[str]:
    found = _Credentials()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for side in ("request", "response"):
            message = entry.get(side)
            if isinstance(message, dict):
                found.message(message)
    return found.found


def _static(path: str, response_media: str | None) -> bool:
    if response_media and (response_media.endswith(("/json", "+json")) or response_media == "text/html"):
        return False
    if response_media and (response_media.startswith(_STATIC_MEDIA) or "javascript" in response_media or "ecmascript" in response_media):
        return True
    return path.lower().endswith(_STATIC_SUFFIXES)


def observe(entries: Iterable[Any] | Any, *, origins: Iterable[str] | None = None) -> dict[str, Any]:
    """The structure of HAR entries, for an isolated run's model. ``origins`` keeps only requests to those origins.

    Requests with the same method, route and status are one observation, their shapes merged.
    """
    listed = list(entries) if isinstance(entries, Iterable) and not isinstance(entries, (str, bytes, dict)) else []
    allowed = set(origins) if origins is not None else None
    shaper = _Shaper(_credentials(listed))
    left_out = {"other_origin": 0, "static": 0, "unparseable": 0, "websocket": 0, "over_limit": 0}
    other_origins: dict[str, int] = {}
    shaped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in listed:
        request = entry.get("request") if isinstance(entry, dict) else None
        if not isinstance(request, dict) or not isinstance(request.get("url"), str):
            left_out["unparseable"] += 1
            continue
        try:
            origin = origin_of(request["url"])
            parts = urlsplit(request["url"].strip(" "))
        except (IsolationError, ValueError):
            left_out["unparseable"] += 1
            continue
        if allowed is not None and origin not in allowed:
            left_out["other_origin"] += 1
            other_origins[origin] = other_origins.get(origin, 0) + 1
            continue
        if entry.get("_webSocketMessages"):
            left_out["websocket"] += 1
            continue
        response: dict[str, Any] = entry["response"] if isinstance(entry.get("response"), dict) else {}
        content: dict[str, Any] = response["content"] if isinstance(response.get("content"), dict) else {}
        if _static(parts.path, media(content.get("mimeType"))):
            left_out["static"] += 1
            continue
        method = request.get("method")
        method = method.upper() if isinstance(method, str) and method.upper() in _METHODS else "GET" if method is None else "OTHER"
        raw_segments = parts.path.split("/")[1:]
        segments = [shaper.segment(s) for s in raw_segments[:MAX_SEGMENTS]] + (["{...}"] if len(raw_segments) > MAX_SEGMENTS else [])
        status = response.get("status")
        status = status if type(status) is int and 100 <= status <= 599 else None
        key = (method, origin, tuple(segments), status)
        if key not in shaped:
            if len(shaped) >= MAX_ROUTES:
                left_out["over_limit"] += 1
                continue
            shaped[key] = {
                "method": method,
                "origin": shaper.origin(origin),
                "segments": segments,
                "status": status,
                "count": 0,
                "cookies": [set(), set()],
            }
        observation = shaped[key]
        observation["count"] += 1
        request_headers, request_cookies = shaper.headers(request.get("headers"))
        response_headers, response_cookies = shaper.headers(response.get("headers"))
        observation["cookies"][0] |= request_cookies | shaper.cookies(request.get("cookies"))
        observation["cookies"][1] |= response_cookies | shaper.cookies(response.get("cookies"))
        post = request.get("postData") if isinstance(request.get("postData"), dict) else None
        query = parts.query
        if not query and isinstance(request.get("queryString"), list):
            pairs = [(q.get("name"), q.get("value")) for q in request["queryString"] if isinstance(q, dict)]
            query = "&".join(
                f"{quote(n.encode('utf-8', 'surrogatepass'))}={quote(v.encode('utf-8', 'surrogatepass'))}"
                for n, v in pairs
                if isinstance(n, str) and isinstance(v, str)
            )
        found: dict[str, Any] = {
            "query": shaper.query(query),
            "request_headers": request_headers,
            "request_body": shaper.body(post, request=True, mime=request_headers.get("content-type"), params=post.get("params")) if post else None,
            "response_headers": response_headers,
            "response_body": shaper.body(content, request=False),
        }
        for name, value in found.items():
            if value is not None and value != {}:
                observation[name] = _merge_field(name, observation[name], value) if name in observation else value
    out = _finish(shaped, left_out)
    if other_origins:
        # For the user, to choose the origins to allow: the model is not shown them.
        out["other_origins"] = sorted(other_origins, key=lambda o: -other_origins[o])[:10]
    return out


def _identity(operation: dict[str, Any]) -> tuple[Any, ...]:
    return operation.get("operationName"), operation.get("document"), json.dumps(operation.get("persistedQuery"))


def _script_match(result: list[dict[str, Any]], used: set[int], sid: str | None, schema: Any) -> int | None:
    candidates = [i for i, item in enumerate(result) if i not in used and item["id"] == sid]
    for i in candidates:
        if result[i]["schema"] == schema:
            return i
    if isinstance(schema, dict):
        keys = schema.keys() - {"..."}
        best = max(
            ((len(result[i]["schema"].keys() & keys), i) for i in candidates if isinstance(result[i]["schema"], dict)),
            key=lambda pair: (pair[0], -pair[1]),
            default=(0, -1),
        )
        return best[1] if best[0] > 0 else None
    if isinstance(schema, list) and len(schema) == 1:
        elem = schema[0]
        list_cands = [i for i in candidates if isinstance(result[i]["schema"], list) and len(result[i]["schema"]) == 1]
        if isinstance(elem, dict):
            keys = elem.keys() - {"..."}
            best = max(
                ((len(result[i]["schema"][0].keys() & keys), i) for i in list_cands if isinstance(result[i]["schema"][0], dict)),
                key=lambda pair: (pair[0], -pair[1]),
                default=(0, -1),
            )
            return best[1] if best[0] > 0 else None
        return next((i for i in list_cands if type(result[i]["schema"][0]) is type(elem)), None)
    return None


def _merge_scripts(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    named: dict[str, int] = {}
    for group in groups:
        used: set[int] = set()
        exact: set[int] = set()
        for idx, script in enumerate(group):
            sid: str | None = script["id"]
            if sid in (None, "<id>"):
                match = next(
                    (i for i, item in enumerate(result) if i not in used and item["id"] == sid and item["schema"] == script["schema"]),
                    None,
                )
                if match is not None:
                    exact.add(idx)
                    used.add(match)
        for idx, script in enumerate(group):
            sid, schema = script["id"], script["schema"]
            if sid is not None and sid != "<id>":
                if sid in named:
                    pos = named[sid]
                    result[pos] = {"id": sid, "schema": merge(result[pos]["schema"], schema)}
                elif len(result) < MAX_SCRIPTS:
                    named[sid] = len(result)
                    result.append({"id": sid, "schema": schema})
                continue
            if idx in exact:
                continue
            match = _script_match(result, used, sid, schema)
            if match is not None:
                result[match] = {"id": sid, "schema": merge(result[match]["schema"], schema)}
                used.add(match)
            elif len(result) < MAX_SCRIPTS:
                used.add(len(result))
                result.append({"id": sid, "schema": schema})
    return result


def _merge_field(name: str, a: Any, b: Any) -> Any:
    if name.endswith("_body") and isinstance(a, dict) and isinstance(b, dict) and a.get("type") == b.get("type"):
        if a["type"] == "graphql":
            operations = list(a["operations"])
            for operation in b["operations"]:
                same = next((o for o in operations if _identity(o) == _identity(operation)), None)
                if same is None and len(operations) < MAX_OPERATIONS:
                    operations.append(operation)
                elif same is not None and "variables" in operation:
                    same["variables"] = merge(same["variables"], operation["variables"]) if "variables" in same else operation["variables"]
            return {"type": "graphql", "operations": operations}
        if a["type"] == "html":
            return {"type": "html", "embedded_json": _merge_scripts(a["embedded_json"], b["embedded_json"])}
    return merge(a, b)


def _informative(body: Any) -> bool:
    """Whether a response's shape says enough to tell two endpoints apart: an empty object does not."""
    if not isinstance(body, dict):
        return False
    if body.get("type") == "json":
        return bool(body.get("schema")) and body["schema"] not in ("string", "integer", "number", "boolean", "null")
    return body.get("type") == "html" and bool(body.get("embedded_json"))


def _collapse_parameters(observations: list[dict[str, Any]]) -> None:
    """A path position that takes three or more values, where the rest of the route and an informative response
    shape are the same, is a parameter: /users/alice, /users/bob and /users/carol are /users/{segment}. Endpoints that
    only share a prefix, such as /api/jobs and /api/teams, answer with different shapes and stay apart. A parameter
    found for one status holds for the route's other statuses too."""
    by_route: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for observation in observations:
        by_route.setdefault((observation["method"], observation["origin"], len(observation["segments"])), []).append(observation)
    for group in by_route.values():
        if len(group) < 3:
            continue
        for position in range(len(group[0]["segments"])):
            rests: dict[tuple[str, ...], list[dict[str, Any]]] = {}
            for observation in group:
                segments = observation["segments"]
                rests.setdefault(tuple(segments[:position] + segments[position + 1 :]), []).append(observation)
            for members in rests.values():
                literals = {o["segments"][position] for o in members if not o["segments"][position].startswith("{")}
                if len(literals) < 3:
                    continue
                shapes: dict[tuple[Any, str], set[str]] = {}
                for o in members:
                    if _informative(o.get("response_body")) and not o["segments"][position].startswith("{"):
                        shape = json.dumps(o["response_body"], sort_keys=True)
                        shapes.setdefault((o["status"], shape), set()).add(o["segments"][position])
                if any(len(values) >= 3 for values in shapes.values()):
                    for o in members:
                        if not o["segments"][position].startswith("{"):
                            o["segments"][position] = "{segment}"


def _finish(shaped: dict[tuple[Any, ...], dict[str, Any]], left_out: dict[str, int]) -> dict[str, Any]:
    observations = list(shaped.values())
    _collapse_parameters(observations)
    # Routes that became one parameter merge into one observation.
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for observation in observations:
        observation["url"] = observation.pop("origin") + "/" + "/".join(observation.pop("segments"))
        route = (observation["method"], observation["url"], observation["status"])
        into = merged.get(route)
        if into is None:
            merged[route] = observation
            continue
        into["count"] += observation["count"]
        into["cookies"][0] |= observation["cookies"][0]
        into["cookies"][1] |= observation["cookies"][1]
        for name, value in observation.items():
            if name.endswith(("_headers", "_body")) or name == "query":
                into[name] = _merge_field(name, into[name], value) if name in into else value
    ordered = sorted(merged.values(), key=lambda o: -o["count"])
    if len(ordered) > MAX_OBSERVATIONS:
        left_out["over_limit"] += sum(o["count"] for o in ordered[MAX_OBSERVATIONS:])
        ordered = ordered[:MAX_OBSERVATIONS]
    out = []
    size = 0
    for observation in ordered:
        request_cookies, response_cookies = observation.pop("cookies")
        observation["request_cookies"] = sorted(request_cookies)[:MAX_NAMES]
        observation["response_cookies"] = sorted(response_cookies)[:MAX_NAMES]
        shown = {k: v for k, v in observation.items() if v not in (None, [], {})} | {"count": observation["count"]}
        size += len(json.dumps(shown))
        if size > MAX_OUTPUT_CHARS:
            left_out["over_limit"] += observation["count"]
            continue
        out.append(shown)
    return {"observations": out, "left_out": {k: v for k, v in left_out.items() if v}}
