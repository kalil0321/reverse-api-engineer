"""Which names and values of a capture read as structure, and which as data."""

from __future__ import annotations

import re
from typing import Any

MAX_DEPTH = 8

MAX_KEYS = 64

MAX_ITEMS = 20

MAX_NAMES = 64  # header, cookie, query and form names per observation

MAX_UNION = 6

MAX_OPERATIONS = 20

MAX_SCRIPTS = 5

MAX_BODY_CHARS = 2_000_000

MAX_DOCUMENT_CHARS = 20_000

UUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")

_DIGIT_RUN = re.compile(r"\d{4,}")

_HEX_RUN = re.compile(r"[0-9a-fA-F]{12,}")

DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})?")

INTEGER = re.compile(r"-?\d{1,64}")

NUMBER = re.compile(r"-?\d{1,64}\.\d{1,64}")

NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_.$:\[\]-]{0,63}")

SEGMENT = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,39}")

TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]{1,64}")

_SUBTYPE = re.compile(r"[a-z0-9][a-z0-9.+-]{0,63}")

SHA256 = re.compile(r"[0-9a-f]{64}")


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

AUTH_SCHEMES = {"basic": "Basic", "bearer": "Bearer", "token": "Token", "digest": "Digest", "bot": "Bot", "dpop": "DPoP"}

_SECRET_NAME = re.compile(r"token|key|secret|auth|session|csrf|xsrf|sig|pass|jwt|bearer|credential|nonce|cookie|otp|pin\b", re.I)


# Headers a browser adds on its own: they tell a client nothing it needs, and some carry where the user came from.
NOISE = {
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


NOISE_PREFIXES = ("sec-", "access-control-", "cf-", "x-amz-cf-", "cross-origin-", "x-cache")


def has_control(text: str) -> bool:
    return any(ord(c) < 0x20 or ord(c) == 0x7F for c in text)


def hex_run(text: str) -> bool:
    """A run of 12 or more hex digits with a digit in it: a hash or an id, not a word such as 'feedbackface'."""
    return any(any(c.isdigit() for c in m.group(0)) for m in _HEX_RUN.finditer(text))


def _opaque(text: str) -> bool:
    """A base64-like token: two or more each of digits, capitals and small letters over 8 characters or more, or base64
    padding."""
    if text.endswith("="):
        return True
    digits, upper, lower = (sum(test(c) for c in text) for test in (str.isdigit, str.isupper, str.islower))
    return len(text) >= 8 and digits >= 2 and upper >= 2 and lower >= 2


def is_email(text: str) -> bool:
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


def datum(text: str) -> bool:
    """Whether a name reads as data rather than structure."""
    if bool(_DIGIT_RUN.search(text)) or hex_run(text) or sum(c.isdigit() for c in text) > 3 or _opaque(text):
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
    if not _SUBTYPE.fullmatch(sub) or datum(raw.partition("/")[2]):  # its case tells a base64 token from a word
        return None
    if sub in _SUBTYPES or (sub.startswith("vnd.") and all(re.fullmatch(r"[a-z]+", w) for w in re.split(r"[.+-]", sub[4:]) if w)):
        return found
    return None


def media_list(value: str) -> list[str]:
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

# Parameters that list the names of fields to show or sort by.
_FIELD_KEYS = re.compile(r"(?:facet|filter|sort|column|translation)s?[ _.-]?keys", re.I)

_AUTHORIZATION = re.compile(r"authori[sz]a")

_NOT_LETTER = re.compile(r"[^a-z]")


def secret_name(name: object) -> bool:
    """Whether a name says it holds a secret. Only whole words are plain: ``author_key`` and ``authorkey`` are secrets."""
    if not isinstance(name, str) or not _SECRET_NAME.search(name):  # most names stop here, before the slower split
        return False
    if _FIELD_KEYS.fullmatch(name):
        return False
    if _AUTHORIZATION.search(_NOT_LETTER.sub("", name.lower())):  # "authorization" split into words by case or a separator
        return True
    return bool(_SECRET_NAME.search(_CAMEL_WORD.sub(lambda m: " " if _PLAIN_WORDS.fullmatch(m[0]) else m[0], name)))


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


GRAPHQL_STRING_ARGUMENT = re.compile(r'([_A-Za-z][_0-9A-Za-z]{0,63})\s*:\s*"((?:[^"\\\n]|\\.){0,4096})"')
