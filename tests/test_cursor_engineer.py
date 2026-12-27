"""Tests for Cursor SDK bridge integration (mocked, no real API calls)."""

import hashlib
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reverse_api.engines.cursor import bridge as cursor_bridge
from reverse_api.engines.cursor.bridge import ensure_cursor_bridge_deps
from reverse_api.engines.cursor.engineer import CursorEngineer, CursorStreamUI


@pytest.fixture
def har_path(tmp_path: Path) -> Path:
    p = tmp_path / "recording.har"
    p.write_text('{"log":{"entries":[]}}')
    return p


@pytest.mark.asyncio
async def test_cursor_engineer_analyze_missing_api_key(har_path: Path) -> None:
    with patch.dict("os.environ", {"CURSOR_API_KEY": ""}):
        with patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None):
            eng = CursorEngineer(
                run_id="abc123",
                har_path=har_path,
                prompt="test",
                cursor_model="composer-2",
                sdk="cursor",
                interactive=False,
                verbose=False,
            )
            out = await eng.analyze_and_generate()
    assert out is None


@pytest.mark.asyncio
async def test_cursor_engineer_one_turn_error(har_path: Path) -> None:
    with patch.dict("os.environ", {"CURSOR_API_KEY": "test-key"}):
        with patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None):
            eng = CursorEngineer(
                run_id="abc123",
                har_path=har_path,
                prompt="test",
                cursor_model="composer-2",
                sdk="cursor",
                interactive=False,
                verbose=False,
            )
            with patch.object(eng, "_one_turn", new=AsyncMock(return_value={"error": "simulated"})):
                out = await eng.analyze_and_generate()
    assert out is None


@pytest.mark.asyncio
async def test_cursor_engineer_success_non_interactive(har_path: Path) -> None:
    with patch.dict("os.environ", {"CURSOR_API_KEY": "test-key"}):
        with patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None):
            eng = CursorEngineer(
                run_id="abc123",
                har_path=har_path,
                prompt="test",
                cursor_model="composer-2",
                sdk="cursor",
                interactive=False,
                verbose=False,
            )
            with patch.object(
                eng,
                "_one_turn",
                new=AsyncMock(return_value={"ok": True, "agentId": "agent-xyz"}),
            ):
                with patch.object(eng.ui, "success", MagicMock()):
                    with patch.object(eng.ui.console, "print", MagicMock()):
                        out = await eng.analyze_and_generate()
            assert out is not None
    assert out.get("script_path", "").endswith("api_client.py")
    assert isinstance(eng.ui, CursorStreamUI)


def test_cursor_stream_ui_routes_thinking_to_buffer(har_path: Path) -> None:
    with patch.dict("os.environ", {"CURSOR_API_KEY": "x"}):
        with patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None):
            eng = CursorEngineer(
                run_id="r2",
                har_path=har_path,
                prompt="p",
                sdk="cursor",
                interactive=False,
                verbose=True,
            )
    eng._cursor_reset_stream_buffers()
    eng.ui.thinking("alpha")
    eng.ui.thinking("beta")
    assert eng._cursor_thinking_acc == "alphabeta"


def test_ensure_bridge_missing_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cursor_bridge, "BRIDGE_SCRIPT", tmp_path / "nonexistent.mjs")
    err = ensure_cursor_bridge_deps()
    assert err is not None


def _mock_bridge_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    bridge = tmp_path / "cursor"
    marker = bridge / "node_modules" / "@cursor" / "sdk"
    stamp = bridge / "node_modules" / ".rae-package-lock.sha256"
    marker.mkdir(parents=True)
    (bridge / "run.mjs").write_text("")
    (bridge / "package-lock.json").write_text('{"lockfileVersion":3}\n')
    monkeypatch.setattr(cursor_bridge, "BRIDGE_DIR", bridge)
    monkeypatch.setattr(cursor_bridge, "BRIDGE_SCRIPT", bridge / "run.mjs")
    monkeypatch.setattr(cursor_bridge, "_BRIDGE_LOCKFILE", bridge / "package-lock.json")
    monkeypatch.setattr(cursor_bridge, "_SDK_MARKER", marker)
    monkeypatch.setattr(cursor_bridge, "_BRIDGE_INSTALL_STAMP", stamp)
    monkeypatch.setattr(cursor_bridge, "_cursor_node_version_error", lambda: None)
    return bridge, stamp


