"""Tests for the full-screen session: tool events to ledger entries, follow-ups, transcript capture, the bar."""

import asyncio
import io
import secrets
import signal
import threading
import time
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from rich.console import Console

from reverse_api.cli import runs as cli_runs
from reverse_api.cli import start as cli_start
from reverse_api.engines import models as model_choices
from reverse_api.engines.codex.engineer import CodexModel
from reverse_api.repl import ledger as bridge_mod
from reverse_api.repl import screen as repl_screen
from reverse_api.repl import updates
from reverse_api.repl.code import first_definition
from reverse_api.repl.describe import describe, short_name
from reverse_api.repl.ledger import Bridge, LedgerUI
from reverse_api.repl.state import SessionState, default_effort, model_label
from reverse_api.repl.text import terminal_safe
from reverse_api.repl.transcript import Raw, Selection, Transcript, TranscriptControl, TranscriptWriter, highlight, raw_lines, selected_text, text_of
from reverse_api.repl.view import LedgerView
from reverse_api.runs import capture, context, engineering


def plain(transcript: Transcript) -> str:
    return "\n".join("".join(frag[1] for frag in line) for line in transcript.lines())


@pytest.fixture
def session():
    st = SessionState(model="claude-sonnet-5-5")
    t = Transcript(on_link=lambda _: None)
    view = LedgerView(st, t)
    b = Bridge(view, invalidate=lambda: None, ask_user=lambda spec: Future())
    return st, t, view, b


def pick(st: SessionState, value: str | None) -> None:
    p, st.picker = st.picker, None
    assert p is not None
    p.on_pick(value)


class TestDescribe:
    def test_mcp_prefix_is_dropped(self):
        assert short_name("mcp__chrome-devtools__navigate_page") == "navigate_page"
        assert short_name("Bash") == "Bash"

    def test_browser_and_file_tools(self):
        assert describe("navigate_page", {"url": "https://jobs.ashbyhq.com/openai"})[:3] == ("navigate", "https://jobs.ashbyhq.com/openai", "read")
        assert describe("list_network_requests", {"resourceTypes": ["fetch", "xhr"]})[:2] == ("network", "fetch, xhr")
        assert describe("Write", {"file_path": "/tmp/x/api_client.py"})[:3] == ("write", "api_client.py", "write")
        assert describe("Bash", {"command": "python api_client.py"})[:3] == ("run", "python api_client.py", "run")

    def test_plumbing_tools_are_hidden(self):
        assert describe("ToolSearch", {"query": "select:x"}) is None
        assert describe("AskUserQuestion", {}) is None

    def test_other_sdks_names_read_as_claude_codes(self):
        assert short_name("playwright-ses_43d6fa4a1ffe79iFCdR35sKO3F_browser_navigate") == "browser_navigate"
        assert short_name("chrome-devtools-browser_snapshot") == "browser_snapshot"
        assert describe(short_name("bash"), {"command": "ls"})[:2] == ("run", "ls")
        assert describe(short_name("read"), {"filePath": "/runs/har/x/recording.har"})[:2] == ("read", "recording.har")
        assert describe(short_name("create"), {"path": "/x/api_client.py", "file_text": "x = 1"})[:2] == ("write", "api_client.py")
        assert describe(short_name("glob"), {"globPattern": "**/*.py"})[:2] == ("search", "**/*.py")
        assert describe(short_name("Agent"), {"description": "Extract HAR API endpoints"})[:2] == ("subagent", "Extract HAR API endpoints")
        assert describe("mcp", {"providerIdentifier": "playwright", "toolName": "browser_navigate", "args": {"url": "https://a.dev"}})[:2] == (
            "navigate",
            "https://a.dev",
        )
        patch_text = "*** Begin Patch\n*** Add File: /x/api_client.py\n+a\n*** Update File: /x/README.md\n*** End Patch"
        assert describe("apply_patch", {"patchText": patch_text})[:2] == ("edit", "api_client.py +1")
        for todo_tool in ("TodoWrite", "todowrite", "todo_write", "write_todos", "update_todos", "updateTodos"):
            assert describe(short_name(todo_tool), {"todos": []}) is None, "a todo list shows as the plan"

    def test_playwright_runs_code_under_both_its_names(self):
        for name in ("browser_run_code", "browser_run_code_unsafe"):
            assert describe(name, {"code": "async (page) => page.title()"})[:2] == ("script", "async (page) => page.title()")

    def test_a_tool_without_wording_shows_its_name_and_main_argument_never_json(self):
        from reverse_api.repl.view import VERB_COL

        assert describe("readLints", {"paths": ["/x/api_client.py"]})[:2] == ("lint", "api_client.py")
        verb, target = describe("get_console_message", {"msgid": 3})[:2]
        assert (verb, target) == ("get", "console message · 3")
        verb, target = describe("someVeryLongToolName", {"options": {"deep": True}})[:2]
        assert len(verb) <= VERB_COL and "{" not in target


