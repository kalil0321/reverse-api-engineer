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


def _unnamed(script: dict[str, Any]) -> bool:
    return script["id"] in (None, "<id>")


def _pairs(page: list[dict[str, Any]], known: list[dict[str, Any]]) -> dict[int, int]:
    """Which known script each unnamed script of a page is another sight of: unchanged ones first, then those that
    share most fields, so that the order of the scripts does not decide."""
    found: dict[int, int] = {}
    close = []
    for i, script in enumerate(page):
        if not _unnamed(script):
            continue
        exact = next((k for k, other in enumerate(known) if other == script and k not in found.values()), None)
        if exact is not None:
            found[i] = exact
            continue
        fields = _fields(script["schema"])
        for k, other in enumerate(known):
            if other["id"] == script["id"] and type(other["schema"]) is type(script["schema"]):
                close.append((-len(fields & _fields(other["schema"])), i, k))
    for shared, i, k in sorted(close):
        if shared and i not in found and k not in found.values():
            found[i] = k
    return found


def merge_scripts(*pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The scripts of these pages, each once. Scripts without a name of their own stay apart on the page they share,
    unless there are too many."""
    known: list[dict[str, Any]] = []
    for page in pages:
        pairs = _pairs(page, known)
        for i, script in enumerate(page):
            same = pairs.get(i) if _unnamed(script) else next((k for k, other in enumerate(known) if other["id"] == script["id"]), None)
            if same is None and len(known) < MAX_SCRIPTS:
                known.append(script)
                continue
            if same is None and _unnamed(script):
                same = next((k for k, other in enumerate(known) if other["id"] == script["id"]), None)
            if same is not None:
                known[same] = {"id": script["id"], "schema": merge(known[same]["schema"], script["schema"])}
    return known


def page_shape(scripts: list[dict[str, Any]]) -> dict[str, Any]:
    """What tells two pages apart, whatever the order of their scripts and however often each was seen."""
    shape: dict[str, Any] = {}
    for script in scripts:
        name = str(script["id"])
        shape[name] = merge(shape[name], script["schema"]) if name in shape else script["schema"]
    return shape
