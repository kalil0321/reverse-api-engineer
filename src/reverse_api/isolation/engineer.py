"""`engineer --isolated`: a client written by a local Ollama model from the structure of a run's traffic.

There is no agent and there are no tools. rae reads the HAR itself and reduces it with `traffic.observe`. It sends
that and the goal to a model on this machine in one request, and checks the files the model answers with before it
writes them. Nothing is run, and nothing is copied to ./scripts. The prompt, the observations and the answer stay in
memory, and the run's history is left as it was.

The client goes to an ``isolated`` folder of the run's scripts folder. A marker beside it identifies the folder
rae can replace on the next run.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx2 as httpx
from rich.console import Console
from rich.markup import escape

from .. import prompts
from ..checks.secrets import _is_link, format_findings, reads_as_credential, scan_output_dir
from ..engines.ollama.retry import attempts_suffix, request_with_retry, retry_suffix
from ..engines.ollama.runtime import ollama_base_url
from ..engines.opencode.client import HTTP_RETRY_ATTEMPTS, is_transient_http_status, retry_backoff_delay
from ..paths import _validate_path_component, get_base_output_dir
from ..runs import context
from ..runs.clients import OUTPUT_LANGUAGE_EXTENSIONS
from . import traffic
from .policy import IsolationError, Policy, is_cloud_model, local_endpoint

console = Console()

FOLDER = "isolated"
MAX_HAR_BYTES = 256 * 1024 * 1024
MAX_FILES = 6
MAX_FILE_CHARS = 200_000
MIN_CONTEXT = 16_384
ANSWER_TOKENS = 12_000
_transport: httpx.BaseTransport | None = None
"""For the tests: an in-memory Ollama."""

_LANGUAGE_NAMES = {
    "python": "Python",
    "javascript": "JavaScript",
    "typescript": "TypeScript",
    "go": "Go",
    "java": "Java",
    "csharp": "C#",
    "php": "PHP",
    "ruby": "Ruby",
    "c": "C",
    "powershell": "PowerShell",
}
_DEPENDENCY_FILES = {
    "python": "requirements.txt",
    "javascript": "package.json",
    "typescript": "package.json",
    "go": "go.mod",
    "php": "composer.json",
    "ruby": "Gemfile",
}
_ENV_READ = re.compile(
    r"""(?:\b(?:getenv|lookupenv|getenvironmentvariable|environ\.get|env\.fetch)\s*\(\s*["']"""
    r"""|\b(?:environ|env|_env)\s*\[\s*["']|\bprocess\.env\.|\$env:)([a-z_]\w*)""",
    re.IGNORECASE,
)
_ANSWER = {
    "type": "object",
    "properties": {
        "files": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"name": {"type": "string"}, "content": {"type": "string"}},
                "required": ["name", "content"],
            },
        },
        "summary": {"type": "string"},
    },
    "required": ["files"],
}


class Refused(Exception):
    """A step the isolated run cannot take, said for the user. ``kind`` is the JSON error kind."""

    def __init__(self, message: str, kind: str = "engine_failure") -> None:
        super().__init__(message)
        self.kind = kind


def _client(base_url: str) -> httpx.Client:
    # No proxy from the environment: the request goes to this machine and nowhere else.
    return httpx.Client(base_url=base_url, timeout=httpx.Timeout(10.0, read=900.0), trust_env=False, follow_redirects=False, transport=_transport)


def _remote(info: object) -> bool:
    return isinstance(info, dict) and any(str(k).startswith("remote") and v for k, v in info.items())


def _model_name(name: object) -> str:
    """A model reference as Ollama resolves it: an untagged name is its ``latest`` tag."""
    text = str(name or "").strip().lower()
    last = text.rsplit("/", 1)[-1]
    return text if ":" in last else f"{text}:latest"


def _cloud() -> Refused:
    return Refused("the model is an Ollama cloud model, which runs off this machine", "config_invalid")


