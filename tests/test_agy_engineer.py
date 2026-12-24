"""The Antigravity CLI backend, on events shaped as `agy` 1.6 writes them (mocked subprocess, no real model call)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reverse_api.engines.agy.agent import AgyAutoEngineer
from reverse_api.engines.agy.engineer import AgyEngineer, parse_event, user_message
from reverse_api.engines.agy.program import AGY_BIN_ENV, agy_binary
from reverse_api.engines.agy.servers import BrowserServerEntry, reclaim_left_servers
from reverse_api.engines.registry import SDKS


@pytest.fixture(autouse=True)
def stops(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The fake processes here have no real group to stop; tests/test_runtime_commands.py stops real ones."""
    stop = AsyncMock()
    monkeypatch.setattr("reverse_api.engines.agy.engineer.stop_process_tree", stop)
    return stop


@pytest.fixture
def har_path(tmp_path: Path) -> Path:
    p = tmp_path / "har" / "run123" / "recording.har"
    p.parent.mkdir(parents=True)
    p.write_text('{"log":{"entries":[]}}')
    return p


class FakeStdin:
    def __init__(self) -> None:
        self.written = b""

    def write(self, data: bytes) -> None:
        self.written += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        return None


class FakeStream:
    def __init__(self, lines: list[bytes] | None = None, err: bytes = b"") -> None:
        self._lines = list(lines or [])
        self._err = err

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""

    async def read(self, _size: int) -> bytes:
        err, self._err = self._err, b""
        return err


class FakeProc:
    def __init__(self, lines: list[bytes], returncode: int = 0, stderr: bytes = b"") -> None:
        self.stdout = FakeStream(lines)
        self.stderr = FakeStream(err=stderr)
        self.stdin = FakeStdin()
        self.returncode = returncode

    async def wait(self) -> int:
        return self.returncode

    def terminate(self) -> None:
        return None


def events(*items: dict[str, Any]) -> list[bytes]:
    return [(json.dumps(item) + "\n").encode() for item in items]


def step(index: int, step_type: str, state: str, **fields: Any) -> dict[str, Any]:
    update = {"conversation_id": "conv-1", "step_index": index, "state": state, "step_type": step_type, **fields}
    return {"event": "step_update", "step_update": update}


def result(status: str = "SUCCESS", **fields: Any) -> dict[str, Any]:
    usage = {"input_tokens": 18357, "output_tokens": 334, "thinking_tokens": 164, "cache_read_tokens": 23529, "total_tokens": 18691}
    return {"event": "result", "result": {"conversation_id": "conv-1", "status": status, "response": "done", "usage": usage, **fields}}


def make_engineer(har_path: Path, tmp_path: Path, **kwargs: Any) -> AgyEngineer:
    return AgyEngineer(
        run_id="run123",
        har_path=har_path,
        prompt="fetch the products with prices",
        output_dir=str(tmp_path),
        sdk="agy",
        interactive=False,
        verbose=False,
        **kwargs,
    )


def write_client(eng: AgyEngineer) -> Path:
    client = eng.scripts_dir / eng._get_client_filename()
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_text("# generated client\n")
    return client


def test_the_prompt_is_one_stdin_message():
    assert json.loads(user_message('say "hi" `now`')) == {"event": "user", "message": {"content": 'say "hi" `now`'}}


def test_parse_event_skips_what_is_not_an_event():
    assert parse_event("") is None and parse_event("Signing in...") is None and parse_event("[1]") is None
    assert parse_event('{"event": "init"}') == {"event": "init"}


def test_agy_binary_honours_the_override(tmp_path: Path):
    binary = tmp_path / "agy"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    with patch.dict("os.environ", {AGY_BIN_ENV: str(binary)}):
        assert agy_binary() == str(binary)
    with patch.dict("os.environ", {AGY_BIN_ENV: str(tmp_path / "missing")}):
        assert agy_binary() is None


