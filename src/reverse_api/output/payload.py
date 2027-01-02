"""The CLI's machine output: the --json payloads and --json-stream events, and the error kinds they report."""

from __future__ import annotations

import json
import math
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, Protocol, TextIO

from rich.console import Console

from ..checks.report import names_a_secret_header
from ..checks.secrets import format_findings, scan_output_dir
from ..paths import get_har_dir
from ..privacy.unresolved import stand_in_error


class CliEventEmitter(Protocol):
    def __call__(self, event: str, **fields: Any) -> None: ...


# Schema version for --json outputs. Wrappers can query it via
# `reverse-api-engineer --json-schema-version`.
AGENT_JSON_SCHEMA_VERSION = 1


# Map of stable usage keys → SDK-specific candidates (first match wins).
# Lets `agent --json` and `engineer --json` emit a stable cost/token shape
# regardless of which SDK (Claude / OpenCode / Copilot) ran underneath.
_STABLE_USAGE_KEYS: dict[str, tuple[str, ...]] = {
    "input_tokens": ("input_tokens",),
    "output_tokens": ("output_tokens",),
    "cache_read_tokens": ("cache_read_input_tokens", "cache_read_tokens"),
    "cache_write_tokens": ("cache_creation_input_tokens", "cache_write_tokens", "cache_creation_tokens"),
    "total_cost_usd": ("estimated_cost_usd", "total_cost_usd", "total_cost"),
}


def _normalize_usage(raw: dict | None) -> dict:
    """Return a stable subset of usage fields, keeping the SDK-native dict under .raw.

    Wrappers can rely on the top-level keys; per-SDK extras stay under raw.
    """
    if not raw or not isinstance(raw, dict):
        return {}
    # JSON has no representation for NaN or infinity. Treat invalid counters as absent,
    # so a later valid alias can still supply the number.
    raw = {key: value for key, value in raw.items() if not isinstance(value, float) or math.isfinite(value)}
    out: dict = {}
    for stable_key, candidates in _STABLE_USAGE_KEYS.items():
        for c in candidates:
            if c in raw:
                out[stable_key] = raw[c]
                break
    out["raw"] = raw
    return out


# Machine-readable error categories. Wrappers can react differently to each
# without pattern-matching on the human-readable `error` string.
ERROR_KINDS = (
    "misuse",            # user input invalid / missing required arg
    "config_invalid",    # config file or env var malformed
    "permission_denied", # filesystem / API perm denied
    "network",           # DNS / TCP / TLS / timeout
    "engine_failure",    # SDK or capture engine crashed mid-run
    "budget_exceeded",   # stopped by --max-cost or --max-total-cost
    "secret_in_output",  # generated output contains a suspected hardcoded secret
    "interrupted",       # KeyboardInterrupt / SIGINT
    "unknown",           # default fallback
)


def _format_error_message(error: str | BaseException | None) -> str | None:
    """Render an exception or string into a human-readable error message.

    KeyboardInterrupt has no useful str() — we return the conventional
    "interrupted" so downstream wrappers can match on a stable message.
    Empty exception messages fall back to the class name.
    """
    if error is None:
        return None
    if isinstance(error, KeyboardInterrupt):
        return "interrupted"
    if isinstance(error, BaseException):
        return str(error) or type(error).__name__
    return error


def _classify_error(error: str | BaseException | None, *, default: str = "unknown") -> str | None:
    """Map an Exception or human error message to one of the ERROR_KINDS.

    Callers may pass a stronger hint by setting `default` (e.g. `misuse` from
    a CLI argument check, before any exception).
    """
    if error is None:
        return None
    if isinstance(error, BaseException):
        if isinstance(error, KeyboardInterrupt):
            return "interrupted"
        if isinstance(error, PermissionError):
            return "permission_denied"
        if isinstance(error, (ConnectionError, TimeoutError)):
            return "network"
        from ..isolation.policy import IsolationError

        if isinstance(error, IsolationError):
            return "config_invalid"
        msg = str(error)
    else:
        msg = error
    low = msg.lower()
    if "permission denied" in low or "errno 13" in low or "[winerror 5]" in low:
        return "permission_denied"
    if "interrupted" in low:
        return "interrupted"
    if "is required" in low or "missing required" in low or "no such option" in low or "in non-interactive" in low:
        return "misuse"
    if any(kw in low for kw in ("connection refused", "timeout", "timed out", "dns", "network", "unreachable", "ssl")):
        return "network"
    if "not found" in low or "no run" in low or "produced no run" in low or "produced no result" in low:
        return "engine_failure"
    return default


