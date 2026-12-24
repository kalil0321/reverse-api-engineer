"""A follow-up that fails keeps the client an earlier turn finished, on the SDKs that run one subprocess per turn."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.engines.cursor.engineer import CursorEngineer
from reverse_api.engines.hermes.engineer import HermesEngineer


@pytest.fixture(params=[CursorEngineer, HermesEngineer])
def eng(request, tmp_path, monkeypatch):
    monkeypatch.setenv("CURSOR_API_KEY", "key")
    monkeypatch.setattr("reverse_api.engines.cursor.engineer._ensure_cursor_bridge_deps", lambda: None)
    monkeypatch.setattr("reverse_api.engines.hermes.engineer.hermes_binary", lambda: "hermes")
    eng = request.param(run_id="run1", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path))
    (eng.scripts_dir / "api_client.py").write_text("")
    eng.ui = MagicMock()
    return eng


async def test_the_finished_client_is_kept_and_another_follow_up_can_run(eng):
    eng._one_turn = AsyncMock(side_effect=[{}, {"error": "boom"}, {}])
    eng._prompt_follow_up = AsyncMock(side_effect=["add auth", "try again", None])
    result = await eng.analyze_and_generate()
    assert result["script_path"].endswith("api_client.py")
    assert [call.args[0] for call in eng._one_turn.await_args_list][1:] == ["add auth", "try again"]
    eng.ui.error.assert_called_once_with("boom")


async def test_ending_after_the_failure_keeps_it_too(eng):
    eng._one_turn = AsyncMock(side_effect=[{}, {"error": "boom"}])
    eng._prompt_follow_up = AsyncMock(side_effect=["add auth", None])
    assert (await eng.analyze_and_generate())["script_path"].endswith("api_client.py")


async def test_a_failed_first_turn_is_still_a_failed_run(eng):
    eng._one_turn = AsyncMock(return_value={"error": "boom"})
    eng._prompt_follow_up = AsyncMock()
    assert await eng.analyze_and_generate() is None
    eng._prompt_follow_up.assert_not_awaited()
