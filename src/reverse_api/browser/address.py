"""The address a user typed, as a browser takes it."""

from __future__ import annotations

import re
from urllib.parse import quote_plus


def has_scheme(url: str) -> bool:
    return bool(re.match(r"(?i)[a-z][a-z0-9+.-]*://", url))


def normalize_url(url: str) -> str:
    """Prepend https:// when the user typed a bare host (e.g.
    ``jobs.example.com/x``); Playwright's goto rejects scheme-less URLs."""
    url = url.strip()
    return url if not url or has_scheme(url) else "https://" + url


def typed_address(text: str) -> str:
    """What the address bar would open for these words: the address they give, else a search on Google.
    Words with any mark of an address, a path or a query are never searched, as they can be private: Chrome refuses
    what is no address after all, and the page asks again."""
    text = text.strip()
    if has_scheme(text):
        return re.sub(r"\s", "%20", text)
    marked = re.search(r"[/\\=@\[]|[?:]\S|\S#\S|^\S*\.\S*[?#]", text)
    if not marked and (re.search(r"\s", text) or not re.search(r"[.#]", text) and text.lower() != "localhost"):
        return f"https://www.google.com/search?q={quote_plus(text)}"
    text = re.sub(r"\s", "%20", text.lstrip("/"))
    host = re.split(r"[/?#]", text)[0].rsplit("@", 1)[-1]
    local = host.startswith("[") or "." not in host or re.fullmatch(r"[\d.]+(?::\d+)?", host)
    return f"http://{text}" if local else normalize_url(text)
