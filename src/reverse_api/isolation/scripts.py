"""The JSON scripts of a page, seen once or many times: which of them are the same script."""

from __future__ import annotations

from typing import Any

from .names import MAX_SCRIPTS, merge


def _fields(schema: Any) -> set[str]:
    """The names a script is recognised by, its own or those of the items it lists. Placeholders tell nothing: every
    JSON-LD script has the ``<key>`` that stands for ``@type``."""
    if isinstance(schema, list) and len(schema) == 1:
        schema = schema[0]
    return {name for name in schema if name != "..." and not name.startswith("<")} if isinstance(schema, dict) else set()


def _same(script: dict[str, Any], known: list[dict[str, Any]], taken: set[int]) -> int | None:
    """Which known script this one is another sight of: the one with its name, else the one that shares most fields."""
    free = [i for i, other in enumerate(known) if i not in taken and other["id"] == script["id"]]
    if script["id"] not in (None, "<id>"):
        return free[0] if free else None
    schema, fields = script["schema"], _fields(script["schema"])
    shared = {i: len(fields & _fields(known[i]["schema"])) for i in free if type(known[i]["schema"]) is type(schema)}
    best = max(shared, key=lambda i: shared[i], default=None)
    return best if best is not None and shared[best] else None


def merge_scripts(*pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The scripts of these pages, each once. Scripts without a name of their own stay apart on the page they share."""
    known: list[dict[str, Any]] = []
    for page in pages:
        taken: set[int] = set()
        left = []
        for script in page:  # unchanged ones first, so that a look-alike does not take their place
            exact = next((i for i, other in enumerate(known) if i not in taken and other == script), None)
            if exact is None:
                left.append(script)
            elif script["id"] in (None, "<id>"):
                taken.add(exact)
        for script in left:
            found = _same(script, known, taken)
            if found is not None:
                known[found] = {"id": script["id"], "schema": merge(known[found]["schema"], script["schema"])}
            elif len(known) < MAX_SCRIPTS:
                found = len(known)
                known.append(script)
            if found is not None and script["id"] in (None, "<id>"):
                taken.add(found)
    return known
