"""Antigravity backend: the local `agy` CLI performs the engineering turn, on the user's own sign-in.

The Antigravity SDK takes only a Gemini API key or Vertex credentials, not the account `agy login` signs in. The CLI
itself does, so a run here is a subprocess, as for Hermes: `agy --input-format stream-json --output-format
stream-json` reads the prompt from stdin and writes one JSON event per line, which this backend turns into the same
tool and thinking UI the other backends feed.

- No credential passes through rae: the account, its quota and its default model are the user's own `agy` setup.
  `agy_model` only picks another model the account offers (`agy models`).
- The turn runs with `--dangerously-skip-permissions`, as every other backend runs without approval prompts, in the
  run's scripts folder, with the capture's folder added to the workspace.
- agy takes MCP servers only from its saved configuration, so in agent mode the run adds rae's browser server there,
  under a name of its own, and removes it after (AgyAutoEngineer).
- The subscription pays for the run, so the cost stays at 0, as for Copilot.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

from .agent_mode import AgentMode
from .base_engineer import BaseEngineer
from .runtime_commands import NEW_PROCESS_GROUP, resolve_windows_command, stop_process_tree
from .tui import ClaudeUI
from .utils import SDK_MAX_BUFFER_SIZE

# An agy build outside PATH is picked from here.
AGY_BIN_ENV = "RAE_AGY_BIN"
INSTALL_HINT = "Install the Antigravity CLI and sign in with `agy login`"

# A single event line arriving later than this means the CLI is stuck, not busy.
STREAM_TIMEOUT_S = 900.0


# The browser MCP server an agent run adds to agy's configuration: rae-browser-<pid>-<run id>.
MCP_PREFIX = "rae-browser-"
_MCP_NAME = re.compile(rf"^{MCP_PREFIX}(\d+)-")


def missing_agy_message() -> str:
    return f"The agy CLI was not found. {INSTALL_HINT}, or point {AGY_BIN_ENV} at the binary."


def agy_binary() -> str | None:
    """The `agy` CLI to run: RAE_AGY_BIN when set, otherwise PATH."""
    override = os.environ.get(AGY_BIN_ENV)
    if override:
        resolved = shutil.which(override)
        if not resolved and os.path.isfile(override) and os.access(override, os.X_OK):
            resolved = override
    else:
        resolved = shutil.which("agy")
    # The run changes directory, so a relative path would stop resolving.
    return os.path.abspath(resolved) if resolved else None


def parse_event(line: str) -> dict[str, Any] | None:
    """Decode one NDJSON event; anything else (a banner, a stray log line) is ignored."""
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def user_message(prompt: str) -> bytes:
    """The prompt as the one stdin message of a turn."""
    return (json.dumps({"event": "user", "message": {"content": prompt}}) + "\n").encode("utf-8")


def _as_int(value: Any) -> int:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else 0


def agy_mcp(*args: str) -> subprocess.CompletedProcess[str] | None:
    """Run `agy mcp ...`; None when agy is missing or does not answer."""
    binary = agy_binary()
    if binary is None:
        return None
    try:
        return subprocess.run(resolve_windows_command([binary, "mcp", *args]), capture_output=True, text=True, timeout=60)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _running(pid: int) -> bool:
    """Whether the process is alive. Unknown counts as alive, so a server in use is never removed."""
    if pid == os.getpid() or sys.platform == "win32":  # os.kill(pid, 0) sends Ctrl-C on Windows
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _tool_cache() -> Path:
    """Where agy keeps a copy of each MCP server's tool definitions; it stays after the server is removed."""
    return Path.home() / ".gemini" / "antigravity-cli" / "mcp"


def forget_server(name: str) -> None:
    """Remove one of rae's browser servers from agy, with the tool definitions agy kept for it."""
    agy_mcp("remove", name)
    cached = _tool_cache() / name
    if _MCP_NAME.match(name) and cached.is_dir() and not cached.is_symlink():
        shutil.rmtree(cached, ignore_errors=True)


def remove_left_servers() -> None:
    """Remove the browser servers of rae runs whose process is gone, such as a run that crashed."""
    listed = agy_mcp("list")
    names = set()
    if listed is not None and listed.returncode == 0:
        names = {line.split(maxsplit=1)[0] for line in listed.stdout.splitlines() if line.strip()}
    try:
        names |= {entry.name for entry in _tool_cache().iterdir()}
    except OSError:
        pass
    for name in sorted(names):
        found = _MCP_NAME.match(name)
        if found and not _running(int(found.group(1))):
            forget_server(name)


