"""Text made safe and short for the session's screen."""

from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import quote

from rich.markup import escape
from rich.table import Table
from rich.text import Text

# Flag emoji are pairs of regional indicators; terminals draw them wider than they are counted,
# which leaves stray characters behind on redraw. Variation selectors, joiners and skin tones
# cause the same drift, so text gets their plain form. Drop a following separator space,
# but preserve newlines, tabs and other structural whitespace.
_DRIFT = re.compile("[\U0001f1e6-\U0001f1ff]{2} ?|[\ufe0f\u200d\U0001f3fb-\U0001f3ff]")


def terminal_safe(text: str) -> str:
    return _DRIFT.sub("", text)


ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def readable(line: str) -> str:
    """A line of tool output, or a word for it when it is bytes rather than text, such as a compressed body.
    Terminal colors are text: a test runner's green PASS is not binary."""
    text = ANSI.sub("", line)
    odd = sum(1 for ch in text if ch == "\ufffd" or (ord(ch) < 32 and ch != "\t"))
    return "(binary data)" if text and odd * 10 > len(text) else line


def strip_markdown(text: str) -> str:
    """Thinking summaries come as light Markdown; a margin note shows them as plain text."""
    text = re.sub(r"\*\*(\S(?:.*?\S)?)\*\*", r"\1", text)  # only ** bold: __ is too often part of a name
    return re.sub(r"(`|^#+\s+|^\s*[-*]\s+(?=\S))", "", text, flags=re.MULTILINE)


def first_words(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def escape_partial(text: str) -> str:
    """Half-streamed Markdown, kept from opening a code block that has not closed yet."""
    return text + "\n```" if text.count("```") % 2 else text


_LINK_UNSAFE = re.compile(r"[\x00-\x20\x7f-\x9f\[\]\s]")


def link(text: str, target: Path | str) -> str:
    """Clickable text; a relative path has no file URI, so it stays plain."""
    if isinstance(target, Path):
        if not target.is_absolute():
            return escape(text)
        target = target.as_uri()
    safe = _LINK_UNSAFE.sub(lambda m: quote(m.group(0), safe=""), target)
    return f"[link={safe}]{escape(text)}[/link]"


def hanging(mark: Text, body: Text, margin: int) -> Table:
    """A mark right-aligned in a margin of this width, and text that wraps under itself instead of the left edge."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(width=margin, justify="right")
    grid.add_column(overflow="fold")  # a path or URL breaks across lines rather than losing its end
    grid.add_row(mark, body)
    return grid


def k(n: float) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(int(n))


def money(cost: float) -> str:
    return "<$0.01" if 0 < cost < 0.005 else f"${cost:.2f}"
