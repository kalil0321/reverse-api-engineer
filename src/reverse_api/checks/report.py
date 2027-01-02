"""What a run says about itself beyond its files: the agent's own report on the site, whether its browser worked, and
the warnings rae draws from both."""

from __future__ import annotations

import codecs
import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .secrets import text_holds_secret, without_secrets

REPORT_FILENAME = "report.json"
REPORT_OUTCOMES = ("ok", "partial", "empty", "not_found", "blocked")
BLOCKED_BY = ("dns", "timeout", "refused", "challenge", "login", "site_down", "other")
_VISIBLE = "run the agent without --headless, in your own Chrome (chrome-mcp)"
_WAY_IN = {
    "dns": "check the address: its name does not resolve",
    "timeout": "try later, or from another network",
    "refused": f"{_VISIBLE}, or try from another network",
    "challenge": f"{_VISIBLE}, and pass the site's check yourself",
    "login": f"{_VISIBLE}, and sign in yourself",
    "site_down": "try later: the site is down for everyone",
}
# When the run already drove the user's own Chrome.
_WAY_IN_FROM_OWN_CHROME = {
    **_WAY_IN,
    "refused": "try later, or from another network: your own Chrome was refused too",
    "challenge": "pass the site's check yourself in your Chrome, then run the agent again",
    "login": "sign in yourself in your Chrome, then run the agent again",
}
ACCESS_NEEDS = ("http", "browser_tls", "session", "browser")
DETAIL_SOURCES = ("list", "endpoint", "page")
CHECK_METHODS = ("past_the_end", "end_marker", "second_source", "page_end")
# In the text after a list: a pager, or a button that loads more.
_PAGER_RE = re.compile(
    r"(?i)(?<!\d)1[\s|,·]+2(?!\d)|[›»→]"
    r"|\b(?:next|load more|show more|see more|view more|weiter|nächste|mehr (?:laden|anzeigen)|suivante?|voir plus|charger plus"
    r"|siguiente|ver más|cargar más|successiv[ao]|avanti|carica altr[io]|próxim[ao]|volgende)\b"
)
# Han text does not separate words with spaces. A negated control is not evidence of another page.
# Match it together with its label, then check every match in case a separate positive control follows.
_CJK_PAGER_RE = re.compile(
    r"(?P<negated>没有|沒有|[无無]|不存在)?\s*(?:下一[页頁]|加[载載]更多|[载載]入更多|查看更多|[检檢][视視]更多|[显顯]示更多)"
)
# A whole number as a page shows it: 90, 1,234, 1.234, 1’234 or 1,23,456. A plain space does not group digits here: in
# "Page 3 of 3 250 results" it separates two numbers.
_NUMBER = r"(\d{1,3}(?:[.,'’\u00a0\u202f]\d{2,3})*[.,'’\u00a0\u202f]\d{3}(?!\d)|\d+)"
# "Page 1 of 2", "1–10 of 90", "1 to 10 of 90": how far the page goes, and how far the list does.
_REACH_RE = re.compile(
    rf"(?i)(?:\b(?:page|seite|página|pagina)|\d\s*(?:[-–—]|to|bis|à|a|al|tot))\s*{_NUMBER}\s*(?:/|of|von|de|sur|di|van)\s*{_NUMBER}"
)
# Chinese page and item totals: "第 1 页 / 共 2 页", "顯示 1–10 筆，共 90 筆".
_CJK_REACH_RE = re.compile(
    rf"(?:第|\d\s*[-–—~～〜至到])\s*{_NUMBER}\s*[页頁条條筆项項个個]\s*[/／,，、]?\s*"
    rf"(?:[总總]?共|[总總]计|總計)\s*{_NUMBER}\s*[页頁条條筆项項个個]"
)
# Japanese item ranges may put the total before or after the visible range.
_JP_TOTAL_FIRST_RE = re.compile(rf"全\s*{_NUMBER}\s*件中\s*{_NUMBER}\s*[-–—~～〜]\s*{_NUMBER}\s*件")
_JP_RANGE_FIRST_RE = re.compile(rf"{_NUMBER}\s*[-–—~～〜]\s*{_NUMBER}\s*件\s*[/／]\s*全\s*{_NUMBER}\s*件")
PAGED = ("page", "offset", "cursor")
ROBOTS_STATUSES = ("read", "none", "unreadable")
_MAX_REPORT_BYTES = 256 * 1024
_MAX_TEXT = 1000
_MAX_LIST = 50
_MAX_SAMPLE = 3
_MAX_DEPTH = 6

