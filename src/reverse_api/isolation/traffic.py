"""What an isolated run's model sees of captured traffic: its structure, never its values.

Methods, routes, header, cookie and field names and the types of values are kept. Every value is replaced: header
values by a placeholder, query and body values by their type, path segments that look like data by a typed parameter,
and the literals of GraphQL documents by placeholders. What cannot be parsed is left out, never passed through.

The literals kept are fixed vocabulary: media types, authorization schemes, ``XMLHttpRequest``, and persisted-query
hashes (a hash checked against its document when the document is there).

A name is kept when it reads as structure. Names that look like data (ids, emails, long digit or hex runs, base64-like
tokens) and names equal to a credential value seen anywhere in the capture are replaced. A name spelled like a word
cannot be told from data by its spelling: a username as a lowercase path segment, a person's name as a JSON key or a
custom header name stays, unless three or more of them answer with the same shape and so read as a parameter. An error
that names share does not count for those that otherwise answer, when no two of them do so with the same shape.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote, urlsplit

from .credentials import _credentials
from .names import (
    MAX_NAMES,
    MAX_OPERATIONS,
    media,
    merge,
)
from .policy import IsolationError, origin_of
from .scripts import merge_scripts, page_shape
from .shaper import Shaper

MAX_OBSERVATIONS = 200
MAX_ROUTES = 2_000  # distinct routes read before parameters are inferred
MAX_SEGMENTS = 24
MAX_OUTPUT_CHARS = 400_000

_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS", "TRACE", "CONNECT"}

_STATIC_MEDIA = ("image/", "font/", "video/", "audio/", "text/css", "application/wasm", "application/font")
_STATIC_SUFFIXES = (
    ".js",
    ".mjs",
    ".css",
    ".map",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".avif",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".mp4",
    ".webm",
    ".mp3",
    ".wasm",
)


def _static(path: str, response_media: str | None) -> bool:
    if response_media and (response_media.endswith(("/json", "+json")) or response_media == "text/html"):
        return False
    if response_media and (response_media.startswith(_STATIC_MEDIA) or "javascript" in response_media or "ecmascript" in response_media):
        return True
    return path.lower().endswith(_STATIC_SUFFIXES)


def observe(entries: Iterable[Any] | Any, *, origins: Iterable[str] | None = None) -> dict[str, Any]:
    """The structure of HAR entries, for an isolated run's model. ``origins`` keeps only requests to those origins.

    Requests with the same method, route and status are one observation, their shapes merged.
    """
    listed = list(entries) if isinstance(entries, Iterable) and not isinstance(entries, (str, bytes, dict)) else []
    allowed = set(origins) if origins is not None else None
    shaper = Shaper(_credentials(listed))
    left_out = {"other_origin": 0, "static": 0, "unparseable": 0, "websocket": 0, "over_limit": 0}
    other_origins: dict[str, int] = {}
    shaped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in listed:
        request = entry.get("request") if isinstance(entry, dict) else None
        if not isinstance(request, dict) or not isinstance(request.get("url"), str):
            left_out["unparseable"] += 1
            continue
        try:
            origin = origin_of(request["url"])
            parts = urlsplit(request["url"].strip(" "))
        except (IsolationError, ValueError):
            left_out["unparseable"] += 1
            continue
        if allowed is not None and origin not in allowed:
            left_out["other_origin"] += 1
            other_origins[origin] = other_origins.get(origin, 0) + 1
            continue
        if entry.get("_webSocketMessages"):
            left_out["websocket"] += 1
            continue
        response: dict[str, Any] = entry["response"] if isinstance(entry.get("response"), dict) else {}
        content: dict[str, Any] = response["content"] if isinstance(response.get("content"), dict) else {}
        if _static(parts.path, media(content.get("mimeType"))):
            left_out["static"] += 1
            continue
        method = request.get("method")
        method = method.upper() if isinstance(method, str) and method.upper() in _METHODS else "GET" if method is None else "OTHER"
        raw_segments = parts.path.split("/")[1:]
        segments = [shaper.segment(s) for s in raw_segments[:MAX_SEGMENTS]] + (["{...}"] if len(raw_segments) > MAX_SEGMENTS else [])
        status = response.get("status")
        status = status if type(status) is int and 100 <= status <= 599 else None
        key = (method, origin, tuple(segments), status)
        if key not in shaped:
            if len(shaped) >= MAX_ROUTES:
                left_out["over_limit"] += 1
                continue
            shaped[key] = {
                "method": method,
                "origin": shaper.origin(origin),
                "segments": segments,
                "status": status,
                "count": 0,
                "cookies": [set(), set()],
            }
        observation = shaped[key]
        observation["count"] += 1
        request_headers, request_cookies = shaper.headers(request.get("headers"))
        response_headers, response_cookies = shaper.headers(response.get("headers"))
        observation["cookies"][0] |= request_cookies | shaper.cookies(request.get("cookies"))
        observation["cookies"][1] |= response_cookies | shaper.cookies(response.get("cookies"))
        post = request.get("postData") if isinstance(request.get("postData"), dict) else None
        query = parts.query
        if not query and isinstance(request.get("queryString"), list):
            pairs: list[tuple[str, str]] = []
            for q in request["queryString"]:
                if isinstance(q, dict) and isinstance(q.get("name"), str) and isinstance(q.get("value"), str):
                    pairs.append((q["name"], q["value"]))
                    if len(pairs) >= MAX_NAMES * 4:
                        break
            query = "&".join(f"{quote(n.encode('utf-8', 'surrogatepass'))}={quote(v.encode('utf-8', 'surrogatepass'))}" for n, v in pairs)
        found: dict[str, Any] = {
            "query": shaper.query(query),
            "request_headers": request_headers,
            "request_body": shaper.body(post, request=True, mime=request_headers.get("content-type"), params=post.get("params")) if post else None,
            "response_headers": response_headers,
            "response_body": shaper.body(content, request=False),
        }
        for name, value in found.items():
            if value is not None and value != {}:
                observation[name] = _merge_field(name, observation[name], value) if name in observation else value
    out = _finish(shaped, left_out)
    if other_origins:
        # For the user, to choose the origins to allow: the model is not shown them.
        out["other_origins"] = sorted(other_origins, key=lambda o: -other_origins[o])[:10]
    return out


def _identity(operation: dict[str, Any]) -> tuple[Any, ...]:
    return operation.get("operationName"), operation.get("document"), json.dumps(operation.get("persistedQuery"))


def _merge_field(name: str, a: Any, b: Any) -> Any:
    if name.endswith("_body") and isinstance(a, dict) and isinstance(b, dict) and a.get("type") == b.get("type"):
        if a["type"] == "graphql":
            operations = list(a["operations"])
            for operation in b["operations"]:
                same = next((o for o in operations if _identity(o) == _identity(operation)), None)
                if same is None and len(operations) < MAX_OPERATIONS:
                    operations.append(operation)
                elif same is not None and "variables" in operation:
                    same["variables"] = merge(same["variables"], operation["variables"]) if "variables" in same else operation["variables"]
            return {"type": "graphql", "operations": operations}
        if a["type"] == "html":
            return {"type": "html", "embedded_json": merge_scripts(a["embedded_json"], b["embedded_json"])}
    return merge(a, b)


def _informative(body: Any) -> bool:
    """Whether a response's shape says enough to tell two endpoints apart: an empty object does not."""
    if not isinstance(body, dict):
        return False
    if body.get("type") == "json":
        return bool(body.get("schema")) and body["schema"] not in ("string", "integer", "number", "boolean", "null")
    return body.get("type") == "html" and bool(body.get("embedded_json"))