@pytest.mark.parametrize("version", ["v22.13.0", "v23.0.0", "v25.8.2"])
def test_cursor_node_version_accepts_supported_versions(
    version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import reverse_api.engines.cursor.engineer as ce

    monkeypatch.setattr(ce.shutil, "which", lambda _: "/usr/bin/node")
    with patch.object(cursor_bridge.subprocess, "run", return_value=MagicMock(stdout=f"{version}\n")):
        assert cursor_bridge._cursor_node_version_error() is None


@pytest.mark.parametrize("version", ["v18.17.0", "v22.12.9"])
def test_cursor_node_version_rejects_unsupported_versions(
    version: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import reverse_api.engines.cursor.engineer as ce

    monkeypatch.setattr(ce.shutil, "which", lambda _: "/usr/bin/node")
    with patch.object(cursor_bridge.subprocess, "run", return_value=MagicMock(stdout=f"{version}\n")):
        error = cursor_bridge._cursor_node_version_error()

    assert error is not None
    assert "requires Node.js 22.13+" in error
    assert version.lstrip("v") in error


def test_cursor_node_version_reports_missing_node(monkeypatch: pytest.MonkeyPatch) -> None:
    import reverse_api.engines.cursor.engineer as ce

    monkeypatch.setattr(ce.shutil, "which", lambda _: None)
    assert cursor_bridge._cursor_node_version_error() == (
        "node not found in PATH (Cursor SDK requires Node.js 22.13+)"
    )


def test_ensure_bridge_rejects_unsupported_node_before_current_fast_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    bridge, stamp = _mock_bridge_paths(tmp_path, monkeypatch)
    digest = hashlib.sha256((bridge / "package-lock.json").read_bytes()).hexdigest()
    stamp.write_text(f"{digest}\n")
    monkeypatch.setattr(
        cursor_bridge,
        "_cursor_node_version_error",
        lambda: "Cursor SDK requires Node.js 22.13+; found Node.js 22.12.9",
    )

    with patch.object(cursor_bridge, "run_setup") as run:
        error = ensure_cursor_bridge_deps()

    assert error == "Cursor SDK requires Node.js 22.13+; found Node.js 22.12.9"
    run.assert_not_called()


def test_ensure_bridge_skips_install_when_lock_stamp_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge, stamp = _mock_bridge_paths(tmp_path, monkeypatch)
    digest = hashlib.sha256((bridge / "package-lock.json").read_bytes()).hexdigest()
    stamp.write_text(f"{digest}\n")

    with patch("reverse_api.engines.cursor.bridge.run_setup") as run:
        assert ensure_cursor_bridge_deps() is None

    run.assert_not_called()


@pytest.mark.parametrize("stamp_value", [None, "stale\n"], ids=["missing", "stale"])
def test_ensure_bridge_reinstalls_when_lock_stamp_is_not_current(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stamp_value: str | None
) -> None:
    bridge, stamp = _mock_bridge_paths(tmp_path, monkeypatch)
    if stamp_value is not None:
        stamp.write_text(stamp_value)
    monkeypatch.setattr("reverse_api.engines.cursor.engineer.shutil.which", lambda _: "/usr/bin/npm")

    with patch("reverse_api.engines.cursor.bridge.run_setup") as run:
        assert ensure_cursor_bridge_deps() is None

    run.assert_called_once_with(["/usr/bin/npm", "install", "--no-fund", "--no-audit"], timeout=600, cwd=str(bridge))
    expected = hashlib.sha256((bridge / "package-lock.json").read_bytes()).hexdigest()
    assert stamp.read_text().strip() == expected


def test_a_failed_install_is_reported_and_tried_again_next_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bridge, stamp = _mock_bridge_paths(tmp_path, monkeypatch)
    monkeypatch.setattr("reverse_api.engines.cursor.engineer.shutil.which", lambda _: "/usr/bin/npm")
    failed = subprocess.CompletedProcess(["npm"], 1, "", "npm error network")

    with patch("reverse_api.engines.cursor.bridge.run_setup", return_value=failed):
        assert "npm error network" in str(ensure_cursor_bridge_deps())

    assert not stamp.exists()


def test_cursor_stream_buffers_merge_assistant(tmp_path: Path) -> None:
    har = tmp_path / "recording.har"
    har.write_text("{}")
    with patch.dict("os.environ", {"CURSOR_API_KEY": "x"}):
        with patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None):
            eng = CursorEngineer(
                run_id="r1",
                har_path=har,
                prompt="p",
                cursor_model="composer-2",
                sdk="cursor",
                interactive=False,
                verbose=False,
                output_dir=str(tmp_path),
            )
    eng._cursor_reset_stream_buffers()
    eng._cursor_feed_assistant("Hello")
    eng._cursor_feed_assistant("Hello world")
    assert eng._cursor_assistant_acc == "Hello world"
    eng._cursor_reset_stream_buffers()
    eng._cursor_feed_assistant("Hello")
    eng._cursor_feed_assistant(" world")
    assert eng._cursor_assistant_acc == "Hello world"
    eng._cursor_feed_thinking(" t1")
    eng._cursor_feed_thinking(" t2")
    assert eng._cursor_thinking_acc == " t1 t2"


def test_cursor_reset_clears_started_calls(har_path: Path) -> None:
    """_cursor_started_calls is cleared each turn so stale ids can't suppress tool_start."""
    with patch.dict("os.environ", {"CURSOR_API_KEY": "x"}):
        with patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None):
            eng = CursorEngineer(
                run_id="r4",
                har_path=har_path,
                prompt="p",
                sdk="cursor",
                interactive=False,
                verbose=False,
            )
    eng._cursor_started_calls.add("stale-call-id")
    eng._cursor_reset_stream_buffers()
    assert eng._cursor_started_calls == set()