@contextmanager
def _quiet_consoles_for_json() -> Iterator[TextIO]:
    """Reserve stdout for the final JSON payload; route Rich output to stderr.

    Yields the original stdout file object so the caller can write JSON to it
    after the wrapped block exits cleanly. Rich Console.file is a property that
    lazily resolves to sys.stdout, so we save/restore the underlying _file slot
    rather than the resolved file object.
    """
    real_stdout = sys.stdout
    redirected_consoles: list[tuple[Console, IO[str] | None]] = []
    sys.stdout = sys.stderr
    for mod_name, mod in list(sys.modules.items()):
        if not mod_name.startswith("reverse_api") or mod is None:
            continue
        candidate = getattr(mod, "console", None)
        if isinstance(candidate, Console):
            redirected_consoles.append((candidate, candidate._file))
            candidate.file = sys.stderr
    try:
        yield real_stdout
    finally:
        sys.stdout = real_stdout
        for c, original_inner in redirected_consoles:
            c._file = original_inner


def _write_json_line(stream: TextIO, line: str) -> None:
    stream.write(line + "\n")
    stream.flush()


def _write_json_stdout(real_stdout: TextIO, payload: dict, *, json_stream: bool) -> None:
    """Write final CLI JSON payload (single doc or NDJSON terminal event)."""
    out = {"event": "result", **payload} if json_stream else payload
    real_stdout.write(json.dumps(out) + "\n")
    real_stdout.flush()


def client_error(message: str, report: dict | None) -> str:
    reason = (report or {}).get("reason")
    if reason and not names_a_secret_header(reason):  # a cookie could be too short to be masked
        return f"{message}: {reason}"
    return message


def _missing_client_error(result: dict) -> str | None:
    """Whether the run finished without a usable client."""
    if error := stand_in_error(result.get("warnings") or []):
        return error
    script_path = result.get("script_path")
    if script_path and not Path(script_path).is_file():
        return client_error(f"the agent finished without writing a client at {script_path}", result.get("report"))
    return None


def _secret_in_output_error(result: dict) -> str | None:
    """Fail when generated files next to the client contain hardcoded secrets."""
    script_path = result.get("script_path")
    if not script_path:
        return None
    try:
        findings = scan_output_dir(script_path)
    except Exception as e:
        # An exception's text can quote what it was parsing, a secret included.
        return f"could not scan {script_path} for hardcoded secrets ({type(e).__name__})"
    return format_findings(findings) if findings else None


def _build_agent_payload(
    result: dict | None,
    *,
    prompt: str | None,
    url: str | None,
    output_dir: str | None = None,
    error: str | BaseException | None = None,
    error_kind_hint: str = "unknown",
) -> dict:
    """Normalize an agent capture result into a stable JSON shape.

    `output_dir` must match the value passed to the underlying capture so the
    HAR path is resolved against the user's chosen run root, not the default.
    """
    result = result or {}
    run_id = result.get("run_id")
    inner_error = result.get("error")
    final_error_obj = error if error is not None else inner_error
    if final_error_obj is None and not run_id:
        final_error_obj = "agent capture produced no run"
    error_kind_override: str | None = None
    if final_error_obj is None and (missing := _missing_client_error(result)):
        final_error_obj, error_kind_override = missing, "engine_failure"  # the agent's words do not choose it
    if final_error_obj is None and (secret_err := _secret_in_output_error(result)):
        final_error_obj, error_kind_override = secret_err, "secret_in_output"
    error_str = _format_error_message(final_error_obj)
    error_kind = error_kind_override or (_classify_error(final_error_obj, default=error_kind_hint) if final_error_obj else None)
    if error is None and inner_error is not None and result.get("error_kind"):
        error_kind = result["error_kind"]
    har_path = None
    if run_id:
        candidate = get_har_dir(run_id, output_dir) / "recording.har"
        har_path = str(candidate) if candidate.exists() else None
    return {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if error_str else "ok",
        "run_id": run_id,
        "prompt": prompt,
        "url": url,
        "mode": result.get("mode"),
        "har_path": har_path,
        "script_path": result.get("script_path"),
        "report": result.get("report"),
        "browser": result.get("browser"),
        "warnings": result.get("warnings") or [],
        "usage": _normalize_usage(result.get("usage")),
        "error": error_str,
        "error_kind": error_kind,
    }


