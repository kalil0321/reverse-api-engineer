"""Configuration management for reverse-api."""

import codecs
import copy
import json
import math
import os
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import inputs
from .engines import effort
from .system.files import move_over
from .system.installation import importable

DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-6"
DEFAULT_OPENCODE_PROVIDER = "opencode"
DEFAULT_OPENCODE_MODEL = "big-pickle"

# An exact version: npx resolves @latest on every run, so any new publish would reach users unreviewed.
PLAYWRIGHT_MCP_PACKAGE = "rae-playwright-mcp@0.0.9"


def playwright_mcp_args(run_id: str, har_path: Path, *, headless: bool, isolated: bool = False) -> list[str]:
    """npx arguments for the Playwright MCP. It records to <save-har-path>/<run-id>/recording.har,
    and defaults to ~/.reverse-api, so the path comes from the run's own `har_path`. ``isolated`` leaves its
    saved profile alone, for a run that starts while another one uses it."""
    args = [PLAYWRIGHT_MCP_PACKAGE, "run-mcp-server", "--run-id", run_id, "--save-har-path", str(har_path.parent.parent)]
    if headless:
        args.append("--headless")
    if isolated:
        args.append("--isolated")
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
            "antigravity_model",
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
    "antigravity_thinking_level": (str, type(None)),
    "chrome_browser_url": (str, type(None)),
    "claude_effort": (str, type(None)),
    # claude_setting_sources is checked where it is read (build_sdk_settings warns and stays isolated),
    # so a value of another type keeps its own warning there. The isolation settings are left out too:
    # isolation.resolve refuses every run on a wrong type, which a fallback to the default would turn off.
    # The sandbox setting is too: any value but false turns it on.
    "codex_effort": (str, type(None)),
    "codex_home": (str, type(None)),
    "codex_model": (str, type(None)),
    "cursor_setting_sources": (list, type(None)),
    "agy_model": (str, type(None)),
    "hermes_max_turns": (int, type(None)),
    "hermes_model": (str, type(None)),
    "hermes_provider": (str, type(None)),
    "copilot_silence_limit": (int, float, type(None)),
    "opencode_silence_limit": (int, float, type(None)),
    "manual_browser": (str, type(None)),
    "editor": (str, type(None)),
    "output_dir": (str, type(None)),
    "generate_cli": (bool,),
    "generate_mcp": (bool,),
    "generate_receipt": (bool,),
}

_TYPE_NAMES: dict[type, str] = {str: "a string", bool: "a boolean", int: "an integer", float: "a decimal", list: "a list", type(None): "null"}


