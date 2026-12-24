"""Tests for --json-stream NDJSON CLI output."""

import asyncio
import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import agent, engineer, main
from reverse_api.json_stream import StreamingUIWrapper


class TestJsonStreamAgent:
    def test_agent_json_stream_emits_ndjson_and_result(self, tmp_path):
        runner = CliRunner()
        client = tmp_path / "api_client.py"
        client.write_text("")
        fake_result = {
            "run_id": "abc123",
            "mode": "auto",
            "script_path": str(client),
            "usage": {},
        }

        def fake_capture(**kwargs):
            sink = kwargs.get("json_event_sink")
            if sink:
                sink({"event": "run_started", "run_id": "abc123", "sdk": "claude"})
            return fake_result

        with patch("reverse_api.cli.run_agent_capture", side_effect=fake_capture):
            result = runner.invoke(
                agent,
                ["--json-stream", "-p", "capture api", "-u", "https://example.com"],
            )

        assert result.exit_code == 0
        lines = [ln for ln in result.output.strip().split("\n") if ln]
        assert len(lines) >= 2
        events = [json.loads(ln) for ln in lines]
        assert events[0]["event"] == "run_started"
        assert events[-1]["event"] == "result"
        assert events[-1]["status"] == "ok"
        assert events[-1]["run_id"] == "abc123"

    def test_agent_json_stream_implies_no_interactive(self):
        runner = CliRunner()
        with patch("reverse_api.cli.run_agent_capture") as mock_run:
            mock_run.return_value = {"run_id": "x", "mode": "auto", "usage": {}}
            runner.invoke(agent, ["--json-stream", "-p", "x"])
        assert mock_run.call_args.kwargs["interactive"] is False


class TestJsonStreamEngineer:
    def test_engineer_json_stream_emits_result_event(self, tmp_path):
        runner = CliRunner()
        client = tmp_path / "c.py"
        client.write_text("")

        def fake_engineer(run_id, **kwargs):
            sink = kwargs.get("json_event_sink")
            if sink:
                sink({"event": "run_started", "run_id": run_id, "sdk": "claude"})
            return {"script_path": str(client), "usage": {}}

        with patch("reverse_api.cli.run_engineer", side_effect=fake_engineer):
            result = runner.invoke(engineer, ["abc123", "--json-stream", "-p", "add tests"])

        assert result.exit_code == 0
        lines = [ln for ln in result.output.strip().split("\n") if ln]
        events = [json.loads(ln) for ln in lines]
        assert events[-1]["event"] == "result"
        assert events[-1]["run_id"] == "abc123"

    def test_help_lists_json_stream(self):
        runner = CliRunner()
        result = runner.invoke(main, ["agent", "--help"])
        assert "--json-stream" in result.output

class TestJsonStreamContract:
    """The event payloads must stay machine-parseable."""

    def _wrapper(self):
        events: list[dict] = []

        class _Inner:
            def tool_start(self, *a, **k):
                pass

            def tool_result(self, *a, **k):
                pass

        return StreamingUIWrapper(_Inner(), events.append), events

    def test_thinking_skips_an_inner_ui_without_the_hook(self):
        events: list[dict] = []
        wrapper = StreamingUIWrapper(object(), events.append)

        wrapper.thinking("the token comes from the environment")

        assert events == [{"event": "thinking", "text": "the token comes from the environment"}]

    def test_thinking_forwards_to_an_inner_ui_that_takes_only_text(self):
        seen: list[str] = []

        class _Inner:
            def thinking(self, text: str) -> None:
                seen.append(text)

        wrapper = StreamingUIWrapper(_Inner(), lambda event: None)
        wrapper.thinking("reading the config")

        assert seen == ["reading the config"]

    def test_tool_start_input_is_structured_json_not_repr(self):
        wrapper, events = self._wrapper()
        payload = {"todos": [{"content": "x", "status": "pending"}], "flag": False}
        wrapper.tool_start("updateTodos", payload, call_id="C1")

        # The event survives a JSON round-trip with input as a nested object,
        # not a str(dict) repr (which would carry single quotes / Python False).
        roundtripped = json.loads(json.dumps(events[0]))
        assert roundtripped["input"] == payload
        assert isinstance(roundtripped["input"], dict)
        assert roundtripped["call_id"] == "C1"

    def test_tool_start_and_end_share_call_id(self):
        wrapper, events = self._wrapper()
        wrapper.tool_start("shell", {"command": "ls"}, call_id="abc")
        wrapper.tool_result("shell", False, "ok", call_id="abc")
        assert events[0]["event"] == "tool_start" and events[0]["call_id"] == "abc"
        assert events[1]["event"] == "tool_end" and events[1]["call_id"] == "abc"

    def test_cursor_collapses_running_deltas_to_one_tool_start(self):
        from reverse_api.cursor_engineer import CursorEngineer

        eng = CursorEngineer.__new__(CursorEngineer)
        eng._cursor_started_calls = set()
        eng.interactive = False
        eng._json_event_sink = None
        eng._cursor_thinking_acc = ""
        eng._cursor_assistant_acc = ""
        captured: list[tuple] = []

        class _UI:
            verbose = False

            class console:
                @staticmethod
                def print(*a, **k):
                    pass

            def todo_updated(self, todos):
                pass

            def tool_start(self, name, args, call_id=None):
                captured.append(("start", call_id))

            def tool_result(self, name, is_err, out, call_id=None):
                captured.append(("end", call_id))

        class _Store:
            def save_tool_start(self, *a):
                pass

            def save_tool_result(self, *a):
                pass

            def save_todos(self, *a):
                pass

        eng.ui = _UI()
        eng.message_store = _Store()

        async def run():
            for n in (1, 2, 3):  # growing args, same call
                await eng._dispatch_stream_event(
                    {
                        "type": "tool_call",
                        "name": "updateTodos",
                        "status": "running",
                        "callId": "T1",
                        "args": {"todos": [{"content": str(i)} for i in range(n)]},
                    }
                )
            await eng._dispatch_stream_event(
                {"type": "tool_call", "name": "updateTodos", "status": "completed", "callId": "T1", "result": "ok"}
            )

        asyncio.run(run())
        assert [c[0] for c in captured] == ["start", "end"]
        assert eng._cursor_started_calls == set()  # cleaned up on terminal event