_HTML_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9]{0,15}(?:\s[^<>]{0,200})?/?>|&(?:[a-zA-Z]{2,10}|#\d{1,6}|#x[0-9a-fA-F]{1,5});")

_SECRET_HEADER_RE = re.compile(r"(?i)\b(?:(?:set-)?cookie|(?:proxy-)?authorization|x-[\w-]*(?:token|key|auth|session)[\w-]*)[\"']?\s*[:=]")

_TOKEN_RE = re.compile(r"(?=[\w+/.~%-]*\d)(?=[\w+/.~%-]*[A-Za-z])[\w+/.~%-]{16,}")

# Tool names of chrome-devtools-mcp, for SDKs that report a tool without its server's name.
_CHROME_TOOLS = frozenset(
    {
        "new_page", "navigate_page", "list_pages", "select_page", "close_page", "take_snapshot", "take_screenshot", "click", "fill",
        "fill_form", "type_text", "hover", "press_key", "wait_for", "evaluate_script", "list_console_messages",
        "list_network_requests", "get_network_request",
    }
)  # fmt: skip
BROWSER_SERVERS = ("chrome-devtools", "chrome_devtools", "playwright", "rae-browser")


# The calls whose answer shows the page itself; Playwright's navigation and clicks answer with it too.
_PAGE_READS = frozenset(
    {
        "take_snapshot", "take_screenshot", "evaluate_script", "wait_for", "browser_snapshot", "browser_take_screenshot",
        "browser_evaluate", "browser_run_code", "browser_run_code_unsafe", "browser_wait_for", "browser_navigate", "browser_click",
    }
)  # fmt: skip


_PAGE_OPENS = frozenset({"new_page", "navigate_page", "browser_navigate"})


def _is_one_of(last: str, tools: frozenset[str]) -> bool:
    # OpenCode joins the server's name and the tool's with an underscore, Copilot with a dash.
    return any(last == tool or last.endswith((f"_{tool}", f"-{tool}")) for tool in tools)


def _last_name(name: str) -> str:
    return re.split(r"__|[./:]", name.lower())[-1]


def _is_browser_tool(name: str) -> bool:
    low, last = name.lower(), _last_name(name)
    if low.startswith("mcp__"):  # the server is named, so another one's take_screenshot is not the browser's
        return any(server in low.split("__")[1] for server in BROWSER_SERVERS)
    return last.startswith("browser_") or last in _CHROME_TOOLS or any(server in low for server in BROWSER_SERVERS)


@dataclass
class BrowserLog:
    """How the calls to the run's browser server went, from the tool results every engine records."""

    worked: int = 0
    failed: int = 0
    page_read: bool = False
    page_opened: bool = False
    """An address was opened, whether or not the page was then read."""
    first_error: str | None = None

    def record(self, name: str, is_error: bool, output: str | None) -> None:
        if not _is_browser_tool(name):
            return
        if not is_error:
            self.worked += 1
            last = _last_name(name)
            self.page_read = self.page_read or _is_one_of(last, _PAGE_READS)
            self.page_opened = self.page_opened or _is_one_of(last, _PAGE_OPENS)
            return
        self.failed += 1
        if self.first_error is None:
            self.first_error = " ".join((output or "").split()) or "the call failed without a message"

    def never_started(self, error: str) -> None:
        """The browser's server did not start, so the agent had no tool to call."""
        if not self.worked and not self.failed:
            self.first_error = " ".join(error.split()) or "the browser's server did not start"

    def summary(self) -> dict[str, Any]:
        """``failed`` means no call ever worked; an error among working calls is ordinary browsing."""
        status = "ok" if self.worked else "failed" if self.first_error else "unused"
        return {"status": status, "calls": self.worked + self.failed, "error": self.first_error if status == "failed" else None}


@dataclass(frozen=True)
class RunNotes:
    report: dict[str, Any] | None = None
    browser: dict[str, Any] | None = None
    """None when rae cannot see the browser: engineer runs, and agent-browser, which the agent runs from its shell."""
    warnings: list[dict[str, str]] = field(default_factory=list)

    def fields(self) -> dict[str, Any]:
        return {"report": self.report, "browser": self.browser, "warnings": self.warnings}


def names_a_secret_header(text: str) -> bool:
    return _SECRET_HEADER_RE.search(text) is not None


def shown_error(error: str, scripts_dir: Path) -> str:
    """A browser error fit for the JSON result. A page's address can carry a session, so it is checked before it is cut."""
    from ..engines.opencode.redact import redact_urls

    shown = redact_urls(error)
    if _SECRET_HEADER_RE.search(shown) or text_holds_secret(shown, scripts_dir):
        return "the browser's error held a credential, so it is left out"
    return shown[:300]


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


def _mask(value: Any) -> Any:
    """The value without what follows a cookie or authorization header's name, which an agent may quote to explain a refusal."""
    if isinstance(value, str):
        for header in reversed(list(_SECRET_HEADER_RE.finditer(value))):
            line_end = value.find("\n", header.end())
            end = line_end if line_end >= 0 else len(value)
            value = value[: header.end()] + _TOKEN_RE.sub("[redacted]", value[header.end() : end]) + value[end:]
        return value
    if isinstance(value, list):
        return [_mask(item) for item in value]
    return {key: _mask(item) for key, item in value.items()} if isinstance(value, dict) else value


def _text(value: Any) -> str | None:
    return value.strip()[:_MAX_TEXT] or None if isinstance(value, str) else None


def _count(value: Any) -> int | None:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,15}", value.strip()):  # agents often quote a number
        value = int(value)
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53 else None