class TestLedgerUI:
    def test_a_todo_tool_shows_its_plan_once_before_the_next_step(self, session):
        st, t, _view, b = session
        ui = LedgerUI(b)
        todos = [{"content": "Find the API", "status": "inProgress", "activeForm": "Finding the API"}]
        ui.tool_start("updateTodos", {"todos": todos})
        ui.todo_updated(todos)  # Cursor reports its todo tool's list again
        ui.tool_start("Bash", {"command": "ls"})
        text = plain(t)
        assert text.count("Finding the API") == 1 and "› Finding the API" in text and "updateTodos" not in text
        assert text.index("Finding the API") < text.index("01  run") and st.step == 1

    def test_each_sdks_todo_list_shows_as_the_plan(self, session):
        _st, t, view, b = session
        lists = {
            "TodoWrite": {"todos": [{"content": "Find the API", "status": "completed", "activeForm": "Finding the API"}]},
            "todowrite": {"todos": [{"id": "1", "content": "Find the API", "status": "completed", "priority": "high"}]},
            "write_todos": {"todos": [{"description": "Find the API", "status": "done"}]},
            "todo_write": {"todos": [{"content": "Find the API", "status": "completed"}]},
            "update_todos": {"todos": [{"content": "Find the API", "status": "completed"}]},
            "update_plan": {"plan": [{"step": "Find the API", "status": "completed"}], "explanation": "first"},
        }
        for name, args in lists.items():
            t.clear()
            ui = LedgerUI(b)
            b.reset_plan()
            ui.tool_start(name, args)
            ui.thinking("next")
            view.flush_live()
            assert "✓ Find the API" in plain(t), name

    def test_claude_codes_task_tools_build_one_plan_per_batch(self, session):
        st, t, view, b = session
        ui = LedgerUI(b)
        for n, subject in ((1, "Find the API"), (2, "Write the client")):
            ui.tool_start("TaskCreate", {"subject": subject, "description": subject.lower()})
            ui.tool_result("TaskCreate", False, f"Task #{n} created successfully: {subject}")
        ui.tool_start("TaskUpdate", {"taskId": "1", "status": "in_progress", "activeForm": "Finding the API"})
        ui.tool_result("TaskUpdate", False, "Updated task #1 status")
        ui.thinking("The jobs come from GraphQL.")
        view.flush_live()
        first = plain(t)
        assert first.count("Write the client") == 1 and "› Finding the API" in first and "○ Write the client" in first
        ui.tool_start("TaskUpdate", {"taskId": "1", "status": "completed"})
        ui.tool_start("TaskUpdate", {"taskId": "2", "status": "in_progress"})
        ui.tool_start("Bash", {"command": "python api_client.py"})
        view.flush_live()
        text = plain(t)
        assert "✓ Find the API" in text and "› Write the client" in text and text.count("Write the client") == 2
        assert "Task #1 created" not in text and "Updated task" not in text and st.step == 1

    def test_a_failed_task_create_shifts_no_id(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        ui.tool_start("TaskCreate", {"subject": "Find the API"})
        ui.tool_result("TaskCreate", True, "InputValidationError: description is required")
        for n, subject in ((1, "Find the API"), (2, "Write the client")):
            ui.tool_start("TaskCreate", {"subject": subject, "description": subject})
            ui.tool_result("TaskCreate", False, f"Task #{n} created successfully: {subject}")
        ui.tool_start("TaskUpdate", {"taskId": "2", "status": "in_progress"})
        ui.thinking("writing it")
        view.flush_live()
        text = plain(t)
        assert text.count("Find the API") == 1 and "○ Find the API" in text and "› Write the client" in text

    def test_a_failed_task_update_takes_back_its_change(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        ui.tool_start("TaskCreate", {"subject": "Find the API", "description": "x"})
        ui.tool_result("TaskCreate", False, "Task #1 created successfully: Find the API")
        ui.tool_start("TaskUpdate", {"taskId": "1", "status": "completed"})
        ui.tool_result("TaskUpdate", True, "Task #1 is blocked by #2")
        ui.thinking("still on it")
        view.flush_live()
        assert "○ Find the API" in plain(t) and "✓ Find the API" not in plain(t)

    def test_a_replay_matches_task_results_by_their_logged_call_ids(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "a1", "prompt": "q", "sdk_session": {"id": "s"}}

        def call(kind: str, content: dict[str, Any]) -> dict[str, Any]:
            return {"type": kind, "content": content, "timestamp": "2026-11-01T19:00:00"}

        log = [
            call("tool_start", {"name": "TaskCreate", "input": {"subject": "Find the API"}, "call_id": "c1"}),
            call("tool_start", {"name": "TaskCreate", "input": {"subject": "Write the client"}, "call_id": "c2"}),
            call("tool_result", {"name": "TaskCreate", "is_error": False, "output": "Task #2 created successfully", "call_id": "c2"}),
            call("tool_result", {"name": "TaskCreate", "is_error": False, "output": "Task #1 created successfully", "call_id": "c1"}),
            call("tool_start", {"name": "TaskUpdate", "input": {"taskId": "1", "status": "completed"}, "call_id": "u1"}),
            call("thinking", "next"),
        ]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work"):
            store.return_value.load.return_value = log
            session.run_command("/resume a1")
        text = plain(session.transcript)
        assert "✓ Find the API" in text and "○ Write the client" in text

    def test_task_results_out_of_order_find_their_own_call(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        for n, subject in ((1, "Find the API"), (2, "Write the client")):
            ui.tool_start("TaskCreate", {"subject": subject, "description": "x"}, call_id=f"c{n}")
        ui.tool_result("TaskCreate", False, "Task #2 created successfully: Write the client", call_id="c2")
        ui.tool_result("TaskCreate", False, "Task #1 created successfully: Find the API", call_id="c1")
        ui.tool_start("TaskUpdate", {"taskId": "1", "status": "completed"}, call_id="u1")
        ui.tool_start("TaskUpdate", {"taskId": "2", "status": "in_progress"}, call_id="u2")
        ui.tool_result("TaskUpdate", True, "Task #2 is blocked", call_id="u2")
        ui.tool_result("TaskUpdate", False, "Updated task #1 status", call_id="u1")
        ui.thinking("next")
        view.flush_live()
        text = plain(t)
        assert "✓ Find the API" in text and "○ Write the client" in text

    def test_a_task_list_catches_a_resumed_run_up(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        ui.tool_start("TaskList", {})
        ui.tool_result("TaskList", False, "#3 [completed] Write docs\n#4 [pending] Ship")
        ui.tool_start("TaskUpdate", {"taskId": "4", "status": "in_progress"})
        ui.thinking("shipping")
        view.flush_live()
        text = plain(t)
        assert "✓ Write docs" in text and "› Ship" in text

    def test_steps_receipts_and_code(self, session, tmp_path):
        st, t, _view, b = session
        ui = LedgerUI(b)
        ui.header("abc123", "prompt", model="claude-sonnet-5-5", mode="agent")
        ui.tool_start("mcp__chrome-devtools__navigate_page", {"url": "https://jobs.ashbyhq.com/openai"})
        ui.tool_result("mcp__chrome-devtools__navigate_page", output="Successfully navigated")
        client = tmp_path / "api_client.py"
        ui.tool_start("Write", {"file_path": str(client), "content": "import requests\n\n\ndef get_jobs():\n    return []\n"})
        ui.tool_result("Write", output="File created successfully")
        text = plain(t)
        assert "run abc123 · agent" in text
        assert "01  navigate" in text and "Successfully navigated" in text
        assert "02  write" in text and "def get_jobs" in text
        assert "File created successfully" not in text
        assert st.host == "jobs.ashbyhq.com" and st.client_name == "api_client.py"
        assert st.verb == "writing the client"

    @pytest.mark.parametrize(
        ("leading", "body", "trailing_newline", "hidden"),
        [
            (4, 2, False, 4),
            (21, 2, False, 21),
            (3, 10, False, 5),
            (0, 2, False, 0),
            (0, 8, False, 0),
            (0, 8, True, 1),
        ],
    )
    def test_written_code_reports_all_hidden_lines(self, session, leading, body, trailing_newline, hidden):
        st, t, view, b = session
        prefix = [f"leading_{i} = {i}" for i in range(leading)]
        definition = ["def sample():", *(f"    body_{i} = {i}" for i in range(1, body))]
        source = "\n".join(prefix + definition) + ("\n" if trailing_newline else "")
        LedgerUI(b).tool_start("Write", {"file_path": "sample.py", "content": source})
        inline = plain(t)
        assert st.folded == bool(hidden)
        assert ("⌃o expand" in "".join(text for _, text in view.bar.status())) == bool(hidden)
        if hidden:
            assert f"+{hidden} lines · ctrl+o full output" in inline
        else:
            assert "ctrl+o full output" not in inline
        assert "def sample():" in inline
        assert all(line not in inline for line in prefix)
        assert all(line in inline for line in definition[:8])
        assert all(line not in inline for line in definition[8:])

        console = Console(file=io.StringIO(), width=120, color_system=None)
        for item in t.full:
            console.print(item)
        full = console.file.getvalue()
        assert all(line in full for line in prefix + definition)
        assert "ctrl+o full output" not in full

    def test_agent_text_is_a_message_and_markup_is_literal(self, session):
        _st, t, view, b = session
        LedgerUI(b).thinking("The board uses /lst/<make>/<model> and [/x] in its URLs.")
        view.flush_live()
        assert "¶" in plain(t) and "/lst/<make>/<model>" in plain(t) and "[/x]" in plain(t)

    def test_success_shows_the_card_once_usage_arrives(self, session, tmp_path):
        st, t, _view, b = session
        ui = LedgerUI(b)
        ui.header("abc123", "prompt", model="claude-sonnet-5-5")
        client = tmp_path / "api_client.py"
        client.write_text("a\nb\nc\n", encoding="utf-8")
        ui.tool_start("mcp__verification__report_client_verified", {"summary": "listed 12 jobs"})
        ui.tool_result("mcp__verification__report_client_verified", output="Recorded")
        ui.success(str(client))
        assert "ready" not in plain(t)
        ui.usage({"input_tokens": 1000, "output_tokens": 200, "estimated_cost_usd": 0.12})
        text = plain(t)
        assert "api_client.py ready" in text and "1.2k tokens · $0.12" in text and "sonnet 5.5" in text
        assert st.cost == pytest.approx(0.12)

    def test_no_card_until_the_agent_verified_the_client(self, session, tmp_path):
        _st, t, _view, b = session
        ui = LedgerUI(b)
        ui.header("abc123", "prompt", model="claude-sonnet-5-5")
        client = tmp_path / "api_client.py"
        client.write_text("print('hi')\n", encoding="utf-8")
        ui.success(str(client))
        ui.usage({"input_tokens": 10, "output_tokens": 5, "estimated_cost_usd": 0.01})
        assert "ready" not in plain(t)
        ui.header("def456", "prompt", model="claude-sonnet-5-5")
        ui.tool_start("mcp__verification__report_client_verified", {"summary": "ok"})
        ui.success(str(tmp_path / "never_written.py"))
        ui.usage({"input_tokens": 10, "output_tokens": 5, "estimated_cost_usd": 0.01})
        assert "ready" not in plain(t), "a client path that does not exist gets no card"

    def test_each_card_shows_its_own_run_cost_and_the_chip_the_session_spend(self, session, tmp_path):
        st, t, view, b = session
        ui = LedgerUI(b)
        for run_id, cost in (("run1", 0.5), ("run2", 0.25)):
            ui.header(run_id, "prompt", model="claude-sonnet-5-5")
            client = tmp_path / f"{run_id}.py"
            client.write_text("a\n", encoding="utf-8")
            ui.tool_start("mcp__verification__report_client_verified", {"summary": "ok"})
            ui.tool_result("mcp__verification__report_client_verified", output="Recorded")
            ui.success(str(client))
            ui.usage({"input_tokens": 1200, "output_tokens": 0, "estimated_cost_usd": cost})
        text = plain(t)
        assert "1.2k tokens · $0.50" in text and "1.2k tokens · $0.25" in text and "$0.75" not in text
        assert "$0.75" in "".join(frag[1] for frag in view.bar.status())

    def test_verified_shows_where_the_files_are(self, session):
        _st, t, _view, b = session
        ui = LedgerUI(b)
        ui.header("abc123", "prompt", model="claude-sonnet-5-5")
        folder, copy = Path("/runs/abc123"), Path("/work/scripts/jobs")
        ui.workspace(folder, copy)
        for _ in range(2):
            ui.tool_start("mcp__verification__report_client_verified", {"summary": "ok"})
            ui.tool_result("mcp__verification__report_client_verified", output="Recorded")
        text = plain(t)
        assert text.count(f"└ in {folder.resolve()}") == 1 and text.count(f"└ copy {copy.resolve()}") == 1

    def test_no_folders_without_a_confirmed_verification(self, session, tmp_path):
        _st, t, _view, b = session
        ui = LedgerUI(b)
        ui.header("abc123", "prompt", model="claude-sonnet-5-5")
        ui.workspace(tmp_path / "runs" / "abc123", None)
        ui.tool_result("mcp__verification__report_client_verified", is_error=True, output="failed")
        assert "└ in" not in plain(t)
        ui.header("def456", "prompt", model="claude-sonnet-5-5")
        ui.tool_result("mcp__verification__report_client_verified", output="Recorded")
        assert "└ in" not in plain(t), "a new run forgets the last run's folder"

    def test_the_status_row_shows_the_run_id(self, session):
        _st, _t, view, b = session
        assert "run " not in "".join(text for _, text in view.bar.status())
        LedgerUI(b).header("abc123", "prompt", model="claude-sonnet-5-5")
        assert "run abc123" in "".join(text for _, text in view.bar.status())

    def test_a_run_id_that_does_not_fit_is_left_out(self, session, monkeypatch):
        from reverse_api.repl import bar

        _st, _t, view, b = session
        LedgerUI(b).header("abc123", "prompt", model="claude-sonnet-5-5")
        monkeypatch.setattr(bar, "width", lambda: 40)
        assert "run abc123" not in "".join(text for _, text in view.bar.status())

    def test_folded_output_offers_ctrl_o(self, session):
        st, _t, view, b = session
        assert "expand" not in "".join(text for _, text in view.bar.status())
        LedgerUI(b).tool_result("Bash", output="\n".join(f"line {i}" for i in range(10)))
        assert st.folded
        assert "⌃o expand" in "".join(text for _, text in view.bar.status())


class TestFollowUps:
    def test_queued_message_is_delivered_first(self, session):
        st, t, _view, b = session
        st.queue.append("add a department filter")
        assert asyncio.run(b.follow_up()) == "add a department filter"
        assert "add a department filter" in plain(t)
        assert st.running and not st.waiting

    def test_waits_for_the_input_bar_and_none_ends_the_run(self, session):
        st, _t, _view, b = session

        async def scenario():
            waiter = asyncio.ensure_future(b.follow_up())
            while not st.waiting:
                await asyncio.sleep(0.01)
            threading.Thread(target=lambda: b.follow_ups.put("more filters")).start()
            first = await waiter
            waiter = asyncio.ensure_future(b.follow_up())
            while not st.waiting:
                await asyncio.sleep(0.01)
            b.follow_ups.put(None)
            return first, await waiter

        assert asyncio.run(scenario()) == ("more filters", None)
        assert not st.waiting


class TestTranscript:
    def test_writer_turns_prints_into_lines(self):
        seen: list[Raw] = []
        writer = TranscriptWriter(seen.append)
        writer.write("first line\nsecond")
        writer.write(" line\n")
        assert [line for raw in seen for line in raw.text.splitlines()] == ["first line", "second line"]
        assert not writer.isatty()

    def test_ansi_colors_survive(self):
        raw = raw_lines("\x1b[38;2;255;61;139mpink\x1b[0m plain")
        assert "".join(frag[1] for frag in raw.lines[0]) == "pink plain"
        assert "ff3d8b" in raw.lines[0][0][0]

    def test_width_change_rerenders(self, monkeypatch):
        t = Transcript(on_link=lambda _: None)
        t.add("word " * 30)
        monkeypatch.setattr("reverse_api.repl.transcript.width", lambda: 60)
        narrow = len(t.lines())
        monkeypatch.setattr("reverse_api.repl.transcript.width", lambda: 200)
        assert len(t.lines()) < narrow


class TestViewHelpers:
    def test_model_labels_and_default_effort(self):
        assert model_label("claude-sonnet-5-5") == "sonnet 5.5"
        assert model_label("gpt-5") == "gpt-5"
        assert default_effort("claude-opus-5-6") == default_effort("claude-sonnet-5-6") == "medium"
        assert default_effort("claude-opus-5-5") == "medium"
        assert default_effort("claude-sonnet-5-6[1m]") == "medium"
        assert default_effort("claude-haiku-5-5") == "medium"
        assert default_effort("claude-sonnet-5-5") == "high"

    def test_preview_starts_at_the_first_definition(self):
        source = '"""Doc."""\n\nimport requests\n\nURL = "x"\n\n\ndef get():\n    pass\n'
        assert first_definition(source) == 8
        assert first_definition("import os\n\nx = 1\n") == 3


class TestEngineHooks:
    def test_engines_use_the_session_ui_and_its_follow_ups(self, session, tmp_path):
        _st, _t, _view, b = session
        from reverse_api.engines.claude.engineer import ClaudeEngineer

        bridge_mod.activate(b)
        try:
            har = tmp_path / "x.har"
            har.touch()
            with (
                patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"),
                patch("reverse_api.engines.base.MessageStore"),
            ):
                eng = ClaudeEngineer(run_id="r1", har_path=har, prompt="p", output_dir=str(tmp_path))
            assert isinstance(eng.ui, LedgerUI)
            b.follow_ups.put("next step")
            assert asyncio.run(eng._prompt_follow_up()) == "next step"
        finally:
            bridge_mod.activate(None)

    def test_classic_ui_without_a_session(self, tmp_path):
        from reverse_api.engines.claude.engineer import ClaudeEngineer
        from reverse_api.ui.terminal import ClaudeUI

        har = tmp_path / "x.har"
        har.touch()
        with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"), patch("reverse_api.engines.base.MessageStore"):
            eng = ClaudeEngineer(run_id="r1", har_path=har, prompt="p", output_dir=str(tmp_path))
        assert type(eng.ui) is ClaudeUI

    def test_tool_results_from_user_messages_reach_the_session_ui(self, session, tmp_path):
        from claude_agent_sdk import AssistantMessage, ToolResultBlock, ToolUseBlock, UserMessage

        _st, t, _view, b = session
        from reverse_api.engines.claude.engineer import ClaudeEngineer

        bridge_mod.activate(b)
        try:
            har = tmp_path / "x.har"
            har.touch()
            with (
                patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"),
                patch("reverse_api.engines.base.MessageStore"),
            ):
                eng = ClaudeEngineer(run_id="r1", har_path=har, prompt="p", output_dir=str(tmp_path))

            class Client:
                async def receive_response(self):
                    yield AssistantMessage(content=[ToolUseBlock(id="t1", name="Bash", input={"command": "python api_client.py"})], model="m")
                    yield UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="Found 794 open positions", is_error=False)])

            asyncio.run(eng._process_streaming_response(Client()))
        finally:
            bridge_mod.activate(None)
        assert "Found 794 open positions" in plain(t)

    def test_classic_ui_ignores_user_message_results(self, tmp_path):
        from claude_agent_sdk import ToolResultBlock, UserMessage

        from reverse_api.engines.claude.engineer import ClaudeEngineer

        har = tmp_path / "x.har"
        har.touch()
        with patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"), patch("reverse_api.engines.base.MessageStore"):
            eng = ClaudeEngineer(run_id="r1", har_path=har, prompt="p", output_dir=str(tmp_path))

        class Client:
            async def receive_response(self):
                yield UserMessage(content=[ToolResultBlock(tool_use_id="t1", content="noise", is_error=False)])

        with patch.object(eng.ui, "tool_result") as tool_result:
            asyncio.run(eng._process_streaming_response(Client()))
        tool_result.assert_not_called()


class TestSmoothStreaming:
    def test_deltas_reveal_gradually_then_settle(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        sentence = "Good, the page is loaded. Now let me check the network requests to capture the API calls."
        for word in sentence.split(" "):
            ui.stream_text(word + " ")
        view.tick()
        partial = plain(t)
        assert "▍" in partial and "calls." not in partial
        ui.thinking(sentence)
        for _ in range(200):
            view.tick()
        settled = plain(t)
        assert "calls." in settled and "▍" not in settled

    def test_items_wait_behind_the_live_message(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        ui.thinking("Now let's test the script.")
        ui.tool_start("Bash", {"command": "python api_client.py"})
        assert "01  run" not in plain(t)
        view.flush_live()
        text = plain(t)
        assert text.index("test the script") < text.index("01  run")

    def test_a_second_message_during_a_reveal_follows_the_first(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        ui.thinking("First, the client works as it is.")
        ui.tool_start("Bash", {"command": "python api_client.py --limit 3"})
        ui.thinking("Second, the limit flag is in.")
        for _ in range(300):
            view.tick()
        text = plain(t)
        assert text.count("First, the client works") == 1 and text.count("Second, the limit flag") == 1
        assert text.index("First") < text.index("01  run") < text.index("Second")

    def test_partial_messages_and_thinking_only_for_the_session(self, session):
        from reverse_api.repl.ledger import stream_options

        _st, _t, _view, b = session
        assert stream_options("claude-sonnet-5-5") == {}
        bridge_mod.activate(b)
        try:
            summarized = {"type": "adaptive", "display": "summarized"}
            assert stream_options("claude-sonnet-5-5") == {"include_partial_messages": True, "thinking": summarized}
            assert stream_options("claude-haiku-4-5") == {"include_partial_messages": True}
            assert stream_options("claude-sonnet-4-5") == {"include_partial_messages": True}
            assert stream_options("claude-opus-4-6")["thinking"] == summarized
            assert stream_options("sonnet") == {"include_partial_messages": True}
        finally:
            bridge_mod.activate(None)

    def test_thinking_streams_in_the_margin_then_settles_folded(self, session):
        st, t, view, b = session
        ui = LedgerUI(b)
        note = "**Planning the capture**\n\nFirst open the board.\nThen watch the requests.\nThen find the jobs endpoint.\nLast, write the client."
        for piece in note.split(" "):
            ui.stream_thinking(piece + " ")
        for _ in range(200):
            view.tick()
        live = plain(t)
        assert "┊" in live and "Planning the capture" not in live, "while streaming the note shows its latest lines"
        assert st.verb == "thinking"
        ui.thinking_note(note)
        ui.stream_text("Opening the board now.")
        view.flush_live()
        text = plain(t)
        assert "Planning the capture" in text and "**" not in text and "+2 lines" in text
        assert text.index("Planning the capture") < text.index("Opening the board now.")
        assert st.folded

    def test_engine_forwards_text_deltas(self, tmp_path):
        from claude_agent_sdk.types import StreamEvent

        from reverse_api.engines.claude.engineer import ClaudeEngineer

        har = tmp_path / "x.har"
        har.touch()
        with (
            patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"),
            patch("reverse_api.engines.base.MessageStore"),
        ):
            eng = ClaudeEngineer(run_id="r1", har_path=har, prompt="p", output_dir=str(tmp_path))
        seen: list[str] = []
        eng.ui.stream_text = seen.append  # type: ignore[attr-defined]

        def delta(kind: str, **fields: str) -> StreamEvent:
            return StreamEvent(uuid="u", session_id="s", event={"type": "content_block_delta", "delta": {"type": kind, **fields}})

        class Client:
            async def receive_response(self):
                yield delta("text_delta", text="Hel")
                yield delta("text_delta", text="lo")
                yield delta("input_json_delta", partial_json="{")

        asyncio.run(eng._process_streaming_response(Client()))
        assert seen == ["Hel", "lo"]

    def test_engine_forwards_thinking(self, tmp_path):
        from claude_agent_sdk import AssistantMessage, ThinkingBlock
        from claude_agent_sdk.types import StreamEvent

        from reverse_api.engines.claude.engineer import ClaudeEngineer

        har = tmp_path / "x.har"
        har.touch()
        with (
            patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"),
            patch("reverse_api.engines.base.MessageStore"),
        ):
            eng = ClaudeEngineer(run_id="r1", har_path=har, prompt="p", output_dir=str(tmp_path))
        deltas: list[str] = []
        notes: list[str] = []
        eng.ui.stream_thinking = deltas.append  # type: ignore[attr-defined]
        eng.ui.thinking_note = notes.append  # type: ignore[attr-defined]

        class Client:
            async def receive_response(self):
                delta = {"type": "thinking_delta", "thinking": "Plan"}
                yield StreamEvent(uuid="u", session_id="s", event={"type": "content_block_delta", "delta": delta})
                yield AssistantMessage(content=[ThinkingBlock(thinking="Plan it", signature="sig")], model="claude-sonnet-5-5")

        asyncio.run(eng._process_streaming_response(Client()))
        assert deltas == ["Plan"] and notes == ["Plan it"]


class TestTerminalSafe:
    def test_flags_and_joiners_are_dropped(self):
        assert terminal_safe("🇨🇭 Switzerland · 🇩🇪 Germany") == "Switzerland · Germany"
        assert terminal_safe("ok ✔\ufe0f done 👍🏽") == "ok ✔ done 👍"
        assert terminal_safe("plain text, café") == "plain text, café"

    @pytest.mark.parametrize("separator", ["\n", "\r\n", "\t", "\u2028"])
    def test_flag_removal_keeps_structural_whitespace(self, separator):
        assert terminal_safe(f"A🇳🇿{separator}B") == f"A{separator}B"

    def test_flags_keep_multiline_session_text_on_separate_rows(self, session):
        _st, transcript, view, bridge = session
        view.user("country: NZ 🇳🇿\ncity: Auckland")
        LedgerUI(bridge).thinking_note("Check country 🇳🇿\nCheck city")
        view.flush_live()
        lines = plain(transcript).splitlines()
        assert any("country: NZ" in line and "city: Auckland" not in line for line in lines)
        assert any("Check country" in line and "Check city" not in line for line in lines)
        assert any("city: Auckland" in line for line in lines)
        assert any("Check city" in line for line in lines)

    def test_flags_keep_fenced_code_lines_separate(self):
        from reverse_api.repl.opening import AgentMarkdown

        markdown = AgentMarkdown('```python\n# country 🇳🇿\nprint("Auckland")\n```', links=False)
        fence = next(token for token in markdown.parsed if token.type == "fence")
        assert fence.content == '# country \nprint("Auckland")\n'
        buf = io.StringIO()
        Console(file=buf, width=60, color_system=None).print(markdown)
        assert not any("# country" in line and 'print("Auckland")' in line for line in buf.getvalue().splitlines())

    def test_agent_messages_and_receipts_are_cleaned(self, session):
        _st, t, view, b = session
        ui = LedgerUI(b)
        ui.tool_start("Bash", {"command": "python api_client.py"})
        ui.tool_result("Bash", output="🇨🇭 Zürich: 12 jobs")
        ui.thinking("Found jobs in 🇨🇭 and 🇩🇪.")
        view.flush_live()
        assert "\U0001f1e8" not in plain(t) and "Zürich: 12 jobs" in plain(t)


class TestCommands:
    def test_commands_are_echoed(self, app_session):
        session, _history = app_session
        session.run_command("/help")
        assert "› /help" in plain(session.transcript)

    def test_quit_and_commands_are_aliases(self, app_session, monkeypatch):
        session, _history = app_session
        quits = []
        monkeypatch.setattr(session, "quit", lambda: quits.append(True))
        session.run_command("/quit")
        assert quits == [True]
        session.run_command("/commands")
        assert "› /help" in plain(session.transcript) and "unknown command" not in plain(session.transcript)

    def test_help_says_what_rae_does_and_lists_modes_commands_and_keys(self, app_session):
        from reverse_api.repl.menus import COMMANDS, MODES
        from reverse_api.repl.screen import KEYS

        session, _history = app_session
        session.run_command("/help")
        text = plain(session.transcript)
        assert "turns a website into an API client" in text and "reverseapi.dev/docs" in text
        for name in [*MODES, *COMMANDS, *(key for key, _ in KEYS)]:
            assert name in text, name
        assert "/messages" not in text

    def test_messages_is_gone(self, app_session):
        session, _history = app_session
        session.run_command("/messages abc123")
        assert "unknown command /messages" in plain(session.transcript)
        session.buf.text = "/me"
        assert session.menus.palette_items() == []

    def test_lists_go_around_from_either_end(self, app_session):
        from reverse_api.repl.menus import around

        session, _history = app_session
        session.menus.open_picker("choose a mode", [("a", "a", ""), ("b", "b", ""), ("c", "c", "")], "c", lambda value: None)
        session.menus.move_in_picker(1)
        assert session.st.picker.index == 0
        session.menus.move_in_picker(-1)
        assert session.st.picker.index == 2
        assert around(-1, 4) == 3 and around(4, 4) == 0 and around(3, 0) == 0

    def test_a_blank_line_parts_the_conversation_from_the_bar(self, app_session):
        session, _history = app_session
        def last_rows() -> list[str]:
            shown = "".join(text for _, text, *_ in session.screen.transcript_view(MagicMock(render_info=None)))
            return [row.rstrip() for row in shown.split("\n")][-3:]

        session.view.notice("the last line")
        assert last_rows()[1:] == ["   the last line", ""]
        session.view.out("")
        assert last_rows() == ["", "   the last line", ""], "a line already blank is not doubled"

    def test_the_menu_finds_commands_by_alias(self, app_session):
        session, _history = app_session
        session.buf.text = "/qu"
        assert [c for c, _ in session.menus.palette_items()] == ["/exit"]
        session.buf.text = "/c"
        assert {c for c, _ in session.menus.palette_items()} == {"/new", "/help"}

    def test_an_exact_command_wins_over_longer_ones(self, app_session):
        session, _history = app_session
        session.buf.text = "/mode"
        assert session.menus.palette_items()[0][0] == "/mode"
        assert {c for c, _ in session.menus.palette_items()} == {"/mode", "/model"}

    def test_pickers_echo_once_something_is_picked(self, app_session):
        session, history = app_session
        session.run_command("/model")
        assert "/model" not in plain(session.transcript)
        history.get_history.return_value = [{"run_id": "abc123", "prompt": "p", "timestamp": "2026-10-25T15:47:18"}]
        history.get_run.return_value = history.get_history.return_value[0]
        session.run_command("/history")
        assert "/history" not in plain(session.transcript)
        pick(session.st, "abc123")
        assert "› /history abc123" in plain(session.transcript)

    def test_clear_forgets_the_run_id(self, app_session):
        session, _history = app_session
        session.st.run_id = "abc123"
        session.run_command("/new")
        assert session.st.run_id is None

    def test_clear_starts_over_with_no_usage(self, app_session):
        session, _history = app_session
        st = session.st
        session.view.user("all jobs on example.com")
        st.cost, st.tokens, st.step, st.folded, st.last_client = 1.25, 9000, 4, True, Path("api_client.py")
        session.run_command("/clear")
        assert session.transcript.items == []
        assert (st.cost, st.tokens, st.step, st.folded, st.last_client) == (0.0, 0, 0, False, None)
        assert "$" not in "".join(text for _, text in session.view.bar.status())

    def test_clear_ends_a_waiting_run_and_waits_for_a_running_one(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        st = session.st
        st.waiting = True
        session.run_command("/clear")
        assert session.bridge.follow_ups.get_nowait() is None
        session.finish({})
        st.running = True
        session.view.user("keep me")
        session.run_command("/clear")
        assert "keep me" in plain(session.transcript) and "a run is in progress" in plain(session.transcript)

    def test_history_shows_a_run_and_offers_actions(self, app_session, tmp_path):
        session, history = app_session
        client = tmp_path / "api_client.py"
        client.write_text("x = 1\n", encoding="utf-8")
        run = {
            "run_id": "abc123def456",
            "prompt": "all open jobs on jobs.ashbyhq.com/openai",
            "timestamp": "2026-10-25T15:47:18.5",
            "model": "claude-sonnet-5-5",
            "mode": "chrome-mcp",
            "usage": {"estimated_cost_usd": 0.42, "input_tokens": 9000, "output_tokens": 1000},
            "paths": {"script_path": str(client)},
        }
        history.get_history.return_value = [run]
        history.get_run.return_value = run
        session.run_command("/history")
        assert session.st.picker is not None and session.st.picker.items[0][0] == "abc123def456"
        pick(session.st, "abc123def456")
        text = plain(session.transcript)
        assert "› /history" in text and "abc123def456" in text and "sonnet 5.5" in text
        assert "$0.42 · 10.0k tokens · api_client.py" in text
        assert [value for value, _, _ in session.st.picker.items] == ["engineer", ""]

    def test_history_with_no_runs(self, app_session):
        session, history = app_session
        history.get_history.return_value = []
        session.run_command("/history")
        assert session.st.picker is None and "no runs yet" in plain(session.transcript)

    def test_a_resumed_run_shows_the_agents_messages_whole(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "abc123", "prompt": "all jobs", "sdk_session": {"id": "s", "mode": "agent"}}
        long_message = "The jobs come from a **GraphQL** call. " + "Each page holds twenty jobs and a cursor. " * 8 + "The end."
        log = [
            {"type": "prompt", "content": "all jobs", "timestamp": "2026-10-25T15:47:18"},
            {
                "type": "tool_start",
                "content": {"name": "mcp__chrome-devtools__navigate_page", "input": {"url": "https://example.com"}},
                "timestamp": "2026-10-25T15:47:20",
            },
            {"type": "tool_result", "content": {"name": "Bash", "is_error": True, "output": "Traceback"}, "timestamp": "2026-10-25T15:47:21"},
            {"type": "thinking", "content": long_message, "timestamp": "2026-10-25T15:47:22"},
        ]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work"):
            store.return_value.load.return_value = log
            session.run_command("/resume abc123")
        text = plain(session.transcript)
        assert "› all jobs" in text and "01  navigate  https://example.com" in text and "Traceback" in text
        assert "GraphQL" in text and "**" not in text and "The end." in text, "the agent's message is shown whole"
        assert "+" not in text.split("The end.")[1], "nothing is folded away"

    def test_an_older_log_without_tool_results_still_ends_on_its_client_card(self, app_session, tmp_path):
        session, history = app_session
        client = tmp_path / "api_client.py"
        client.write_text("import requests\n")
        history.get_run.return_value = {
            "run_id": "a1",
            "prompt": "quotes",
            "usage": {"estimated_cost_usd": 0.23},
            "sdk_session": {"id": "s", "mode": "agent"},
        }
        verify = {"name": "mcp__verification__report_client_verified", "input": {"summary": "ok"}}
        log = [
            {"type": "prompt", "content": "quotes", "timestamp": "2026-11-01T19:14:19"},
            {"type": "tool_start", "content": verify, "timestamp": "2026-11-01T19:17:20"},
            {"type": "result", "content": {"script_path": str(client)}, "timestamp": "2026-11-01T19:17:26"},
        ]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work"):
            store.return_value.load.return_value = log
            session.run_command("/resume a1")
        assert "api_client.py ready" in plain(session.transcript)
        assert not session.bridge.verified


@pytest.fixture
def settings_session(monkeypatch):
    from reverse_api.repl.app import Session

    config = context.config_manager
    config.update({"sdk": "claude", "claude_code_model": "claude-sonnet-5-5"})
    monkeypatch.setattr(context, "session_manager", MagicMock())
    session = Session()
    session.app = MagicMock()
    monkeypatch.setattr(session, "call_soon", lambda fn: fn())
    return session, config


class TestSettings:
    def test_settings_open_in_the_session_with_each_value(self, settings_session):
        session, _config = settings_session
        session.run_command("/settings")
        p = session.st.picker
        assert p is not None and p.title.startswith("settings")
        assert ("sdk", "sdk", "claude") in p.items and ("real_time_sync", "real-time sync", "on") in p.items
        assert ("claude_code_model", "claude model", "sonnet 5.5") in p.items
        session.app.exit.assert_not_called()  # the session stays on screen

    def test_a_choice_changes_in_place_and_comes_back_to_the_list(self, settings_session):
        session, config = settings_session
        session.run_command("/settings")
        pick(session.st, "sdk")
        assert [v for v, _, _ in session.st.picker.items] == ["claude", "codex", "copilot", "cursor", "opencode", "hermes", "agy", "antigravity"]
        pick(session.st, "opencode")
        assert config.get("sdk") == "opencode" and session.st.sdk == "opencode"
        assert "◇ sdk  claude → opencode" in plain(session.transcript)
        p = session.st.picker
        assert p.title.startswith("settings") and p.items[p.index][0] == "sdk"

    def test_a_choice_stays_in_the_session_when_the_file_cannot_be_locked(self, settings_session, config_path, monkeypatch, capsys):
        from contextlib import nullcontext

        from reverse_api.config import ConfigManager
        from reverse_api.system import processes

        session, _ = settings_session
        config_path.write_text('{"sdk": "claude"}', encoding="utf-8")
        config = ConfigManager(config_path)
        monkeypatch.setattr(context, "config_manager", config)
        session.run_command("/settings")
        pick(session.st, "sdk")
        with patch.object(processes, "held_lock", return_value=nullcontext(False)):
            pick(session.st, "codex")

        assert "kept for this session only" in capsys.readouterr().err
        assert config_path.read_text(encoding="utf-8") == '{"sdk": "claude"}'
        assert session.st.sdk == config.get("sdk") == "codex"
        assert ("sdk", "sdk", "codex") in session.st.picker.items
        assert "sdk  claude → codex" in plain(session.transcript)

        ConfigManager(config_path).set("isolated", True)
        pick(session.st, "generate_cli")
        assert session.st.sdk == "codex"
        assert config.get("isolated") is True
        saved = ConfigManager(config_path)
        assert saved.get("sdk") == "claude" and saved.get("generate_cli") is True

    def test_a_toggle_flips_at_once(self, settings_session):
        session, config = settings_session
        session.run_command("/settings")
        pick(session.st, "real_time_sync")
        assert config.get("real_time_sync") is False and "real-time sync  on → off" in plain(session.transcript)
        assert session.st.picker.title.startswith("settings")

    @pytest.mark.parametrize("failure", ["lock", "replace"])
    def test_hiding_stays_on_when_saving_fails(self, settings_session, capsys, failure):
        from contextlib import nullcontext

        from reverse_api.config import ConfigManager
        from reverse_api.privacy import run as privacy

        session, config = settings_session
        config.set("hide_credentials", False)
        session.run_command("/settings")
        lock = patch("reverse_api.system.processes.held_lock", return_value=nullcontext(False))
        replace = patch("reverse_api.config.os.replace", side_effect=PermissionError())
        with lock if failure == "lock" else replace:
            pick(session.st, "hide_credentials")
        assert "Credential hiding is on for this session only" in capsys.readouterr().err
        pick(session.st, "generate_cli")
        assert privacy.wanted(config) and not privacy.wanted(ConfigManager(config.config_path))
        assert ("hide_credentials", "hide credentials from the model", "on") in session.st.picker.items

    def test_a_failed_save_cannot_turn_hiding_off(self, settings_session, capsys):
        from contextlib import nullcontext

        from reverse_api.privacy import run as privacy

        session, config = settings_session
        session.run_command("/settings")
        with patch("reverse_api.system.processes.held_lock", return_value=nullcontext(False)):
            pick(session.st, "hide_credentials")
        assert "hide_credentials" in capsys.readouterr().err
        assert privacy.wanted(config)

    def test_hiding_the_credentials_turns_off_and_on(self, settings_session):
        session, config = settings_session
        session.run_command("/settings")
        assert ("hide_credentials", "hide credentials from the model", "on") in session.st.picker.items
        pick(session.st, "hide_credentials")
        assert config.get("hide_credentials") is False
        pick(session.st, "hide_credentials")
        assert config.get("hide_credentials") is True
        config.set("hide_credentials", "no")  # only false shows them, so the list says on
        pick(session.st, "hide_credentials")
        assert config.get("hide_credentials") is False

    @pytest.mark.parametrize("saved", [True, False])
    def test_show_credentials_holds_until_the_setting_is_changed(self, settings_session, monkeypatch, saved):
        from reverse_api.privacy import run as privacy

        session, config = settings_session
        monkeypatch.setattr(privacy, "_shown", False)
        config.set("hide_credentials", saved)
        cli_start.choose_credentials(True)
        session.run_command("/settings")
        assert ("hide_credentials", "hide credentials from the model", "off · --show-credentials") in session.st.picker.items
        pick(session.st, "sdk")
        pick(session.st, "codex")
        assert not privacy.wanted(config)
        pick(session.st, "hide_credentials")
        assert privacy.wanted(config) and config.get("hide_credentials") is True
        assert "hide credentials from the model  off · --show-credentials → on" in plain(session.transcript)
        pick(session.st, "hide_credentials")
        assert not privacy.wanted(config) and ("hide_credentials", "hide credentials from the model", "off") in session.st.picker.items

    def test_enter_on_an_empty_bar_keeps_a_custom_model(self, settings_session):
        session, config = settings_session
        config.set("cursor_model", "my-cursor-model")
        session.run_command("/settings")
        pick(session.st, "cursor_model")
        p = session.st.picker
        assert p.items[p.index][0] == "my-cursor-model"
        session.menus.choose()
        assert config.get("cursor_model") == "my-cursor-model"

    def test_typing_a_filter_highlights_the_first_match(self, settings_session):
        session, _config = settings_session
        session.run_command("/settings")
        session.st.picker.index = 3
        session.buf.text = "out"
        p = session.st.picker
        assert session.menus.picker_items(p)[p.index][0] == "output_language"

    def test_a_typed_value_is_saved(self, settings_session):
        session, config = settings_session
        session.run_command("/settings")
        pick(session.st, "copilot_model")
        assert session.st.picker.typed and session.st.picker.hint
        session.buf.text = "gpt-4.1-mini"
        session.menus.choose()
        assert config.get("copilot_model") == "gpt-4.1-mini" and session.buf.text == ""

    def test_a_file_cannot_replace_the_saved_output_folder(self, settings_session, tmp_path):
        session, config = settings_session
        config.set("output_dir", str(tmp_path))
        file = tmp_path / "file"
        file.touch()
        session.run_command("/settings")
        pick(session.st, "output_dir")
        session.buf.text = str(file)
        session.menus.choose()
        assert config.get("output_dir") == str(tmp_path)
        assert "not saved" in plain(session.transcript)

    def test_the_default_output_directory_is_none(self, settings_session):
        session, config = settings_session
        config.set("output_dir", "/data/rae")
        session.run_command("/settings")
        pick(session.st, "output_dir")
        pick(session.st, "")
        assert config.get("output_dir") is None

    def test_a_chrome_browser_url_is_typed_and_auto_connect_clears_it(self, settings_session):
        session, config = settings_session
        session.run_command("/settings")
        assert ("chrome_browser_url", "chrome browser url", "auto-connect") in session.st.picker.items
        pick(session.st, "chrome_browser_url")
        assert "DevTools address" in session.st.picker.hint
        session.buf.text = "http://127.0.0.1:9222"
        session.menus.choose()
        assert config.get("chrome_browser_url") == "http://127.0.0.1:9222"
        pick(session.st, "chrome_browser_url")
        pick(session.st, "")
        assert config.get("chrome_browser_url") is None

    def test_a_prompt_typed_as_the_chrome_browser_url_is_not_saved(self, settings_session):
        session, config = settings_session
        config.set("chrome_browser_url", "http://127.0.0.1:9222")
        session.run_command("/settings")
        pick(session.st, "chrome_browser_url")
        session.buf.text = "Capture this site: https://example.com/"
        session.menus.choose()
        assert config.get("chrome_browser_url") == "http://127.0.0.1:9222"
        assert "not saved" in plain(session.transcript)
        assert session.st.picker.title.startswith("settings")

    def test_esc_in_a_choice_goes_back_to_the_list(self, settings_session):
        session, config = settings_session
        session.run_command("/settings")
        pick(session.st, "output_language")
        pick(session.st, None)
        assert config.get("output_language") == "python" and session.st.picker.title.startswith("settings")

    def test_opencode_models_open_on_the_configured_one(self, settings_session):
        session, config = settings_session
        config.update({"opencode_provider": "google", "opencode_model": "z-current"})
        catalog = {
            "default": {"google": "a-default"},
            "providers": [
                {
                    "id": "google",
                    "models": {
                        "a-default": {"status": "active", "capabilities": {"toolcall": True}},
                        "z-current": {"status": "active", "capabilities": {"toolcall": True}},
                    },
                }
            ],
        }
        session.preferences.pick_opencode_model(catalog, "google")
        p = session.st.picker
        assert p.items[p.index][0] == "z-current", "enter keeps the model that is set"

    def test_opencode_models_come_from_its_server_and_can_be_searched(self, settings_session, monkeypatch):
        from reverse_api.repl import app

        session, config = settings_session

        class Inline:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        catalog = {
            "default": {"google": "gemini-3-flash"},
            "providers": [
                {"id": "opencode", "name": "OpenCode Zen", "models": {"big-pickle": {"status": "active", "capabilities": {"toolcall": True}}}},
                {
                    "id": "google",
                    "name": "Google",
                    "models": {
                        "gemini-3-flash": {"status": "active", "capabilities": {"toolcall": True}},
                        "gemini-3-pro": {"status": "active", "capabilities": {"toolcall": True}},
                    },
                },
            ],
        }
        monkeypatch.setattr(app.threading, "Thread", Inline)
        monkeypatch.setattr(model_choices, "load_opencode_catalog", AsyncMock(return_value=catalog))
        session.run_command("/settings")
        pick(session.st, "opencode")
        p = session.st.picker
        assert p.search and [v for v, _, _ in p.items] == ["opencode", "google", "ollama"]
        session.buf.text = "goo"
        assert [v for v, _, _ in session.menus.picker_items(p)] == ["google"]
        session.menus.choose()
        assert session.buf.text == "" and [v for v, _, _ in session.st.picker.items] == ["gemini-3-flash", "gemini-3-pro"]
        pick(session.st, "gemini-3-pro")
        assert (config.get("opencode_provider"), config.get("opencode_model")) == ("google", "gemini-3-pro")
        assert "opencode provider / model  opencode / big-pickle → google / gemini-3-pro" in plain(session.transcript)
        assert session.st.picker.title.startswith("settings")

    def test_a_remote_servers_ollama_models_come_from_its_catalog(self, settings_session, monkeypatch):
        from unittest.mock import AsyncMock

        from reverse_api.repl import app

        session, config = settings_session

        class Inline:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        catalog = {
            "default": {},
            "providers": [{"id": "ollama", "name": "Ollama", "models": {"qwen3:32b": {"status": "active", "capabilities": {"tools": True}}}}],
        }
        monkeypatch.setenv("OPENCODE_BASE_URL", "https://gpu.example")
        monkeypatch.setattr(app.threading, "Thread", Inline)
        monkeypatch.setattr(model_choices, "load_opencode_catalog", AsyncMock(return_value=catalog))
        monkeypatch.setattr("reverse_api.engines.ollama.runtime.ensure_ollama_models", AsyncMock(side_effect=AssertionError("looked here")))
        session.run_command("/settings")
        pick(session.st, "opencode")
        assert [v for v, _, _ in session.st.picker.items] == ["ollama"]  # this machine's models are not the server's
        pick(session.st, "ollama")
        assert [v for v, _, _ in session.st.picker.items] == ["qwen3:32b"]
        pick(session.st, "qwen3:32b")
        assert (config.get("opencode_provider"), config.get("opencode_model")) == ("ollama", "qwen3:32b")

    def test_typing_while_opencode_loads_is_no_prompt_and_esc_gives_up_on_it(self, settings_session, monkeypatch):
        from reverse_api.repl import app

        session, _config = settings_session
        loads = []

        class Later:
            def __init__(self, target, **kwargs):
                loads.append(target)

            def start(self):
                pass

        monkeypatch.setattr(app.threading, "Thread", Later)
        monkeypatch.setattr(model_choices, "load_opencode_catalog", AsyncMock(return_value={"providers": []}))
        session.run_command("/settings")
        pick(session.st, "opencode")
        loading = session.st.picker
        assert loading.items == [("", "loading…", "")]
        session.buf.text = "open"
        session.menus.choose()
        assert session.st.picker is loading and not session.st.running
        pick(session.st, None)
        loads[0]()  # the catalog arrives after esc
        assert session.st.picker.title.startswith("settings")

    @pytest.fixture
    def inline_threads(self, monkeypatch):
        from reverse_api.repl import app

        class Inline:
            def __init__(self, target, **kwargs):
                self.target = target

            def start(self):
                self.target()

        monkeypatch.setattr(app.threading, "Thread", Inline)

    def test_a_password_protected_opencode_says_which_variable_to_set(self, settings_session, inline_threads, monkeypatch):
        from reverse_api.engines.opencode.server import _auth_message
        from reverse_api.engines.opencode.settings import OpenCodeAuthError

        session, _config = settings_session
        denied = OpenCodeAuthError(_auth_message("http://127.0.0.1:4096"))
        monkeypatch.setattr(model_choices, "load_opencode_catalog", AsyncMock(side_effect=denied))
        session.run_command("/settings")
        pick(session.st, "opencode")
        assert "OPENCODE_PASSWORD" in plain(session.transcript)
        assert session.st.picker.title.startswith("settings")

    CODEX_MODELS = [
        CodexModel("gpt-6.1-sol", "GPT-6.1-Sol", True, "medium", (("low", "quick"), ("medium", "balanced"), ("ultra", "longest"))),
        CodexModel("gpt-6-astra", "GPT-6-Astra", False, "high", (("high", "deep"),)),
    ]

    def test_codex_models_come_from_the_account_with_its_default_first(self, settings_session, inline_threads, monkeypatch):
        session, config = settings_session
        loaded = AsyncMock(return_value=self.CODEX_MODELS)
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", loaded)
        config.set("codex_home", "/mine")
        session.run_command("/settings")
        pick(session.st, "codex_model")
        loaded.assert_awaited_once_with("/mine")
        assert session.st.picker.items == [
            ("", "default", "GPT-6.1-Sol"),
            ("gpt-6.1-sol", "gpt-6.1-sol", "GPT-6.1-Sol"),
            ("gpt-6-astra", "gpt-6-astra", "GPT-6-Astra"),
        ]
        pick(session.st, "gpt-6-astra")
        assert config.get("codex_model") == "gpt-6-astra" and "codex model  default → gpt-6-astra" in plain(session.transcript)
        assert session.st.picker.title.startswith("settings")
        pick(session.st, "codex_model")
        pick(session.st, "")
        assert config.get("codex_model") is None, "the default follows the account rather than a saved model"

    def test_a_saved_codex_model_the_account_lost_stays_selectable(self, settings_session, inline_threads, monkeypatch):
        session, config = settings_session
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(return_value=self.CODEX_MODELS))
        config.set("codex_model", "gpt-5.5-old")
        session.run_command("/settings")
        pick(session.st, "codex_model")
        p = session.st.picker
        assert p.items[1] == ("gpt-5.5-old", "gpt-5.5-old", "current") and p.items[p.index][0] == "gpt-5.5-old"

    def test_codex_models_that_fail_to_load_say_why(self, settings_session, inline_threads, monkeypatch):
        session, config = settings_session
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(side_effect=RuntimeError("Codex SDK not installed")))
        session.run_command("/settings")
        pick(session.st, "codex_model")
        assert "could not load codex models: Codex SDK not installed" in plain(session.transcript)
        p = session.st.picker
        assert p.title.startswith("settings") and p.items[p.index][0] == "codex_model"

    def test_esc_while_codex_loads_goes_back_to_its_setting(self, settings_session, monkeypatch):
        from reverse_api.repl import app

        session, _config = settings_session
        loads = []

        class Later:
            def __init__(self, target, **kwargs):
                loads.append(target)

            def start(self):
                pass

        monkeypatch.setattr(app.threading, "Thread", Later)
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(return_value=self.CODEX_MODELS))
        session.run_command("/settings")
        pick(session.st, "codex_model")
        assert session.st.picker.items == [("", "loading…", "")]
        pick(session.st, None)
        p = session.st.picker
        assert p.title.startswith("settings") and p.items[p.index][0] == "codex_model"
        loads[0]()  # the models arrive after esc
        assert session.st.picker.title.startswith("settings")

    @pytest.mark.parametrize(
        "model,levels",
        [("claude-opus-5-5", ["low", "medium", "high", "xhigh", "max"]), ("claude-sonnet-4-6", ["low", "medium", "high", "max"])],
    )
    def test_effort_offers_only_what_the_claude_model_takes(self, settings_session, model, levels):
        session, config = settings_session
        session.st.sdk, session.st.model, session.st.effort = "claude", model, "high"
        session.run_command("/effort")
        assert [value for value, *_ in session.st.picker.items] == levels
        session.menus.cycle_effort()
        assert config.get("claude_effort") == levels[levels.index("high") + 1]

    def test_a_model_without_the_chosen_effort_gets_one_it_takes(self, settings_session):
        session, config = settings_session
        session.st.sdk, session.st.model, session.st.effort = "claude", "claude-opus-5-5", "xhigh"
        session.menus.set_model("claude-opus-5")
        assert session.st.effort == "xhigh"
        session.menus.set_model("claude-opus-4-6")
        assert session.st.effort == config.get("claude_effort") == "high"
        config.update({"claude_code_model": "claude-opus-5-5", "claude_effort": "xhigh"})
        session.preferences.save_setting("claude_code_model", "claude-opus-4-6")
        assert session.st.effort == config.get("claude_effort") == "high"
        config.set("claude_effort", "xhigh")
        session.preferences.save_setting("generate_cli", not config.get("generate_cli"))
        assert config.get("claude_effort") == "xhigh"
        session.preferences.save_setting("sdk", "codex")
        assert config.get("claude_effort") == "xhigh"
        session.preferences.save_setting("sdk", "claude")
        assert config.get("claude_effort") == "high"

    def test_effort_that_fails_to_load_says_why_and_closes(self, settings_session, inline_threads, monkeypatch):
        session, config = settings_session
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(side_effect=RuntimeError("not signed in")))
        config.set("sdk", "codex")
        session.preferences.reload_settings()
        session.run_command("/effort")
        assert "could not load codex models: not signed in" in plain(session.transcript)
        assert session.st.picker is None, "no list left loading, with no settings to go back to"

    def test_effort_lists_what_the_codex_model_offers(self, settings_session, inline_threads, monkeypatch):
        session, config = settings_session
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(return_value=self.CODEX_MODELS))
        config.set("sdk", "codex")
        session.preferences.reload_settings()
        session.run_command("/effort")
        p = session.st.picker
        assert p.title == "how hard gpt-6.1-sol thinks", "no codex_model: the account's default model"
        assert p.items == [("", "default", "medium"), ("low", "low", "quick"), ("medium", "medium", "balanced"), ("ultra", "ultra", "longest")]
        pick(session.st, "ultra")
        assert config.get("codex_effort") == "ultra" and session.st.codex_effort == "ultra"
        assert "codex effort  default → ultra" in plain(session.transcript)
        assert session.st.picker is None, "/effort goes back to the conversation"

    def test_effort_from_settings_goes_back_to_settings(self, settings_session, inline_threads, monkeypatch):
        session, config = settings_session
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(return_value=self.CODEX_MODELS))
        config.update({"codex_model": "gpt-6-astra", "codex_effort": "high"})
        session.run_command("/settings")
        pick(session.st, "codex_effort")
        assert [v for v, _, _ in session.st.picker.items] == ["", "high"] and session.st.picker.index == 1
        pick(session.st, "")
        assert config.get("codex_effort") is None
        p = session.st.picker
        assert p.title.startswith("settings") and p.items[p.index][0] == "codex_effort"

    def test_a_new_codex_model_drops_an_effort_it_does_not_offer(self, settings_session, inline_threads, monkeypatch):
        session, config = settings_session
        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(return_value=self.CODEX_MODELS))
        config.set("codex_effort", "ultra")
        session.run_command("/settings")
        pick(session.st, "codex_model")
        pick(session.st, "gpt-6-astra")
        assert config.get("codex_model") == "gpt-6-astra" and config.get("codex_effort") is None
        assert "gpt-6-astra offers no ultra" in plain(session.transcript)

    def test_a_codex_model_change_only_resets_the_effort_for_this_session(self, settings_session, inline_threads, monkeypatch):
        import json

        from reverse_api.engines import effort

        monkeypatch.setattr("reverse_api.engines.codex.engineer.codex_models", AsyncMock(return_value=self.CODEX_MODELS))
        session, cfg = settings_session
        cfg.update({"sdk": "codex", "codex_effort": "high"})
        effort.choose("codex", "ultra")
        session.preferences.reload_settings()
        session.run_command("/settings")
        pick(session.st, "codex_model")
        pick(session.st, "gpt-6-astra")
        assert session.st.codex_effort is None and cfg.get("codex_effort") is None
        assert json.loads(cfg.config_path.read_text())["codex_effort"] == "high"
        pick(session.st, "codex_effort")
        pick(session.st, "")
        assert json.loads(cfg.config_path.read_text())["codex_effort"] is None

    def test_a_codex_run_shows_its_effort_on_the_card(self, settings_session):
        session, config = settings_session
        config.update({"sdk": "codex", "codex_effort": "xhigh"})
        session.preferences.reload_settings()
        LedgerUI(session.bridge).header("run1", "jobs", "gpt-6.1-sol", "codex")
        assert session.st.run_effort == "xhigh"

    def test_ollama_lists_the_installed_models_that_fit(self, settings_session, inline_threads, monkeypatch):
        from reverse_api.engines.ollama.runtime import OllamaModel, OllamaStatus

        session, config = settings_session
        model = OllamaModel(name="qwen3:8b", size=5_000_000_000, capabilities=("completion", "tools"), context_length=131_072, parameter_size="8B")
        monkeypatch.setattr(model_choices, "load_opencode_catalog", AsyncMock(return_value={"providers": []}))
        installed = AsyncMock(return_value=OllamaStatus(base_url="", models=(model,)))
        monkeypatch.setattr("reverse_api.engines.ollama.runtime.ensure_ollama_models", installed)
        session.run_command("/settings")
        pick(session.st, "opencode")
        pick(session.st, "ollama")
        assert session.st.picker.items == [("qwen3:8b", "qwen3:8b", "8B · 128k context")]
        pick(session.st, "qwen3:8b")
        assert (config.get("opencode_provider"), config.get("opencode_model")) == ("ollama", "qwen3:8b")


