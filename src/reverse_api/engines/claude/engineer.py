"""Reverse engineering module with SDK dispatch."""

import asyncio
import logging
from typing import Any, Literal

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLINotFoundError,
    HookMatcher,
    McpSdkServerConfig,
    PermissionResult,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultError,
    ResultMessage,
    SdkMcpTool,
    StreamEvent,
    SystemMessage,
    TextBlock,
    ThinkingBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    tool,
)

from ...checks.client import ClientCheck
from ...checks.server import ALREADY_RECORDED, DESCRIPTION, INPUT_SCHEMA, RECORDED, SERVER, TOOL
from ...privacy.run import ending_well
from ...repl.ledger import stream_options
from ...system.processes import SDK_MAX_BUFFER_SIZE
from ..base import REPORT_CLIENT_VERIFIED_INSTRUCTION, BaseEngineer
from ..hiding import masked_answer
from .options import build_sdk_effort, build_sdk_env, build_sdk_settings, is_context_overflow_error
from .sandbox import Sandbox, outside_env
from .stopping import interrupted_first

# Suppress claude_agent_sdk logs
logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
logging.getLogger("claude_agent_sdk._internal.transport.subprocess_cli").setLevel(logging.WARNING)

_REPORT_MISSING = (
    "This run has no report yet. Write it now to {path}, as described above, with the outcome as it is: `blocked`, `not_found` or"
    " `partial` with its reason when there is no working client. Change nothing else, and do not try the site again."
)

# Seconds. Claude Code shows the answer as it is when a hook takes longer.
MASKING_TIMEOUT = 600.0


