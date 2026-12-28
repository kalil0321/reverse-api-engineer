"""The address and the password of a sign-in, learnt from the request that sends them: elsewhere they would be a guess."""

from __future__ import annotations

import base64
import html
import json
import re
from collections.abc import Iterable, Iterator
from typing import Any
from urllib.parse import parse_qsl, unquote_plus

from .judging import commonly_names_a_password, holds_value, in_words, last_name, may_name_a_key, names_a_credential, names_a_password
from .multipart import masked_form
from .vault import EMAIL_RE, Vault

Pairs = list[tuple[str, str]]

_LONGEST = 100_000
_MOST_ADDRESSES = 20  # more is an import of other people's accounts
_FLAG_RE = re.compile(r"(?:has|is|no|show|hide|save|use|forgot|remember|change|reset|needs|requires?)(?=[A-Z_-])")
_NOT_ONE = frozenset({"", "true", "false", "null", "undefined", "0", "1", "on", "off"})
_FORM_RE = re.compile(r"[^\s=&]{1,256}=\S*")
# How the browsers' servers print a request.
_BODY_RE = re.compile(r"(?i)\brequest body\b:?\s{0,8}(?:```\w{0,8}\s)?")


# <m:Password xsi:type="string">...</m:Password>, <login password="..."/>, and an argument written in a GraphQL query.
_ELEMENT_RE = re.compile(r"<(?:[\w-]{1,64}:)?([\w.-]{1,64})(?:\s[^<>]{0,1000})?>(?:<!\[CDATA\[)?([^<>]{1,1000}?)(?:\]\]>)?</")
_ATTRIBUTE_RE = re.compile(r"""\s([\w.-]{1,64})\s{0,4}=\s{0,4}["']([^"'<>]{1,1000})["']""")
_ARGUMENT_RE = re.compile(r"""\b([A-Za-z_]\w{0,63})\s{0,4}:\s{0,4}("(?:[^"\\\n]|\\.){0,1000}")""")
_QUERY_RE = re.compile(r"\s{0,64}(?:(?:mutation|query)\b|\{)[^(]{0,256}\(")
# An address or a method that signs a user in, once ``userSignIn`` is ``user_Sign_In``.
_SIGNS_IN_RE = re.compile(
    r"(?i)(?:(?:log|sign)[io]ns?|(?<![a-z])(?:(?:log|sign)[_-][io]ns?|auth(?:n|enticat\w{1,4}|orize)?|oauth2?|sso|idp|identif\w{1,8}|password(?:less)?"
    r"|magic[_-]?link|otp|connexion|anmeld\w{0,4}|einloggen|inloggen|iniciar[_-]?sesion|acceder|accedi|entrar))(?![a-z])"
)
_USER_RE = re.compile(r"(?i)user|login|ident|mail|benutzer|usuario|utente|gebruiker|compte|konto|cuenta|client")
# Not usuarioId, which any request may carry.
_USER_NAME_RE = re.compile(r"(?i)(?:user|login|mail|benutzer|usuario|utente|identifiant|uzytkownik|kullanici)(?!.*id$)")
# The name a value stands under, right before it: ``"plan": "``, ``plan: "``, ``plan="``, ``<plan>``.
_NAMED_RE = re.compile(
    r"""([\w$.\[\]-]{1,64})\\{0,7}["']?\s{0,8}[:=]\s{0,8}\\{0,7}["']$|<(?:[\w-]{1,64}:)?([\w.-]{1,64})(?:\s[^<>]*)?>(?:<!\[CDATA\[)?$"""
)
_METHOD_NAMES = frozenset({"method", "action", "operation", "operationname", "op", "cmd", "command"})
_PATH_RE = re.compile(r"(?:https?:)?//(?P<path>(?P<host>[^/?#\s]{1,253})[^?#\s]{0,2000})")
# What follows an address in a list, where nothing has a name: ``["ada@site.example", "the password"]``.
_NEXT = "\0next"
_NOT_NEXT_RE = re.compile(r"[a-z]{2}(?:[-_][A-Za-z]{2})?|/\S*|\w{2,16}://\S*|\$undefined")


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
        for at, held in enumerate(value):
            yield from _fields(held, name, depth + 1)
            if at and isinstance(held, str) and isinstance(value[at - 1], str) and EMAIL_RE.fullmatch(value[at - 1]):
                yield _NEXT, held
    elif isinstance(value, str) and value[:1] in ("{", "[") and isinstance(data := _decoded(value), (dict, list)):
        yield from _fields(data, name, depth + 1)
    elif isinstance(value, str) and name == "query" and _QUERY_RE.match(value):
        yield from _arguments(value)
    elif isinstance(value, (str, int)) and not isinstance(value, bool):
        yield name, str(value)


