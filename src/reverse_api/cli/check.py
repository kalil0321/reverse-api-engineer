"""`rae check`: a generated client run again, and its answer compared with the last good one."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape

from ..checks.health import broken_since, is_shape, items_of, news_since, shape_of, why_it_failed
from ..checks.report import names_a_secret_header
from ..checks.secrets import text_holds_secret, without_secrets
from ..output.payload import AGENT_JSON_SCHEMA_VERSION, _quiet_consoles_for_json, _write_json_stdout
from ..paths import get_base_output_dir
from ..runs import context
from ..runs.engineering import has_capture
from .run import _run_script_machine_payload

console = Console()

_SAID = {
    "ok": "[green]ok[/green]",
    "changed": "[yellow]changed[/yellow]",
    "blocked": "[red]blocked[/red]",
    "unreachable": "[red]unreachable[/red]",
    "failed": "[red]failed[/red]",
}

_NO_JSON = "the client ran to its end but did not print JSON, so there is nothing to compare."
_ASK_FOR_JSON = ' To change that: reverse-api-engineer engineer {run_id} -p "print the result as JSON on stdout, and nothing else"'
_ASK_AGAIN = " This run kept no recording to rewrite the client from: a new `agent` run writes one that prints JSON."


class Memory:
    """The last good answer of a client to one set of arguments, in a file of its own; the arguments themselves are not kept."""

    def __init__(self, run_id: str, script: str, args: tuple[str, ...]) -> None:
        key = hashlib.sha256(json.dumps([Path(script).name, *args]).encode()).hexdigest()[:16]
        self.path = get_base_output_dir(context.config_manager.get("output_dir")) / "checks" / run_id / f"{key}.json"

    def last(self) -> dict[str, Any] | None:
        try:
            entry = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return entry if isinstance(entry, dict) and isinstance(entry.get("at"), str) and is_shape(entry.get("shape")) else None

    def keep(self, shape: dict[str, Any], at: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        staged = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        staged.write_text(json.dumps({"at": at, "shape": shape}), encoding="utf-8")
        os.replace(staged, self.path)


def _last_line(text: str, script: str) -> str:
    """Why the client stopped, in its own words, without the credentials they may hold."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    folder = Path(script).parent
    said = re.sub(r"(https?://[^\s?'\"]+)\?[^\s'\"]+", r"\1?...", without_secrets(lines[-1], folder))
    if names_a_secret_header(said) or text_holds_secret(said, folder):
        return "the client's last words hold a credential, so they are not shown"
    return said[:300]


def _judge(ran: dict[str, Any], args: tuple[str, ...], accept: bool) -> dict[str, Any]:
    at = datetime.now(UTC).isoformat(timespec="seconds")
    result: dict[str, Any] = {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "failed",
        "run_id": ran["run_id"],
        "script_path": ran["script_path"],
        "checked_at": at,
        "compared_with": None,
        "count": None,
        "previous_count": None,
        "added": None,
        "removed": None,
        "new_items": [],
        "findings": [],
        "error": None,
        "error_kind": None,
    }
    if ran["returncode"] is None:  # the client was never started
        return {**result, "error": ran["error"], "error_kind": ran["error_kind"]}
    if ran["returncode"] != 0:
        said = f"{ran['stdout'] or ''}\n{ran['stderr'] or ''}"
        error = _last_line(said, ran["script_path"]) or ran["error"]
        return {**result, "status": why_it_failed(said), "error": error, "error_kind": ran["error_kind"]}
    memory = Memory(ran["run_id"], ran["script_path"], args)
    last = memory.last()
    output = ran["stdout"] or ""
    try:
        items, listed_in = items_of(output, last["shape"] if last else None)
    except ValueError as e:
        error = _last_line(str(e), ran["script_path"])
        return {**result, "status": why_it_failed(output), "error": error, "error_kind": "unknown"}
    if accept and not items:  # the list may have moved to another key
        found, key = items_of(output)
        if found and isinstance(found[0], dict):
            items, listed_in = found, key
    if items is None:
        run = context.session_manager.get_run(ran["run_id"])
        way_out = _ASK_FOR_JSON.format(run_id=ran["run_id"]) if run and has_capture(run) else _ASK_AGAIN
        return {**result, "error": _NO_JSON + way_out, "error_kind": "misuse"}
    shape = shape_of(items, listed_in)
    result["count"] = shape["count"]
    if last is None:
        if not items:
            return {**result, "error": "the client returned no items, and there is no earlier check to compare with"}
        memory.keep(shape, at)
        return {**result, "status": "ok"}
    findings = broken_since(last["shape"], shape)
    if accept or not findings:
        memory.keep(shape, at)
    return {
        **result,
        **news_since(last["shape"], shape, items),
        "status": "changed" if findings and not accept else "ok",
        "compared_with": last["at"],
        "previous_count": last["shape"]["count"],
        "findings": findings,
    }


def _show(result: dict[str, Any]) -> None:
    line = f"{_SAID[result['status']]}  {escape(result['run_id'] or '')}"
    if result["count"] is not None:
        line += f"  {result['count']} items"
    if result["added"] is not None:
        line += f", {result['added']} new, {result['removed']} gone since {result['compared_with']}"
    elif result["previous_count"] is not None and result["count"] < result["previous_count"]:
        if not any(f["code"] in ("no_items", "fewer_items") for f in result["findings"]):
            line += f", down from {result['previous_count']}"
    elif result["status"] == "ok" and result["compared_with"] is None:
        line += ", kept as the answer to compare the next check with"
    console.print(line, highlight=False)
    for finding in result["findings"]:
        console.print(f"  {escape(finding['message'])}", highlight=False)
    if result["error"]:
        console.print(f"  {escape(result['error'])}", highlight=False)
    if result["status"] == "changed":
        console.print("  [dim]If the site is right, run the same command with --accept.[/dim]")


def check(identifier: str, script_args: tuple[str, ...], file_name: str | None, accept: bool, as_json: bool) -> None:
    with _quiet_consoles_for_json() as real_stdout:
        ran = _run_script_machine_payload(
            identifier=identifier,
            script_args=script_args,
            file_name=file_name,
            prefer_recorded=True,
            list_scripts=False,
            auto_install=False,
            emit_event=lambda event, **fields: None,
        )
        result = _judge(ran, script_args, accept)
        if as_json:
            _write_json_stdout(real_stdout, result, json_stream=False)
    if not as_json:
        _show(result)
    if result["status"] == "ok":
        return
    raise SystemExit(2 if result["error_kind"] in ("misuse", "config_invalid") else 1)
