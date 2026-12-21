"""An OpenCode 2 server in memory, for the tests.

It answers the routes rae calls the way OpenCode 2.6.6 does, records every request, and plays the events of one turn
once the prompt arrives. The event payloads follow what a real 2.6.6 server sent.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2 as httpx
import pytest

SESSION = "ses_test1"

MODELS = [
    {
        "id": "big-pickle",
        "providerID": "opencode",
        "name": "Big Pickle",
        "capabilities": {"tools": True},
        "cost": [{"input": 0, "output": 0}],
        "status": "active",
    },
    {
        "id": "claude-opus-4-6",
        "providerID": "anthropic",
        "name": "Claude Opus 4.6",
        "capabilities": {"tools": True},
        "cost": [{"input": 5, "output": 25}],
        "status": "active",
    },
    {"id": "no-tools", "providerID": "opencode", "capabilities": {"tools": False}, "cost": [{"input": 0, "output": 0}], "status": "active"},
]
PROVIDERS = [{"id": "opencode", "name": "OpenCode"}, {"id": "anthropic", "name": "Anthropic"}]


def event(kind: str, **data: Any) -> dict[str, Any]:
    return {"type": kind, "data": data}


def said(text: str, *, message: str = "msg_a1", sid: str = SESSION) -> list[dict[str, Any]]:
    """The agent's text, streamed in two pieces, then ended."""
    half = len(text) // 2
    return [
        event("session.text.started", sessionID=sid, assistantMessageID=message, ordinal=0),
        event("session.text.delta", sessionID=sid, assistantMessageID=message, ordinal=0, delta=text[:half]),
        event("session.text.delta", sessionID=sid, assistantMessageID=message, ordinal=0, delta=text[half:]),
        event("session.text.ended", sessionID=sid, assistantMessageID=message, ordinal=0, text=text),
    ]


def tool(
    call: str, name: str, tool_input: dict[str, Any], output: str = "ok", *, error: str | None = None, sid: str = SESSION
) -> list[dict[str, Any]]:
    """A tool call: named first, then called with its input, then its result."""
    common = {"sessionID": sid, "assistantMessageID": "msg_a1", "id": call}
    result = (
        event("session.tool.failed", **common, error={"type": "tool", "message": error}, executed=True)
        if error
        else event("session.tool.success", **common, content=[{"type": "text", "text": output}], executed=True)
    )
    return [
        event("session.tool.input.started", **common, name=name),
        event("session.tool.called", **common, input=tool_input, executed=False),
        result,
    ]


def usage(*, input: int = 0, output: int = 0, cost: float = 0.0, cache_read: int = 0, sid: str = SESSION) -> dict[str, Any]:
    tokens = {"input": input, "output": output, "reasoning": 0, "cache": {"read": cache_read, "write": 0}}
    return event("session.usage.updated", sessionID=sid, cost=cost, tokens=tokens)


def succeeded(sid: str = SESSION) -> dict[str, Any]:
    return event("session.execution.succeeded", sessionID=sid)


def failed(message: str, kind: str = "provider.error", status: int | None = None, sid: str = SESSION) -> dict[str, Any]:
    error: dict[str, Any] = {"type": kind, "message": message}
    if status is not None:
        error["status"] = status
    return event("session.execution.failed", sessionID=sid, error=error)


def started(sid: str = SESSION) -> dict[str, Any]:
    return event("session.execution.started", sessionID=sid)


def pause(seconds: float) -> dict[str, Any]:
    """Not an event: the fake waits this long before the next one."""
    return {"pause": seconds}


def jobs(*running_jobs: dict[str, Any]) -> dict[str, Any]:
    """Not an event: from here on ``/api/experimental/job`` lists these running jobs."""
    return {"jobs": list(running_jobs)}


def waiting(*messages: dict[str, Any]) -> dict[str, Any]:
    """Not an event: from here on the agent's inbox holds these messages."""
    return {"inbox": list(messages)}


def running(*sids: str) -> dict[str, Any]:
    """Not an event: from here on ``/api/session/active`` lists these sessions."""
    return {"active": list(sids)}


def gate(opened: asyncio.Event) -> dict[str, Any]:
    """Not an event: the fake plays the rest of the turn once ``opened`` is set."""
    return {"gate": opened}


def broken(error: Exception) -> dict[str, Any]:
    """Not an event: the stream fails here with ``error``."""
    return {"fail": error}