def _endpoints(shapes: dict[tuple[Any, str], set[str]]) -> set[str] | None:
    """The values that stay when the others are a parameter, or None when there is no parameter."""
    answers = [(shape, values) for (status, shape), values in shapes.items() if (status or 0) < 400]
    if any(len(values) >= 3 for _, values in answers):
        return set()
    given = {(shape, value) for shape, values in answers for value in values}
    endpoints = {value for _, value in given}
    if len(endpoints) < 2 or len({shape for shape, _ in given}) < len(given):  # one alone, or two that answer alike
        endpoints = set()
    failed = [values for (status, _), values in shapes.items() if (status or 0) >= 400]
    return endpoints if any(len(values - endpoints) >= 3 for values in failed) else None


def _collapse_parameters(observations: list[dict[str, Any]]) -> None:
    """A path position that takes three or more values, where the rest of the route and an informative response
    shape are the same, is a parameter: /users/alice, /users/bob and /users/carol are /users/{segment}. Endpoints that
    only share a prefix, such as /api/jobs and /api/teams, answer with different shapes and stay apart, also when
    they share an error, such as a 401 before the login. A parameter found for one status holds for the route's other
    statuses too."""
    by_route: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for observation in observations:
        by_route.setdefault((observation["method"], observation["origin"], len(observation["segments"])), []).append(observation)
    for group in by_route.values():
        if len(group) < 3:
            continue
        for position in range(len(group[0]["segments"])):
            rests: dict[tuple[str, ...], list[dict[str, Any]]] = {}
            for observation in group:
                segments = observation["segments"]
                rests.setdefault(tuple(segments[:position] + segments[position + 1 :]), []).append(observation)
            for members in rests.values():
                literals = {o["segments"][position] for o in members if not o["segments"][position].startswith("{")}
                if len(literals) < 3:
                    continue
                shapes: dict[tuple[Any, str], set[str]] = {}
                for o in members:
                    if _informative(o.get("response_body")) and not o["segments"][position].startswith("{"):
                        body = o["response_body"]
                        shape = json.dumps(page_shape(body["embedded_json"]) if body["type"] == "html" else body, sort_keys=True)
                        shapes.setdefault((o["status"], shape), set()).add(o["segments"][position])
                endpoints = _endpoints(shapes)
                if endpoints is not None:
                    for o in members:
                        if not o["segments"][position].startswith("{") and o["segments"][position] not in endpoints:
                            o["segments"][position] = "{segment}"