def test_card_path_is_a_link(session, tmp_path):
    _st, t, view, _b = session
    client = tmp_path / "api_client.py"
    view.card(Path(client), 3, "python")
    handlers = [frag for line in t.lines() for frag in line if len(frag) == 3]
    assert handlers, "the client name in the card should be clickable"


def test_history_details_count_the_tokens_the_card_showed(session):
    _st, t, view, _b = session
    usage = {
        "input_tokens": 24,
        "output_tokens": 3033,
        "cache_creation_input_tokens": 14204,
        "cache_read_input_tokens": 234206,
        "estimated_cost_usd": 0.11,
    }
    view.run_details({"run_id": "c036a0e94b32", "prompt": "Top 100 games on store.steampowered.com/charts", "usage": usage})
    assert "251.5k tokens" in plain(t), "cache reads and writes count, as on the client card"


def test_usage_tokens_counts_each_sdks_cache_and_reasoning_names():
    from reverse_api.runs.usage import usage_tokens

    opencode = {"input_tokens": 100, "output_tokens": 20, "reasoning_tokens": 5, "cache_read_tokens": 1000, "cache_creation_tokens": 300}
    copilot = {"input_tokens": 100, "output_tokens": 20, "cache_read_tokens": 1000, "cache_write_tokens": 300}
    assert usage_tokens(opencode) == 1425
    assert usage_tokens(copilot) == 1420
    assert usage_tokens(None) == 0


