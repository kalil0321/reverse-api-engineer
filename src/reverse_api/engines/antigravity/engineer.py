"""Google Antigravity (Gemini) SDK backend for reverse engineering."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

from ...paths import get_app_dir
from ..base import BaseEngineer
from ..pricing import calculate_cost, get_model_pricing

DEFAULT_ANTIGRAVITY_MODEL = "gemini-4-hydrogen"
COMPACTION_TOKENS = 40_000  # the free tier reads 250,000 a minute, and each call sends the whole history again
MAX_TURN_RETRIES = 3
MAX_RETRY_DELAY_SECONDS = 120.0
DEFAULT_RETRY_DELAY_SECONDS = 15.0
_RETRY_IN_RE = re.compile(r"retry\s+in\s+([0-9]+(?:\.[0-9]+)?)s", re.IGNORECASE)
_RETRY_DELAY_RE = re.compile(r"retryDelay[:=]\s*([0-9]+(?:\.[0-9]+)?)s", re.IGNORECASE)


def _retry_delay_seconds(message: str, attempt: int) -> float | None:
    """Seconds to wait before retrying a transient 429/503 turn failure, or None for other errors."""
    low = message.lower()
    if not any(marker in low for marker in ("error 429", "resource_exhausted", "error 503", "service unavailable", "overloaded")):
        return None
    if match := _RETRY_IN_RE.search(message) or _RETRY_DELAY_RE.search(message):
        return min(float(match.group(1)) + 2.0, MAX_RETRY_DELAY_SECONDS)
    return min(float(DEFAULT_RETRY_DELAY_SECONDS * (2**attempt)), MAX_RETRY_DELAY_SECONDS)
ANTIGRAVITY_KEY_ENV = "GEMINI_API_KEY"  # the only key the SDK reads for the Gemini API
INSTALL_HELP = "Antigravity SDK not installed. From source: uv sync --extra antigravity. Installed: pip install 'reverse-api-engineer[antigravity]'"
VALID_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high", "xhigh"})


def antigravity_installed() -> bool:
    """Whether the optional ``google-antigravity`` package is importable."""
    try:
        return importlib.util.find_spec("google.antigravity") is not None
    except ModuleNotFoundError:  # no google namespace package at all
        return False


def antigravity_check(_config: Any = None) -> dict[str, str]:
    """``agent --dry-run`` check for the Antigravity SDK: package installed and API key present."""
    name = "sdk:antigravity"
    if not antigravity_installed():
        return {"name": name, "status": "error", "message": INSTALL_HELP}
    if os.environ.get(ANTIGRAVITY_KEY_ENV):
        return {"name": name, "status": "ok", "message": f"{ANTIGRAVITY_KEY_ENV} present"}
    return {"name": name, "status": "warn", "message": f"{ANTIGRAVITY_KEY_ENV} not set in env; on your agy sign-in instead, set sdk to agy"}


def _build_model_target(ag: Any, model_name: str, thinking_level: str | None) -> Any:
    """Build a model string or ModelTarget with GeminiModelOptions when a thinking level is set."""
    if not thinking_level:
        return model_name
    normalized = thinking_level.strip().lower()
    if normalized not in VALID_THINKING_LEVELS:
        return model_name
    return ag.ModelTarget(
        name=model_name,
        endpoint=ag.GeminiAPIEndpoint(
            options=ag.GeminiModelOptions(thinking_level=ag.ThinkingLevel(normalized)),
        ),
    )


class TurnFailed(RuntimeError):
    """A turn the SDK ended without finishing it: a quota, a limit, or a stream that closed early."""


class AntigravityEngineer(BaseEngineer):
    """Uses the Google Antigravity Python SDK (``google-antigravity``) to analyze HAR files and generate API clients."""

    masks_commands = sys.platform != "win32"

    ask_user = (
        "You have access to the ask_user_question tool to ask clarifying questions during your analysis when running "
        "interactively. Use it when you need to clarify requirements, prioritize features, or choose between "
        "approaches. In non-interactive or scripted CLI runs, do not use ask_user_question — make reasonable "
        "assumptions from the HAR and prompt instead."
    )
    ask_user_agent_browser = (
        "For questions that truly need a human, use the **`ask_user_question`** tool (Reverse API Engineer renders that in the product UI)."
    )

    def __init__(
        self,
        run_id: str,
        har_path: Path,
        prompt: str,
        antigravity_model: str | None = None,
        antigravity_thinking_level: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(run_id=run_id, har_path=har_path, prompt=prompt, **kwargs)
        self.antigravity_model = antigravity_model or DEFAULT_ANTIGRAVITY_MODEL
        self.antigravity_thinking_level = antigravity_thinking_level

    def _workspace_roots(self) -> list[str]:
        """Directories the agent may access: only the run's output root (HAR + scripts) and local sync dir if present."""
        if self.privacy:
            return [str(self.scripts_dir.resolve()), str(self.work_dir.resolve())]
        roots: list[str] = [str(self.scripts_dir.parent.parent.resolve())]
        har_root = str(self.har_path.parent.resolve())
        if har_root not in roots and not Path(har_root).is_relative_to(Path(roots[0])):
            roots.append(har_root)
        return roots

    def _mcp_servers(self, ag: Any) -> list[Any]:
        """MCP servers attached to the session; empty in engineer mode, browser server in agent mode."""
        return []

    def _build_ask_user_tool(self) -> Any:
        """Build a typed custom Python tool that delegates clarifying questions to BaseEngineer."""
        engineer = self

        async def ask_user_question(question: str, header: str = "") -> str:
            """Ask the user a clarifying question when running interactively."""
            answers = await engineer._ask_user_questions([{"question": question, "header": header, "options": [], "multiSelect": False}])
            return answers.get(question, "")

        return ask_user_question

    def _build_agent_config(self, ag: Any, system_prompt: str) -> Any:
        """Build a workspace- and tool-scoped ``LocalAgentConfig`` for this run."""
        workspaces = self._workspace_roots()
        mcp_servers = self._mcp_servers(ag)
        ask_tool = self._build_ask_user_tool()

        # The SDK's default tools; its default policy denies run_command, which the agent needs to test the client.
        policies = [ag.policy.allow_all()]

        save_dir = get_app_dir() / "antigravity_sessions"
        save_dir.mkdir(parents=True, exist_ok=True)

        config_kwargs: dict[str, Any] = {
            "model": _build_model_target(ag, self.antigravity_model, self.antigravity_thinking_level),
            "system_instructions": system_prompt,
            "workspaces": workspaces,
            "tools": [ask_tool],
            "policies": policies,
            "hooks": [self._tool_result_hook()],
            "save_dir": str(save_dir.resolve()),
            "compaction_config": ag.types.CompactionConfig(token_threshold=COMPACTION_TOKENS),
            # For 429 and 503 answers: about five minutes in all, longer than the one-minute quota takes to come back.
            "retry_config": ag.types.RetryConfig(
                api_retry=ag.types.ModelAPIRetryConfig(max_retries=5, initial_sleep_duration_ms=10_000, exponential_multiplier=2.0)
            ),
            # A Gemini API key run: ambient GOOGLE_GENAI_USE_VERTEXAI must not send it to Vertex instead.
            "vertex": False,
        }
        if self.privacy:
            from .hook import REFUSED, changed_args

            hidden = self.privacy
            copies = Path(tempfile.mkdtemp(dir=self.work_dir))

            def before(call: Any) -> Any:
                try:
                    name = getattr(call.name, "value", call.name)
                    change = None if getattr(call, "server_name", None) else changed_args(name, call.args, hidden.masker, copies)
                except Exception:
                    return ag.types.HookResult(allow=False, message=REFUSED)
                return ag.types.HookResult(allow=True, modified_args=change)

            config_kwargs["hooks"].extend([
                ag.hooks.pre_tool_call_decide(before),
                ag.hooks.on_tool_error(lambda error: hidden.redact(str(error))),
            ])
        if mcp_servers:
            config_kwargs["mcp_servers"] = mcp_servers
        if self.resume_session:
            config_kwargs["conversation_id"] = self.resume_session

        return ag.LocalAgentConfig(**config_kwargs)

    def _tool_result_hook(self) -> Any:
        """Tool results reach rae through the SDK's post_tool_call hook: its chunk stream carries the calls only."""
        from google.antigravity import hooks

        engineer = self

        def tool_finished(result: Any) -> None:
            raw = getattr(result, "name", None) or "unknown"
            name = getattr(raw, "value", raw)  # a built-in tool's name is an enum
            error = getattr(result, "error", None)
            output = str(error) if error else getattr(result, "result", None)
            text = None if output is None else engineer._redacted(str(output))
            engineer.ui.tool_result(str(name), is_error=bool(error), output=text)
            engineer.message_store.save_tool_result(str(name), bool(error), text)

        return hooks.post_tool_call(tool_finished)

    def _accumulate_usage(self, usage_meta: Any) -> None:
        """Accumulate Antigravity ``UsageMetadata`` into ``self.usage_metadata``."""
        if usage_meta is None:
            return

        def count(name: str) -> int:
            val = getattr(usage_meta, name, None)
            return val if isinstance(val, int) and val > 0 else 0

        cached = count("cached_content_token_count")
        # Gemini's prompt count includes the cached tokens, which rae counts apart as Claude reports them.
        for dst, val in (
            ("input_tokens", max(count("prompt_token_count") - cached, 0)),
            ("cache_read_tokens", cached),
            ("output_tokens", count("candidates_token_count")),
            ("reasoning_tokens", count("thoughts_token_count")),
        ):
            if val:
                self.usage_metadata[dst] = self.usage_metadata.get(dst, 0) + val

        cost = 0.0
        if get_model_pricing(self.antigravity_model) is not None:  # else calculate_cost bills Sonnet prices
            cost = calculate_cost(
                model_id=self.antigravity_model,
                input_tokens=self.usage_metadata.get("input_tokens", 0),
                output_tokens=self.usage_metadata.get("output_tokens", 0),
                cache_read_tokens=self.usage_metadata.get("cache_read_tokens", 0),
                reasoning_tokens=self.usage_metadata.get("reasoning_tokens", 0),
            )
        self.usage_metadata["estimated_cost_usd"] = round(cost, 6)
        self._report_usage()

    async def _consume_turn(self, ag: Any, agent: Any, message: str) -> None:
        """Send one message and stream its chunks to the UI. Raises TurnFailed when the turn stopped unfinished."""
        response = await agent.chat(message)
        thought_type = getattr(ag.types, "Thought", None)
        text_type = getattr(ag.types, "Text", None)
        tool_call_type = getattr(ag.types, "ToolCall", None)
        segment: list[str] = []
        segment_kind: str | None = None
        live = False  # whether the segment's block is open in the UI; whitespace alone never opens one

        def settle() -> None:
            # One block per stretch of reasoning or text, settled before a tool runs or a question waits.
            nonlocal segment, segment_kind, live
            text = self._redacted("".join(segment)).strip()
            if text:
                (self.ui.thinking_note if segment_kind == "thought" else self.ui.thinking)(text)
                self.message_store.save_thinking(text)
            segment, segment_kind, live = [], None, False

        try:
            async for chunk in response.chunks:
                self._record_session(getattr(agent, "conversation_id", None))  # resumable as soon as it exists
                kind = (
                    "thought" if thought_type is not None and isinstance(chunk, thought_type)
                    else "text" if text_type is not None and isinstance(chunk, text_type)
                    else "tool" if tool_call_type is not None and isinstance(chunk, tool_call_type)
                    else None
                )
                if kind in ("thought", "text"):
                    delta = getattr(chunk, "text", "") or ""
                    if not delta:
                        continue
                    if segment_kind != kind:
                        settle()
                    segment_kind = kind
                    segment.append(delta)
                    stream = self.ui.stream_thinking if kind == "thought" else self.ui.stream_text
                    if live:
                        stream(delta)
                    elif "".join(segment).strip():
                        stream("".join(segment))  # the block opens with its first real text
                        live = True
                elif kind == "tool":
                    settle()
                    tool_name = getattr(chunk, "name", None) or "unknown"
                    tool_name = str(getattr(tool_name, "value", tool_name))
                    tool_args = getattr(chunk, "args", None)
                    args_dict = self._redacted(tool_args) if isinstance(tool_args, dict) else {}
                    self.ui.tool_start(tool_name, args_dict)
                    self.message_store.save_tool_start(tool_name, args_dict)
        finally:
            settle()
            self._record_session(getattr(agent, "conversation_id", None))
            # The SDK keeps a turn's usage even when its stream failed: what the turn spent counts either way.
            self._accumulate_usage(getattr(response, "usage_metadata", None))

        stop = getattr(response, "stop_reason", None)
        normal = getattr(getattr(ag.types, "StopReason", None), "UNSPECIFIED", None)
        if stop is not None and normal is not None and stop != normal:
            raise TurnFailed(f"Antigravity stopped the turn: {getattr(stop, 'value', stop)}")
        conversation = getattr(agent, "conversation", None)
        if conversation is not None and getattr(conversation, "is_idle", True) is False:
            raise TurnFailed("the Antigravity stream closed before the agent finished its turn")

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Run the reverse engineering session with the Google Antigravity Python SDK."""
        try:
            import google.antigravity as ag
            from google.antigravity import hooks, policy  # noqa: F401  # binds ag.policy and ag.hooks
        except ImportError:
            self.ui.error(INSTALL_HELP)
            return None

        self.ui.header(self.run_id, self.prompt, self.antigravity_model, self.sdk, mode=self.mode)
        self.ui.start_analysis()

        if not self._browser_ready():
            return None

        system_prompt, user_message = self._run_prompts()
        opening = await self._opening_message(user_message)
        if not opening:
            return {}

        cancelled_error = getattr(ag.types, "AntigravityCancelledError", asyncio.CancelledError)
        last_result: dict[str, Any] | None = None
        interrupted: BaseException | None = None
        client_path = self.scripts_dir / self._get_client_filename()
        self.existing.remember()

        def partial() -> dict[str, Any] | None:
            return {**last_result, "usage": dict(self.usage_metadata)} if last_result else None

        try:
            message: str | None = opening
            turn_retries = 0
            retry_conversation_id: str | None = None
            while message:
                retry_after: float | None = None
                saved_resume = self.resume_session
                if retry_conversation_id:
                    self.resume_session = retry_conversation_id
                try:
                    config = self._build_agent_config(ag, system_prompt)
                finally:
                    self.resume_session = saved_resume
                async with ag.Agent(config) as agent:
                    try:
                        while message:
                            failure: str | None = None
                            lost = False
                            try:
                                await self._consume_turn(ag, agent, message)
                                turn_retries = 0
                            except (asyncio.CancelledError, KeyboardInterrupt):
                                raise
                            except Exception as exc:  # a failed turn; the conversation may still take another
                                failure = self._redacted(str(exc)) or type(exc).__name__
                                connection_error = getattr(ag.types, "AntigravityConnectionError", None)
                                busy = getattr(getattr(agent, "conversation", None), "is_idle", True) is False
                                lost = busy or (connection_error is not None and isinstance(exc, connection_error))
                            if failure is not None and turn_retries < MAX_TURN_RETRIES:
                                delay = _retry_delay_seconds(failure, turn_retries)
                                if delay is not None:
                                    # Close the session before sleeping: the harness WebSocket closes while idle.
                                    retry_conversation_id = (
                                        getattr(agent, "conversation_id", None) or self.sdk_session_id or self.resume_session
                                    )
                                    retry_after = delay
                                    break
                            if failure is None and not client_path.exists():
                                failure = f"the agent finished without writing {client_path.name} in {self.scripts_dir}"
                            elif failure is None and last_result is None:
                                failure = self.existing.rewrite_error()
                            if failure is not None:
                                self.ui.error(failure)
                                self.message_store.save_error(failure)
                                self._failure_hint(failure)
                                if last_result is None:
                                    return None
                                if lost:  # the connection is gone or still busy: another message would wait forever
                                    return partial()
                            else:
                                local_path = str(self.local_scripts_dir / client_path.name) if self.local_scripts_dir else None
                                self.ui.success(str(client_path), local_path)
                                last_result = {"script_path": str(client_path), "usage": dict(self.usage_metadata)}
                                self.message_store.save_result({**last_result, "model": self.antigravity_model})
                                if not self.interactive:
                                    return last_result
                            message = await self._prompt_follow_up()
                            if message:
                                self.ui.console.print()
                                self.message_store.save_prompt(message)
                    except (asyncio.CancelledError, KeyboardInterrupt) as exc:
                        interrupted = exc
                        raise
                if retry_after is None:
                    break
                turn_retries += 1
                self.ui.console.print(
                    f"\n[dim]Rate limit / overload hit; waiting {retry_after:.0f}s before retry {turn_retries}/{MAX_TURN_RETRIES}...[/dim]"
                )
                await asyncio.sleep(retry_after)
                message = "Continue from where you stopped and finish the task."
            return partial()
        except cancelled_error as exc:
            exc.partial_result = partial()  # type: ignore[union-attr]
            raise
        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            exc.partial_result = partial()  # type: ignore[union-attr]
            raise
        except Exception as exc:
            if interrupted is not None:
                # The harness failed while shutting down after the interrupt: the interrupt stands.
                interrupted.partial_result = partial()  # type: ignore[attr-defined]
                raise interrupted from exc
            # Starting the harness or shutting it down failed: the run fails, as a Claude client that fails to close does.
            msg = self._redacted(str(exc)) or type(exc).__name__
            self.ui.error(msg)
            self.message_store.save_error(msg)
            self._failure_hint(msg)
            return None

    def _failure_hint(self, message: str) -> None:
        if "GEMINI_API_KEY" in message or "API key" in message or "credential" in message.lower():
            self.ui.console.print("\n[dim]Set GEMINI_API_KEY in your environment, or set sdk to agy to run on your agy sign-in.[/dim]")
        elif "localharness" in message.lower():
            self.ui.console.print(f"\n[dim]{INSTALL_HELP}[/dim]")