def test_argv_reads_the_prompt_from_stdin_and_skips_approvals(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path, agy_model="gemini-4-neon-high")
    with patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/local/bin/agy"):
        argv = eng._argv(None)
        assert argv[0] == "/usr/local/bin/agy" and argv[-1] == "-p="
        assert argv[argv.index("--input-format") + 1] == "stream-json" and argv[argv.index("--output-format") + 1] == "stream-json"
        assert "--dangerously-skip-permissions" in argv
        assert argv[argv.index("--add-dir") + 1] == str(har_path.parent)  # the capture is outside the scripts folder
        assert argv[argv.index("--model") + 1] == "gemini-4-neon-high"
        assert "--conversation" not in argv
        resumed = eng._argv("conv-1")
        assert resumed[resumed.index("--conversation") + 1] == "conv-1"


def test_argv_without_a_model_keeps_the_accounts_default(har_path: Path, tmp_path: Path):
    with patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"):
        assert "--model" not in make_engineer(har_path, tmp_path)._argv(None)


async def test_a_run_writes_the_client_and_reports_tools_text_and_usage(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    client = write_client(eng)
    running = {"name": "run_command", "parameters": {"CommandLine": "python api_client.py"}}
    proc = FakeProc(
        events(
            {"event": "init", "conversation_id": "conv-1", "init": {"cwd": str(eng.scripts_dir), "tools": ["run_command"]}},
            step(0, "user_input", "DONE"),
            step(1, "agent_response", "ACTIVE", text_delta="reading the "),
            step(1, "agent_response", "DONE", text_delta="HAR"),
            step(2, "tool", "ACTIVE", tool_name="run_command", tool_info=running),
            step(2, "tool", "ACTIVE", tool_name="run_command", tool_info=running),
            step(2, "tool", "DONE", tool_name="run_command", tool_info={"name": "run_command", "output": "Command exited with code 0."}),
            step(3, "agent_response", "DONE", text_delta="client written"),
            result(),
        )
    )
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)) as spawn,
    ):
        out = await eng.analyze_and_generate()

    assert spawn.call_args.kwargs["cwd"] == str(eng.scripts_dir)
    if sys.platform != "win32":
        assert spawn.call_args.kwargs["start_new_session"] is True  # its tools are stopped with it
    assert b"fetch the products with prices" in proc.stdin.written  # the prompt travels on stdin
    assert out is not None and out["script_path"] == str(client) and out["session_id"] == "conv-1"
    usage = out["usage"]
    assert (usage["input_tokens"], usage["output_tokens"], usage["reasoning_tokens"], usage["cache_read_input_tokens"]) == (18357, 334, 164, 23529)
    assert usage["estimated_cost_usd"] == 0.0  # the agy subscription pays
    saved = eng.message_store.load()
    assert [m["content"]["name"] for m in saved if m["type"] == "tool_start"] == ["run_command"]  # once, however often it is ACTIVE
    results = [m["content"] for m in saved if m["type"] == "tool_result"]
    assert len(results) == 1 and results[0]["is_error"] is False
    thinking = [m["content"] for m in saved if m["type"] == "thinking"]
    assert "reading the HAR" in thinking and "client written" in thinking


