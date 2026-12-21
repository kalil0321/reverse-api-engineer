"""What an isolated run's model sees of captured traffic: its structure, never its values.

Methods, routes, header, cookie and field names and the types of values are kept. Every value is replaced: header
values by a placeholder, query and body values by their type, and path segments that look like data by a typed
parameter. What cannot be parsed is left out, never passed through. The few literals kept are structural: media
types, GraphQL documents with their literals removed, and persisted-query hashes.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from collections.abc import Collection, Iterable
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from .isolation import IsolationError, origin_of

MAX_OBSERVATIONS = 200
MAX_DEPTH = 8
MAX_KEYS = 64
MAX_ITEMS = 20
MAX_BODY_CHARS = 2_000_000
MAX_DOCUMENT_CHARS = 20_000

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_HEX_RUN = re.compile(r"[0-9a-fA-F]{12,}")
_DIGIT_RUN = re.compile(r"\d{4,}")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$")
_INTEGER = re.compile(r"^-?\d+$")
_NUMBER = re.compile(r"^-?\d+\.\d+$")
_NAME = re.compile(r"^[A-Za-z_$][A-Za-z0-9_.$:-]{0,63}$")
_SEGMENT = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,39}$")
_MEDIA = re.compile(r"^[a-z0-9.+-]+/[a-z0-9.+*-]+$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_GRAPHQL = re.compile(r"^\s*(query|mutation|subscription|fragment)\b|^\s*\{")

# Headers a browser adds on its own: they tell a client nothing it needs, and some carry where the user came from.
_NOISE = {
    "accept-encoding",
    "accept-language",
    "cache-control",
    "connection",
    "content-length",
    "dnt",
    "host",
    "origin",
    "pragma",
    "priority",
    "referer",
    "te",
    "upgrade-insecure-requests",
    "user-agent",
    "date",
    "etag",
    "expires",
    "last-modified",
    "age",
    "vary",
    "server",
    "via",
    "alt-svc",
    "nel",
    "report-to",
    "content-security-policy",
    "strict-transport-security",
    "x-content-type-options",
    "x-frame-options",
    "x-xss-protection",
    "accept-ranges",
    "transfer-encoding",
    "keep-alive",
    "if-none-match",
    "if-modified-since",
    "content-encoding",
    "permissions-policy",
}
_NOISE_PREFIXES = ("sec-", "access-control-", "cf-", "x-amz-cf-", "cross-origin-", "x-cache")
_SECRET_NAME = re.compile(r"token|key|secret|auth|session|csrf|xsrf|sig|pass|jwt|bearer|credential|nonce", re.I)
_AUTH_SCHEMES = {"basic", "bearer", "token", "digest", "bot", "dpop", "negotiate"}
_STATIC_MEDIA = ("image/", "font/", "video/", "audio/", "text/css", "application/wasm", "application/font")
_STATIC_SCRIPT = ("javascript", "ecmascript")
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


def _safe_name(name: object) -> bool:
    """Whether a key, header or cookie name reads as structure: data such as an email or an id used as a key does not."""
    if not isinstance(name, str) or not _NAME.match(name):
        return False
    return not (_DIGIT_RUN.search(name) or _HEX_RUN.search(name) or sum(c.isdigit() for c in name) > 3)


def _name(name: object, stand_in: str) -> str:
    return str(name) if _safe_name(name) else stand_in


def kind(text: str, depth: int = 0) -> Any:
    """The type of a value given as text, or the shape of JSON given as text."""
    value = text.strip()
    if not value:
        return "empty"
    low = value.lower()
    if low in ("true", "false"):
        return "boolean"
    if low == "null":
        return "null"
    if _INTEGER.match(value):
        return "integer"
    if _NUMBER.match(value):
        return "number"
    if _UUID.match(value):
        return "uuid"
    if _EMAIL.match(value):
        return "email"
    if _DATETIME.match(value):
        return "date-time"
    if _DATE.match(value):
        return "date"
    if low.startswith(("http://", "https://")):
        return "url"
    if value[0] in "{[" and depth < MAX_DEPTH:
        try:
            return schema(json.loads(value), depth + 1)
        except (ValueError, RecursionError):
            return "string"
    return "string"


def schema(value: Any, depth: int = 0) -> Any:
    """The shape of a JSON value, with every value replaced by its type."""
    if depth >= MAX_DEPTH:
        return "..."
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if value is None:
        return "null"
    if isinstance(value, str):
        found = kind(value, depth)
        if not isinstance(found, str):
            return {"json": found}
        # A JSON string of digits is still a string to a client; only its formats are worth naming.
        return "string" if found in ("integer", "number", "boolean", "null", "empty") else found
    if isinstance(value, list):
        if not value:
            return []
        merged: Any = None
        for item in value[:MAX_ITEMS]:
            merged = merge(merged, schema(item, depth + 1)) if merged is not None else schema(item, depth + 1)
        return [merged]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if len(out) >= MAX_KEYS:
                out["..."] = f"{len(value) - MAX_KEYS} more keys"
                break
            name = _name(key, "<key>")
            out[name] = merge(out[name], schema(item, depth + 1)) if name in out else schema(item, depth + 1)
        return out
    return "unknown"


def merge(a: Any, b: Any) -> Any:
    """One shape for two: objects keep the keys of both, other differences become a union of types."""
    if a == b:
        return a
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for key, value in b.items():
            out[key] = merge(out[key], value) if key in out else value
        return out
    if isinstance(a, list) and isinstance(b, list):
        if not a or not b:
            return a or b
        return [merge(a[0], b[0])]
    if isinstance(a, str) and isinstance(b, str):
        return "|".join(sorted(set(a.split("|")) | set(b.split("|"))))
    return "mixed"


def graphql_document(document: str) -> str:
    """A GraphQL document with its string and number literals and comments removed; names and structure stay."""
    text = re.sub(r'"""[\s\S]*?"""', '"<string>"', document)
    text = re.sub(r'"(?:[^"\\\n]|\\.)*"', '"<string>"', text)
    text = re.sub(r"#[^\n]*", "", text)
    text = re.sub(r"(?<![\w$])-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\w$])", "0", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:MAX_DOCUMENT_CHARS]


def _graphql_request(value: dict[str, Any]) -> dict[str, Any] | None:
    query = value.get("query")
    if not (isinstance(query, str) and _GRAPHQL.match(query)) and not _persisted(value):
        return None
    out: dict[str, Any] = {"type": "graphql"}
    if isinstance(query, str):
        out["document"] = graphql_document(query)
    name = value.get("operationName")
    if isinstance(name, str) and re.match(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$", name):
        out["operationName"] = name
    if "variables" in value:
        out["variables"] = schema(value["variables"])
    hashed = _persisted(value)
    if hashed:
        out["persistedQuery"] = {"sha256Hash": hashed}
    return out


def _persisted(value: dict[str, Any]) -> str | None:
    """The hash of a persisted query: it names the query, the same for every user of the site."""
    extensions = value.get("extensions")
    persisted = extensions.get("persistedQuery") if isinstance(extensions, dict) else None
    hashed = persisted.get("sha256Hash") if isinstance(persisted, dict) else None
    return hashed if isinstance(hashed, str) and _SHA256.match(hashed) else None


def _media(value: str) -> str | None:
    media = value.split(";", 1)[0].strip().lower()
    return media if _MEDIA.match(media) else None


def _header_value(name: str, value: str) -> str:
    low = name.lower()
    if low == "content-type":
        return _media(value) or "<VALUE>"
    if low == "accept":
        kinds = [m for m in (_media(part) for part in value.split(",")) if m]
        return ", ".join(kinds[:8]) or "<VALUE>"
    if low == "x-requested-with" and value == "XMLHttpRequest":
        return value
    if low in ("authorization", "proxy-authorization"):
        scheme = value.strip().split(" ", 1)[0]
        return f"{scheme} <CREDENTIAL>" if scheme.lower() in _AUTH_SCHEMES and " " in value.strip() else "<CREDENTIAL>"
    if _SECRET_NAME.search(low):
        return "<SECRET>"
    return "<VALUE>"


def _headers(headers: object) -> tuple[dict[str, str], list[str]]:
    """Header names with placeholder values, and the cookie names they carry."""
    out: dict[str, str] = {}
    cookies: list[str] = []
    for header in headers if isinstance(headers, list) else []:
        if not isinstance(header, dict):
            continue
        name, value = header.get("name"), header.get("value")
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        low = name.lower()
        if low.startswith(":") or low in _NOISE or low.startswith(_NOISE_PREFIXES):
            continue
        if low == "cookie":
            cookies.extend(_cookie_name(part.split("=", 1)[0]) for part in value.split(";") if "=" in part)
            out["cookie"] = "<COOKIE>"
        elif low == "set-cookie":
            cookies.extend(_cookie_name(line.split("=", 1)[0]) for line in value.split("\n") if "=" in line)
            out["set-cookie"] = "<COOKIE>"
        else:
            out[_name(low, "<header>")] = _header_value(low, value)
    return out, cookies


def _cookie_name(name: str) -> str:
    return _name(name.strip(), "<cookie>")


def _cookie_names(cookies: object) -> list[str]:
    return [_cookie_name(c["name"]) for c in cookies if isinstance(c, dict) and isinstance(c.get("name"), str)] if isinstance(cookies, list) else []


def _segment(raw: str) -> str:
    segment = unquote(raw)
    if not segment:
        return ""
    if _INTEGER.match(segment):
        return "{int}"
    if _UUID.match(segment):
        return "{uuid}"
    if _EMAIL.match(segment):
        return "{email}"
    if _HEX_RUN.search(segment):
        return "{hex}"
    if _SEGMENT.match(segment) and not _DIGIT_RUN.search(segment) and sum(c.isdigit() for c in segment) <= 3:
        return segment
    return "{segment}"


def _text(content: object) -> tuple[str, str | None, str | None]:
    """A body's media type and text, or why it has no text worth reading."""
    if not isinstance(content, dict):
        return "", None, None
    mime = _media(str(content.get("mimeType") or "")) or ""
    text = content.get("text")
    if not isinstance(text, str) or not text:
        return mime, None, None
    if content.get("encoding") == "base64":
        try:
            text = base64.b64decode(text, validate=True).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return mime, None, "binary"
    if len(text) > MAX_BODY_CHARS:
        return mime, None, "too large"
    return mime, text, None


