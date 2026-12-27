"""What OpenCode's events and answers hold, read without trusting their shape."""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlsplit

import httpx2 as httpx
from rich.markup import escape

from ..base import NON_INTERACTIVE_ASK_USER_MESSAGE
from .client import (
    retry_stats,
)
from .redact import redact_urls
from .urls import url_spans

# Enable debug mode with OPENCODE_DEBUG=1
DEBUG = os.environ.get("OPENCODE_DEBUG", "0") == "1"

# Retry messages that waiting cannot fix: OpenCode would retry them for as long as the turn runs.
OUT_OF_CREDIT = re.compile(r"credit|billing|insufficient|usage exceeded|usage limit|exceeded your current quota|payment required", re.IGNORECASE)

# Query parameters that name an error. Other query values are the request's own and say nothing of a refusal.
_ERROR_CODE_PARAMS = frozenset({"code", "error", "error_code", "errorcode", "error_type", "reason", "type"})


def format_duration(seconds: float) -> str:
    if seconds >= 60:
        return f"{seconds:.0f}s ({seconds / 60:.0f} minutes)"
    return f"{seconds:.1f}s"


def debug_log(msg: str) -> None:
    """Print debug message if DEBUG mode is enabled."""
    if DEBUG:
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"[{ts}] [DEBUG] {redact_urls(msg)}")


def format_error(e: Exception) -> str:
    """Format exception with full details in a pretty, readable format."""
    # What the error says can name the request's URL, which can carry a password or a token: it is redacted before
    # any markup is added around it.
    error_type = escape(type(e).__name__)
    error_msg = escape(redact_urls(str(e)))

    # Build comprehensive error message with pretty formatting
    lines = []

    # Main error line - always show error type and message
    if error_msg:
        lines.append(f"[bold red]✗ {error_type}[/bold red]")
        lines.append(f"  {error_msg}")
    else:
        lines.append(f"[bold red]✗ {error_type}[/bold red] (no message)")

    # Add additional context for specific exception types
    if isinstance(e, httpx.HTTPStatusError):
        if hasattr(e, "response") and e.response is not None:
            try:
                status_code = e.response.status_code
                status_text = escape(redact_urls(e.response.reason_phrase or "Unknown"))
                lines.append(f"\n[dim]HTTP Status:[/dim] [yellow]{status_code}[/yellow] {status_text}")
                attempts, elapsed = retry_stats(e.response)
                if attempts > 1:
                    lines.append(f"[dim]Attempts:[/dim] {attempts} ({elapsed:.1f}s)")

                # Try to parse JSON response for better formatting
                try:
                    response_json = e.response.json()
                    import json

                    response_text = redact_urls(json.dumps(response_json, indent=2)[:1000])  # Limit to 1000 chars
                    lines.append("\n[dim]Response Body:[/dim]")
                    # Split into lines and indent
                    for line in response_text.split("\n"):
                        lines.append(f"  [dim]{escape(line)}[/dim]")
                except Exception:
                    # Fall back to text if not JSON
                    response_text = redact_urls(e.response.text[:500])
                    if response_text:
                        lines.append("\n[dim]Response Body:[/dim]")
                        lines.append(f"  [dim]{escape(response_text)}[/dim]")
            except Exception:
                pass

    elif isinstance(e, httpx.ConnectError):
        lines.append("\n[dim]Unable to connect to OpenCode server[/dim]")
        if error_msg and "Connection refused" not in error_msg:
            lines.append(f"  [dim]{error_msg}[/dim]")

    elif isinstance(e, httpx.ReadError):
        lines.append("\n[dim]Connection was interrupted while reading response[/dim]")
        if error_msg:
            lines.append(f"  [dim]{error_msg}[/dim]")

    elif isinstance(e, httpx.TimeoutException):
        lines.append("\n[dim]Request timed out[/dim]")
        if error_msg:
            lines.append(f"  [dim]{error_msg}[/dim]")

    # In debug mode, include traceback
    if DEBUG:
        import traceback

        tb_str = redact_urls("".join(traceback.format_exception(type(e), e, e.__traceback__)))
        lines.append("\n[dim]Traceback:[/dim]")
        for line in tb_str.split("\n"):
            lines.append(f"  [dim]{escape(line)}[/dim]")

    return "\n".join(lines)