def _build_engineer_payload(
    result: dict | None,
    *,
    run_id: str,
    prompt: str | None,
    fresh: bool,
    error: str | BaseException | None = None,
    error_kind_hint: str = "unknown",
) -> dict:
    """Normalize an engineer-mode result into a stable JSON shape.

    Mirrors `_build_agent_payload`'s contract minus the agent-specific fields
    (no `url`, no `mode`, no `har_path`). `prompt` is the value the user passed
    to --prompt (which may have been used as either a full replacement or as
    additional instructions depending on --fresh).
    """
    result = result if isinstance(result, dict) else {}
    inner_error = result.get("error")
    final_error_obj = error if error is not None else inner_error
    if final_error_obj is None and not result:
        final_error_obj = "engineering produced no result"
    error_kind_override: str | None = None
    if final_error_obj is None and (missing := _missing_client_error(result)):
        final_error_obj, error_kind_override = missing, "engine_failure"  # the agent's words do not choose it
    if final_error_obj is None and (secret_err := _secret_in_output_error(result)):
        final_error_obj, error_kind_override = secret_err, "secret_in_output"
    error_str = _format_error_message(final_error_obj)
    error_kind = error_kind_override or (_classify_error(final_error_obj, default=error_kind_hint) if final_error_obj else None)
    if error is None and inner_error is not None and result.get("error_kind"):
        error_kind = result["error_kind"]
    return {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if error_str else "ok",
        "run_id": run_id,
        "prompt": prompt,
        "fresh": fresh,
        "script_path": result.get("script_path"),
        "report": result.get("report"),
        "warnings": result.get("warnings") or [],
        "usage": _normalize_usage(result.get("usage")),
        "error": error_str,
        "error_kind": error_kind,
    }


def _build_run_payload(
    *,
    identifier: str,
    run_id: str | None = None,
    script_path: str | None = None,
    script_args: tuple[str, ...] | list[str] = (),
    returncode: int | None = None,
    stdout: str | None = None,
    stderr: str | None = None,
    scripts: list[Path] | None = None,
    error: str | BaseException | None = None,
    error_kind_hint: str = "unknown",
    error_kind: str | None = None,
) -> dict:
    """Normalize `run --json` output into a stable machine-readable shape. ``error_kind`` is the kind itself, when the
    caller knows it: no wording of the error decides it then."""
    error_str = _format_error_message(error)
    if error_str is None and returncode not in (None, 0):
        error_str = f"script exited with code {returncode}"
    if error_str is None:
        error_kind = None
    elif error_kind is None:
        error_kind = _classify_error(error, default=error_kind_hint)
        # A caller that checked the arguments or the setup knows the kind better than any wording.
        if error is None or error_kind_hint in ("misuse", "config_invalid"):
            error_kind = error_kind_hint
    return {
        "schema_version": AGENT_JSON_SCHEMA_VERSION,
        "status": "error" if error_str else "ok",
        "identifier": identifier,
        "run_id": run_id,
        "script_path": script_path,
        "script_args": list(script_args),
        "returncode": returncode,
        "stdout": stdout,
        "stderr": stderr,
        "scripts": [_script_metadata(p) for p in (scripts or [])],
        "error": error_str,
        "error_kind": error_kind,
    }


def _script_metadata(path: Path) -> dict[str, Any]:
    """A script's entry in a run payload; one deleted while the payload is built keeps its name without stats."""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return {"name": path.name, "path": str(path), "size": None, "modified": None}
    return {"name": path.name, "path": str(path), "size": stat.st_size, "modified": stat.st_mtime}


def _write_json_event(real_stdout: TextIO, payload: dict) -> None:
    real_stdout.write(json.dumps(payload) + "\n")
    real_stdout.flush()
