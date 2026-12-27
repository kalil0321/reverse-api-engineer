"""Whether a client still works: what its answer looks like, against the last good one."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from typing import Any

_ID_KEYS = ("id", "url", "link", "href", "slug", "key", "sku")
_MAX_NEW = 20

# Read in the end of what a failed client printed, where the reason is.
_REFUSED_RE = re.compile(
    r"(?i)\b(?:HTTP(?:/[\d.]+)?|status|code|error)\W{0,3}(?:code\W{0,3})?(?:401|403|429)\b"
    r"|\b(?:401|403|429)\W{1,3}(?:client error|forbidden|unauthorized|too many)"
    r"|access denied|captcha|just a moment|verify you are human|check meant for a person|too many requests"
)
_SILENT_RE = re.compile(
    r"(?i)timed?[ -]?out|(?:could not|couldn't|cannot) (?:resolve|connect)|name or service not known|getaddrinfo|no address associated"
    r"|connection (?:refused|reset|aborted|error)|temporarily unavailable|\b5\d\d\W{1,3}(?:server error|bad gateway|service|gateway|internal)"
    r"|\b(?:HTTP(?:/[\d.]+)?|status|code)\W{0,3}(?:code\W{0,3})?5\d\d\b"
)
# A fault of the code, whatever word it names, and the lines of code a traceback quotes.
_CODE_FAULT_RE = re.compile(r"(?m)^(?:Key|Index|Type|Name|Attribute|Import|ModuleNotFound|Syntax)Error\b.*$")
_QUOTED_CODE_RE = re.compile(r"(?m)^[ \t]+.*$")


def items_of(output: str, last: dict[str, Any] | None = None) -> tuple[list[Any] | None, str | None]:
    """The items a client printed, and the key that holds them when it printed an object: a JSON list, one JSON value a
    line, or the object's longest list of records. Look where the ``last`` shape had them. Return None for non-JSON output
    and raise ValueError when the client reports only an error."""
    try:
        value = json.loads(output)
    except ValueError:
        try:
            return [json.loads(line) for line in output.splitlines() if line.strip()] or None, None
        except ValueError:
            return None, None
    if not isinstance(value, dict):
        return (value if isinstance(value, list) else None), None
    if value.keys() <= {"error", "errors"} and (error := value.get("error") or value.get("errors")):
        raise ValueError(error if isinstance(error, str) and error.strip() else "the client returned only an error")
    if last is not None:
        if last["listed_in"] is None:  # each object printed was an item
            return [value], None
        held = value.get(last["listed_in"])
        return (held if isinstance(held, list) else []), last["listed_in"]
    lists = {key: held for key, held in value.items() if isinstance(held, list)}
    if not lists:
        return [value], None
    key = max(lists, key=lambda k: (any(isinstance(item, dict) for item in lists[k]), len(lists[k])))
    return lists[key], key


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return "text" if isinstance(value, str) else "list" if isinstance(value, list) else "object" if isinstance(value, dict) else "other"


def _id_field(rows: list[dict[str, Any]]) -> str | None:
    """The field that tells the items apart, when nearly every item has its own value for it."""
    for key in _ID_KEYS:
        values = {str(row[key]) for row in rows if isinstance(row.get(key), (str, int)) and row[key] != ""}
        if rows and len(values) >= 0.98 * len(rows):
            return key
    return None


def _digest(value: Any) -> str:
    return hashlib.sha256(str(value).encode("utf-8", "replace")).hexdigest()[:16]


def shape_of(items: list[Any], listed_in: str | None = None) -> dict[str, Any]:
    """What is kept of an answer: counts, how full each field is and of what, and digests of the ids. No value is kept."""
    rows = [item if isinstance(item, dict) else {"the item": item} for item in items]
    kinds: dict[str, Counter[str]] = {}
    for row in rows:
        for name, value in row.items():
            held = kinds.setdefault(str(name), Counter())
            if value not in (None, "", [], {}):
                held[_kind(value)] += 1
    key = _id_field(rows)
    return {
        "count": len(items),
        "listed_in": listed_in,
        "fields": {name: dict(held) for name, held in kinds.items()},
        "id_field": key,
        "ids": sorted({_digest(row[key]) for row in rows if row.get(key) not in (None, "")}) if key else [],
    }


def is_shape(value: Any) -> bool:
    """Whether what was read back from the disk is a shape, whole."""
    return (
        isinstance(value, dict)
        and value.keys() >= {"count", "listed_in", "id_field", "ids", "fields"}
        and type(value["count"]) is int
        and value["count"] >= 0
        and all(isinstance(value[key], (str, type(None))) for key in ("listed_in", "id_field"))
        and isinstance(value["ids"], list)
        and all(isinstance(digest, str) for digest in value["ids"])
        and isinstance(value["fields"], dict)
        and (value["count"] > 0 or not value["fields"])
        and all(
            isinstance(name, str)
            and isinstance(held, dict)
            and all(isinstance(kind, str) and type(n) is int and n >= 0 for kind, n in held.items())
            for name, held in value["fields"].items()
        )
        and all(sum(held.values()) <= value["count"] for held in value["fields"].values())
    )


def _finding(code: str, message: str) -> dict[str, str]:
    return {"code": code, "message": message}


def broken_since(before: dict[str, Any], now: dict[str, Any]) -> list[dict[str, str]]:
    """What shows that the site no longer answers as it did. New and gone items are the site's life, not a break."""
    if not now["count"]:
        return [_finding("no_items", f"no item came back, {before['count']} did before")] if before["count"] else []
    if not before["count"]:
        return []
    found = []
    if now["count"] * 2 <= before["count"]:
        found.append(_finding("fewer_items", f"{now['count']} items came back, {before['count']} did before"))
    for name, was in before["fields"].items():
        had = sum(was.values())
        share = had / before["count"]
        if share < 0.5:
            continue
        held = now["fields"].get(name) or {}
        still = sum(held.values()) / now["count"]
        usual = max(was, key=lambda kind: was[kind])
        steady = was[usual] >= 0.9 * had  # a field of mixed kinds is free to vary
        if not still:
            found.append(_finding("field_gone", f"{name} is empty everywhere, {share:.0%} of the items had it"))
        elif still < share / 2:
            found.append(_finding("field_emptier", f"{name} is filled for {still:.0%} of the items, {share:.0%} before"))
        elif steady and held.get(usual, 0) * 2 < sum(held.values()):
            found.append(_finding("field_changed", f"{name} mostly holds {max(held, key=lambda kind: held[kind])}, it held {usual}"))
    return found


def news_since(before: dict[str, Any], now: dict[str, Any], items: list[Any]) -> dict[str, Any]:
    """The items that came and went; all None when nothing tells the items apart in both answers."""
    key = now["id_field"]
    if not key or key != before["id_field"]:
        return {"added": None, "removed": None, "new_items": []}
    known, seen = set(before["ids"]), set(now["ids"])
    new = {_digest(item[key]): item for item in reversed(items) if isinstance(item, dict) and item.get(key) not in (None, "")}
    fresh = [item for digest, item in reversed(new.items()) if digest not in known]
    return {"added": len(fresh), "removed": len(known - seen), "new_items": fresh[:_MAX_NEW]}


def why_it_failed(output: str) -> str:
    """"blocked", "unreachable" or "failed", from the end of what a client that stopped printed."""
    end = _CODE_FAULT_RE.sub("", output[-3000:])
    if "Traceback (most recent call last)" in output:
        end = _QUOTED_CODE_RE.sub("", end)
    if _REFUSED_RE.search(end):
        return "blocked"
    return "unreachable" if _SILENT_RE.search(end) else "failed"
