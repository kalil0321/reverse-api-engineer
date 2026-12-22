"""Google Antigravity (Gemini) SDK backend for reverse engineering."""

from __future__ import annotations

import asyncio
import importlib.util
import os
from pathlib import Path
from typing import Any

from .agent_mode import AgentMode
from .base_engineer import BaseEngineer
from .pricing import calculate_cost
from .utils import get_app_dir

DEFAULT_ANTIGRAVITY_MODEL = "gemini-4-hydrogen"
ANTIGRAVITY_KEY_ENVS = ("GEMINI_API_KEY", "GOOGLE_API_KEY")
INSTALL_HELP = (
    "Antigravity SDK not installed. From source: uv sync --extra antigravity. "
    "Installed: pip install 'reverse-api-engineer[antigravity]'"
)
VALID_THINKING_LEVELS = frozenset({"minimal", "low", "medium", "high", "xhigh"})


def antigravity_installed() -> bool:
    """Whether the optional ``google-antigravity`` package is importable."""
    return importlib.util.find_spec("google.antigravity") is not None


def antigravity_check(_config: Any = None) -> dict[str, str]:
    """``agent --dry-run`` check for the Antigravity SDK: package installed and API key present."""
    name = "sdk:antigravity"
    if not antigravity_installed():
        return {"name": name, "status": "error", "message": INSTALL_HELP}
    for env_var in ANTIGRAVITY_KEY_ENVS:
        if os.environ.get(env_var):
            return {"name": name, "status": "ok", "message": f"{env_var} present"}
    return {
        "name": name,
        "status": "warn",
        "message": "GEMINI_API_KEY not set in env (required unless authenticating via Vertex AI / ADC)",
    }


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