def _json_body(value: Any) -> dict[str, Any]:
    if isinstance(value, dict) and (found := _graphql_request(value)):
        return found
    if isinstance(value, list) and value and all(isinstance(v, dict) and _graphql_request(v) for v in value[:MAX_ITEMS]):
        return {"type": "graphql-batch", "operations": [_graphql_request(v) for v in value[:MAX_ITEMS]]}
    return {"type": "json", "schema": schema(value)}


def _embedded_json(html: str) -> list[dict[str, Any]]:
    """The JSON a page carries in script tags, such as Next.js's __NEXT_DATA__: often where its data is."""
    found: list[dict[str, Any]] = []
    for match in re.finditer(r"<script\b([^>]*)>([\s\S]*?)</script>", html, re.I):
        attributes, body = match.group(1), match.group(2)
        if not re.search(r"type\s*=\s*[\"']?application/(ld\+)?json", attributes, re.I):
            continue
        try:
            value = json.loads(body)
        except (ValueError, RecursionError):
            continue
        name = re.search(r"\bid\s*=\s*[\"']([^\"']+)[\"']", attributes)
        found.append({"id": _name(name.group(1), "<id>") if name else None, "schema": schema(value)})
        if len(found) >= 5:
            break
    return found


def _body(content: object, *, params: object = None) -> dict[str, Any] | None:
    mime, text, omitted = _text(content)
    if omitted:
        return {"type": "omitted", "reason": omitted}
    if isinstance(params, list) and params:
        fields: dict[str, Any] = {}
        for param in params:
            if isinstance(param, dict):
                name = _name(param.get("name"), "<field>")
                fields[name] = "file" if param.get("fileName") is not None else kind(str(param.get("value") or ""))
        return {"type": "form", "fields": fields}
    if text is None:
        return None
    if mime == "application/x-www-form-urlencoded":
        return {"type": "form", "fields": {_name(k, "<field>"): kind(v) for k, v in parse_qsl(text, keep_blank_values=True)}}
    if mime.endswith(("/json", "+json")) or (not mime or mime == "text/plain") and text.lstrip()[:1] in ("{", "["):
        try:
            return _json_body(json.loads(text))
        except (ValueError, RecursionError):
            return {"type": "omitted", "reason": "unparseable JSON"}
    if mime == "text/html":
        return {"type": "html", "embedded_json": _embedded_json(text)}
    if mime.startswith("text/"):
        return {"type": "text", "media": mime}
    return {"type": "omitted", "reason": mime or "unknown type"}