class AgyEngineer(BaseEngineer):
    """Runs the engineering turn through the Antigravity CLI."""

    def __init__(self, *args: Any, agy_model: str | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.agy_model = agy_model or None
        # The CLI runs with its cwd in the scripts folder, so every path the prompt and the argv carry is absolute.
        self.scripts_dir = Path(self.scripts_dir).expanduser().resolve()
        self.har_path = Path(self.har_path).expanduser().resolve()
        if self.local_scripts_dir is not None:
            self.local_scripts_dir = Path(self.local_scripts_dir).expanduser().resolve()
        self._narrative: list[str] = []
        self._streamed = False  # whether this turn streamed any text, else its result carries the reply
        self._tools: dict[int, str] = {}  # step index -> tool name, for the step that finishes it

    def _argv(self, resume_session: str | None) -> list[str]:
        """The CLI invocation; the prompt arrives on stdin, so its quotes and length are never the shell's concern."""
        binary = agy_binary()
        if binary is None:
            raise RuntimeError(missing_agy_message())
        argv = [
            binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--add-dir",
            str(self.har_path.parent),
        ]
        if self.agy_model:
            argv += ["--model", self.agy_model]
        if resume_session:
            argv += ["--conversation", resume_session]
        # Print mode with its prompt on stdin: -p takes the next argument as the prompt, so it is given empty here.
        try:
            return resolve_windows_command([*argv, "-p="])
        except ValueError as e:
            raise RuntimeError(str(e)) from e

    def _apply_usage(self, usage: Any) -> None:
        """Token counts from the turn's result; a follow-up turn adds to the run's totals."""
        if not isinstance(usage, dict):
            return
        input_tokens = _as_int(usage.get("input_tokens"))
        output_tokens = _as_int(usage.get("output_tokens"))
        for key, value in (
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
            ("reasoning_tokens", _as_int(usage.get("thinking_tokens"))),
            ("cache_read_input_tokens", _as_int(usage.get("cache_read_tokens"))),
            ("total_tokens", _as_int(usage.get("total_tokens")) or input_tokens + output_tokens),
        ):
            self.usage_metadata[key] = self.usage_metadata.get(key, 0) + value
        self.usage_metadata["estimated_cost_usd"] = 0.0

    def _flush_narrative(self) -> None:
        text = "".join(self._narrative).strip()
        self._narrative = []
        if not text:
            return
        cast(ClaudeUI, self.ui).thinking_block(text)
        self.message_store.save_thinking(text)

    def _dispatch(self, event: dict[str, Any]) -> tuple[bool, str | None]:
        """Feed one event to the UI. Returns (the turn is over, the error when it failed)."""
        kind = event.get("event")
        if kind == "init":
            self._record_session(event.get("conversation_id"))
            return False, None
        if kind == "step_update":
            step = event.get("step_update")
            if isinstance(step, dict):
                self._step(step)
            return False, None
        if kind == "result":
            result = event.get("result")
            result = result if isinstance(result, dict) else {}
            self._record_session(result.get("conversation_id"))
            self._apply_usage(result.get("usage"))
            response = result.get("response")
            if not self._streamed and isinstance(response, str) and response.strip():
                self._narrative = [response]  # the reply came whole, with no text step before it
            self._flush_narrative()
            if result.get("status") == "SUCCESS":
                return True, None
            reason = result.get("error")
            return True, reason.strip() if isinstance(reason, str) and reason.strip() else f"agy ended with {result.get('status') or 'no status'}"
        return False, None

    def _step(self, step: dict[str, Any]) -> None:
        state = step.get("state")
        if step.get("step_type") == "agent_response":
            delta = step.get("text_delta")
            if isinstance(delta, str):
                self._narrative.append(delta)
                self._streamed = self._streamed or bool(delta.strip())
            return
        if step.get("step_type") != "tool":
            return
        info = step.get("tool_info")
        info = info if isinstance(info, dict) else {}
        given = step.get("tool_name") or info.get("name")
        name = str(given or "tool")
        index = step.get("step_index")
        if state == "ACTIVE":
            if index in self._tools:  # a tool step can report ACTIVE more than once, and name itself on a later one
                if given and not self._tools[index]:
                    self._tools[index] = str(given)
                return
            self._flush_narrative()
            self._tools[index if isinstance(index, int) else -1] = str(given) if given else ""
            parameters = info.get("parameters")
            parameters = parameters if isinstance(parameters, dict) else {}
            self.ui.tool_start(name, parameters)
            self.message_store.save_tool_start(name, parameters)
            return
        if state in ("ACTIVE", "PENDING", None):
            return
        started = self._tools.pop(index if isinstance(index, int) else -1, "")
        name = str(given) if given else started or name  # a DONE step may omit the name its ACTIVE step gave
        output = info.get("output")
        text = output if isinstance(output, str) else None
        is_error = state != "DONE"
        self.ui.tool_result(name, is_error=is_error, output=text)
        self.message_store.save_tool_result(name, is_error=is_error, output=text)

    async def _one_turn(self, prompt: str, resume_session: str | None) -> dict[str, Any]:
        """Run one CLI turn and stream its events. Returns {} on success or {"error": ...}."""
        self._narrative, self._streamed, self._tools = [], False, {}
        try:
            argv = self._argv(resume_session)
        except RuntimeError as e:
            return {"error": str(e)}

        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.scripts_dir),
            env=os.environ.copy(),
            # One event must fit in a single line, and a tool's output can be a whole HAR.
            limit=SDK_MAX_BUFFER_SIZE,
            # Its own group, so stopping the turn also stops the tools agy started.
            **NEW_PROCESS_GROUP,  # type: ignore[arg-type]
        )
        stderr_acc = bytearray()

        async def _pump_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                while chunk := await proc.stderr.read(65536):
                    stderr_acc.extend(chunk)
            except Exception:
                return

        stderr_task = asyncio.create_task(_pump_stderr())
        error: str | None = None
        saw_result = False
        try:
            error = await self._send(proc, prompt)
            if error is None:
                saw_result, error = await self._read_events(proc)
            if error is None:  # a stuck or broken turn is stopped at once, below
                try:
                    await asyncio.wait_for(proc.wait(), timeout=120.0)
                except TimeoutError:
                    pass
        finally:
            # Always, and to its end: agy may have exited and left a tool it started running in its group,
            # and an interrupt during the grace period must not skip the SIGKILL after it.
            cleanup = asyncio.ensure_future(stop_process_tree(proc))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
            try:
                await asyncio.wait_for(stderr_task, timeout=10.0)
            except Exception:
                stderr_task.cancel()

        extra = stderr_acc.decode("utf-8", errors="replace").strip()
        if error:
            return {"error": f"{error}\n{extra}" if extra else error}
        if proc.returncode not in (None, 0):
            return {"error": extra or f"agy exited with code {proc.returncode}"}
        if not saw_result:
            # Without the closing event the turn stopped early; a client an earlier turn left would make it look done.
            return {"error": extra or "agy ended without a result event (the turn did not finish)"}
        return {}

    async def _send(self, proc: asyncio.subprocess.Process, prompt: str) -> str | None:
        """Write the turn's message and close stdin; an error when agy does not take it in time."""
        if proc.stdin is None:
            return None
        try:
            proc.stdin.write(user_message(prompt))
            await asyncio.wait_for(proc.stdin.drain(), timeout=STREAM_TIMEOUT_S)
        except TimeoutError:
            proc.stdin.transport.abort()  # the rest of the prompt is dropped, not flushed on close
            return f"agy did not read its prompt within {int(STREAM_TIMEOUT_S)}s"
        except (BrokenPipeError, ConnectionResetError):
            pass  # the CLI exited before reading the prompt; its stderr or exit code says why
        finally:
            proc.stdin.close()
        return None

    async def _read_events(self, proc: asyncio.subprocess.Process) -> tuple[bool, str | None]:
        """Stream the turn's events until its result. Returns (a result came, the error when it failed)."""
        assert proc.stdout is not None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + STREAM_TIMEOUT_S
        previous: dict[str, Any] | None = None
        while True:
            try:
                line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=max(deadline - loop.time(), 0.0))
            except TimeoutError:
                return False, f"agy made no progress for {int(STREAM_TIMEOUT_S)}s"
            except ValueError:
                return False, f"a single agy event was larger than {SDK_MAX_BUFFER_SIZE} bytes"
            if not line_b:
                return False, None
            event = parse_event(line_b.decode("utf-8", errors="replace"))
            if event is None:
                continue  # a blank or stray line is no progress either
            if event != previous:  # the same update again is no progress: a stuck step must not hold the turn open
                deadline, previous = loop.time() + STREAM_TIMEOUT_S, event
            done, failure = self._dispatch(event)
            if done:
                return True, failure

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Run the reverse engineering analysis with the Antigravity CLI."""
        self.ui.header(self.run_id, self.prompt, self.agy_model or "agy default", self.sdk, mode=self.mode)
        self.ui.start_analysis()

        if agy_binary() is None:
            msg = missing_agy_message()
            self.ui.error(msg)
            self.message_store.save_error(msg)
            return None
        if not self._browser_ready():
            return None

        system_prompt, user_message_text = self._run_prompts()
        opening = await self._opening_message(user_message_text)
        if not opening:
            return {}
        # A resumed conversation already holds the brief; it only gets the user's message.
        turn_prompt = self._first_message(system_prompt, opening)
        resume_session = self.resume_session
        last_result: dict[str, Any] | None = None
        client_path = self.scripts_dir / self._get_client_filename()
        # A fresh run must write its own client: one left by an earlier run does not count.
        stale = client_path.stat().st_mtime_ns if self.is_fresh and client_path.exists() else None

        try:
            while True:
                res = await self._one_turn(turn_prompt, resume_session)
                if self.sdk_session_id:
                    resume_session = self.sdk_session_id

                failure = str(res["error"]) if res.get("error") else None
                if failure is None and not client_path.exists():
                    failure = f"agy finished without writing {client_path.name} in {self.scripts_dir}"
                elif failure is None and last_result is None and stale is not None and client_path.stat().st_mtime_ns == stale:
                    failure = f"agy finished without rewriting {client_path.name}; the one there is from an earlier run"
                if failure is not None:
                    self.ui.error(failure)
                    self.message_store.save_error(failure)
                    # A failed follow-up keeps the client an earlier turn finished, and the user may try again.
                    if last_result is None:
                        return None
                    follow = await self._prompt_follow_up()
                    if not follow:
                        return {**last_result, "usage": dict(self.usage_metadata)}
                    turn_prompt = follow
                    self.message_store.save_prompt(turn_prompt)
                    continue

                local_path = str(self.local_scripts_dir / self._get_client_filename()) if self.local_scripts_dir else None
                self.usage_metadata.setdefault("estimated_cost_usd", 0.0)
                self.ui.success(str(client_path), local_path)
                self._report_usage()
                self._report_workspace()

                last_result = {
                    "script_path": str(client_path),
                    "usage": dict(self.usage_metadata),
                    "session_id": self.sdk_session_id,
                }
                self.message_store.save_result(last_result)

                if not self.interactive:
                    return last_result

                follow = await self._prompt_follow_up()
                if not follow:
                    return last_result
                turn_prompt = follow
                self.message_store.save_prompt(turn_prompt)
        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            # The runner keeps what the run had finished, with what the turns after it spent.
            exc.partial_result = {**last_result, "usage": dict(self.usage_metadata)} if last_result else None  # type: ignore[union-attr]
            raise


class AgyAutoEngineer(AgentMode, AgyEngineer):
    """Agent mode on agy: rae's browser MCP server is in agy's configuration for the run, then removed. One that a
    crashed run left is removed by the next. With agent-browser the agent runs the browser from the shell instead."""

    def _mcp_name(self) -> str:
        return f"{MCP_PREFIX}{os.getpid()}-{self.mcp_run_id}"

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        server = self._browser_server()
        if server is None or agy_binary() is None:
            return await super().analyze_and_generate()
        await asyncio.to_thread(remove_left_servers)
        name = self._mcp_name()
        added = await asyncio.to_thread(agy_mcp, "add", name, "--", *server.command())
        if added is None or added.returncode != 0:
            said = (added.stderr or added.stdout).strip() if added is not None else "agy did not answer"
            msg = f"could not add rae's browser MCP server to agy: {said}"
            self.ui.error(msg)
            self.message_store.save_error(msg)
            return None
        try:
            return await super().analyze_and_generate()
        finally:
            await asyncio.shield(asyncio.to_thread(forget_server, name))
