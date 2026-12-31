"""GitHub Copilot SDK implementation for reverse engineering."""

import asyncio
import re
import sys
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from copilot import (
        PostToolUseFailureHookInput,
        PostToolUseFailureHookOutput,
        PostToolUseHookInput,
        PostToolUseHookOutput,
        PreToolUseHookInput,
        PreToolUseHookOutput,
    )

from ...config import ConfigManager, seconds_setting
from ...paths import get_config_path
from ...privacy.run import ends_session
from ..base import BaseEngineer
from ..hiding import masked_answer

# A session has no time limit, only a limit on silence: Copilot sends events while the agent works.
SILENCE_LIMIT = 600.0


def copilot_silence_limit() -> float:
    """How long Copilot may send nothing before the session stops, in seconds."""

    def configured() -> object:
        try:
            return ConfigManager(get_config_path(), warn=False).get("copilot_silence_limit")
        except Exception:
            return None

    return seconds_setting("RAE_COPILOT_SILENCE_LIMIT", configured, SILENCE_LIMIT)


def tool_output_text(result: Any) -> str | None:
    """The text a Copilot tool returned, from a ToolResult or its wire form."""
    if result is None:
        return None
    if isinstance(result, dict):
        text = result.get("textResultForLlm") or result.get("text_result_for_llm")
        return str(text) if text else None
    text = getattr(result, "text_result_for_llm", None)
    return str(text) if text else None