def test_long_diff_lines_and_binary_output_stay_readable(session, monkeypatch):
    from reverse_api.repl import transcript, view

    _st, t, ledger, _b = session
    monkeypatch.setattr(view, "width", lambda: 60)
    monkeypatch.setattr(transcript, "width", lambda: 60, raising=False)
    ledger.diff("No rate limiting was observed during testing, but add delays between requests when fetching a lot.", "x = 1", "markdown")
    ledger.receipt(["200 application/json 1094", "A�,\x00 V����j�\x12H���s�"])
    lines = [line for line in plain(t).splitlines() if line.strip()]
    assert all(line.startswith(" " * 15) for line in lines), lines
    assert "(binary data)" in plain(t) and "\ufffd" not in plain(t)
    from reverse_api.repl.text import readable

    assert readable("\x1b[32mPASS\x1b[0m tests/test_api.py") == "\x1b[32mPASS\x1b[0m tests/test_api.py", "colors are text"
    ledger.diff("x" * 200, "y", "python")
    full = t.full[-1]
    assert all(not row.no_wrap for row in full.renderables), "ctrl+o keeps long diff lines whole"


def test_a_long_step_stays_on_one_line_at_any_width(session, monkeypatch):
    from reverse_api.repl import transcript, view

    _st, t, _view, b = session
    for cols in (60, 80, 140):
        monkeypatch.setattr(view, "width", lambda cols=cols: cols)
        monkeypatch.setattr(transcript, "width", lambda cols=cols: cols, raising=False)
        t.clear()
        LedgerUI(b).tool_start("Bash", {"command": "python /var/folders/bp/4wpy6h8d7s9f9btrd1sbplx40000gn/T/tmp1w10rt4r/api_client.py --limit 5"})
        lines = [line for line in plain(t).splitlines() if line.strip()]
        assert len(lines) == 1 and len(lines[0]) <= cols, (cols, lines)


@pytest.mark.parametrize("cols", [60, 80, 140])
@pytest.mark.parametrize("pattern", ["中文搜索" * 20, "find " + "中文搜索" * 18])
def test_wide_tool_step_stays_on_one_line(session, monkeypatch, cols, pattern):
    from rich.cells import cell_len

    from reverse_api.repl import transcript, view

    _st, t, _view, b = session
    monkeypatch.setattr(view, "width", lambda: cols)
    monkeypatch.setattr(transcript, "width", lambda: cols)
    LedgerUI(b).tool_start("Grep", {"pattern": pattern})
    lines = [line for line in plain(t).splitlines() if line.strip()]
    assert len(lines) == 1 and cell_len(lines[0]) <= cols, (cols, lines)
    assert "中文搜索" in lines[0] and lines[0].endswith("…")


def test_short_step_and_truncated_wide_step_link(session, tmp_path, monkeypatch):
    from rich.cells import cell_len

    from reverse_api.repl import transcript, view

    _st, t, ledger, b = session
    monkeypatch.setattr(view, "width", lambda: 60)
    monkeypatch.setattr(transcript, "width", lambda: 60)
    LedgerUI(b).tool_start("Grep", {"pattern": "中文搜索"})
    assert plain(t).rstrip().endswith("中文搜索")
    t.clear()
    opened = []
    t.on_link = opened.append
    path = tmp_path / ("中文文件" * 15 + ".py")
    ledger.step("read", path.name, "read", path=path)
    rows = [line for line in plain(t).splitlines() if line.strip()]
    assert len(rows) == 1 and cell_len(rows[0]) <= 60 and rows[0].endswith("…")
    handler = next(fragment[2] for line in t.lines() for fragment in line if len(fragment) == 3)
    handler(MagicMock(event_type=MouseEventType.MOUSE_UP))
    assert opened == [path.as_uri()]


def test_an_engineer_run_in_the_session_names_only_its_copy(session, tmp_path, monkeypatch):

    _st, t, _view, b = session
    out, har = tmp_path / "out", tmp_path / "har"
    out.mkdir()
    har.mkdir()
    (out / "api_client.py").write_text("x = 1\n")
    (har / "recording.har").write_text("{}")
    monkeypatch.chdir(tmp_path)
    history = MagicMock()
    history.get_run.return_value = {"prompt": "quotes", "paths": {"har_dir": str(har)}}
    config = MagicMock()
    config.get.side_effect = lambda key, default=None: {"real_time_sync": False}.get(key, default)
    printed = io.StringIO()
    monkeypatch.setattr(context, "session_manager", history)
    monkeypatch.setattr(context, "config_manager", config)
    monkeypatch.setattr(engineering, "generate_folder_name", lambda prompt, **_: "quotes")
    monkeypatch.setattr(engineering, "console", Console(file=printed))
    monkeypatch.setattr(bridge_mod, "_bridge", b)
    with patch("reverse_api.engines.runner.run_reverse_engineering", return_value={"script_path": str(out / "api_client.py"), "usage": {}}):
        cli_runs.run_engineer("a1")
    assert printed.getvalue() == "", "the classic end-of-run lines stay out of the session"
    joined = "".join(line.strip() for line in plain(t).splitlines())
    assert joined.startswith("copied to") and joined.endswith(str(Path("scripts") / "quotes"))
    assert (tmp_path / "scripts" / "quotes" / "api_client.py").exists()


def test_a_long_workspace_path_wraps_under_itself(session, monkeypatch):
    from reverse_api.repl import transcript, view

    _st, t, ledger, _b = session
    monkeypatch.setattr(view, "width", lambda: 60)
    monkeypatch.setattr(transcript, "width", lambda: 60, raising=False)
    ledger.workspace(Path("/Users/someone/projects/a-rather-long-folder-name/.reverse-api/runs/scripts/abc123def456"), None)
    lines = [line for line in plain(t).splitlines() if line.strip()]
    assert len(lines) > 1 and all(line.startswith(" " * 20) for line in lines[1:]), lines


def test_long_errors_notices_and_prompts_wrap_under_their_own_text(session, monkeypatch):
    from reverse_api.repl import transcript, view

    _st, t, ledger, _b = session
    monkeypatch.setattr(view, "width", lambda: 60)
    monkeypatch.setattr(transcript, "width", lambda: 60, raising=False)
    words = "Claude Code no longer has this run's conversation on this machine · start a new run"
    for show, indent in ((ledger.error, 5), (ledger.notice, 3), (ledger.user, 3)):
        t.clear()
        show(words)
        lines = [line for line in plain(t).splitlines() if line.strip()]
        assert len(lines) > 1 and all(line.startswith(" " * indent) for line in lines[1:]), lines


class Loop:
    """Runs call_soon_threadsafe callbacks at once, standing in for the app's loop."""

    def call_soon_threadsafe(self, fn):
        fn()


async def announce(session, run_id):
    session.bridge.ui().header(run_id, "jobs")


async def open_past(session):
    session.bridge.ui().header("a1", "jobs")
    await asyncio.sleep(0)
    return await session.bridge.follow_up()


def from_the_run(fn, *args, **kwargs):
    """Calls it as a run does, from a thread that is not the app's."""
    done: Future = Future()

    def call():
        try:
            done.set_result(fn(*args, **kwargs))
        except BaseException as exc:  # noqa: BLE001
            done.set_exception(exc)

    threading.Thread(target=call, daemon=True).start()
    return done.result(5)


