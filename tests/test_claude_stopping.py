"""A stopped conversation with Claude closes without waiting for its turn."""

import asyncio
import time

import pytest

from reverse_api.engines.claude import stopping
from reverse_api.runs import naming
from tests.test_extras import engineer


class Client:
    """Claude's client, which notes what it is told, in order."""

    def __init__(self, answers=True):
        self.answers, self.calls = answers, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        await asyncio.sleep(0)  # a cancellation would cut the closing short here
        self.calls.append("closed")
        return False

    async def query(self, _text):
        self.calls.append("asked")

    async def receive_response(self):
        await asyncio.sleep(60)
        yield None

    async def interrupt(self):
        self.calls.append("interrupted")
        if not self.answers:
            await asyncio.sleep(60)


@pytest.mark.parametrize("answers", [True, False])
async def test_a_cancelled_run_is_interrupted_before_its_client_closes(monkeypatch, answers):
    monkeypatch.setattr(stopping, "INTERRUPT_WAIT", 0.05)
    client = Client(answers)

    async def run():
        async with client, stopping.interrupted_first(client):
            await asyncio.sleep(60)

    task = asyncio.create_task(run())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert client.calls == ["interrupted", "closed"]


async def test_a_run_that_ends_by_itself_is_not_interrupted():
    client = Client()
    async with stopping.interrupted_first(client):
        pass
    with pytest.raises(ValueError, match="failed"):
        async with stopping.interrupted_first(client):
            raise ValueError("a turn that failed")
    assert client.calls == []


async def test_the_engine_interrupts_its_run(tmp_path, monkeypatch):
    client = Client()
    eng = engineer(tmp_path)
    monkeypatch.setattr("reverse_api.engines.claude.engineer.ClaudeSDKClient", lambda options: client)
    task = asyncio.create_task(eng.analyze_and_generate())
    async with asyncio.timeout(5):
        while "asked" not in client.calls:
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert client.calls == ["asked", "interrupted", "closed"]


def test_a_stopped_run_does_not_wait_for_its_folder_name(monkeypatch):
    client = Client()
    monkeypatch.setattr("claude_agent_sdk.ClaudeSDKClient", lambda options: client)
    started = time.monotonic()
    name = naming.generate_folder_name("jobs of example", sdk="claude", show_progress=False, wanted=lambda: "asked" not in client.calls)
    assert name == "jobs_of_example" and time.monotonic() - started < 5
    assert client.calls == ["asked", "interrupted", "closed"]
