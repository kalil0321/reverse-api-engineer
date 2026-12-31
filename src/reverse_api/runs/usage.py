"""What a run spent, whatever its SDK calls it."""

from __future__ import annotations

import math
from typing import Any


def is_counter(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def run_totals(before: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """Add every counter the SDK reports. An unpriced turn leaves the cost unknown."""
    totals = {**before, **now}
    for key, value in now.items():
        if key in ("cost", "estimated_cost_usd") and before.get(key, 0) is None:
            totals[key] = None
        elif is_counter(value) and is_counter(before.get(key)):
            totals[key] = before[key] + value
    return totals


def recorded_cost(usage: dict[str, Any] | None) -> float | None:
    """A run's cost from its history usage: estimated_cost_usd, or cost / total_cost on OpenCode and older entries."""
    if not isinstance(usage, dict):
        return None
    for key in ("estimated_cost_usd", "total_cost", "cost"):
        value = usage.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if isinstance(value, float) and not math.isfinite(value):
                continue
            return value
    return None


def usage_tokens(usage: dict[str, Any] | None) -> int:
    """Every token a run's usage counts, cache reads and writes included, under each SDK's names.

    Claude: *_input_tokens for the cache. Copilot and Cursor: cache_read_tokens, cache_write_tokens. Codex: cache_read_tokens.
    OpenCode: cache_read_tokens, cache_creation_tokens, and reasoning_tokens apart from output_tokens.
    """
    keys = (
        "input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cache_creation_tokens",
    )
    if not isinstance(usage, dict):
        return 0
    total = 0
    for key in keys:
        try:
            total += int(usage.get(key, 0) or 0)
        except (TypeError, ValueError, OverflowError):
            continue
    return total