def _refused(error: dict[str, Any]) -> bool:
    """A refusal that waiting cannot fix, lack of credit or quota: by its type, its words, or an error code a URL in it
    carries. The rest of a URL, its other query values included, is the request's own."""
    if error.get("type") == "provider.free-limit":
        return True
    message = str(error.get("message") or "")
    words, codes, at = [], [], 0
    for start, end in url_spans(message):
        words.append(message[at:start])
        try:
            query = urlsplit(message[start:end]).query
        except ValueError:
            query = ""
        codes += [value for name, value in parse_qsl(query) if name.casefold() in _ERROR_CODE_PARAMS]
        at = end
    words.append(message[at:])
    return bool(OUT_OF_CREDIT.search(" ".join(["".join(words), *codes])))


async def read_lines(
    response: httpx.Response, lines: asyncio.Queue[str | BaseException | None], arrived: Callable[[str | BaseException | None], None]
) -> None:
    """Puts each line of a stream in the queue, then None at its end, or the error that ended it."""
    try:
        async for line in response.aiter_lines():
            arrived(line)
            lines.put_nowait(line)
    except Exception as e:  # noqa: BLE001  # handed to the reader of the queue
        arrived(e)
        lines.put_nowait(e)
        return
    lines.put_nowait(None)


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def usage_of(record: dict[str, Any]) -> dict[str, float]:
    """A session's usage so far, from its info or a usage event."""
    tokens = _dict(record.get("tokens"))
    cache = _dict(tokens.get("cache"))

    def number(value: object) -> float:
        return float(value) if isinstance(value, int | float) else 0.0

    usage = {
        "input": number(tokens.get("input")),
        "output": number(tokens.get("output")),
        "reasoning": number(tokens.get("reasoning")),
        "cache_read": number(cache.get("read")),
        "cache_write": number(cache.get("write")),
    }
    cost = record.get("cost")
    if isinstance(cost, int | float) and not isinstance(cost, bool) and 0 <= cost <= sys.float_info.max:
        usage["cost"] = float(cost)
    return usage


def content_text(content: object) -> str:
    """The text of a tool's result; files it returned are named."""
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
        elif isinstance(item, dict) and item.get("type") == "file":
            parts.append(f"[{item.get('name') or item.get('uri') or 'file'}]")
    return "\n".join(parts)


def _questions(form: dict[str, Any], fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One question per field, each worded differently: the answers come back keyed by the question."""
    questions: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field in fields:
        # A field's title is a short header; its description, when there is one, is the question itself.
        text = str(field.get("description") or field.get("title") or form.get("title") or field["key"])
        base, n = text, 2
        while text in seen:
            text, n = f"{base} ({n})", n + 1
        seen.add(text)
        options = [o for o in field.get("options") or [] if isinstance(o, dict) and o.get("label")]
        questions.append(
            {
                "question": text,
                "header": str(field.get("title") or form.get("title") or ""),
                "options": [{"label": str(o["label"]), "description": str(o.get("description") or "")} for o in options],
                "multiSelect": field.get("type") == "multiselect",
            }
        )
    return questions


def form_value(field: dict[str, Any], answer: str) -> str | list[str]:
    """An answer in the field's terms: an option's value for its label, a list for a multiselect.

    The answers to a multiselect come back as one string of labels joined by commas, and a label may hold a comma
    itself, so the options are found by their labels, the longest first.
    """
    options = [(str(o.get("label")), str(o.get("value"))) for o in field.get("options") or [] if isinstance(o, dict) and o.get("label")]
    by_label = dict(options)
    if field.get("type") != "multiselect":
        return by_label.get(answer, answer or NON_INTERACTIVE_ASK_USER_MESSAGE)
    rest, chosen = f", {answer},", []
    for label, value in sorted(options, key=lambda option: len(option[0]), reverse=True):
        marker = f", {label},"
        if marker in rest:
            at = rest.index(marker)
            chosen.append((at, value))
            # Masked in place: the positions of the other labels, and the comma two labels share, stay.
            rest = rest[:at] + "," + "\0" * (len(marker) - 2) + "," + rest[at + len(marker) :]
    extra = [part.strip() for part in rest.replace("\0", "").split(",") if part.strip()] if field.get("custom") else []
    return [value for _, value in sorted(chosen)] + extra
