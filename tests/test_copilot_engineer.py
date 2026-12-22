import asyncio
import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from reverse_api import copilot_engineer
from reverse_api.copilot_engineer import CopilotEngineer, copilot_silence_limit


def engine(tmp_path: Path) -> CopilotEngineer:
    eng = CopilotEngineer(run_id="r", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    eng.ui = MagicMock()
    eng.message_store = MagicMock()
    return eng


@pytest.fixture
def config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "config.json"
    monkeypatch.setattr(copilot_engineer, "get_config_path", lambda: path)
    monkeypatch.delenv("RAE_COPILOT_SILENCE_LIMIT", raising=False)
    return path


class TestSilenceLimit:
    def test_unset_keeps_ten_minutes(self, config_file: Path) -> None:
        assert copilot_silence_limit() == 600.0

    def test_the_setting_sets_it(self, config_file: Path) -> None:
        config_file.write_text(json.dumps({"copilot_silence_limit": 1800}))
        assert copilot_silence_limit() == 1800.0

    def test_the_environment_wins(self, config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        config_file.write_text(json.dumps({"copilot_silence_limit": 1800}))
        monkeypatch.setenv("RAE_COPILOT_SILENCE_LIMIT", "90")
        assert copilot_silence_limit() == 90.0

    @pytest.mark.parametrize("value", [0, -5, True, "10m"])
    def test_a_value_that_is_not_a_positive_number_keeps_the_default(self, config_file: Path, value: object) -> None:
        config_file.write_text(json.dumps({"copilot_silence_limit": value}))
        assert copilot_silence_limit() == 600.0

    @pytest.mark.parametrize("value", ["0", "nan", "inf", "soon"])
    def test_an_unusable_environment_value_is_ignored(self, config_file: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
        monkeypatch.setenv("RAE_COPILOT_SILENCE_LIMIT", value)
        assert copilot_silence_limit() == 600.0


class TestWaitUntilDone:
    async def test_a_session_that_keeps_sending_events_runs_past_the_limit(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(copilot_engineer, "copilot_silence_limit", lambda: 0.3)
        eng = engine(tmp_path)
        done = asyncio.Event()

        async def events() -> None:
            for _ in range(8):  # 0.8 s of work, well past the 0.3 s limit
                await asyncio.sleep(0.1)
                eng._last_event = time.monotonic()
            done.set()

        started = eng._last_event = time.monotonic()
        worker = asyncio.create_task(events())
        assert await eng._wait_until_done(done, started)
        await worker
        eng.ui.error.assert_not_called()

    async def test_a_silent_session_stops_with_how_long_it_ran(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(copilot_engineer, "copilot_silence_limit", lambda: 0.2)
        eng = engine(tmp_path)
        started = eng._last_event = time.monotonic()
        assert not await eng._wait_until_done(asyncio.Event(), started)
        message = eng.ui.error.call_args.args[0]
        assert message.startswith("Copilot sent nothing for 0 s") and "into the session" in message
        eng.message_store.save_error.assert_called_once_with(message)

    async def test_an_event_resets_the_wait(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(copilot_engineer, "copilot_silence_limit", lambda: 0.3)
        eng = engine(tmp_path)
        done = asyncio.Event()
        handler = eng._event_handler(done, [])

        async def events() -> None:
            for _ in range(5):
                await asyncio.sleep(0.15)
                handler(MagicMock(type="assistant.reasoning_delta"))
            handler(MagicMock(type="session.idle"))

        started = eng._last_event = time.monotonic()
        worker = asyncio.create_task(events())
        assert await eng._wait_until_done(done, started)
        await worker