class TestRunLifecycle:
    def test_ending_a_waiting_run_stays_busy_until_it_wraps_up(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        st = session.st
        st.waiting = True
        session.run_command("/new")
        assert session.bridge.follow_ups.get_nowait() is None
        assert st.running and not st.waiting and st.verb == "wrapping up"
        with patch.object(session, "start") as start:
            session.submit("the next capture")
            assert st.queue == ["the next capture"] and not start.called
            session.finish({"script_path": "x"})
        start.assert_called_once_with("the next capture")
        assert not st.running

    @pytest.mark.parametrize("command", ["/new", "/clear"])
    def test_a_new_page_keeps_nothing_of_the_run_that_closes(self, app_session, command):
        session, _history = app_session
        session.loop = Loop()
        session.st.waiting = True
        session.view.user("all jobs on example.com")
        session.run_command(command)
        assert session.transcript.items == [], "the command itself is not on the new page"
        ui = session.bridge.ui()
        from_the_run(session.view.notice, "copied to ./scripts")
        from_the_run(ui.header, "a1", "jobs")
        from_the_run(ui.stream_text, "one last word")
        session.run_command("/help")
        shown = list(session.transcript.items)
        from_the_run(session.finish, {"error": "connection lost"})
        assert shown and session.transcript.items == shown, "what the user asked for on the new page stays, alone"
        assert not session.st.run_open and session.st.run_id is None and session.st.cost == 0
        from_the_run(session.view.notice, "the next run writes")
        assert "the next run writes" in plain(session.transcript)

    def test_opening_a_past_session_shows_no_work_until_it_is_asked_something(self, app_session):
        session, _history = app_session
        st = session.st
        st.running, st.reopening = True, True
        session.bridge.ui().header("a1", "jobs")
        assert not st.busy and "opening the conversation" in "".join(text for _, text in session.view.bar.status())
        st.queue = ["add pagination"]
        assert st.busy, "a message sent meanwhile is work"
        assert asyncio.run(session.bridge.follow_up()) == "add pagination"
        assert st.busy and not st.reopening

    def test_a_new_page_does_not_wait_for_a_past_session_to_open(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        st = session.st
        session.view.user("all jobs on example.com")
        st.running, st.reopening = True, True
        session.run_command("/new")
        assert session.transcript.items == [] and st.run_open
        assert not st.busy and "/ commands" in "".join(text for _, text in session.view.bar.status())
        session.submit("the next capture")
        assert st.busy, "the next prompt waits for the session to close"
        with pytest.raises(asyncio.CancelledError):  # its engine is stopped, whatever it was waiting for
            from_the_run(lambda: asyncio.run(announce(session, "a1")))
        assert session.bridge.stopping, "a session that starts late does not take back that it was left"
        assert asyncio.run(session.bridge.follow_up()) is None, "the closing session does not take the next run's prompt"
        with patch.object(session, "start") as start:
            session.finish({})
        start.assert_called_once_with("the next capture")
        assert session.transcript.items == []

    def test_a_message_for_a_past_session_is_not_dropped_by_a_new_page(self, app_session):
        session, _history = app_session
        session.st.running, session.st.reopening, session.st.queue = True, True, ["add pagination"]
        session.run_command("/new")
        assert "a run is in progress" in plain(session.transcript) and session.st.queue == ["add pagination"]

    def test_another_past_session_can_be_picked_while_one_opens(self, app_session):
        session, history = app_session
        session.loop = Loop()
        history.get_run.return_value = {"run_id": "b2", "prompt": "jobs", "sdk_session": {"id": "s", "mode": "agent"}}
        session.st.running, session.st.reopening, session.continuing = True, True, True
        with patch.object(session, "work") as work:
            session.run_command("/resume b2")
            work.assert_not_called()
            with pytest.raises(asyncio.CancelledError):
                from_the_run(lambda: asyncio.run(announce(session, "a1")))
            session.submit("add pagination")
            assert asyncio.run(session.bridge.follow_up()) is None
            session.finish({"error": "interrupted"})
        work.assert_called_once()
        assert "interrupted" not in plain(session.transcript)
        assert session.st.queue == ["add pagination"], "it goes to the session picked last"

    @pytest.mark.parametrize("failure", ["result", "ledger", "exception", "no result"])
    def test_a_message_queued_during_a_failed_first_turn_goes_back_to_the_bar(self, app_session, failure):
        session, _history = app_session
        session.loop = Loop()

        def first():
            if failure == "no result":
                session.bridge.ui().header("r1", "jobs")
            session.submit("add pagination")
            if failure == "exception":
                raise RuntimeError("connection lost")
            if failure == "ledger":
                session.bridge.ui().error("connection lost")
            if failure == "result":
                return {"error": "connection lost"}
            return None

        with patch.object(session, "start") as start:
            session.launch("jobs", first)
            session.worker.join(5)
        start.assert_not_called()
        assert session.buf.text == "add pagination" and not session.st.run_open
        if failure != "no result":
            assert plain(session.transcript).count("connection lost") == 1

    def test_a_message_goes_back_to_the_bar_when_its_session_does_not_open(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.st.reopening, session.continuing = True, True, True
        session.submit("add pagination")
        with patch.object(session, "start") as start:
            session.finish({"error": "not signed in"})
        start.assert_not_called()
        assert session.buf.text == "add pagination" and not session.st.run_open
        assert "back in the bar" in plain(session.transcript)

    def test_what_is_queued_for_a_past_session_that_fails_later_starts_no_run(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.st.reopening, session.continuing = True, True, True
        for text in ("first", "second", "third"):
            session.submit(text)
        assert asyncio.run(session.bridge.follow_up()) == "first"
        with patch.object(session, "start") as start:
            session.finish({"error": "no such thread"})
        start.assert_not_called()
        assert "↑ brings back: first · second · third" in plain(session.transcript) and session.buf.text == ""

    def test_a_message_typed_right_after_a_failure_goes_back_with_the_others(self, app_session):
        session, _history = app_session
        later: list = []
        session.loop = type("Later", (), {"call_soon_threadsafe": lambda self, fn: later.append(fn)})()
        session.st.running, session.continuing, session.st.queue = True, True, ["first"]
        from_the_run(session.finish, {"error": "no such thread"})
        session.submit("second")
        with patch.object(session, "start") as start:
            later[-1]()
        start.assert_not_called()
        assert "↑ brings back: first · second" in plain(session.transcript)

    @pytest.mark.parametrize("answered", [False, True])
    def test_a_message_the_agent_never_answered_goes_back_to_the_bar(self, app_session, answered):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.continuing, session.st.queue = True, True, ["add pagination"]
        assert asyncio.run(session.bridge.follow_up()) == "add pagination"
        if answered:
            session.bridge.ui().thinking("on it")
        session.bridge.ui().error("no such thread")
        session.finish(None)
        assert session.buf.text == ("" if answered else "add pagination")

    def test_what_is_queued_in_a_run_that_breaks_after_a_good_turn_starts_no_run(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.st.queue = True, ["add pagination", "then the prices"]
        assert asyncio.run(session.bridge.follow_up()) == "add pagination"
        session.bridge.ui().thinking("on it")
        session.bridge.ui().error("connection lost")
        with patch.object(session, "start") as start:
            session.finish({"script_path": "client.py"})  # the turn before had one
        start.assert_not_called()
        assert session.buf.text == "then the prices" and not session.st.run_open

    def test_a_message_given_back_does_not_land_in_a_setting(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.continuing, session.st.queue = True, True, ["add pagination"]
        session.st.picker = MagicMock(question=False)
        session.finish({"error": "no such thread"})
        assert session.buf.text == "" and "↑ brings back: add pagination" in plain(session.transcript)

    def test_the_list_of_runs_does_not_separate_messages_of_a_failed_session(self, app_session):
        session, history = app_session
        history.history, history.get_history.return_value = [], []
        later: list = []
        session.loop = type("Later", (), {"call_soon_threadsafe": lambda self, fn: later.append(fn)})()
        session.st.running, session.continuing, session.st.queue = True, True, ["first"]
        from_the_run(session.finish, {"error": "no such thread"})
        session.run_command("/history")
        session.submit("second")
        with patch.object(session, "start") as start:
            for call in later:
                call()
        start.assert_not_called()
        assert "↑ brings back: first · second" in plain(session.transcript)

    def test_ctrl_c_with_a_prompt_waiting_drops_it_before_it_quits(self, app_session):
        session, _history = app_session
        session.st.running, session.bridge.stopping, session.st.queue = True, True, ["next"]
        with patch.object(session, "quit") as leave:
            session.interrupt()
            assert session.st.queue == [] and not leave.called
            session.interrupt()
        leave.assert_called_once()

    def test_ctrl_c_before_a_message_comes_back_drops_it_first(self, app_session):
        session, _history = app_session
        session.st.running, session.bridge.stopping, session.undelivered = True, True, ["and the prices"]
        with patch.object(session, "quit") as leave:
            session.interrupt()
        assert not leave.called and session.undelivered == []

    def test_a_prompt_typed_after_esc_is_a_run_of_its_own(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.st.reopening, session.continuing = True, True, True
        session.stop()
        assert "opening the conversation" not in "".join(text for _, text in session.view.bar.status())
        session.submit("the next capture")
        with patch.object(session, "start") as start:
            session.finish({"error": "interrupted"})
        start.assert_called_once_with("the next capture")

    def test_a_message_stays_with_the_session_it_was_written_for(self, app_session):
        session, history = app_session
        session.loop = Loop()
        history.get_run.side_effect = lambda run_id: {"run_id": run_id, "prompt": "jobs", "sdk_session": {"id": "s", "mode": "agent"}}
        session.st.waiting = True
        reopened: list[str] = []
        with patch.object(session.past, "reopen", side_effect=lambda run_id, _run: reopened.append(run_id)):
            session.run_command("/resume b2")
            session.submit("for b2")
            session.run_command("/history")
            assert session.after_run is not None and session.st.queue == ["for b2"], "a list does not take its place"
            session.run_command("/resume c3")
            assert session.st.queue == [] and session.buf.text == "for b2"
            session.finish({})
        assert reopened == ["c3"]

    def test_a_prompt_typed_after_a_failure_is_not_taken_for_an_undelivered_message(self, app_session):
        session, _history = app_session
        later: list = []
        session.loop = type("Later", (), {"call_soon_threadsafe": lambda self, fn: later.append(fn)})()
        for leave in (session.stop, lambda: session.run_command("/new")):
            session.st.running, session.continuing, session.st.queue = True, True, ["for the past one"]
            from_the_run(session.finish, {"error": "no such thread"})
            leave()
            session.submit("a new one")
            with patch.object(session, "start") as start:
                while later:
                    later.pop(0)()
            start.assert_called_once_with("a new one")
            assert session.buf.text == ""

    def test_leaving_a_session_that_opens_stops_its_engine(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        bound = threading.Event()

        async def engine():
            session.bridge.bind_task()
            bound.set()
            await asyncio.sleep(30)

        session.st.running, session.st.reopening = True, True
        session.work(lambda: asyncio.run(engine()))
        assert bound.wait(5)
        session.run_command("/new")
        session.worker.join(5)
        assert not session.worker.is_alive() and not session.st.run_open

    def test_an_error_after_the_app_closed_is_still_printed(self, app_session, capsys):
        session, _history = app_session
        session.st.running = session.st.leaving = True
        from_the_run(session.bridge.ui().sync_error, "disk full")
        from_the_run(session.report, "no space left")
        assert session.transcript.items == []
        session.print_transcript()
        printed = capsys.readouterr().out
        assert "the run you left: sync error: disk full" in printed and "the run you left: no space left" in printed

    @pytest.mark.parametrize("left", [False, True])
    def test_a_history_that_was_not_saved_is_told_wherever_the_user_is(self, app_session, monkeypatch, tmp_path, capsys, left):
        from reverse_api.runs import session as sessions

        session, _history = app_session
        path = tmp_path / "saved" / "history.json"
        path.parent.mkdir()
        path.write_text("[]")
        manager = sessions.SessionManager(path)
        monkeypatch.setattr(sessions, "open", MagicMock(side_effect=PermissionError("denied")), raising=False)
        monkeypatch.setattr(bridge_mod, "_bridge", session.bridge)
        session.st.running, session.st.leaving = True, left
        from_the_run(manager.add_run, "abc123", "jobs")
        session.print_transcript()
        told = " ".join(capsys.readouterr().out.split())
        assert "history not saved" in told and "abc123" in told and ("the run you left" in told) == left

    def test_a_run_whose_message_was_lost_on_the_way_still_ends(self, app_session):
        session, _history = app_session
        ended = threading.Event()

        async def conversation():
            session.bridge.bind_task()
            await session.bridge.follow_up()

        def run():
            try:
                asyncio.run(conversation())
            finally:
                ended.set()

        session.work(run)
        while not session.st.waiting:
            threading.Event().wait(0.01)
        with patch.object(session.view, "user", side_effect=RuntimeError("the terminal went away")), pytest.raises(RuntimeError):
            session.submit("and the prices")
        session.end_worker()
        assert ended.wait(5)

    @pytest.mark.parametrize("earlier", [False, True], ids=["first error", "after another"])
    @pytest.mark.parametrize("left", [False, True])
    def test_an_error_the_page_did_not_show_is_told(self, app_session, capsys, left, earlier):
        session, _history = app_session
        session.bridge.failed = earlier
        session.st.running, session.st.leaving = True, left
        from_the_run(session.finish, {"error": "no space left on device", "error_reported": True})
        session.print_transcript()
        assert ("the run you left: no space left on device" in " ".join(capsys.readouterr().out.split())) == left

    def test_a_finished_run_closes_in_peace_when_the_user_leaves(self, app_session, monkeypatch):
        from reverse_api.repl import entry

        session, _history = app_session
        closed: list = []

        async def conversation():
            session.bridge.bind_task()
            await session.bridge.follow_up()
            await asyncio.sleep(0.3)
            closed.append(True)
            return {}

        async def used():
            session.work(lambda: asyncio.run(conversation()))
            while not session.st.waiting:
                await asyncio.sleep(0.01)
            session.quit()
            while session.st.waiting:
                await asyncio.sleep(0.01)

        monkeypatch.setattr(entry, "Session", lambda: session)
        monkeypatch.setattr(session, "run", used)
        entry.run_session()
        assert closed == [True] and "interrupted" not in plain(session.transcript)

    def test_a_run_that_waits_ends_when_the_session_breaks(self, app_session, monkeypatch, capsys):
        from reverse_api.repl import entry

        session, _history = app_session
        told: list = []

        async def broken():
            session.st.waiting = True
            session.worker = threading.Thread(target=lambda: told.append(session.bridge.follow_ups.get(timeout=5)), daemon=True)
            session.worker.start()
            raise RuntimeError("the terminal went away")

        monkeypatch.setattr(entry, "Session", lambda: session)
        monkeypatch.setattr(session, "run", broken)
        with pytest.raises(RuntimeError):
            entry.run_session()
        assert told == [None]
        assert capsys.readouterr().out == "", "a session that breaks does not print its conversation"

    def test_the_session_is_over_however_it_ends(self, app_session, monkeypatch):
        from reverse_api.repl import entry

        session, _history = app_session

        async def broken():
            bridge_mod.activate(session.bridge)
            raise RuntimeError("the terminal went away")

        monkeypatch.setattr(entry, "Session", lambda: session)
        monkeypatch.setattr(session, "run", broken)
        with pytest.raises(RuntimeError):
            entry.run_session()
        assert bridge_mod.active() is None

    def test_a_lost_capture_is_told_even_after_new(self, app_session):
        session, _history = app_session
        later: list = []
        session.loop = type("Later", (), {"call_soon_threadsafe": lambda self, fn: later.append(fn)})()
        going = threading.Event()

        def capture():
            going.wait(5)
            raise OSError("no space left")

        session.st.running = True
        session.work(capture)
        session.bridge.stopping = True
        session.run_command("/new")
        going.set()
        session.worker.join(5)
        for shown in later:
            shown()
        assert "the run you left: no space left" in plain(session.transcript)

    def test_new_forgets_the_model_of_the_run_it_leaves_at_once(self, app_session):
        session, _history = app_session
        session.st.waiting, session.st.run_model = True, "claude-opus-5-6"
        session.run_command("/new")
        session.bridge.ui().usage({"estimated_cost_usd": 3.0})
        assert session.st.run_model is None and session.st.cost == 0

    def test_messages_reach_the_agent_in_the_order_they_were_typed(self, app_session):
        session, _history = app_session
        bridge, st, given = session.bridge, session.st, []

        async def engine():
            for _ in range(3):
                given.append(await bridge.follow_up())

        run = threading.Thread(target=lambda: asyncio.run(engine()))
        run.start()
        end = time.monotonic() + 5
        while not st.waiting:
            assert time.monotonic() < end
            time.sleep(0.01)
        for text in ("first", "second", "third"):
            session.submit(text)
        run.join(5)
        assert given == ["first", "second", "third"]

    def test_esc_drops_what_was_about_to_start(self, app_session):
        session, _history = app_session
        later: list = []
        session.loop = type("Later", (), {"call_soon_threadsafe": lambda self, fn: later.append(fn)})()
        session.st.running, session.st.queue = True, ["next"]
        session.finish({})
        session.after_run = lambda: pytest.fail("esc had dropped it")
        session.stop()
        with patch.object(session, "start") as start:
            later[0]()
        start.assert_not_called()
        assert not session.st.run_open

    def test_esc_before_the_engine_starts_stops_it_as_it_does(self, app_session):
        session, _history = app_session
        session.st.running = True
        session.stop()

        async def engine():
            session.bridge.ui().header("a1", "jobs")
            await asyncio.sleep(5)

        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine())

    def test_quitting_while_a_past_session_opens_does_not_wait_for_a_message(self, app_session):
        session, _history = app_session
        session.st.running, session.st.reopening = True, True
        session.quit()
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(open_past(session))

    def test_new_drops_the_prompts_that_waited_for_a_stopped_run(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.bridge.stopping, session.st.queue = True, True, ["next"]
        session.run_command("/new")
        with patch.object(session, "start") as start:
            session.finish({})
        start.assert_not_called()

    def test_a_past_run_without_a_session_waits_for_the_one_that_opens(self, app_session):
        session, history = app_session
        session.loop = Loop()
        history.get_run.return_value = {"run_id": "old1", "prompt": "jobs", "timestamp": "2026-10-01T10:00:00"}
        session.st.running, session.st.reopening = True, True
        with patch("reverse_api.repl.past.MessageStore") as store:
            store.return_value.load.return_value = []
            session.run_command("/resume old1")
            store.assert_not_called()
            session.finish({})
            store.assert_called_once()

    def test_a_past_session_that_does_not_open_leaves_nothing_behind(self, app_session):
        session, _history = app_session
        session.st.running, session.st.reopening = True, True
        session.finish({"error": "No conversation found"})
        assert not session.st.reopening and not session.st.running

    def test_a_cut_stream_settles_when_the_run_ends(self, app_session):
        session, _history = app_session
        ui = session.bridge.ui()
        ui.stream_text("Looking at the network ")
        session.view.error("connection lost")
        assert "connection lost" not in plain(session.transcript)
        session.finish(None)
        text = plain(session.transcript)
        assert "Looking at the network" in text and "connection lost" in text

    def test_a_stopped_run_takes_its_question_with_it(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        st = session.st
        typed = session.ask_user({"question": "Which board?", "options": []})
        assert st.question is typed
        typed.cancel()
        session.ask_user({"question": "Which region?", "options": [("EU", "")]})
        assert st.picker is not None and st.picker.question
        session.finish(None)
        assert st.question is None and st.picker is None
        with patch.object(session, "start") as start:
            session.submit("all jobs on example.com")
        start.assert_called_once_with("all jobs on example.com")

    def test_typing_while_the_options_show_answers_in_ones_own_words(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        fut = session.ask_user({"question": "Which board?", "options": [("openai", ""), ("anthropic", "")]})
        session.buf.text = "ramp"
        session.menus.choose()
        assert fut.result() == "ramp" and session.buf.text == "" and session.st.picker is None
        fut = session.ask_user({"question": "Which board?", "options": [("openai", ""), ("anthropic", "")]})
        session.st.picker.index = 1
        session.menus.choose()
        assert fut.result() == "anthropic"

    def test_a_question_stopped_before_it_shows_stays_away(self, app_session):
        session, _history = app_session
        shown = []
        session.loop = type("Later", (), {"call_soon_threadsafe": lambda self, fn: shown.append(fn)})()
        fut = session.ask_user({"question": "Which board?", "options": []})
        fut.cancel()
        shown[0]()
        assert session.st.question is None

    def test_relative_tool_paths_render_without_a_link(self, session):
        _st, t, _view, b = session
        LedgerUI(b).tool_start("Read", {"file_path": "api_client.py"})
        assert "read" in plain(t) and "api_client.py" in plain(t)

    def test_windows_file_links_become_drive_and_unc_paths(self, monkeypatch, tmp_path):
        import nturl2path

        from reverse_api.repl import opening

        monkeypatch.setattr(opening.sys, "platform", "win32")
        monkeypatch.setattr(opening, "url2pathname", nturl2path.url2pathname)
        assert opening.file_path("file:///C:/Users/test/api_client.py") == "C:\\Users\\test\\api_client.py"
        assert opening.file_path("file://server/share/api_client.py") == "\\\\server\\share\\api_client.py"
        opened: list[str] = []
        monkeypatch.setattr(opening, "installed_editors", lambda: [])
        monkeypatch.setattr(opening.os, "startfile", opened.append, raising=False)
        readme = tmp_path / "README.md"
        readme.touch()
        assert opening.open_target(str(readme))
        assert opened == [str(readme.resolve())]


class TestResume:
    def _auto(self, tmp_path):
        from reverse_api.engines.claude.agent import ClaudeAutoEngineer

        with (
            patch("reverse_api.engines.agent.get_har_dir", return_value=tmp_path / "har"),
            patch("reverse_api.engines.base.get_scripts_dir", return_value=tmp_path / "scripts"),
            patch("reverse_api.engines.base.MessageStore"),
        ):
            return ClaudeAutoEngineer(run_id="r1", prompt="jobs", model="claude-sonnet-5-5", output_dir=str(tmp_path))

    @staticmethod
    def _result(session: str, cost: float):
        from claude_agent_sdk import ResultMessage

        return ResultMessage(
            subtype="success",
            duration_ms=0,
            duration_api_ms=0,
            is_error=False,
            num_turns=1,
            session_id=session,
            total_cost_usd=cost,
            usage={"input_tokens": 10, "output_tokens": 2},
        )

    def test_the_engine_reports_its_session_once(self, tmp_path):
        from claude_agent_sdk import SystemMessage

        eng = self._auto(tmp_path)
        seen: list[str] = []
        eng.on_session = seen.append
        result = self._result("s-1", 0.4)

        class Client:
            async def receive_response(self):
                yield SystemMessage(subtype="init", data={"session_id": "s-1"})
                yield result

        out = asyncio.run(eng._process_streaming_response(Client()))
        assert seen == ["s-1"] and eng.sdk_session_id == "s-1"
        assert out is not None and out["usage"]["estimated_cost_usd"] == pytest.approx(0.4)

    def test_a_resumed_run_reopens_the_session_and_starts_from_the_next_message(self, tmp_path):
        eng = self._auto(tmp_path)
        eng.resume_session, eng.cost_before = "s-1", 1.0
        replies = iter(["now add pagination", None])
        eng._prompt_follow_up = AsyncMock(side_effect=lambda: next(replies))  # type: ignore[method-assign]
        queries: list[str] = []
        result = self._result("s-1", 1.25)

        class Client:
            def __init__(self, options):
                self.options = options

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def query(self, text):
                queries.append(text)

            async def receive_response(self):
                yield result

        made: list[Client] = []

        def make(options):
            made.append(Client(options))
            return made[-1]

        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient", side_effect=make):
            out = asyncio.run(eng.analyze_and_generate())
        assert made[0].options.resume == "s-1"
        assert [q.split("\n\n(Temporary")[0] for q in queries] == ["now add pagination"], "the run's brief is not sent again"
        assert out is not None and out["usage"]["estimated_cost_usd"] == pytest.approx(0.25), "only this stretch's cost"

    def test_ending_a_resumed_run_before_a_message_is_not_an_error(self, tmp_path):
        eng = self._auto(tmp_path)
        eng.resume_session = "s-1"
        eng._prompt_follow_up = AsyncMock(return_value=None)  # type: ignore[method-assign]
        client = MagicMock()
        client.return_value.__aenter__ = AsyncMock(return_value=client.return_value)
        client.return_value.__aexit__ = AsyncMock(return_value=False)
        client.return_value.query = AsyncMock()
        with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient", client):
            assert asyncio.run(eng.analyze_and_generate()) == {}
        client.return_value.query.assert_not_called()

    def test_resume_run_picks_the_engine_from_the_saved_session(self, monkeypatch):

        agent = {
            "run_id": "a1",
            "prompt": "jobs",
            "mode": "chrome-mcp",
            "model": "claude-sonnet-4-6",
            "sdk_session": {"id": "s-a", "mode": "agent", "model": "claude-opus-5-5", "output_dir": "/custom"},
        }
        engineer_run = {
            "run_id": "e1",
            "prompt": "cars",
            "mode": "manual",
            "model": None,
            "sdk_session": {"id": "s-e", "mode": "engineer", "output_dir": "/runs"},
        }
        runs = {"a1": agent, "e1": engineer_run, "old": {"run_id": "old", "prompt": "x", "mode": "auto"}}
        history = MagicMock()
        history.get_run.side_effect = runs.get
        config = MagicMock()
        config.get.side_effect = lambda key, default=None: default
        monkeypatch.setattr(context, "session_manager", history)
        monkeypatch.setattr(context, "config_manager", config)
        with patch.object(cli_runs, "run_auto_capture") as auto, patch.object(cli_runs, "run_engineer") as engineer:
            cli_runs.resume_run("a1")
            cli_runs.resume_run("e1")
            assert cli_runs.resume_run("old") is None
        auto.assert_called_once_with(
            prompt="jobs", url=None, model="claude-opus-5-5", output_dir="/custom", agent_provider="chrome-mcp", headless=False, resume=agent,
            max_cost=None,
        )
        engineer.assert_called_once_with("e1", model=None, output_dir="/runs", resume=engineer_run, max_cost=None)

    def test_run_totals_add_up_across_a_resume(self):
        from reverse_api.runs.usage import run_totals as _run_totals

        before = {"input_tokens": 100, "output_tokens": 10, "estimated_cost_usd": 1.0, "service_tier": "standard"}
        now = {"input_tokens": 50, "output_tokens": 5, "estimated_cost_usd": 0.25}
        totals = {"input_tokens": 150, "output_tokens": 15, "estimated_cost_usd": 1.25, "service_tier": "standard"}
        assert _run_totals(before, now) == totals

    def test_resume_lists_only_runs_with_a_session_and_reopens_the_pick(self, app_session):
        session, history = app_session
        run = {"run_id": "a1", "prompt": "jobs on example.com", "timestamp": "2026-10-25T16:00:00", "sdk_session": {"id": "s", "mode": "agent"}}
        history.history = [run, {"run_id": "old", "prompt": "x", "timestamp": "2026-10-24T10:00:00"}]
        history.get_history.side_effect = lambda limit=10: history.history[:limit]
        history.get_run.side_effect = {"a1": run}.get
        session.run_command("/resume")
        assert [v for v, _, _ in session.st.picker.items] == ["a1"]
        with patch.object(session, "work") as work:
            pick(session.st, "a1")
        work.assert_called_once()
        assert session.st.running and session.st.reopening
        assert "› /resume a1" in plain(session.transcript)

    def test_history_offers_resume_only_when_the_run_has_a_session(self, app_session):
        session, history = app_session
        run = {"run_id": "a1", "prompt": "jobs", "timestamp": "2026-10-25T16:00:00", "sdk_session": {"id": "s", "mode": "agent"}}
        history.get_run.return_value = run
        session.past.show_run("a1")
        assert session.st.picker.items[0][0] == "resume"
        run.pop("sdk_session")
        session.st.picker = None
        session.past.show_run("a1")
        assert "resume" not in [v for v, _, _ in session.st.picker.items]

    def test_a_resumed_run_replays_its_conversation(self, app_session, tmp_path):
        session, history = app_session
        client = tmp_path / "api_client.py"
        client.write_text("import requests\n\n\nclass Quotes:\n    pass\n")
        history.get_run.return_value = {
            "run_id": "a1",
            "prompt": "quotes",
            "model": "claude-sonnet-5-5",
            "sdk": "claude",
            "usage": {"input_tokens": 8000, "output_tokens": 400, "cache_read_input_tokens": 10000, "estimated_cost_usd": 0.23},
            "paths": {"script_path": str(client)},
            "sdk_session": {"id": "s", "mode": "agent", "effort": "xhigh"},
        }
        verify = "mcp__verification__report_client_verified"
        log = [
            {"type": "prompt", "content": "brief <mission>all quotes on quotes.toscrape.com</mission>", "timestamp": "2026-11-01T19:14:19"},
            {
                "type": "tool_start",
                "content": {"name": "mcp__chrome-devtools__navigate_page", "input": {"url": "https://quotes.toscrape.com/scroll"}},
                "timestamp": "2026-11-01T19:14:25",
            },
            {"type": "thinking", "content": "The quotes come from **GET /api/quotes**.", "timestamp": "2026-11-01T19:16:36"},
            {"type": "tool_start", "content": {"name": verify, "input": {"summary": "fetched 10 quotes"}}, "timestamp": "2026-11-01T19:17:20"},
            {"type": "tool_result", "content": {"name": verify, "is_error": False, "output": "recorded"}, "timestamp": "2026-11-01T19:17:20"},
            {"type": "result", "content": {"script_path": str(client)}, "timestamp": "2026-11-01T19:17:26"},
        ]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work") as work:
            store.return_value.load.return_value = log
            session.run_command("/resume a1")
        text = plain(session.transcript)
        assert "› all quotes on quotes.toscrape.com" in text and "brief" not in text
        assert "navigate" in text and "quotes.toscrape.com/scroll" in text and "GET /api/quotes" in text
        assert "api_client.py ready" in text and "$0.23" in text and "sonnet 5.5" in text and "3m07s" in text
        assert "18.4k tokens" in text, "cache tokens count, as on the live card"
        assert "effort xhigh" in text, "the effort the run thought at"
        # The replay draws the past run's numbers without making them this session's.
        assert session.st.cost == 0 and session.st.step == 0 and not session.bridge.verified
        assert session.st.running and session.st.reopening
        work.assert_called_once()

    def test_a_replayed_log_ignores_entries_that_are_not_messages(self, app_session, tmp_path):
        session, history = app_session
        log = tmp_path / "messages" / "a1.jsonl"
        log.parent.mkdir(parents=True)
        log.write_text(
            "123\n"
            '{"type": "prompt", "content": "all quotes", "timestamp": "2026-11-01T19:14:19"}\n'
            '["not", "a", "message"]\n',
            encoding="utf-8",
        )
        history.get_run.return_value = {
            "run_id": "a1",
            "prompt": "quotes",
            "paths": {"har_dir": str(tmp_path / "har" / "a1")},
        }
        with patch.object(session, "work"):
            session.run_command("/resume a1")
        assert "all quotes" in plain(session.transcript)

    def test_a_replayed_card_names_the_sdk_the_run_ran_on(self, app_session, tmp_path):
        session, history = app_session
        session.st.sdk = "claude"
        client = tmp_path / "api_client.py"
        client.write_text("import requests\n")
        # Agent runs in history may keep their SDK only in their SDK session.
        history.get_run.return_value = {
            "run_id": "a1",
            "prompt": "jobs",
            "usage": {},
            "paths": {"script_path": str(client)},
            "sdk_session": {"id": "s", "mode": "agent", "sdk": "codex", "model": "gpt-6.1-sol"},
        }
        verify = "mcp__verification__report_client_verified"
        log = [
            {"type": "prompt", "content": "<mission>jobs</mission>", "timestamp": "2026-11-11T15:00:00"},
            {"type": "tool_start", "content": {"name": verify, "input": {"summary": "ok"}}, "timestamp": "2026-11-11T15:01:00"},
            {"type": "tool_result", "content": {"name": verify, "is_error": False, "output": "recorded"}, "timestamp": "2026-11-11T15:01:00"},
            {"type": "result", "content": {"script_path": str(client)}, "timestamp": "2026-11-11T15:01:05"},
        ]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work"):
            store.return_value.load.return_value = log
            session.run_command("/resume a1")
        text = plain(session.transcript)
        assert "api_client.py ready" in text and "codex" in text and "claude" not in text.split("api_client.py ready")[1]

    def test_a_runs_duration_leaves_out_the_days_it_was_set_aside(self):
        from reverse_api.repl.words import run_duration

        stamps = ["2026-11-01T19:14:19", "2026-11-01T19:16:19", "2026-11-04T10:00:00", "2026-11-04T10:01:00"]
        assert run_duration([{"timestamp": s} for s in stamps]) == 180
        assert run_duration([{"timestamp": "bad"}]) == 0

    def test_a_runs_duration_survives_mixed_timezones_and_out_of_order_stamps(self):
        from datetime import UTC, datetime, timedelta

        from reverse_api.repl.words import run_durations

        start = datetime(2026, 11, 1, 19, tzinfo=UTC)
        local = [(start + timedelta(seconds=s)).astimezone().replace(tzinfo=None).isoformat() for s in (0, 90, 180)]
        stamps = [local[0], "2026-11-01T21:01:00+02:00", "2026-11-01T19:02:00Z", local[1], local[2]]
        assert run_durations([{"timestamp": s} for s in stamps]) == [0, 60, 120, 120, 180]

    def test_the_users_words_come_out_of_each_engines_brief(self):
        from reverse_api.prompts import load
        from reverse_api.repl.words import user_words

        assert user_words("x <mission>all quotes</mission> y") == "all quotes"
        fields = dict.fromkeys(["har_path", "scripts_dir", "existing_client_guidance", "run_id", "har_parent", "messages_path", "is_fresh"], "x")
        engineer = load("engineer/user", prompt="all quotes", additional_instructions="", **fields)
        assert user_words(engineer) == "all quotes"
        instructed = load("engineer/user", prompt="all quotes", additional_instructions="\n\nAdditional instructions:\nadd paging", **fields)
        assert user_words(instructed) == "add paging"

    def test_each_replayed_card_shows_its_own_moment(self, app_session, tmp_path):
        session, history = app_session
        client = tmp_path / "api_client.py"
        client.write_text("x = 1\n")
        history.get_run.return_value = {
            "run_id": "a1",
            "prompt": "quotes",
            "model": "claude-haiku-4-5",
            "sdk": "claude",
            "usage": {"input_tokens": 9000, "estimated_cost_usd": 0.5},
            "paths": {"script_path": str(client)},
            "sdk_session": {"id": "s", "mode": "engineer", "model": "claude-haiku-5-5"},
        }
        verify = {"name": "mcp__verification__report_client_verified", "input": {}}
        first = {"script_path": str(client), "usage": {"input_tokens": 1000, "estimated_cost_usd": 0.1}, "model": "claude-haiku-4-5"}
        second = {"script_path": str(client), "usage": {"input_tokens": 2000, "estimated_cost_usd": 0.2}}
        log = [
            {"type": "prompt", "content": "quotes", "timestamp": "2026-11-01T19:00:00"},
            {"type": "tool_start", "content": verify, "timestamp": "2026-11-01T19:00:30"},
            {"type": "result", "content": first, "timestamp": "2026-11-01T19:01:00"},
            {"type": "prompt", "content": "more", "timestamp": "2026-11-07T10:00:00"},
            {"type": "tool_start", "content": verify, "timestamp": "2026-11-07T10:00:30"},
            {"type": "result", "content": second, "timestamp": "2026-11-07T10:02:00"},
        ]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work"):
            store.return_value.load.return_value = log
            session.run_command("/resume a1")
        cards = plain(session.transcript).split("api_client.py ready")[1:]
        assert "1.0k tokens · $0.10" in cards[0] and "haiku 4.5" in cards[0] and "1m00s" in cards[0]
        assert "2.0k tokens · $0.20" in cards[1] and "haiku 5.5" in cards[1] and "3m00s" in cards[1]

    def test_a_resumed_stretch_starts_its_own_clock_and_needs_its_own_verification(self, app_session, tmp_path):
        session, history = app_session
        client = tmp_path / "api_client.py"
        client.write_text("x = 1\n")
        history.get_run.return_value = {"run_id": "a1", "prompt": "quotes", "paths": {"script_path": str(client)}, "sdk_session": {"id": "s"}}
        verify = {"name": "mcp__verification__report_client_verified", "input": {}}
        result = {"script_path": str(client), "usage": {"input_tokens": 1000}}
        log = [
            {"type": "prompt", "content": "brief <mission>quotes</mission>", "timestamp": "2026-11-01T19:00:00"},
            {"type": "tool_start", "content": verify, "timestamp": "2026-11-01T19:00:30"},
            {"type": "result", "content": result, "timestamp": "2026-11-01T19:05:00"},
            {"type": "prompt", "content": "rename it", "opening": True, "timestamp": "2026-11-01T19:06:00"},
            {"type": "result", "content": result, "timestamp": "2026-11-01T19:07:00"},
            {"type": "prompt", "content": "and test it", "timestamp": "2026-11-01T19:07:30"},
            {"type": "tool_start", "content": verify, "timestamp": "2026-11-01T19:08:00"},
            {"type": "result", "content": result, "timestamp": "2026-11-01T19:08:30"},
        ]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work"):
            store.return_value.load.return_value = log
            session.run_command("/resume a1")
        text = plain(session.transcript)
        assert text.count("api_client.py ready") == 2, "the resumed turn that verified nothing gets no card"
        assert "5m00s" in text and "2m30s" in text, "the resumed stretch's clock starts at its own opening"


    def test_a_runs_messages_are_read_from_its_own_folder(self, app_session):
        from reverse_api.runs.session import run_output_dir

        assert run_output_dir({"sdk_session": {"output_dir": "/data/rae"}, "paths": {"har_dir": "/other/har/a1"}}) == "/data/rae"
        assert run_output_dir({"paths": {"har_dir": "/data/rae/har/a1"}}) == str(Path("/data/rae"))
        assert run_output_dir({"run_id": "a1"}) is None and run_output_dir(None) is None

        session, history = app_session
        history.get_run.return_value = {"run_id": "a1", "prompt": "jobs", "sdk_session": {"id": "s", "mode": "agent", "output_dir": "/data/rae"}}
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work"):
            store.return_value.load.return_value = []
            session.run_command("/resume a1")
        assert store.call_args_list == [call("a1", "/data/rae")]

    def test_an_opencode_resume_continues_in_the_session(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "a1", "prompt": "jobs", "sdk_session": {"id": "s", "mode": "agent", "sdk": "opencode"}}
        log = [{"type": "thinking", "content": "the jobs come from GraphQL", "timestamp": "2026-10-25T15:47:00"}]
        session.app = MagicMock()
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work") as work:
            store.return_value.load.return_value = log
            session.run_command("/resume a1")
        assert "GraphQL" in plain(session.transcript) and session.st.running
        session.app.exit.assert_not_called()
        with patch.object(cli_runs, "resume_run") as resume_run:
            work.call_args.args[0]()
        resume_run.assert_called_once_with("a1")

    def test_resume_switches_from_a_conversation_that_waits(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "a1", "prompt": "jobs", "sdk_session": {"id": "s", "mode": "agent"}}
        session.st.waiting = True
        with (
            patch("reverse_api.repl.past.MessageStore") as store,
            patch.object(session, "work") as work,
            patch.object(session, "call_soon", side_effect=lambda fn: fn()),
        ):
            store.return_value.load.return_value = []
            session.run_command("/resume a1")
            assert session.bridge.follow_ups.get_nowait() is None and session.st.verb == "wrapping up"
            work.assert_not_called()
            session.finish({})  # the open conversation has wrapped up
        work.assert_called_once()
        assert "a run is open" not in plain(session.transcript)

    def test_resume_waits_for_a_run_in_progress(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "a1", "prompt": "jobs", "sdk_session": {"id": "s", "mode": "agent"}}
        session.st.running = True
        with patch.object(session, "work") as work:
            session.run_command("/resume a1")
        work.assert_not_called()
        assert session.after_run is None and "a run is in progress · esc stops it" in plain(session.transcript)

    def test_a_failure_the_engine_reported_is_not_repeated(self, app_session):
        session, _history = app_session

        def failed():
            session.bridge.ui().error("Not logged in · Please run /login")
            return {"error": "Agent analysis produced no result."}

        session.work(failed)
        session.worker.join(5)
        text = plain(session.transcript)
        assert text.count("Not logged in") == 1 and "produced no result" not in text

    def test_an_error_in_an_earlier_turn_does_not_hide_how_the_run_ends(self, app_session):
        session, _history = app_session
        session.bridge.ui().error("rate limited")
        session.bridge.follow_ups.put("try again")
        assert asyncio.run(session.bridge.follow_up()) == "try again"
        session.finish({"error": "cursor bridge exited with code 3"})
        assert "cursor bridge exited with code 3" in plain(session.transcript)

    def test_a_resume_asked_for_while_a_run_wraps_up_comes_before_a_queued_prompt(self, app_session):
        session, _history = app_session
        reopened, started = [], []
        session.st.running, session.st.queue = True, ["follow-up text"]
        def reopen() -> None:
            reopened.append(True)
            session.st.running = True  # as reopen does: the resumed run takes the queue as its messages

        session.after_run = reopen
        with patch.object(session, "call_soon", side_effect=lambda fn: fn()), patch.object(session, "start", side_effect=started.append):
            session.finish({})
        assert reopened == [True] and started == [] and session.after_run is None
        assert session.st.queue == ["follow-up text"], "the resumed conversation takes it as its next message"

    def test_a_queued_resume_keeps_the_session_busy_until_the_app_starts_it(self, app_session):
        session, _history = app_session
        later: list = []
        session.st.running = True
        session.after_run = lambda: None
        with patch.object(session, "call_soon", side_effect=later.append):
            session.finish({})
        assert session.st.running, "a prompt sent before the resume starts is queued, not a run of its own"
        later[0]()
        assert not session.st.running

    def test_a_run_without_a_session_shows_its_conversation_and_why_it_cannot_continue(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "old1", "prompt": "jobs", "timestamp": "2026-10-01T10:00:00"}
        log = [{"type": "prompt", "content": "all jobs", "timestamp": "2026-10-01T10:00:00"}]
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work") as work:
            store.return_value.load.return_value = log
            session.run_command("/resume old1")
        work.assert_not_called()
        text = plain(session.transcript)
        assert "› all jobs" in text and "run old1 saved no session, so it cannot continue" in text

    def test_a_run_without_a_session_waits_for_a_closing_run_before_its_replay(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "old1", "prompt": "jobs", "timestamp": "2026-10-01T10:00:00"}
        session.st.running, session.bridge.stopping = True, True
        with patch("reverse_api.repl.past.MessageStore") as store:
            store.return_value.load.return_value = [{"type": "prompt", "content": "all jobs", "timestamp": "2026-10-01T10:00:00"}]
            session.run_command("/resume old1")
            assert "all jobs" not in plain(session.transcript) and session.after_run is not None
            with patch.object(session, "call_soon", side_effect=lambda fn: fn()):
                session.finish({})
        assert "› all jobs" in plain(session.transcript)

    def test_a_prompt_queued_before_a_read_only_replay_still_runs(self, app_session):
        session, history = app_session
        history.get_run.return_value = {"run_id": "old1", "prompt": "jobs", "timestamp": "2026-10-01T10:00:00"}
        session.st.running, session.bridge.stopping, session.st.queue = True, True, []
        started: list[str] = []
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "start", side_effect=started.append):
            store.return_value.load.return_value = []
            session.run_command("/resume old1")
            session.st.queue.append("all open jobs on example.com")
            with patch.object(session, "call_soon", side_effect=lambda fn: fn()):
                session.finish({})
        assert started == ["all open jobs on example.com"] and session.st.queue == []

    def test_a_log_that_cannot_be_read_falls_back_to_the_runs_details(self, app_session):
        session, history = app_session
        run = {"run_id": "a1", "prompt": "jobs", "timestamp": "2026-11-01T19:00:00", "sdk_session": {"id": "s", "mode": "agent"}}
        history.get_run.return_value = run
        with patch("reverse_api.repl.past.MessageStore") as store, patch.object(session, "work") as work:
            store.return_value.load.side_effect = PermissionError("/Volumes/Ext/rae/messages")
            session.run_command("/resume a1")
        work.assert_called_once()
        assert "jobs" in plain(session.transcript)

    def test_new_and_quit_drop_a_pending_resume(self, app_session):
        session, _history = app_session
        session.after_run = lambda: None
        session.run_command("/new")
        assert session.after_run is None
        session.after_run = lambda: None
        session.quit()
        assert session.after_run is None

    def test_esc_while_a_run_wraps_up_drops_the_queued_prompts(self, app_session):
        session, _history = app_session
        session.st.running, session.bridge.stopping, session.st.queue = True, True, ["next"]
        session.stop()
        assert session.st.queue == [] and "still wrapping up" in plain(session.transcript)

    def test_a_second_esc_does_not_cut_a_closing_run_short(self, app_session):
        session, _history = app_session
        bridge = session.bridge
        bridge.loop, bridge.task = MagicMock(), MagicMock(done=MagicMock(return_value=False))
        session.st.waiting = True
        session.stop()  # ends the conversation that waited for a follow-up
        session.stop()
        bridge.loop.call_soon_threadsafe.assert_not_called()
        session.st.running, session.st.waiting, bridge.stopping = True, False, False
        session.stop()  # a working run is cancelled once, however often esc is pressed
        session.stop()
        assert bridge.loop.call_soon_threadsafe.call_count == 1
        assert "cannot be stopped" not in plain(session.transcript)


class TestEntry:
    def test_a_subcommand_run_starts_once_the_app_is_up(self, app_session):
        session, _history = app_session
        run = MagicMock()
        session.first = ("jobs on example.com", run)
        with patch.object(session, "work") as work, patch("reverse_api.repl.updates.check_for_updates", return_value=None):
            session.start_first()
            session.start_first()
        work.assert_called_once_with(run)
        assert "jobs on example.com" in plain(session.transcript) and session.st.running

    @pytest.mark.parametrize(
        ("mode", "sdk", "verb"), [("engineer", "claude", "starting"), ("manual", "claude", "recording"), ("agent", "opencode", "starting")]
    )
    def test_every_mode_and_sdk_runs_in_the_session(self, app_session, mode, sdk, verb):
        session, _history = app_session
        session.app = MagicMock()
        session.st.mode, session.st.sdk = mode, sdk
        run = MagicMock()
        session.first = ("jobs on example.com", run)
        with patch("reverse_api.repl.updates.check_for_updates", return_value=None), patch.object(session, "work") as work:
            session.start_first()
        session.app.exit.assert_not_called()
        work.assert_called_once_with(run)
        assert session.st.running and session.st.verb == verb

    def test_an_update_shows_as_a_notice(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        threads = []
        with patch("reverse_api.repl.app.threading.Thread", side_effect=lambda target, **_: threads.append(target) or MagicMock()):
            session.start_first()
        with patch("reverse_api.repl.updates.check_for_updates", return_value="update available: 0.14.0 → 0.15.0"):
            threads[0]()
        assert "update available: 0.14.0 → 0.15.0" in plain(session.transcript)


class TestEngineerTarget:
    @pytest.fixture
    def runs(self, app_session, tmp_path):
        """A history whose newest run, from chrome-mcp, saved no HAR; the two before it did."""
        session, history = app_session

        def run(run_id: str, prompt: str, har: bool) -> dict[str, Any]:
            if har:
                (tmp_path / run_id).mkdir()
                (tmp_path / run_id / "recording.har").write_text("{}", encoding="utf-8")
            return {"run_id": run_id, "prompt": prompt, "timestamp": "2026-11-14T10:00:00", "paths": {"har_dir": str(tmp_path / run_id)}}

        history.history = [
            run("chrome1", "jobs at stripe", har=False),
            run("jobs1", "all open jobs on jobs.ashbyhq.com/openai", har=True),
            run("nba1", "last night's NBA scores", har=True),
        ]
        history.get_history.side_effect = lambda limit=10: history.history[:limit]
        history.get_run.side_effect = lambda run_id: next((r for r in history.history if r["run_id"] == run_id), None)
        return session

    @staticmethod
    def seam(session) -> str:
        return "".join(text for _, text in session.view.bar.seam())

    def test_engineer_mode_works_on_the_latest_run_with_a_har_and_shows_it(self, runs):
        runs.menus.set_mode("engineer")
        assert runs.st.engineer_target == ("jobs1", "all open jobs on jobs.ashbyhq.com/openai")
        assert "engineer · jobs1 all open jobs on jobs.ashbyhq.com/openai" in self.seam(runs)
        assert runs.menus.placeholder().startswith("what should change")
        runs.menus.set_mode("agent")
        assert "jobs1" not in self.seam(runs) and runs.menus.placeholder().startswith("describe the API")

    @pytest.mark.parametrize("cols", [60, 80, 120])
    @pytest.mark.parametrize(
        "prompt", ["列出所有公开岗位" * 22, "jobs 岗位 Tokyo 東京 " * 20, "list local metadata " * 20], ids=["Chinese", "mixed", "ASCII"]
    )
    @pytest.mark.parametrize("run_id", ["jobs1", "jobs1-" + "x" * 58], ids=["short-id", "long-id"])
    def test_wide_target_prompt_keeps_model_on_the_visible_seam(self, runs, monkeypatch, cols, prompt, run_id):
        from prompt_toolkit.application import Application
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.input.base import DummyInput
        from prompt_toolkit.layout import FormattedTextControl, Layout, Window
        from prompt_toolkit.layout.mouse_handlers import MouseHandlers
        from prompt_toolkit.layout.screen import Screen, WritePosition
        from prompt_toolkit.output.base import DummyOutput
        from prompt_toolkit.utils import get_cwidth

        from reverse_api.paths import is_run_id
        from reverse_api.repl import bar

        assert is_run_id(run_id)
        runs.menus.set_mode("engineer")
        runs.st.engineer_target = (run_id, prompt)
        monkeypatch.setattr(bar, "width", lambda: cols)
        window = Window(FormattedTextControl(runs.view.bar.seam), height=1, wrap_lines=False)
        app = Application(layout=Layout(window), input=DummyInput(), output=DummyOutput())
        screen = Screen()
        with set_app(app):
            window.write_to_screen(screen, MouseHandlers(), WritePosition(0, 0, cols, 1), "", False, None)
        visible = "".join(screen.data_buffer[0][x].char for x in range(cols))
        assert "engineer · jobs1" in visible
        if run_id == "jobs1" or cols == 120:
            assert f"engineer · {run_id} " in visible
        else:
            assert run_id not in visible
        assert "sonnet 5.5" in visible
        assert runs.st.engineer_target == (run_id, prompt)
        assert "…" in visible
        assert get_cwidth(self.seam(runs)) < cols

    def test_engineer_lists_the_runs_with_a_har_and_the_choice_holds_until_a_new_capture(self, runs):
        runs.run_command("/engineer")
        assert runs.st.picker is not None and [v for v, _, _ in runs.st.picker.items] == ["jobs1", "nba1"]
        pick(runs.st, "nba1")
        assert runs.st.mode == "engineer" and runs.st.engineer_target == ("nba1", "last night's NBA scores")
        assert "last night's NBA scores" in plain(runs.transcript)
        runs.menus.set_mode("agent")
        runs.menus.set_mode("engineer")
        assert runs.st.engineer_target[0] == "nba1"
        LedgerUI(runs.bridge).header("new1", "jobs", mode="agent")
        runs.menus.set_mode("agent")
        runs.menus.set_mode("engineer")
        assert runs.st.engineer_target[0] == "jobs1"

    def test_the_run_list_waits_for_a_run_wrapping_up_to_record_its_cost(self, runs):
        runs.st.running, runs.bridge.stopping = True, True
        runs.run_command("/history")
        assert runs.st.picker is None and runs.after_run is not None
        runs.st.running, runs.bridge.stopping = False, False
        runs.after_run()
        assert runs.st.picker is not None and runs.st.picker.title == "past runs"

    def test_a_run_without_a_har_cannot_be_chosen(self, runs):
        runs.run_command("/engineer chrome1")
        assert runs.st.mode == "agent" and not runs.st.engineer_chosen
        assert "run chrome1 has no HAR" in plain(runs.transcript)

    def test_a_prompt_goes_to_the_run_engineer_mode_works_on(self, runs):
        runs.run_command("/engineer nba1")
        with patch.object(runs, "work") as work:
            runs.start("add pagination")
        with patch.object(engineering, "engineer_from_prompt") as engineer:
            work.call_args.args[0]()
        assert engineer.call_args == call("add pagination", runs.st.model, run_id="nba1")

    def test_an_engineer_run_names_the_run_it_changes(self, runs):
        runs.menus.set_mode("engineer")
        runs.st.run_id = "nba1"  # the previous run
        with patch.object(runs, "work"):
            runs.start("add pagination")
        assert runs.st.run_id is None and "jobs1" in self.seam(runs), "the new run's id comes with its header"
        LedgerUI(runs.bridge).header("jobs1", "all open jobs on jobs.ashbyhq.com/openai", model="claude-sonnet-5-5", mode="engineer")
        assert "run jobs1 · engineer · all open jobs on jobs.ashbyhq.com/openai" in plain(runs.transcript)
        assert "jobs1" in self.seam(runs)
        # Another run open in engineer mode, such as a resumed agent run, is not the target.
        LedgerUI(runs.bridge).header("chrome1", "jobs at stripe", mode="agent")
        assert "jobs1" not in self.seam(runs)

    def test_the_engineer_subcommand_starts_on_its_run(self, runs, monkeypatch):
        from reverse_api.repl import entry

        monkeypatch.setattr(entry, "Session", lambda: runs)
        monkeypatch.setattr(runs, "run", AsyncMock())
        monkeypatch.setattr("reverse_api.repl.leaving.wait_for_run", lambda session, told: None)
        monkeypatch.setattr(runs, "print_transcript", lambda over=True: None)
        entry.run_session(mode="engineer", target="nba1")
        assert runs.st.engineer_target == ("nba1", "last night's NBA scores")

    def test_without_any_har_engineer_mode_says_how_to_get_one(self, app_session):
        session, _history = app_session
        session.menus.set_mode("engineer")
        assert session.st.engineer_target is None
        assert "no run with a HAR yet" in self.seam(session) and session.menus.placeholder().startswith("no HAR yet")
        session.run_command("/engineer")
        assert session.st.picker is None and "no run has a HAR to engineer yet" in plain(session.transcript)


class TestSubcommands:
    def test_agent_in_a_terminal_opens_the_session_with_every_option(self, monkeypatch):
        from click.testing import CliRunner

        from reverse_api.cli import commands as cli

        context.config_manager.set("sdk", "claude")
        monkeypatch.setattr(cli_start, "in_terminal", lambda: True)
        with patch.object(cli_start, "open_session") as session, patch.object(cli_runs, "run_agent_capture") as capture:
            CliRunner().invoke(cli.main, ["agent", "-p", "jobs", "-u", "https://example.com", "--headless"])
            mode, model, prompt, run, runner = session.call_args.args
            run()
            runner("later task", "claude-opus-5-5")
        assert (mode, model, prompt) == ("agent", None, "jobs")
        assert capture.call_args_list[0].kwargs == {
            "prompt": "jobs",
            "url": "https://example.com",
            "model": None,
            "output_dir": None,
            "headless": True,
            "max_cost": None,
            "local_copy": True,
        }
        later = {"prompt": "later task", "model": "claude-opus-5-5", "output_dir": None, "headless": True, "max_cost": None, "local_copy": True}
        assert capture.call_args_list[1].kwargs == later

    def test_engineer_keeps_its_output_dir_for_later_prompts(self, monkeypatch):
        from click.testing import CliRunner

        from reverse_api.cli import commands as cli

        context.config_manager.set("sdk", "claude")
        monkeypatch.setattr(cli_start, "in_terminal", lambda: True)
        with patch.object(cli_start, "open_session") as session, patch.object(cli_runs, "engineer_from_prompt") as later:
            CliRunner().invoke(cli.main, ["engineer", "abc123", "-o", "/out"])
            runner = session.call_args.args[4]
            runner("add pagination", None, "abc123")
        assert session.call_args.kwargs["target"] == "abc123"
        later.assert_called_once_with("add pagination", None, "/out", "abc123", max_cost=None, local_copy=False)

    def test_an_engineer_prompt_is_a_run_id_or_an_instruction_for_its_target(self, monkeypatch, tmp_path):
        from reverse_api.runs import engineering

        def run(run_id: str, har: bool) -> dict[str, Any]:
            if har:
                (tmp_path / run_id).mkdir()
                (tmp_path / run_id / "recording.har").write_text("{}", encoding="utf-8")
            return {"run_id": run_id, "paths": {"har_dir": str(tmp_path / run_id)}}

        # The newest run is a chrome-mcp one, which saved no HAR.
        history = MagicMock()
        history.history = [run("chrome1", har=False), run("capture1", har=True), run("capture0", har=True)]
        history.get_history.side_effect = lambda limit=10: history.history[:limit]
        history.get_run.side_effect = lambda text: {"run_id": text} if text == "abc123" else None
        monkeypatch.setattr(context, "session_manager", history)
        with patch.object(engineering, "run_engineer") as engineer:
            engineering.engineer_from_prompt("abc123", "m", "/out")
            engineering.engineer_from_prompt("add pagination", "m", "/out")
            engineering.engineer_from_prompt("add pagination", "m", "/out", run_id="capture0")
        limits = {"max_cost": None, "local_copy": True}
        assert engineer.call_args_list[0] == call("abc123", model="m", output_dir="/out", **limits)
        assert engineer.call_args_list[1] == call("capture1", model="m", output_dir="/out", additional_instructions="add pagination", **limits)
        assert engineer.call_args_list[2] == call("capture0", model="m", output_dir="/out", additional_instructions="add pagination", **limits)
        history.history = history.history[:1]
        with pytest.raises(RuntimeError, match="no run has a HAR"):
            engineering.engineer_from_prompt("add pagination")

    def test_without_a_terminal_a_prompt_is_required(self, monkeypatch):
        from click.testing import CliRunner

        from reverse_api.cli import commands as cli

        monkeypatch.setattr(cli_start, "in_terminal", lambda: False)
        with patch.object(cli_start, "open_session") as session:
            agent = CliRunner().invoke(cli.main, ["agent"])
        session.assert_not_called()
        assert agent.exit_code == 2

    def test_json_never_opens_the_session(self, monkeypatch):
        from click.testing import CliRunner

        from reverse_api.cli import commands as cli

        monkeypatch.setattr(cli_start, "in_terminal", lambda: True)
        with patch.object(cli_start, "open_session") as session, patch.object(cli_runs, "run_agent_capture", return_value={}):
            CliRunner().invoke(cli.main, ["agent", "-p", "jobs", "--json"])
        session.assert_not_called()


class TestEffortIsClaudeOnly:
    def test_other_sdks_show_no_effort(self, app_session):
        session, _history = app_session
        st = session.st
        st.sdk, st.model = "copilot", "gpt-5"
        assert not st.has_effort
        assert "effort" not in "".join(text for row in session.view.header_rows(0.0) for _, text in row)
        assert "⌃e" not in "".join(text for _, text in session.view.bar.status())
        session.menus.cycle_effort()
        assert st.effort is None
        session.run_command("/effort")
        assert st.picker is None and "effort is a claude setting" in plain(session.transcript)

    def test_a_claude_model_without_effort_says_so(self, app_session):
        session, _history = app_session
        st = session.st
        st.sdk, st.model = "claude", "claude-haiku-4-5"
        session.run_command("/effort")
        text = plain(session.transcript)
        assert st.picker is None and "haiku 4.5 has no effort setting" in text and "is a claude setting" not in text

    def test_claude_keeps_its_effort(self, app_session):
        session, _history = app_session
        st = session.st
        st.sdk, st.model = "claude", "claude-opus-5-5"
        assert st.has_effort and st.effort_label == "medium" and "⌃e" in "".join(text for _, text in session.view.bar.status())
        st.run_model, st.run_sdk = "claude-sonnet-4-6", "claude"  # a resumed run keeps its model
        assert " high " in "".join(text for _, text in session.view.bar.status())
        st.model = "claude-haiku-4-5"
        assert not st.has_effort


def test_tiny_costs_read_as_under_a_cent(session):
    from reverse_api.repl.text import money

    st, _t, view, _b = session
    assert (money(0.004), money(0.0), money(0.07)) == ("<$0.01", "$0.00", "$0.07")
    st.cost = 0.004
    assert "<$0.01" in "".join(text for _, text in view.bar.status())


class TestReviewedSession:
    def test_later_prompts_keep_the_subcommand_options(self, app_session):
        session, _history = app_session
        runner = MagicMock()
        session.runners["agent"] = runner
        with patch.object(session, "work") as work:
            session.start("all jobs on example.com")
            work.call_args.args[0]()
        runner.assert_called_once_with("all jobs on example.com", "claude-sonnet-5-5")

    def test_a_resumed_run_does_not_change_the_next_runs_model(self, session):
        st, _t, view, b = session
        LedgerUI(b).header("r1", "p", model="gpt-5", sdk="copilot")
        assert st.model == "claude-sonnet-5-5" and st.live_model_label == "gpt-5" and st.run_effort is None
        assert "gpt-5" in "".join(text for _, text in view.bar.seam())

    def test_finishing_clears_the_runs_own_model(self, app_session):
        session, _history = app_session
        LedgerUI(session.bridge).header("r1", "p", model="gpt-5", sdk="copilot")
        session.finish(None)
        assert session.st.run_model is None and session.st.live_model_label == "sonnet 5.5"

    def test_a_model_change_mid_run_says_it_waits_for_the_next_run(self, app_session):
        session, _history = app_session
        session.st.waiting = True
        session.menus.set_model("claude-opus-5-5")
        assert "from the next run" in plain(session.transcript)

    def test_the_model_picker_keeps_a_current_model_that_left_the_list(self, app_session):
        session, _history = app_session
        session.st.model = "claude-sonnet-4-6"
        session.run_command("/model")
        assert session.st.picker.items[0][0] == "claude-sonnet-4-6" and session.st.picker.index == 0

    def test_a_second_ctrl_c_leaves_without_cutting_the_runs_cleanup_short(self, app_session):
        session, _history = app_session
        bridge = session.bridge
        bridge.loop, bridge.task = MagicMock(), MagicMock(done=MagicMock(return_value=False))
        session.app = MagicMock()
        session.st.running = True
        session.interrupt()
        assert bridge.stopping and not session.app.exit.called
        cancels = bridge.loop.call_soon_threadsafe.call_count
        session.interrupt()
        session.app.exit.assert_called_once()
        assert bridge.loop.call_soon_threadsafe.call_count == cancels, "the run was not cancelled again"
        assert "still wrapping up" not in plain(session.transcript)

    @pytest.mark.parametrize("typed", ["", "half a message"])
    def test_ctrl_c_leaves_at_once_when_the_agent_is_done(self, app_session, typed):
        session, _history = app_session
        session.app, session.st.waiting, session.buf.text = MagicMock(), True, typed
        if typed:
            session.interrupt()
            assert session.buf.text == "" and session.st.waiting and not session.app.exit.called
        session.interrupt()
        session.app.exit.assert_called_once()
        assert session.bridge.follow_ups.get_nowait() is None

    @pytest.mark.parametrize("state", ["reopening", "leaving"])
    def test_ctrl_c_leaves_at_once_when_the_agent_has_nothing_to_do(self, app_session, state):
        session, _history = app_session
        session.app, session.st.running, session.buf.text = MagicMock(), True, "half a message"
        setattr(session.st, state, True)
        session.bridge.stopping = state == "leaving"
        session.interrupt()
        assert session.buf.text == "" and not session.app.exit.called
        session.interrupt()
        session.app.exit.assert_called_once()

    def test_the_conversation_is_in_the_terminal_before_the_run_has_closed(self, app_session, monkeypatch, capsys):
        from reverse_api.repl import entry

        session, _history = app_session
        session.view.message("here is the client")
        printed: list[str] = []

        async def left():
            return None

        def closing(session, told):
            printed.append(capsys.readouterr().out)
            session.view.notice("the history is full")

        monkeypatch.setattr(entry, "Session", lambda: session)
        monkeypatch.setattr(session, "run", left)
        monkeypatch.setattr("reverse_api.repl.leaving.wait_for_run", closing)
        entry.run_session()
        rest = capsys.readouterr().out
        assert "here is the client" in printed[0] and "here is the client" not in rest and "the history is full" in rest

    def test_an_empty_session_is_printed_once(self, app_session, capsys):
        session, _history = app_session
        session.print_transcript()
        assert capsys.readouterr().out.strip()
        session.print_transcript()
        assert capsys.readouterr().out == ""

    def test_what_was_not_printed_yet_is_printed_the_next_time(self, app_session, monkeypatch, capsys):
        from rich.console import Console

        session, _history = app_session
        for text in ("one", "two", "three"):
            session.transcript.add(text)
        real = Console.print

        def cut(console, *args, **kwargs):
            if args == ("two",):
                raise KeyboardInterrupt
            real(console, *args, **kwargs)

        with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
            patched.setattr(Console, "print", cut)
            session.print_transcript()
        first = capsys.readouterr().out
        session.print_transcript()
        rest = capsys.readouterr().out
        assert "one" in first and "one" not in rest and rest.split() == ["two", "three"]

    def test_a_message_still_being_written_is_printed_once(self, app_session, capsys):
        session, _history = app_session
        session.view.stream("the whole ans")
        session.print_transcript(over=False)
        assert "the whole" not in capsys.readouterr().out
        session.view.stream_done("the whole answer")
        session.print_transcript()
        assert capsys.readouterr().out.count("the whole answer") == 1

    def test_a_stopped_engineer_run_reads_as_interrupted(self, app_session):
        session, _history = app_session

        def stopped():
            raise asyncio.CancelledError

        session.work(stopped)
        session.worker.join(5)
        text = plain(session.transcript)
        assert "interrupted" in text and "CancelledError" not in text

    def test_a_prompt_typed_while_finishing_waits_for_the_queued_one(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        session.st.running, session.st.queue = True, ["queued first"]
        with patch.object(session, "start") as start:
            with patch.object(session, "call_soon") as later:
                session.finish(None)
                session.submit("typed meanwhile")
            start.assert_not_called()
            later.call_args.args[0]()
        start.assert_called_once_with("queued first")
        assert session.st.queue == ["typed meanwhile"]

    def test_several_answers_are_sent_together(self, app_session):
        session, _history = app_session
        session.loop = Loop()
        fut = session.ask_user({"question": "Which boards?", "options": [("openai", ""), ("anthropic", ""), ("ramp", "")], "multi": True})
        picker = session.st.picker
        assert picker.multi
        session.menus.toggle()
        picker.index = 2
        session.menus.toggle()
        session.menus.choose()
        assert fut.result() == "openai, ramp"

    def test_typing_resets_the_command_menu_to_the_first_match(self, app_session):
        session, _history = app_session
        session.st.palette_index = 3
        session.buf.text = "/mo"
        assert session.st.palette_index == 0

    def test_open_works_for_a_client_the_card_does_not_show(self, session, tmp_path):
        st, t, _view, b = session
        client = tmp_path / "api_client.py"
        client.write_text("x = 1\n", encoding="utf-8")
        LedgerUI(b).success(str(client))
        assert st.last_client == client and "ready" not in plain(t)

    def test_a_failed_verification_gets_no_card(self, session, tmp_path):
        st, t, _view, b = session
        client = tmp_path / "api_client.py"
        client.write_text("x = 1\n", encoding="utf-8")
        ui = LedgerUI(b)
        ui.header("r1", "p", model="claude-sonnet-5-5")
        ui.tool_start("mcp__verification__report_client_verified", {"summary": "ok"})
        ui.tool_result("mcp__verification__report_client_verified", is_error=True, output="failed")
        ui.success(str(client))
        ui.usage({"input_tokens": 1, "output_tokens": 1, "estimated_cost_usd": 0.01})
        assert "ready" not in plain(t)

    def test_full_output_keeps_every_line_whole(self, session):
        _st, t, _view, b = session
        lines = [f"line {i} " + "x" * 300 for i in range(500)]
        LedgerUI(b).tool_result("Bash", output="\n".join(lines))
        console = Console(file=io.StringIO(), width=400, color_system=None)
        for item in t.full:
            console.print(item)
        out = console.file.getvalue()
        assert all(f"line {i} " + "x" * 300 in out for i in range(500))

    def test_usage_counts_other_sdks_cache_tokens(self, session):
        st, _t, _view, b = session
        LedgerUI(b).usage({"input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 100, "cache_write_tokens": 20})
        assert st.tokens == 135

    def test_blank_lines_from_prints_are_kept(self):
        got: list[Raw] = []
        writer = TranscriptWriter(got.append)
        writer.write("a\n\nb\n")
        writer.write("\n")
        assert [len(r.lines) for r in got] == [3, 1]

    def test_the_capture_has_no_file_descriptor(self):
        with pytest.raises(io.UnsupportedOperation):
            TranscriptWriter(lambda raw: None).fileno()

    def test_dated_model_ids_get_no_adaptive_thinking(self):
        from reverse_api.repl.ledger import adaptive_thinking

        assert not adaptive_thinking("claude-sonnet-4-20250514") and not adaptive_thinking("claude-opus-4-1")
        assert adaptive_thinking("claude-sonnet-4-6") and adaptive_thinking("claude-opus-5-5")

    def test_links_with_brackets_stay_whole(self, session):
        from reverse_api.repl.text import link

        _st, t, view, _b = session
        markup = link("jobs", "https://example.com/jobs?filter[status]=open")
        assert "filter%5Bstatus%5D=open" in markup
        view.out(markup)
        assert "jobs" in plain(t) and "]=open" not in plain(t)

    @pytest.mark.parametrize(
        ("url", "expected_target"),
        [
            ("https://example.com/search?q=hello world", "https://example.com/search?q=hello%20world"),
            ("https://example.com/a on red", "https://example.com/a%20on%20red"),
            ("https://example.com/a\nb", "https://example.com/a%0Ab"),
            ("https://example.com/a\u00a0bold", "https://example.com/a%C2%A0bold"),
        ],
    )
    def test_links_with_whitespace_stay_clickable_and_unformatted(self, url, expected_target):
        import io

        from rich.console import Console
        from rich.text import Text

        from reverse_api.repl.text import link

        buf = io.StringIO()
        Console(file=buf, force_terminal=True, color_system="truecolor").print(Text.from_markup(link("click", url)), end="")
        rendered = buf.getvalue()
        assert f";{expected_target}\x1b\\click\x1b]8;;\x1b\\" in rendered
        assert "\x1b[1m" not in rendered and "\x1b[41m" not in rendered

    def test_links_encode_control_characters_without_double_encoding(self):
        import io

        from rich.console import Console
        from rich.text import Text

        from reverse_api.repl.text import link

        url = "https://example.com/p?a=1%202&x=\x1b\\ok\x07\x9c#top"
        markup = link("click", url)
        assert "%1B" in markup and "%07" in markup and "%C2%9C" in markup
        assert "a=1%202&x=" in markup
        buf = io.StringIO()
        Console(file=buf, force_terminal=True, color_system="truecolor").print(Text.from_markup(markup), end="")
        rendered = buf.getvalue()
        assert ";https://example.com/p?a=1%202&x=%1B\\ok%07%C2%9C#top\x1b\\click\x1b]8;;\x1b\\" in rendered

    def test_reasoning_keeps_dunder_names(self):
        from reverse_api.repl.text import strip_markdown

        assert strip_markdown("**Plan** call __init__ in my_module") == "Plan call __init__ in my_module"

    def test_history_shows_tiny_costs_as_under_a_cent(self):
        from reverse_api.repl.view import run_summary

        assert run_summary({"timestamp": "2026-10-26T10:00", "prompt": "p", "usage": {"estimated_cost_usd": 0.002}}).endswith("<$0.01")

    def test_history_shows_the_cost_of_opencode_runs_that_kept_it_as_cost(self):
        from reverse_api.repl.view import run_summary

        assert run_summary({"timestamp": "2026-10-26T10:00", "prompt": "p", "usage": {"cost": 0.5}}).endswith("$0.50")

    def test_width_is_the_real_terminal_width(self, monkeypatch):
        import os

        from reverse_api.repl import style

        monkeypatch.setattr(style.shutil, "get_terminal_size", lambda *a, **k: os.terminal_size((30, 10)))
        assert style.width() == 30


class TestReviewedAgain:
    def test_the_full_output_is_styled_only_when_shown(self, session):
        from reverse_api.repl.view import Deferred

        _st, t, _view, b = session
        LedgerUI(b).tool_result("Bash", output="\n".join(f"line {i}" for i in range(50)))
        full = t.full[-1]
        assert isinstance(full, Deferred) and full._built is None
        console = Console(file=io.StringIO(), width=200, color_system=None)
        console.print(full)
        assert "line 49" in console.file.getvalue() and full._built is not None

    def test_the_run_effort_follows_the_runs_own_model(self, session):
        st, _t, _view, b = session
        st.effort = None
        LedgerUI(b).header("r1", "p", model="claude-opus-5-5")
        assert st.run_effort == "medium"
        st.effort = "max"
        LedgerUI(b).header("r2", "p", model="claude-opus-5-5")
        assert st.run_effort == "max"

    def test_the_menu_stays_shut_while_the_agent_awaits_a_typed_answer(self, app_session):
        session, _history = app_session
        session.buf.text = "/tmp/capture"
        assert session.menus.palette_active()
        session.st.question = Future()
        assert not session.menus.palette_active()

    def test_quitting_drops_queued_prompts(self, app_session):
        session, _history = app_session
        session.st.queue = ["later"]
        session.quit()
        assert session.st.queue == []

    @pytest.mark.parametrize(
        ("mode", "engine"), [("agent", "run_agent_capture"), ("manual", "run_manual_capture"), ("engineer", "engineer_from_prompt")]
    )
    def test_the_chosen_model_is_saved_and_reaches_the_engine(self, app_session, mode, engine):
        session, _history = app_session
        session.st.mode = mode
        session.menus.set_model("claude-opus-5-5")
        context.config_manager.set.assert_called_with("claude_code_model", "claude-opus-5-5")
        with patch.object(session, "work") as work:
            session.start("jobs on example.com")
        with patch.object(engineering if engine == "engineer_from_prompt" else capture, engine) as run:
            work.call_args.args[0]()
        call_ = run.call_args
        assert (call_.kwargs["model"] if "model" in call_.kwargs else call_.args[1]) == "claude-opus-5-5"


class TestPortedScreens:
    def test_opencode_text_parts_stream_and_settle_before_each_step(self, session):
        _st, t, view, b = session
        from reverse_api.repl.opencode import OpenCodeLedgerUI

        ui = OpenCodeLedgerUI(b)
        ui.header("r1", "jobs", model="big-pickle", sdk="opencode", mode="engineer")
        ui.update_text("The jobs", "The jobs")
        ui.update_text("The jobs come from GraphQL.", " come from GraphQL.")
        ui.tool_start("bash", {"command": "ls"})
        ui.update_text("Now the client.", "Now the client.")
        ui.update_text("A second part.", "A second part.")
        ui.stop_streaming()
        view.flush_live()
        text = plain(t)
        assert text.index("The jobs come from GraphQL.") < text.index("01  run") < text.index("Now the client.") < text.index("A second part.")
        assert text.count("The jobs") == 1

    def test_an_opencode_client_without_a_card_says_where_it_is(self, session, tmp_path):
        _st, t, _view, b = session
        from reverse_api.repl.opencode import OpenCodeLedgerUI

        client = tmp_path / "api_client.py"
        client.write_text("x = 1\n")
        ui = OpenCodeLedgerUI(b)
        ui.session_summary({"input_tokens": 10, "estimated_cost_usd": 0.0})
        ui.success(str(client), None)
        ui.error("provider refused", unexpected=False)
        text = "".join(line.strip() for line in plain(t).splitlines())
        assert "└ in" in plain(t) and str(tmp_path) in text and "provider refused" in text

    def test_esc_ends_the_browsing_and_keeps_the_capture(self, app_session, tmp_path, monkeypatch):
        session, _history = app_session
        stopped: list[bool] = []
        session.bridge.on_stop = lambda: stopped.append(True)
        assert session.bridge.cancel() and stopped == [True] and session.bridge.on_stop is None
        session.bridge.stopping = False
        started = []

        class Browser:
            def __init__(self, **kwargs):
                self.stopped = False

            def stop(self):
                self.stopped = True

            def start(self, start_url=None):
                # The user presses esc while browsing.
                started.append(True)
                assert bridge_mod._bridge.on_stop is not None
                bridge_mod._bridge.cancel()
                return tmp_path / "recording.har"

        monkeypatch.setattr(bridge_mod, "_bridge", session.bridge)
        monkeypatch.setattr(capture, "_manual_browser", lambda _session: "rae")
        monkeypatch.setattr(capture, "_require_browser", lambda _own_chrome: None)
        with patch("reverse_api.browser.manual.ManualBrowser", Browser), patch.object(capture, "run_engineer") as engineer:
            result = capture.run_manual_capture(prompt="jobs", output_dir=str(tmp_path))
        engineer.assert_not_called()
        assert started and result["error"] == "interrupted" and session.bridge.on_stop is None

    def test_esc_while_a_finished_capture_is_saved_starts_no_engineering(self, app_session, tmp_path, monkeypatch):
        session, _history = app_session
        har = tmp_path / "recording.har"

        class Browser:
            stopped, har_path = False, har

            def __init__(self, **_kwargs):
                pass

            def stop(self):
                pass

            def start(self, start_url=None):
                session.bridge.cancel()  # the window is closed already: the browsing did not end by this
                return har

        monkeypatch.setattr(bridge_mod, "_bridge", session.bridge)
        monkeypatch.setattr(capture, "_manual_browser", lambda _session: "rae")
        monkeypatch.setattr(capture, "_require_browser", lambda _own_chrome: None)
        with patch("reverse_api.browser.manual.ManualBrowser", Browser), patch.object(capture, "run_engineer") as engineer:
            result = capture.run_manual_capture(prompt="jobs", output_dir=str(tmp_path))
        engineer.assert_not_called()
        assert result["error"] == "interrupted" and result["run_id"]

    def test_a_stop_asked_before_an_engine_starts_stops_it(self, app_session):
        session, _history = app_session

        async def engine():
            session.bridge.bind_task()
            await asyncio.sleep(5)

        session.bridge.on_stop = lambda: None
        assert session.bridge.cancel()
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(engine())

    def test_the_manual_browser_sets_no_signal_handler_in_the_session(self, tmp_path, monkeypatch):
        from reverse_api.browser import manual as browser

        monkeypatch.setattr(bridge_mod, "_bridge", MagicMock())
        monkeypatch.setattr(browser.ManualBrowser, "_record", MagicMock(side_effect=RuntimeError("no browser")))
        with patch.object(browser.signal, "signal") as set_handler, pytest.raises(RuntimeError):
            browser.ManualBrowser(run_id="r1", prompt="jobs", output_dir=str(tmp_path)).start()
        set_handler.assert_not_called()

    def test_opencode_parts_are_told_apart_by_their_id(self, session):
        _st, t, view, b = session
        from reverse_api.repl.opencode import OpenCodeLedgerUI

        ui = OpenCodeLedgerUI(b)
        ui.update_text("Done", "Done", part_id="p1")
        ui.update_text("Done", "Done", part_id="p2")
        ui.update_text("Done checking", " checking", part_id="p3")
        ui.stop_streaming()
        view.flush_live()
        assert plain(t).count("Done") == 3


def test_an_update_is_only_a_newer_release():
    response = MagicMock(status_code=200)
    response.json.return_value = {"info": {"version": "0.14.0"}}
    with patch("httpx2.get", return_value=response), patch.object(updates, "__version__", "0.15.0"):
        assert updates.check_for_updates() is None
    response.json.return_value = {"info": {"version": "0.15.1"}}
    with patch("httpx2.get", return_value=response), patch.object(updates, "__version__", "0.15.0"):
        assert updates.check_for_updates() == "update available: 0.15.0 → 0.15.1  (rae update)"
    assert updates.version_key("0.10.0") > updates.version_key("0.9.3")
    assert updates.version_key("0.15.0") > updates.version_key("0.15.0rc1") > updates.version_key("0.15.0.dev1")
    assert updates.version_key("0.15.0.dev2") > updates.version_key("0.15.0.dev1")
    assert updates.version_key("0.15.0rc1") > updates.version_key("0.15.0rc1.dev1")
    assert updates.version_key("0.15.0.post1") > updates.version_key("0.15.0.post1.dev1") > updates.version_key("0.15.0")
    assert updates.version_key("0.19.0.post1") > updates.version_key("0.19.0.post0") > updates.version_key("0.19.0.post0.dev1")
    assert updates.version_key("0.19.0.post0.dev1") > updates.version_key("0.19.0") > updates.version_key("0.19.0rc1.post0")
    assert updates.version_key("0.19.0rc1.post0") > updates.version_key("0.19.0rc1.post0.dev1") > updates.version_key("0.19.0rc1")


def test_a_kill_quits_the_session_like_ctrl_d(app_session):

    session, _history = app_session
    loop = MagicMock()
    with patch("reverse_api.repl.app.asyncio.get_running_loop", return_value=loop), patch.object(session.screen, "build") as build:
        build.return_value.run_async = AsyncMock()
        asyncio.run(session.run())
    handlers = {c.args[0]: c.args[1] for c in loop.add_signal_handler.call_args_list}
    assert handlers.get(signal.SIGTERM) == session.quit_on_kill
    if hasattr(signal, "SIGHUP"):
        assert handlers.get(signal.SIGHUP) == session.quit_on_kill


class TestSelection:
    """Dragging over the conversation selects its text and copies it on release."""

    @staticmethod
    def mouse(kind: MouseEventType, x: int, y: int, button: MouseButton = MouseButton.LEFT) -> MouseEvent:
        return MouseEvent(position=Point(x=x, y=y), event_type=kind, button=button, modifiers=frozenset())

    @staticmethod
    def status(session: Any) -> str:
        return "".join(text for _, text in session.view.bar.status())

    @pytest.fixture
    def shown(self, app_session, monkeypatch):
        """A session showing two notices, copying at once; returns (session, copies, screen row of each notice)."""

        session, _history = app_session
        session.loop = Loop()
        copies: list[str] = []
        monkeypatch.setattr(repl_screen.clipboard, "copy", lambda text, write_raw: copies.append(text))
        session.screen.copier = MagicMock(submit=lambda copy: copy())
        session.view.notice("GET /api/jobs returned 200")
        session.view.notice("the client is ready")
        session.screen.transcript_view(MagicMock(render_info=None))
        texts = [text_of(line) for line in session.screen.view_lines]
        rows = [next(i for i, t in enumerate(texts) if needle in t) - session.screen.view_start for needle in ("GET /api", "the client")]
        return session, copies, rows

    def test_a_drag_copies_what_it_went_over_and_stays_highlighted(self, shown):
        session, copies, (row, _) = shown
        start = text_of(session.screen.view_lines[session.screen.view_start + row]).index("GET")
        assert session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, start, row)) is False, "a click may still open a link"
        assert session.screen.drag(self.mouse(MouseEventType.MOUSE_MOVE, start + 5, row))
        assert session.screen.drag(self.mouse(MouseEventType.MOUSE_UP, start + 12, row))
        assert copies == ["GET /api/jobs"]
        drawn = session.screen.transcript_view(MagicMock(render_info=None))
        assert "".join(text for style, text, *_ in drawn if "reverse" in style) == "GET /api/jobs"
        assert "copied 13 characters" in self.status(session)

    def test_a_drag_over_lines_copies_each_row_without_its_padding(self, shown):
        session, copies, (first, second) = shown
        session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, 30, second))
        session.screen.drag(self.mouse(MouseEventType.MOUSE_MOVE, 3, first))
        session.screen.drag(self.mouse(MouseEventType.MOUSE_UP, 3, first))
        assert copies == ["GET /api/jobs returned 200\n" + "\n" * (second - first - 1) + "   the client is ready"]
        assert "lines" in self.status(session)

    def test_a_click_without_a_drag_leaves_links_to_open(self, shown):
        session, copies, (row, _) = shown
        assert session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, 5, row)) is False
        assert session.screen.drag(self.mouse(MouseEventType.MOUSE_UP, 5, row)) is False
        assert session.screen.selection is None and copies == []

    def test_a_drag_let_go_under_the_conversation_copies_to_the_end_of_its_last_line(self, shown):
        session, copies, (_, row) = shown
        start = text_of(session.screen.view_lines[session.screen.view_start + row]).index("the client")
        session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, start, row))
        session.screen.drag(self.mouse(MouseEventType.MOUSE_MOVE, start + 3, row))
        assert session.screen.drag_below(self.mouse(MouseEventType.MOUSE_MOVE, 2, 0)), "the input bar passes the drag on"
        assert copies == []
        assert session.screen.drag_below(self.mouse(MouseEventType.MOUSE_UP, 2, 0))
        assert copies == ["the client is ready"] and not session.screen.selection.dragging

    def test_the_rest_of_the_screen_leaves_its_own_mouse_events_alone_without_a_drag(self, shown):
        session, _copies, _rows = shown
        assert session.screen.drag_below(self.mouse(MouseEventType.MOUSE_UP, 2, 0)) is False

    def test_a_release_the_session_missed_ends_the_drag_on_the_next_move(self, shown):
        session, copies, (row, _) = shown
        session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, 3, row))
        session.screen.drag(self.mouse(MouseEventType.MOUSE_MOVE, 8, row))
        assert session.screen.drag(self.mouse(MouseEventType.MOUSE_MOVE, 20, row, MouseButton.NONE))
        assert copies == ["GET /a"]

    def test_the_clipboard_is_written_off_the_apps_loop(self, app_session, monkeypatch):

        session, _history = app_session
        session.screen.copier = MagicMock()
        monkeypatch.setattr(repl_screen.clipboard, "copy", MagicMock())
        session.view.notice("GET /api/jobs")
        session.screen.transcript_view(MagicMock(render_info=None))
        row = next(i for i, line in enumerate(session.screen.view_lines) if "GET" in text_of(line)) - session.screen.view_start
        session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, 3, row))
        session.screen.drag(self.mouse(MouseEventType.MOUSE_UP, 9, row))
        assert session.screen.copier.submit.call_count == 1 and not repl_screen.clipboard.copy.called

    def test_copies_land_in_order_and_skip_a_selection_already_replaced(self, app_session, monkeypatch):

        session, _history = app_session
        session.loop = Loop()
        first_running, release = threading.Event(), threading.Event()
        landed: list[str] = []

        def slow_first(text: str, write_raw: Any) -> None:
            if not landed:
                first_running.set()
                release.wait(5)
            landed.append(text)

        monkeypatch.setattr(repl_screen.clipboard, "copy", slow_first)
        for word in ("one", "two", "three"):
            session.view.notice(word)
        session.screen.transcript_view(MagicMock(render_info=None))

        def select(word: str) -> None:
            i = next(i for i, line in enumerate(session.screen.view_lines) if text_of(line).strip() == word)
            start = text_of(session.screen.view_lines[i]).index(word)
            session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, start, i - session.screen.view_start))
            session.screen.drag(self.mouse(MouseEventType.MOUSE_UP, start + len(word) - 1, i - session.screen.view_start))

        select("one")
        assert first_running.wait(5)
        select("two")
        select("three")
        release.set()
        session.screen.copier.shutdown(wait=True)
        assert landed == ["one", "three"], "two was replaced before its turn came"

    def test_typing_or_a_new_width_drops_the_selection(self, shown, monkeypatch):
        session, _copies, (row, _) = shown
        session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, 3, row))
        session.buf.insert_text("x")
        assert session.screen.selection is None
        session.screen.drag(self.mouse(MouseEventType.MOUSE_DOWN, 3, row))
        monkeypatch.setattr("reverse_api.repl.screen.width", lambda: session.screen.view_width + 10)
        session.screen.transcript_view(MagicMock(render_info=None))
        assert session.screen.selection is None

    @staticmethod
    def on_screen(session: Any, height: int = 60) -> Any:
        """Draws the conversation through prompt_toolkit's own window, which hands its control character indexes
        rather than screen columns; returns the screen and a function that sends a mouse event to a cell."""
        from prompt_toolkit.application import Application
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.input.base import DummyInput
        from prompt_toolkit.layout import Layout, Window
        from prompt_toolkit.layout.mouse_handlers import MouseHandlers
        from prompt_toolkit.layout.screen import Screen, WritePosition
        from prompt_toolkit.output.base import DummyOutput

        from reverse_api.repl.style import width

        window = Window(wrap_lines=False)
        window.content = TranscriptControl(lambda: session.screen.transcript_view(window), session.screen.scroll, session.screen.drag)
        app = Application(layout=Layout(window), input=DummyInput(), output=DummyOutput())
        with set_app(app):
            for _ in range(2):  # the second pass sizes the conversation to the window the first one measured
                screen, handlers = Screen(), MouseHandlers()
                window.write_to_screen(screen, handlers, WritePosition(xpos=0, ypos=0, width=width(), height=height), "", False, None)

        def send(kind: MouseEventType, x: int, y: int) -> None:
            with set_app(app):
                handlers.mouse_handlers[y][x](TestSelection.mouse(kind, x, y))

        return screen, send

    @staticmethod
    def find(screen: Any, char: str) -> tuple[int, int]:
        from reverse_api.repl.style import width

        return next((x, y) for y in range(60) for x in range(width()) if screen.data_buffer[y][x].char == char)

    def test_wide_characters_copy_what_was_under_the_pointer_on_screen(self, shown):
        session, copies, _rows = shown
        session.view.notice("日本 ok")
        session.view.out("")
        screen, send = self.on_screen(session)
        (hon, y), (k, _) = self.find(screen, "本"), self.find(screen, "k")
        send(MouseEventType.MOUSE_DOWN, hon + 1, y)  # the right half of 本
        send(MouseEventType.MOUSE_MOVE, k, y)
        send(MouseEventType.MOUSE_UP, k, y)
        assert copies == ["本 ok"]

    def test_a_drag_onto_a_blank_line_stays_where_the_pointer_is(self, shown):
        session, copies, (_, client) = shown
        screen, send = self.on_screen(session)
        x, y = self.find(screen, "G")  # GET /api/jobs returned 200
        blank = client + 1  # the blank line between the conversation and the bar
        assert not text_of(session.screen.view_lines[session.screen.view_start + blank])
        send(MouseEventType.MOUSE_DOWN, x, y)
        send(MouseEventType.MOUSE_MOVE, 4, blank)
        send(MouseEventType.MOUSE_UP, 4, blank)
        assert copies == ["GET /api/jobs returned 200\n   the client is ready"], "not the header above it"

    def test_the_control_hands_a_selection_its_events_and_links_the_rest(self):
        events: list[MouseEventType] = []
        control = TranscriptControl(lambda: FormattedText([]), on_scroll=lambda _: None, on_drag=lambda e: events.append(e.event_type) or True)
        assert control.mouse_handler(self.mouse(MouseEventType.MOUSE_MOVE, 1, 0)) is None
        assert events == [MouseEventType.MOUSE_MOVE]