class FakeOpenCode:
    """Install with ``fake.install(monkeypatch)``; read ``requests`` or ``sent(method, path)`` afterwards.

    Like a real server it sends ``: heartbeat`` comments, keeps each session's usage totals from the usage events
    it plays, lists the sessions still running in ``/api/session/active``, and knows the sessions in ``sessions``
    (id -> info with ``parentID``) besides the run's own.
    """

    def __init__(
        self,
        *,
        turn: list[dict[str, Any]] | None = None,
        version: str = "2.6.6",
        models: list[dict[str, Any]] | None = None,
        mcp_status: dict[str, Any] | list[dict[str, Any]] | None = None,
        session_info: dict[str, Any] | None = None,
        sessions: dict[str, dict[str, Any]] | None = None,
        active: set[str] | None = None,
        hold: bool = True,
        heartbeat: float | None = None,
        connect_after: float = 0.0,
        active_delay: float = 0.0,
        jobs: list[dict[str, Any]] | None = None,
        deliver: bool = True,
        page_size: int = 50,
        prompt_delay: float = 0.0,
        messages: list[dict[str, Any]] | Callable[[], list[dict[str, Any]]] | None = None,
        routes: dict[tuple[str, str], httpx.Response | Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]]] | None = None,
    ) -> None:
        self.turn = turn if turn is not None else [started(), succeeded()]
        self.version = version
        self.models = models if models is not None else MODELS
        # One status, or the statuses /api/mcp reports in turn (the last one stays).
        self.mcp_statuses = mcp_status if isinstance(mcp_status, list) else [mcp_status or {"status": "connected"}]
        self.sessions: dict[str, dict[str, Any]] = {
            SESSION: session_info
            or {"id": SESSION, "model": {"providerID": "opencode", "id": "big-pickle"}, "location": {"directory": "/work"}, **zero()},
            **(sessions or {}),
        }
        self.active = active if active is not None else set()
        self.hold = hold  # keep the stream open after the turn's events, as a server does
        self.heartbeat = heartbeat
        self.connect_after = connect_after
        self.active_delay = active_delay
        self.jobs = jobs if jobs is not None else []  # the running jobs /api/experimental/job lists
        self.inbox: list[dict[str, Any]] = []  # messages waiting for the agent
        self.deliver = deliver  # hand the prompt to the agent, as OpenCode does when the session is free
        self.page_size = page_size
        self.prompt_delay = prompt_delay
        self.messages = messages if messages is not None else []  # newest first, as OpenCode lists them
        self.routes = routes or {}
        self.requests: list[tuple[str, str, Any, dict[str, str]]] = []
        self.authorizations: set[str] = set()
        self.mcp: dict[str, dict[str, Any]] = {}
        self.prompted = asyncio.Event()
        self.transport = httpx.MockTransport(self.handle)

    @property
    def session_info(self) -> dict[str, Any]:
        return self.sessions[SESSION]

    def install(self, monkeypatch: pytest.MonkeyPatch) -> FakeOpenCode:
        real = httpx.AsyncClient
        transport = self.transport

        class Client(real):  # type: ignore[misc,valid-type]
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                kwargs["transport"] = transport
                super().__init__(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", Client)
        return self

    def sent(self, method: str, path: str) -> list[Any]:
        return [body for m, p, body, _ in self.requests if m == method and p == path]

    def params(self, method: str, path: str) -> list[dict[str, str]]:
        return [params for m, p, _, params in self.requests if m == method and p == path]

    def paths(self) -> list[str]:
        return [f"{m} {p}" for m, p, _, _ in self.requests]

    async def handle(self, request: httpx.Request) -> httpx.Response:  # noqa: C901 — one branch per route
        method, path = request.method, request.url.path
        body = json.loads(request.content) if request.content else None
        self.requests.append((method, path, body, dict(request.url.params)))
        self.authorizations.add(request.headers.get("authorization", ""))
        route = self.routes.get((method, path))
        if route is not None:
            answer = route(request) if callable(route) else route
            return await answer if inspect.isawaitable(answer) else answer
        if request.headers.get("authorization", "")[:6] != "Basic ":
            return httpx.Response(401, json={"_tag": "UnauthorizedError", "message": "Authentication required"})

        sid = SESSION
        if path == "/api/info":
            return httpx.Response(200, json={"version": self.version, "urls": ["http://127.0.0.1:4096"]})
        if path == "/api/model":
            return self._data(self.models)
        if path == "/api/provider":
            return self._data(PROVIDERS)
        if path == "/api/model/default":
            return self._data(self.models[0] if self.models else None)
        if method == "POST" and path == "/api/session":
            return self._data(self.session_info)
        if method == "GET" and path == "/api/session":
            parent = request.url.params.get("parentID")
            children = [info for info in self.sessions.values() if info.get("parentID") == parent]
            start = int(request.url.params.get("cursor") or 0)
            page = children[start : start + self.page_size]
            after = start + self.page_size
            cursor = {"previous": None, "next": str(after) if after < len(children) else None}
            return httpx.Response(200, json={"data": page, "cursor": cursor})
        if method == "GET" and path == "/api/session/active":
            if self.active_delay:
                await asyncio.sleep(self.active_delay)
            return httpx.Response(200, json={"data": {s: {"type": "running"} for s in self.active}})
        if method == "DELETE" and path == f"/api/session/{sid}":
            return httpx.Response(204)
        if method == "POST" and path == f"/api/session/{sid}/model":
            return httpx.Response(204)
        if method == "GET" and path == f"/api/session/{sid}/message":
            messages = self.messages() if callable(self.messages) else self.messages
            return httpx.Response(200, json={"data": messages, "cursor": None})
        if method == "POST" and path == f"/api/session/{sid}/prompt":
            if not self.deliver:  # it waits in the inbox until the turn says it was delivered
                self.inbox.append({"id": "msg_u1", "sessionID": sid, "type": "user", "payload": {"text": body["text"]}, "delivery": "steer"})
            self.prompted.set()
            if self.prompt_delay:
                await asyncio.sleep(self.prompt_delay)  # the turn's events arrive before this answer
            return self._data({"id": "msg_u1", "sessionID": sid, "type": "user", "delivery": "steer"})
        if method == "GET" and path.startswith("/api/session/") and path.removeprefix("/api/session/") in self.sessions:
            return self._data(self.sessions[path.removeprefix("/api/session/")])
        if method == "GET" and path == f"/api/session/{sid}/inbox":
            return self._data(list(self.inbox))
        if method == "DELETE" and path.startswith(f"/api/session/{sid}/inbox/"):
            self.inbox = [item for item in self.inbox if item.get("id") != path.rsplit("/", 1)[-1]]
            return httpx.Response(204)
        if method == "GET" and path == "/api/experimental/job":
            return self._data(list(self.jobs))
        if method == "POST" and path.startswith("/api/experimental/job/") and path.endswith("/cancel"):
            job_id = path.split("/")[-2]
            self.jobs = [job for job in self.jobs if job.get("id") != job_id]
            return httpx.Response(204)
        if method == "POST" and path.endswith("/interrupt"):
            return httpx.Response(200, json={"interrupted": True})
        if method == "POST" and "/permission/" in path and path.endswith("/reply"):
            return httpx.Response(204)
        if "/form/" in path:
            return httpx.Response(204)
        if path.startswith("/api/experimental/mcp/"):
            name = path.removeprefix("/api/experimental/mcp/").removesuffix("/connect")
            if method == "PUT":
                self.mcp[name] = body["config"]
            elif method == "DELETE":
                self.mcp.pop(name, None)
            return httpx.Response(204)
        if path == "/api/mcp":
            status = self.mcp_statuses.pop(0) if len(self.mcp_statuses) > 1 else self.mcp_statuses[0]
            return self._data([{"name": name, "status": status} for name in self.mcp])
        if path == "/api/event":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=self._events())
        return httpx.Response(404, json={"_tag": "NotFound", "message": f"no route {method} {path}"})

    @staticmethod
    def _data(data: Any) -> httpx.Response:
        return httpx.Response(200, json={"location": {"directory": "/work"}, "data": data})

    async def _events(self):  # type: ignore[no-untyped-def]
        if self.connect_after:
            await asyncio.sleep(self.connect_after)
        yield self._sse({"type": "server.connected", "data": {"stream": "s1"}})
        while not self.prompted.is_set():
            yield await self._beat_or(self.prompted.wait())
        if self.deliver:
            yield self._sse(event("session.inbox.enqueued", sessionID=SESSION, inboxID="msg_u1", item={}))
            yield self._sse(event("session.inbox.delivered", sessionID=SESSION, inboxID="msg_u1"))
        for item in self.turn:
            if "pause" in item:
                await asyncio.sleep(item["pause"])
                continue
            if "active" in item:
                self.active = set(item["active"])
                continue
            if "jobs" in item:
                self.jobs = list(item["jobs"])
                continue
            if "inbox" in item:
                self.inbox = list(item["inbox"])
                continue
            if "gate" in item:
                await item["gate"].wait()
                continue
            if "fail" in item:
                raise item["fail"]
            if item.get("type") in ("session.inbox.delivered", "session.inbox.cancelled"):
                gone = (item.get("data") or {}).get("inboxID")
                self.inbox = [waiting_item for waiting_item in self.inbox if waiting_item.get("id") != gone]
            data = item.get("data") or {}
            if item.get("type") == "session.usage.updated" and data.get("sessionID") in self.sessions:
                self.sessions[data["sessionID"]].update(cost=data["cost"], tokens=data["tokens"])
            yield self._sse(item)
        while self.hold:
            yield await self._beat_or(asyncio.Event().wait())

    async def _beat_or(self, waiting: Any) -> bytes:
        """A heartbeat comment every ``heartbeat`` seconds while waiting, as a real server sends one every 15 s."""
        try:
            await asyncio.wait_for(waiting, timeout=self.heartbeat)
            return b""
        except TimeoutError:
            return b": heartbeat\n\n"

    @staticmethod
    def _sse(item: dict[str, Any]) -> bytes:
        return f"data: {json.dumps(item)}\n\n".encode()


def zero() -> dict[str, Any]:
    return {"cost": 0, "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}}
