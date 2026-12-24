"""The address a user typed, as a browser takes it."""

from __future__ import annotations


def normalize_url(url: str) -> str:
    """Prepend https:// when the user typed a bare host (e.g.
    ``jobs.example.com/x``); Playwright's goto rejects scheme-less URLs."""
    url = url.strip()
    if url and "://" not in url:
        return "https://" + url
    return url