class ClaudeEngineer(BaseEngineer):
    """Uses Claude Agent SDK to analyze HAR files and generate Python API scripts."""

    # Set when the session dies with a context-window overflow ("Prompt is
    # too long"). The conversation itself exceeds the model's limit at that
    # point, so no further query on the same client can succeed and the
    # follow-up loop must not offer another turn.
    _context_overflowed = False
    _sandbox: Sandbox | None = None

    def _note_session(self, message: Any) -> None:
        sid = getattr(message, "session_id", None)
        if sid is None and isinstance(message, SystemMessage):
            sid = message.data.get("session_id")
        self._record_session(sid)

    def _resume_options(self) -> dict[str, Any]:
        return {"resume": self.resume_session} if self.resume_session else {}

    def _report_failure(self, e: Exception) -> str:
        """Shows why the run failed in Claude Code's own words, without the SDK's wrapping, and saves it."""
        if isinstance(e, ResultError):
            message = "; ".join(e.errors) or e.result or e.subtype or "Claude Code stopped with an error"
        else:
            message = str(e) or type(e).__name__
        gone = bool(self.resume_session) and "No conversation found" in message
        if gone:
            message = "Claude Code no longer has this run's conversation on this machine · start a new run, or re-engineer it from its capture"
        self.ui.error(message)
        if not gone:  # the run's conversation did not change, so its log keeps no trace of the attempt
            self.message_store.save_error(message)
        if isinstance(e, CLINotFoundError):
            self.ui.console.print("\n[dim]Make sure Claude Code CLI is installed: npm install -g @anthropic-ai/claude-code[/dim]")
        return message

    def _print_context_overflow_help(self) -> None:
        """Explain a context-window overflow and how to continue."""
        self.ui.console.print()
        self.ui.console.print("  [yellow]The session ran out of context window (too much captured traffic for one conversation).[/yellow]")
        self.ui.console.print("  [dim]This session can't continue, but progress is saved: generated files are in[/dim]")
        self.ui.console.print(f"  [dim]{self.scripts_dir}[/dim]")
        self.ui.console.print(f"  [dim]Start a new run for this target (run id: {self.run_id}) to keep iterating —[/dim]")
        self.ui.console.print("  [dim]it picks up the existing client and HAR from disk. A shorter browsing[/dim]")
        self.ui.console.print("  [dim]session (fewer pages before closing the browser) also keeps the HAR smaller.[/dim]")

    async def _handle_tool_permission(self, tool_name: str, input_data: dict[str, Any], context: ToolPermissionContext) -> PermissionResult:
        """Handle tool permission requests, with interactive UI for AskUserQuestion."""
        if self._sandbox and (refused := await self._sandbox.refusal(tool_name, input_data)):
            return PermissionResultDeny(message=refused)
        if tool_name == "AskUserQuestion":
            questions = input_data.get("questions", [])
            answers = await self._ask_user_questions(questions)
            return PermissionResultAllow(
                updated_input={"questions": questions, "answers": answers},
            )

        # Approve every other tool: a sandboxed run refused what it may not do above
        return PermissionResultAllow(updated_input=input_data)

    def _build_verification_tool(self) -> SdkMcpTool[dict[str, Any]]:
        """The tool the agent calls once its client has run for real. Built for each session, which records it once."""
        already_reported = False
        check = ClientCheck(
            self.scripts_dir / self._get_client_filename(), self._report_path, has_browser=self._has_browser(), page_seen=self._page_seen
        )
        turn = asyncio.Lock()

        @tool(TOOL, DESCRIPTION, INPUT_SCHEMA)
        async def report_client_verified(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal already_reported
            async with turn:  # two calls at once must not both be the first
                if already_reported:
                    return {"content": [{"type": "text", "text": ALREADY_RECORDED}]}
                if left := await asyncio.to_thread(check.left_to_do):
                    return {"content": [{"type": "text", "text": left}], "is_error": True}
                already_reported = True
            # The response loop already shows and logs this call, as any other tool's.
            self._client_verified()
            return {"content": [{"type": "text", "text": RECORDED}]}

        return report_client_verified

    def _build_verification_mcp_server(self) -> McpSdkServerConfig:
        """The in-process server that offers the verification tool."""
        return create_sdk_mcp_server(
            name=SERVER, tools=[self._build_verification_tool()]
        )

    def _get_codegen_instructions(self) -> str:
        """The shared instructions, plus the one to call the verification tool, which not every engine has."""
        return super()._get_codegen_instructions() + REPORT_CLIENT_VERIFIED_INSTRUCTION

    _USAGE_ACCUMULATE_KEYS = {
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
    }

    def _accumulate_usage(self, usage: dict) -> None:
        """Merge usage data, summing token counts instead of replacing."""
        for key, value in usage.items():
            if key in self._USAGE_ACCUMULATE_KEYS and isinstance(value, (int, float)):
                self.usage_metadata[key] = self.usage_metadata.get(key, 0) + value
            else:
                self.usage_metadata[key] = value

    def _record_tool_results(self, blocks: list[Any]) -> None:
        """Tool results come back in user messages: always logged, for /resume to replay, and shown by the session."""
        for block in blocks:
            if isinstance(block, ToolResultBlock):
                output = block.content
                text = (
                    "\n".join(str(item.get("text", "")) if isinstance(item, dict) else str(item) for item in output)
                    if isinstance(output, list)
                    else str(output or "")
                )
                name = self._tool_names.get(block.tool_use_id, "Tool")
                if self.privacy:
                    text = self.privacy.redact(text)
                saved = text if len(text) <= 20000 else f"{text[:20000]}\n[{len(text) - 20000} more characters not saved]"
                self.message_store.save_tool_result(name, bool(block.is_error), saved, call_id=block.tool_use_id)
                if self.ui.shows_tool_results:
                    self.ui.tool_result(name, bool(block.is_error), text, call_id=block.tool_use_id)

    def _record_assistant(self, message: AssistantMessage) -> str | None:
        """Shows and logs an assistant message's blocks. Claude Code's own notice of a failed call is returned instead:
        the turn's error result says the same, and a turn Claude Code recovers from needs no error at all."""
        last_tool_name: str | None = None
        notice: str | None = None
        for block in message.content:
            if isinstance(block, ToolUseBlock):
                last_tool_name = block.name
                if tool_id := getattr(block, "id", None):
                    self._tool_names[tool_id] = block.name
                shown = self._redacted(block.input)
                self.ui.tool_start(block.name, shown, call_id=getattr(block, "id", None))
                self.message_store.save_tool_start(block.name, shown, call_id=getattr(block, "id", None))
            elif isinstance(block, ToolResultBlock):
                is_error = block.is_error if block.is_error else False

                output = None
                if getattr(block, "content", None) is not None:
                    output = block.content
                elif getattr(block, "result", None) is not None:
                    output = getattr(block, "result", None)
                elif getattr(block, "output", None) is not None:
                    output = getattr(block, "output", None)

                tool_name = last_tool_name or "Tool"
                output_text: str | None
                if isinstance(output, list):
                    output_text = "\n".join(
                        str(item["text"])
                        if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str)
                        else str(item)
                        for item in output
                    )
                else:
                    output_text = str(output) if output is not None else None
                if self.privacy and output_text:
                    output_text = self.privacy.redact(output_text)
                self.ui.tool_result(tool_name, is_error, output_text, call_id=getattr(block, "tool_use_id", None))
                self.message_store.save_tool_result(tool_name, is_error, output_text, call_id=getattr(block, "tool_use_id", None))
            elif isinstance(block, TextBlock) and message.error:
                notice = block.text
            elif isinstance(block, TextBlock):
                self.ui.thinking(block.text)
                self.message_store.save_thinking(block.text)
            elif isinstance(block, ThinkingBlock):
                self.ui.thinking_note(block.thinking)
        return notice

    def _settle_cost(self, message: ResultMessage) -> None:
        """Sets the run's cost from its result, a failed one included: it was paid for all the same."""
        input_tokens = self.usage_metadata.get("input_tokens", 0)
        output_tokens = self.usage_metadata.get("output_tokens", 0)
        cache_creation_tokens = self.usage_metadata.get("cache_creation_input_tokens", 0)
        cache_read_tokens = self.usage_metadata.get("cache_read_input_tokens", 0)

        from ..pricing import calculate_cost
        from ...config import DEFAULT_CLAUDE_MODEL

        # total_cost_usd is the SDK's own figure, cumulative over the session, a resumed one included.
        cost = (
            max(0.0, float(message.total_cost_usd) - self.cost_before)
            if isinstance(message.total_cost_usd, (int, float))
            else calculate_cost(
                model_id=self.model or DEFAULT_CLAUDE_MODEL,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_creation_tokens=cache_creation_tokens,
                cache_read_tokens=cache_read_tokens,
            )
        )
        self.usage_metadata["estimated_cost_usd"] = cost

    async def _process_streaming_response(self, client: ClaudeSDKClient) -> dict[str, Any] | None:
        """Process a single streaming response from the SDK client.

        Returns a result dict on success, or None on error.
        """
        notice: str | None = None
        async for message in client.receive_response():
            self._note_session(message)
            if isinstance(message, StreamEvent):
                event = message.event
                delta = event.get("delta") if event.get("type") == "content_block_delta" else None
                if isinstance(delta, dict) and message.parent_tool_use_id is None:
                    if delta.get("type") == "text_delta":
                        self.ui.stream_text(delta.get("text", ""))
                    elif delta.get("type") == "thinking_delta":
                        self.ui.stream_thinking(delta.get("thinking", ""))
                continue
            # Only ResultMessage carries billable per-query totals; AssistantMessage.usage
            # repeats for every content block of a response and would double count.
            if isinstance(message, ResultMessage) and isinstance(message.usage, dict):
                self._accumulate_usage(message.usage)

            if isinstance(message, AssistantMessage):
                notice = self._record_assistant(message) or notice

            elif isinstance(message, UserMessage) and isinstance(message.content, list):
                self._record_tool_results(message.content)

            elif isinstance(message, ResultMessage):
                if self.usage_metadata or isinstance(message.total_cost_usd, (int, float)):
                    self._settle_cost(message)
                if message.subtype == "error_max_budget_usd" or self._over_budget():
                    self.budget_exceeded = True
                    self.ui.error(self._budget_error())
                    self.message_store.save_error(self._budget_error())
                    return None
                if message.is_error:
                    error_text = message.result or notice or "Unknown error"
                    self.ui.error(error_text)
                    self.message_store.save_error(error_text)
                    if is_context_overflow_error(error_text):
                        self._context_overflowed = True
                        self._print_context_overflow_help()
                    return None
                else:
                    script_path = str(self.scripts_dir / self._get_client_filename())
                    local_path = str(self.local_scripts_dir / self._get_client_filename()) if self.local_scripts_dir else None
                    self.ui.success(script_path, local_path)

                    if self.usage_metadata:
                        self.ui.usage(self.usage_metadata)

                    result: dict[str, Any] = {
                        "script_path": script_path,
                        "usage": dict(self.usage_metadata),
                    }
                    # The model too, for the card a resume replays: a resumed run can change it.
                    self.message_store.save_result({**result, "model": self.model})
                    return result

        return None

    masks_commands = True

    async def _mask_answer(self, given: Any, _tool_use_id: str | None, _context: Any) -> Any:
        answer = given.get("tool_response")
        shown = await masked_answer(self.privacy, str(given["tool_name"]), given.get("tool_input"), answer) if self.privacy else answer
        return {} if shown == answer else {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": shown}}

    async def _show_its_code(self, given: Any, _tool_use_id: str | None, _context: Any) -> Any:
        asked = given["tool_input"]
        if not self.privacy or not isinstance(command := asked.get("command"), str):
            return {}
        # The sandbox cannot read the vault.
        changed = ending_well(command) if self.sandboxed else self.privacy.shell_command(command)
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {**asked, "command": changed}}}

    # Engineer runs accept the agent's edits; agent runs also drive a browser, so nothing waits for approval.
    permission_mode: Literal["acceptEdits", "bypassPermissions"] = "acceptEdits"
    names_folder_with_claude = True

    def _allowed_tools(self) -> list[str]:
        """Tools approved up front; [] is the SDK's default."""
        return []

    async def _first_turn_ended(self, client: ClaudeSDKClient) -> None:
        return None

    async def _missing_report(self, client: ClaudeSDKClient, last_result: dict[str, Any]) -> dict[str, Any]:
        """Asks for the report of a run that stopped without one, as a blocked agent does; its reason is worth the turn."""
        if self._report_path is None or self._report_path.exists():
            return last_result
        ask = _REPORT_MISSING.format(path=self._report_path)
        try:
            self.message_store.save_prompt(ask)
            await client.query(ask)
            return await self._process_streaming_response(client) or last_result
        except Exception as e:  # the run ends with what the first turn did
            self._failure_hint(self._report_failure(e))
            return last_result

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Runs the conversation with Claude: the brief, then follow-ups in the same session."""
        self.ui.header(self.run_id, self.prompt, self.model, self.sdk, mode=self.mode)
        self.ui.start_analysis()

        # Fresh SDK session, fresh context window: clear any overflow state
        # left over from a previous run on a reused engineer instance.
        self._context_overflowed = False

        if not self._browser_ready():
            return None
        system_prompt, user_message = self._run_prompts()

        browser_servers = self._browser_servers()
        if self.sandboxed:
            browser_servers = {name: {**server, "env": outside_env()} for name, server in browser_servers.items()}
            self._sandbox = Sandbox([self.scripts_dir], self.work_dir, self._capture_dirs(), self._start_url(), tuple(browser_servers))
        held: dict[str, Any] = (
            self._sandbox.options()
            if self._sandbox
            else {
                "permission_mode": self.permission_mode,
                "cwd": str(self.scripts_dir if self.privacy else self.scripts_dir.parent.parent),
                "env": build_sdk_env(),
                **build_sdk_settings(),
            }
        )
        if self.privacy:
            before = held.get("hooks", {}).get("PreToolUse", [])
            held["hooks"] = {
                "PreToolUse": [*before, HookMatcher(matcher="Bash", hooks=[self._show_its_code])],
                "PostToolUse": [HookMatcher(hooks=[self._mask_answer], timeout=MASKING_TIMEOUT)],
            }
        options = ClaudeAgentOptions(
            max_buffer_size=SDK_MAX_BUFFER_SIZE,
            system_prompt=system_prompt,
            mcp_servers={**browser_servers, "verification": self._build_verification_mcp_server()},
            allowed_tools=self._allowed_tools(),
            max_budget_usd=self.max_cost,  # Claude Code counts this run's spending, not what a reopened session had spent
            can_use_tool=self._handle_tool_permission,
            model=self.model,
            **held,
            **build_sdk_effort(self.model),
            **stream_options(self.model),
            **self._resume_options(),
            stderr=self._handle_cli_stderr,
        )

        last_result: dict[str, Any] | None = None

        try:
            async with ClaudeSDKClient(options=options) as client, interrupted_first(client):
                opening = await self._opening_message(user_message)
                if not opening:
                    return {}
                await client.query(opening)

                last_result = await self._process_streaming_response(client)
                await self._first_turn_ended(client)
                if last_result is None:
                    return None
                last_result = await self._missing_report(client, last_result)

                while not self.budget_exceeded:
                    follow_up = await self._prompt_follow_up()
                    if not follow_up:
                        return last_result

                    self.ui.console.print()
                    self.message_store.save_prompt(follow_up)
                    try:
                        await client.query(follow_up)
                        result = await self._process_streaming_response(client)
                    except Exception as e:  # the run ends with the client the turn before finished
                        self._failure_hint(self._report_failure(e))
                        return last_result
                    if result is not None:
                        last_result = result
                    elif self._context_overflowed:
                        # The conversation exceeds the context window; every
                        # further query would fail the same way, so end the
                        # follow-up loop instead of offering another turn.
                        return last_result
                return last_result

        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            # The runner keeps what the run had finished.
            exc.partial_result = last_result  # type: ignore[union-attr]
            raise
        except Exception as e:
            self._failure_hint(self._report_failure(e))
            return None
        return last_result  # the client's exit swallowed an error


# Keep old class name for backwards compatibility
APIReverseEngineer = ClaudeEngineer
