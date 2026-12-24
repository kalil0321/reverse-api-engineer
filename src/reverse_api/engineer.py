"""Reverse engineering module with SDK dispatch."""

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    CLINotFoundError,
    McpSdkServerConfig,
    PermissionResultAllow,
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

from .base_engineer import REPORT_CLIENT_VERIFIED_INSTRUCTION, BaseEngineer
from .client_check import ClientCheck
from .repl.bridge import stream_options
from .utils import SDK_MAX_BUFFER_SIZE, build_sdk_effort, build_sdk_env, build_sdk_settings, is_context_overflow_error
from .verification_mcp import ALREADY_RECORDED, DESCRIPTION, INPUT_SCHEMA, RECORDED, SERVER, TOOL

# Suppress claude_agent_sdk logs
logging.getLogger("claude_agent_sdk").setLevel(logging.WARNING)
logging.getLogger("claude_agent_sdk._internal.transport.subprocess_cli").setLevel(logging.WARNING)

_REPORT_MISSING = (
    "This run has no report yet. Write it now to {path}, as described above, with the outcome as it is: `blocked`, `not_found` or"
    " `partial` with its reason when there is no working client. Change nothing else, and do not try the site again."
)


class ClaudeEngineer(BaseEngineer):
    """Uses Claude Agent SDK to analyze HAR files and generate Python API scripts."""

    # Set when the session dies with a context-window overflow ("Prompt is
    # too long"). The conversation itself exceeds the model's limit at that
    # point, so no further query on the same client can succeed and the
    # follow-up loop must not offer another turn.
    _context_overflowed = False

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

    async def _handle_tool_permission(self, tool_name: str, input_data: dict[str, Any], context: ToolPermissionContext) -> PermissionResultAllow:
        """Handle tool permission requests, with interactive UI for AskUserQuestion."""
        if tool_name == "AskUserQuestion":
            questions = input_data.get("questions", [])
            answers = await self._ask_user_questions(questions)
            return PermissionResultAllow(
                updated_input={"questions": questions, "answers": answers},
            )

        # Auto-approve all other tools
        return PermissionResultAllow(updated_input=input_data)

    def _build_verification_tool(self) -> SdkMcpTool[dict[str, Any]]:
        """The report_client_verified SdkMcpTool itself (handler + schema),
        separate from _build_verification_mcp_server's server-wrapping step
        purely so tests can call `.handler(args)` directly — create_sdk_mcp_
        server hands back an opaque MCP `Server` instance with no easy way
        to reach back into an individual tool's handler for a unit test.

        So the agent can explicitly report a real, observed live-
        verification success, instead of the caller trying to infer that
        after the fact from the agent's own Bash tool-call text.

        Replaces the previous approach entirely (see base_engineer.py's
        REPORT_CLIENT_VERIFIED_INSTRUCTION for the full history: eight
        rounds of automated review kept finding new ways a Bash command
        could *look* like a real client execution without being one).
        Suggested directly by the upstream maintainer on the PR this
        shipped in — a deliberate tool call closes that whole bug class by
        construction rather than risking a ninth parsing edge case.

        Built fresh per call (not a module-level singleton): the inner
        tool function is a closure over `self`, so it needs this specific
        engineer instance's `_emit_json_event`/`scripts_dir`/
        `_get_client_filename`, not a shared one. The same closure also
        holds `already_reported`, a per-session (not per-instance) guard —
        flagged by automated review: the tool's own description already
        tells the agent to call it exactly once, but that's prompt text
        only, not enforced, so a misbehaving or confused agent calling it
        twice would otherwise emit two client_executed records for one
        job. A closure-local flag is enough here (no need to touch
        __init__/self for state that only needs to last one session) —
        rebuilt fresh alongside the rest of this tool every time
        analyze_and_generate starts one.
        """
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
            # Deliberately no manual message_store/UI logging here — the
            # generic ToolUseBlock/ToolResultBlock handling in
            # _process_streaming_response already logs every tool call,
            # this one included, the same way it does for Bash/Read/etc.
            self._client_verified()
            return {"content": [{"type": "text", "text": RECORDED}]}

        return report_client_verified

    def _build_verification_mcp_server(self) -> McpSdkServerConfig:
        """In-process MCP server exposing report_client_verified — see
        _build_verification_tool's own docstring for the full reasoning."""
        return create_sdk_mcp_server(
            name=SERVER, tools=[self._build_verification_tool()]
        )

    def _get_codegen_instructions(self) -> str:
        """BaseEngineer's own codegen instructions, plus the
        report_client_verified tool-call instruction — scoped to this
        Claude-SDK-specific override (inherited by ClaudeAutoEngineer too)
        rather than living in the shared base method, since that tool only
        exists for this backend. Flagged by automated review: appending it
        in BaseEngineer directly meant OpenCode/Copilot/Cursor sessions
        were also being told to call a tool that was never registered in
        their environment. Docs mode still gets no suffix — BaseEngineer's
        own version already returns before any run_command-related content
        would apply, so there's nothing to append here either.
        """
        instructions = super()._get_codegen_instructions()
        if self.output_mode == "docs":
            return instructions
        return instructions + REPORT_CLIENT_VERIFIED_INSTRUCTION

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
                self.ui.tool_start(block.name, block.input, call_id=getattr(block, "id", None))
                self.message_store.save_tool_start(block.name, block.input, call_id=getattr(block, "id", None))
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

        from .pricing import calculate_cost

        # total_cost_usd is the SDK's own figure, cumulative over the session, a resumed one included.
        cost = (
            max(0.0, float(message.total_cost_usd) - self.cost_before)
            if isinstance(message.total_cost_usd, (int, float))
            else calculate_cost(
                model_id=self.model,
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
                if message.subtype == "error_max_budget_usd":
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
        if self._report_path is None or self._report_path.exists() or self._over_budget():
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

        options = ClaudeAgentOptions(
            max_buffer_size=SDK_MAX_BUFFER_SIZE,
            system_prompt=system_prompt,
            mcp_servers={**self._browser_servers(), "verification": self._build_verification_mcp_server()},
            allowed_tools=self._allowed_tools(),
            permission_mode=self.permission_mode,
            max_budget_usd=self.max_cost,  # Claude Code counts this run's spending, not what a reopened session had spent
            can_use_tool=self._handle_tool_permission,
            cwd=str(self.scripts_dir.parent.parent),
            model=self.model,
            env=build_sdk_env(),
            **build_sdk_settings(),
            **build_sdk_effort(self.model),
            **stream_options(self.model),
            **self._resume_options(),
            stderr=self._handle_cli_stderr,
        )

        last_result: dict[str, Any] | None = None

        try:
            async with ClaudeSDKClient(options=options) as client:
                opening = await self._opening_message(user_message)
                if not opening:
                    return {}
                await client.query(opening)

                last_result = await self._process_streaming_response(client)
                await self._first_turn_ended(client)
                if last_result is None:
                    return None
                last_result = await self._missing_report(client, last_result)

                while True:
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
                    elif self.budget_exceeded:
                        return last_result
                    elif self._context_overflowed:
                        # The conversation exceeds the context window; every
                        # further query would fail the same way, so end the
                        # follow-up loop instead of offering another turn.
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


def run_reverse_engineering(
    run_id: str,
    har_path: Path,
    prompt: str,
    *,
    sdk: str = "claude",
    json_event_sink: Any = None,
    max_cost: float | None = None,
    resume_session: str | None = None,
    cost_before: float = 0.0,
    on_session: Callable[[str], None] | None = None,
    **options: Any,
) -> dict[str, Any] | None:
    """Engineer a capture on ``sdk``.

    ``options`` go to its engineer: those every engineer takes (output_dir, output_language, output_mode,
    interactive...) and the SDK's own, which ``sdks.py`` reads from the config. resume_session, cost_before
    and on_session reopen and record the SDK session, see BaseEngineer.
    """
    from .sdks import sdk_for

    engineer = sdk_for(sdk).engineer_class()(run_id=run_id, har_path=har_path, prompt=prompt, sdk=sdk, **options)
    engineer.resume_session, engineer.cost_before, engineer.on_session = resume_session, cost_before, on_session

    engineer.max_cost = max_cost

    if json_event_sink is not None:
        from .json_stream import attach_json_stream_to_engineer

        attach_json_stream_to_engineer(engineer, json_event_sink)

    from .runner import run_engine

    outcome = run_engine(engineer)
    if outcome.stopped:
        # A stopped run keeps what it had done, as an agent run does.
        return {"usage": outcome.usage, **(outcome.result or {}), "error": "interrupted", **outcome.notes.fields()}
    result = outcome.failed() or outcome.result
    return {**result, **outcome.notes.fields()} if result else result
