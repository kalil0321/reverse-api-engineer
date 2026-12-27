"""/settings inside the session: every setting in one list, each one changed where it stands."""

from __future__ import annotations

from typing import Any

from ..engines import registry
from . import opening
from .state import model_label

LANGUAGES = ("python", "javascript", "typescript", "go", "java", "csharp", "php", "ruby", "c", "powershell")
SDKS = tuple((sdk.name, sdk.label) for sdk in registry.SDKS.values())
PROVIDERS = (
    ("chrome-mcp", "your own Chrome, through Chrome DevTools MCP"),
    ("auto", "Playwright MCP in a fresh browser, records a HAR"),
    ("agent-browser", "Vercel's agent-browser CLI"),
)
MANUAL_BROWSERS = (
    ("rae", "a separate Chrome, which stays signed in from one capture to the next"),
    ("mine", "your own Chrome, already signed in · only the new window is recorded"),
)
# key, label, kind: a choice opens a list, a toggle flips, text takes what is typed,
# opencode and codex load the models their runtime offers.
SETTINGS = (
    ("sdk", "sdk", "choice"),
    ("agent_provider", "agent provider", "choice"),
    ("chrome_browser_url", "chrome browser url", "text"),
    ("manual_browser", "manual mode browser", "choice"),
    ("claude_code_model", "claude model", "choice"),
    ("opencode", "opencode provider / model", "opencode"),
    ("codex_model", "codex model", "codex"),
    ("codex_effort", "codex effort", "codex"),
    ("copilot_model", "copilot model", "text"),
    ("cursor_model", "cursor model", "text"),
    ("hermes_model", "hermes model", "text"),
    ("agy_model", "agy model", "text"),
    ("antigravity_model", "antigravity model", "text"),
    ("cursor_web_search", "cursor web search", "toggle"),
    ("output_language", "output language", "choice"),
    ("generate_cli", "also write a cli", "toggle"),
    ("generate_mcp", "also write an mcp server", "toggle"),
    ("generate_receipt", "permission and limits in the readme", "toggle"),
    ("output_dir", "output directory", "text"),
    ("real_time_sync", "real-time sync", "toggle"),
    ("hide_credentials", "hide credentials from the model", "toggle"),
    ("editor", "open files with", "choice"),
)
LABELS = {key: label for key, label, _ in SETTINGS}
KINDS = {key: kind for key, _, kind in SETTINGS}
SUGGESTIONS = {
    "copilot_model": (("gpt-5", "gpt-5", ""), ("gpt-4.1", "gpt-4.1", "")),
    "cursor_model": (("composer-2.5", "composer-2.5", ""), ("composer-2", "composer-2", "")),
    "hermes_model": (("", "the Hermes config's own model", ""),),
    "agy_model": (
        ("", "your agy account's default model", ""),
        ("gemini-4-neon-high", "gemini-4-neon-high", ""),
        ("gemini-4-carbon-high", "gemini-4-carbon-high", ""),
    ),
    "antigravity_model": (
        ("gemini-4-hydrogen", "gemini-4-hydrogen", "default"),
        ("gemini-4-carbon", "gemini-4-carbon", ""),
    ),
    "chrome_browser_url": (("", "auto-connect", "your own Chrome on this machine"),),
    "output_dir": (("", "default", "~/.reverse-api/runs"),),
}
NOTES = {
    "chrome-mcp": "the agent drives your Chrome · turn on auto-connect at chrome://inspect/#remote-debugging (Chrome 146+)",
    "agent-browser": "rae installs agent-browser on the first run · `agent-browser install` downloads its Chrome",
}


def shown(cfg: Any, key: str) -> str:
    """A setting's value as the list shows it."""
    if key == "opencode":
        return f"{cfg.get('opencode_provider') or 'opencode'} / {cfg.get('opencode_model') or 'default'}"
    value = cfg.get(key)
    if key == "claude_code_model":
        return model_label(value)
    if key == "output_dir":
        return value or "default · ~/.reverse-api/runs"
    if key == "chrome_browser_url":
        return value or "auto-connect"
    if key == "manual_browser":
        return value or "asks the first time"
    if key == "hide_credentials":
        from ..privacy import run as privacy

        return "off · --show-credentials" if privacy.shown_by_flag() else "on" if privacy.wanted(cfg) else "off"
    if key == "editor":
        return value or "the system's own app"
    if isinstance(value, bool):
        return "on" if value else "off"
    return "default" if value is None else str(value)


def choices(key: str, model_choices: list[dict[str, str]], current: Any) -> list[tuple[str, str, str]]:
    """The values a choice setting can take, as (value, label, description)."""
    if key == "sdk":
        return [(value, value, note) for value, note in SDKS]
    if key == "agent_provider":
        return [(value, value, note) for value, note in PROVIDERS]
    if key == "manual_browser":
        return [(value, value, note) for value, note in MANUAL_BROWSERS]
    if key == "editor":
        return [("", "default", "the system's own app"), *((name, name, opening.EDITORS[name][0]) for name in opening.installed_editors())]
    if key == "output_language":
        return [(value, value, "") for value in LANGUAGES]
    items = [(c["value"], model_label(c["value"]), c["name"].split("[")[-1].rstrip("]").lower()) for c in model_choices]
    if current and current not in [value for value, _, _ in items]:
        items.insert(0, (str(current), model_label(str(current)), "current"))
    return items
