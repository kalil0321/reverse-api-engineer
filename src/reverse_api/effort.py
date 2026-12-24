"""``--effort``: how hard the model thinks, for the runs of this process only."""

from __future__ import annotations

SETTINGS = {"claude": "claude_effort", "codex": "codex_effort", "antigravity": "antigravity_thinking_level"}
"""The setting that holds each SDK's effort; the other SDKs take none."""
LEVELS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
    "antigravity": ("minimal", "low", "medium", "high", "xhigh"),
}

_chosen: str | None = None


def choose(level: str | None) -> None:
    """The effort of this process's runs, over the saved one; None goes back to it."""
    global _chosen
    _chosen = level


def chosen_for(setting: str) -> str | None:
    return _chosen if setting in SETTINGS.values() else None


def _levels(sdk: str, model: str) -> tuple[str, ...]:
    levels = LEVELS.get(sdk, ())
    if sdk == "claude" and model.startswith("claude-haiku-4"):
        return ()
    if sdk == "claude" and model.startswith(("claude-sonnet-4", "claude-opus-4-6")):  # xhigh came with Opus 4.7
        return tuple(level for level in levels if level != "xhigh")
    return levels


def refusal(sdk: str, model: str | None, level: str) -> str | None:
    """Why ``--effort level`` cannot apply to that model; None when it can. Codex itself checks what each model offers."""
    levels = _levels(sdk, model or "")
    if level in levels:
        return None
    name = model or sdk if sdk in LEVELS else f"sdk {sdk}"
    return f"--effort {level} does not work with {name}: " + (f"use {', '.join(levels)}" if levels else "it has no effort setting")
