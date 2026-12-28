"""Credentials in what the user wrote: the prompt and the start address."""

import os
import re
from pathlib import Path

from .judging import holds_value, is_generated, is_literal, names_a_credential
from .masking import Masker
from .vault import Vault

_ADDRESS_RE = re.compile(r"https?://\S+")
_SAID_RE = re.compile(r"""([\w-]{2,64})["']?\s{0,3}[:=]\s{0,3}["'`]?([^\s"'`,;]{4,})""")
_RECORD_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_NEXT_RE = re.compile(r"""(?=\b([\w-]{3,64})\s+["'`]?([\w.~+/=-]{10,}))""")
"""How a sentence gives a value: ``password: x``, ``the token x``."""


def holds_a_credential(*texts: str | None) -> bool:
    """Whether the user's own words, which the model gets as they are, seem to hold a credential."""
    found: list[str] = []

    class Noted(Vault):
        """Takes note of what would be hidden, and hides nothing."""

        def __init__(self) -> None:
            super().__init__(Path(os.devnull), b"-")

        def hide(self, value: str, label: str, *, saved: bool = False, login: bool = False) -> str:
            found.append(label)
            return value

    masker = Masker(Noted())
    for text in filter(None, texts):
        masker.text(text)
        words = _ADDRESS_RE.sub(" ", text)
        found += [name for name, value in _SAID_RE.findall(words) if names_a_credential(name) and holds_value(name, value)]
        found += [name for name, value in _NEXT_RE.findall(words) if is_literal(value) and (name.lower() == "bearer" or names_a_credential(name))]
        found += [word for word in re.findall(r"[\w.~+/-]{16,}", words) if is_generated(word) and not _RECORD_RE.fullmatch(word)]
    return bool(found)