def test_a_selection_picks_characters_not_screen_columns():
    assert selected_text([[("", "日本 ok")]], Selection((0, 1), (0, 4))) == "本 ok"


def test_a_highlight_keeps_the_link_under_it():
    handler = MagicMock()
    out = highlight([("fg:red", "ab", handler)], 1, None)
    assert out == [("fg:red", "a", handler), ("fg:red reverse", "b", handler)]


class TestInputKeys:
    """Option+Delete reaches the input bar as Esc then Delete, through the session's own key bindings."""

    @pytest.fixture
    def built(self, app_session, monkeypatch):
        """The session and its app, on a dummy terminal: a Windows runner has no console to draw on."""
        from prompt_toolkit.application.current import create_app_session
        from prompt_toolkit.input.base import DummyInput
        from prompt_toolkit.output.base import DummyOutput


        session, _history = app_session
        monkeypatch.setattr(repl_screen, "create_output", lambda stdout: DummyOutput())
        with create_app_session(input=DummyInput(), output=DummyOutput()):
            yield session, session.screen.build()

    @staticmethod
    def press(app: Any, *keys: Any) -> None:
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.key_binding.key_processor import KeyPress

        with set_app(app):
            app.key_processor.feed_multiple([KeyPress(key, data) for key, data in keys])
            app.key_processor.process_keys()

    async def test_option_delete_deletes_the_word_before_the_cursor(self, built):
        from prompt_toolkit.keys import Keys

        session, app = built
        session.buf.insert_text("fetch all jobs at browserbase")
        self.press(app, (Keys.Escape, "\x1b"), (Keys.Backspace, "\x7f"))
        assert session.buf.text == "fetch all jobs at "

    async def test_option_delete_on_an_empty_bar_leaves_the_run_going(self, built, monkeypatch):
        from prompt_toolkit.keys import Keys

        session, app = built
        session.st.running = True
        stop = MagicMock()
        monkeypatch.setattr(session, "stop", stop)
        self.press(app, (Keys.Escape, "\x1b"), (Keys.Backspace, "\x7f"))
        stop.assert_not_called()

    async def test_a_lone_esc_still_stops_the_run_at_once(self, built, monkeypatch):
        from prompt_toolkit.application.current import set_app
        from prompt_toolkit.key_binding.key_processor import KeyPress
        from prompt_toolkit.keys import Keys

        from reverse_api.repl.screen import ESC_WAIT

        session, app = built
        session.st.running = True
        stop = MagicMock()
        monkeypatch.setattr(session, "stop", stop)
        with set_app(app):
            app.key_processor.feed(KeyPress(Keys.Escape, "\x1b"))
            app.key_processor.process_keys()
            stop.assert_not_called()  # it could still be Option+something
            await asyncio.sleep(ESC_WAIT * 4)
        stop.assert_called_once()

    def test_the_terminal_reader_waits_as_briefly_for_the_key_after_esc(self, built):
        """The reader's own wait for what follows a lone Esc, which keys fed to the key processor never reach."""
        from reverse_api.repl.screen import ESC_WAIT

        _session, app = built
        assert app.ttimeoutlen == ESC_WAIT == app.timeoutlen


