"""Server addresses: whether they are this machine's, and how to show them without their secrets."""

from __future__ import annotations

import re
from collections.abc import Iterator
from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


# A URL starts at any short scheme, and runs to whitespace, a quote or the next URL's start, after its credentials, which
# may hold a quote themselves. The bounded scheme keeps the search linear on any text.
_URL_START = re.compile(r"[A-Za-z][A-Za-z0-9+.-]{0,31}://")
_AUTHORITY_END = re.compile(r"[/?#\s]")
_URL_END = re.compile(r"[\s'\"]")


def _without_secrets(url: str) -> str:
    """The URL without credentials, query or fragment, which may hold secrets; only its scheme and host when it does
    not parse."""
    try:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))
    except ValueError:
        scheme, _, rest = url.partition("://")
        authority = re.split(r"[/?#]", rest, maxsplit=1)[0]
        return f"{scheme}://{authority.rpartition('@')[2]}"


def url_spans(text: str) -> Iterator[tuple[int, int]]:
    """Where each URL in a text starts and ends."""
    at = 0
    while (start := _URL_START.search(text, at)) is not None:
        authority = _AUTHORITY_END.search(text, start.end())
        credentials = text.rfind("@", start.end(), authority.start() if authority else len(text))
        body = credentials + 1 if credentials >= 0 else start.end()
        stop, following = _URL_END.search(text, body), _URL_START.search(text, body)
        at = min(match.start() for match in (stop, following) if match) if stop or following else len(text)
        yield start.start(), at


_ADDRESS_SECRETS: set[str] = set()  # the credentials in the server address rae was configured with


def _remember_credentials(url: str) -> None:
    try:
        netloc = urlsplit(url).netloc
    except ValueError:
        netloc = url.partition("://")[2].split("/", 1)[0]
    userinfo = netloc.rpartition("@")[0]
    if userinfo:
        password = userinfo.partition(":")[2]
        _ADDRESS_SECRETS.update(value for value in (userinfo, password, unquote(password)) if value)


def display_url(url: str) -> str:
    """A server's address as rae shows and saves it. The whole string is the URL: a password with a space stays out."""
    return _without_secrets(url.strip())


def is_local_url(base_url: str) -> bool:
    """A server on this machine, which rae may start itself."""
    return urlparse(base_url).hostname in LOOPBACK_HOSTS
