"""`rae list` and `rae show`: the runs in history, the folders they saved to, their files and their cost."""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import sys
from pathlib import Path

import click
from rich.console import Console
from rich.markup import escape

from ..output.payload import AGENT_JSON_SCHEMA_VERSION, _classify_error, _normalize_usage
from ..paths import get_base_output_dir, get_messages_path
from ..runs import context
from ..runs.clients import history_search_key, skip_sync_path
from ..runs.session import run_output_dir, run_sdk
from ..runs.usage import recorded_cost
from ..system.files import names_another

console = Console()


def _print_table(table: object) -> None:
    stream = sys.stdout
    if not isinstance(stream, io.TextIOWrapper) or stream.errors != "strict":
        console.print(table)
        return
    try:
        stream.reconfigure(errors="backslashreplace")
        console.print(table)
    finally:
        stream.reconfigure(errors="strict")


LocalCopies = dict[frozenset[tuple[str, bytes]], Path | None]


def _text(value: object) -> str:
    """A history field shown as text: one holding another JSON type shows as empty, like an absent one."""
    return value if isinstance(value, str) else ""


def _copy_key(folder: Path) -> frozenset[tuple[str, bytes]]:
    """Match relative names and file contents, even when two runs wrote the same filenames."""
    files = set()
    pending = [folder]
    while pending:
        for path in pending.pop().iterdir():
            relative = path.relative_to(folder)
            if skip_sync_path(relative):
                continue
            info = path.lstat()
            if names_another(info):
                return frozenset()
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            elif stat.S_ISREG(info.st_mode):
                with path.open("rb") as f:
                    files.add((str(relative), hashlib.file_digest(f, "sha256").digest()))
    return frozenset(files)


def _local_copies() -> LocalCopies:
    """Only a unique matching folder identifies a local copy."""
    copies: LocalCopies = {}
    try:
        local_scripts = Path.cwd() / "scripts"
    except OSError:
        click.echo("warning: could not read local scripts because the working directory is unavailable", err=True)
        return copies

    try:
        if not local_scripts.is_dir():
            return copies
        for subdir in local_scripts.iterdir():
            try:
                if subdir.is_dir() and not names_another(subdir.lstat()) and (key := _copy_key(subdir)):
                    copies[key] = None if key in copies else subdir
            except OSError:
                click.echo(f"warning: could not read local scripts folder {subdir}", err=True)
    except OSError:
        # Keep copies already found if the scan stops partway through.
        click.echo(f"warning: could not read local scripts folder {local_scripts}", err=True)
    return copies


def _run_dir(recorded: Path | None, default: Path) -> Path:
    """A run's folder where the run recorded it, such as under its --output-dir, else under the configured output folder.
    os.path, unlike Path, takes a folder it may not look into for a missing one."""
    return default if recorded is None or (not os.path.exists(recorded) and os.path.exists(default)) else recorded


def _history_base_dir(output_dir: str | None, fallback: Path | None = None) -> Path:
    """A relative output folder is unavailable when the cwd is gone; saved absolute paths still work."""
    try:
        return get_base_output_dir(output_dir)
    except OSError:
        if not output_dir or Path(output_dir).expanduser().is_absolute():
            raise
        try:
            Path.cwd()
        except OSError:
            click.echo("warning: could not resolve relative output folder because the working directory is unavailable", err=True)
            return fallback if fallback is not None else get_base_output_dir()
        raise


def _get_run_details(run: dict, base_dir: Path | None = None, local_copies: LocalCopies | None = None) -> dict:
    """Enrich a history entry with filesystem info."""
    run_id = run.get("run_id", "")
    if base_dir is None:
        base_dir = _history_base_dir(context.config_manager.get("output_dir"))
    paths = run.get("paths")
    script_path = paths.get("script_path") if isinstance(paths, dict) else None
    if not isinstance(script_path, str):
        script_path = None
    run_base = Path(run_output_dir(run) or base_dir)
    folder = "docs" if run.get("output_mode") == "docs" else "scripts"  # an old version's runs that described an API
    script_dir = _run_dir(Path(script_path).parent if script_path else run_base / folder / run_id, base_dir / folder / run_id)

    files = []
    complete = True
    try:
        if os.path.isdir(script_dir):
            for file in script_dir.iterdir():
                try:
                    if file.is_file():
                        files.append(file.name)
                except OSError:
                    complete = False
    except OSError:
        complete = False
    files.sort()
    if not complete:
        click.echo(f"warning: could not read all saved scripts in {script_dir}", err=True)

    local_path = None
    session = run.get("sdk_session")
    if complete and files and not (isinstance(session, dict) and session.get("local_copy") is False):
        copies = _local_copies() if local_copies is None else local_copies
        if copies:
            try:
                copy = copies.get(_copy_key(script_dir))
                if copy and not copy.samefile(script_dir):
                    local_path = f"./scripts/{copy.name}/"
            except OSError:
                click.echo(f"warning: could not compare scripts in {script_dir}", err=True)

    cost = recorded_cost(run.get("usage"))

    return {
        "run_id": run_id,
        "prompt": _text(run.get("prompt")),
        "timestamp": _text(run.get("timestamp")),
        "model": _text(run.get("model")),
        "mode": _text(run.get("mode")),
        "sdk": run_sdk(run) or "",
        "cost": cost,
        "script_dir": str(script_dir),
        "files": files,
        "file_count": len(files),
        "local_path": local_path,
    }


