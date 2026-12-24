"""Rich markup as plain text."""

from __future__ import annotations


def markup_to_text(message: str) -> str:
    """An error as text: some engines format theirs with Rich markup for the terminal, which closes its tags."""
    if "[/" not in message:
        return message
    from rich.errors import MarkupError
    from rich.text import Text

    try:
        return Text.from_markup(message).plain
    except MarkupError:
        return message
