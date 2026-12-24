"""The runs a command starts, each imported only once one starts."""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.markup import escape


class _LazyCall:
    """A callable that imports its target on first call, so read-only commands skip the module."""

    def __init__(self, module: str, name: str) -> None:
        self._module = module
        self._name = name

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        from importlib import import_module

        return getattr(import_module(self._module, __package__), self._name)(*args, **kwargs)


run_agent_capture = _LazyCall("..runs.capture", "run_agent_capture")

run_auto_capture = _LazyCall("..runs.capture", "run_auto_capture")

run_engineer = _LazyCall("..runs.engineering", "run_engineer")

engineer_from_prompt = _LazyCall("..runs.engineering", "engineer_from_prompt")

console = Console()


def resume_run(run_id: str, max_cost: float | None = None) -> dict[str, Any] | None:
    """Reopen a past run's SDK session with the SDK it ran on; the user's next message continues that conversation."""
    from ..isolation import policy as isolation
    from ..runs import context
    from ..runs.records import resumable

    isolation.require("resume")
    run = context.session_manager.get_run(run_id)
    if run is None or not resumable(run):
        console.print(f" [dim]run {escape(run_id)} has no saved session to resume[/dim]")
        return None
    session = run["sdk_session"]
    model = session.get("model") or run.get("model") or None
    output_dir = session.get("output_dir")
    if session.get("mode") == "agent":
        provider = str(run["mode"]) if run.get("mode") in ("chrome-mcp", "agent-browser") else "auto"
        result: dict[str, Any] | None = run_auto_capture(
            prompt=run.get("prompt") or "",
            url=run.get("url"),
            model=model,
            output_dir=output_dir,
            agent_provider=provider,
            headless=bool(session.get("headless")),
            resume=run,
            max_cost=max_cost,
        )
        return result
    resumed: dict[str, Any] | None = run_engineer(
        run_id, model=model, output_dir=output_dir, output_mode=session.get("output_mode") or "client", resume=run, max_cost=max_cost
    )
    return resumed
