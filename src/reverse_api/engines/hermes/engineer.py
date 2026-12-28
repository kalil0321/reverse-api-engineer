"""Hermes Agent backend: the local `hermes` CLI performs the engineering turn.

Every other backend speaks to an SDK — over HTTP for OpenCode, through a node
bridge for Cursor, in-process for Claude and Copilot. Hermes is a CLI that is
already installed and already authenticated on the user's machine, so a run
here is a subprocess: `hermes chat --oneshot --format stream-json` reads the
prompt from stdin and writes one JSON event per line, which this backend turns
into the same tool/thinking UI the other backends feed.

Three consequences worth knowing:

- No credential passes through rae. The model, the provider and the
  authentication are the user's own Hermes configuration; `hermes_model` and
  `hermes_provider` only override which model that configuration runs.
- `--ignore-rules` keeps an AGENTS.md or CLAUDE.md sitting in the workspace
  from steering the run, mirroring the Claude backend's settings isolation.
- Cost is estimated from the token counts the CLI reports, through the same
  pricing table the OpenCode backend uses. A model with no known price keeps
  a 0 cost instead of a wrong one.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, cast

from ...system.processes import SDK_MAX_BUFFER_SIZE, stop_process
from ...ui.terminal import ClaudeUI
from ..base import BaseEngineer
from ..pricing import calculate_cost, get_model_pricing

# A hermes build outside PATH (a virtualenv, a wrapper script) is picked from here.
HERMES_BIN_ENV = "RAE_HERMES_BIN"


def install_command() -> str:
    """The official Hermes installer for this OS."""
    if sys.platform == "win32":
        return "iex (irm https://hermes-agent.nousresearch.com/install.ps1)"
    return "curl -fsSL https://hermes-agent.nousresearch.com/install.sh | bash"


def missing_hermes_message() -> str:
    # `hermes chat --format stream-json` first shipped in v2026.9.21; the PyPI package predates it.
    return (
        f"The hermes CLI was not found. Install Hermes Agent v2026.9.21 or later with `{install_command()}`, "
        f"or point {HERMES_BIN_ENV} at the binary."
    )


def outdated_hermes_message() -> str:
    return (
        "The installed hermes CLI does not support `--format stream-json`, which this backend needs. "
        f"Install Hermes Agent v2026.9.21 or later with `{install_command()}`; the hermes-agent package on PyPI is older."
    )


# A single event line arriving later than this means the CLI is stuck, not busy.
STREAM_TIMEOUT_S = 900.0


def hermes_binary() -> str | None:
    """The `hermes` CLI to run: RAE_HERMES_BIN when set, otherwise PATH."""
    override = os.environ.get(HERMES_BIN_ENV)
    if override:
        resolved = shutil.which(override)
        if resolved:
            return resolved
        if os.path.isfile(override) and os.access(override, os.X_OK):
            # The run changes directory, so a relative override would stop resolving.
            return str(Path(override).resolve())
        return None
    return shutil.which("hermes")


def parse_event(line: str) -> dict[str, Any] | None:
    """Decode one NDJSON event; anything else (a banner, a stray log line) is ignored."""
    line = line.strip()
    if not line or not line.startswith("{"):
        return None
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    return obj if isinstance(obj, dict) else None


def _as_int(value: Any) -> int:
    return int(value) if isinstance(value, int | float) else 0


class HermesEngineer(BaseEngineer):
    """Runs the engineering turn through the Hermes CLI."""

    def __init__(
        self,
        *args: Any,
        hermes_model: str | None = None,
        hermes_provider: str | None = None,
        hermes_max_turns: int | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.hermes_model = hermes_model or None
        self.hermes_provider = hermes_provider or None
        # None keeps the cap from the user's Hermes config (agent.max_turns).
        self.hermes_max_turns = hermes_max_turns or None
        # The CLI runs with its cwd in the workspace, so every path the prompt and the argv
        # carry must be absolute: a relative --output-dir would otherwise point outside it.
        self.scripts_dir = Path(self.scripts_dir).expanduser().resolve()
        self.har_path = Path(self.har_path).expanduser().resolve()
        if self.local_scripts_dir is not None:
            self.local_scripts_dir = Path(self.local_scripts_dir).expanduser().resolve()
        # Assistant text is buffered and flushed as one block per turn, the way Cursor's bridge does it.
        self._narrative: list[str] = []
        self._stream_model: str | None = None

    # ------------------------------------------------------------------ setup

    def _argv(self, resume_session: str | None) -> list[str]:
        """The CLI invocation, without the prompt: it arrives on stdin (-), so quotes and backticks stay verbatim."""
        binary = hermes_binary()
        if binary is None:
            raise RuntimeError(missing_hermes_message())
        argv = [
            binary,
            "chat",
            "--query-file",
            "-",
            "--oneshot",
            "--format",
            "stream-json",
            "--in",
            str(self.scripts_dir),
            "--ignore-rules",
        ]
        if self.hermes_max_turns:
            argv += ["--max-turns", str(self.hermes_max_turns)]
        if resume_session:
            argv += ["--resume", resume_session]
        if self.hermes_model:
            argv += ["-m", self.hermes_model]
        if self.hermes_provider:
            argv += ["--provider", self.hermes_provider]
        return argv

    # ------------------------------------------------------------------- usage

    def _apply_usage(self, event: dict[str, Any]) -> None:
        """Token counts and an estimated cost from the run's closing event."""
        tokens = event.get("tokens")
        if not isinstance(tokens, dict):
            return
        input_tokens = _as_int(tokens.get("input"))
        output_tokens = _as_int(tokens.get("output"))
        cache_read = _as_int(tokens.get("cache_read"))
        cache_write = _as_int(tokens.get("cache_write"))
        # A follow-up turn adds to the run's totals instead of replacing them.
        for key, value in (
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
            ("cache_read_input_tokens", cache_read),
            ("cache_creation_input_tokens", cache_write),
            ("total_tokens", _as_int(tokens.get("total")) or input_tokens + output_tokens),
        ):
            self.usage_metadata[key] = self.usage_metadata.get(key, 0) + value

        model_id = self.hermes_model or self._stream_model
        cost = 0.0
        if model_id and get_model_pricing(model_id) is not None:
            cost = calculate_cost(model_id, input_tokens, output_tokens, cache_write, cache_read)
        elif input_tokens or output_tokens:
            # An unpriced model keeps a 0 cost: a Sonnet fallback would invent a number.
            self.ui.console.print(f"  [dim]no price known for {model_id or 'this model'}; cost left at 0[/dim]")
        self.usage_metadata["cost"] = self.usage_metadata.get("cost", 0.0) + cost
        # Only this invocation's spend: the shared resume code adds cost_before itself.
        self.usage_metadata["estimated_cost_usd"] = round(self.usage_metadata["cost"], 6)

    # ------------------------------------------------------------------ render

    def _flush_narrative(self) -> None:
        text = self._redacted("".join(self._narrative)).strip()
        self._narrative = []
        if not text:
            return
        cast(ClaudeUI, self.ui).thinking_block(text)
        self.message_store.save_thinking(text)

    async def _dispatch(self, event: dict[str, Any]) -> tuple[bool, str | None]:
        """Feed one event to the UI. Returns (the run is over, the error when it failed)."""
        kind = event.get("type")
        if kind == "text":
            fragment = event.get("text")
            if isinstance(fragment, str):
                self._narrative.append(fragment)
            return False, None
        if kind == "system":
            model = event.get("model")
            if isinstance(model, str) and model:
                self._stream_model = model
            sid = event.get("session_id")
            self._record_session(sid)
            return False, None
        if kind == "tool_use":
            self._flush_narrative()
            name = str(event.get("name") or "tool")
            raw_input = self._redacted(event.get("input"))
            self.ui.tool_start(name, raw_input if isinstance(raw_input, dict) else {})
            self.message_store.save_tool_start(name, raw_input if isinstance(raw_input, dict) else {})
            return False, None
        if kind == "tool_result":
            name = str(event.get("name") or "tool")
            output = event.get("output")
            text = self._redacted(output) if isinstance(output, str) else None
            is_error = bool(event.get("is_error"))
            self.ui.tool_result(name, is_error=is_error, output=text)
            self.message_store.save_tool_result(name, is_error=is_error, output=text)
            return False, None
        if kind == "result":
            self._record_session(event.get("session_id"))
            final = event.get("text")
            if event.get("replay_gap") and isinstance(final, str):
                # The text events stopped partway; the result carries the whole reply.
                self._narrative = [final]
            self._apply_usage(event)
            self._flush_narrative()
            code = event.get("exit_code")
            failure: str | None = None
            if isinstance(code, int) and code != 0:
                # `error` carries the cause (a missing key, an unknown model); `text` is the final reply.
                reason = next((v for v in (event.get("error"), event.get("text")) if isinstance(v, str) and v.strip()), "")
                failure = reason.strip() or f"hermes exited with code {code}"
            return True, failure
        return False, None

    # -------------------------------------------------------------------- turn

    async def _one_turn(self, prompt: str, resume_session: str | None) -> dict[str, Any]:
        """Run one CLI turn and stream its events. Returns {} on success or {"error": ...}."""
        self._narrative = []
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
            # One event must fit in a single line, and a tool result can be a whole HAR.
            limit=SDK_MAX_BUFFER_SIZE,
        )

        stderr_acc = bytearray()

        async def _pump_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                while True:
                    chunk = await proc.stderr.read(65536)
                    if not chunk:
                        break
                    stderr_acc.extend(chunk)
            except Exception:
                return

        if proc.stdin is not None:
            try:
                proc.stdin.write(prompt.encode("utf-8"))
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the CLI exited before reading the prompt; its stderr or exit code says why
            finally:
                proc.stdin.close()

        assert proc.stdout is not None
        stderr_task = asyncio.create_task(_pump_stderr())
        error: str | None = None
        saw_result = False
        try:
            while True:
                try:
                    line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=STREAM_TIMEOUT_S)
                except TimeoutError:
                    error = f"hermes produced no output for {int(STREAM_TIMEOUT_S)}s"
                    break
                except ValueError:
                    # Only reachable past limit=: one event above the ceiling cannot be parsed line by line.
                    error = f"a single hermes event was larger than {SDK_MAX_BUFFER_SIZE} bytes"
                    break
                if not line_b:
                    break
                event = parse_event(line_b.decode("utf-8", errors="replace"))
                if event is None:
                    continue
                done, failure = await self._dispatch(event)
                if done:
                    saw_result = True
                    error = failure
                    break
        except asyncio.CancelledError:
            await stop_process(proc)
            raise
        finally:
            try:
                await asyncio.wait_for(proc.wait(), timeout=120.0)
            except TimeoutError:
                await stop_process(proc)
            try:
                await asyncio.wait_for(stderr_task, timeout=10.0)
            except Exception:
                stderr_task.cancel()
                try:
                    await stderr_task
                except asyncio.CancelledError:
                    pass

        extra = self._redacted(stderr_acc.decode("utf-8", errors="replace")).strip()
        if error:
            error = self._redacted(error)
            return {"error": f"{error}\n{extra}" if extra else error}
        if not saw_result and "unrecognized arguments" in extra:
            return {"error": outdated_hermes_message()}
        # A nonzero exit is a failed turn whatever an earlier turn already put in the usage.
        if proc.returncode not in (None, 0):
            return {"error": extra or f"hermes exited with code {proc.returncode}"}
        if not saw_result:
            # Without the closing event the run stopped early; a client left by an earlier turn
            # would otherwise make this half-run look like a success.
            return {"error": extra or "hermes ended without a result event (the run did not finish)"}
        return {}

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Run the reverse engineering analysis with the Hermes CLI."""
        self.ui.header(self.run_id, self.prompt, self.hermes_model or "hermes default", self.sdk, mode="engineer")
        self.ui.start_analysis()

        if hermes_binary() is None:
            msg = missing_hermes_message()
            self.ui.error(msg)
            self.message_store.save_error(msg)
            return None

        system_prompt, user_message = self._build_prompts()
        opening = await self._opening_message(user_message)
        if not opening:
            return {}
        # A resumed Hermes session already holds the brief; it only gets the user's message.
        turn_prompt = self._first_message(system_prompt, opening)
        resume_session = self.resume_session
        last_result: dict[str, Any] | None = None

        try:
            while True:
                res = await self._one_turn(turn_prompt, resume_session)
                if self.sdk_session_id:
                    resume_session = self.sdk_session_id

                client_path = self.scripts_dir / self._get_client_filename()
                failure = str(res["error"]) if res.get("error") else None
                if failure is None and not client_path.exists():
                    failure = f"hermes finished without writing {client_path.name} in {self.scripts_dir}"
                if failure is not None:
                    self.ui.error(failure)
                    self.message_store.save_error(failure)
                    # A failed follow-up keeps the client an earlier turn finished, and the user may try again.
                    if last_result is None:
                        return None
                    follow = await self._prompt_follow_up()
                    if not follow:
                        return {**last_result, "usage": dict(self.usage_metadata)}  # the failed turns spent too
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
            # The runner keeps what the run had finished.
            exc.partial_result = last_result  # type: ignore[union-attr]
            raise