def _query(query: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in parse_qsl(query, keep_blank_values=True):
        name = _name(key, "<param>")
        if key == "query" and _GRAPHQL.match(value):
            found: Any = {"graphql": graphql_document(value)}
        elif key in ("variables", "extensions"):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                found = kind(value)
            else:
                found = {"persistedQuery": {"sha256Hash": h}} if key == "extensions" and (h := _persisted({"extensions": parsed})) else schema(parsed)
        else:
            found = kind(value)
        out[name] = merge(out[name], found) if name in out else found
    return out


def _static(url_path: str, mime: str | None) -> bool:
    if mime and (mime.startswith(_STATIC_MEDIA) or any(s in mime for s in _STATIC_SCRIPT)):
        return True
    return url_path.lower().endswith(_STATIC_SUFFIXES)


def observe(entries: Iterable[Any], *, origins: Collection[str] | None = None) -> dict[str, Any]:
    """The structure of HAR entries, for an isolated run's model. ``origins`` keeps only requests to those origins.

    Requests with the same method, route and status are one observation, their shapes merged.
    """
    left_out = {"other_origin": 0, "static": 0, "unparseable": 0, "websocket": 0, "over_limit": 0}
    shaped: dict[tuple[Any, ...], dict[str, Any]] = {}
    for entry in entries:
        request = entry.get("request") if isinstance(entry, dict) else None
        response = entry.get("response") if isinstance(entry, dict) else None
        if not isinstance(request, dict) or not isinstance(request.get("url"), str):
            left_out["unparseable"] += 1
            continue
        try:
            origin = origin_of(request["url"])
            parts = urlsplit(request["url"])
        except (IsolationError, ValueError):
            left_out["unparseable"] += 1
            continue
        if origins is not None and origin not in origins:
            left_out["other_origin"] += 1
            continue
        if entry.get("_webSocketMessages"):
            left_out["websocket"] += 1
            continue
        response = response if isinstance(response, dict) else {}
        response_mime = _media(str((response.get("content") or {}).get("mimeType") or "")) if isinstance(response.get("content"), dict) else None
        if _static(parts.path, response_mime):
            left_out["static"] += 1
            continue
        method = str(request.get("method") or "GET").upper()
        if not re.match(r"^[A-Z]{1,16}$", method):
            left_out["unparseable"] += 1
            continue
        segments = tuple(_segment(s) for s in parts.path.split("/")[1:])
        status = response.get("status") if isinstance(response.get("status"), int) else None
        key = (method, origin, segments, status)
        if key not in shaped:
            if len(shaped) >= MAX_OBSERVATIONS:
                left_out["over_limit"] += 1
                continue
            shaped[key] = {"method": method, "origin": origin, "segments": list(segments), "status": status, "count": 0}
        observation = shaped[key]
        observation["count"] += 1
        request_headers, request_cookies = _headers(request.get("headers"))
        response_headers, response_cookies = _headers(response.get("headers"))
        post = request.get("postData") if isinstance(request.get("postData"), dict) else None
        found: dict[str, Any] = {
            "query": _query(parts.query),
            "request_headers": request_headers,
            "request_cookies": sorted(set(request_cookies + _cookie_names(request.get("cookies")))),
            "request_body": _body(post, params=post.get("params")) if post else None,
            "response_headers": response_headers,
            "response_cookies": sorted(set(response_cookies + _cookie_names(response.get("cookies")))),
            "response_body": _body(response.get("content")),
        }
        for name, value in found.items():
            if name.endswith("_cookies"):
                observation[name] = sorted(set(observation.get(name, [])) | set(value))
            elif value is not None and value != {}:
                observation[name] = merge(observation[name], value) if name in observation else value
    _collapse_parameters(shaped)
    # Routes that became one parameter merge into one observation.
    merged: dict[tuple[Any, ...], dict[str, Any]] = {}
    for observation in shaped.values():
        segments = observation.pop("segments")
        observation["url"] = observation.pop("origin") + "/" + "/".join(segments)
        route = (observation["method"], observation["url"], observation["status"])
        if route not in merged:
            merged[route] = observation
            continue
        into = merged[route]
        for name, value in observation.items():
            if name == "count":
                into["count"] += value
            elif name.endswith("_cookies"):
                into[name] = sorted(set(into.get(name, [])) | set(value))
            elif name not in ("method", "url", "status"):
                into[name] = merge(into[name], value) if name in into else value
    observations = [{k: v for k, v in o.items() if v not in (None, [], {})} | {"count": o["count"]} for o in merged.values()]
    return {"observations": observations, "left_out": {k: v for k, v in left_out.items() if v}}


def _collapse_parameters(shaped: dict[tuple[Any, ...], dict[str, Any]]) -> None:
    """A path position that takes three or more values, where the rest of the route and the response's shape are the
    same, is a parameter: /users/alice, /users/bob and /users/carol are /users/{segment}. Endpoints that only share a
    prefix, such as /api/jobs and /api/teams, answer with different shapes and stay apart."""
    by_route: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for (method, origin, segments, _status), observation in shaped.items():
        by_route.setdefault((method, origin, len(segments)), []).append(observation)
    for observations in by_route.values():
        for position in range(len(observations[0]["segments"])):
            groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
            for observation in observations:
                rest = tuple(s for i, s in enumerate(observation["segments"]) if i != position)
                groups.setdefault(rest, []).append(observation)
            for group in groups.values():
                literals = {o["segments"][position] for o in group if not o["segments"][position].startswith("{")}
                answers = {json.dumps(o.get("response_body"), sort_keys=True) for o in group}
                if len(literals) >= 3 and len(answers) == 1 and group[0].get("response_body") is not None:
                    for observation in group:
                        observation["segments"][position] = "{segment}"