def _check_model(client: httpx.Client, model: str) -> int | None:
    """That ``model`` is stored on this machine, not one of Ollama's cloud models; its context length if it says."""
    if is_cloud_model(model):
        raise _cloud()
    try:
        tags = request_with_retry(lambda: client.get("/api/tags"))
        tags.raise_for_status()
        listed = tags.json().get("models")
    except httpx.HTTPStatusError as e:
        raise Refused(f"Ollama refused the request (HTTP {e.response.status_code}){attempts_suffix(e.response)}", "network") from e
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        raise Refused(
            f"Ollama does not answer on this machine ({type(e).__name__}): start it with `OLLAMA_NO_CLOUD=1 ollama serve`", "network"
        ) from e
    wanted = _model_name(model)
    entry = (
        next(
            (m for m in listed if isinstance(m, dict) and wanted in (_model_name(m.get("name")), _model_name(m.get("model")))),
            None,
        )
        if isinstance(listed, list)
        else None
    )
    if entry is None:
        raise Refused(f"{model} is not in your Ollama: pull it first with `ollama pull {model}`", "config_invalid")
    if _remote(entry):
        raise _cloud()
    try:
        shown = request_with_retry(lambda: client.post("/api/show", json={"model": model}))
        shown.raise_for_status()
        info = shown.json()
    except httpx.HTTPStatusError as e:
        raise Refused(f"Ollama could not describe {model} (HTTP {e.response.status_code}){attempts_suffix(e.response)}", "network") from e
    except (httpx.HTTPError, ValueError) as e:
        raise Refused(f"Ollama could not describe {model} ({type(e).__name__})", "network") from e
    if not isinstance(info, dict) or info.get("error") or not info:
        raise Refused(f"Ollama could not describe {model}", "engine_failure")
    if _remote(info):
        raise _cloud()
    found = info.get("model_info")
    model_info: dict[str, Any] = found if isinstance(found, dict) else {}
    architecture = model_info.get("general.architecture")
    exact = model_info.get(f"{architecture}.context_length") if isinstance(architecture, str) else None
    if isinstance(exact, int) and not isinstance(exact, bool):
        return exact
    lengths = [v for k, v in model_info.items() if str(k).endswith(".context_length") and isinstance(v, int) and not isinstance(v, bool)]
    return min(lengths) if lengths else None


def _har(run_id: str, har_path: Path | None, output_dir: str | None) -> Path:
    """The run's HAR, found as the ordinary engineer finds it: from its history entry, else under ``output_dir``."""
    if har_path is not None:
        path = Path(har_path)
    else:
        try:
            _validate_path_component(run_id)
        except ValueError as e:
            raise Refused("RUN_ID is not a run id", "misuse") from e
        run = context.session_manager.get_run(run_id)
        if run is None:
            path = get_base_output_dir(output_dir) / "har" / run_id / "recording.har"
            if not path.is_file():
                raise Refused(f"no run {run_id}", "engine_failure")
        else:
            paths = run.get("paths") if isinstance(run, dict) else None
            har_dir = paths.get("har_dir") if isinstance(paths, dict) else None
            path = (Path(har_dir) if isinstance(har_dir, str) and har_dir else get_base_output_dir(None) / "har" / run_id) / "recording.har"
    if not path.is_file():
        raise Refused(f"run {run_id} has no HAR to engineer", "misuse")
    if path.stat().st_size > MAX_HAR_BYTES:
        raise Refused(f"run {run_id}'s HAR is larger than {MAX_HAR_BYTES // (1024 * 1024)} MB", "misuse")
    return path


