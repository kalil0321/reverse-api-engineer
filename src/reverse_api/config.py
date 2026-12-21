"""Configuration management for reverse-api."""

import copy
import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_OPENCODE_PROVIDER = "opencode"
DEFAULT_OPENCODE_MODEL = "big-pickle"

# An exact version: npx resolves @latest on every run, so any new publish would reach users unreviewed.
PLAYWRIGHT_MCP_PACKAGE = "rae-playwright-mcp@0.0.9"


def playwright_mcp_args(run_id: str, har_path: Path, *, headless: bool) -> list[str]:
    """npx arguments for the Playwright MCP. It records to <save-har-path>/<run-id>/recording.har,
    and defaults to ~/.reverse-api, so the path comes from the run's own `har_path`."""
    args = [PLAYWRIGHT_MCP_PACKAGE, "run-mcp-server", "--run-id", run_id, "--save-har-path", str(har_path.parent.parent)]
    if headless:
        args.append("--headless")
    return args

# Saved values rae can no longer use, a moving npm version or OpenCode 1's package: such a config gets today's default.
_RETIRED_VALUES: dict[str, Any] = {
    "opencode_npx_package": lambda value: value == "opencode-ai" or str(value).startswith("opencode-ai@"),
    "agent_browser_npx_package": lambda value: value == "agent-browser@0",
}

# The JSON type each setting is read as; a saved value of another type would crash the command that reads it.
_CONFIG_TYPES: dict[str, tuple[type, ...]] = {
    **dict.fromkeys(
        (
            "agent_provider",
            "agent_browser_notes",
            "agent_browser_npx_package",
            "claude_code_model",
            "copilot_model",
            "cursor_model",
            "opencode_base_url",
            "opencode_model",
            "opencode_npx_package",
            "opencode_provider",
            "ollama_base_url",
            "output_language",
            "sdk",
        ),
        (str,),
    ),
    **dict.fromkeys(("cursor_web_search", "ollama_auto_start", "opencode_auto_start", "real_time_sync"), (bool,)),
    "chrome_browser_url": (str, type(None)),
    "claude_effort": (str, type(None)),
    # claude_setting_sources is checked where it is read (build_sdk_settings warns and stays isolated),
    # so a value of another type keeps its own warning there.
    "codex_effort": (str, type(None)),
    "codex_home": (str, type(None)),
    "codex_model": (str, type(None)),
    "cursor_setting_sources": (list, type(None)),
    "hermes_max_turns": (int, type(None)),
    "hermes_model": (str, type(None)),
    "hermes_provider": (str, type(None)),
    "output_dir": (str, type(None)),
}

_TYPE_NAMES: dict[type, str] = {str: "a string", bool: "a boolean", int: "an integer", list: "a list", type(None): "null"}


def _has_configured_type(key: str, value: Any) -> bool:
    """Whether a saved value has a JSON type the setting is read as; a boolean is not an integer here."""
    allowed = _CONFIG_TYPES[key]
    if isinstance(value, bool) and bool not in allowed:
        return False
    return isinstance(value, allowed)

