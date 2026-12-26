"""The address a user typed, as a browser takes it."""

from __future__ import annotations

import re
from urllib.parse import quote_plus


def normalize_url(url: str) -> str:
    """Prepend https:// when the user typed a bare host (e.g.
    ``jobs.example.com/x``); Playwright's goto rejects scheme-less URLs."""
    url = url.strip()
    if url and "://" not in url:
        return "https://" + url
    return url


def typed_address(text: str) -> str:
    """What the address bar would open for these words: the address they give, else a search on Google.
    Anything shaped like an address is opened, never searched: it can be private."""
    text = text.strip()
    if re.match(r"(?i)[a-z][a-z0-9+.-]*://", text):
        return text.replace(" ", "%20")
    if re.search(r"\s", text) or not re.search(r"[.:/?#=@\[]", text) and text.lower() != "localhost":
        return f"https://www.google.com/search?q={quote_plus(text)}"
    host = re.split(r"[/?#]", text)[0].rsplit("@", 1)[-1]
    local = host.startswith("[") or "." not in host or re.fullmatch(r"[\d.]+(?::\d+)?", host)
    return f"http://{text}" if local else normalize_url(text)
