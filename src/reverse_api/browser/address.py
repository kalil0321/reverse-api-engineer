"""The address a user typed, as a browser takes it."""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import quote_plus, urlsplit


def has_scheme(url: str) -> bool:
    return bool(re.match(r"(?i)[a-z][a-z0-9+.-]*://", url))


def _on_this_machine(address: str) -> bool:
    if "\\" in address:  # a browser may read another host there
        return False
    try:
        host = (urlsplit(f"//{address}").hostname or "").rstrip(".")
        return host == "localhost" or host.endswith(".localhost") or ipaddress.ip_address(host).is_loopback
    except ValueError:  # any other name
        return False


def normalize_url(url: str) -> str:
    """Prepend https:// when the user typed a bare host (e.g.
    ``jobs.example.com/x``); Playwright's goto rejects scheme-less URLs.
    A server on this machine, like ``localhost:3000``, rarely has a certificate: it gets http://."""
    url = url.strip()
    if not url or has_scheme(url):
        return url
    url = url.removeprefix("//")
    return f"{'http' if _on_this_machine(url) else 'https'}://{url}"


def typed_address(text: str) -> str:
    """What the address bar would open for these words: the address they give, else a search on Google.
    Only plain words are searched, with at most a last question mark or a name like C#. Anything else can be private:
    Chrome refuses what is no address after all, and the page asks again."""
    text = text.strip()
    if has_scheme(text):
        return re.sub(r"\s", "%20", text)
    if re.match(r"/(?!/[^/])|~[/\\]|\\|[a-zA-Z]:[/\\]", text):  # a file's path, whose first folder is no site
        return "http://%20" + re.sub(r"\s", "%20", text)
    words = re.sub(r"(?i)(?<!\S)[cfjq]#(?!\S)", "", text.rstrip("?"))
    if not re.search(r"[/\\?#=@:\[]", words) and (re.search(r"\s", words) or "." not in words and words.lower() != "localhost"):
        return f"https://www.google.com/search?q={quote_plus(text)}"
    text = re.sub(r"\s", "%20", text.lstrip("/"))
    host = re.split(r"[/?#]", text)[0].rsplit("@", 1)[-1]
    local = host.startswith("[") or "." not in host or re.fullmatch(r"[\d.]+(?::\d+)?", host)
    return f"http://{text}" if local else normalize_url(text)


def readings(url: str) -> tuple[str, ...]:
    """The address as Python reads it and, when they differ, as a browser does: to it, a backslash before the query is a
    slash, and the site's name follows ``http:`` after any number of slashes."""
    before_query = re.split(r"[?#]", url, maxsplit=1)[0]
    browsers = re.sub(r"(?i)^(\s*https?:)/*", r"\1//", before_query.replace("\\", "/"))
    return (url,) if browsers == before_query else (url, browsers)