def _record(value: Any, *names: str) -> dict[str, str | None] | None:
    """The named texts of an object; None when it gives none of them."""
    found = {name: _text(value.get(name)) for name in names} if isinstance(value, dict) else {}
    return found if any(found.values()) else None


def _choice(value: Any, choices: tuple[str, ...]) -> str | None:
    return value if isinstance(value, str) and value in choices else None


def _texts_of(value: Any) -> list[str]:
    return [text for item in value[:_MAX_LIST] if (text := _text(item))] if isinstance(value, list) else []


# JSON-LD describes the page it is on: its count of items is often that page's alone.
_PAGE_COUNT_RE = re.compile(r"numberOfItems|(?i:json\W?ld\b|ld\+json)|\bItemList\b")


def _matches_total(count: int, repeated: int, total: int, page_size: int | None) -> bool:
    """A site may count an item it lists twice. A whole page of repeats is something else: the next page was not reached."""
    return count == total or (count + repeated == total and repeated < (page_size or count / 20))


def _whole(number: str) -> int:
    return int(re.sub(r"\D", "", number))


def _shows_more(text: str) -> bool:
    return (
        bool(_PAGER_RE.search(text))
        or any(not match.group("negated") for match in _CJK_PAGER_RE.finditer(text))
        or any(_whole(end) < _whole(last) for pattern in (_REACH_RE, _CJK_REACH_RE) for end, last in pattern.findall(text))
        or any(_whole(end) < _whole(total) for total, _, end in _JP_TOTAL_FIRST_RE.findall(text))
        or any(_whole(end) < _whole(total) for _, end, total in _JP_RANGE_FIRST_RE.findall(text))
    )


def _items(raw: dict[str, Any], paging: Any, page_seen: bool) -> dict[str, Any]:
    """The counts of a list. ``complete`` is true only with something to show for it: the agent's word is not enough.
    ``listed`` stands for ``count`` in that when the last run opened only a part of what all the list's pages name."""
    count, total, complete, given = _count(raw.get("count")), _count(raw.get("site_total")), raw.get("complete"), raw.get("check")
    total_source, repeated = _text(raw.get("total_source")), _count(raw.get("repeated"))
    limited = raw.get("limited") is True
    parts = raw["lists"] if isinstance(raw.get("lists"), dict) else {}
    found, done = _count(parts.get("found")), _count(parts.get("read"))
    listed = _count(raw.get("listed")) if limited else None
    if listed is not None and count is not None and listed < count:
        listed = None  # a list cannot be shorter than the part of it that was opened
    read = count if listed is None else listed
    check = None
    if isinstance(given, dict) and (method := _choice(given.get("method"), CHECK_METHODS)):
        check = {"method": method, "source": _text(given.get("source")), "count": _count(given.get("count"))}
    if complete is True:
        paged = isinstance(paging, dict) and _choice(paging.get("type"), PAGED) is not None
        size = _count(paging.get("page_size")) if isinstance(paging, dict) else None
        proofs = []
        if total is not None and total_source:
            matches = _matches_total(read or 0, repeated or 0, total, size)
            if not matches or not _PAGE_COUNT_RE.search(total_source):
                proofs.append(matches)
        if check and check["source"]:
            if check["method"] == "past_the_end":
                proofs.append(check["count"] == 0 and paged)
            elif check["method"] == "page_end":
                proofs.append(page_seen and not paged and not _shows_more(str(check["source"])))
            elif check["method"] == "second_source":
                settled = check["count"] == read and not _PAGE_COUNT_RE.search(str(check["source"]))
                proofs.append(settled)
                if settled and read and read + (repeated or 0) == total:
                    proofs = [True]  # the repeats are the site's own, however many
            else:
                proofs.append(True)
        every_list = not found or done is None or done == found
        complete = True if read and proofs and all(proofs) and every_list else None
    return {
        "count": count,
        "repeated": repeated,
        "limited": limited,
        "listed": listed,
        "lists": {"found": found, "read": done} if found and done is not None and done <= found else None,
        "site_total": total,
        "total_source": total_source,
        "complete": complete if isinstance(complete, bool) else None,
        "check": check,
    }