class AntigravityEngineer(BaseEngineer):
    """Uses the Google Antigravity Python SDK (``google-antigravity``) to analyze HAR files and generate API clients."""

    ask_user = (
        "You have access to the ask_user_question tool to ask clarifying questions during your analysis when running "
        "interactively. Use it when you need to clarify requirements, prioritize features, or choose between "
        "approaches. In non-interactive or scripted CLI runs, do not use ask_user_question — make reasonable "
        "assumptions from the HAR and prompt instead."
    )
    ask_user_agent_browser = (
        "For questions that truly need a human, use the **`ask_user_question`** tool "
        "(Reverse API Engineer renders that in the product UI)."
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

        # Restrict built-in tools to the minimal coding set: view_file, create_file, edit_file, run_command.
        # No web search, image generation, scheduling, or subagent spawning.
        capabilities = ag.CapabilitiesConfig(
            enabled_tools=ag.BuiltinTools.minimal(),
            run_command_config=ag.types.RunCommandConfig(
                enable_daemons=False,
                timeout_seconds=120.0,
            ),
        )

        # Explicit fail-closed policy: confine file tools to the run workspace and allow only the needed tools.
        policies: list[Any] = [
            ag.policy.deny_all(),
            ag.policy.workspace_only(workspaces),
            ag.policy.allow(ag.BuiltinTools.VIEW_FILE.value),
            ag.policy.allow(ag.BuiltinTools.CREATE_FILE.value),
            ag.policy.allow(ag.BuiltinTools.EDIT_FILE.value),
            ag.policy.allow(ag.BuiltinTools.RUN_COMMAND.value),
            ag.policy.allow("ask_user_question"),
        ]
        for server in mcp_servers:
            policies.append(ag.policy.allow(server))

        save_dir = get_app_dir() / "antigravity_sessions"
        save_dir.mkdir(parents=True, exist_ok=True)

        config_kwargs: dict[str, Any] = {
            "model": _build_model_target(ag, self.antigravity_model, self.antigravity_thinking_level),
            "system_instructions": system_prompt,
            "workspaces": workspaces,
            "capabilities": capabilities,
            "tools": [ask_tool],
            "policies": policies,
            "save_dir": str(save_dir.resolve()),
        }
        if mcp_servers:
            config_kwargs["mcp_servers"] = mcp_servers
        if self.resume_session:
            config_kwargs["conversation_id"] = self.resume_session

        return ag.LocalAgentConfig(**config_kwargs)

    def _accumulate_usage(self, usage_meta: Any) -> None:
        """Accumulate Antigravity ``UsageMetadata`` into ``self.usage_metadata``."""
        if usage_meta is None:
            return
        mapping = (
            ("prompt_token_count", "input_tokens"),
            ("candidates_token_count", "output_tokens"),
            ("cached_content_token_count", "cache_read_tokens"),
            ("thoughts_token_count", "reasoning_tokens"),
        )
        for src, dst in mapping:
            val = getattr(usage_meta, src, None)
            if isinstance(val, int) and val > 0:
                self.usage_metadata[dst] = self.usage_metadata.get(dst, 0) + val

        cost = calculate_cost(
            model_id=self.antigravity_model,
            input_tokens=self.usage_metadata.get("input_tokens", 0),
            output_tokens=self.usage_metadata.get("output_tokens", 0),
            cache_read_tokens=self.usage_metadata.get("cache_read_tokens", 0),
            reasoning_tokens=self.usage_metadata.get("reasoning_tokens", 0),
        )
        self.usage_metadata["estimated_cost_usd"] = round(cost, 6)
        self._report_usage()

    async def _consume_turn(self, ag: Any, agent: Any, message: str) -> dict[str, Any] | None:
        """Send one message, stream chunks to UI/message store, and return the turn's result."""
        response = await agent.chat(message)

        thought_type = getattr(ag.types, "Thought", None)
        text_type = getattr(ag.types, "Text", None)
        tool_call_type = getattr(ag.types, "ToolCall", None)
        tool_result_type = getattr(ag.types, "ToolResult", None)

        text_parts: list[str] = []
        thought_parts: list[str] = []

        async for chunk in response.chunks:
            if thought_type is not None and isinstance(chunk, thought_type):
                delta = getattr(chunk, "text", "") or ""
                if delta:
                    thought_parts.append(delta)
                    self.ui.stream_thinking(delta)
            elif text_type is not None and isinstance(chunk, text_type):
                delta = getattr(chunk, "text", "") or ""
                if delta:
                    text_parts.append(delta)
                    self.ui.stream_text(delta)
            elif tool_call_type is not None and isinstance(chunk, tool_call_type):
                tool_name = str(getattr(chunk, "name", None) or "unknown")
                tool_args = getattr(chunk, "args", None)
                args_dict = tool_args if isinstance(tool_args, dict) else {}
                self.ui.tool_start(tool_name, args_dict)
                self.message_store.save_tool_start(tool_name, args_dict)
                self._emit_json_event({"event": "tool_start", "tool": tool_name})
            elif tool_result_type is not None and isinstance(chunk, tool_result_type):
                tool_name = str(getattr(chunk, "name", None) or "unknown")
                err = getattr(chunk, "error", None)
                is_error = bool(err)
                output = str(err) if is_error else getattr(chunk, "output", None)
                output_str = None if output is None else str(output)
                self.ui.tool_result(tool_name, is_error=is_error, output=output_str)
                self.message_store.save_tool_result(tool_name, is_error, output_str)
                self._emit_json_event({"event": "tool_end", "tool": tool_name, "is_error": is_error})

        if thought_parts:
            self.message_store.save_thinking("".join(thought_parts))
        if text_parts:
            full_text = "".join(text_parts).strip()
            if full_text:
                self.ui.thinking(full_text)
                self.message_store.save_thinking(full_text)

        conv = getattr(agent, "conversation", None)
        if conv is not None:
            self._record_session(getattr(conv, "conversation_id", None))

        self._accumulate_usage(getattr(response, "usage_metadata", None))

        script_path = str(self.scripts_dir / self._get_client_filename())
        local_path = str(self.local_scripts_dir / self._get_client_filename()) if self.local_scripts_dir else None
        self.ui.success(script_path, local_path)

        result: dict[str, Any] = {
            "script_path": script_path,
            "usage": dict(self.usage_metadata),
        }
        self.message_store.save_result({**result, "model": self.antigravity_model})
        return result

    async def analyze_and_generate(self) -> dict[str, Any] | None:
        """Run the reverse engineering session with the Google Antigravity Python SDK."""
        try:
            import google.antigravity as ag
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

        try:
            config = self._build_agent_config(ag, system_prompt)
            async with ag.Agent(config) as agent:
                last_result = await self._consume_turn(ag, agent, opening)
                if last_result is None:
                    return None

                while True:
                    follow_up = await self._prompt_follow_up()
                    if not follow_up:
                        return last_result

                    self.ui.console.print()
                    self.message_store.save_prompt(follow_up)
                    turn_result = await self._consume_turn(ag, agent, follow_up)
                    if turn_result is not None:
                        last_result = turn_result

        except cancelled_error as exc:
            exc.partial_result = last_result  # type: ignore[union-attr]
            raise
        except (asyncio.CancelledError, KeyboardInterrupt) as exc:
            exc.partial_result = last_result  # type: ignore[union-attr]
            raise
        except Exception as exc:
            msg = str(exc) or type(exc).__name__
            self.ui.error(msg)
            self.message_store.save_error(msg)
            self._failure_hint(msg)
            return last_result

    def _failure_hint(self, message: str) -> None:
        if "GEMINI_API_KEY" in message or "API key" in message or "credential" in message.lower():
            self.ui.console.print("\n[dim]Set GEMINI_API_KEY in your environment (or configure Vertex AI ADC).[/dim]")
        elif "localharness" in message.lower():
            self.ui.console.print(f"\n[dim]{INSTALL_HELP}[/dim]")


class AntigravityAutoEngineer(AgentMode, AntigravityEngineer):
    """Agent mode on the Google Antigravity SDK, wiring the run's browser MCP server."""

    def _mcp_servers(self, ag: Any) -> list[Any]:
        server = self._browser_server()
        if server is None:
            return []
        command = server.command()
        return [
            ag.types.McpStdioServer(
                name=server.name,
                command=command[0],
                args=command[1:],
                timeout_seconds=60,
            )
        ]
