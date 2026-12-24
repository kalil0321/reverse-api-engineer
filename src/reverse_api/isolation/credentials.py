"""The credentials a capture holds, in every spelling they may come back in."""

from __future__ import annotations

import base64
import binascii
import json
import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, quote, quote_plus, unquote, unquote_plus, urlsplit

from .names import (
    GRAPHQL_STRING_ARGUMENT,
    MAX_BODY_CHARS,
    MAX_DEPTH,
    MAX_DOCUMENT_CHARS,
    MAX_ITEMS,
    MAX_KEYS,
    MAX_NAMES,
    MAX_SCRIPTS,
    secret_name,
)


def _spellings(value: str) -> set[str]:
    raw = value.encode("utf-8", "surrogatepass")  # a HAR may hold a lone surrogate, a valid JSON escape
    spellings = {value, value.lower(), quote(raw, safe=""), quote_plus(raw)}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        encoded = encode(raw).decode()
        spellings |= {encoded, encoded.rstrip("=")}
    return {s for s in spellings if s}


# "facetKeys" lists the names of facets, where "apiKeys" lists keys.
_KEYS_OF = re.compile(r"(?:api|app|access|account|client|license|private|public|service|user)[^a-z]*keys$", re.I)


def _names_a_list(name: str) -> bool:
    """Whether "keys" is all that makes a parameter's name a secret's: it then holds names, not credentials."""
    return name.lower().endswith("keys") and not _KEYS_OF.search(name) and not secret_name(name[:-4])


class _Credentials:
    """Every credential value in the capture, in the spellings a name could take. A credential is the value of an
    Authorization header or a cookie, or of a header, parameter, field or GraphQL argument whose name says it holds a
    secret, wherever it is: requests and responses, URLs, forms, JSON nested in strings, base64 bodies, page scripts."""

    def __init__(self) -> None:
        self.found: set[str] = set()

    def add(self, value: object) -> None:
        if isinstance(value, int) and not isinstance(value, bool):
            if value.bit_length() > 1024:
                return
            value = str(value)
        elif isinstance(value, float):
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
        if secret_name(key):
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
                if secret_name(key):
                    self.add(value)
                elif value[:1] in ("{", "["):
                    self.text(value, depth + 1)
        if '"' in text and ":" in text:
            for name, value in GRAPHQL_STRING_ARGUMENT.findall(text[:MAX_DOCUMENT_CHARS * 4]):
                if secret_name(name):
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
        elif secret_name(name):
            self.add(value)

    def pair(self, name: object, value: object) -> None:
        """A parameter of a query, both decoded."""
        if secret_name(name):
            self.everything(value)
            if isinstance(value, str) and len(value) <= MAX_BODY_CHARS and value.lstrip()[:1] in ("{", "["):
                try:
                    nested = json.loads(value)
                except (ValueError, RecursionError):
                    nested = None
                if not (isinstance(nested, list) and _names_a_list(str(name))):
                    self.everything(nested)
        self.text(value)

    def query_string(self, params: object) -> None:
        """A HAR's own list of a query's parameters, which may be there when the URL has no query, and still encoded."""
        for param in params if isinstance(params, list) else []:
            if not isinstance(param, dict):
                continue
            name, value = param.get("name"), param.get("value")
            if isinstance(name, str) and len(name) <= MAX_BODY_CHARS:
                name = unquote_plus(name)
            self.pair(name, value)
            if isinstance(value, str) and len(value) <= MAX_BODY_CHARS:
                for decoded in {unquote(value), unquote_plus(value)} - {value}:
                    self.pair(name, decoded)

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
                if isinstance(param, dict) and secret_name(param.get("name")):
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
                self.pair(key, value)
        self.query_string(message.get("queryString"))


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
