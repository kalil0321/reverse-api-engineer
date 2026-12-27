"""Whether a client still works: what its answer looks like, against the last good one."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Iterator
from functools import lru_cache
from typing import Any

from .envelope import ERRORS, Failure, data_in, failure_of, failure_of_each, filled, is_data_list, is_own
from .secrets import reads_as_credential

_ID_KEYS = ("id", "url", "link", "href", "slug", "key", "sku")
_MAX_NEW = 20
SHAPE_VERSION = 3
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z_-]*\d?")


@lru_cache(maxsize=1)  # the same output is read for its items, its errors and what stands beside the items
def _json_in(output: str) -> Any:
    """The JSON a client printed, among its logs when there are any; a list when it printed a value a line. None without."""
    output = output.lstrip("\ufeff")
    try:
        return json.loads(output)
    except (ValueError, RecursionError):
        pass
    try:
        return [json.loads(line) for line in output.splitlines() if line.strip()] or None
    except (ValueError, RecursionError):
        pass  # other words are among them
    found: list[tuple[int, Any]] = []
    at, misses, decoder = 0, 0, json.JSONDecoder()
    for start in re.finditer(r"(?m)^(?=[\[{])", output):
        if start.end() < at or misses > 200:
            continue
        try:
            value, end = decoder.raw_decode(output, start.end())
        except (ValueError, RecursionError):
            misses += 1
            continue
        line_end = output.find("\n", end)
        if not output[end : line_end if line_end >= 0 else len(output)].strip():  # a log may well start with "[1] "
            found.append((end - start.end(), value))
            at = end
    if not found:
        return None
    if len(found) > 1 and all(isinstance(value, dict) for _, value in found):
        names = Counter(name for _, value in found for name in value)
        alike = max(names.values(), default=0) == len(found)
        if alike or not any(_lists_in(value) for _, value in found):  # records, not a log and an answer
            return [value for _, value in found]
    return max(found, key=lambda pair: pair[0])[1]


def _lists_in(value: dict[str, Any], path: str = "", depth: int = 0) -> dict[str, list[Any]]:
    """The lists an object holds, by their path; an object of alike records, each under its own key, is one too. What a
    list of errors holds is no item."""
    lists: dict[str, list[Any]] = {}
    for key, held in value.items():
        if key in ERRORS:
            continue
        if isinstance(held, list):
            lists[f"{path}{_part(key)}"] = held
        elif isinstance(held, dict) and depth < 3 and not reads_as_credential(key):
            lists |= _lists_in(held, f"{path}{_part(key)}/", depth + 1)
    if (records := _keyed(value)) is not None:
        lists[f"{path}*"] = records
    return lists


def _keyed(value: dict[str, Any]) -> list[Any] | None:
    """The records of an object that holds nothing else, each with its key as its id."""
    if len(value) < 2 or not all(isinstance(held, dict) and held for held in value.values()):
        return None
    shared = set.intersection(*(set(held) for held in value.values()))
    return [{"key": key, **held} for key, held in value.items()] if len(shared) >= 2 else None


def _held_at(value: dict[str, Any], path: str) -> tuple[list[Any], str]:
    """The list at a path, and that path as it is written now: the shapes of before version 3 left a key's own / as it is."""
    path = "/".join(part if part == "*" else _part(_unescaped(part)) for part in path.split("/"))
    held: Any = value
    for part in path.split("/"):
        if part == "*" and isinstance(held, dict):
            held = [{"key": key, **record} for key, record in held.items() if isinstance(record, dict)]
        else:
            held = next((one for key, one in held.items() if _part(key) == part), None) if isinstance(held, dict) else None
    if isinstance(held, list):
        return held, path
    return next(((one, at) for at, one in _lists_in(value).items() if _unescaped(at) == path), ([], path))


def _field_name(name: str) -> str:
    """Only short field names belong in a baseline or a message. Other keys can be values."""
    if re.fullmatch(r"field-[0-9a-f]{16}", name):
        return name
    parts = name.split(".")
    if all(re.fullmatch(r"[A-Za-z_][A-Za-z_/~*-]{0,14}\d?", part) for part in parts) and not any(map(reads_as_credential, parts[:-1])):
        return name
    return f"field-{_digest(name)}"