def recorded_mode(value: str) -> str:
    """The mode as history writes it: one that rae records, or one of the saved runs, which other programs may add."""
    saved = (_text(run.get("mode")) for run in context.session_manager.history)
    modes = dict.fromkeys(["manual", "auto", "chrome-mcp", "agent-browser", *filter(None, saved)])
    for mode in modes:
        if mode.lower() == value.lower():
            return mode
    raise click.BadParameter(f"{value!r} is not one of {', '.join(modes)}.")


def list_runs(
    as_json: bool,
    full: bool,
    limit: int | None,
    mode: str | None,
    model: str | None,
    search: str | None,
) -> None:
    """`rae list`: the runs in history with their folders, as a table or as JSON."""
    from rich.table import Table
    from rich.text import Text

    runs = list(context.session_manager.history)

    if mode:
        runs = [r for r in runs if r.get("mode", "") == mode]
    if model:
        needle = history_search_key(model)
        runs = [r for r in runs if needle in history_search_key(_text(r.get("model")))]
    if search:
        needle = history_search_key(search)
        runs = [r for r in runs if needle in history_search_key(_text(r.get("prompt")))]
    if limit is not None:
        runs = runs[:limit]

    if not runs:
        if as_json:
            click.echo(json.dumps([]))
        elif not context.session_manager.history:
            console.print("No runs found.", style="dim")
        else:
            console.print("No matching runs found.")
        return

    base_dir = _history_base_dir(context.config_manager.get("output_dir"))
    # Only --json shows local_path.
    local_copies = _local_copies() if as_json else {}
    results = [_get_run_details(r, base_dir, local_copies) for r in runs]

    if as_json:
        click.echo(json.dumps(results, indent=2))
        return

    if full:
        table = Table(show_lines=False)
        table.add_column("run_id", style="cyan")
        table.add_column("prompt", max_width=40)
        table.add_column("timestamp")
        table.add_column("model")
        table.add_column("mode")
        table.add_column("sdk")
        table.add_column("cost", justify="right")
        table.add_column("script_dir")
        table.add_column("files", justify="right")
        for r in results:
            prompt = r["prompt"][:40] + ("..." if len(r["prompt"]) > 40 else "")
            cost_str = f"${r['cost']:.2f}" if r["cost"] is not None else ""
            cells = (
                r["run_id"],
                prompt,
                r["timestamp"] or "",
                r["model"] or "",
                r["mode"] or "",
                r["sdk"] or "",
                cost_str,
                r["script_dir"],
                str(r["file_count"]),
            )
            table.add_row(*map(Text, cells))
    else:
        table = Table(show_lines=False)
        table.add_column("run_id", style="cyan")
        table.add_column("prompt", max_width=40)
        table.add_column("timestamp")
        table.add_column("script_dir")
        for r in results:
            prompt = r["prompt"][:40] + ("..." if len(r["prompt"]) > 40 else "")
            table.add_row(*map(Text, (r["run_id"], prompt, r["timestamp"] or "", r["script_dir"])))

    _print_table(table)


