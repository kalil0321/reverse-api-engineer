"""A captured message reduced to its structure: names and types, never a value."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from collections.abc import Iterable
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, unquote

from .graphql import _GraphQL, _tokens
from .names import (
    AUTH_SCHEMES,
    DATE,
    DATETIME,
    INTEGER,
    MAX_BODY_CHARS,
    MAX_DEPTH,
    MAX_DOCUMENT_CHARS,
    MAX_ITEMS,
    MAX_KEYS,
    MAX_NAMES,
    MAX_OPERATIONS,
    MAX_SCRIPTS,
    NAME,
    NOISE,
    NOISE_PREFIXES,
    NUMBER,
    SEGMENT,
    SHA256,
    TOKEN,
    UUID,
    _opaque,
    datum,
    has_control,
    hex_run,
    is_email,
    media,
    media_list,
    merge,
    secret_name,
)
from .scripts import merge_scripts


def kind(text: str, depth: int = 0, shaper: Shaper | None = None) -> Any:
    """The type of a value given as text, or the shape of JSON given as text."""
    value = text.strip()
    if not value:
        return "empty"
    low = value.lower()
    if low in ("true", "false"):
        return "boolean"
    if low == "null":
        return "null"
    if INTEGER.fullmatch(value):
        return "integer"
    if NUMBER.fullmatch(value):
        return "number"
    if UUID.fullmatch(value):
        return "uuid"
    if is_email(value):
        return "email"
    if DATETIME.fullmatch(value):
        return "date-time"
    if DATE.fullmatch(value):
        return "date"
    if low.startswith(("http://", "https://")):
        return "url"
    if value[0] in "{[" and depth < MAX_DEPTH and len(value) <= MAX_BODY_CHARS:
        try:
            parsed = json.loads(value)
        except (ValueError, RecursionError):
            return "string"
        return (shaper or Shaper(set())).schema(parsed, depth + 1)
    return "string"


class _Scripts(HTMLParser):
    """The JSON a page carries in script tags, such as Next.js's __NEXT_DATA__: often where its data is."""

    def __init__(self, shaper: Shaper) -> None:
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


class Shaper:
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
        labels = ["{host}" if hex_run(label) or datum(label) or self.holds_credential(label) else label for label in host.split(".")]
        return f"{scheme}://{'.'.join(labels)}{colon}{port}"

    def safe(self, name: object, pattern: re.Pattern[str] = NAME) -> bool:
        if not isinstance(name, str) or not pattern.fullmatch(name) or datum(name):
            return False
        return not self.holds_credential(name)

    def media(self, value: object) -> str | None:
        found = media(value)
        return None if found is None or self.holds_credential(found) else found

    def header_value(self, name: str, value: str) -> str:
        if name == "content-type":
            return self.media(value) or "<VALUE>"
        if name == "accept":
            return ", ".join(m for m in media_list(value) if not self.holds_credential(m)) or "<VALUE>"
        return _header_value(name, value)

    def name(self, name: object, stand_in: str) -> str:
        return name if isinstance(name, str) and self.safe(name) else stand_in

    def segment(self, raw: str) -> str:
        text = unquote(raw)
        if not text:
            return ""
        if has_control(text):
            return "{segment}"
        if INTEGER.fullmatch(text):
            # One or two digits identify no one and are often an API version, as in Algolia's /1/indexes.
            return text if len(text) <= 2 and text.isdigit() else "{int}"
        if UUID.fullmatch(text):
            return "{uuid}"
        if is_email(text):
            return "{email}"
        if hex_run(text):
            return "{hex}"
        if _opaque(text) or self.holds_credential(text) or self.holds_credential(raw):
            return "{token}"
        if SEGMENT.fullmatch(text) and not datum(text):
            return text
        return "{segment}"

    def schema(self, value: Any, depth: int = 0, key: object = None, opaque: bool = False) -> Any:
        """The shape of a JSON value, with every value replaced by its type. What a credential's field holds is opaque:
        its keys are not shown and JSON inside its strings is not read."""
        opaque = opaque or secret_name(key)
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
            if not isinstance(name, str) or not isinstance(value, str) or not TOKEN.fullmatch(name):
                continue
            low = name.lower()
            if low in NOISE or low.startswith(NOISE_PREFIXES):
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
        return {self.name(n, "<cookie>") for n in names if isinstance(n, str) and TOKEN.fullmatch(n)}

    def fields(self, pairs: Iterable[tuple[str, str]], stand_in: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            name = self.name(key, stand_in)
            found = "string" if secret_name(key) else kind(value, 0, self)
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
            elif key in ("variables", "extensions") and not secret_name(key):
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
                found = "string" if secret_name(key) else kind(value, 0, self)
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
                elif secret_name(param.get("name")):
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
            return {"type": "html", "embedded_json": merge_scripts(scripts.found)}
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
        return ", ".join(media_list(value)) or "<VALUE>"
    if name == "x-requested-with" and value == "XMLHttpRequest":
        return value
    if name in ("authorization", "proxy-authorization"):
        scheme, space, _ = value.strip().partition(" ")
        canonical = AUTH_SCHEMES.get(scheme.lower())
        return f"{canonical} <CREDENTIAL>" if canonical and space else "<CREDENTIAL>"
    if secret_name(name):
        return "<SECRET>"
    return "<VALUE>"


def _cookie_header_names(value: str) -> list[str]:
    """The names in a Cookie header. Quotes or line breaks make it ambiguous: then the HAR's cookie list says."""
    if '"' in value or "\n" in value or "\r" in value:
        return []
    names = []
    for part in value.split(";"):
        name, eq, _ = part.strip().partition("=")
        if eq and TOKEN.fullmatch(name):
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
        if eq and TOKEN.fullmatch(name.strip()):
            names.append(name.strip())
    return names


def _persisted(value: dict[str, Any]) -> str | None:
    """The hash of a persisted query: it names the query, the same for every user of the site."""
    extensions = value.get("extensions")
    persisted = extensions.get("persistedQuery") if isinstance(extensions, dict) else None
    hashed = persisted.get("sha256Hash") if isinstance(persisted, dict) else None
    return hashed if isinstance(hashed, str) and SHA256.fullmatch(hashed) else None
