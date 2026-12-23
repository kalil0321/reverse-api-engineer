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
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, cast

from .agent_mode import AgentMode
from .base_engineer import BaseEngineer
from .runtime_commands import NEW_PROCESS_GROUP, resolve_windows_command, stop_process_tree
from .tui import ClaudeUI
from .utils import SDK_MAX_BUFFER_SIZE, get_app_dir

# An agy build outside PATH is picked from here.
AGY_BIN_ENV = "RAE_AGY_BIN"
INSTALL_HINT = "Install the Antigravity CLI and sign in with `agy login`"

# A single event line arriving later than this means the CLI is stuck, not busy.
STREAM_TIMEOUT_S = 900.0


# The browser MCP server of an agent run, in agy's configuration as rae-browser-<run id>-<token>. rae removes only the
# servers it recorded in its own data folder, once the run that holds their lock file is gone.
MCP_PREFIX = "rae-browser-"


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
        # Its own group: a Ctrl-C meant for rae must not cut agy off halfway through changing its configuration.
        windows = sys.platform == "win32"
        return subprocess.run(
            resolve_windows_command([binary, "mcp", *args]),
            capture_output=True,
            text=True,
            timeout=60,
            start_new_session=not windows,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if windows else 0,
        )
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def _servers_dir() -> Path:
    return get_app_dir() / "agy-browser-servers"


def _tool_cache() -> Path:
    """Where agy keeps a copy of each MCP server's tool definitions; it stays after the server is removed."""
    return Path.home() / ".gemini" / "antigravity-cli" / "mcp"


def _try_lock(handle: Any) -> bool:
    """An exclusive lock on the open file, without waiting; the OS releases it when its process ends."""
    try:
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _listed() -> dict[str, str] | None:
    """agy's MCP servers by name, with their command line; None when agy does not list them."""
    out = agy_mcp("list")
    if out is None or out.returncode != 0:
        return None
    servers = {}
    for line in out.stdout.splitlines():
        parts = line.split(maxsplit=3)  # NAME TYPE STATUS COMMAND/URL
        if len(parts) == 4 and parts[0] != "NAME":
            servers[parts[0]] = parts[3].strip()
    return servers


def _unregister(name: str, command: list[str]) -> bool:
    """Remove a server rae added, and the tool copy agy keeps for it. True once agy no longer has it as rae added it."""
    listed = _listed()
    if listed is None:
        return False  # agy cannot say: the record stays for the next run
    if name in listed and listed[name] != " ".join(command):
        return True  # a server of that name with another command is not the one rae added: it and its files stay
    if name in listed:
        removed = agy_mcp("remove", name)
        if removed is None or removed.returncode != 0:
            return False
    cache = _tool_cache() / name
    if cache.is_dir() and not cache.is_symlink():
        shutil.rmtree(cache, ignore_errors=True)
    return True


class BrowserServerEntry:
    """One agent run's browser server in agy's configuration, recorded and locked under rae's data folder.

    register and unregister run in threads and take one lock, so neither interleaves with the other. Once unregister
    ran, register adds nothing: an add an interrupt left for later cannot leave a server no one removes.
    """

    def __init__(self, run_id: str, command: list[str]) -> None:
        self.name = f"{MCP_PREFIX}{run_id}-{secrets.token_hex(3)}"
        self.command = command
        self._record = _servers_dir() / f"{self.name}.json"
        self._lock: Any = None
        self._mutex = threading.Lock()
        self._recorded = False  # whether agy may have the server: from the record's write until its removal
        self._closed = False

    def register(self) -> str | None:
        """Record, lock, then add the server. The error when agy refused it; what agy saved anyway is removed."""
        with self._mutex:
            if self._closed:
                return "the run stopped before its browser server was added"
            self._record.parent.mkdir(parents=True, exist_ok=True)
            lock = open(self._record.with_suffix(".lock"), "a+")  # noqa: SIM115  # held for the run
            if not _try_lock(lock):
                lock.close()
                return f"could not lock {self._record.with_suffix('.lock')}"
            self._lock = lock
            self._record.write_text(json.dumps({"name": self.name, "command": self.command}), encoding="utf-8")
            self._recorded = True
            added = agy_mcp("add", self.name, "--", *self.command)
            if added is not None and added.returncode == 0:
                return None
            said = (added.stderr or added.stdout).strip() if added is not None else "agy did not answer"
            if not self._remove():
                said += "; its entry stays for the next agent run to remove"
            return said

    def unregister(self) -> bool:
        """Remove the server, once any add in progress has finished; False leaves the record for the next agent run."""
        with self._mutex:
            self._closed = True
            return self._remove()

    def _remove(self) -> bool:
        # Called with the mutex held.
        done = not self._recorded or _unregister(self.name, self.command)
        if done:
            self._recorded = False
            _unlink(self._record)
        if self._lock is not None:
            self._lock.close()
            self._lock = None
            if done:
                _unlink(self._record.with_suffix(".lock"))
        return done


