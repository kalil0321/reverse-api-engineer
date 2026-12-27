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

from ..checks.envelope import Failure
from ..checks.failures import last_words, tells_an_error, wants_arguments, what_it_met, why_it_failed
from ..checks.health import (
    SHAPE_VERSION,
    broken_since,
    failure_in,
    fields_around,
    holds_no_answer,
    is_shape,
    items_of,
    news_since,
    says_nothing,
    shape_of,
    version_of,
)
from ..checks.report import names_a_secret_header
from ..checks.secrets import mask_diagnostic, reads_as_credential, text_holds_secret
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
        except (OSError, ValueError, RecursionError):
            return None
        return entry if isinstance(entry, dict) and isinstance(entry.get("at"), str) and is_shape(entry.get("shape")) else None

    def keep(self, shape: dict[str, Any], at: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        staged = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        staged.write_text(json.dumps({"at": at, "shape": shape}), encoding="utf-8")
        os.replace(staged, self.path)
        from ..runs.ownership import record_outputs

        record_outputs(self.path.parent.name, self.path.parents[2], [self.path], {})


def _said(text: str, script: str, *, from_site: bool = False) -> str:
    """Keep the status of a site error without repeating an arbitrary response body."""
    folder = Path(script).parent
    words = last_words(mask_diagnostic(text, folder))
    if not words:
        return ""
    said = re.sub(r"(https?://[^\s?#'\"]+)[?#][^\s'\"]+", r"\1?...", words)
    if from_site or said.startswith(("{", "[")):
        status = re.search(r"\bHTTP [45]\d\d\b", said)
        if not re.fullmatch(r"HTTP [45]\d\d for https?://[\w.:-]+/[\w./-]*\?\.\.\.", said):
            return status[0] if status else ""
    assigned = re.findall(r"""([\w.-]{1,128})["']?\s*[:=]""", said)
    if names_a_secret_header(said) or any(map(reads_as_credential, assigned)):
        return "the client's last words hold a credential, so they are not shown"
    return "" if text_holds_secret(said, folder) else said[:300]


def _stopped(result: dict[str, Any], ran: dict[str, Any], last: dict[str, Any] | None) -> dict[str, Any]:
    """The result for a client that ended with an error."""
    text = f"{ran['stdout'] or ''}\n{ran['stderr'] or ''}"
    if ran.get("timed_out"):
        said, status = _said(text, ran["script_path"]), why_it_failed(text)
        why = f"{ran['error']}; --timeout gives it longer" + (f". It said: {said}" if said else "")
        return {**result, "error": why, "error_kind": "network" if status == "unreachable" else "engine_failure", "status": status}
    result = {**result, "error": _said(text, ran["script_path"]) or ran["error"], "error_kind": ran["error_kind"], "status": why_it_failed(text)}
    if result["status"] != "failed":
        return result
    if last is None and wants_arguments(text):
        return {**result, "error": f"{result['error']} (the client's own arguments go after --)", "error_kind": "misuse"}
    if met := what_it_met(text):
        result["findings"] = [met]
    return result


def _nothing_came(
    result: dict[str, Any], ran: dict[str, Any], last: dict[str, Any] | None, why: str, failure: Failure | None,
) -> dict[str, Any] | None:
    """The result when the client ended well without an item, and told on the side that the site gave it none."""
    told = [*([failure.words] if failure else []), ran["stderr"] or ""]
    noted = next((words for words in told if why_it_failed(words) != "failed"), told[0])
    status = why_it_failed(noted)
    said = _said(noted, ran["script_path"], from_site=bool(failure and noted == failure.words))
    if status == "failed" and last is not None and result["count"] is not None:
        return None  # compared as any answer
    if failure and failure.explicit:
        return {**result, "status": status, "error": said or why, "error_kind": "unknown"}
    return {**result, "status": status, "error": f"{why}; it said: {said}" if said else why}


def _takes_json(script: Path) -> bool:
    try:
        return re.search(r"""["']--json["']""", script.read_text(encoding="utf-8", errors="replace")) is not None
    except OSError:
        return False


def _no_json(ran: dict[str, Any], args: tuple[str, ...]) -> str:
    """Says that the client printed no JSON, and what would make it."""
    if "--json" not in args and _takes_json(Path(ran["script_path"])):
        return f"{_NO_JSON} It has a --json option: reverse-api-engineer check {ran['run_id']} -- --json"
    run = context.session_manager.get_run(ran["run_id"])
    return _NO_JSON + (_ASK_FOR_JSON.format(run_id=ran["run_id"]) if run and has_capture(run) else _ASK_AGAIN)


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
    memory = Memory(ran["run_id"], ran["script_path"], args)
    last = memory.last()
    if last is not None:
        result["compared_with"] = last["at"]
        result["previous_count"] = last["shape"]["count"]
    if ran["returncode"] != 0:
        return _stopped(result, ran, last)
    printed = ran["stdout"] or ""
    failure, noted = failure_in(printed), ran["stderr"] or ""
    if failure and (failure.explicit or not (accept or last)):
        why = "the client answered with an error" if failure.explicit else "this reads like an error: if it is the answer, add --accept"
        return _nothing_came(result, ran, last, why, failure) or result
    items, listed_in = items_of(printed, last["shape"] if last else None)
    if accept and not items:  # the list may have moved to another key
        found, key = items_of(printed)
        if found and isinstance(found[0], dict):
            items, listed_in = found, key
    if items is None:
        result["error_kind"] = "misuse" if last is None else "engine_failure"
        return _nothing_came(result, ran, last, _no_json(ran, args), failure) or result
    shape = shape_of(items, listed_in, fields_around(printed) if listed_in else ())
    result["count"] = shape["count"]
    troubled, refused = tells_an_error(noted), why_it_failed(noted) != "failed"
    nothing_in_it = not items or says_nothing(shape) or (refused and (failure is not None or holds_no_answer(printed)))
    if nothing_in_it and (troubled or not accept):  # only a real empty answer can be accepted
        why = "every field of every item is empty" if items and says_nothing(shape) else "the client returned no items"
        if accept:
            why += " after an error, which --accept does not take"
        elif not last and not items:
            why += ", and no earlier check says it ever did: if the site has none, add --accept"
        if nothing := _nothing_came(result, ran, None if accept else last, why, failure):
            return nothing
    now = shape
    if last and (version := version_of(last["shape"])) < SHAPE_VERSION:  # compared as it was kept, then kept as answers are now
        now = shape_of(items, listed_in, fields_around(printed) if listed_in else (), version=version)
        found, key = items_of(printed)
        if listed_in is None and found:
            shape = shape_of(found, key, fields_around(printed) if key else ())
    findings = broken_since(last["shape"], now) if last else []
    if failure and findings and not accept and (nothing := _nothing_came(result, ran, last, "the client answered with an error", failure)):
        return nothing
    if last:
        result |= news_since(last["shape"], now, items)
    if accept or not findings:
        try:
            memory.keep(shape, at)
        except OSError as error:
            why = f"this answer could not be kept for the next check: {error.strerror or error} ({memory.path})"
            result |= {"error": why, "error_kind": "permission_denied"}
            if accept:  # what was asked for was not done
                return {**result, "findings": findings}
    return {**result, "status": "changed" if findings and not accept else "ok", "findings": findings}


def _show(result: dict[str, Any]) -> None:
    line = f"{_SAID[result['status']]}  {escape(result['run_id'] or '')}"
    if result["count"] is not None:
        line += f"  {result['count']} item{'' if result['count'] == 1 else 's'}"
    if result["added"] is not None:
        line += f", {result['added']} new, {result['removed']} gone since {result['compared_with']}"
    elif result["count"] is not None and result["previous_count"] is not None and result["count"] < result["previous_count"]:
        if not any(f["code"] in ("no_items", "fewer_items") for f in result["findings"]):
            line += f", down from {result['previous_count']}"
    elif result["status"] == "ok" and result["compared_with"] is None and not result["error"]:
        line += ", kept as the answer to compare the next check with"
    console.print(line, highlight=False)
    for finding in result["findings"]:
        console.print(f"  {escape(finding['message'])}", highlight=False)
    if result["error"]:
        console.print(f"  {escape(result['error'])}", highlight=False)
    if result["status"] == "changed":
        console.print("  [dim]If the site is right, run the same command with --accept.[/dim]")
    elif result["compared_with"] and result["status"] != "ok":
        console.print(f"  [dim]It last answered well on {escape(result['compared_with'])}[/dim]", highlight=False)


def check(identifier: str, script_args: tuple[str, ...], file_name: str | None, accept: bool, as_json: bool, seconds: float) -> None:
    with _quiet_consoles_for_json() as real_stdout:
        ran = _run_script_machine_payload(
            identifier=identifier,
            script_args=script_args,
            file_name=file_name,
            prefer_recorded=True,
            list_scripts=False,
            auto_install=False,
            emit_event=lambda event, **fields: None,
            seconds=seconds,
        )
        result = _judge(ran, script_args, accept)
        if as_json:
            _write_json_stdout(real_stdout, result, json_stream=False)
    if not as_json:
        _show(result)
    if result["status"] == "ok":
        return
    raise SystemExit(2 if result["error_kind"] in ("misuse", "config_invalid") else 1)
