"""`rae purge`: removes what rae recorded, with the user's word."""

from __future__ import annotations

import json
import os
import sys
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

import click
from rich.console import Console
from rich.markup import escape

from ..engines.codex.transcripts import databases, forget
from ..output.payload import AGENT_JSON_SCHEMA_VERSION
from ..paths import get_app_dir
from ..runs import context
from ..runs.conversations import sessions_of, store_for
from ..runs.leftovers import Leftovers, leftovers
from ..runs.purge import Snapshot, Trace, held_chrome, remove, remove_empty, sign_ins, size_of, snapshot, traces
from ..runs.session import EARLIER_SESSIONS, run_sdk

console = Console(highlight=False)
_KEEP_THEIR_OWN = ("opencode", "copilot", "cursor", "hermes", "agy")
_NAMED = 12
_CHROME_OPEN = "a capture has rae's Chrome open: close it, then remove its sign-ins"


def _database_state(home: Path) -> dict[Path, Snapshot]:
    return {path: snapshot(path) for path in databases(home)}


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
    if client and trace.whole and not trace.kept:
        history.remove_run(trace.run_id)
        return

    def forgotten(session: dict[str, Any], sdk: str = "claude") -> bool:
        sdk = session.get("sdk") or sdk
        store = session.get("store") or store_for(sdk)
        return (session.get("id"), sdk, str(store) if store else None) in trace.forgets

    changed: dict[str, Any] = {}
    if isinstance(artifacts := run.get("artifacts"), dict):
        gone = {str(path) for path in trace.snapshots if path not in trace.shells}
        changed["artifacts"] = {path: entry for path, entry in artifacts.items() if path not in gone}
    if (session := run.get("sdk_session")) and forgotten(session, run_sdk(run) or "claude"):
        # The rest still says where the client is and what wrote it.
        changed["sdk_session"] = {key: value for key, value in session.items() if key != "id"}
    if isinstance(earlier := run.get(EARLIER_SESSIONS), list) and earlier:
        changed[EARLIER_SESSIONS] = [one for one in earlier if not isinstance(one, dict) or not forgotten(one)]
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
    snapshots: dict[Path, Snapshot] = field(default_factory=dict)
    stores: dict[Path, dict[Path, Snapshot]] = field(default_factory=dict)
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

    def _remove_others(self, loose: Leftovers) -> None:
        for folder, owners in loose.owners.items():
            paths = [path for path in loose.paths if path == folder or path.parent == folder]
            if not paths:
                continue
            if snapshot(folder) != self.snapshots[folder]:
                self.kept.append(folder)
                loose.pending.update(owners)
                self.others = [path for path in self.others if path not in paths]
                continue
            for path in paths:
                if left := remove({path: self.snapshots[path]}):
                    self.stayed += left
                    loose.pending.update(owners)
                    break
            else:
                if folder not in paths and folder not in self.kept:
                    remove_empty(folder, self.snapshots[folder])
        separate = {p: self.snapshots[p] for p in self.others if p not in loose.owners and p.parent not in loose.owners}
        if separate:
            self.stayed += remove(separate)

    def remove(self, loose: Leftovers, current: dict[str, Trace]) -> None:
        done: list[Trace] = []
        try:
            self._remove_others(loose)
        except KeyboardInterrupt:
            self.stopped, self.missed, self.runs = True, self.runs, []
            return

        with context.session_manager.one_save():
            for n, trace in enumerate(self.runs):
                try:
                    if trace.went_on(self.days, self.client, current.get(trace.run_id)):
                        if self.named:
                            self.stayed.append(f"{trace.run_id}: changed meanwhile")
                        self.going.append(trace.run_id)
                        continue
                    for (home, sid), others in trace.threads.items():
                        if others <= {one.run_id for one in done if (home, sid) in one.threads}:
                            if self.stores[home] != _database_state(home):
                                raise OSError(f"{home}: Codex databases changed meanwhile")
                            forget(home, sid)
                            self.stores[home] = _database_state(home)
                    paths = trace.paths(self.client, done)
                    left = remove({path: trace.snapshots[path] for path in paths})
                    if left:
                        self.stayed += left
                        continue
                    trace.prune(paths, self.client)
                    _forget(trace, self.client and trace.run_id not in loose.pending)
                    done.append(trace)
                except OSError as error:
                    self.stayed.append(f"{trace.run_id}: {error}")
                except KeyboardInterrupt:
                    self.stopped, self.missed = True, self.runs[n:]
                    break
        self.runs = done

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
            "sign_ins": self.sign_ins and not self.stayed and not self.stopped,
            "still_running": self.going,
            "not_removed": [*self.stayed, *(trace.run_id for trace in self.missed), *(str(path) for path in left if self.stopped)],
            "kept": [str(path) for path in self.kept],
            "error": error,
            "error_kind": kind,
        }

    def describe(self) -> None:
        head = "would remove" if self.dry_run else "to remove"
        what = (
            "traffic, conversations and generated clients. Older runs in rae's own folder include "
            "the whole folders of the clients, with all you put in them. Copies synced into your projects stay"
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
            console.print(f"kept, may still be in use or the history does not say it is all rae's: {escape(str(path))}", soft_wrap=True)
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
    history, only = context.session_manager, output_dir is not None
    output_dir = output_dir or context.config_manager.get("output_dir")
    runs = {run["run_id"]: run for run in history.history}
    outcome = _Outcome([], [], client, False, dry_run, bool(run_ids), days, [], [])
    try:
        found = {} if profile and not (run_ids or every or days is not None) else traces(history, output_dir, only=only)
        _plan(outcome, found, runs, run_ids, every, profile, only, output_dir, yes, as_json)
    except OSError as error:
        outcome.stayed.append(str(error))
        outcome.runs = []
    if as_json:
        click.echo(json.dumps(outcome.payload()))
    else:
        for line in outcome.stayed:
            console.print(f"  [red]not removed[/red] {escape(line)}", soft_wrap=True)
    if code := outcome.ending()[0]:
        sys.exit(code)


def _plan(
    outcome: _Outcome, found: dict[str, Trace], runs: dict[str, dict[str, Any]], run_ids: tuple[str, ...], every: bool,
    profile: bool, only: bool, output_dir: str | None, yes: bool, as_json: bool,
) -> None:
    history = context.session_manager
    days, client, dry_run = outcome.days, outcome.client, outcome.dry_run
    if not (run_ids or every or days is not None or profile):
        recorded = [trace for trace in found.values() if trace.recorded]
        held = f"{_count(len(recorded), 'run')} recorded, {_size(size_of({path for trace in recorded for path in trace.recorded}))}"
        _misuse(f"say what to remove: run ids, --older-than DAYS, --all or --sign-ins ({held})", as_json)
    asked = _chosen(found, run_ids, every, days, client, as_json)
    loose = leftovers(history, runs, output_dir, days, client, only, run_ids) if run_ids or every or days is not None else Leftovers()
    profiles: list[Path] = []
    if profile:
        with held_chrome() as ours:
            if not ours:
                _misuse(_CHROME_OPEN, as_json)
            profiles = sign_ins()
            outcome.snapshots.update({path: snapshot(path) for path in profiles})
    outcome.sign_ins = bool(profiles)
    outcome.others = [*loose.paths, *profiles]
    outcome.kept = [path for trace in asked for path in trace.kept if client or path.parent.name not in ("scripts", "docs", "checks")]
    outcome.kept.extend(loose.kept)
    outcome.going = [trace.run_id for trace in asked if trace.going() or trace.run_id in loose.live]
    outcome.runs = [trace for trace in asked if trace.run_id not in outcome.going and trace.removable(client)]
    for trace in outcome.runs:
        trace.plan(client)
        for home, _ in trace.threads:
            if home not in outcome.stores:
                outcome.stores[home] = _database_state(home)
    folders = {path.parent for path in loose.paths if path.parent in loose.owners}
    outcome.snapshots.update({path: snapshot(path) for path in [*loose.paths, *folders]})
    history_file = history.history_path
    saved = snapshot(history_file) if history_file.exists() else None
    if not as_json:
        outcome.describe()
    if not dry_run and (outcome.runs or outcome.others):
        if not yes:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                _misuse("nobody can be asked here: add --yes to remove", as_json)
            if not click.confirm("Remove them for good?", default=False):
                console.print("nothing removed")
                return
        with held_chrome() if profile else nullcontext(True) as ours:
            if not ours:  # a capture began while the user was reading
                _misuse(_CHROME_OPEN, as_json)
            if saved != (snapshot(history_file) if history_file.exists() else None):
                raise OSError(f"{history_file}: history changed meanwhile")
            if profile:
                now = sign_ins()
                if now != profiles or any(snapshot(path) != outcome.snapshots[path] for path in now):
                    raise OSError("profile changed meanwhile: " + ", ".join(map(str, sorted(set(now + profiles)))))
            current = traces(history, output_dir, only=only) if outcome.runs else {}
            if run_ids or every or days is not None:
                now_loose = leftovers(history, runs, output_dir, days, client, only, run_ids)
                if now_loose.live != loose.live or now_loose.owners != loose.owners:
                    raise OSError("batch or vault ownership changed meanwhile")
                if deferred := set(loose.paths) - set(now_loose.paths):
                    outcome.kept.extend(deferred)
                    loose.pending.update(now_loose.pending)
                    loose.paths = [p for p in loose.paths if p not in deferred]
                    outcome.others = [p for p in outcome.others if p not in deferred]
                    if not as_json:
                        for path in sorted(deferred):
                            console.print(f"kept, changed meanwhile: {escape(str(path))}", soft_wrap=True)
            _carry_out(outcome, loose, current, as_json)
            if profile:
                outcome.stayed.extend(f"{path}: profile entry remains" for path in sign_ins())
            if not as_json and not outcome.stopped and not outcome.stayed and (outcome.runs or outcome.others):
                console.print("removed the selected files")
    elif dry_run:
        outcome.freed = size_of(outcome.paths())


def _carry_out(outcome: _Outcome, loose: Leftovers, current: dict[str, Trace], as_json: bool) -> None:
    get_run = context.session_manager.get_run
    chosen = [run for trace in outcome.runs if (run := get_run(trace.run_id))]
    engines = {sdk for run in chosen for sdk in (run_sdk(run), *(one[1] for one in sessions_of(run))) if sdk}
    waiting, before = set(outcome.going), {path: size_of([path]) for path in outcome.paths()}
    outcome.remove(loose, current)
    outcome.freed = sum(max(0, size - size_of([path])) for path, size in before.items())
    if as_json:
        return
    if started := [run_id for run_id in outcome.going if run_id not in waiting]:
        console.print(f"left alone, changed meanwhile: {', '.join(started)}")
    if outcome.stopped:
        left = f", {_count(len(outcome.missed), 'run')} not removed, the first maybe in part" if outcome.missed else ""
        console.print(f"stopped{left}")
    if keeping := sorted(engines & set(_KEEP_THEIR_OWN)):
        console.print(f"[dim]{', '.join(keeping)} may keep a copy of the conversations, which rae does not touch[/dim]")
