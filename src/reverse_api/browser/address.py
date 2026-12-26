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
    """What the address bar would open for these words: the site they name, else a search."""
    text = text.strip()
    host = re.split(r"[/?#:]", text)[0]
    if "://" in text:
        return text
    if re.search(r"\s", text) or not ("." in host.strip(".") or host == "localhost"):
        return f"https://www.google.com/search?q={quote_plus(text)}"
    return f"http://{text}" if host == "localhost" or re.fullmatch(r"[\d.]+", host) else normalize_url(text)
