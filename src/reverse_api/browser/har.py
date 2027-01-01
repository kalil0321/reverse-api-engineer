"""Turns the network events of Chrome's tabs into a HAR file."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from .devtools import DevTools, DevToolsError

_PROTOCOLS = {"h2": "HTTP/2", "h3": "HTTP/3", "http/1.0": "HTTP/1.0", "http/1.1": "HTTP/1.1"}
_BUFFERS = {"maxTotalBufferSize": 200_000_000, "maxResourceBufferSize": 50_000_000, "maxPostDataSize": 10_000_000}


@dataclass
class Exchange:
    """One request and its answer. A redirect is an exchange of its own, under the same id."""

    page: str
    kind: str = "Other"
    request: dict[str, Any] = field(default_factory=dict)
    posted_encoded: bool = False
    """Whether the request's body is in base64, as Chrome gives one that is not text."""
    response: dict[str, Any] | None = None
    sent: list[tuple[str, str]] | None = None
    """The headers really sent and received, cookies included, which Chrome reports apart from the exchange."""
    received: list[tuple[str, str]] | None = None
    wall: float = 0.0
    started: float = 0.0
    ended: float | None = None
    size: int = -1
    body: str | None = None
    encoded: bool = False
    failure: str | None = None
    redirect: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)
    streamed: list[tuple[float, str]] = field(default_factory=list)
    """The server-sent events of an answer and when they came, for one that never ended."""
    reported: bool = True
    """Whether Chrome reports its headers apart."""
    note: str = ""
    unread: bool = False
    session: str = ""
    """The one its answer comes in."""


_UNREAD = "rae could not read what this answer held"
_UNSEEN = "loaded before the recording started: its method and headers are not known"


def _entries_text(request: dict[str, Any]) -> str | None:
    """A request's body from the pieces Chrome gives with it."""
    pieces = [base64.b64decode(piece["bytes"]) for piece in request.get("postDataEntries") or [] if piece.get("bytes")]
    return b"".join(pieces).decode("utf-8", "replace") if pieces else None


def _pairs(headers: dict[str, Any]) -> list[tuple[str, str]]:
    """Chrome joins the values of a repeated header with line breaks."""
    return [(name, line) for name, value in headers.items() for line in str(value).split("\n")]


def _named(pairs: list[tuple[str, str]]) -> list[dict[str, str]]:
    return [{"name": name, "value": value} for name, value in pairs]


def _header(pairs: list[tuple[str, str]], wanted: str) -> str:
    return next((value for name, value in pairs if name.lower() == wanted), "")


def _cookies(pairs: list[tuple[str, str]], header: str) -> list[dict[str, str]]:
    """The cookies of a Cookie or Set-Cookie header, their values as sent. http.cookies would drop them all for one it
    cannot read, such as a JSON value, which browsers send."""
    found = []
    for name, value in pairs:
        if name.lower() != header:
            continue
        parts = value.split(";")
        for part in parts if header == "cookie" else parts[:1]:  # attributes follow the cookie in Set-Cookie
            key, equals, held = part.partition("=")
            if equals:
                found.append({"name": key.strip(), "value": held.strip()})
    return found


