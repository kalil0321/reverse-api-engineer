"""Retry behavior for transient HTTP responses during an OpenCode turn."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx2 as httpx
import pytest

from reverse_api import opencode_runtime
from reverse_api.opencode_engineer import OpenCodeEngineer
from tests.fake_opencode import SESSION, FakeOpenCode, event, started, succeeded


def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> OpenCodeEngineer:
    monkeypatch.setenv("OPENCODE_BASE_URL", "http://127.0.0.1:4096")
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    har = tmp_path / "recording.har"
    har.write_text('{"log": {"entries": []}}')
    options = {"opencode_provider": "opencode", "opencode_model": "big-pickle", **kwargs}
    eng = OpenCodeEngineer(run_id="run1", har_path=har, prompt="the jobs api", output_dir=str(tmp_path), **options)
    eng.ui = eng.opencode_ui = MagicMock()
    return eng


def errors(eng: OpenCodeEngineer) -> list[str]:
    return [str(c.args[0]) for c in eng.opencode_ui.error.call_args_list]  # type: ignore[attr-defined]


async def test_turn_recovers_when_session_stream_prompt_and_permission_hit_transient_429_or_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    permission_path = f"/api/session/{SESSION}/permission/perm_1/reply"
    turn = [
        started(),
        event("permission.asked", sessionID=SESSION, id="perm_1", action="shell", resources=["ls"]),
        succeeded(),
    ]
    counts = {"session": 0, "stream": 0, "prompt": 0, "permission": 0}
    fake: FakeOpenCode

    def session_route(request: httpx.Request) -> httpx.Response:
        counts["session"] += 1
        if counts["session"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"data": fake.session_info})

    async def stream_route(request: httpx.Request) -> httpx.Response:
        counts["stream"] += 1
        if counts["stream"] == 1:
            return httpx.Response(503, headers={"Retry-After": "0"})
        # Remove override and delegate back to FakeOpenCode's normal SSE stream.
        fake.routes.pop(("GET", "/api/event"), None)
        return await fake.handle(request)

    async def prompt_route(request: httpx.Request) -> httpx.Response:
        counts["prompt"] += 1
        if counts["prompt"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        fake.routes.pop(("POST", f"/api/session/{SESSION}/prompt"), None)
        return await fake.handle(request)

    def permission_route(request: httpx.Request) -> httpx.Response:
        counts["permission"] += 1
        if counts["permission"] == 1:
            return httpx.Response(503, headers={"Retry-After": "0"})
        return httpx.Response(200, json={"data": {"ok": True}})

    fake = FakeOpenCode(
        turn=turn,
        routes={
            ("POST", "/api/session"): session_route,
            ("GET", "/api/event"): stream_route,
            ("POST", f"/api/session/{SESSION}/prompt"): prompt_route,
            ("POST", permission_path): permission_route,
        },
    ).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    result = await eng.analyze_and_generate()

    assert result is not None
    assert result["session_id"] == SESSION
    assert counts == {"session": 2, "stream": 2, "prompt": 2, "permission": 2}
    eng.opencode_ui.permission_approved.assert_called_once_with("shell")  # type: ignore[attr-defined]
    assert errors(eng) == []


async def test_prompt_is_not_resent_when_stream_already_saw_it_enqueued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt_calls = 0
    enqueued_sent = asyncio.Event()
    fake: FakeOpenCode

    async def prompt_route(request: httpx.Request) -> httpx.Response:
        nonlocal prompt_calls
        prompt_calls += 1
        fake.prompted.set()
        await asyncio.wait_for(enqueued_sent.wait(), timeout=2.0)
        return httpx.Response(503, headers={"Retry-After": "0"})

    async def stream_route(request: httpx.Request) -> httpx.Response:
        async def body():
            yield b'data: {"type": "server.connected", "data": {}}\n\n'
            await asyncio.wait_for(fake.prompted.wait(), timeout=2.0)
            payload = {"type": "session.inbox.enqueued", "data": {"sessionID": SESSION, "inboxID": "in_1"}}
            yield f"data: {json.dumps(payload)}\n\n".encode()
            enqueued_sent.set()
            await asyncio.sleep(0.05)

        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    fake = FakeOpenCode(
        routes={
            ("POST", f"/api/session/{SESSION}/prompt"): prompt_route,
            ("GET", "/api/event"): stream_route,
        }
    ).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    result = await eng.analyze_and_generate()

    assert result is None
    assert prompt_calls == 1


async def test_persistent_429_on_prompt_aborts_after_max_attempts_with_attempt_count_and_elapsed_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompt_calls = 0

    def prompt_route(request: httpx.Request) -> httpx.Response:
        nonlocal prompt_calls
        prompt_calls += 1
        return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": "rate limited"})

    FakeOpenCode(routes={("POST", f"/api/session/{SESSION}/prompt"): prompt_route}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    result = await eng.analyze_and_generate()

    assert result is None
    assert prompt_calls == opencode_runtime.HTTP_RETRY_ATTEMPTS
    shown = "\n".join(errors(eng))
    assert "429" in shown
    assert f"Attempts:[/dim] {opencode_runtime.HTTP_RETRY_ATTEMPTS} (" in shown


async def test_stream_retry_after_longer_than_connect_wait_still_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("reverse_api.opencode_engineer.CONNECT_WAIT", 0.03)
    monkeypatch.setattr(opencode_runtime, "HTTP_RETRY_MAX_DELAY", 0.5)
    stream_calls = 0
    fake: FakeOpenCode

    async def stream_route(request: httpx.Request) -> httpx.Response:
        nonlocal stream_calls
        stream_calls += 1
        if stream_calls == 1:
            return httpx.Response(429, headers={"Retry-After": "0.12"})
        fake.routes.pop(("GET", "/api/event"), None)
        return await fake.handle(request)

    fake = FakeOpenCode(routes={("GET", "/api/event"): stream_route}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    result = await eng.analyze_and_generate()

    assert result is not None
    assert result["session_id"] == SESSION
    assert stream_calls == 2
    assert errors(eng) == []