def seconds_setting(env_var: str, configured: Callable[[], object], default: float) -> float:
    """Seconds from ``env_var``, else from ``configured()``, else ``default``. Only a finite positive number counts."""
    env = os.environ.get(env_var, "").strip()
    if env:
        try:
            value = float(env)
        except ValueError:
            value = 0.0
        if math.isfinite(value) and value > 0:
            return value
    saved = configured()
    if isinstance(saved, (int, float)) and not isinstance(saved, bool):
        try:
            value = float(saved)
        except OverflowError:  # JSON integers may be too large for a float.
            return default
        if math.isfinite(value) and value > 0:
            return value
    return default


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
    # What manual capture records: "rae" (a Chrome of rae's own) or "mine" (a new window of yours). None asks the first time.
    "manual_browser": None,
    # What opens a folder or a file clicked in the session: "cursor", "vscode", "windsurf" or "zed". None is the system's own.
    "editor": None,
    "agent_browser_notes": "",  # extra instructions merged into agent-browser prompt / RAE_AGENT_BROWSER_NOTES env
    "agent_browser_npx_package": "agent-browser@0.45.1",
    "antigravity_model": "gemini-4-hydrogen",  # Model for Google Antigravity SDK (Gemini)
    "antigravity_thinking_level": None,  # "minimal" | "low" | "medium" | "high" | "xhigh" | None
    "claude_code_model": DEFAULT_CLAUDE_MODEL,
    # Claude Code setting layers ("user", "project", "local") loaded into Claude SDK sessions.
    # [] isolates the agent from the user's own CLAUDE.md, hooks, plugins and MCP servers.
    "claude_setting_sources": [],
    # Effort for Claude agent and engineer sessions: "low" | "medium" | "high" | "xhigh" | "max".
    # None keeps each model's default (the 5.6 models, Opus 5.5 and Haiku 5.5 default to "medium", the others to "high").
    "claude_effort": None,
    "cursor_model": "composer-2.5",  # Model id for Cursor SDK (see Cursor.models.list())
    # When True, local agents load broader Cursor setting layers (plugins/team) so WebFetch/WebSearch
    # and other IDE tools match Cursor desktop behavior. Set False for minimal "project+user" only.
    "cursor_web_search": True,
    # Optional override: list of setting source ids, e.g. ["project","user","all"]. None uses cursor_web_search.
    "cursor_setting_sources": None,
    "copilot_model": "gpt-5",  # Model for Copilot SDK sessions
    # Seconds Copilot may send nothing before the session stops; None keeps the built-in 600.
    "copilot_silence_limit": None,
    "codex_model": None,  # Model for Codex SDK sessions; None uses Codex's default for the account
    # Reasoning effort for Codex SDK sessions, one the model supports (/effort lists them); None is the model's default.
    "codex_effort": None,
    # Codex home for Codex SDK sessions. None is rae's own (~/.reverse-api/codex), which shares only your Codex
    # sign-in; a path such as "~/.codex" loads that home's whole setup: config, MCP servers, hooks, skills and AGENTS.md.
    "codex_home": None,
    # The model sees stand-ins in place of the cookies, tokens, keys and passwords of a site; only the client's .env gets
    # the values. --show-credentials turns it off for a run (privacy/run.py).
    "hide_credentials": True,
    # Hold the agent's commands and files in a sandbox (Claude SDK only, see engines/sandbox.py). --sandbox turns it on for a run.
    "sandbox": False,
    # Isolated runs (see isolation/policy.py): local analysis only, no execution, no raw capture kept. RAE_ISOLATED=1 and
    # --isolated turn it on too; nothing turns it off.
    "isolated": False,
    "allowed_origins": [],  # the origins an isolated capture may reach; [] means the start URL's alone
    "isolated_model": None,  # the local Ollama model that analyzes an isolated run's traffic
    "hermes_model": None,  # None keeps whatever model the user's own Hermes config selects
    "hermes_provider": None,  # None keeps the provider the user's own Hermes config selects
    "hermes_max_turns": None,  # None keeps the cap from the user's own Hermes config
    "agy_model": None,  # None keeps the default model of the user's agy account; `agy models` lists the others
    "opencode_model": DEFAULT_OPENCODE_MODEL,
    "opencode_provider": DEFAULT_OPENCODE_PROVIDER,
    "opencode_auto_start": True,
    "opencode_base_url": "http://127.0.0.1:4096",
    "opencode_npx_package": "@opencode/cli@2.6.6",
    # Seconds OpenCode may send nothing before the turn stops; None keeps the built-in 600.
    "opencode_silence_limit": None,
    "ollama_auto_start": True,
    "ollama_base_url": "http://127.0.0.1:11434",
    "output_dir": None,  # None means use ~/.reverse-api/runs
    "output_language": "python",  # "python", "javascript", "typescript", "go", "java", "csharp", "php", "ruby", "c", or "powershell"
    "real_time_sync": True,  # Enable real-time file sync during engineering
    "generate_cli": False,  # also write a CLI over the client
    "generate_mcp": False,  # also write an MCP server over the client
    "generate_receipt": True,  # end the client's README with a section on permission and limits
    # "" when none is chosen: a terminal asks, a script takes Claude if its package is installed.
    "sdk": "",  # "claude", "opencode", "copilot", "cursor", "codex", "hermes", "agy", or "antigravity"
}