def _decoded(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _arguments(query: str) -> Pairs:
    return [(m[1], str(value)) for m in _ARGUMENT_RE.finditer(query) if (value := _decoded(m[2])) is not None]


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
        pass
    if body.lstrip()[:1] == "<":
        return [(m[1], html.unescape(m[2]).strip()) for pattern in (_ELEMENT_RE, _ATTRIBUTE_RE) for m in pattern.finditer(body)]
    if "graphql" in mime.lower():
        return _arguments(body)
    return [one for name, value in parse_qsl(body) for one in _fields(value, name)] if _FORM_RE.fullmatch(body.strip()) else []


def basic(credential: str) -> Pairs:
    """The fields of an ``Authorization: Basic`` header."""
    try:
        user, colon, password = base64.b64decode(credential, validate=True).decode().partition(":")
    except ValueError:
        return []
    return [("user", user), ("password", password)] if colon else []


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


def printed(text: str) -> Iterator[tuple[Pairs, str]]:
    """The fields of each request in what a browser's tool answers, and the address it went to."""
    for found in _BODY_RE.finditer(text):
        rest = text[found.end() : found.end() + _LONGEST]
        url = max(_PATH_RE.finditer(text, max(found.start() - 2_000, 0), found.start()), key=re.Match.start, default=None)
        try:
            fields = list(_fields(json.JSONDecoder().raw_decode(rest)[0]))
        except (ValueError, RecursionError):
            fields = sent(rest if rest.startswith("--") else rest.partition("\n")[0])
        yield fields, url[0] if url else ""


def without_password(body: str, password: str, stand_in: str) -> str:
    """The body of a sign-in without its password, where it stands under no other name: in a list, in an element."""
    held = re.escape(json.dumps(password, ensure_ascii=False)[1:-1])
    around = rf"""(?:(?<=[>"'\[])|(?<=%22)){held}(?=\\{{0,7}}["'](?!\s{{0,4}}:)|</|\]\]>|(?:%5[Cc]){{0,7}}%22(?!%3[Aa]))"""

    def hidden(found: re.Match[str]) -> str:
        named = _NAMED_RE.search(unquote_plus(body[max(found.start() - 300, 0) : found.start()]))
        return stand_in if named is None or names_a_password(last_name(named[1] or named[2])) else found[0]

    return re.sub(around, hidden, body)


class SignIns:
    """Learns what signs in from the requests of a site, one after the other."""

    def __init__(self, vault: Vault) -> None:
        self.vault = vault
        self._sent: dict[str, str] = {}  # the last address each site was sent, for one that asks for the password after it

    def learn(self, fields: Iterable[tuple[str, str]], url: str = "") -> list[str]:
        """What one request sends: with a password, or where a site signs in, an address is the one that does. Returns the passwords."""
        fields, place = list(fields), _PATH_RE.match(url)
        site = ".".join(place["host"].split(":")[0].split(".")[-2:]) if place else ""
        methods = [value[:200] for name, value in fields if name.lower() in _METHOD_NAMES]
        at_sign_in = any(_SIGNS_IN_RE.search(in_words(text)) for text in [place["path"] if place else "", *methods])
        addresses = [(name, address) for name, value in fields if "@" in value and EMAIL_RE.fullmatch(address := value.strip())]
        if len({address for _, address in addresses}) > _MOST_ADDRESSES:
            addresses = []
        passwords = [(name, value) for name, value in fields if _is_password(name, value)]
        user = at_sign_in or bool(addresses) or any(_USER_NAME_RE.search(name) for name, _ in fields)
        customer = user or site in self._sent or any(_USER_RE.search(name) for name, _ in fields)
        passwords = [
            (name, value)
            for name, value in passwords
            if commonly_names_a_password(last := last_name(name)) or (user if may_name_a_key(last) else customer)
        ]
        if at_sign_in and not passwords:
            passwords = [("password", value) for name, value in fields if name == _NEXT and _may_come_next(value)]
        for name, value in passwords:
            self.vault.hide(value, name if names_a_credential(name) else "password")
        if passwords and not addresses and site in self._sent:
            addresses = [("email", self._sent[site])]
        elif addresses and site:
            self._sent[site] = addresses[0][1]
        for name, address in addresses if passwords or at_sign_in else []:
            self.vault.hide(address, name if name.isascii() and name != _NEXT else "email", login=True)
        return [value for _, value in passwords]


def _may_come_next(value: str) -> bool:
    if not 4 <= len(value) <= 128 or _NOT_NEXT_RE.fullmatch(value) or EMAIL_RE.fullmatch(value):
        return False
    return holds_value("password", value, decoded=True)
