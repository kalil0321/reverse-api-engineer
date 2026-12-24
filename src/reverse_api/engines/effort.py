"""``--effort``: how hard the model thinks, for the runs of this process only."""

from __future__ import annotations

SETTINGS = {"claude": "claude_effort", "codex": "codex_effort", "antigravity": "antigravity_thinking_level"}
"""The setting that holds each SDK's effort; the other SDKs take none."""
LEVELS = {
    "claude": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"),
    "antigravity": ("minimal", "low", "medium", "high", "xhigh"),
}

_chosen: dict[str, str] = {}
"""By setting: a session can go on to another SDK, whose levels are not the same."""


def choose(sdk: str, level: str) -> None:
    """The effort of this process's runs on ``sdk``, over the saved one."""
    _chosen[SETTINGS[sdk]] = level


def forget(*settings: str) -> None:
    """Goes back to what is saved, for these settings or for all."""
    for setting in settings or tuple(_chosen):
        _chosen.pop(setting, None)


def chosen_for(setting: str) -> str | None:
    return _chosen.get(setting)


def levels_of(sdk: str, model: str) -> tuple[str, ...]:
    """The levels rae knows this model takes."""
    levels = LEVELS.get(sdk, ())
    if sdk == "claude" and model.startswith("claude-haiku-4"):
        return ()
    if sdk == "claude" and model.startswith(("claude-sonnet-4", "claude-opus-4-6")):  # xhigh came with Opus 4.7
        return tuple(level for level in levels if level != "xhigh")
    if sdk == "claude" and model.startswith("claude-opus-4-5"):
        return levels[:3]
    return levels


def refusal(sdk: str, model: str | None, level: str) -> str | None:
    """Why ``--effort level`` cannot apply to that model; None when it can. Codex and Gemini know
    which of their levels each model offers, and refuse the others themselves."""
    levels = levels_of(sdk, model or "")
    if level in levels:
        return None
    name = model or sdk if sdk in LEVELS else f"sdk {sdk}"
    return f"--effort {level} does not work with {name}: " + (f"use {', '.join(levels)}" if levels else "it has no effort setting")