def test_cursor_runs_the_pinned_playwright_mcp(tmp_path: Path) -> None:
    from reverse_api.engines.cursor.agent import CursorAutoEngineer

    eng = CursorAutoEngineer(run_id="r1", prompt="p", output_dir=str(tmp_path), headless=True)
    args = eng._browser_servers()["playwright"]["args"]
    assert args[:4] == ["-y", "--ignore-scripts", "rae-playwright-mcp@0.0.9", "run-mcp-server"]
    assert args[args.index("--save-har-path") + 1] == str(tmp_path / "har")


class _FakeBridge:
    """A node bridge process whose stdout is a real StreamReader built with the spawn's limit."""

    def __init__(self, limit: int, lines: list[str], *, finished: bool) -> None:
        import asyncio

        self.stdout = asyncio.StreamReader(limit=limit)
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.stdin = MagicMock(drain=AsyncMock())
        for line in lines:
            self.stdout.feed_data((line + "\n").encode())
        if finished:
            self.stdout.feed_eof()
        self.returncode: int | None = 0 if finished else None
        self.terminated = False
        self._exited = asyncio.Event()
        if finished:
            self._exited.set()

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        self.stdout.feed_eof()
        self._exited.set()

    def kill(self) -> None:
        self.terminate()

    async def wait(self) -> int | None:
        await self._exited.wait()
        return self.returncode


def _spawn(lines: list[str], *, finished: bool):
    procs: list[_FakeBridge] = []

    async def spawn(*args, **kwargs):
        procs.append(_FakeBridge(kwargs.get("limit", 2**16), lines, finished=finished))
        return procs[-1]

    return spawn, procs


def _cursor_engineer(har_path: Path) -> CursorEngineer:
    return CursorEngineer(
        run_id="abc123",
        har_path=har_path,
        prompt="test",
        cursor_model="composer-2",
        sdk="cursor",
        interactive=False,
        verbose=False,
    )


