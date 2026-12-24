"""What a run says about itself beyond its files: the agent's own report on the site, whether its browser worked, and
the warnings rae draws from both."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .secret_scan import text_holds_secret

REPORT_FILENAME = "report.json"
_MAX_REPORT_BYTES = 256 * 1024
_MAX_TEXT = 1000
_MAX_LIST = 50
_MAX_SAMPLE = 3
_MAX_DEPTH = 6

_HTML_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]{0,15}(?:\s[^<>]{0,200})?/?>|&(?:[a-zA-Z]{2,10}|#\d{1,6}|#x[0-9a-fA-F]{1,5});")

# Tool names of chrome-devtools-mcp, for SDKs that report a tool without its server's name.
_CHROME_TOOLS = frozenset(
    {
        "new_page", "navigate_page", "list_pages", "select_page", "close_page", "take_snapshot", "take_screenshot", "click", "fill",
        "fill_form", "type_text", "hover", "press_key", "wait_for", "evaluate_script", "list_console_messages",
        "list_network_requests", "get_network_request",
    }
)  # fmt: skip
_BROWSER_SERVERS = ("chrome-devtools", "chrome_devtools", "playwright", "rae-browser")


def _is_browser_tool(name: str) -> bool:
    low = name.lower()
    last = re.split(r"__|[./:]", low)[-1]
    return last.startswith("browser_") or last in _CHROME_TOOLS or any(server in low for server in _BROWSER_SERVERS)


@dataclass
class BrowserLog:
    """How the calls to the run's browser server went, from the tool results every engine records."""

    worked: int = 0
    failed: int = 0
    first_error: str | None = None

    def record(self, name: str, is_error: bool, output: str | None) -> None:
        if not _is_browser_tool(name):
            return
        if not is_error:
            self.worked += 1
            return
        self.failed += 1
        if self.first_error is None:
            self.first_error = " ".join((output or "").split())[:300] or "the call failed without a message"

    def summary(self) -> dict[str, Any]:
        """``failed`` means no call ever worked; an error among working calls is ordinary browsing."""
        status = "ok" if self.worked else "failed" if self.failed else "unused"
        return {"status": status, "calls": self.worked + self.failed, "error": self.first_error if status == "failed" else None}


@dataclass(frozen=True)
class RunNotes:
    report: dict[str, Any] | None = None
    browser: dict[str, Any] | None = None
    """None when rae cannot see the browser: engineer runs, and agent-browser, which the agent runs from its shell."""
    warnings: list[dict[str, str]] = field(default_factory=list)

    def fields(self) -> dict[str, Any]:
        return {"report": self.report, "browser": self.browser, "warnings": self.warnings}


def _warning(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def _bounded(value: Any, depth: int = 0) -> Any:
    """The value with long texts, long lists and deep nesting cut: the report is the model's, and goes to a machine."""
    if isinstance(value, str):
        return value if len(value) <= _MAX_TEXT else value[:_MAX_TEXT] + "…"
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int)):
        return value
    if depth >= _MAX_DEPTH:
        return None
    if isinstance(value, list):
        return [_bounded(item, depth + 1) for item in value[:_MAX_LIST]]
    if isinstance(value, dict):
        return {str(key)[:200]: _bounded(item, depth + 1) for key, item in list(value.items())[:_MAX_LIST]}
    return None


def _text(value: Any) -> str | None:
    return value.strip()[:_MAX_TEXT] or None if isinstance(value, str) else None


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53 else None


def _normalized(raw: dict[str, Any]) -> dict[str, Any]:
    """The report's fields, always the same keys, None or empty where the agent gave nothing usable."""
    calls = raw["endpoints"] if isinstance(raw.get("endpoints"), list) else []
    endpoints = [
        {"method": (_text(e.get("method")) or "GET").upper(), "url": url, "purpose": _text(e.get("purpose"))}
        for e in calls[:_MAX_LIST]
        if isinstance(e, dict) and (url := _text(e.get("url")))
    ]
    items = raw["items"] if isinstance(raw.get("items"), dict) else {}
    fields = raw["fields"] if isinstance(raw.get("fields"), dict) else {}
    sample = raw["sample"] if isinstance(raw.get("sample"), list) else []
    notes = raw["notes"] if isinstance(raw.get("notes"), list) else []
    complete = items.get("complete")
    return {
        "endpoints": endpoints,
        "platform": _text(raw.get("platform")),
        "auth": _text(raw.get("auth")),
        "pagination": _bounded(raw["pagination"]) if isinstance(raw.get("pagination"), dict) else None,
        "items": {
            "count": _count(items.get("count")),
            "site_total": _count(items.get("site_total")),
            "complete": complete if isinstance(complete, bool) else None,
        },
        "fields": {
            str(name)[:200]: {"filled": _count(info.get("filled")), "note": _text(info.get("note"))}
            for name, info in list(fields.items())[:_MAX_LIST]
            if isinstance(info, dict)
        },
        "sample": [_bounded(item) for item in sample[:_MAX_SAMPLE]],
        "notes": [text for note in notes[:_MAX_LIST] if (text := _text(note))],
    }


def _texts(value: Any, name: str = "") -> list[tuple[str, str]]:
    """Every text in a sample item, with the field that holds it."""
    if isinstance(value, str):
        return [(name, value)]
    if isinstance(value, list):
        return [pair for item in value for pair in _texts(item, name)]
    if isinstance(value, dict):
        return [pair for key, item in value.items() for pair in _texts(item, f"{name}.{key}" if name else key)]
    return []


def _quality_warnings(report: dict[str, Any]) -> list[dict[str, str]]:
    found = []
    marked = sorted({name or "the items" for item in report["sample"] for name, text in _texts(item) if _HTML_RE.search(text)})
    if marked:
        found.append(_warning("html_in_values", f"HTML is left in {', '.join(marked)}"))
    count, total = report["items"]["count"], report["items"]["site_total"]
    if count == 0:
        found.append(_warning("no_items", "the client returned no items"))
    if count is not None and total is not None and count < total:
        found.append(_warning("incomplete_items", f"the client returned {count} of the {total} items the site announces"))
    elif report["items"]["complete"] is False:
        found.append(_warning("incomplete_items", "the agent says the client does not return every item"))
    if count:
        # A field without a count says nothing, so only counted ones are judged.
        sparse = [
            f"{name} ({info['filled']} of {count})"
            for name, info in report["fields"].items()
            if info["filled"] is not None and info["filled"] * 2 < count
        ]
        if sparse:
            found.append(_warning("mostly_empty_fields", f"mostly empty: {', '.join(sparse)}"))
    return found


def read_report(path: Path, scripts_dir: Path) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    """The agent's report with the warnings it calls for. One that holds a credential is dropped whole."""
    try:
        if path.is_symlink() or not path.is_file():
            return None, [_warning("report_missing", "the agent wrote no report on this run")]
        with open(path, "rb") as f:
            content = f.read(_MAX_REPORT_BYTES + 1)
        if len(content) > _MAX_REPORT_BYTES:
            raise ValueError("too large")
        raw = json.loads(content.decode("utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("not an object")
        report = _normalized(raw)
        text = json.dumps(report, ensure_ascii=False, indent=1)
    except (OSError, ValueError, RecursionError):
        return None, [_warning("report_unreadable", "the agent's report is not the JSON object it was asked for")]
    if text_holds_secret(text, scripts_dir):
        return None, [_warning("secret_in_report", "the agent's report held a credential, so it is left out")]
    return report, _quality_warnings(report)
