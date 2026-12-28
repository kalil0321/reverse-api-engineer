"""`rae purge`: removes what rae recorded, with the user's word."""

from __future__ import annotations

import json
import sys
import time
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

import click
from rich.console import Console
from rich.filesize import decimal
from rich.markup import escape

from ..engines.codex.transcripts import forget
from ..inputs import folder_problem
from ..output.payload import AGENT_JSON_SCHEMA_VERSION
from ..runs import context
from ..runs.files import open_lock, real, run_lock
from ..runs.purge import Plan, Runs, discover, held_chrome, identity, measure, remove, sign_ins
from ..system.processes import try_lock

console = Console(highlight=False)
_CHROME_OPEN = "a capture has rae's Chrome open: close it, then remove its sign-ins"


def _misuse(message: str, as_json: bool) -> NoReturn:
    if as_json:
        click.echo(json.dumps({"schema_version": AGENT_JSON_SCHEMA_VERSION, "status": "error", "error": message, "error_kind": "misuse"}))
    else:
        click.echo(f"error: {message}", err=True)
    sys.exit(2)


@dataclass
class Result:
    runs: list[str] = field(default_factory=list)
    others: list[Path] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    freed: int = 0
    stopped: bool = False

    def remove(self, plan: Plan, paths: set[Path]) -> bool:
        left = remove({p: plan.saved[p] for p in sorted(paths)})
        for path in paths:
            size = plan.sizes[path]
            try:
                identity(path)
                self.freed += max(0, size - measure(path)[0])
                if not left:
                    left.append(f"{path}: still present")
            except FileNotFoundError:
                self.freed += size
        self.errors.extend(left)
        return not left

    def apply(self, plan: Plan, now: Plan, history: Runs, named: bool) -> None:
        for path, saved in plan.saved.items():
            if identity(path) != saved:
                raise OSError(f"{path}: changed meanwhile")
        if plan.databases != now.databases:
            raise OSError("Codex databases changed meanwhile")
        blocked = set()
        try:
            for path, owners in plan.others.items():
                if now.others.get(path) != owners or owners.intersection(plan.going):
                    plan.kept.add(path)
                    blocked.update(owners)
                elif self.remove(plan, {path}):
                    self.others.append(path)
                else:
                    blocked.update(owners)
            for rid, trace in plan.runs.items():
                if rid in blocked or not trace.shared.issubset(self.runs):
                    self.errors.append(f"{rid}: related files remain")
                    continue
                if rid in plan.going or rid not in now.runs:
                    plan.going.add(rid)
                    if named:
                        self.errors.append(f"{rid}: changed meanwhile")
                    continue
                if trace != now.runs[rid]:
                    self.errors.append(f"{rid}: changed meanwhile")
                    continue
                for sid in trace.threads:
                    forget(sid)
                if self.remove(plan, trace.files):
                    if trace.after is None:
                        history.pop(rid, None)
                    else:
                        history[rid] = trace.after
                    self.runs.append(rid)
        except KeyboardInterrupt:
            self.stopped = True
            self.errors.extend(rid for rid in plan.runs if rid not in self.runs)
            self.errors.extend(str(p) for p in plan.others if p not in self.others)


def _describe(plan: Plan, profiles: list[Path], clients: bool, dry_run: bool, copies: list[str]) -> None:
    if plan.runs:
        what = ("traffic, conversations and the whole folders of the clients, with all you put in them. Copies synced into your projects stay"
                if clients else "traffic and conversations. Clients stay, including credentials in .env files")
        count = len(plan.runs)
        console.print(f"{'would remove' if dry_run else 'to remove'}: {count} {'run' if count == 1 else 'runs'} ({what})")
        console.print(", ".join(plan.runs))
        if kept := [rid for rid, trace in plan.runs.items() if trace.after]:
            console.print(f"kept in history: {', '.join(kept)}")
    if profiles:
        console.print("Remove the whole saved profile of rae's own Chrome, including sign-ins, history, bookmarks and settings.")
    if plan.runs or plan.others:
        console.print(f"Everything in these files and folders goes ({decimal(sum(plan.sizes.values()))})")
        for path in sorted(plan.saved):
            console.print(f"  {escape(str(path))}", soft_wrap=True)
    else:
        console.print("nothing to remove")
    for path in sorted(plan.kept):
        console.print(f"kept, may still be in use or the history does not say it is all rae's: {escape(str(path))}", soft_wrap=True)
    for path in sorted(plan.missing):
        console.print(f"folder not found, nothing to remove there: {escape(str(path))}", soft_wrap=True)
    for sdk in copies:
        if " in " in sdk:
            console.print(f"a copy stays with {escape(sdk)}", soft_wrap=True)
        else:
            console.print(f"{escape(sdk)} may keep a copy of the conversation, which rae does not touch", soft_wrap=True)


