"""A run's SDK session and usage as history keeps them: what resuming the run reopens, and what it has cost."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import DEFAULT_OPENCODE_PROVIDER
from ..engines.claude.options import build_sdk_effort, predates_effort
from ..paths import get_base_output_dir
from . import context
from .clients import client_languages
from .session import with_session


def has_client(run_id: str) -> bool:
    """Whether the run's recorded client exists, which a later attempt that wrote none must not replace."""
    run = context.session_manager.get_run(run_id) or {}
    paths = run.get("paths")
    recorded = paths.get("script_path") if isinstance(paths, dict) else None
    return isinstance(recorded, str) and Path(recorded).is_file()


def output_dir_for(run_id: str, given: str | None) -> str | None:
    """Where a run is engineered: the folder asked for, else the one that holds its client, else the saved setting."""
    if given:
        return given
    run = context.session_manager.get_run(run_id) or {}
    paths = run.get("paths")
    recorded = paths.get("script_path") if isinstance(paths, dict) else None
    folder = Path(recorded).parent if isinstance(recorded, str) and recorded else None
    if folder and (folder.parent.name, folder.name) == ("scripts", run_id) and client_languages(run_id, str(folder.parent.parent)):
        return str(folder.parent.parent)
    saved: str | None = context.config_manager.get("output_dir")
    return saved


def resumable(run: dict[str, Any] | None) -> bool:
    session = (run or {}).get("sdk_session")
    return isinstance(session, dict) and bool(session.get("id"))


def session_sdk(resume: dict[str, Any] | None) -> str | None:
    """The SDK a resumed run's session belongs to; sessions saved before the SDK was recorded were Claude's."""
    if not resume:
        return None
    return str(resume["sdk_session"].get("sdk") or "claude")


def resume_point(resume: dict[str, Any]) -> tuple[str, float]:
    """The session to reopen and what that session (not the whole run) had cost so far."""
    session = resume["sdk_session"]
    # Sessions saved before their own cost was kept fall back to the run's total, which was theirs then.
    cost = session["cost"] if "cost" in session else (resume.get("usage") or {}).get("estimated_cost_usd")
    return str(session["id"]), float(cost or 0)


def session_recorder(
    run_id: str, mode: str, sdk: str, model: str | None, output_dir: str | None, output_mode: str = "client", headless: bool = False,
    sandboxed: bool = False, options: dict[str, Any] | None = None,
) -> Callable[[str], None]:
    """Saves an engine's SDK session on its run as soon as the SDK names it, so even a cut-short run can be resumed.

    The session keeps what reopening it needs: its SDK and model, and the output folder, which fixes the
    workspace the SDK filed the session under. ``options`` are those the registry gave the engine.
    """
    given = options or {}
    session: dict[str, Any] = {
        "mode": mode,
        "sdk": sdk,
        "model": model,
        "output_dir": str(get_base_output_dir(output_dir).resolve()),
        "output_mode": output_mode,
    }
    if sdk == "opencode":
        session["provider"] = given.get("opencode_provider") or context.config_manager.get("opencode_provider", DEFAULT_OPENCODE_PROVIDER)
    if sdk == "claude" and not predates_effort(model):
        from ..repl.state import default_effort

        # The effort the run thinks at, for the card a resume replays.
        session["effort"] = build_sdk_effort(model).get("effort") or default_effort(model)
    if sdk == "codex" and context.config_manager.get("codex_effort"):
        session["effort"] = context.config_manager.get("codex_effort")
    if sdk == "cursor":
        session["in_run_folder"] = given.get("in_run_folder", True)  # where Cursor keeps the agent, see CursorEngineer
    if sandboxed:
        session["sandbox"] = True  # reopened in one too
    if headless:
        session["headless"] = True  # a resume keeps its own browser rather than attaching to the user's Chrome

    def record(sid: str) -> None:
        run = context.session_manager.get_run(run_id) or {}
        context.session_manager.update_run(run_id=run_id, **with_session(run, {**session, "id": sid, "cost": 0.0}))

    return record


def keep_session_cost(run_id: str, cost_before: float, usage: dict[str, Any]) -> None:
    """Stores the session's own running cost: what a later resume takes off the SDK's whole-session total."""
    session = (context.session_manager.get_run(run_id) or {}).get("sdk_session")
    if isinstance(session, dict) and session:
        cost = cost_before + float(usage.get("estimated_cost_usd") or 0)
        context.session_manager.update_run(run_id=run_id, sdk_session={**session, "cost": cost})


def _counter(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def run_totals(before: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """A resumed run's usage: every counter of this stretch (tokens, costs, whatever the SDK reports) added to the run's."""
    totals = {**before, **now}
    for key, value in now.items():
        if _counter(value) and _counter(before.get(key)):
            totals[key] = before[key] + value
    return totals