def _entries(path: Path) -> list[Any]:
    try:
        data = json.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError, RecursionError) as e:
        raise Refused(f"the run's HAR cannot be read ({type(e).__name__})", "engine_failure") from e
    log = data.get("log") if isinstance(data, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    return entries if isinstance(entries, list) else []


_RECEIPT_LINE = (
    '- `README.md` ends with a section "Permission and limits": the requests that write something on the site, or "it only reads"; '
    "the delay and the number of requests a run is held to in your code, or that it has none; what the code does on a 401, a 403 and a 429; "
    "the User-Agent it sends, or only that it names a person or a company; the kinds of data about people it returns, or that the "
    "traffic you were given shows none; no name, address or other value of a person or a company; and, "
    "for the user to do before running it: confirm they have the right to, and read the site's terms and robots.txt, which you have not seen."
)


def _messages(goal: str, additional: str | None, observed: dict[str, Any], language: str, receipt: bool = False) -> list[dict[str, str]]:
    dependency = _DEPENDENCY_FILES.get(language)
    system = prompts.load(
        "isolated/system",
        language=_LANGUAGE_NAMES.get(language, "Python"),
        client_filename=_client_filename(language),
        dependency_file_line="\n".join(
            line for line in (f"- `{dependency}`: the libraries the client needs." if dependency else "", _RECEIPT_LINE if receipt else "") if line
        ),
    )
    user = prompts.load(
        "isolated/user",
        goal=goal,
        additional=f"Also: {additional}\n" if additional else "",
        count=str(sum(o.get("count", 1) for o in observed["observations"])),
        observations=json.dumps(observed["observations"], indent=1),
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def _client_filename(language: str) -> str:
    return f"api_client{OUTPUT_LANGUAGE_EXTENSIONS.get(language, '.py')}"


def _ask(client: httpx.Client, model: str, messages: list[dict[str, str]], context_length: int | None) -> tuple[str, dict[str, int]]:
    needed = sum(len(m["content"]) for m in messages) // 3 + ANSWER_TOKENS
    num_ctx = max(MIN_CONTEXT, needed)
    if context_length:
        if needed > context_length:
            raise Refused(f"the observations need about {needed:,} tokens of context and {model} has {context_length:,}", "engine_failure")
        num_ctx = min(num_ctx, context_length)
    # No thinking: a model that thinks first spends minutes on it, and its thoughts are not wanted in the answer.
    body = {
        "model": model,
        "messages": messages,
        "stream": True,
        "think": False,
        "format": _ANSWER,
        "options": {"num_ctx": num_ctx, "num_predict": ANSWER_TOKENS, "temperature": 0.2},
    }
    parts: list[str] = []
    usage = {"input_tokens": 0, "output_tokens": 0}
    done = False
    done_reason = None
    started = time.monotonic()
    attempt = 1
    try:
        while True:
            with client.stream("POST", "/api/chat", json=body) as response:
                if response.status_code == 200:
                    with console.status(f"[dim]{escape(model)} is writing the client[/dim]") as status:
                        for line in response.iter_lines():
                            if not line.strip():
                                continue
                            chunk = json.loads(line)
                            if not isinstance(chunk, dict) or chunk.get("error"):
                                raise Refused("Ollama stopped with an error", "engine_failure")
                            message = chunk.get("message")
                            parts.append(str(message.get("content") or "") if isinstance(message, dict) else "")
                            status.update(f"[dim]{escape(model)} is writing the client · {sum(map(len, parts)):,} characters[/dim]")
                            if chunk.get("done") is True:
                                done, done_reason = True, chunk.get("done_reason")
                                usage = {"input_tokens": _count(chunk.get("prompt_eval_count")), "output_tokens": _count(chunk.get("eval_count"))}
                                break
                    break
                response.read()
                if attempt >= HTTP_RETRY_ATTEMPTS or not is_transient_http_status(response.status_code):
                    raise Refused(
                        f"Ollama refused the request (HTTP {response.status_code}){retry_suffix(attempt, time.monotonic() - started)}",
                        "engine_failure",
                    )
                delay = retry_backoff_delay(attempt - 1, response)
            time.sleep(delay)
            attempt += 1
    except httpx.HTTPError as e:
        raise Refused(f"the connection to Ollama failed ({type(e).__name__})", "network") from e
    except ValueError as e:
        raise Refused("Ollama's answer could not be read", "engine_failure") from e
    if not done:
        raise Refused("Ollama's answer ended before it was complete", "engine_failure")
    if done_reason == "length":
        raise Refused(f"{model} ran out of room before it finished the client", "engine_failure")
    if done_reason not in (None, "stop"):
        raise Refused(f"Ollama stopped the answer ({done_reason})", "engine_failure")
    return "".join(parts), usage


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _files(answer: str, language: str) -> dict[str, str]:
    """The files of the model's answer that rae writes: the client, its README, .env.example and its dependency file."""
    try:
        parsed = json.loads(answer)
    except (ValueError, RecursionError) as e:
        raise Refused("the model's answer is not the JSON it was asked for", "engine_failure") from e
    files = parsed.get("files") if isinstance(parsed, dict) else None
    if not isinstance(files, list):
        raise Refused("the model's answer has no files", "engine_failure")
    client_filename = _client_filename(language)
    allowed = {client_filename, "README.md", ".env.example"} | ({_DEPENDENCY_FILES[language]} if language in _DEPENDENCY_FILES else set())
    out: dict[str, str] = {}
    for item in files[: MAX_FILES * 2]:
        name = item.get("name") if isinstance(item, dict) else None
        content = item.get("content") if isinstance(item, dict) else None
        if not isinstance(name, str) or name not in allowed or not isinstance(content, str) or name in out:
            continue
        if len(content) > MAX_FILE_CHARS or "\x00" in content:
            raise Refused(f"the model's {name} is not a text file rae can check", "engine_failure")
        out[name] = content
    if client_filename not in out or not out[client_filename].strip():
        raise Refused(f"the model's answer has no {client_filename}", "engine_failure")
    return out


def _marker(folder: Path) -> Path:
    # A folder moved aside and replaced by another must not pass for ours.
    info = folder.stat()
    return folder.with_name(f"{FOLDER}.rae-{info.st_dev}-{info.st_ino}-{info.st_mtime_ns}")


def _previous_marker(destination: Path) -> Path | None:
    """Refuse links and unrecognized folders both before asking the model and before the swap."""
    for path in (destination.parent.parent, destination.parent, destination):
        if os.path.lexists(path) and _is_link(path.lstat()):
            raise Refused(f"{path} is a link, so rae does not write through it", "permission_denied")
    if not destination.exists():
        return None
    marker = _marker(destination)
    if not destination.is_dir() or not marker.is_file() or _is_link(marker.lstat()):
        raise Refused(f"rae cannot confirm it wrote {destination}, so it will not replace it", "permission_denied")
    return marker


def _write(files: dict[str, str], destination: Path) -> Path:
    """The files in a staging folder beside ``destination``, scanned there alone, then swapped in for it as a whole."""
    old_marker = _previous_marker(destination)
    created = [d for d in (destination.parent.parent, destination.parent) if not d.exists()]
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".isolated-", dir=destination.parent))
    previous = staging.with_suffix(".previous")
    written = False
    try:
        for name, content in files.items():
            (staging / name).write_text(content, encoding="utf-8")
        client = next(staging / n for n in files if n.startswith("api_client"))
        findings = scan_output_dir(client)
        if findings:
            raise Refused(format_findings(findings), "secret_in_output")
        if not files.get("README.md", "").strip():
            raise Refused("the model's answer has no README.md")
        if not files.get(".env.example", "").strip() and any(reads_as_credential(name) for name in _ENV_READ.findall(files[client.name])):
            raise Refused("the client reads credentials but the model's answer has no .env.example")
        if old_marker != _previous_marker(destination):
            raise Refused(f"{destination} changed during the run", "permission_denied")
        if old_marker:
            os.replace(destination, previous)
        try:
            os.replace(staging, destination)
            _marker(destination).touch(exist_ok=False)
        except OSError:
            if not staging.exists():
                os.replace(destination, staging)
            if old_marker:
                os.replace(previous, destination)
            raise
        written = True
        if old_marker:
            shutil.rmtree(previous, ignore_errors=True)
            old_marker.unlink(missing_ok=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
            if staging.exists():
                console.print(f" [yellow]warning:[/yellow] could not remove {escape(str(staging))}; delete it yourself")
        if not written:
            for folder in reversed(created):  # the folders made for a client that was not written
                try:
                    folder.rmdir()
                except OSError:
                    pass
    return destination / next(n for n in files if n.startswith("api_client"))


def run(
    run_id: str,
    policy: Policy,
    *,
    har_path: Path | None = None,
    prompt: str | None = None,
    additional_instructions: str | None = None,
    model: str | None = None,
    output_dir: str | None = None,
    json_event_sink: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Engineers ``run_id`` under ``policy``. Returns the engineer's result, with an ``error`` and its kind when it
    could not, and changes only the run's ``isolated`` folder and its marker.

    Every run writes a whole new client from the capture: there is no earlier conversation to continue."""
    emit = json_event_sink or (lambda event: None)
    try:
        result = _run(run_id, policy, har_path, prompt, additional_instructions, model or policy.model, output_dir, emit)
    except Refused as e:
        error, kind = str(e), e.kind
    except IsolationError as e:
        error, kind = str(e), "config_invalid"
    except OSError as e:
        error = f"rae could not write the client ({type(e).__name__})"
        kind = "permission_denied" if isinstance(e, PermissionError) else "engine_failure"
    else:
        emit({"event": "success", "script_path": result["script_path"], "local_path": None})
        return result
    console.print(f" [red]error:[/red] {escape(error)}")
    emit({"event": "error", "message": error})
    return {"error": error, "error_kind": kind, "error_reported": True}


def _run(
    run_id: str,
    policy: Policy,
    har_path: Path | None,
    prompt: str | None,
    additional: str | None,
    model: str | None,
    output_dir: str | None,
    emit: Callable[[dict[str, Any]], None],
) -> dict[str, Any]:
    har = _har(run_id, har_path, output_dir)
    if not model:
        raise Refused("set isolated_model to a model of your local Ollama, such as qwen3-coder:30b", "config_invalid")
    try:
        endpoint = local_endpoint(ollama_base_url())
    except ValueError as e:
        raise Refused(f"ollama_base_url must be an http address on this machine ({e})", "config_invalid") from e
    destination = get_base_output_dir(output_dir) / "scripts" / run_id / FOLDER
    _previous_marker(destination)
    run_data = context.session_manager.get_run(run_id) or {}
    goal = prompt or str(run_data.get("prompt") or "Reverse engineer the captured API")
    language = str(context.config_manager.get("output_language", "python") or "python")
    receipt = context.config_manager.get("generate_receipt") is True
    try:
        observed = traffic.observe(_entries(har), origins=policy.allowed_origins or None)
    except (UnicodeError, ValueError, RecursionError) as e:
        raise Refused(f"the run's HAR could not be reduced ({type(e).__name__})", "engine_failure") from e
    if observed.get("other_origins"):
        console.print(
            f" [dim]left out {observed['left_out']['other_origin']} requests to other sites, such as "
            f"{escape(', '.join(observed['other_origins'][:4]))}: add those the client needs to allowed_origins[/dim]"
        )
    if not observed["observations"]:
        raise Refused("the capture holds no API traffic to show the model", "engine_failure")
    origins = sorted({o["url"].split("/", 3)[0] + "//" + o["url"].split("/", 3)[2] for o in observed["observations"]})
    console.print(
        f" [dim]isolated · {escape(model)} on {escape(endpoint)} · {len(observed['observations'])} endpoints of "
        f"{escape(', '.join(origins))} · values replaced · nothing run · nothing copied[/dim]"
    )
    emit({"event": "progress", "message": "analysis_started"})
    with _client(endpoint) as client:
        context_length = _check_model(client, model)
        answer, usage = _ask(client, model, _messages(goal, additional, observed, language, receipt), context_length)
    files = _files(answer, language)
    client_path = _write(files, destination)
    console.print(f" [green]wrote[/green] {escape(str(client_path))}")
    for name in sorted(files):
        if not name.startswith("api_client"):
            console.print(f"   [dim]{escape(name)}[/dim]")
    console.print(" [dim]review the client before you run it: rae does not run it under isolation[/dim]")
    return {
        "script_path": str(client_path),
        "usage": {**usage, "total_cost_usd": 0.0, "cost": 0.0},
        "isolated": {**policy.summary(model), "observations": len(observed["observations"]), "left_out": observed["left_out"]},
    }