@pytest.mark.asyncio
async def test_one_turn_reads_a_bridge_event_larger_than_64_kib(har_path: Path) -> None:
    import json

    big = json.dumps({"type": "stream", "event": {"type": "assistant", "text": "x" * 200_000}})
    done = json.dumps({"type": "done", "runResult": {"status": "ok"}, "agentId": "a1"})
    spawn, _ = _spawn([big, done], finished=True)
    with (
        patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None),
        patch("reverse_api.engines.cursor.engineer.shutil.which", return_value="/usr/bin/node"),
        patch("reverse_api.engines.cursor.engineer.asyncio.create_subprocess_exec", new=spawn),
    ):
        eng = _cursor_engineer(har_path)
        out = await eng._one_turn("go", mcp_servers=None, resume_agent_id=None)
    assert out == {"ok": True, "agentId": "a1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["write", "drain"])
async def test_a_bridge_that_exits_before_reading_the_request_is_reported(har_path: Path, failure: str) -> None:
    spawn, procs = _spawn([], finished=True)

    async def spawn_closed(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        if failure == "write":
            proc.stdin.write.side_effect = BrokenPipeError()
        else:
            proc.stdin.drain = AsyncMock(side_effect=BrokenPipeError())
        return proc

    with (
        patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None),
        patch("reverse_api.engines.cursor.engineer.shutil.which", return_value="/usr/bin/node"),
        patch("reverse_api.engines.cursor.engineer.asyncio.create_subprocess_exec", new=spawn_closed),
    ):
        eng = _cursor_engineer(har_path)
        out = await eng._one_turn("go", mcp_servers=None, resume_agent_id=None)
    assert out == {"error": "cursor bridge stdout closed (exit 0)"}
    assert procs[0].stdin.close.called


async def test_malformed_bridge_lines_do_not_fail_the_turn(har_path: Path) -> None:
    import json

    done = json.dumps({"type": "done", "runResult": {"status": "ok"}, "agentId": "a1"})
    lines = [
        "not json",
        "123",
        "null",
        "[]",
        json.dumps({"type": "done", "runResult": "not an object", "usage": "not an object"}),
        json.dumps({"type": "agent", "agentId": "a1"}),
        done,
    ]
    spawn, _ = _spawn(lines, finished=True)
    with (
        patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None),
        patch("reverse_api.engines.cursor.engineer.shutil.which", return_value="/usr/bin/node"),
        patch("reverse_api.engines.cursor.engineer.asyncio.create_subprocess_exec", new=spawn),
    ):
        eng = _cursor_engineer(har_path)
        out = await eng._one_turn("go", mcp_servers=None, resume_agent_id=None)
    assert out == {"ok": True, "agentId": "a1"}


@pytest.mark.asyncio
async def test_a_cancelled_turn_stops_the_bridge_at_once(har_path: Path) -> None:
    import asyncio

    spawn, procs = _spawn([], finished=False)
    with (
        patch("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", return_value=None),
        patch("reverse_api.engines.cursor.engineer.shutil.which", return_value="/usr/bin/node"),
        patch("reverse_api.engines.cursor.engineer.asyncio.create_subprocess_exec", new=spawn),
    ):
        eng = _cursor_engineer(har_path)
        turn = asyncio.create_task(eng._one_turn("go", mcp_servers=None, resume_agent_id=None))
        await asyncio.sleep(0.05)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, timeout=2.0)
    assert procs[0].terminated


async def test_an_mcp_call_is_named_after_the_servers_own_tool(har_path: Path) -> None:
    eng = CursorEngineer(run_id="mcpname", har_path=har_path, prompt="p", output_dir=str(har_path.parent), interactive=False)
    eng.ui = MagicMock()
    given = {"providerIdentifier": "playwright", "toolName": "browser_navigate", "args": {"url": "https://a.dev"}}
    call = {"type": "tool_call", "name": "mcp", "callId": "c1"}
    await eng._dispatch_stream_event({**call, "status": "running", "args": given})
    await eng._dispatch_stream_event({**call, "status": "completed", "result": "ok"})
    start, result = (m["content"] for m in eng.message_store.load() if m["type"].startswith("tool_"))
    assert start["name"] == result["name"] == "mcp__playwright__browser_navigate"
    assert start["input"] == {"url": "https://a.dev"}


@pytest.mark.parametrize("result", [{"status": "error", "error": "no page"}, {"status": "success", "value": {"isError": True}}])
async def test_an_mcp_call_that_failed_in_its_result_is_a_failure(har_path: Path, result: dict) -> None:
    eng = CursorEngineer(run_id="mcpfail", har_path=har_path, prompt="p", output_dir=str(har_path.parent), interactive=False)
    eng.ui = MagicMock()
    await eng._dispatch_stream_event({"type": "tool_call", "name": "mcp", "callId": "c1", "status": "completed", "result": result})
    assert [m["content"]["is_error"] for m in eng.message_store.load() if m["type"] == "tool_result"] == [True]