def show_run(
    run_id: str | None,
    as_json: bool,
) -> None:
    """`rae show`: one run's details, its files and what it cost, as a table or as JSON."""
    from rich.table import Table
    from rich.text import Text

    def _show_error_payload(message: str, rid: str | None = None) -> dict:
        return {
            "schema_version": AGENT_JSON_SCHEMA_VERSION,
            "status": "error",
            "run_id": rid,
            "error": message,
            "error_kind": _classify_error(message, default="engine_failure"),
        }

    if run_id:
        run = context.session_manager.get_run(run_id)
    elif context.session_manager.history:
        run = context.session_manager.history[0]
    else:
        if as_json:
            click.echo(json.dumps(_show_error_payload("no runs found")))
            sys.exit(1)
        console.print("No runs found.", style="dim")
        return

    if run is None:
        if as_json:
            click.echo(json.dumps(_show_error_payload("run not found", run_id)))
            sys.exit(1)
        console.print(f"Run not found: {escape(run_id or '')}")
        return

    base_dir = _history_base_dir(context.config_manager.get("output_dir"))
    details = _get_run_details(run, base_dir)
    rid = details["run_id"]

    # Extra fields
    details["url"] = run.get("url")

    # Each SDK names its cache counts differently; the keys of show --json stay Claude's.
    usage = _normalize_usage(run.get("usage"))
    details["input_tokens"] = usage.get("input_tokens", 0)
    details["output_tokens"] = usage.get("output_tokens", 0)
    details["cache_creation_input_tokens"] = usage.get("cache_write_tokens", 0)
    details["cache_read_input_tokens"] = usage.get("cache_read_tokens", 0)

    # Artifact paths with existence
    paths = run.get("paths")
    recorded_har = paths.get("har_dir") if isinstance(paths, dict) else None
    if not isinstance(recorded_har, str):
        recorded_har = None
    har_dir = _run_dir(Path(recorded_har) if recorded_har else None, base_dir / "har" / rid)
    saved_output = run_output_dir(run)
    run_base = _history_base_dir(saved_output, base_dir) if saved_output else base_dir
    messages_path = _run_dir(get_messages_path(rid, str(run_base)), get_messages_path(rid, str(base_dir)))
    script_dir = Path(details["script_dir"])

    details["har_dir"] = str(har_dir)
    details["har_dir_exists"] = os.path.exists(har_dir)
    details["messages_path"] = str(messages_path)
    details["messages_path_exists"] = os.path.exists(messages_path)
    details["script_dir_exists"] = os.path.isdir(script_dir)

    # HAR entry count
    har_entries = None
    if details["har_dir_exists"]:
        recording = har_dir / "recording.har"
        if os.path.exists(recording):
            try:
                har_data = json.loads(recording.read_text(encoding="utf-8-sig"))
                log = har_data.get("log") if isinstance(har_data, dict) else None
                entries = log.get("entries") if isinstance(log, dict) else None
                if isinstance(entries, list):
                    har_entries = len(entries)
            except Exception:
                pass
    details["har_entries"] = har_entries

    if as_json:
        details["schema_version"] = AGENT_JSON_SCHEMA_VERSION
        details["status"] = "ok"
        details["error"] = None
        details["error_kind"] = None
        click.echo(json.dumps(details, indent=2))
        return

    # Rich table output
    table = Table(show_header=False, show_lines=True)
    table.add_column(style="bold cyan")
    table.add_column()

    def _path_val(path_str: str, exists: bool) -> Text:
        t = Text(path_str + " ")
        t.append("✓" if exists else "✗", style="green" if exists else "red")
        return t

    rows: list[tuple[str, Text | str | None]] = [
        ("prompt", details["prompt"]),
        ("timestamp", details["timestamp"]),
        ("model", details["model"]),
        ("mode", details["mode"]),
        ("sdk", details["sdk"]),
        ("url", details.get("url")),
        ("cost", f"${details['cost']:.2f}" if details["cost"] is not None else None),
        ("input_tokens", str(details["input_tokens"])),
        ("output_tokens", str(details["output_tokens"])),
        ("cache_creation", str(details["cache_creation_input_tokens"])),
        ("cache_read", str(details["cache_read_input_tokens"])),
        ("har_dir", _path_val(details["har_dir"], details["har_dir_exists"])),
        ("har_entries", str(har_entries) if har_entries is not None else None),
        ("script_dir", _path_val(details["script_dir"], details["script_dir_exists"])),
    ]

    files = details["files"]
    if files:
        rows.append(("files", ", ".join(files) + f" ({len(files)})"))

    rows.append(("local_path", details.get("local_path")))
    rows.append(("messages", _path_val(details["messages_path"], details["messages_path_exists"])))

    for key, val in rows:
        if val is None or val == "":
            continue
        table.add_row(key, val if isinstance(val, Text) else Text(str(val)))

    console.print(f"\nRun {rid}")
    _print_table(table)