def _unlink(path: Path) -> None:
    """Delete a file another process may hold open: on Windows that fails, and the next run tries again."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def reclaim_left_servers() -> None:
    """Remove the browser servers of agent runs that ended without removing theirs, such as a run that crashed."""
    try:
        records = sorted(_servers_dir().glob(f"{MCP_PREFIX}*.json"))
    except OSError:
        return
    for record in records:
        lock_path = record.with_suffix(".lock")
        try:
            # Never created here: a lock its run already deleted would otherwise stay forever.
            handle = os.fdopen(os.open(lock_path, os.O_RDWR), "r+")
        except OSError:
            continue
        done = False
        try:
            if not _try_lock(handle):
                continue  # its run is still going
            data = json.loads(record.read_text(encoding="utf-8"))
            name, command = data["name"], data["command"]
            if isinstance(name, str) and name.startswith(MCP_PREFIX) and isinstance(command, list) and all(isinstance(c, str) for c in command):
                done = _unregister(name, command)
        except (OSError, ValueError, KeyError, TypeError):
            pass
        finally:
            handle.close()
        if done:
            _unlink(record)
            _unlink(lock_path)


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
    """Agent mode on agy: rae's browser MCP server is in agy's configuration for the run, then removed, and one that an
    earlier run could not remove is removed first. With agent-browser the agent runs the browser from the shell."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._entry: BrowserServerEntry | None = None

    async def _before_turns(self) -> bool:
        await asyncio.to_thread(reclaim_left_servers)  # first, whatever this run's browser: an earlier run's may be left
        server = self._browser_server()
        if server is None:
            return True
        entry = BrowserServerEntry(self.mcp_run_id, server.command())
        self._entry = entry  # set first: an interrupt during the add leaves the removal to _after_turns
        error = await asyncio.to_thread(entry.register)
        if error is None:
            return True
        self._entry = None  # register removed what agy saved
        msg = f"could not add rae's browser MCP server to agy: {error}"
        self.ui.error(msg)
        self.message_store.save_error(msg)
        return False

    async def _after_turns(self) -> None:
        entry, self._entry = self._entry, None
        if entry is None:
            return
        # Shielded, so a second interrupt stops the wait but never cancels the removal, even one still queued for a
        # thread: it runs, after any add in progress, and Python joins the thread before exiting.
        removing = asyncio.get_running_loop().run_in_executor(None, entry.unregister)
        removed = await asyncio.shield(removing)
        if not removed:
            self.ui.console.print(f"  [yellow]could not remove {entry.name} from agy's MCP servers; the next agent run will[/yellow]")

    async def _opening_message(self, brief: str) -> str | None:
        message = await super()._opening_message(brief)
        if message and self._entry is not None:
            # Two runs at once each see both servers: the agent must use its own, a resumed one included.
            message += f"\n\nYour browser is the MCP server `{self._entry.name}`. Use its tools only, not another browser server's."
        return message