def _finish(shaped: dict[tuple[Any, ...], dict[str, Any]], left_out: dict[str, int]) -> dict[str, Any]:
    observations = list(shaped.values())
    _collapse_parameters(observations)
    # Routes that became one parameter merge into one observation.
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for observation in observations:
        observation["url"] = observation.pop("origin") + "/" + "/".join(observation.pop("segments"))
        route = (observation["method"], observation["url"], observation["status"])
        into = merged.get(route)
        if into is None:
            merged[route] = observation
            continue
        into["count"] += observation["count"]
        into["cookies"][0] |= observation["cookies"][0]
        into["cookies"][1] |= observation["cookies"][1]
        for name, value in observation.items():
            if name.endswith(("_headers", "_body")) or name == "query":
                into[name] = _merge_field(name, into[name], value) if name in into else value
    ordered = sorted(merged.values(), key=lambda o: -o["count"])
    if len(ordered) > MAX_OBSERVATIONS:
        left_out["over_limit"] += sum(o["count"] for o in ordered[MAX_OBSERVATIONS:])
        ordered = ordered[:MAX_OBSERVATIONS]
    out = []
    size = 0
    for observation in ordered:
        request_cookies, response_cookies = observation.pop("cookies")
        observation["request_cookies"] = sorted(request_cookies)[:MAX_NAMES]
        observation["response_cookies"] = sorted(response_cookies)[:MAX_NAMES]
        shown = {k: v for k, v in observation.items() if v not in (None, [], {})} | {"count": observation["count"]}
        size += len(json.dumps(shown))
        if size > MAX_OUTPUT_CHARS:
            left_out["over_limit"] += observation["count"]
            continue
        out.append(shown)
    return {"observations": out, "left_out": {k: v for k, v in left_out.items() if v}}
