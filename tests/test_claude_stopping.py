"""A stopped conversation with Claude closes without waiting for its turn."""

import asyncio
import time

import pytest

from reverse_api.engines.claude import stopping
from reverse_api.runs import naming


class Client:
    def __init__(self, answers=True):
        self.answers, self.calls = answers, []

    async def interrupt(self):
        self.calls.append("interrupt")
        if not self.answers:
            await asyncio.sleep(60)


@pytest.mark.parametrize("answers", [True, False])
async def test_a_cancelled_run_is_interrupted_before_its_client_closes(monkeypatch, answers):
    monkeypatch.setattr(stopping, "INTERRUPT_WAIT", 0.05)
    client = Client(answers)

    async def run():
        async with stopping.interrupted_first(client):
            await asyncio.sleep(60)

    task = asyncio.create_task(run())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert client.calls == ["interrupt"]


@pytest.mark.parametrize("error", [None, ValueError("a turn that failed")])
async def test_a_run_that_ends_by_itself_is_not_interrupted(error):
    client = Client()
    try:
        async with stopping.interrupted_first(client):
            if error:
                raise error
    except ValueError as e:
        assert e is error
    assert client.calls == []


def test_a_stopped_run_does_not_wait_for_its_folder_name(monkeypatch):
    asked, cancelled = [], []

    async def slow(prompt, wanted):
        asked.append(prompt)
        try:
            await asyncio.sleep(60)
        finally:
            cancelled.append(prompt)

    monkeypatch.setattr(naming, "_generate_folder_name_async", slow)
    started = time.monotonic()
    name = naming.generate_folder_name("jobs of example", sdk="claude", show_progress=False, wanted=lambda: not asked)
    assert name == "jobs_of_example" and asked == cancelled and time.monotonic() - started < 5


def test_a_model_too_slow_to_name_the_folder_is_not_waited_for(monkeypatch):
    async def slow(prompt, wanted):
        await asyncio.sleep(60)

    monkeypatch.setattr(naming, "_generate_folder_name_async", slow)
    monkeypatch.setattr(naming, "FOLDER_NAME_WAIT", 0.05)
    assert naming.generate_folder_name("jobs of example", sdk="claude", show_progress=False) == "jobs_of_example"
