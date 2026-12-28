"""The address and the password of a sign-in, learnt from the request that sends them: elsewhere they would be a guess."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import parse_qsl

from .judging import last_name, names_a_password
from .multipart import masked_form
from .vault import EMAIL_RE, Vault

Pairs = list[tuple[str, str]]

_LONGEST = 100_000
_FLAG_RE = re.compile(r"(?:has|is|no|show|hide|save|use|forgot|remember|change|reset|needs|requires?)(?=[A-Z_-])")
_NOT_ONE = frozenset({"", "true", "false", "null", "undefined", "0", "1", "on", "off"})
_FORM_RE = re.compile(r"[^\s=&]{1,256}=\S*")
# How the browsers' servers print a request.
_BODY_RE = re.compile(r"(?i)\brequest body\b:?\s{0,8}(?:```\w{0,8}\s)?")


def _is_password(name: str, value: str) -> bool:
    last = last_name(name)
    return names_a_password(last) and last.lower() != "cvv" and not _FLAG_RE.match(last) and value.lower() not in _NOT_ONE


def _fields(value: Any, name: str = "", depth: int = 0) -> Iterator[tuple[str, str]]:
    if depth > 8:
        return
    if isinstance(value, dict):
        if isinstance(value.get("name"), str) and isinstance(value.get("value"), str):
            yield value["name"], value["value"]
        for key, held in value.items():
            yield from _fields(held, str(key), depth + 1)
    elif isinstance(value, list):
        for held in value:
            yield from _fields(held, name, depth + 1)
    elif isinstance(value, str) and value[:1] in ("{", "["):
        yield from sent(value) or [(name, value)]
    elif isinstance(value, (str, int)) and not isinstance(value, bool):
        yield name, str(value)


def sent(body: str, mime: str = "") -> Pairs:
    """The fields a request sends, as the site reads them."""
    if len(body) > _LONGEST:
        return []
    if (declared := mime.lower().startswith("multipart/")) or body.startswith("--"):
        fields: Pairs = []
        masked_form(body, lambda value, _name: value, mime if declared else "", fields)
        return fields
    try:
        return list(_fields(json.loads(body)))
    except (ValueError, RecursionError):
        return parse_qsl(body) if _FORM_RE.fullmatch(body.strip()) else []


def recorded(message: dict[str, Any]) -> Pairs:
    """The fields of a request in a recording. An answer has none."""
    body = body if isinstance(body := message.get("postData"), dict) else {}
    params = [one for one in [*(message.get("queryString") or []), *(body.get("params") or [])] if isinstance(one, dict)]
    named = [(str(one.get("name")), one["value"]) for one in params if isinstance(one.get("value"), str)]
    if not isinstance(text := body.get("text"), str):
        return named
    if body.get("encoding") == "base64":
        try:
            text = base64.b64decode(text, validate=True).decode()
        except ValueError:  # a file
            return named
    return named + sent(text, str(body.get("mimeType")))


def printed(text: str) -> Iterator[Pairs]:
    """The fields of each request in what a browser's tool answers."""
    for found in _BODY_RE.finditer(text):
        rest = text[found.end() : found.end() + _LONGEST]
        try:
            yield list(_fields(json.JSONDecoder().raw_decode(rest)[0]))
        except (ValueError, RecursionError):
            yield sent(rest if rest.startswith("--") else rest.partition("\n")[0])


def learn(vault: Vault, fields: Iterable[tuple[str, str]]) -> None:
    """What one request sends: with a password, an address is the one that signs in."""
    fields = list(fields)
    passwords = [(name, value) for name, value in fields if _is_password(name, value)]
    for name, value in passwords:
        vault.hide(value, name)
    for name, value in fields if passwords else []:
        if EMAIL_RE.fullmatch(address := value.strip()):
            vault.hide(address, name, login=True)