DEFAULT_CONFIG: dict[str, Any] = {
    "agent_provider": "chrome-mcp",  # "chrome-mcp" | "auto" (Playwright MCP) | "agent-browser"
    # DevTools endpoint of a running Chrome for headed chrome-mcp runs, e.g. "http://127.0.0.1:9222".
    # None auto-connects to the local Chrome. RAE_CHROME_BROWSER_URL overrides it.
    "chrome_browser_url": None,
    "agent_browser_notes": "",  # extra instructions merged into agent-browser prompt / RAE_AGENT_BROWSER_NOTES env
    "agent_browser_npx_package": "agent-browser@0.45.1",
    "claude_code_model": "claude-sonnet-4-6",
    # Claude Code setting layers ("user", "project", "local") loaded into Claude SDK sessions.
    # [] isolates the agent from the user's own CLAUDE.md, hooks, plugins and MCP servers.
    "claude_setting_sources": [],
    # Effort for Claude agent and engineer sessions: "low" | "medium" | "high" | "xhigh" | "max".
    # None keeps each model's default (Opus 5.5 and Haiku 5.5 default to "medium", the others to "high").
    "claude_effort": None,
    "cursor_model": "composer-2.5",  # Model id for Cursor SDK (see Cursor.models.list())
    # When True, local agents load broader Cursor setting layers (plugins/team) so WebFetch/WebSearch
    # and other IDE tools match Cursor desktop behavior. Set False for minimal "project+user" only.
    "cursor_web_search": True,
    # Optional override: list of setting source ids, e.g. ["project","user","all"]. None uses cursor_web_search.
    "cursor_setting_sources": None,
    "copilot_model": "gpt-5",  # Model for Copilot SDK sessions
    "codex_model": None,  # Model for Codex SDK sessions; None uses Codex's default for the account
    # Reasoning effort for Codex SDK sessions, one the model supports (/effort lists them); None is the model's default.
    "codex_effort": None,
    # Codex home for Codex SDK sessions. None is rae's own (~/.reverse-api/codex), which shares only your Codex
    # sign-in; a path such as "~/.codex" loads that home's whole setup: config, MCP servers, hooks, skills and AGENTS.md.
    "codex_home": None,
    "hermes_model": None,  # None keeps whatever model the user's own Hermes config selects
    "hermes_provider": None,  # None keeps the provider the user's own Hermes config selects
    "hermes_max_turns": None,  # None keeps the cap from the user's own Hermes config
    "opencode_model": DEFAULT_OPENCODE_MODEL,
    "opencode_provider": DEFAULT_OPENCODE_PROVIDER,
    "opencode_auto_start": True,
    "opencode_base_url": "http://127.0.0.1:4096",
    "opencode_npx_package": "@opencode/cli@2.6.6",
    "ollama_auto_start": True,
    "ollama_base_url": "http://127.0.0.1:11434",
    "output_dir": None,  # None means use ~/.reverse-api/runs
    "output_language": "python",  # "python", "javascript", "typescript", "go", "java", "csharp", "php", "ruby", "c", or "powershell"
    "real_time_sync": True,  # Enable real-time file sync during engineering
    "sdk": "claude",  # "claude", "opencode", "copilot", "cursor", "codex", or "hermes"
}


class ConfigManager:
    """Handles user settings and persistence."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config = copy.deepcopy(DEFAULT_CONFIG)  # list defaults must not be shared between instances
        self.load()

    def load(self) -> None:
        """Load configuration from disk."""
        if self.config_path.exists():
            try:
                with open(self.config_path, encoding="utf-8-sig") as f:
                    user_config = json.load(f)
            except (json.JSONDecodeError, UnicodeError, OSError) as e:
                # Fall back to defaults, but say so: otherwise the user's settings
                # vanish without a trace.
                self._warn(f"could not read {self.config_path} ({e}); using default settings")
                return
            if not isinstance(user_config, dict):
                self._warn(f"{self.config_path} must contain a JSON object, not {type(user_config).__name__}; using default settings")
                return

            # Backward compatibility: migrate old config keys
            # Migrate "model" -> "claude_code_model"
            if "model" in user_config and "claude_code_model" not in user_config:
                user_config["claude_code_model"] = user_config["model"]

            # Reset removed agent providers to default
            if user_config.get("agent_provider") in ("browser-use", "stagehand"):
                user_config["agent_provider"] = "auto"

            for key, retired in _RETIRED_VALUES.items():
                if key in user_config and retired(user_config[key]):
                    del user_config[key]

            # A setting saved with another JSON type falls back to its default, like an absent one.
            for key, value in list(user_config.items()):
                if key in _CONFIG_TYPES and not _has_configured_type(key, value):
                    expected = " or ".join(_TYPE_NAMES.get(kind, kind.__name__) for kind in _CONFIG_TYPES[key])
                    self._warn(
                        f"ignored {key} in {self.config_path}: expected {expected}, not {type(value).__name__}; using the default"
                    )
                    del user_config[key]

            # Only keep valid keys
            valid_config = {k: v for k, v in user_config.items() if k in self.config}
            self.config.update(valid_config)

    @staticmethod
    def _warn(message: str) -> None:
        # stderr keeps --json output on stdout parseable.
        print(f"warning: {message}", file=sys.stderr)

    def save(self) -> None:
        """Save configuration to disk."""
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self.config, f, indent=4)

    def get(self, key: str, default: Any = None) -> Any:
        """Get a configuration value."""
        return self.config.get(key, default)

    def set(self, key: str, value: Any) -> None:
        """Set a configuration value and save."""
        self.config[key] = value
        self.save()

    def update(self, settings: dict[str, Any]) -> None:
        """Update multiple settings and save."""
        self.config.update(settings)
        self.save()