def test_opencode_browser_tools_read_as_the_browser_tools_they_are():
    from reverse_api.repl.describe import short_name

    # OpenCode names them after the server, registered under the run's id (an older OpenCode used the session's).
    assert short_name("playwright-0f3a9c2b7d41_browser_navigate") == short_name("browser_navigate")
    assert short_name("chrome-devtools-0f3a9c2b7d41_navigate_page") == short_name("navigate_page")
    # A resumed run's browser stretch registers its server with the stretch's own id.
    assert short_name("chrome-devtools-0f3a9c2b7d41-1766300000-a1b2c3_navigate_page") == short_name("navigate_page")


TYPED = "typed-" + secrets.token_hex(6)  # what the agent types, made up for each run of the tests


@pytest.mark.parametrize(
    "name,args,shown",
    [
        ("fill", {"pageId": 1, "uid": "e12", "value": TYPED}, "e12"),
        ("browser_type", {"element": "Password textbox", "ref": "e3", "text": TYPED}, "Password textbox"),
        ("fill_form", {"elements": [{"uid": "e1", "value": TYPED}]}, "a form"),
        ("browser_fill_form", {"fields": [{"ref": "e1", "value": TYPED}]}, "a form"),
        ("type_text", {"text": TYPED}, "a field"),
        ("press_key", {"key": "Enter"}, "Enter"),
    ],
)
def test_a_typing_step_names_the_field_and_never_the_text(name, args, shown):
    from reverse_api.repl.describe import describe

    verb, target, *_ = describe(name, args)
    assert (verb, target) == ("type", shown) and TYPED not in target
    assert short_name("playwright-ses_abc123_browser_snapshot") == short_name("browser_snapshot")


