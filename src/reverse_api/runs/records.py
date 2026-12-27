"""A run's SDK session and usage as history keeps them: what resuming the run reopens, and what it has cost."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..config import DEFAULT_OPENCODE_PROVIDER
from ..engines.claude.options import build_sdk_effort, predates_effort
from ..engines.registry import sdk_for
from ..output.payload import _secret_in_output_error
from ..paths import _validate_path_component, get_base_output_dir, get_har_dir
from . import context
from .session import run_output_dir, with_session


def output_for_run(run: dict[str, Any] | None, output_dir: str | None) -> str | None:
    return output_dir or run_output_dir(run) or context.config_manager.get("output_dir")


def capture_path(run_id: str, run: dict[str, Any] | None, output_dir: str | None) -> Path:
    """A recorded HAR stays put when the client destination changes."""
    if run is not None:
        paths = run.get("paths")
        folder = paths.get("har_dir") if isinstance(paths, dict) else None
        if isinstance(folder, str) and folder:
            _validate_path_component(run_id)
            return Path(folder) / "recording.har"
    asked, original = (get_har_dir(run_id, folder, create=False) / "recording.har" for folder in (output_dir, None))
    if run is None and (asked.is_file() or output_dir != context.config_manager.get("output_dir")):
        return asked  # no history says where it was recorded: the folder asked for, or else the saved one
    return original if original.is_file() else asked


def default_output(output_dir: str | None) -> bool:
    """Only the default folder may be copied implicitly. A project copy includes even a private .env."""
    return not output_dir or get_base_output_dir(output_dir) == get_base_output_dir().resolve()


def client_paths(run_id: str, result: dict[str, Any], *, failed: bool) -> dict[str, str]:
    """Keep a first attempt discoverable by `run --ls`, but never replace a working client with a failed attempt."""
    script = result.get("script_path")
    if not script:
        return {}
    run = context.session_manager.get_run(run_id) or {}
    paths = run.get("paths")
    recorded = paths.get("script_path") if isinstance(paths, dict) else None
    if isinstance(recorded, str) and recorded != script and Path(recorded).is_file():
        if failed or result.get("error") or _secret_in_output_error(result):
            return {}
    return {"script_path": script}


def resumable(run: dict[str, Any] | None) -> bool:
    session = (run or {}).get("sdk_session")
    return isinstance(session, dict) and bool(session.get("id"))


def session_sdk(resume: dict[str, Any] | None) -> str | None:
    """The SDK a resumed run's session belongs to; sessions saved before the SDK was recorded were Claude's."""
    if not resume:
        return None
    return sdk_for(str(resume["sdk_session"].get("sdk") or "claude")).name


def wants_local_copy(resume: dict[str, Any] | None, local_copy: bool | None) -> bool:
    """Only copy a past run into this project if the caller or the saved session asks for it."""
    if local_copy is not None:
        return local_copy
    return not resume or resume["sdk_session"].get("local_copy") is True


def resume_point(resume: dict[str, Any]) -> tuple[str, float]:
    """The session to reopen and what that session (not the whole run) had cost so far."""
    session = resume["sdk_session"]
    # Sessions saved before their own cost was kept fall back to the run's total, which was theirs then.
    cost = session["cost"] if "cost" in session else (resume.get("usage") or {}).get("estimated_cost_usd")
    return str(session["id"]), float(cost or 0)


def session_recorder(
    run_id: str, mode: str, sdk: str, model: str | None, output_dir: str | None, headless: bool = False,
    sandboxed: bool = False, local_copy: bool | None = None, options: dict[str, Any] | None = None,
) -> Callable[[str], None]:
    """Saves an engine's SDK session on its run as soon as the SDK names it, so even a cut-short run can be resumed.

    The session keeps what reopening it needs: its SDK and model, and the output folder, which fixes the
    workspace the SDK filed the session under. ``options`` are those the registry gave the engine.
    """
    from .conversations import store_for

    given = options or {}
    session: dict[str, Any] = {
        "mode": mode,
        "sdk": sdk,
        "model": model,
        "output_dir": str(get_base_output_dir(output_dir).resolve()),
    }
    if store := store_for(sdk, given.get("codex_home")):
        session["store"] = str(store)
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
    if local_copy is not None:
        session["local_copy"] = local_copy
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
        spent = usage.get("estimated_cost_usd", 0)
        cost = None if spent is None or session.get("cost", 0) is None else cost_before + float(spent)
        context.session_manager.update_run(run_id=run_id, sdk_session={**session, "cost": cost})


def _counter(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def run_totals(before: dict[str, Any], now: dict[str, Any]) -> dict[str, Any]:
    """A resumed run's usage: every counter of this stretch (tokens, costs, whatever the SDK reports) added to the run's."""
    totals = {**before, **now}
    for key, value in now.items():
        if key in ("cost", "estimated_cost_usd") and before.get(key, 0) is None:
            totals[key] = None
        elif _counter(value) and _counter(before.get(key)):
            totals[key] = before[key] + value
    return totals
