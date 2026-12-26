"""`rae purge`: removes what rae recorded, with the user's word."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import click
from rich.console import Console
from rich.markup import escape

from ..inputs import folder_problem
from ..output.payload import AGENT_JSON_SCHEMA_VERSION
from ..paths import get_app_dir
from ..runs import context
from ..runs.purge import Trace, batches, held_chrome, of_no_run, remove, remove_empty, sessions_of, sign_ins, size_of, traces
from ..runs.session import EARLIER_SESSIONS, run_sdk

console = Console(highlight=False)
_KEEP_THEIR_OWN = ("opencode", "copilot", "cursor", "hermes", "agy")
_NAMED = 12
_CHROME_OPEN = "a capture has rae's Chrome open: close it, then remove its sign-ins"


def _size(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB"):
        if value < 1024:
            return f"{value:.0f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def _count(number: int, one: str, more: str | None = None) -> str:
    return f"{number} {one if number == 1 else more or one + 's'}"


def _misuse(message: str, as_json: bool) -> NoReturn:
    if as_json:
        click.echo(json.dumps({"schema_version": AGENT_JSON_SCHEMA_VERSION, "status": "error", "error": message, "error_kind": "misuse"}))
    else:
        click.echo(f"error: {message}", err=True)
    sys.exit(2)


def _chosen(found: dict[str, Trace], run_ids: tuple[str, ...], every: bool, days: float | None, client: bool, as_json: bool) -> list[Trace]:
    for run_id in run_ids:
        if run_id not in found:
            _misuse(f"rae knows no run {run_id}; `reverse-api-engineer list` shows the runs", as_json)
    named = [found[run_id] for run_id in dict.fromkeys(run_ids)] if run_ids else list(found.values()) if every or days is not None else []
    return [trace for trace in named if days is None or trace.older_than(days, client)]


def _forget(trace: Trace, client: bool) -> None:
    """The history keeps a line of a run whose client stays; its conversation can no longer be reopened."""
    history = context.session_manager
    run = history.get_run(trace.run_id)
    if run is None:
        return
    if client and trace.whole:
        history.remove_run(trace.run_id)
        return
    changed: dict[str, Any] = {}
    if (session := run.get("sdk_session")) and session.get("id") in trace.forgets:
        # The rest still says where the client is and what wrote it.
        changed["sdk_session"] = {key: value for key, value in session.items() if key != "id"}
    if isinstance(earlier := run.get(EARLIER_SESSIONS), list) and earlier:
        changed[EARLIER_SESSIONS] = [one for one in earlier if not isinstance(one, dict) or one.get("id") not in trace.forgets]
    if changed:
        history.update_run(trace.run_id, **changed)


@dataclass
class _Outcome:
    """What a purge is about, then what came of it: the source of the words, the JSON and the exit code."""

    runs: list[Trace]
    others: list[Path]
    client: bool
    sign_ins: bool
    dry_run: bool
    named: bool
    days: float | None
    going: list[str]
    kept: list[Path]
    freed: int = 0
    stayed: list[str] = field(default_factory=list)
    missed: list[Trace] = field(default_factory=list)
    stopped: bool = False

    def ending(self) -> tuple[int, str | None, str | None]:
        """The exit code, the error and its kind."""
        if self.stopped:
            return 130, "stopped before the end", "interrupted"
        if self.stayed:
            return 1, "some files could not be removed", "permission_denied"
        if self.going and self.named:
            return 1, f"may still be going: {', '.join(self.going)}", "unknown"
        return 0, None, None

    def paths(self) -> set[Path]:
        """All that is to go, each path once."""
        return {path for trace in self.runs for path in trace.paths(self.client, self.runs)} | set(self.others)

    def remove(self, still_loose: Callable[[], list[Path]]) -> None:
        """Removes run by run, each forgotten once its files are gone. ``still_loose`` gives the other files once more."""
        done: list[Trace] = []
        with context.session_manager.one_save():
            for n, trace in enumerate(self.runs):
                try:
                    if trace.went_on(self.days, self.client):
                        self.going.append(trace.run_id)
                        continue
                    left = remove(trace.paths(self.client, done))
                    remove_empty(folder for folder in trace.shells if self.client or folder.parent.name != "checks")
                    if left:
                        self.stayed += left
                        continue
                    _forget(trace, self.client)
                    done.append(trace)
                except KeyboardInterrupt:
                    self.stopped, self.missed = True, self.runs[n:]
                    break
        self.runs = done
        if self.stopped:
            return
        try:
            loose = set(still_loose())
            self.others = [path for path in self.others if path in loose]
            self.stayed += remove(self.others)
            remove_empty({path.parent for path in self.others if path.parent.parent.name == "batch"})
        except KeyboardInterrupt:
            self.stopped = True

    def payload(self) -> dict[str, Any]:
        code, error, kind = self.ending()
        left = [path for path in self.others if not self.dry_run and os.path.lexists(path)]
        return {
            "schema_version": AGENT_JSON_SCHEMA_VERSION,
            "status": "error" if code else "ok",
            "dry_run": self.dry_run,
            "runs": [trace.run_id for trace in self.runs],
            "folders": _folders(self.runs),
            "other_files": [str(path) for path in self.others if path not in left],
            "bytes": self.freed,
            "clients": self.client,
            "sign_ins": self.sign_ins,
            "still_running": self.going,
            "not_removed": [*self.stayed, *(trace.run_id for trace in self.missed), *(str(path) for path in left if self.stopped)],
            "kept": [str(path) for path in self.kept],
            "error": error,
            "error_kind": kind,
        }

    def describe(self) -> None:
        head = "would remove" if self.dry_run else "to remove"
        what = (
            "traffic, conversations and the whole folders of the clients, with all you put in them; copies synced into your projects stay"
            if self.client
            else "traffic and conversations; the clients stay, and so do the cookies and passwords in their .env files"
        )
        if self.runs:
            size = _size(size_of(self.paths() - set(self.others)))
            names = ", ".join(trace.run_id for trace in self.runs[:_NAMED]) + (" ..." if len(self.runs) > _NAMED else "")
            console.print(f"{head}: {_count(len(self.runs), 'run')}, {size} ({what})")
            console.print(f"  [dim]{names}[/dim]")
            for folder in _folders(self.runs):
                console.print(f"  [dim]in {escape(folder)}[/dim]", soft_wrap=True)
        profile = [path for path in self.others if self.sign_ins and path.parent == get_app_dir() / "chrome"]
        if self.sign_ins:
            console.print(f"{head}: the whole saved profile of rae's own Chrome, {_size(size_of(profile))}")
            console.print("  [dim]sign-ins, browsing history, bookmarks and settings; your usual Chrome is not touched[/dim]")
        if loose := [path for path in self.others if path not in profile]:
            files = _count(len(loose), "file or folder", "files or folders")
            console.print(f"{head}: {files} of batches and stopped runs, {_size(size_of(loose))}")
        if not self.runs and not self.others:
            console.print("nothing to remove")
        if self.going:
            console.print(f"left alone, may still be going: {', '.join(self.going)}")
        for path in self.kept[:_NAMED]:
            console.print(f"kept, the history does not say it is all rae's: {escape(str(path))}", soft_wrap=True)
        if len(self.kept) > _NAMED:
            console.print(f"kept for the same reason: {len(self.kept) - _NAMED} more")


def _folders(runs: list[Trace]) -> list[str]:
    return sorted({str(base) for trace in runs for base in trace.bases})


def purge(
    run_ids: tuple[str, ...], every: bool, days: float | None, client: bool, profile: bool, output_dir: str | None, yes: bool,
    dry_run: bool, as_json: bool,
) -> None:  # fmt: skip
    if run_ids and every:
        _misuse("give run ids or --all, not both", as_json)
    if as_json and not (yes or dry_run):
        _misuse("--json asks nothing: add --yes to remove, or --dry-run to look", as_json)
    if output_dir is not None and not output_dir.strip():
        _misuse("--output-dir is empty: name the folder, or leave the option out for every folder rae knows", as_json)
    if output_dir is not None and (problem := folder_problem(output_dir)):
        _misuse(f"--output-dir cannot be used: {problem}", as_json)
    history, only = context.session_manager, output_dir is not None
    output_dir = output_dir or context.config_manager.get("output_dir")
    found, runs = traces(history, output_dir, only=only), {run["run_id"]: run for run in history.history}
    if not (run_ids or every or days is not None or profile):
        recorded = [trace for trace in found.values() if trace.recorded]
        held = f"{_count(len(recorded), 'run')} recorded, {_size(size_of({path for trace in recorded for path in trace.recorded}))}"
        _misuse(f"say what to remove: run ids, --older-than DAYS, --all or --sign-ins ({held})", as_json)
    asked = _chosen(found, run_ids, every, days, client, as_json)
    general = not run_ids and (every or days is not None)
    others = of_no_run(history, runs, output_dir, days, client, only=only) if general else []
    profiles = sign_ins() if profile else []
    if profiles:
        with held_chrome() as ours:
            if not ours:
                _misuse(_CHROME_OPEN, as_json)
    outcome = _Outcome(
        runs=[trace for trace in asked if not trace.going() and trace.removable(client)],
        others=[*others, *profiles],
        client=client,
        sign_ins=bool(profiles),
        dry_run=dry_run,
        named=bool(run_ids),
        going=[trace.run_id for trace in asked if trace.going()],
        days=days,
        kept=[
            *(path for trace in asked for path in trace.kept if client or path.parent.name not in ("scripts", "docs", "checks")),
            *(batches(runs, output_dir, only=only)[1] if general else []),
        ],
    )
    if not as_json:
        outcome.describe()
    if not dry_run and (outcome.runs or outcome.others):
        if not yes:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                _misuse("nobody can be asked here: add --yes to remove", as_json)
            if not click.confirm("Remove them for good?", default=False):
                console.print("nothing removed")
                return
        with held_chrome() if profiles else nullcontext(True) as ours:
            if not ours:  # a capture began while the user was reading
                _misuse(_CHROME_OPEN, as_json)
            _carry_out(outcome, lambda: [*(of_no_run(history, runs, output_dir, days, client, only=only) if general else []), *profiles], as_json)
    elif dry_run:
        outcome.freed = size_of(outcome.paths())
    if as_json:
        click.echo(json.dumps(outcome.payload()))
    if code := outcome.ending()[0]:
        sys.exit(code)


def _carry_out(outcome: _Outcome, still_loose: Callable[[], list[Path]], as_json: bool) -> None:
    get_run = context.session_manager.get_run
    chosen = [run for trace in outcome.runs if (run := get_run(trace.run_id))]
    engines = {sdk for run in chosen for sdk in (run_sdk(run), *(one[1] for one in sessions_of(run))) if sdk}
    waiting, before = set(outcome.going), {path: size_of([path]) for path in outcome.paths()}
    outcome.remove(still_loose)
    outcome.freed = sum(max(0, size - size_of([path])) for path, size in before.items())
    if as_json:
        return
    if started := [run_id for run_id in outcome.going if run_id not in waiting]:
        console.print(f"left alone, changed meanwhile: {', '.join(started)}")
    if outcome.stopped:
        left = f", {_count(len(outcome.missed), 'run')} not removed, the first maybe in part" if outcome.missed else ""
        console.print(f"stopped{left}")
    else:
        console.print(f"removed{' most of it' if outcome.stayed else ''}")
    for line in outcome.stayed:
        console.print(f"  [red]still there[/red] {escape(line)}")
    if keeping := sorted(engines & set(_KEEP_THEIR_OWN)):
        console.print(f"[dim]{', '.join(keeping)} may keep a copy of the conversations, which rae does not touch[/dim]")