def purge(
    run_ids: tuple[str, ...], every: bool, days: float | None, client: bool, profile: bool, output_dir: str | None, yes: bool,
    dry_run: bool, as_json: bool,
) -> None:  # fmt: skip
    if run_ids and every:
        _misuse("give run ids or --all, not both", as_json)
    if as_json and not (yes or dry_run):
        _misuse("--json asks nothing: add --yes to remove, or --dry-run to look", as_json)
    if output_dir is not None and (problem := folder_problem(output_dir)):
        _misuse(f"--output-dir cannot be used: {problem}", as_json)
    select = bool(run_ids or every or days is not None)
    if not (select or profile):
        _misuse("say what to remove: run ids, --older-than DAYS, --all or --sign-ins", as_json)

    history = context.session_manager
    only = real(output_dir) if output_dir else None
    cutoff = time.time() - days * 86400 if days is not None else None
    plan, result = Plan(), Result()
    profiles: list[Path] = []
    copies: list[str] = []

    def listing(runs: Runs) -> Plan:
        return discover(runs, run_ids, only, client, cutoff) if select else Plan()

    try:
        shown = history.for_purge()
        plan = listing(shown)
        for rid in run_ids:
            if rid not in plan.known:
                _misuse(f"rae knows no run {rid}; `reverse-api-engineer list` shows the runs", as_json)
        if profile:
            with held_chrome() as free:
                if not free:
                    _misuse(_CHROME_OPEN, as_json)
                profiles = sign_ins()
                plan.others.update({p: set() for p in profiles})
        plan.remember()
        copies = sorted({sdk for t in plan.runs.values() for sdk in t.copies})
        if not as_json:
            _describe(plan, profiles, client, dry_run, copies)
        if dry_run:
            result = Result(list(plan.runs), list(plan.others), freed=sum(plan.sizes.values()))
        elif plan.runs or plan.others:
            if not yes:
                if not (sys.stdin.isatty() and sys.stdout.isatty()):
                    _misuse("nobody can be asked here: add --yes to remove", as_json)
                if not click.confirm("Remove them for good?", default=False):
                    console.print("nothing removed")
                    return
            with ExitStack() as locks, history.purging(shown) as current, held_chrome() if profile else nullcontext(True) as free:
                if not free:
                    _misuse(_CHROME_OPEN, as_json)
                if profile and (entries := sign_ins()) != profiles:
                    raise OSError("profile changed meanwhile: " + ", ".join(map(str, sorted(set(entries + profiles)))))
                now = listing(current)
                now.others.update({p: set() for p in profiles})
                now.remember()
                waiting = plan.going.copy()
                for rid in plan.runs:
                    if rid in now.runs and not try_lock(locks.enter_context(open_lock(run_lock(rid)))):
                        plan.going.add(rid)
                result.apply(plan, now, current, bool(run_ids))
                if profile:
                    result.errors.extend(f"{p}: profile entry remains" for p in sign_ins())
                if not as_json and (changed := plan.going - waiting):
                    console.print(f"left alone, changed meanwhile: {', '.join(sorted(changed))}")
            if not as_json and not result.errors and (result.runs or result.others):
                console.print("removed the selected files")
    except (OSError, ValueError, RecursionError) as error:
        result.errors.append(str(error))

    _report(plan, result, copies, bool(profiles), bool(run_ids), client, dry_run, as_json)


def _report(plan: Plan, result: Result, copies: list[str], profile: bool, named: bool, client: bool, dry_run: bool, as_json: bool) -> None:
    code, message, kind = 0, None, None
    if result.stopped:
        code, message, kind = 130, "stopped before the end", "interrupted"
    elif result.errors:
        code, message, kind = 1, "some files could not be removed", "permission_denied"
    elif plan.going and named:
        code, message, kind = 1, f"still running: {', '.join(sorted(plan.going))}", "unknown"
    if as_json:
        click.echo(json.dumps({
            "schema_version": AGENT_JSON_SCHEMA_VERSION, "status": "error" if code else "ok", "dry_run": dry_run,
            "runs": result.runs, "folders": sorted({str(root) for rid in result.runs for root in plan.runs[rid].roots}),
            "other_files": list(map(str, result.others)), "bytes": result.freed, "clients": client,
            "files": sorted(str(path) for rid in result.runs for path in plan.runs[rid].files),
            "kept_history": [rid for rid in result.runs if plan.runs[rid].after],
            "sign_ins": profile and not result.errors, "still_running": sorted(plan.going), "not_removed": result.errors,
            "kept": sorted(map(str, plan.kept)), "not_found": sorted(map(str, plan.missing)), "conversation_copies": copies,
            "error": message, "error_kind": kind,
        }))
    else:
        if plan.going:
            console.print(f"left alone, still running: {', '.join(sorted(plan.going))}")
        if result.stopped:
            console.print("stopped")
        for path in plan.kept.intersection(plan.others):
            console.print(f"kept, changed meanwhile: {escape(str(path))}", soft_wrap=True)
        for line in result.errors:
            console.print(f"  [red]not removed[/red] {escape(line)}", soft_wrap=True)
    if code:
        sys.exit(code)