def _part(key: str) -> str:
    return _field_name(key).replace("~", "~0").replace("/", "~1").replace("*", "~2")


def _unescaped(path: str) -> str:
    return path.replace("~2", "*").replace("~1", "/").replace("~0", "~")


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


def items_of(output: str, last: dict[str, Any] | None = None) -> tuple[list[Any] | None, str | None]:
    """The items a client printed, and the path of the list that holds them when it printed an object: a JSON list, one
    JSON value a line, or the object's longest list of records. They are looked for where the ``last`` shape had them.
    None when it is no JSON."""
    value = _json_in(output)
    if not isinstance(value, dict):
        return (value if isinstance(value, list) else None), None
    if last is not None:
        if last["listed_in"] is None:  # each object printed was an item
            return [value], None
        return _held_at(value, last["listed_in"])
    lists = _lists_in(value)
    if not lists:
        return [value], None
    data = [path for path in lists if is_data_list(path)]
    candidates = [path for path in data if lists[path]]
    if data and not candidates and "id" not in value:
        candidates = [path for path in lists if lists[path] and all(map(is_own, path.split("/")))] or data
    path = max(candidates or lists, key=lambda p: (any(isinstance(item, dict) for item in lists[p]), len(lists[p]), -p.count("/")))
    plain, fields = path.endswith("*") or not any(isinstance(item, dict) for item in lists[path]), _plain_fields(value)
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
    around = [_field_name(name) for name in before.get("around", [])]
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
        shown = _field_name(name)
        held = now["fields"].get(shown) or {}
        still = sum(held.values()) / now["count"]
        usual = max(was, key=lambda kind: was[kind])
        steady = was[usual] >= 0.9 * had  # a field of mixed kinds is free to vary
        if not still and (1 - share) ** now["count"] > 0.05:
            continue  # so few items may well go without it
        if not still:
            found.append(_finding("field_gone", f"{shown} is empty everywhere, {share:.0%} of the items had it"))
        elif still < share / 2 and share * now["count"] - sum(held.values()) >= 3:
            found.append(_finding("field_emptier", f"{shown} is filled for {still:.0%} of the items, {share:.0%} before"))
        elif steady and held.get(usual, 0) * 2 < sum(held.values()):
            found.append(_finding("field_changed", f"{shown} mostly holds {max(held, key=lambda kind: held[kind])}, it held {usual}"))
        elif now["count"] >= 5 and now["texts"].get(shown) == 1 and before.get("texts", {}).get(name, 0) >= max(5, 0.8 * had):
            found.append(_finding("field_same", f"{shown} is the same in every item"))
    return found


def says_nothing(shape: dict[str, Any]) -> bool:
    """Whether there are items, and not one of their fields holds anything."""
    return bool(shape["count"]) and not any(sum(held.values()) for held in shape["fields"].values())


def _shown_item(value: Any) -> Any:
    if isinstance(value, dict):
        return {name: "***" if isinstance(held, dict) and reads_as_credential(name) else _shown_item(held) for name, held in value.items()}
    return [_shown_item(item) for item in value] if isinstance(value, list) else value


def news_since(before: dict[str, Any], now: dict[str, Any], items: list[Any]) -> dict[str, Any]:
    """The items that came and went; all None when nothing tells the items apart in both answers."""
    key = now["id_field"]
    if not key or key != before["id_field"]:
        return {"added": None, "removed": None, "new_items": []}
    known, seen = set(before["ids"]), set(now["ids"])
    new = {_digest(item[key]): item for item in reversed(items) if isinstance(item, dict) and item.get(key) not in (None, "")}
    fresh = [item for digest, item in reversed(new.items()) if digest not in known]
    return {"added": len(fresh), "removed": len(known - seen), "new_items": [_shown_item(item) for item in fresh[:_MAX_NEW]]}
