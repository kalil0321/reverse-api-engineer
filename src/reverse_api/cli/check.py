"""`rae check`: a generated client run again, and its answer compared with the last good one."""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.markup import escape

from ..checks import health
from ..checks.envelope import Failure
from ..checks.failures import last_words, tells_an_error, wants_arguments, what_it_met, why_it_failed
from ..checks.report import names_a_secret_header
from ..checks.secrets import check_masker, reads_as_credential, text_holds_secret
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
        self.folder = Path(script).parent if script else None
        self.mask = check_masker(self.folder)
        key = hashlib.sha256(json.dumps([Path(script).name, *args]).encode()).hexdigest()[:16]
        self.path = get_base_output_dir(context.config_manager.get("output_dir")) / "checks" / run_id / f"{key}.json"

    def clean(self, value: Any, *, error: bool = False, from_site: bool = False) -> Any:
        """Clean client data before displaying it or keeping it for another check."""
        if isinstance(value, list):
            return [self.clean(item) for item in value]
        if isinstance(value, dict):
            return {self.clean(k): "***" if reads_as_credential(k) else self.clean(v) for k, v in value.items()}
        if self.mask is None:
            return "" if error else "***"
        if not error:
            shown = self.mask(str(value))
            return value if shown == str(value) else shown
        origin = re.sub(r"""(?i)(https?://)(?:[^/\s?#]*@)?([\w.\[\]:-]+)[^\s'"]*""", r"\1\2", value)
        said = last_words(self.mask(origin))
        if from_site or said.startswith(("{", "[")):
            status = re.search(r"\bHTTP [45]\d\d\b", said)
            if not re.fullmatch(r"HTTP [45]\d\d for https?://[\w.\[\]:-]+", said):
                return status[0] if status else ""
        assigned = re.findall(r"""([\w.-]{1,128})["']?\s*[:=]""", said)
        if names_a_secret_header(said) or any(map(reads_as_credential, assigned)):
            return "the client's last words hold a credential, so they are not shown"
        return "" if self.folder and text_holds_secret(said, self.folder) else said[:300]

    def last(self) -> dict[str, Any] | None:
        try:
            entry = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return None
        return entry if isinstance(entry, dict) and isinstance(entry.get("at"), str) and health.is_shape(entry.get("shape")) else None

    def keep(self, shape: dict[str, Any], at: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        staged = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        staged.write_text(json.dumps({"at": at, "shape": shape}), encoding="utf-8")
        os.replace(staged, self.path)


def _stopped(result: dict[str, Any], ran: dict[str, Any], memory: Memory) -> dict[str, Any]:
    """The result for a client that ended with an error."""
    text = f"{ran['stdout'] or ''}\n{ran['stderr'] or ''}"
    said, status = memory.clean(text, error=True), why_it_failed(text)
    if ran.get("timed_out"):
        why = f"{ran['error']}; --timeout gives it longer" + (f". It said: {said}" if said else "")
        return {**result, "error": why, "error_kind": "network" if status == "unreachable" else "engine_failure", "status": status}
    error = said or memory.clean(ran["error"], error=True) or f"script exited with code {ran['returncode']}"
    result.update(error=error, error_kind=ran["error_kind"], status=status)
    if status != "failed":
        return result
    if result["compared_with"] is None and wants_arguments(text):
        return {**result, "error": f"{result['error']} (the client's own arguments go after --)", "error_kind": "misuse"}
    if met := what_it_met(text):
        result["findings"] = [met]
    return result


def _nothing_came(result: dict[str, Any], memory: Memory, noted: str, why: str, failure: Failure | None) -> dict[str, Any]:
    from_site = failure is not None and (why_it_failed(failure.words) != "failed" or why_it_failed(noted) == "failed")
    if failure and from_site:
        noted = failure.words
    said = memory.clean(noted, error=True, from_site=from_site)
    result["status"] = why_it_failed(noted)
    if failure and failure.explicit:
        return {**result, "error": said or why, "error_kind": "unknown"}
    return {**result, "error": f"{why}; it said: {said}" if said else why}


def _no_json(ran: dict[str, Any], args: tuple[str, ...]) -> str:
    with suppress(OSError):
        script = Path(ran["script_path"]).read_text(encoding="utf-8", errors="replace")
        if "--json" not in args and re.search(r"""["']--json["']""", script):
            return f"{_NO_JSON} It has a --json option: reverse-api-engineer check {ran['run_id']} -- --json"
    run = context.session_manager.get_run(ran["run_id"])
    return _NO_JSON + (_ASK_FOR_JSON.format(run_id=ran["run_id"]) if run and has_capture(run) else _ASK_AGAIN)


def _judge(ran: dict[str, Any], args: tuple[str, ...], accept: bool) -> dict[str, Any]:
    at = datetime.now(UTC).isoformat(timespec="seconds")
    script = ran["script_path"]
    source = script or next((item["path"] for item in ran.get("scripts", [])), "")
    memory = Memory(ran["run_id"] or "", source, args)
    clean = memory.clean
    result: dict[str, Any] = {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "failed",
        "run_id": clean(ran["run_id"]),
        "script_path": clean(script) if script else None,
        "checked_at": at,
        "new_items": [],
        "findings": [],
        **dict.fromkeys(("compared_with", "count", "previous_count", "added", "removed", "error", "error_kind")),
    }
    if ran["returncode"] is None:
        return {**result, "error": clean(ran["error"], error=True) or "client setup failed", "error_kind": ran["error_kind"]}
    last = memory.last()
    before = last["shape"] if last else None
    if last:
        result.update(compared_with=clean(last["at"]), previous_count=last["shape"]["count"])
    if ran["returncode"] != 0:
        return _stopped(result, ran, memory)
    printed, noted = ran["stdout"] or "", ran["stderr"] or ""
    failure = health.failure_in(printed)
    if failure and (failure.explicit or not (accept or last)):
        why = "the client answered with an error" if failure.explicit else "this reads like an error: if it is the answer, add --accept"
        return _nothing_came(result, memory, noted, why, failure)
    items, listed_in = health.items_of(printed, before, clean)
    if accept and not items:
        found, key = health.items_of(printed)
        if found and isinstance(found[0], dict):
            items, listed_in = found, key
    if items is None:
        result["error_kind"] = "misuse"
        return _nothing_came(result, memory, noted, clean(_no_json(ran, args)), failure)
    around = health.fields_around(printed) if listed_in else ()
    shape = health.shape_of(items, listed_in, around)
    result["count"] = shape["count"]
    troubled = tells_an_error(noted)
    empty = not items or health.says_nothing(shape) or (troubled and (failure or health.holds_no_answer(printed)))
    if empty and (troubled or failure or not (accept or last)):
        why = "every field of every item is empty" if items and health.says_nothing(shape) else "the client returned no items"
        if accept:
            why += " after an error, which --accept does not take"
        elif not last and not items:
            why += ", and no earlier check says it ever did: if the site has none, add --accept"
        return _nothing_came(result, memory, noted, why, failure)
    now = shape
    if before and (version := health.version_of(before)) < health.SHAPE_VERSION:
        now = health.shape_of(items, listed_in, around, version=version)
        health.clean_names(now, clean)
        found, key = health.items_of(printed)
        if listed_in is None and found:
            shape = health.shape_of(found, key, health.fields_around(printed) if key else ())
    health.clean_names(shape, clean)
    if before:
        health.clean_names(before, clean)
    findings = health.broken_since(before, now) if before else []
    if failure and findings and not accept and why_it_failed(failure.words) != "failed":
        return _nothing_came(result, memory, noted, "the client answered with an error", failure)
    if before:
        result.update(health.news_since(before, now, items))
        result["new_items"] = clean(result["new_items"])
    for finding in findings:
        finding["message"] = clean(finding["message"])
    result["findings"] = findings
    if findings and not accept:
        return {**result, "status": "changed"}
    try:
        memory.keep(shape, at)
    except OSError as error:
        why = f"this answer could not be kept for the next check: {error.strerror or error} ({memory.path})"
        return {**result, "error": clean(why, error=True) or "could not save the comparison", "error_kind": "permission_denied"}
    return {**result, "status": "ok"}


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
            identifier=identifier, script_args=script_args, file_name=file_name, prefer_recorded=True,
            list_scripts=False, auto_install=False, emit_event=lambda event, **fields: None, seconds=seconds,
        )
        result = _judge(ran, script_args, accept)
        if as_json:
            _write_json_stdout(real_stdout, result, json_stream=False)
    if not as_json:
        _show(result)
    if result["status"] != "ok":
        raise SystemExit(2 if result["error_kind"] in ("misuse", "config_invalid") else 1)
