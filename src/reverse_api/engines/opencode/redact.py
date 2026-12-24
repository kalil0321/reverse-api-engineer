"""Text shown or saved without the passwords rae holds."""

from __future__ import annotations

import os

from . import managed
from .managed import _PASSWORD_ENV
from .urls import _ADDRESS_SECRETS, _without_secrets, url_spans


def redact_urls(text: str) -> str:
    """Text, an error's say, without the secrets rae knows and with every URL in it stripped of what may hold one. It
    never fails, and is meant for text before any markup is added around it."""
    pieces, at = [], 0
    for start, end in url_spans(text):
        pieces += [text[at:start], _without_secrets(text[start:end])]
        at = end
    pieces.append(text[at:])
    shown = "".join(pieces)
    for secret in _known_secrets():
        shown = shown.replace(secret, "***")
    return shown


_SECRET_MIN = 4  # shorter values would be found in ordinary words


def _known_secrets() -> list[str]:
    """The passwords rae holds: the one its own server printed, the user's, and those in the configured address."""
    values = {managed._MANAGED_PASSWORD or "", *(os.environ.get(name, "") for name in _PASSWORD_ENV), *_ADDRESS_SECRETS}
    return sorted((value for value in values if len(value) >= _SECRET_MIN), key=len, reverse=True)