class Recorder:
    """Keeps every exchange of the sessions it is told to follow."""

    def __init__(self, chrome: DevTools) -> None:
        self.chrome = chrome
        self.pages: dict[str, dict[str, Any]] = {}
        self.exchanges: list[Exchange] = []
        self._session_pages: dict[str, str] = {}
        self._open: dict[tuple[str, str], list[Exchange]] = {}
        self._sent: dict[tuple[str, str], list[list[tuple[str, str]]]] = {}
        self._received: dict[tuple[str, str], list[tuple[int, list[tuple[str, str]]]]] = {}
        self._bodies: set[asyncio.Task[None]] = set()

    async def follow(self, session: str, page: str, url: str) -> None:
        self._session_pages[session] = page
        self.pages.setdefault(page, {"url": url, "since": datetime.now(UTC)})
        await self.chrome.call("Network.enable", _BUFFERS, session)

    def page_of(self, session: str) -> str | None:
        return self._session_pages.get(session)

    def page_at(self, page: str, url: str) -> None:
        if page in self.pages and url:
            self.pages[page]["url"] = url

    def forget(self, page: str, since: float) -> None:
        """Takes nothing more from a page's sessions, and drops what it did ``since`` that time."""
        self.exchanges = [e for e in self.exchanges if e.page != page or e.wall < since]
        for exchange in self.exchanges:
            if exchange.page == page:
                exchange.messages = [message for message in exchange.messages if message["time"] < since * 1000]
                exchange.streamed = [event for event in exchange.streamed if event[0] < since]
        self.pages[page]["url"] = ""
        self._session_pages = {session: of for session, of in self._session_pages.items() if of != page}

    async def add_loaded_document(self, session: str) -> str | None:
        """Adds the page's own document when it had loaded before the recording could start, and returns its address."""
        page = self._session_pages[session]
        frame = (await self.chrome.call("Page.getFrameTree", {}, session))["frameTree"]["frame"]
        url = str(frame.get("url") or "")
        if not url.startswith("http") or any(e.page == page and e.kind == "Document" and e.request.get("url") == url for e in self.exchanges):
            return None
        try:
            content = await self.chrome.call("Page.getResourceContent", {"frameId": frame["id"], "url": url}, session)
        except DevToolsError:
            return url  # left since, or not a page that can be read
        if session not in self._session_pages:
            return None  # forgotten meanwhile
        exchange = Exchange(page, "Document", {"url": url, "method": "GET", "headers": {}}, wall=datetime.now(UTC).timestamp(), ended=0.0)
        exchange.response = {"url": url, "status": 200, "statusText": "", "headers": {}, "mimeType": frame.get("mimeType", "")}
        exchange.body, exchange.encoded, exchange.note = content.get("content"), bool(content.get("base64Encoded")), _UNSEEN
        self.exchanges.append(exchange)
        return url

    def event(self, method: str, given: dict[str, Any], session: str) -> None:
        handler = getattr(self, "on_" + method.removeprefix("Network."), None)
        if handler is not None and session in self._session_pages and "requestId" in given:
            handler((session, given["requestId"]), given)

    def _start(self, key: tuple[str, str], exchange: Exchange) -> Exchange:
        self.exchanges.append(exchange)
        self._open.setdefault(key, []).append(exchange)
        return exchange

    def _home(self, key: tuple[str, str]) -> tuple[str, str]:
        """Where the exchange of an event is kept. A frame's document starts in its page's session and can end in its own."""
        if key in self._open:
            return key
        page = self._session_pages[key[0]]
        return next((known for known, exchanges in self._open.items() if known[1] == key[1] and exchanges[-1].page == page), key)

    def _last(self, key: tuple[str, str]) -> Exchange | None:
        return self._open.get(self._home(key), [None])[-1]

    def on_requestWillBeSent(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        before = self._last(key)
        if before is not None and (redirect := given.get("redirectResponse")):
            before.response, before.ended = redirect, given.get("timestamp")
            before.redirect = given["request"]["url"]
            before.size = int(redirect.get("encodedDataLength") or 0)
            before.reported = given.get("redirectHasExtraInfo") is not False
        exchange = Exchange(self._session_pages[key[0]], given.get("type") or "Other", given["request"])
        exchange.wall, exchange.started = given.get("wallTime") or 0.0, given.get("timestamp") or 0.0
        self._start(key, exchange)
        if exchange.request.get("hasPostData") and exchange.request.get("postData") is None:
            exchange.request["postData"] = _entries_text(exchange.request)
            self._later(self._post_data(key, exchange))

    def on_requestWillBeSentExtraInfo(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        self._sent.setdefault(self._home(key), []).append(_pairs(given.get("headers") or {}))

    def on_responseReceivedExtraInfo(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        self._received.setdefault(self._home(key), []).append((int(given.get("statusCode") or 0), _pairs(given.get("headers") or {})))

    def _join_headers(self) -> None:
        """Gives each exchange the headers Chrome reported apart: in the order of the redirects, but at any time, even
        before the request or after its answer."""
        for key, exchanges in self._open.items():
            sent, received = iter(self._sent.get(key, [])), iter(self._received.get(key, []))
            for exchange in (e for e in exchanges if e.reported):
                exchange.sent = next(sent, None)
                status, headers = next(received, (0, None))
                if status == 304 and exchange.response:
                    continue  # the page got the copy it had, which is what the response describes
                exchange.received = headers
                if status and not exchange.response:  # an answer Chrome kept from the page
                    exchange.response = {"status": status}

    def on_responseReceived(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        response = given["response"]
        exchange = self._last(key)
        if exchange is None:  # sent before the recording could start
            request = {"url": response.get("url", ""), "method": "GET", "headers": response.get("requestHeaders") or {}}
            exchange = self._start(key, Exchange(self._session_pages[key[0]], request=request, note=_UNSEEN))
            exchange.started = given.get("timestamp") or 0.0
            exchange.wall = datetime.now(UTC).timestamp()
        exchange.response, exchange.kind = response, given.get("type") or exchange.kind
        exchange.reported, exchange.session = given.get("hasExtraInfo") is not False, key[0]

    def on_eventSourceMessageReceived(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        if exchange := self._last(key):
            name = f"event: {given['eventName']}\n" if given.get("eventName") not in (None, "", "message") else ""
            lines = "".join(f"data: {line}\n" for line in str(given.get("data") or "").split("\n"))
            exchange.streamed.append((time.time(), f"{name}{lines}\n"))

    def on_loadingFinished(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        if exchange := self._last(key):
            exchange.ended, exchange.size = given.get("timestamp"), int(given.get("encodedDataLength") or 0)
            self._later(self._body(key, exchange))

    def on_loadingFailed(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        if exchange := self._last(key):
            exchange.ended, exchange.failure = given.get("timestamp"), given.get("errorText") or "failed"

    def on_webSocketCreated(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        request = {"url": given["url"], "method": "GET", "headers": {}}
        self._start(key, Exchange(self._session_pages[key[0]], "WebSocket", request))

    def on_webSocketWillSendHandshakeRequest(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        if exchange := self._last(key):
            exchange.request["headers"] = given["request"].get("headers") or {}
            exchange.wall, exchange.started = given.get("wallTime") or 0.0, given.get("timestamp") or 0.0

    def on_webSocketHandshakeResponseReceived(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        if exchange := self._last(key):
            exchange.response = given["response"]

    def on_webSocketFrameSent(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        self._message(key, given, "send")

    def on_webSocketFrameReceived(self, key: tuple[str, str], given: dict[str, Any]) -> None:
        self._message(key, given, "receive")

    def _message(self, key: tuple[str, str], given: dict[str, Any], way: str) -> None:
        if exchange := self._last(key):
            frame = given["response"]
            at = (exchange.wall + float(given.get("timestamp") or exchange.started) - exchange.started) * 1000
            exchange.messages.append({"type": way, "time": at, "opcode": frame.get("opcode"), "data": frame.get("payloadData")})

    def _later(self, work: Any) -> None:
        task = asyncio.create_task(work)
        self._bodies.add(task)
        task.add_done_callback(self._bodies.discard)

    async def _body(self, key: tuple[str, str], exchange: Exchange) -> None:
        status = int((exchange.response or {}).get("status") or 0)
        exchange.unread = exchange.size > 0 and status not in (204, 304) and exchange.request.get("method") != "HEAD"
        try:
            answer = await self.chrome.call("Network.getResponseBody", {"requestId": key[1]}, key[0])
        except DevToolsError:
            return  # no body, or its page is gone
        exchange.body, exchange.encoded, exchange.unread = answer.get("body"), bool(answer.get("base64Encoded")), False

    async def _body_so_far(self, key: tuple[str, str], exchange: Exchange) -> None:
        """What has come of an answer that is still coming, such as a stream."""
        try:
            answer = await self.chrome.call("Network.streamResourceContent", {"requestId": key[1]}, key[0], timeout=2.0)
        except DevToolsError:
            return
        if exchange.ended is None and (so_far := answer.get("bufferedData")):
            exchange.body, exchange.encoded = so_far, True

    async def _post_data(self, key: tuple[str, str], exchange: Exchange) -> None:
        try:
            answer = await self.chrome.call("Network.getRequestPostData", {"requestId": key[1]}, key[0])
        except DevToolsError:
            return
        if whole := answer.get("postData"):
            exchange.request["postData"], exchange.posted_encoded = whole, bool(answer.get("base64Encoded"))

    def unread(self) -> int:
        """How many answers a client could need came without what they held."""
        return sum(exchange.unread and exchange.kind in ("Document", "Fetch", "XHR") for exchange in self.exchanges)

    async def settle(self, timeout: float = 5.0) -> None:
        """Reads what the answers still coming have so far, and waits for the bodies being read."""
        for key, exchanges in self._open.items():
            last = exchanges[-1]
            if last.response and last.ended is None and last.kind != "WebSocket":
                self._later(self._body_so_far((last.session, key[1]), last))
        until = time.monotonic() + timeout
        while self._bodies and (left := until - time.monotonic()) > 0:  # one can end meanwhile, and its body be read
            await asyncio.wait(set(self._bodies), timeout=left)

    def save(self, path: Path) -> None:
        pages = [
            {"id": page, "startedDateTime": known["since"].isoformat(), "title": known["url"], "pageTimings": {}}
            for page, known in self.pages.items()
        ]
        self._join_headers()
        entries = [_entry(exchange) for exchange in sorted(self.exchanges, key=lambda e: e.wall)]
        log = {"version": "1.2", "creator": {"name": "reverse-api-engineer", "version": "1"}, "pages": pages, "entries": entries}
        payload = json.dumps({"log": log}, ensure_ascii=False, indent=2)
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        # UTF-8 has no lone surrogate, which a page can send: this writes it as \udXXX, its JSON escape
        with os.fdopen(fd, "w", encoding="utf-8", errors="backslashreplace") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(payload)


def _size_and_encoding(body: str, encoded: bool) -> tuple[int, str | None]:
    if encoded:
        try:
            return len(base64.b64decode(body, validate=True)), "base64"
        except ValueError:
            pass
    return len(body.encode("utf-8", "surrogatepass")), None


def _entry(exchange: Exchange) -> dict[str, Any]:
    request, response = exchange.request, exchange.response or {}
    url = str(request.get("url") or "") + str(request.get("urlFragment") or "")
    protocol = str(response.get("protocol") or "")
    version = _PROTOCOLS.get(protocol.lower(), protocol or "HTTP/1.1")
    sent = exchange.sent or _pairs(request.get("headers") or {})
    received = exchange.received or _pairs(response.get("headers") or {})
    body = exchange.body if exchange.body is not None else "".join(text for _, text in exchange.streamed) or None
    post_size, post_encoding = _size_and_encoding(str(request.get("postData") or ""), exchange.posted_encoded)
    size, encoding = _size_and_encoding(body or "", exchange.encoded)
    total = max(0.0, ((exchange.ended or exchange.started) - exchange.started) * 1000) if exchange.started else 0.0
    waited = max(0.0, float((response.get("timing") or {}).get("receiveHeadersEnd") or 0.0))
    entry: dict[str, Any] = {
        "pageref": exchange.page,
        "startedDateTime": datetime.fromtimestamp(exchange.wall, UTC).isoformat(),
        "time": total,
        "_resourceType": exchange.kind.lower(),
        "request": {
            "method": request.get("method", "GET"),
            "url": url,
            "httpVersion": version,
            "headers": _named(sent),
            "cookies": _cookies(sent, "cookie"),
            "queryString": _named(parse_qsl(urlsplit(url).query, keep_blank_values=True)),
            "headersSize": -1,
            "bodySize": post_size,
        },
        "response": {
            "status": response.get("status", -1),
            "statusText": response.get("statusText", ""),
            "httpVersion": version,
            "headers": _named(received),
            "cookies": _cookies(received, "set-cookie"),
            "content": {"size": size, "mimeType": response.get("mimeType") or "x-unknown"},
            "redirectURL": exchange.redirect,
            "headersSize": -1,
            "bodySize": -1,
            "_transferSize": exchange.size,
        },
        "cache": {},
        "timings": {"send": 0, "wait": min(waited, total), "receive": max(0.0, total - waited)},
    }
    if request.get("postData") is not None:
        entry["request"]["postData"] = {"mimeType": _header(sent, "content-type"), "text": request["postData"], "params": []}
        if post_encoding:
            entry["request"]["postData"]["encoding"] = post_encoding
    if body is not None:
        entry["response"]["content"]["text"] = body
        if encoding:
            entry["response"]["content"]["encoding"] = encoding
    if address := response.get("remoteIPAddress"):
        entry["serverIPAddress"] = address
    if notes := [note for note in (exchange.note, _UNREAD if exchange.unread else "") if note]:
        entry["comment"] = "; ".join(notes)
    if exchange.failure:
        entry["response"]["_failureText"] = exchange.failure
    if exchange.messages:
        entry["_webSocketMessages"] = exchange.messages
    return entry