class TestJsonStreamEngineerMisuse:
    def test_engineer_json_stream_missing_run_id_emits_result_event(self):
        runner = CliRunner()
        result = runner.invoke(engineer, ["--json-stream"])
        assert result.exit_code == 2
        payload = json.loads(result.output.strip())
        assert payload["event"] == "result"
        assert payload["status"] == "error"
        assert payload["error_kind"] == "misuse"
        assert "RUN_ID" in payload["error"]


class TestJsonStreamBackends:
    """Each backend's UI calls reach the stream, whatever object the backend renders through."""

    @staticmethod
    async def _copilot_run(self):
        self.ui.header(self.run_id, self.prompt, "gpt-5", self.sdk, mode="agent")
        self.ui.tool_start("navigate", {"url": "https://example.com"}, call_id="c1")
        return None

    @staticmethod
    async def _opencode_run(self):
        self.opencode_ui.header(self.run_id, self.prompt, self.opencode_model, mode="agent")
        self.opencode_ui.tool_start("navigate", {"url": "https://example.com"}, call_id="c1")
        self.opencode_ui.error("Authentication failed.", unexpected=False)
        return None

    @pytest.mark.parametrize(
        "sdk,engine,run",
        [
            ("copilot", "reverse_api.auto_engineer.CopilotAutoEngineer", "_copilot_run"),
            ("opencode", "reverse_api.auto_engineer.OpenCodeAutoEngineer", "_opencode_run"),
        ],
    )
    def test_agent_events_are_streamed(self, tmp_path, sdk, engine, run):
        from reverse_api.config import ConfigManager
        from reverse_api.session import SessionManager

        config = ConfigManager(tmp_path / "config.json")
        config.config.update({"sdk": sdk, "agent_provider": "chrome-mcp", "real_time_sync": False})
        with (
            patch("reverse_api.context.config_manager", config),
            patch("reverse_api.context.session_manager", SessionManager(tmp_path / "history.json")),
            patch(f"{engine}.analyze_and_generate", new=getattr(self, run)),
        ):
            result = CliRunner().invoke(main, ["agent", "-p", "jobs", "--headless", "-o", str(tmp_path), "--json-stream"])

        events = [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")]
        kinds = [e["event"] for e in events]
        assert kinds[0] == "run_started" and events[0]["sdk"] == sdk, result.output
        assert "header" in kinds and "tool_start" in kinds
        assert kinds[-1] == "result"


def test_claude_tool_results_reach_the_stream():
    """Claude reports a result only to UIs that show results; the stream must get them all."""
    from unittest.mock import MagicMock

    from claude_agent_sdk import ToolResultBlock

    from reverse_api.engineer import ClaudeEngineer

    eng = ClaudeEngineer.__new__(ClaudeEngineer)
    eng._tool_names = {"t1": "Bash"}
    eng.message_store = MagicMock()
    events: list[dict] = []
    eng.ui = StreamingUIWrapper(MagicMock(spec=["tool_result"]), events.append)

    eng._record_tool_results([ToolResultBlock(tool_use_id="t1", content="ok", is_error=False)])

    assert events == [{"event": "tool_end", "name": "Bash", "is_error": False, "output_preview": "ok", "call_id": "t1"}]
