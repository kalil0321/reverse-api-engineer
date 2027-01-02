"""Unit tests for Antigravity SDK 429/503 retry and session reopen logic."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.engines.antigravity.engineer import (
    COMPACTION_TOKENS,
    MAX_RETRY_DELAY_SECONDS,
    MAX_TURN_RETRIES,
    AntigravityEngineer,
    _retry_delay_seconds,
)


def test_compaction_threshold_fits_free_tier() -> None:
    assert COMPACTION_TOKENS == 40_000


def test_retry_delay_parses_retry_in_seconds() -> None:
    msg = "Error 429, RESOURCE_EXHAUSTED. Please retry in 34.1s."
    assert _retry_delay_seconds(msg, 0) == pytest.approx(36.1)


def test_retry_delay_parses_retry_delay_field() -> None:
    msg = "Error 429, RESOURCE_EXHAUSTED retryDelay:27s"
    assert _retry_delay_seconds(msg, 0) == pytest.approx(29.0)


def test_retry_delay_caps_at_maximum() -> None:
    msg = "Error 429, RESOURCE_EXHAUSTED. Please retry in 500s."
    assert _retry_delay_seconds(msg, 0) == MAX_RETRY_DELAY_SECONDS


def test_retry_delay_backs_off_for_503_without_hint() -> None:
    assert _retry_delay_seconds("Error 503 Service Unavailable", 0) == 15.0
    assert _retry_delay_seconds("Error 503 Service Unavailable", 1) == 30.0


def test_retry_delay_returns_none_for_non_transient_errors() -> None:
    assert _retry_delay_seconds("Error 400 Invalid API key", 0) is None
    assert _retry_delay_seconds("model not found", 0) is None


async def test_429_closes_session_sleeps_and_reopens_with_conversation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import types as pytypes

    conv_id = "conv-retry-123"
    configs: list[dict[str, object]] = []
    messages: list[str] = []
    events: list[str] = []
    sleeps: list[float] = []
    attempt = 0

    class LocalAgentConfig:
        def __init__(self, **kwargs: object) -> None:
            configs.append(kwargs)

    class _FakeResp:
        usage_metadata = None
        stop_reason = None

        @property
        def chunks(self) -> Any:
            async def _gen() -> Any:
                empty: tuple[Any, ...] = ()
                for item in empty:
                    yield item

            return _gen()

    class Agent:
        def __init__(self, config: LocalAgentConfig) -> None:
            self.config = config
            self.conversation = SimpleNamespace(is_idle=True)

        @property
        def conversation_id(self) -> str:
            return conv_id

        async def __aenter__(self) -> Agent:
            events.append("enter")
            return self

        async def __aexit__(self, *args: object) -> None:
            events.append("exit")

        async def chat(self, message: str) -> _FakeResp:
            nonlocal attempt
            messages.append(message)
            attempt += 1
            if attempt == 1:
                raise RuntimeError("Error 429 RESOURCE_EXHAUSTED. Please retry in 10s.")
            eng.scripts_dir.mkdir(parents=True, exist_ok=True)
            (eng.scripts_dir / "api_client.py").write_text("# ok\n", encoding="utf-8")
            return _FakeResp()

    fake_ag = pytypes.ModuleType("google.antigravity")
    fake_ag.LocalAgentConfig = LocalAgentConfig  # type: ignore[attr-defined]
    fake_ag.Agent = Agent  # type: ignore[attr-defined]
    fake_ag.policy = SimpleNamespace(allow_all=lambda: "allow_all")  # type: ignore[attr-defined]
    fake_ag.hooks = SimpleNamespace(  # type: ignore[attr-defined]
        post_tool_call=lambda fn: fn,
        pre_tool_call_decide=lambda fn: fn,
        on_tool_error=lambda fn: fn,
    )
    fake_ag.types = SimpleNamespace(  # type: ignore[attr-defined]
        CompactionConfig=lambda **kw: kw,
        RetryConfig=lambda **kw: kw,
        ModelAPIRetryConfig=lambda **kw: kw,
        StopReason=SimpleNamespace(UNSPECIFIED="UNSPECIFIED"),
    )
    fake_google = pytypes.ModuleType("google")
    fake_google.antigravity = fake_ag  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.antigravity", fake_ag)
    monkeypatch.setitem(sys.modules, "google.antigravity.hooks", fake_ag.hooks)
    monkeypatch.setitem(sys.modules, "google.antigravity.policy", fake_ag.policy)
    monkeypatch.setattr("reverse_api.engines.antigravity.engineer.get_app_dir", lambda: tmp_path / "app")

    async def fake_sleep(seconds: float) -> None:
        events.append(f"sleep:{seconds}")
        sleeps.append(seconds)

    monkeypatch.setattr("reverse_api.engines.antigravity.engineer.asyncio.sleep", fake_sleep)

    scripts_dir = tmp_path / "scripts" / "r1"
    scripts_dir.mkdir(parents=True)

    eng = AntigravityEngineer(
        run_id="r1",
        har_path=tmp_path / "recording.har",
        prompt="fetch items",
        output_dir=str(tmp_path),
        interactive=False,
    )
    eng.ui = MagicMock()
    eng._opening_message = AsyncMock(return_value="start")
    eng.sdk_session_id = conv_id

    result = await eng.analyze_and_generate()

    assert result is not None and result["script_path"].endswith("api_client.py")
    assert sleeps == [pytest.approx(12.0)]
    assert events == ["enter", "exit", "sleep:12.0", "enter", "exit"]
    assert configs[0].get("conversation_id") is None
    assert configs[1].get("conversation_id") == conv_id
    assert messages[0] == "start"
    assert messages[1] == "Continue from where you stopped and finish the task."
    assert MAX_TURN_RETRIES == 3