class CopilotEngineer(BaseEngineer):
    """Uses GitHub Copilot SDK to analyze HAR files and generate API scripts."""

    masks_commands = sys.platform != "win32"  # the failure hook cannot replace the PowerShell error

    def __init__(
        self,
        run_id: str,
        har_path: Any,
        prompt: str,
        copilot_model: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(run_id=run_id, har_path=har_path, prompt=prompt, **kwargs)
        self.copilot_model = copilot_model or "gpt-5"
        self._last_event = 0.0  # monotonic time of Copilot's last event, set on the event loop
        self._asking = 0  # questions waiting for the user, who may take longer than the silence limit
        self._question_lock = asyncio.Lock()

    def _build_ask_user_tool(self) -> Any:
        """Build the ask_user_question custom tool for Copilot sessions."""
        try:
            from copilot import define_tool
        except ImportError:
            raise ImportError(
                "GitHub Copilot SDK not installed. From source: uv sync --extra copilot. Installed: pip install 'reverse-api-engineer[copilot]'"
            ) from None

        from pydantic import BaseModel, Field

        class QuestionOption(BaseModel):
            label: str = Field(description="Display text for this option")
            description: str = Field(default="", description="Explanation of what this option means")

        class Question(BaseModel):
            question: str = Field(description="The question to ask the user")
            header: str = Field(default="", description="Short label for context")
            options: list[QuestionOption] = Field(default_factory=list, description="Available choices")
            multiSelect: bool = Field(default=False, description="Allow multiple selections")

        class AskUserParams(BaseModel):
            questions: list[Question] = Field(description="Questions to ask the user")

        # Capture self for use in the tool handler
        engineer = self

        @define_tool(description="Ask the user a clarifying question. Use when you need user input to proceed.")
        async def ask_user_question(params: AskUserParams) -> str:
            # Convert pydantic models to dicts for the shared method
            question_dicts = [q.model_dump() for q in params.questions]
            engineer._asking += 1
            try:
                async with engineer._question_lock:  # the UI shows one question at a time
                    answers = await engineer._ask_user_questions(question_dicts)
            finally:
                engineer._asking -= 1
                engineer._last_event = time.monotonic()
            return "\n".join(f"{k}: {v}" for k, v in answers.items())

        return ask_user_question

    async def _open_copilot_session(self, client: Any, **config: Any) -> Any:
        """A new Copilot session, or the saved one when resuming: the Copilot CLI keeps sessions between runs."""
        if self.resume_session:
            session = await client.resume_session(self.resume_session, **config)
        else:
            session = await client.create_session(**config)
        self._record_session(session.session_id)
        return session

    async def _wait_until_done(self, done: asyncio.Event, started: float) -> bool:
        """Wait for the session to finish; False once Copilot has sent nothing for the silence limit."""
        limit = copilot_silence_limit()
        while not done.is_set():
            remaining = limit if self._asking else self._last_event + limit - time.monotonic()
            if remaining <= 0:
                elapsed = time.monotonic() - started
                message = f"Copilot sent nothing for {limit:.0f} s, {elapsed:.0f} s into the session"
                self.ui.error(message)
                self.message_store.save_error(message)
                return False
            try:
                await asyncio.wait_for(done.wait(), timeout=remaining)
            except TimeoutError:
                pass
        return True

    def _event_handler(self, done: asyncio.Event, errors: list[str]) -> Callable[[Any], None]:
        """Streams a session's text, reasoning and usage into the UI; ``done`` is set once the session is idle.

        The SDK may call this from another thread, hence ``call_soon_threadsafe`` for the event.
        """
        loop = asyncio.get_running_loop()

        def mark() -> None:
            self._last_event = time.monotonic()

        def on_event(event: Any) -> None:
            try:
                on_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_loop = False
            if on_loop:
                mark()
            else:  # set on the loop, so the wait never reads a time an event is about to replace
                loop.call_soon_threadsafe(mark)
            kind = getattr(event.type, "value", str(event.type))
            data = getattr(event, "data", None)
            if kind == "assistant.message_delta":
                delta = getattr(data, "delta_content", "") or ""
                if delta:
                    self.ui.stream_text(delta)
            elif kind == "assistant.reasoning_delta":
                delta = getattr(data, "delta_content", "") or ""
                if delta:
                    self.ui.stream_thinking(delta)
            elif kind == "assistant.reasoning":
                if content := getattr(data, "content", "") or "":
                    self.ui.thinking_note(content)
            elif kind == "assistant.message":
                content = getattr(data, "content", "") or ""
                if content.strip():
                    self.ui.thinking(content)
                    self.message_store.save_thinking(content)
            elif kind == "assistant.usage":
                for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
                    value = getattr(data, key, None)
                    if isinstance(value, int):
                        self.usage_metadata[key] = self.usage_metadata.get(key, 0) + value
            elif kind == "session.error":
                errors.append(str(getattr(data, "message", "") or "Copilot session error"))
                loop.call_soon_threadsafe(done.set)  # an error need not be followed by idle
            elif kind == "session.compaction_start":
                self.ui.console.print("  [dim]session compacting...[/dim]")
            elif kind == "session.compaction_complete":
                self.ui.console.print("  [dim]session compaction complete[/dim]")
            elif kind == "session.idle":
                loop.call_soon_threadsafe(done.set)

        return on_event

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Run the reverse engineering analysis with GitHub Copilot."""
        try:
            from copilot import CopilotClient, PermissionHandler
        except ImportError:
            self.ui.error(
                "GitHub Copilot SDK not installed. From source: uv sync --extra copilot. Installed: pip install 'reverse-api-engineer[copilot]'"
            )
            return None

        self.ui.header(self.run_id, self.prompt, self.copilot_model, self.sdk, mode=self.mode)
        self.ui.start_analysis()

        if not self._browser_ready():
            return None

        system_prompt, user_message = self._run_prompts()
        opening = await self._opening_message(user_message)
        if not opening:
            return {}
        prompt = self._first_message(system_prompt, opening)

        done_event = asyncio.Event()
        errors: list[str] = []

        client = None
        finished: dict[str, Any] | None = None
        try:
            ask_user_tool = self._build_ask_user_tool()

            client = CopilotClient(use_logged_in_user=True)
            await client.start()

            servers = self._browser_servers()
            session = await self._open_copilot_session(
                client,
                model=self.copilot_model,
                streaming=True,
                **({"working_directory": str(self.scripts_dir)} if self.privacy else {}),
                infinite_sessions={"enabled": True},
                tools=[ask_user_tool],
                **({"mcp_servers": servers} if servers else {}),
                on_permission_request=PermissionHandler.approve_all,
                hooks=self._tool_hooks(),
            )

            session.on(self._event_handler(done_event, errors))

            started = self._last_event = time.monotonic()
            await session.send(prompt)

            if not await self._wait_until_done(done_event, started):
                return None

            if errors:
                self.ui.error(errors[-1])
                self.message_store.save_error(errors[-1])
                return None

            script_path = str(self.scripts_dir / self._get_client_filename())
            local_path = str(self.local_scripts_dir / self._get_client_filename()) if self.local_scripts_dir else None
            self.ui.success(script_path, local_path)

            # GitHub subscription: cost is $0 (included in Copilot subscription)
            self.usage_metadata["estimated_cost_usd"] = 0.0
            self._report_usage()

            input_tokens = self.usage_metadata.get("input_tokens", 0)
            output_tokens = self.usage_metadata.get("output_tokens", 0)
            if input_tokens > 0 or output_tokens > 0:
                self.ui.console.print("  [dim]Usage:[/dim]")
                if input_tokens > 0:
                    self.ui.console.print(f"  [dim]  input: {input_tokens:,} tokens[/dim]")
                if output_tokens > 0:
                    self.ui.console.print(f"  [dim]  output: {output_tokens:,} tokens[/dim]")
                self.ui.console.print("  [dim]  cost: $0.00 (Copilot subscription)[/dim]")

            finished = {
                "script_path": script_path,
                "usage": dict(self.usage_metadata),
            }
            self.message_store.save_result(finished)
            return finished

        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            exc.partial_result = None  # type: ignore[union-attr]  # one turn, not finished
            raise

        except Exception as e:
            self.ui.error(str(e))
            self.message_store.save_error(str(e))
            self._failure_hint(str(e))
            return None

        finally:
            # Always stop the client to avoid resource leaks
            if client is not None:
                try:
                    await client.stop()
                except Exception:
                    pass
                except (asyncio.CancelledError, KeyboardInterrupt) as exc:
                    exc.partial_result = finished  # type: ignore[union-attr]  # stopped while shutting down: the run had finished
                    raise

    def _failure_hint(self, message: str) -> None:
        self.ui.console.print("\n[dim]Make sure GitHub Copilot CLI is installed and you are logged in: gh auth login[/dim]")

    def _tool_hooks(self) -> dict[str, Any]:
        """Copilot's tool hooks, showing and saving each tool call and its result. (No postponed annotations in
        this module: Copilot's define_tool reads the ask-user tool's parameter type at runtime.)"""

        async def on_pre_tool_use(input: "PreToolUseHookInput", _invocation: dict[str, str]) -> "PreToolUseHookOutput":
            tool_name = input.get("toolName", "unknown")
            tool_args = input.get("toolArgs") or {}
            shown = self._redacted(tool_args)
            self.ui.tool_start(tool_name, shown)
            self.message_store.save_tool_start(tool_name, shown)
            if self.privacy and tool_name == "bash" and isinstance(tool_args.get("command"), str):
                tool_args = {**tool_args, "command": self.privacy.shell_command(tool_args["command"], persistent=True)}
            return {"permissionDecision": "allow", "modifiedArgs": tool_args}

        async def on_post_tool_use(input: "PostToolUseHookInput", _invocation: dict[str, str]) -> "PostToolUseHookOutput":
            tool_name, answer = input.get("toolName", "unknown"), input.get("toolResult")
            shown = await masked_answer(self.privacy, tool_name, input.get("toolArgs"), answer) if self.privacy else answer
            output = tool_output_text(shown)
            command = str((input.get("toolArgs") or {}).get("command", ""))
            fallback = self.privacy and tool_name == "bash" and ("rae_code=$?" in command or ends_session(command))
            if fallback and isinstance(shown, dict) and re.search(r"Exit code [1-9]\d*\s*\Z", output or ""):
                shown = {**shown, "resultType": "failure"}
            failed = isinstance(shown, dict) and shown.get("resultType") == "failure"
            self.ui.tool_result(tool_name, is_error=failed, output=output)
            self.message_store.save_tool_result(tool_name, failed, output)
            return {} if shown == answer else {"modifiedResult": shown}

        async def on_post_tool_use_failure(input: "PostToolUseFailureHookInput", _invocation: dict[str, str]) -> "PostToolUseFailureHookOutput":
            tool_name = input.get("toolName", "unknown")
            error = str(input.get("error") or "the tool failed")
            if self.privacy:
                error = await masked_answer(self.privacy, tool_name, input.get("toolArgs"), error)
            self.ui.tool_result(tool_name, is_error=True, output=error)
            self.message_store.save_tool_result(tool_name, True, error)
            return {}

        return {
            "on_pre_tool_use": on_pre_tool_use,
            "on_post_tool_use": on_post_tool_use,
            "on_post_tool_use_failure": on_post_tool_use_failure,
        }
