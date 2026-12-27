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
import sys
from pathlib import Path
from typing import Any, cast

from ...system.processes import NEW_PROCESS_GROUP, SDK_MAX_BUFFER_SIZE, resolve_windows_command, stop_process_tree
from ...ui.terminal import ClaudeUI
from ..base import BaseEngineer
from . import program

# A single event line arriving later than this means the CLI is stuck, not busy.
STREAM_TIMEOUT_S = 900.0

_MCP_CALL = "call_mcp_tool"
"""agy's one tool for every MCP server."""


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


class AgyEngineer(BaseEngineer):
    """Runs the engineering turn through the Antigravity CLI."""

    masks_commands = sys.platform != "win32"
    _hooked: Path | None = None  # the workspace of rae's hook, for the turn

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
        binary = program.agy_binary()
        if binary is None:
            raise RuntimeError(program.missing_agy_message())
        argv = [
            binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
            "--add-dir",
            str(self._shown_har.parent),
        ]
        if self.privacy and sys.platform != "win32":
            from ..antigravity.hook import agy_workspace

            try:
                self._hooked = agy_workspace(self.privacy.vault.path, self.work_dir)
            except OSError as error:
                raise RuntimeError("could not set up agy's credential hook") from error
            argv += ["--add-dir", str(self._hooked)]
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
        text = self._redacted("".join(self._narrative)).strip()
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
        parameters = info.get("parameters")
        parameters = parameters if isinstance(parameters, dict) else {}
        server, tool = parameters.get("ServerName"), parameters.get("ToolName")
        if given == _MCP_CALL and server and tool:  # the server's own tool is what ran
            given = f"mcp__{server}__{tool}"
            arguments = parameters.get("Arguments")
            parameters = arguments if isinstance(arguments, dict) else {}
        name = str(given or "tool")
        index = step.get("step_index")
        if state == "ACTIVE":
            if index in self._tools:  # a tool step can report ACTIVE more than once, and name itself on a later one
                if given and self._tools[index] in ("", _MCP_CALL):
                    self._tools[index] = str(given)
                return
            self._flush_narrative()
            self._tools[index if isinstance(index, int) else -1] = str(given) if given else ""
            parameters = self._redacted(parameters)
            self.ui.tool_start(name, parameters)
            self.message_store.save_tool_start(name, parameters)
            return
        if state in ("ACTIVE", "PENDING", None):
            return
        started = self._tools.pop(index if isinstance(index, int) else -1, "")
        if not given or given == _MCP_CALL:  # a DONE step may omit what its ACTIVE step gave
            name = started or name
        self._check_hook(name)
        output = info.get("output")
        text = self._redacted(output) if isinstance(output, str) else None
        is_error = state != "DONE"
        self.ui.tool_result(name, is_error=is_error, output=text)
        self.message_store.save_tool_result(name, is_error=is_error, output=text)

    def _check_hook(self, tool: str) -> None:
        """Says it once when agy ran a tool without asking the hook that hides the credentials."""
        from ..antigravity.hook import CHECKED, was_asked

        if self._hooked and tool in CHECKED and not self.credentials_shown and not was_asked(self._hooked):
            self.credentials_shown = "agy did not run the hook that hides them in what its tools read"
            self.ui.console.print(f"  [yellow]the model may see the site's credentials:[/yellow] [dim]{self.credentials_shown}[/dim]")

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
            **NEW_PROCESS_GROUP,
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

        extra = self._redacted(stderr_acc.decode("utf-8", errors="replace")).strip()
        if error:
            error = self._redacted(error)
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

        if program.agy_binary() is None:
            msg = program.missing_agy_message()
            self.ui.error(msg)
            self.message_store.save_error(msg)
            return None
        if not self._browser_ready():
            return None
        result: dict[str, Any] | None = None
        try:
            if not await self._before_turns():
                return None
            result = await self._converse()
            return result
        finally:
            try:
                await self._after_turns()
            except (asyncio.CancelledError, KeyboardInterrupt) as exc:
                if getattr(exc, "partial_result", None) is None:
                    exc.partial_result = result  # type: ignore[union-attr]  # the run had finished before the interrupt
                raise

    async def _before_turns(self) -> bool:
        """Set up what the turns need; False when the run cannot go on. Engineer runs need nothing."""
        return True

    async def _after_turns(self) -> None:
        """Undo what _before_turns set up, whatever the turns ended on."""

    async def _converse(self) -> dict[str, Any] | None:
        system_prompt, user_message_text = self._run_prompts()
        opening = await self._opening_message(user_message_text)
        if not opening:
            return {}
        # A resumed conversation already holds the brief; it only gets the user's message.
        turn_prompt = self._first_message(system_prompt, opening)
        resume_session = self.resume_session
        last_result: dict[str, Any] | None = None
        client_path = self.scripts_dir / self._get_client_filename()
        self.existing.remember()

        try:
            while True:
                res = await self._one_turn(turn_prompt, resume_session)
                if self.sdk_session_id:
                    resume_session = self.sdk_session_id

                failure = str(res["error"]) if res.get("error") else None
                if failure is None and not client_path.exists():
                    failure = f"agy finished without writing {client_path.name} in {self.scripts_dir}"
                elif failure is None and last_result is None:
                    failure = self.existing.rewrite_error()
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