def _item(raw: Any) -> dict[str, str | None] | None:
    """A template that is one bare field, or has none, builds no address."""
    item = _record(raw, "id_field", "url_template")
    if item and item["url_template"] and not re.search(r"\{[^{}]+\}", re.sub(r"^\{[^{}]+\}$", "", item["url_template"])):
        item["url_template"] = None
    return item if item and any(item.values()) else None


def _robots(raw: dict[str, Any]) -> dict[str, Any]:
    status, delay = _choice(raw.get("status"), ROBOTS_STATUSES), raw.get("crawl_delay")

    def rules(name: str) -> list[str] | None:
        """None when they are not known, which is not the same as having none."""
        return _texts_of(raw[name]) if status in ("read", "none") and isinstance(raw.get(name), list) else None

    return {
        "status": status,
        "crawl_delay": _bounded(delay) if isinstance(delay, (int, float)) and not isinstance(delay, bool) else None,
        "disallowed": rules("disallowed"),
        "blocked_agents": rules("blocked_agents"),
        "terms_url": _text(raw.get("terms_url")),
    }


def _normalized(raw: dict[str, Any], page_seen: bool, own_chrome: bool) -> dict[str, Any]:
    """The report's fields, always the same keys, None or empty where the agent gave nothing usable."""
    calls = raw["endpoints"] if isinstance(raw.get("endpoints"), list) else []
    endpoints = [
        {"method": (_text(e.get("method")) or "GET").upper(), "url": url, "body": _text(e.get("body")), "purpose": _text(e.get("purpose"))}
        for e in calls[:_MAX_LIST]
        if isinstance(e, dict) and (url := _text(e.get("url")))
    ]
    items = raw["items"] if isinstance(raw.get("items"), dict) else {}
    fields = raw["fields"] if isinstance(raw.get("fields"), dict) else {}
    sample = raw["sample"] if isinstance(raw.get("sample"), list) else []
    access, detail = _record(raw.get("access"), "needs", "note"), _record(raw.get("detail"), "source", "request")
    if access:
        access["needs"] = _choice(access["needs"], ACCESS_NEEDS)
    if detail:
        detail["source"] = _choice(detail["source"], DETAIL_SOURCES)
    platform = raw.get("platform")
    others = raw["other_sources"] if isinstance(raw.get("other_sources"), list) else []
    robots = raw["robots"] if isinstance(raw.get("robots"), dict) else {}
    outcome = _choice(raw.get("outcome"), REPORT_OUTCOMES)
    blocked_by = (_choice(raw.get("blocked_by"), BLOCKED_BY) or "other") if outcome == "blocked" else None
    return {
        "outcome": outcome,
        "reason": _text(raw.get("reason")),
        "blocked_by": blocked_by,
        "to_unblock": (_WAY_IN_FROM_OWN_CHROME if own_chrome else _WAY_IN).get(blocked_by or ""),
        "endpoints": endpoints,
        "platform": _record({"vendor": platform} if isinstance(platform, str) else platform, "vendor", "tenant", "url"),
        "auth": _text(raw.get("auth")),
        "access": access,
        "pagination": _bounded(raw["pagination"]) if isinstance(raw.get("pagination"), dict) else None,
        "items": _items(items, raw.get("pagination"), page_seen) if items else None,
        "item": _item(raw.get("item")),
        "detail": detail,
        "fields": {
            str(name)[:200]: {"filled": _count(info.get("filled")), "wrong": _count(info.get("wrong")), "note": _text(info.get("note"))}
            for name, info in list(fields.items())[:_MAX_LIST]
            if isinstance(info, dict)
        },
        "sample": [_bounded(item) for item in sample[:_MAX_SAMPLE]],
        "other_sources": [source for other in others[:_MAX_LIST] if (source := _record(other, "type", "url"))],
        "robots": _robots(robots) if robots else None,
        "notes": _texts_of(raw.get("notes")),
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
    items = report["items"]
    if not items:
        return found
    count, total, check = items["count"], items["site_total"], items["check"]
    if check and check["method"] == "second_source" and check["count"] is not None:
        total = max(total or 0, check["count"])
    more = check["count"] if check and check["method"] == "past_the_end" else None
    whole = not items["limited"] or items["listed"] is not None  # what was read is meant to be all of the list
    lists, size = items["lists"], count if items["listed"] is None else items["listed"]
    if count == 0:
        found.append(_warning("no_items", "the client returned no items"))
    elif items["listed"] is not None and total is not None and items["listed"] + (items["repeated"] or 0) < total:
        found.append(_warning("incomplete_items", f"the list's pages gave {items['listed']} of the {total} items the site has"))
    elif count is not None and total is not None and count + (items["repeated"] or 0) < total and not items["limited"]:
        found.append(_warning("incomplete_items", f"the client returned {count} of the {total} items the site has"))
    elif lists and lists["read"] < lists["found"]:
        found.append(_warning("incomplete_items", f"the client reads {lists['read']} of the site's {lists['found']} lists"))
    elif more and whole:
        found.append(_warning("incomplete_items", f"the page after the last one had {more} more items"))
    elif items["complete"] is False and whole:
        found.append(_warning("incomplete_items", "the agent says the client cannot return every item"))
    elif count and items["complete"] is None and whole:
        found.append(_warning("completeness_unverified", f"nothing shows that the {size} items are all the site has"))
    if count:
        if not report["sample"]:
            found.append(_warning("sample_missing", "the report shows none of the items the client returned"))
        wrong = [f"{name} ({info['wrong']} of {info['filled'] or count})" for name, info in report["fields"].items() if info["wrong"]]
        if wrong:
            found.append(_warning("wrong_values", f"values that are not what the field says: {', '.join(wrong)}"))
        # A field without a count says nothing, so only counted ones are judged.
        sparse = [
            f"{name} ({info['filled']} of {count})"
            for name, info in report["fields"].items()
            if info["filled"] is not None and info["filled"] * 2 < count
        ]
        if sparse:
            found.append(_warning("mostly_empty_fields", f"mostly empty: {', '.join(sparse)}"))
    return found


def read_report(
    path: Path, scripts_dir: Path, *, page_seen: bool = True, own_chrome: bool = False
) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    """The agent's report with the warnings it calls for. One that holds a credential is dropped whole. ``page_seen`` is
    false when the run's browser was not used: what the agent says of the rendered page then shows nothing.
    ``own_chrome`` is true when the site was opened in the user's own Chrome."""
    try:
        if path.is_symlink() or not path.is_file():
            return None, [_warning("report_missing", "the agent wrote no report on this run")]
        with open(path, "rb") as f:
            content = f.read(_MAX_REPORT_BYTES + 1)
        if len(content) > _MAX_REPORT_BYTES:
            raise ValueError("too large")
        # PowerShell 5 redirection writes UTF-16 with a byte order mark.
        # A UTF-32 BOM starts with the UTF-16 BOM bytes, so UTF-32 is checked first.
        if content.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            encoding = "utf-32"
        elif content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            encoding = "utf-16"
        else:
            encoding = "utf-8-sig"
        raw = json.loads(content.decode(encoding))
        if not isinstance(raw, dict):
            raise ValueError("not an object")
        report = _normalized(without_secrets(raw, scripts_dir), page_seen, own_chrome)  # before any text is cut, which could hide part of one
        text = json.dumps(report, ensure_ascii=False, indent=1)
    except (OSError, ValueError, RecursionError):
        return None, [_warning("report_unreadable", "the agent's report is not the JSON object it was asked for")]
    if text_holds_secret(text, scripts_dir):
        return None, [_warning("secret_in_report", "the agent's report held a credential, so it is left out")]
    report = _mask(report)
    return report, _quality_warnings(report)
