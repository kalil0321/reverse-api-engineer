"""Cursor Agent SDK (TypeScript) via a Node subprocess bridge."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from typing import Any

from ...system.processes import SDK_MAX_BUFFER_SIZE, stop_process
from ...ui.terminal import ClaudeUI
from ..base import BaseEngineer
from ..hiding import _earlier_capture
from .bridge import BRIDGE_DIR, BRIDGE_SCRIPT, ensure_cursor_bridge_deps
from .hidden import SHELL_NOTE, answer, out_of_reach


class CursorStreamUI(ClaudeUI):
    """Routes `.thinking()` into the Cursor buffer so nothing prints token-sized `..` lines."""

    def __init__(self, engineer: CursorEngineer, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._eng = engineer

    def thinking(self, text: str, max_length: int = 500) -> None:
        _ = max_length
        if text:
            self._eng._cursor_feed_thinking(text)


def call_failed(result: Any) -> bool:
    """Whether a completed call holds an error: an MCP tool's failure is in its result, not in the call's status."""
    if not isinstance(result, dict):
        return False
    value = result.get("value")
    return result.get("status") == "error" or (isinstance(value, dict) and value.get("isError") is True)


class CursorEngineer(BaseEngineer):
    """Reverse engineering using Cursor's TypeScript agent SDK (Node subprocess)."""

    ui: ClaudeUI

    def __init__(
        self,
        run_id: str,
        har_path: Any,
        prompt: str,
        model: str | None = None,
        cursor_model: str | None = None,
        cursor_web_search: bool = True,
        cursor_setting_sources: list[str] | None = None,
        in_run_folder: bool = True,
        **kwargs: Any,
    ) -> None:
        cm = cursor_model or model or "composer-2.5"
        super().__init__(run_id=run_id, har_path=har_path, prompt=prompt, model=cm, **kwargs)
        self.cursor_model = cm
        self.cursor_web_search = cursor_web_search
        self.cursor_setting_sources = cursor_setting_sources
        self.in_run_folder = in_run_folder
        # The tools that mask what they show need bash, and paths that start at one root.
        self.masks_commands = sys.platform != "win32" and not any(map(out_of_reach, (self.scripts_dir, self.work_dir)))
        vb = self.ui.verbose
        from ...repl.ledger import CursorLedgerUI, active

        bridge = active()
        self.ui = CursorLedgerUI(bridge, self, verbose=vb) if bridge else CursorStreamUI(self, verbose=vb)  # type: ignore[assignment]
        self._cursor_thinking_acc = ""
        self._cursor_assistant_acc = ""
        # Cursor streams several `tool_call`/running deltas per call as the args
        # fill in; track which call_ids we've already announced so the UI and
        # json-stream emit exactly one tool_start per logical call.
        self._cursor_started_calls: set[str] = set()
        self._cursor_mcp_names: dict[str, str] = {}  # call id -> the server's own tool

    @staticmethod
    def _cursor_coerce_args(raw: Any) -> dict[str, Any]:
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip().startswith("{"):
            try:
                parsed = json.loads(raw)
                return parsed if isinstance(parsed, dict) else {}
            except json.JSONDecodeError:
                return {}
        return {}

    def _cursor_emit_todo_ui(self, name: str, args: dict[str, Any]) -> None:
        if "todo" not in name.lower():
            return
        todos = args.get("todos")
        if not isinstance(todos, list) or not todos:
            return
        self.ui.todo_updated(todos)
        self.message_store.save_todos(todos)

    def _workspace_cwd(self) -> str:
        """The run's own folder: the one above holds the recordings of every run. Cursor files an agent under its folder,
        so a reopened one stays where it was made."""
        return str(self.scripts_dir if self.in_run_folder else self.scripts_dir.parent.parent)

    @property
    def _hides(self) -> bool:
        return self.privacy is not None and self.masks_commands

    def _work_dir_note(self) -> str:
        return super()._work_dir_note() + (SHELL_NOTE if self._hides else "")

    def _first_message(self, system_prompt: str, opening: str) -> str:
        note = SHELL_NOTE if self._hides and not self.resume_session else ""
        return super()._first_message(system_prompt, opening) + note

    def _request(self, prompt: str, mcp_servers: dict[str, Any] | None, resume_agent_id: str | None) -> dict[str, Any]:
        """What the bridge is asked to do for one turn."""
        req: dict[str, Any] = {"cwd": self._workspace_cwd(), "modelId": self.cursor_model, "prompt": prompt}
        if api_key := os.environ.get("CURSOR_API_KEY"):
            req["apiKey"] = api_key
        if mcp_servers:
            req["mcpServers"] = mcp_servers
        if resume_agent_id:
            req["resumeAgentId"] = resume_agent_id
        if self.cursor_setting_sources:
            req["settingSources"] = [str(x) for x in self.cursor_setting_sources]
        elif self.privacy:
            req["settingSources"] = []  # the user's own MCP servers answer the model without passing through rae
        else:
            req["cursorWebSearch"] = bool(self.cursor_web_search)
        if self._hides and self.privacy:
            masked = (self.privacy.copy, self.privacy.logs, _earlier_capture(self))
            req["hidden"] = {"masked": [str(folder) for folder in masked]}
        return req

    def _merge_usage_from_bridge(self, usage: dict[str, Any] | None) -> None:
        if not isinstance(usage, dict) or not usage:
            return
        for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
            if key in usage and isinstance(usage[key], (int, float)):
                self.usage_metadata[key] = self.usage_metadata.get(key, 0) + int(usage[key])

    def _cursor_reset_stream_buffers(self) -> None:
        self._cursor_thinking_acc = ""
        self._cursor_assistant_acc = ""
        # Each turn is a fresh agent stream; clear announced call IDs so a turn
        # interrupted before a tool's terminal event can't leave stale IDs that
        # suppress tool_start on a later turn (and so the set can't grow forever).
        self._cursor_started_calls.clear()
        self._cursor_mcp_names.clear()

    def _cursor_feed_thinking(self, fragment: str) -> None:
        self._cursor_thinking_acc += fragment

    def _cursor_feed_assistant(self, text: str) -> None:
        """Merge assistant snapshots (Cursor often sends growing full-message text)."""
        if not text:
            return
        old = self._cursor_assistant_acc
        if not old.strip():
            self._cursor_assistant_acc = text
            return
        if text.startswith(old):
            self._cursor_assistant_acc = text
            return
        self._cursor_assistant_acc = old + text

    def _cursor_narrative_nonempty(self) -> bool:
        return bool(self._cursor_thinking_acc.strip() or self._cursor_assistant_acc.strip())

    def _cursor_flush_narrative(self) -> None:
        """Emit accumulated model text as one UI block + one message_store entry."""
        parts: list[str] = []
        if self._cursor_thinking_acc.strip():
            parts.append(self._cursor_thinking_acc.strip())
        if self._cursor_assistant_acc.strip():
            parts.append(self._cursor_assistant_acc.strip())
        combined = "\n\n".join(parts)
        if not combined:
            return
        self.ui.thinking_block(combined)
        self.message_store.save_thinking(combined)
        self._cursor_thinking_acc = ""
        self._cursor_assistant_acc = ""

    async def _dispatch_stream_event(self, event: dict[str, Any]) -> None:
        et = str(event.get("type") or "").lower()
        if et == "thinking" and event.get("text"):
            self._cursor_feed_thinking(str(event["text"]))
        elif et == "assistant" and event.get("text"):
            self._cursor_feed_assistant(str(event["text"]))
        elif et == "tool_call":
            name = str(event.get("name") or "tool")
            status = event.get("status")
            call_id = event.get("callId") or event.get("call_id")
            if status == "running":
                args = self._redacted(self._cursor_coerce_args(event.get("args")))
                # Live todo board reflects the latest snapshot on every delta;
                # this is a TUI-only render and never reaches the json-stream.
                self._cursor_emit_todo_ui(name, args)
                if name == "mcp" and isinstance(args.get("toolName"), str):  # Cursor's one tool for every MCP server
                    own = args.get("providerIdentifier") == "custom-user-tools"  # the shell rae gives it
                    name = args["toolName"] if own else f"mcp__{args.get('providerIdentifier') or 'server'}__{args['toolName']}"
                    inner = args.get("args")
                    args = inner if isinstance(inner, dict) else {}
                    if call_id:
                        self._cursor_mcp_names[call_id] = name
                # Announce the tool exactly once, on the first running delta.
                if call_id and call_id in self._cursor_started_calls:
                    return
                if call_id:
                    self._cursor_started_calls.add(call_id)
                self._cursor_flush_narrative()
                if not self.interactive and self._is_ask_user_tool_name(name):
                    self._emit_json_event({"event": "ask_user_skipped", "count": 1, "tool": name})
                    self.ui.console.print(
                        f"  [dim]AskUserQuestion skipped ({name}; non-interactive mode)[/dim]"
                    )
                self.ui.tool_start(name, args, call_id=call_id)
                self.message_store.save_tool_start(name, args)
            else:
                name = self._cursor_mcp_names.pop(call_id, name) if call_id else name
                res = event.get("result")
                is_err = status == "error" or call_failed(res)
                out = self._redacted(str(res)) if res is not None else None
                self.ui.tool_result(name, is_err, out, call_id=call_id)
                self.message_store.save_tool_result(name, is_err, out)
                if call_id:
                    self._cursor_started_calls.discard(call_id)

    async def _one_turn(  # noqa: C901 - subprocess + NDJSON; splitting obscures control flow
        self,
        prompt: str,
        *,
        mcp_servers: dict[str, Any] | None,
        resume_agent_id: str | None,
    ) -> dict[str, Any]:
        req = self._request(prompt, mcp_servers, resume_agent_id)

        pre = ensure_cursor_bridge_deps()
        if pre:
            return {"error": pre}

        node_exe = shutil.which("node")
        if not node_exe:
            return {"error": "node not found in PATH"}

        self._cursor_reset_stream_buffers()

        proc = await asyncio.create_subprocess_exec(
            node_exe,
            str(BRIDGE_SCRIPT),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(BRIDGE_DIR),
            env=os.environ.copy(),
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

        if proc.stdin:
            try:
                proc.stdin.write(json.dumps(req).encode("utf-8") + b"\n")
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass  # the bridge exited before reading the request; its stderr or exit code says why
            finally:
                if not self._hides:  # the bridge asks nothing back
                    proc.stdin.close()

        assert proc.stdout is not None
        stderr_task = asyncio.create_task(_pump_stderr())
        ret: dict[str, Any] | None = None
        stop_now = False
        try:
            while True:
                try:
                    line_b = await asyncio.wait_for(proc.stdout.readline(), timeout=900.0)
                except TimeoutError:
                    ret = {"error": "cursor bridge: no stdout for 15 minutes (timed out)"}
                    stop_now = True
                    break
                except ValueError:
                    ret = {"error": f"a single cursor bridge event was larger than {SDK_MAX_BUFFER_SIZE} bytes"}
                    stop_now = True
                    break
                if not line_b:
                    if ret is None:
                        await asyncio.wait({stderr_task}, timeout=5.0)  # the bridge's stderr can trail its stdout
                        err_t = stderr_acc.decode("utf-8", errors="replace").strip()
                        rc = proc.returncode
                        if rc is None:
                            try:
                                await asyncio.wait_for(proc.wait(), timeout=5.0)
                            except Exception:
                                pass
                            rc = proc.returncode
                        ret = {"error": err_t or f"cursor bridge stdout closed (exit {rc})"}
                    break
                line = line_b.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(obj, dict):
                    continue
                t = obj.get("type")
                if t == "stream" and isinstance(obj.get("event"), dict):
                    await self._dispatch_stream_event(obj["event"])
                elif t == "ask" and self.privacy and proc.stdin:
                    proc.stdin.write(await answer(self.privacy, obj))
                    await proc.stdin.drain()
                elif t == "agent":
                    self._record_session(obj.get("agentId"))
                elif t == "done":
                    run_result = obj.get("runResult") or {}
                    if not isinstance(run_result, dict):
                        continue
                    if run_result.get("status") == "error":
                        ret = {"error": str(run_result.get("result") or "run error")}
                        break
                    self._merge_usage_from_bridge(obj.get("usage"))
                    had_narrative = self._cursor_narrative_nonempty()
                    self._cursor_flush_narrative()
                    rr = run_result.get("result")
                    if isinstance(rr, str) and rr.strip() and not had_narrative:
                        self.ui.thinking_block(rr)
                        self.message_store.save_thinking(rr)
                    ret = {"ok": True, "agentId": obj.get("agentId")}
                    break
                elif t == "error":
                    msg = str(obj.get("message") or "bridge error")
                    extra = stderr_acc.decode("utf-8", errors="replace").strip()
                    if extra:
                        msg = f"{msg}\n{extra}"
                    ret = {"error": msg}
                    break
        except asyncio.CancelledError:
            await stop_process(proc)
            raise
        except Exception as e:
            if ret is None:
                ret = {"error": str(e)}
        finally:
            if proc.stdin:
                proc.stdin.close()
            if stop_now:
                # A stalled or unreadable stream leaves the bridge mid-run.
                await stop_process(proc)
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

        if ret.get("ok"):
            code = proc.returncode
            if code not in (None, 0):
                err_t = stderr_acc.decode("utf-8", errors="replace").strip()
                return {"error": err_t or f"cursor bridge exited with code {code}"}
        return ret

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        self.ui.header(self.run_id, self.prompt, self.cursor_model, self.sdk, mode=self.mode)
        self.ui.start_analysis()

        dep_err = ensure_cursor_bridge_deps()
        if dep_err:
            self.ui.error(dep_err)
            self.message_store.save_error(dep_err)
            self.ui.console.print("\n[dim]Set CURSOR_API_KEY and ensure Node.js 22.13+ and npm are installed.[/dim]")
            return None

        if not os.environ.get("CURSOR_API_KEY"):
            msg = "CURSOR_API_KEY is not set"
            self.ui.error(msg)
            self.message_store.save_error(msg)
            self.ui.console.print("\n[dim]Create an API key at https://cursor.com/dashboard/integrations[/dim]")
            return None

        if not self._browser_ready():
            return None

        system_prompt, user_message = self._run_prompts()
        opening = await self._opening_message(user_message)
        if not opening:
            return {}
        mcp_servers = self._browser_servers() or None
        # A resumed agent already holds the brief; it only gets the user's message.
        agent_id: str | None = self.resume_session
        last_result: dict[str, Any] | None = None
        turn_prompt: str = self._first_message(system_prompt, opening)

        try:
            while True:
                res = await self._one_turn(turn_prompt, mcp_servers=mcp_servers, resume_agent_id=agent_id)
                if res.get("error"):
                    self.ui.error(str(res["error"]))
                    self.message_store.save_error(str(res["error"]))
                    # A failed follow-up keeps the client an earlier turn finished, and the user may try again.
                    if last_result is None:
                        return None
                    follow = await self._prompt_follow_up()
                    if not follow:
                        return last_result
                    turn_prompt = follow
                    self.message_store.save_prompt(turn_prompt)
                    continue

                aid = res.get("agentId")
                if isinstance(aid, str) and aid:
                    agent_id = aid

                script_path = str(self.scripts_dir / self._get_client_filename())
                local_path = str(self.local_scripts_dir / self._get_client_filename()) if self.local_scripts_dir else None
                self.ui.success(script_path, local_path)
                self._report_usage()

                self.usage_metadata.setdefault("estimated_cost_usd", 0.0)
                self.ui.console.print("  [dim]Usage (Cursor SDK): see dashboard — token counts are best-effort[/dim]")
                it = self.usage_metadata.get("input_tokens", 0)
                ot = self.usage_metadata.get("output_tokens", 0)
                if it or ot:
                    self.ui.console.print(f"  [dim]  input: {it:,} / output: {ot:,} tokens (approx.)[/dim]")

                last_result = {
                    "script_path": script_path,
                    "usage": dict(self.usage_metadata),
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