_POLICY_KEYS = frozenset({"isolated", "allowed_origins", "isolated_model", "sandbox", "hide_credentials"})


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object; one that sets an isolation setting twice is refused, since JSON would keep the last silently."""
    seen: set[str] = set()
    for key, _ in pairs:
        if key in _POLICY_KEYS and key in seen:
            raise ValueError(f"{key} is set twice")
        seen.add(key)
    return dict(pairs)


def _read(path: Path) -> Any:
    """What the settings file holds. PowerShell 5 writes UTF-16 with ``>``."""
    raw = path.read_bytes()
    try:
        if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
            encoding = "utf-32"
        elif raw[:2] in (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE):
            encoding = "utf-16"
        else:
            encoding = "utf-8-sig"
        return json.loads(raw.decode(encoding), object_pairs_hook=_object)
    except json.JSONDecodeError as e:
        if "escape" in e.msg:
            raise ValueError(f"{e}: write a Windows path with / or with two backslashes, as in C:/Users or C:\\\\Users") from e
        raise


class ConfigManager:
    """Handles user settings and persistence."""

    def __init__(self, config_path: Path, *, warn: bool = True) -> None:
        self.config_path = config_path
        self.config: dict[str, Any] = {}
        self._session_only: set[str] = set()
        self.warn = warn
        self.isolation_unknown: str | None = None
        """Set when the file exists but cannot be read: rae cannot know whether runs must be isolated, so none starts."""
        self.in_file: set[str] = set()
        """The settings someone saved, as opposed to the defaults."""
        self.load()

    def load(self) -> None:
        """Load configuration from disk."""
        self.isolation_unknown = None
        self.in_file = set()
        chosen = {"sdk": "claude"} if importable("claude_agent_sdk") else {}  # for a script, whose installation named the extra
        self.config = copy.deepcopy(DEFAULT_CONFIG) | chosen | {key: self.config[key] for key in self._session_only}
        path = self.config_path
        if path.exists() or path.is_symlink():
            try:
                user_config = _read(path)
            except (OSError, ValueError, UnicodeError, RecursionError) as e:
                self._unreadable(f"could not read {path} ({e})")
                return
            if not isinstance(user_config, dict):
                self._unreadable(f"{path} must contain a JSON object, not {type(user_config).__name__}")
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

            self.in_file = set(user_config)
            self.config.update({k: inputs.tidy(k, v) for k, v in user_config.items() if k in self.config and k not in self._session_only})

    def _unreadable(self, why: str) -> None:
        # Fall back to defaults, but say so: otherwise the user's settings vanish without a trace.
        self._warn(f"{why}; using default settings")
        self.isolation_unknown = (
            f"isolated: {why}, so rae cannot tell whether runs must be isolated: fix the file, or move it away to start from the defaults"
        )

    def _warn(self, message: str) -> None:
        # stderr keeps --json output on stdout parseable.
        if self.warn:
            print(f"warning: {message}", file=sys.stderr)

    def _unsaved(self, changed: dict[str, Any] | None, why: str) -> None:
        changes = changed or {}
        self._session_only.update(changes.keys() - _POLICY_KEYS)
        if "hide_credentials" not in changes:
            self._warn(f"{why}. The change is kept for this session only")
        elif changes["hide_credentials"] is True:
            self._session_only.add("hide_credentials")
            self._warn(f"{why}. Credential hiding is on for this session only")
        else:
            self._session_only.discard("hide_credentials")
            self.load()
            self._warn(f"{why}. Using the saved hide_credentials setting")

    def save(self, changed: dict[str, Any] | None = None) -> None:
        """Save changed settings over the latest file, serializing the whole read-modify-write across processes.

        The isolation settings are written only when changed here. Without the lock, even an unrelated settings
        change could overwrite isolation enabled by another process between reading and replacing the file.
        """
        from .system.processes import held_lock

        path = self.config_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with held_lock(path.with_name(f".{path.name}.lock")) as held:
            if not held:
                self._unsaved(changed, f"could not lock {path}")
                return
            self._save_locked(changed)

    def _save_locked(self, changed: dict[str, Any] | None) -> None:
        """Merge and atomically replace the settings while the configuration lock is held."""
        path = self.config_path
        current: dict[str, Any] = {}
        if path.exists() or path.is_symlink():
            try:
                found = _read(path)
            except (OSError, ValueError, UnicodeError, RecursionError) as e:
                self._unsaved(changed, f"{path} cannot be read ({e})")
                return
            if not isinstance(found, dict):
                self._unsaved(changed, f"{path} must contain a JSON object")
                return
            current = found
        if changed is None:
            changed = {k: v for k, v in self.config.items() if k not in _POLICY_KEYS and k not in self._session_only}
        current.update(changed)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as file:
                temporary = Path(file.name)
                json.dump(current, file, indent=4)
            move_over(temporary, path)
            self._session_only.difference_update(changed)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def get(self, key: str, default: Any = None) -> Any:
        """Get a configuration value; an effort chosen for this process comes before the saved one."""
        return effort.chosen_for(key, self.config.get(key, default))

    def set(self, key: str, value: Any) -> None:
        """Set a configuration value and save."""
        self.update({key: value})

    def update(self, settings: dict[str, Any]) -> None:
        """Update multiple settings and save."""
        if settings:
            effort.forget(*settings)  # an effort picked in the session takes over from the command line's
        self.config.update(settings)
        self.in_file.update(settings)
        try:
            self.save(dict(settings))
        except OSError as error:
            if "hide_credentials" not in settings:
                raise
            self._unsaved(settings, f"could not save {self.config_path} ({error})")