@pytest.mark.parametrize(
    "name,args",
    [
        ("mcp__playwright__browser_type", {"element": "Password", "ref": "e3", "text": TYPED}),
        ("mcp__chrome-devtools__fill", {"uid": "e1", "value": TYPED}),
        ("mcp__chrome-devtools__fill_form", {"elements": [{"uid": "e1", "value": TYPED}]}),
        ("mcp__other__send", {"arguments": '{"text": "' + TYPED + '"}'}),
        ("browser_type", {"element": "Password", "text": TYPED}),
        ("Bash", {"command": f"agent-browser --session a fill @e1 '{TYPED}'"}),
        ("Bash", {"command": f'agent-browser find label "Pass word" fill "a;{TYPED}" && ls'}),
        ("Bash", {"command": f"cd x; agent-browser type '#pw' it's{TYPED}"}),
        ("Bash", {"command": f'agent-browser batch "fill @e1 {TYPED}"'}),
        ("Bash", {"command": f"agent-browser fill @e1 a\\&{TYPED}"}),
    ],
)
def test_the_terminal_never_shows_what_the_agent_typed(name, args):
    from io import StringIO

    from rich.console import Console

    from reverse_api.ui.inputs import types_text
    from reverse_api.ui.opencode import OpenCodeUI
    from reverse_api.ui.terminal import ClaudeUI

    for display in (ClaudeUI, OpenCodeUI):
        ui = display()
        ui.console = Console(file=StringIO(), width=300)
        ui.tool_start(name, args)
        if types_text(name):
            ui.tool_result(name, False, f"await page.locator('#pw').fill('{TYPED}');")
            ui.tool_result(name, True, f"fill('{TYPED}') timed out")
        assert TYPED not in ui.console.file.getvalue()


def test_the_session_never_shows_what_the_agent_typed(session):
    from reverse_api.repl.describe import describe

    _, transcript, _, bridge = session
    ui = LedgerUI(bridge)
    ui.tool_start("mcp__playwright__browser_type", {"element": "Password", "text": TYPED})
    ui.tool_result("mcp__playwright__browser_type", False, f"await page.locator('#pw').fill('{TYPED}');")
    ui.tool_result("mcp__playwright__browser_type", True, f"fill('{TYPED}') timed out")
    assert TYPED not in plain(transcript)
    for name, args in (("mystery_tool", {"text": TYPED, "secret": TYPED}), ("Bash", {"command": f"agent-browser fill @e1 {TYPED}"})):
        assert TYPED not in str(describe(name, args))


def test_commands_that_type_nothing_are_shown_whole():
    from reverse_api.ui.inputs import shown_command

    for command in ("agent-browser open https://a.dev && ls", "python fill it.py", "agent-browser snapshot -i"):
        assert shown_command(command) == command
    assert shown_command("agent-browser fill @e1 x && ls") == "agent-browser fill …"


def test_code_blocks_keep_the_terminal_background():
    from rich.markdown import Markdown

    from reverse_api.repl.style import CODE_THEME

    buf = io.StringIO()
    Console(file=buf, force_terminal=True, color_system="truecolor", width=60).print(
        Markdown("```bash\npython api_client.py --limit 10\n```", code_theme=CODE_THEME)
    )
    out = buf.getvalue()
    assert "api_client.py" in out
    assert "\x1b[48;" not in out and ";48;" not in out
