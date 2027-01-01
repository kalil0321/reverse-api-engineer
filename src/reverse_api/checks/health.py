"""Whether a client still works: what its answer looks like, against the last good one."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import suppress
from functools import lru_cache
from typing import Any

from .envelope import ERRORS, Failure, data_in, failure_of, failure_of_each, filled, found_nothing, is_data_list, is_own
from .secrets import reads_as_credential

_ID_KEYS = ("id", "url", "link", "href", "slug", "key", "sku")
_MAX_NEW = 20
SHAPE_VERSION = 3
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z_-]*\d?")
# What a log line starts with, and some of its text: "[1/3] Fetching", "[*] Done", "[2026-01-01 10:00:00]: Started".
_LOG_TAG_RE = re.compile(r"""\[[^\[\]{}"\n]+\]:?[ \t]+[^\s,\]}]""")


@lru_cache(maxsize=1)  # the same output is read for its items, its errors and what stands beside the items
def _json_in(output: str) -> Any:
    """The JSON a client printed, among its logs when there are any; a list when it printed a value a line. None without."""
    output = output.lstrip("\ufeff")
    with suppress(ValueError, RecursionError):
        return json.loads(output)
    with suppress(ValueError, RecursionError):
        # Use physical line endings, not Unicode separators inside JSON strings.
        lines = output.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        return [json.loads(line) for line in lines if line.strip()] or None
    # Logs can surround an answer. A broken record invalidates the whole stream.
    found = []
    line_end = re.compile(r"[ \t\r]*(?:\n|$)")
    end, decoder = 0, json.JSONDecoder()
    for start in re.finditer(r'(?m)^[ \t]*(?=\{|"|\[(?!\w+\][ \t]))', output):
        if start.end() < end:
            continue
        try:
            value, end = decoder.raw_decode(output, start.end())
        except (ValueError, RecursionError):
            if _LOG_TAG_RE.match(output, start.end()):
                continue
            return None
        if not line_end.match(output, end):
            return None
        found.append((end - start.end(), value))
    values = [value for _, value in found]
    if len(values) > 1 and all(isinstance(value, dict) for value in values):
        if set.intersection(*(set(value) for value in values)) or not any(map(_lists_in, values)):
            return values
    return _pages_of(values) or max(found, key=lambda pair: pair[0])[1] if found else None


def _pages_of(values: list[Any]) -> list[Any] | None:
    """One list of the alike records that several lists hold, such as the pages of an answer printed one by one. None
    when the records have less than half of their fields in common, or when one of the lists holds all the others."""
    pages = [value for value in values if value != []]
    if len(pages) < 2 or not all(isinstance(page, list) and all(isinstance(row, dict) for row in page) for page in pages):
        return None
    rows = [row for page in pages for row in page]
    if 2 * len(set.intersection(*map(set, rows))) < len(set.union(*map(set, rows))):
        return None
    longest = {json.dumps(row, sort_keys=True) for row in max(pages, key=len)}
    return None if all(json.dumps(row, sort_keys=True) in longest for row in rows) else rows


def _lists_in(value: dict[str, Any], path: str = "", depth: int = 0) -> dict[str, list[Any]]:
    """The lists an object holds, by their path; an object of alike records, each under its own key, is one too. What a
    list of errors holds is no item."""
    lists: dict[str, list[Any]] = {}
    for key, held in value.items():
        if key in ERRORS:
            continue
        if isinstance(held, list):
            lists[f"{path}{_part(key)}"] = held
        elif isinstance(held, dict) and depth < 3 and is_own(key) and not reads_as_credential(key):
            lists |= _lists_in(held, f"{path}{_part(key)}/", depth + 1)
    if len(value) >= 2 and all(isinstance(row, dict) and row for row in value.values()):
        if len(set.intersection(*(set(row) for row in value.values()))) >= 2:
            lists[f"{path}*"] = [{"key": key, **row} for key, row in value.items()]
    return lists


def _held_at(value: dict[str, Any], last: dict[str, Any], clean: Callable[[str], str]) -> tuple[list[Any], str]:
    path: str = last["listed_in"]
    if version_of(last) == 1:
        literal = value.get(path)
        return (literal if isinstance(literal, list) else []), _part(path)
    held: Any = value
    for part in path.split("/"):
        if not isinstance(held, dict):
            held = None
            break
        if part == "*":
            return [{"key": key, **row} for key, row in held.items() if isinstance(row, dict)], path
        wanted = _part(_unescaped(part), clean)
        held = next((one for key, one in held.items() if _part(key, clean) == wanted), None)
    if isinstance(held, list):
        return held, path
    return next(((one, at) for at, one in _lists_in(value).items() if _unescaped(at) == path), ([], path))


def _field_name(name: str, clean: Callable[[str], str] = str) -> str:
    """Only short field names belong in a baseline or a message. Other keys can be values."""
    if re.fullmatch(r"field-[0-9a-f]{16}", name) and clean(name) == name:
        return name
    parts = name.split(".")
    plain = all(re.fullmatch(r"[A-Za-z_][A-Za-z_/~*-]{0,14}\d?", part) for part in parts)
    if plain and not any(map(reads_as_credential, parts[:-1])) and clean(name) == name:
        return name
    return f"field-{_digest(name)}"


def _part(key: str, clean: Callable[[str], str] = str) -> str:
    return _field_name(key, clean).replace("~", "~0").replace("/", "~1").replace("*", "~2")


def _unescaped(path: str) -> str:
    return path.replace("~2", "*").replace("~1", "/").replace("~0", "~")


def clean_names(shape: dict[str, Any], clean: Callable[[str], str]) -> None:
    """Use the same names for the incoming answer and the saved comparison."""
    for field in ("fields", "texts"):
        shape[field] = {_field_name(name, clean): held for name, held in shape.get(field, {}).items()}
    shape["around"] = [_field_name(name, clean) for name in shape.get("around", [])]
    if path := shape["listed_in"]:
        shape["listed_in"] = "/".join(part if part == "*" else _part(_unescaped(part), clean) for part in path.split("/"))


def failure_in(output: str) -> Failure | None:
    """The failure a client printed as its whole answer, in JSON: one object, or nothing but such objects."""
    value = _json_in(output)
    if isinstance(value, list):
        return failure_of_each(value)
    if not isinstance(value, dict) or (filled(value.get("id")) and value.keys() <= {"id", *ERRORS}):
        return None
    return failure_of(value, _lists_in(value))


def holds_no_answer(output: str) -> bool:
    """Whether a client printed an object whose place for the answer is there and empty."""
    value = _json_in(output)
    return isinstance(value, dict) and data_in(value, _lists_in(value)) is False


def items_of(
    output: str, last: dict[str, Any] | None = None, clean: Callable[[str], str] = str,
) -> tuple[list[Any] | None, str | None]:
    """The items a client printed, and the path of the list that holds them when it printed an object: a JSON list, one
    JSON value a line, or the object's longest list of records. They are looked for where the ``last`` shape had them.
    None when it is no JSON."""
    value = _json_in(output)
    if not isinstance(value, dict):
        return (value if isinstance(value, list) else None), None
    if last is not None:
        if last["listed_in"] is None:  # each object printed was an item
            return [value], None
        return _held_at(value, last, clean)
    lists = _lists_in(value)
    if not lists:
        return [value], None
    data = [path for path in lists if is_data_list(path)]
    candidates = [path for path in data if lists[path]]
    if data and not candidates and "id" not in value:
        candidates = [path for path in lists if lists[path] and all(map(is_own, path.split("/")))] or data
    path = max(candidates or lists, key=lambda p: (any(isinstance(item, dict) for item in lists[p]), len(lists[p]), -p.count("/")))
    plain, fields = path.endswith("*") or not any(isinstance(item, dict) for item in lists[path]), _plain_fields(value)
    if not lists[path] and not filled(value.get("id")) and found_nothing(value, path):
        return [], path
    if plain and (filled(value.get("id")) or (len(fields) >= 3 and any(map(is_own, fields)))):  # a record, with its tags or pictures
        return [value], None
    return lists[path], path


def fields_around(output: str) -> list[str]:
    """The plain fields filled beside the list, such as the name and price of a product printed with its reviews."""
    value = _json_in(output)
    return _plain_fields(value) if isinstance(value, dict) else []


def _plain_fields(value: dict[str, Any]) -> list[str]:
    return [_field_name(name) for name, held in value.items() if not isinstance(held, (list, dict)) and filled(held)]


def _fields_of(row: dict[str, Any], version: int, path: str = "", depth: int = 0) -> Iterator[tuple[str, Any]]:
    """The fields of a record, those of the objects in it by their path. An object whose keys are data is one field."""
    for name, value in row.items():
        if version > 2:  # a dot of the name's own is no step of the path
            name = name.replace("\\", "\\\\").replace(".", "\\.")
        named = isinstance(value, dict) and 0 < len(value) <= 40 and all(_NAME_RE.fullmatch(str(key)) for key in value)
        if named and depth < 3 and not reads_as_credential(name):
            yield from _fields_of(value, version, f"{path}{name}.", depth + 1)
        else:
            yield f"{path}{name}", value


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


def shape_of(items: list[Any], listed_in: str | None = None, around: Iterable[str] = (), version: int = SHAPE_VERSION) -> dict[str, Any]:
    """What is kept of an answer: counts, how full each field is and of what, and digests of the ids. No value is kept.
    Version 1 knew neither the fields inside objects nor the texts that stand for nothing, version 2 not a dot in a name:
    an answer is given these shapes only to be compared with one kept so."""
    rows = [item if isinstance(item, dict) else {"the item": item} for item in items]
    kinds: dict[str, Counter[str]] = {}
    texts: dict[str, set[str]] = {}
    for row in rows:
        for name, value in _fields_of(row, version) if version > 1 else row.items():
            name = _field_name(name)
            held = kinds.setdefault(name, Counter())
            if filled(value) if version > 1 else value not in (None, "", [], {}):
                held[_kind(value)] += 1
                if isinstance(value, str):
                    texts.setdefault(name, set()).add(_digest(value))
    key = _id_field(rows)
    return {
        "version": version,
        "count": len(items),
        "listed_in": listed_in,
        "around": sorted(around),
        "fields": {name: dict(held) for name, held in kinds.items()},
        "texts": {name: len(held) for name, held in texts.items()} if version > 1 else {},
        "id_field": key,
        "ids": sorted({_digest(row[key]) for row in rows if row.get(key) not in (None, "")}) if key else [],
    }


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def version_of(shape: dict[str, Any]) -> int:
    return int(shape.get("version", 2 if "texts" in shape else 1))


def is_shape(value: Any) -> bool:
    """Whether what was read back from the disk is a shape, whole."""
    return (
        isinstance(value, dict)
        and value.keys() >= {"count", "listed_in", "id_field", "ids", "fields"}
        and _is_count(value.get("version", 1))
        and 1 <= value.get("version", 1) <= SHAPE_VERSION
        and _is_count(value["count"])
        and isinstance(value.get("texts", {}), dict)
        and all(_is_count(n) and n <= value["count"] for n in value.get("texts", {}).values())
        and isinstance(value.get("around", []), list)
        and all(isinstance(name, str) for name in value.get("around", []))
        and all(isinstance(value[key], (str, type(None))) for key in ("listed_in", "id_field"))
        and isinstance(value["ids"], list)
        and len(value["ids"]) <= value["count"]
        and all(isinstance(digest, str) for digest in value["ids"])
        and isinstance(value["fields"], dict)
        and (value["count"] > 0 or not value["fields"])
        and all(
            isinstance(name, str)
            and isinstance(held, dict)
            and all(isinstance(kind, str) and _is_count(n) for kind, n in held.items())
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
    around = before.get("around", [])
    lost = [name for name in around if name not in now["around"]]
    if len(lost) >= 2 and len(lost) * 2 > len(around):
        found.append(_finding("field_gone", f"{', '.join(lost)} are empty beside the list"))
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
        elif now["count"] >= 5 and now["texts"].get(name) == 1 and before.get("texts", {}).get(name, 0) >= max(5, 0.8 * had):
            found.append(_finding("field_same", f"{name} is the same in every item"))
    return found


def says_nothing(shape: dict[str, Any]) -> bool:
    """Whether there are items, and not one of their fields holds anything."""
    return bool(shape["count"]) and not any(sum(held.values()) for held in shape["fields"].values())


def news_since(before: dict[str, Any], now: dict[str, Any], items: list[Any]) -> dict[str, Any]:
    """The items that came and went; all None when nothing tells the items apart in both answers."""
    key = now["id_field"]
    if not key or key != before["id_field"]:
        return {"added": None, "removed": None, "new_items": []}
    known, seen = set(before["ids"]), set(now["ids"])
    new = {_digest(item[key]): item for item in reversed(items) if isinstance(item, dict) and item.get(key) not in (None, "")}
    fresh = [item for digest, item in reversed(new.items()) if digest not in known]
    return {"added": len(fresh), "removed": len(known - seen), "new_items": fresh[:_MAX_NEW]}
