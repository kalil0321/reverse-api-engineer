"""The SDKs rae runs on, and what each one takes from the config.

Nothing here imports an SDK: an engine's module is imported when a run needs it.
"""

from __future__ import annotations

import importlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast

from ..config import DEFAULT_CLAUDE_MODEL, DEFAULT_OPENCODE_MODEL, DEFAULT_OPENCODE_PROVIDER
from ..system.installation import importable

if TYPE_CHECKING:
    from .agent import AgentMode
    from .base import BaseEngineer

HERMES_DEFAULT_MODEL = "hermes default"
AGY_DEFAULT_MODEL = "agy default"


class Settings(Protocol):
    def get(self, key: str, default: Any = None) -> Any: ...


Resume = dict[str, Any] | None


def _session(resume: Resume) -> dict[str, Any]:
    return (resume or {}).get("sdk_session") or {}


def _claude(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    return {"model": model}


def _opencode(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    # A reopened session stays on its provider: its saved model only exists there.
    provider = _session(resume).get("provider") or config.get("opencode_provider", DEFAULT_OPENCODE_PROVIDER)
    return {"opencode_provider": provider, "opencode_model": model}


def _copilot(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    return {"copilot_model": model}


def _cursor(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    sources = config.get("cursor_setting_sources")
    return {
        "cursor_model": model,
        "cursor_web_search": bool(config.get("cursor_web_search", True)),
        "cursor_setting_sources": sources if isinstance(sources, list) and all(isinstance(s, str) for s in sources) else None,
        "in_run_folder": resume is None or _session(resume).get("in_run_folder") is True,
    }


def _codex(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    # No model: Codex runs the account's default.
    return {"codex_model": model or None, "codex_effort": config.get("codex_effort"), "codex_home": config.get("codex_home")}


def _hermes(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    return {
        "hermes_model": None if model == HERMES_DEFAULT_MODEL else model,  # None: Hermes's own config picks
        "hermes_provider": config.get("hermes_provider"),
        "hermes_max_turns": config.get("hermes_max_turns"),
    }


def _agy(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    return {"agy_model": None if model == AGY_DEFAULT_MODEL else model}  # None: the account's own default


DEFAULT_ANTIGRAVITY_MODEL = "gemini-4-hydrogen"


def _antigravity(config: Settings, model: str | None, resume: Resume) -> dict[str, Any]:
    return {
        "antigravity_model": model,
        "antigravity_thinking_level": config.get("antigravity_thinking_level"),
    }


def _antigravity_check(config: Settings) -> dict[str, Any]:
    from .antigravity.engineer import antigravity_check

    return antigravity_check(config)


def _codex_check(config: Settings) -> dict[str, Any]:
    from .codex.engineer import codex_check

    return codex_check(config.get("codex_home"))


def _hermes_check(config: Settings) -> dict[str, Any]:
    from .hermes.engineer import HERMES_BIN_ENV, hermes_binary, install_command

    message = (
        "the hermes backend engineers a saved capture; it does not drive the browser, "
        "so agent capture needs another sdk — installing it does not change that"
    )
    if hermes_binary() is None:
        message = (
            "the hermes backend engineers a saved capture and it does not drive the browser; "
            f"agent capture needs another sdk. For engineer runs, install Hermes Agent with `{install_command()}` or set {HERMES_BIN_ENV}."
        )
    return {"name": "sdk:hermes", "status": "error", "message": message}


def _agy_check(config: Settings) -> dict[str, Any]:
    from .agy.program import AGY_BIN_ENV, INSTALL_HINT, agy_binary

    if agy_binary() is None:
        return {"name": "sdk:agy", "status": "error", "message": f"{INSTALL_HINT}, or set {AGY_BIN_ENV}"}
    return {"name": "sdk:agy", "status": "ok", "message": "agy found; the run adds rae's browser server to agy's MCP servers, then removes it"}


# The model an engineer run starts on, from the config, --model and the model of the session it
# reopens. OpenCode, Copilot, Hermes and agy take theirs from the settings, not from --model.
EngineerModel = Callable[[Settings, "str | None", "str | None"], "str | None"]


@dataclass(frozen=True)
class Sdk:
    name: str
    label: str
    engineer: str
    """``module:Class`` of its engineer, from this package."""
    agent: str | None
    """``module:Class`` of its agent engineer, from this package; None when it cannot drive a browser."""
    model_key: str
    default_model: str
    engineer_model: EngineerModel
    options: Callable[[Settings, str | None, Resume], dict[str, Any]]
    """Its engine's own options, from the config, the run's model and the session it reopens."""
    key_env: str | None = None
    """The API key --dry-run looks for."""
    caps_cost: bool = False
    """Whether it reports its cost during a run, so that --max-cost can stop one."""
    sandboxes: bool = False
    """Whether it can hold a run in a sandbox (--sandbox)."""
    check: Callable[[Settings], dict[str, Any]] | None = None
    """--dry-run's check of an SDK that signs in its own way, in place of an API key."""
    package: str | None = None
    """What rae's extra of the same name installs, and ``module`` it is imported as; None when it needs no Python package."""
    module: str = ""
    brings: str = ""
    """What to know before its package is installed."""

    @property
    def installed(self) -> bool:
        return self.package is None or importable(self.module)

    def configured_model(self, config: Settings) -> str:
        return str(config.get(self.model_key) or self.default_model)

    def model_for_engineer(self, config: Settings, chosen: str | None, resume: Resume) -> str | None:
        return self.engineer_model(config, chosen, _session(resume).get("model"))

    def engineer_class(self) -> type[BaseEngineer]:
        return cast("type[BaseEngineer]", _load(self.engineer))

    def agent_class(self) -> type[AgentMode]:
        if self.agent is None:
            raise ValueError(f"{self.name} cannot drive a browser")
        return cast("type[AgentMode]", _load(self.agent))


def _load(path: str) -> Any:
    module, _, name = path.partition(":")
    return getattr(importlib.import_module(f"{__package__}.{module}"), name)


# In the order /settings lists them.
SDKS: dict[str, Sdk] = {
    sdk.name: sdk
    for sdk in (
        Sdk(
            "claude", "Claude Agent SDK", "claude.engineer:ClaudeEngineer", "claude.agent:ClaudeAutoEngineer",
            "claude_code_model", DEFAULT_CLAUDE_MODEL,
            lambda config, chosen, resumed: chosen or resumed or config.get("claude_code_model") or DEFAULT_CLAUDE_MODEL,
            _claude, key_env="ANTHROPIC_API_KEY", caps_cost=True, sandboxes=True,
            package="claude-agent-sdk", module="claude_agent_sdk", brings="from Anthropic, with a copy of Claude Code, about 300 MB",
        ),
        Sdk(
            "codex", "OpenAI Codex SDK", "codex.engineer:CodexEngineer", "codex.agent:CodexAutoEngineer",
            "codex_model", "",
            lambda config, chosen, resumed: chosen or resumed or config.get("codex_model") or "",
            _codex, check=_codex_check,
            package="openai-codex", module="openai_codex", brings="from OpenAI, with a copy of Codex, about 400 MB",
        ),
        Sdk(
            "copilot", "GitHub Copilot SDK", "copilot.engineer:CopilotEngineer", "copilot.agent:CopilotAutoEngineer",
            "copilot_model", "gpt-5",
            lambda config, chosen, resumed: resumed or config.get("copilot_model", "gpt-5") or chosen or "gpt-5",
            _copilot, key_env="GITHUB_COPILOT_TOKEN",
            package="github-copilot-sdk", module="copilot", brings="from GitHub",
        ),
        Sdk(
            "cursor", "Cursor SDK", "cursor.engineer:CursorEngineer", "cursor.agent:CursorAutoEngineer",
            "cursor_model", "composer-2.5",
            lambda config, chosen, resumed: chosen or resumed or config.get("cursor_model", "composer-2.5"),
            _cursor, key_env="CURSOR_API_KEY",
        ),
        Sdk(
            "opencode", "an OpenCode server, with any of its providers", "opencode.engineer:OpenCodeEngineer",
            "opencode.agent:OpenCodeAutoEngineer", "opencode_model", DEFAULT_OPENCODE_MODEL,
            lambda config, chosen, resumed: resumed or config.get("opencode_model", DEFAULT_OPENCODE_MODEL) or chosen or DEFAULT_OPENCODE_MODEL,
            _opencode, key_env="OPENCODE_API_KEY", caps_cost=True, sandboxes=True,
        ),
        Sdk(
            "hermes", "the local Hermes CLI, with its own model and provider", "hermes.engineer:HermesEngineer", None,
            "hermes_model", HERMES_DEFAULT_MODEL,
            lambda config, chosen, resumed: resumed or config.get("hermes_model") or HERMES_DEFAULT_MODEL,
            _hermes, check=_hermes_check,
        ),
        Sdk(
            "agy", "the local Antigravity CLI, on your agy sign-in", "agy.engineer:AgyEngineer", "agy.agent:AgyAutoEngineer",
            "agy_model", AGY_DEFAULT_MODEL,
            lambda config, chosen, resumed: resumed or config.get("agy_model") or AGY_DEFAULT_MODEL,
            _agy, check=_agy_check,
        ),
        Sdk(
            "antigravity", "the Antigravity SDK, with a Gemini API key", "antigravity.engineer:AntigravityEngineer",
            "antigravity.agent:AntigravityAutoEngineer", "antigravity_model", DEFAULT_ANTIGRAVITY_MODEL,
            lambda config, chosen, resumed: chosen or resumed or config.get("antigravity_model") or DEFAULT_ANTIGRAVITY_MODEL,
            _antigravity, check=_antigravity_check,
            package="google-antigravity", module="google.antigravity", brings="from Google, about 120 MB",
        ),
    )
}


def sdk_for(name: str | None) -> Sdk:
    """The SDK of that exact name, Claude's for any other."""
    return SDKS.get(name or "claude", SDKS["claude"])


def budget_refusal(name: str | None, max_cost: float | None) -> dict[str, Any] | None:
    """The error of a run given a budget its SDK cannot hold to; None when it may start."""
    sdk = sdk_for(name)
    if max_cost is None or sdk.caps_cost:
        return None
    able = " or ".join(other.name for other in SDKS.values() if other.caps_cost)
    message = f"--max-cost does not work with sdk {sdk.name}, which does not report its cost as it goes; use {able}, or drop it"
    return {"error": message, "error_kind": "misuse", "error_reported": True}