async def test_a_failed_result_is_the_runs_error(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    write_client(eng)  # left by an earlier run: a failed turn must not pass for a finished one
    proc = FakeProc(events({"event": "init", "conversation_id": "conv-1"}, result("ERROR", error="quota exhausted")))
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        assert await eng.analyze_and_generate() is None
    assert any(m["type"] == "error" and "quota exhausted" in m["content"] for m in eng.message_store.load())


async def test_a_turn_without_a_result_did_not_finish(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    write_client(eng)
    proc = FakeProc(events({"event": "init", "conversation_id": "conv-1"}, step(1, "agent_response", "ACTIVE", text_delta="half")))
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        assert await eng._one_turn("p", None) == {"error": "agy ended without a result event (the turn did not finish)"}


async def test_a_nonzero_exit_reports_what_agy_said(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    proc = FakeProc([], returncode=1, stderr=b"Error: not signed in, run agy login")
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        assert await eng._one_turn("p", None) == {"error": "Error: not signed in, run agy login"}


async def test_a_missing_cli_stops_before_anything_starts(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value=None),
        patch("asyncio.create_subprocess_exec", new=AsyncMock()) as spawn,
    ):
        assert await eng.analyze_and_generate() is None
    spawn.assert_not_called()


def test_agy_drives_the_browser_too_and_takes_its_model_from_the_settings():
    spec = SDKS["agy"]
    assert spec.agent_class() is AgyAutoEngineer
    assert spec.model_for_engineer({"agy_model": "gemini-4-carbon-high"}, "claude-opus-5-5", None) == "gemini-4-carbon-high"
    assert spec.options({}, "agy default", None) == {"agy_model": None}
    with patch("reverse_api.engines.agy.program.agy_binary", return_value=None):
        assert "agy login" in spec.check({})["message"]


class Endless:
    """A stdout that repeats its lines forever, or blocks forever with none."""

    def __init__(self, *lines: bytes | None) -> None:
        self.lines = [line for line in lines if line is not None]
        self.count = 0

    async def readline(self) -> bytes:
        await asyncio.sleep(0.01 if self.lines else 3600)
        self.count += 1
        return self.lines[self.count % len(self.lines)]

    async def read(self, _size: int) -> bytes:
        return b""


async def test_the_same_update_over_and_over_is_no_progress(har_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("reverse_api.engines.agy.engineer.STREAM_TIMEOUT_S", 0.3)
    eng = make_engineer(har_path, tmp_path)
    proc = FakeProc([])
    stuck = json.dumps(step(2, "tool", "ACTIVE", tool_name="run_command")).encode() + b"\n"
    proc.stdout = Endless(stuck, b"\n")  # type: ignore[assignment]  # blank lines between the repeats are no progress either
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        assert (await eng._one_turn("p", None))["error"].startswith("agy made no progress")


async def test_a_cancelled_turn_stops_agy_and_what_it_started(har_path: Path, tmp_path: Path, stops: AsyncMock):
    eng = make_engineer(har_path, tmp_path)
    proc = FakeProc([], returncode=None)  # type: ignore[arg-type]
    proc.stdout = Endless(None)  # type: ignore[assignment]
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        turn = asyncio.create_task(eng._one_turn("p", None))
        await asyncio.sleep(0.05)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
    stops.assert_awaited_with(proc)


async def test_a_finished_turn_also_stops_what_agy_left_running(har_path: Path, tmp_path: Path, stops: AsyncMock):
    eng = make_engineer(har_path, tmp_path)
    proc = FakeProc(events(result()))
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        assert await eng._one_turn("p", None) == {}
    stops.assert_awaited_with(proc)


async def test_a_turn_that_keeps_changing_runs_past_the_silence_limit(har_path: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("reverse_api.engines.agy.engineer.STREAM_TIMEOUT_S", 0.2)
    eng = make_engineer(har_path, tmp_path)

    class Slow(FakeStream):
        async def readline(self) -> bytes:
            await asyncio.sleep(0.05)
            return await super().readline()

    lines = events(*(step(i, "agent_response", "ACTIVE", text_delta=f"{i} ") for i in range(16)), result())
    proc = FakeProc([])
    proc.stdout = Slow(lines)  # 0.8 s of changing events, four times the limit
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        assert await asyncio.wait_for(eng._one_turn("p", None), timeout=10) == {}


def test_a_relative_override_is_made_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    (tmp_path / "bin").mkdir()
    binary = tmp_path / "bin" / "agy"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(AGY_BIN_ENV, "./bin/agy")
    assert agy_binary() == str(binary)


async def test_a_fresh_run_does_not_pass_off_an_old_client_as_its_own(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path, is_fresh=True)
    write_client(eng)  # an earlier run's, which this turn leaves as it is
    proc = FakeProc(events({"event": "init", "conversation_id": "conv-1"}, result(response="Which endpoint do you want?")))
    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(return_value=proc)),
    ):
        assert await eng.analyze_and_generate() is None
    saved = eng.message_store.load()
    assert any(m["type"] == "error" and "without rewriting" in m["content"] for m in saved)
    assert any(m["type"] == "thinking" and "Which endpoint" in m["content"] for m in saved)  # a reply sent whole still shows


async def test_a_tool_step_keeps_whichever_name_it_was_given(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    eng._step({"step_index": 4, "state": "ACTIVE", "step_type": "tool", "tool_name": "read_file", "tool_info": {"parameters": {}}})
    eng._step({"step_index": 4, "state": "DONE", "step_type": "tool", "tool_info": {"output": "ok"}})
    eng._step({"step_index": 5, "state": "ACTIVE", "step_type": "tool", "tool_info": {"parameters": {}}})
    eng._step({"step_index": 5, "state": "DONE", "step_type": "tool", "tool_name": "write_file", "tool_info": {"output": "ok"}})
    assert [m["content"]["name"] for m in eng.message_store.load() if m["type"] == "tool_result"] == ["read_file", "write_file"]


async def test_a_call_to_an_mcp_server_is_named_after_the_servers_own_tool(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    given = {"parameters": {"ServerName": "rae-browser-run1", "ToolName": "browser_navigate", "Arguments": {"url": "https://a.example"}}}
    eng._step({"step_index": 4, "state": "ACTIVE", "step_type": "tool", "tool_name": "call_mcp_tool", "tool_info": given})
    eng._step({"step_index": 4, "state": "DONE", "step_type": "tool", "tool_name": "call_mcp_tool", "tool_info": {"output": "ok"}})
    start, result = (m["content"] for m in eng.message_store.load() if m["type"].startswith("tool_"))
    assert start["name"] == result["name"] == "mcp__rae-browser-run1__browser_navigate"
    assert start["input"] == {"url": "https://a.example"}


async def test_an_mcp_call_keeps_the_best_name_its_steps_gave(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    full = {"parameters": {"ServerName": "rae-browser-run1", "ToolName": "browser_click", "Arguments": {}}}

    def step(index: int, state: str, info: dict) -> None:
        eng._step({"step_index": index, "state": state, "step_type": "tool", "tool_name": "call_mcp_tool", "tool_info": info})

    step(1, "ACTIVE", {"parameters": {"ServerName": "rae-browser-run1"}})  # never named
    step(1, "DONE", {"output": "ok"})
    step(2, "ACTIVE", {})  # named by a later step
    step(2, "ACTIVE", full)
    step(2, "DONE", {"output": "ok"})
    step(3, "ACTIVE", full)  # its end names half of it
    step(3, "DONE", {"output": "ok", "parameters": {"ToolName": "browser_click"}})
    names = [m["content"]["name"] for m in eng.message_store.load() if m["type"] == "tool_result"]
    assert names == ["call_mcp_tool", "mcp__rae-browser-run1__browser_click", "mcp__rae-browser-run1__browser_click"]


async def test_an_empty_text_step_does_not_hide_the_reply(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    eng._step({"step_index": 1, "state": "DONE", "step_type": "agent_response", "text_delta": ""})
    eng._dispatch(result(response="Which endpoint do you want?"))
    assert any(m["type"] == "thinking" and "Which endpoint" in m["content"] for m in eng.message_store.load())


async def test_an_interrupted_run_keeps_what_its_later_turns_spent(har_path: Path, tmp_path: Path):
    eng = make_engineer(har_path, tmp_path)
    eng.interactive = True
    write_client(eng)
    turns = [FakeProc(events(result())), FakeProc(events(result("ERROR", error="busy")))]
    follow_ups = iter(["again", "once more"])

    async def follow_up() -> str:
        reply = next(follow_ups)
        if reply == "once more":
            raise KeyboardInterrupt
        return reply

    with (
        patch("reverse_api.engines.agy.program.agy_binary", return_value="/usr/bin/agy"),
        patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=turns)),
        patch.object(eng, "_prompt_follow_up", new=follow_up),
    ):
        with pytest.raises(KeyboardInterrupt) as stopped:
            await eng.analyze_and_generate()
    assert stopped.value.partial_result["usage"]["input_tokens"] == 2 * 18357  # type: ignore[attr-defined]


def test_an_sdk_name_in_another_case_does_not_take_agys_model(monkeypatch: pytest.MonkeyPatch):
    from reverse_api.engines.models import default_model_for_configured_sdk
    from reverse_api.runs import context

    monkeypatch.setattr(context.config_manager, "config", {**context.config_manager.config, "agy_model": "gemini-4-neon-high"})
    # "AGY" is not an sdk name, so the run is Claude's, and so is its model.
    assert default_model_for_configured_sdk("AGY") == SDKS["claude"].configured_model(context.config_manager)



class FakeAgyMcp:
    """`agy mcp` at the subprocess boundary, with a configuration of its own."""

    def __init__(self) -> None:
        self.servers: dict[str, str] = {}
        self.calls: list[list[str]] = []
        self.fail_remove = 0
        self.slow_add: float = 0.0
        self.add_started = threading.Event()
        self.add_done = threading.Event()
        self.release_add: threading.Event | None = None  # when set, an add waits for it
        self.options: list[dict[str, Any]] = []

    def __call__(self, argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        args = argv[2:]  # agy mcp ...
        self.calls.append(args)
        self.options.append(options)
        if args[0] == "list":
            rows = "".join(f"{name}  stdio  enabled  {cmd}\n" for name, cmd in self.servers.items())
            return subprocess.CompletedProcess(argv, 0, ("NAME  TYPE  STATUS  COMMAND/URL\n" + rows) if rows else "No MCP servers configured.\n", "")
        if args[0] == "add":
            import time

            self.add_started.set()
            time.sleep(self.slow_add)
            if self.release_add is not None:
                self.release_add.wait(10)
            name, command = args[1], args[3:]
            self.servers[name] = " ".join(command)  # saved, even when the caller stopped waiting
            self.add_done.set()
            return subprocess.CompletedProcess(argv, 0, f'Added MCP server "{name}" (stdio)', "")
        if args[0] == "remove":
            if self.fail_remove:
                self.fail_remove -= 1
                return subprocess.CompletedProcess(argv, 1, "", "Error: config is busy")
            self.servers.pop(args[1], None)
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)


def auto_engineer(tmp_path: Path, provider: str = "auto") -> AgyAutoEngineer:
    eng = AgyAutoEngineer(run_id="run9", prompt="capture the jobs api", output_dir=str(tmp_path / "runs"),
                          agent_provider=provider, headless=True, sdk="agy", interactive=False)
    eng.ui = MagicMock()
    return eng


async def gone(agy: FakeAgyMcp, tmp_path: Path, seconds: float = 5.0) -> bool:
    """Whether agy's configuration and rae's records empty within the time: a removal may finish after an interrupt."""
    folder = tmp_path / "app" / "agy-browser-servers"
    for _ in range(int(seconds / 0.02)):
        if not agy.servers and not (folder.exists() and any(folder.iterdir())):
            return True
        await asyncio.sleep(0.02)
    return False


class TestAgentMode:
    @pytest.fixture
    def agy(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeAgyMcp:
        fake = FakeAgyMcp()
        monkeypatch.setattr("reverse_api.engines.agy.servers.subprocess.run", fake)
        monkeypatch.setattr("reverse_api.engines.agy.program.agy_binary", lambda: "/usr/bin/agy")
        monkeypatch.setattr("reverse_api.engines.agy.servers.get_app_dir", lambda: tmp_path / "app")
        monkeypatch.setattr("reverse_api.engines.agy.servers._tool_cache", lambda: tmp_path / "agy-cache")
        monkeypatch.setattr("reverse_api.engines.agent.node.node_command", lambda pkg, args: ["node", "/opt/rae mcp.js", *args])
        return fake

    def records(self, tmp_path: Path) -> list[str]:
        folder = tmp_path / "app" / "agy-browser-servers"
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    async def test_a_run_adds_its_server_tells_the_agent_and_removes_it_after(self, tmp_path: Path, agy: FakeAgyMcp):
        eng = auto_engineer(tmp_path)
        prompts: list[str] = []
        names: list[str] = []

        async def turn(_self: Any, prompt: str, resume: Any) -> dict[str, Any]:
            prompts.append(prompt)
            [name] = agy.servers  # registered while the turn runs
            names.append(name)
            (tmp_path / "agy-cache" / name).mkdir(parents=True)  # the tool copy agy keeps
            write_client(eng)
            return {}

        with patch.object(AgyEngineer, "_one_turn", new=turn):
            result = await eng.analyze_and_generate()
        assert result is not None and result["script_path"].endswith("api_client.py")
        [name] = names
        assert name.startswith("rae-browser-run9-")
        add = next(c for c in agy.calls if c[0] == "add")
        assert add == ["add", name, "--", "node", "/opt/rae mcp.js", *add[5:]] and "--save-har-path" in add  # the browser's own args
        assert f"Your browser is the MCP server `{name}`" in prompts[0]
        assert agy.servers == {} and not (tmp_path / "agy-cache" / name).exists() and self.records(tmp_path) == []

    @pytest.mark.parametrize("interrupts", [1, 2])
    async def test_interrupts_during_the_add_still_remove_the_server(self, tmp_path: Path, agy: FakeAgyMcp, interrupts: int):
        from concurrent.futures import ThreadPoolExecutor

        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))  # the add holds the only thread: the removal queues
        agy.release_add = threading.Event()
        eng = auto_engineer(tmp_path)
        run = asyncio.create_task(eng.analyze_and_generate())
        for _ in range(250):  # the add has started: the only thread is busy with it
            if agy.add_started.is_set():
                break
            await asyncio.sleep(0.02)
        assert agy.add_started.is_set()
        run.cancel()
        if interrupts == 2:
            await asyncio.sleep(0.05)  # the removal is now waiting for the thread
            run.cancel()  # a second Ctrl-C stops the wait...
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(run, 2)  # ...at once, while agy is still saving the server
            agy.release_add.set()
        else:
            agy.release_add.set()
            with pytest.raises(asyncio.CancelledError):
                await run
        assert agy.add_done.wait(5)  # agy finished saving it...
        assert await gone(agy, tmp_path)  # ...and it was removed all the same

    def test_an_add_that_comes_after_the_removal_adds_nothing(self, tmp_path: Path, agy: FakeAgyMcp):
        entry = BrowserServerEntry("late", ["node", "a.js"])
        assert entry.unregister()  # the run ended before its add got a thread
        assert entry.register() is not None and agy.servers == {} and not any(c[0] == "add" for c in agy.calls)

    def test_agy_runs_in_a_group_of_its_own_so_a_ctrl_c_does_not_cut_it_off(self, tmp_path: Path, agy: FakeAgyMcp):
        from reverse_api.engines.agy.servers import agy_mcp

        agy_mcp("list")
        if sys.platform == "win32":
            assert agy.options[-1]["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
        else:
            assert agy.options[-1]["start_new_session"] is True

    async def test_the_next_agent_run_removes_what_an_earlier_one_could_not(self, tmp_path: Path, agy: FakeAgyMcp, monkeypatch):
        agy.fail_remove = 1
        first = auto_engineer(tmp_path)

        async def turn(_self: Any, prompt: str, resume: Any) -> dict[str, Any]:
            write_client(first)
            return {}

        with patch.object(AgyEngineer, "_one_turn", new=turn):
            await first.analyze_and_generate()
        [left] = agy.servers
        monkeypatch.setattr(AgyAutoEngineer, "_browser_ready", lambda self: True)
        second = auto_engineer(tmp_path, provider="agent-browser")  # a run with no server of its own still cleans up
        seen: list[set[str]] = []

        async def converse(_self: Any) -> dict[str, Any]:
            seen.append(set(agy.servers))
            return {"script_path": "c"}

        with patch.object(AgyEngineer, "_converse", new=converse):
            await second.analyze_and_generate()
        assert seen == [set()] and left not in agy.servers

    async def test_a_resumed_run_is_told_its_own_server(self, tmp_path: Path, agy: FakeAgyMcp):
        eng = auto_engineer(tmp_path)
        eng.resume_session = "conv-1"  # the brief is not sent again, the server's name still is
        prompts: list[str] = []

        async def turn(_self: Any, prompt: str, resume: Any) -> dict[str, Any]:
            prompts.append(prompt)
            write_client(eng)
            return {}

        with (
            patch.object(AgyEngineer, "_one_turn", new=turn),
            patch("reverse_api.engines.base.BaseEngineer._opening_message", new=AsyncMock(return_value="go on")),
        ):
            await eng.analyze_and_generate()
        assert prompts and "Your browser is the MCP server `rae-browser-run9-" in prompts[0]

    def test_a_server_the_user_replaced_keeps_its_files(self, tmp_path: Path, agy: FakeAgyMcp):
        entry = BrowserServerEntry("gone", ["node", "a.js"])
        assert entry.register() is None
        entry._lock.close()  # its run ended
        entry._lock = None
        agy.servers[entry.name] = "python my-own-server.py"  # the user put another server under that name
        (tmp_path / "agy-cache" / entry.name).mkdir(parents=True)
        reclaim_left_servers()
        assert agy.servers[entry.name] == "python my-own-server.py" and (tmp_path / "agy-cache" / entry.name).exists()
        assert self.records(tmp_path) == []  # rae forgets it

    async def test_an_interrupt_during_the_removal_keeps_the_finished_result(self, tmp_path: Path, agy: FakeAgyMcp, monkeypatch):
        eng = auto_engineer(tmp_path)
        real_unregister = BrowserServerEntry.unregister
        removing = threading.Event()

        def slow_unregister(self: BrowserServerEntry) -> bool:
            import time

            removing.set()
            time.sleep(0.3)
            return real_unregister(self)

        monkeypatch.setattr(BrowserServerEntry, "unregister", slow_unregister)

        async def turn(_self: Any, prompt: str, resume: Any) -> dict[str, Any]:
            write_client(eng)
            return {}

        with patch.object(AgyEngineer, "_one_turn", new=turn):
            run = asyncio.create_task(eng.analyze_and_generate())
            while not removing.is_set():  # the removal has begun
                await asyncio.sleep(0.01)
            run.cancel()
            with pytest.raises(asyncio.CancelledError) as stopped:
                await run
        assert stopped.value.partial_result["script_path"].endswith("api_client.py")  # type: ignore[attr-defined]
        assert await gone(agy, tmp_path)  # its thread finishes the removal

    async def test_a_removal_agy_refuses_is_said_and_finished_by_the_next_run(self, tmp_path: Path, agy: FakeAgyMcp):
        agy.fail_remove = 1
        eng = auto_engineer(tmp_path)

        async def turn(_self: Any, prompt: str, resume: Any) -> dict[str, Any]:
            write_client(eng)
            return {}

        with patch.object(AgyEngineer, "_one_turn", new=turn):
            await eng.analyze_and_generate()
        assert len(agy.servers) == 1 and len(self.records(tmp_path)) == 2  # its record and lock stay
        warned = " ".join(str(c) for c in eng.ui.console.print.call_args_list)
        assert "could not remove" in warned
        reclaim_left_servers()  # the next agent run starts with this
        assert agy.servers == {} and self.records(tmp_path) == []

    async def test_a_server_agy_refuses_stops_the_run_and_leaves_nothing(self, tmp_path: Path, agy: FakeAgyMcp, monkeypatch):
        def refuse(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if argv[2] == "add":
                agy.calls.append(argv[2:])
                return subprocess.CompletedProcess(argv, 1, "", "Error: config is read-only")
            return agy(argv, **kwargs)

        monkeypatch.setattr("reverse_api.engines.agy.servers.subprocess.run", refuse)
        eng = auto_engineer(tmp_path)
        with patch.object(AgyEngineer, "_one_turn", new=AsyncMock()) as turn:
            assert await eng.analyze_and_generate() is None
        turn.assert_not_awaited()
        assert any(m["type"] == "error" and "read-only" in m["content"] for m in eng.message_store.load())
        assert self.records(tmp_path) == []

    async def test_agent_browser_adds_no_server(self, tmp_path: Path, agy: FakeAgyMcp, monkeypatch):
        monkeypatch.setattr(AgyAutoEngineer, "_browser_ready", lambda self: True)
        eng = auto_engineer(tmp_path, provider="agent-browser")
        with patch.object(AgyEngineer, "_converse", new=AsyncMock(return_value={"script_path": "c"})) as converse:
            assert await eng.analyze_and_generate() == {"script_path": "c"}
        converse.assert_awaited_once()
        assert agy.calls == []

    def test_only_the_servers_rae_recorded_and_whose_run_ended_are_removed(self, tmp_path: Path, agy: FakeAgyMcp):
        agy.servers = {"rae-browser-personal": "node mine.js", "mine": "x"}  # the user's own, never touched
        (tmp_path / "agy-cache" / "rae-browser-personal").mkdir(parents=True)
        live = BrowserServerEntry("live", ["node", "a.js"])
        assert live.register() is None  # holds its lock: its run is going
        dead = BrowserServerEntry("dead", ["node", "b.js"])
        assert dead.register() is None
        dead._lock.close()  # its process ended without removing it
        dead._lock = None

        reclaim_left_servers()
        assert set(agy.servers) == {"rae-browser-personal", "mine", live.name}
        assert (tmp_path / "agy-cache" / "rae-browser-personal").exists()
        assert live.unregister() and set(agy.servers) == {"rae-browser-personal", "mine"}
