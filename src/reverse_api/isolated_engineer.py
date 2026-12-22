"""`engineer --isolated`: a client written by a local Ollama model from the structure of a run's traffic.

There is no agent and there are no tools. rae reads the HAR itself and reduces it with `traffic.observe`. It sends
that and the goal to a model on this machine in one request, and checks the files the model answers with before it
writes them. Nothing is run, and nothing is copied to ./scripts. The prompt, the observations and the answer stay in
memory, and the run's history is left as it was.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx2 as httpx
from rich.console import Console
from rich.markup import escape

from . import context, prompts, traffic
from .isolation import IsolationError, Policy, is_cloud_model, local_endpoint
from .utils import OUTPUT_LANGUAGE_EXTENSIONS, _validate_path_component, get_base_output_dir, get_scripts_dir

console = Console()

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
_ANSWER = {
    "type": "object",
    "properties": {
        "files": {
            "type": "array",
            "items": {"type": "object", "properties": {"name": {"type": "string"}, "content": {"type": "string"}}, "required": ["name", "content"]},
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


def _check_model(client: httpx.Client, model: str) -> int | None:
    """That ``model`` is stored on this machine, not one of Ollama's cloud models; its context length if it says."""
    if is_cloud_model(model):
        raise Refused(f"{model} is an Ollama cloud model, which runs off this machine", "config_invalid")
    try:
        tags = client.get("/api/tags")
        tags.raise_for_status()
        listed = tags.json().get("models") or []
    except (httpx.HTTPError, ValueError, AttributeError) as e:
        raise Refused(
            f"Ollama does not answer on this machine ({type(e).__name__}): start it with `OLLAMA_NO_CLOUD=1 ollama serve`", "network"
        ) from e
    names = {model, model if ":" in model else f"{model}:latest"}
    entry = next((m for m in listed if isinstance(m, dict) and (m.get("name") in names or m.get("model") in names)), None)
    if entry is None:
        raise Refused(f"{model} is not in your Ollama: pull it first with `ollama pull {model}`", "config_invalid")
    if _remote(entry):
        raise Refused(f"{model} is an Ollama cloud model, which runs off this machine", "config_invalid")
    try:
        shown = client.post("/api/show", json={"model": model})
        shown.raise_for_status()
        info = shown.json()
    except (httpx.HTTPError, ValueError) as e:
        raise Refused(f"Ollama could not describe {model} ({type(e).__name__})", "network") from e
    if _remote(info):
        raise Refused(f"{model} is an Ollama cloud model, which runs off this machine", "config_invalid")
    lengths = [v for k, v in (info.get("model_info") or {}).items() if str(k).endswith(".context_length") and isinstance(v, int)]
    return max(lengths) if lengths else None


def _har(run_id: str, output_dir: str | None) -> Path:
    try:
        _validate_path_component(run_id)
    except ValueError as e:
        raise Refused("RUN_ID is not a run id", "misuse") from e
    run = context.session_manager.get_run(run_id)
    paths = run.get("paths") if isinstance(run, dict) else None
    har_dir = paths.get("har_dir") if isinstance(paths, dict) else None
    path = (Path(har_dir) if isinstance(har_dir, str) and har_dir else get_base_output_dir(output_dir) / "har" / run_id) / "recording.har"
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
    entries = (data.get("log") or {}).get("entries") if isinstance(data, dict) else None
    return entries if isinstance(entries, list) else []


def _messages(goal: str, additional: str | None, observed: dict[str, Any], language: str) -> list[dict[str, str]]:
    client_filename = f"api_client{OUTPUT_LANGUAGE_EXTENSIONS.get(language, '.py')}"
    dependency = _DEPENDENCY_FILES.get(language)
    system = prompts.load(
        "isolated/system",
        language=_LANGUAGE_NAMES.get(language, "Python"),
        client_filename=client_filename,
        dependency_file_line=f"- `{dependency}`: the libraries the client needs." if dependency else "",
    )
    user = prompts.load(
        "isolated/user",
        goal=goal,
        additional=f"Also: {additional}\n" if additional else "",
        count=str(sum(o.get("count", 1) for o in observed["observations"])),
        observations=json.dumps(observed["observations"], indent=1),
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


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
        "options": {"num_ctx": num_ctx, "temperature": 0.2},
    }
    parts: list[str] = []
    usage = {"input_tokens": 0, "output_tokens": 0}
    done_reason = None
    try:
        with client.stream("POST", "/api/chat", json=body) as response:
            if response.status_code != 200:
                response.read()
                raise Refused(f"Ollama refused the request (HTTP {response.status_code})", "engine_failure")
            with console.status(f"[dim]{escape(model)} is writing the client[/dim]") as status:
                for line in response.iter_lines():
                    if not line.strip():
                        continue
                    chunk = json.loads(line)
                    if chunk.get("error"):
                        raise Refused("Ollama stopped with an error", "engine_failure")
                    parts.append(str((chunk.get("message") or {}).get("content") or ""))
                    status.update(f"[dim]{escape(model)} is writing the client · {sum(map(len, parts)):,} characters[/dim]")
                    if chunk.get("done"):
                        usage = {"input_tokens": int(chunk.get("prompt_eval_count") or 0), "output_tokens": int(chunk.get("eval_count") or 0)}
                        done_reason = chunk.get("done_reason")
    except httpx.HTTPError as e:
        raise Refused(f"the connection to Ollama failed ({type(e).__name__})", "network") from e
    except ValueError as e:
        raise Refused("Ollama's answer could not be read", "engine_failure") from e
    if done_reason == "length":
        raise Refused(f"{model} ran out of room before it finished the client", "engine_failure")
    return "".join(parts), usage


def _files(answer: str, language: str) -> dict[str, str]:
    """The files of the model's answer that rae writes: the client, its README, .env.example and its dependency file."""
    try:
        parsed = json.loads(answer)
    except (ValueError, RecursionError) as e:
        raise Refused("the model's answer is not the JSON it was asked for", "engine_failure") from e
    files = parsed.get("files") if isinstance(parsed, dict) else None
    if not isinstance(files, list):
        raise Refused("the model's answer has no files", "engine_failure")
    client_filename = f"api_client{OUTPUT_LANGUAGE_EXTENSIONS.get(language, '.py')}"
    allowed = {client_filename, "README.md", ".env.example"} | ({_DEPENDENCY_FILES[language]} if language in _DEPENDENCY_FILES else set())
    out: dict[str, str] = {}
    for item in files[: MAX_FILES * 2]:
        name = item.get("name") if isinstance(item, dict) else None
        content = item.get("content") if isinstance(item, dict) else None
        if isinstance(name, str) and re.fullmatch(r"\.?[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
            name = Path(name).name
        if name not in allowed or not isinstance(content, str) or len(content) > MAX_FILE_CHARS or name in out:
            continue
        out[name] = content
    if client_filename not in out or not out[client_filename].strip():
        raise Refused(f"the model's answer has no {client_filename}", "engine_failure")
    return out


def _write(files: dict[str, str], scripts_dir: Path) -> Path:
    """Writes the files once all of them pass the secret scan: a staging folder beside the run's, scanned, then moved."""
    from .secret_scan import format_findings, scan_output_dir

    scripts_dir.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".isolated-", dir=scripts_dir.parent))
    try:
        for name, content in files.items():
            (staging / name).write_text(content, encoding="utf-8")
        client = next(staging / n for n in files if n.startswith("api_client"))
        findings = scan_output_dir(client)
        if findings:
            raise Refused(format_findings(findings), "secret_in_output")
        for name in files:
            os.replace(staging / name, scripts_dir / name)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return scripts_dir / next(n for n in files if n.startswith("api_client"))


def run(
    run_id: str,
    policy: Policy,
    *,
    prompt: str | None = None,
    additional_instructions: str | None = None,
    model: str | None = None,
    output_dir: str | None = None,
    output_mode: str = "client",
) -> dict[str, Any]:
    """Engineers ``run_id`` under ``policy``. Returns the engineer's result, with an ``error`` and its kind when it
    could not, and changes nothing but the run's scripts folder."""
    try:
        return _run(run_id, policy, prompt, additional_instructions, model or policy.model, output_dir, output_mode)
    except Refused as e:
        console.print(f" [red]error:[/red] {escape(str(e))}")
        return {"error": str(e), "error_kind": e.kind, "error_reported": True}
    except IsolationError as e:
        console.print(f" [red]error:[/red] {escape(str(e))}")
        return {"error": str(e), "error_kind": "config_invalid", "error_reported": True}


def _run(
    run_id: str, policy: Policy, prompt: str | None, additional: str | None, model: str | None, output_dir: str | None, output_mode: str
) -> dict[str, Any]:
    if output_mode != "client":
        raise Refused("isolated runs write a client, not documentation", "misuse")
    har = _har(run_id, output_dir)
    if not model:
        raise Refused("set isolated_model to a model of your local Ollama, such as qwen3-coder:30b", "config_invalid")
    from .ollama_runtime import ollama_base_url

    try:
        endpoint = local_endpoint(ollama_base_url())
    except ValueError as e:
        raise Refused(f"ollama_base_url must be an http address on this machine ({e})", "config_invalid") from e
    run_data = context.session_manager.get_run(run_id) or {}
    goal = prompt or str(run_data.get("prompt") or "Reverse engineer the captured API")
    language = str(context.config_manager.get("output_language", "python") or "python")
    observed = traffic.observe(_entries(har), origins=policy.allowed_origins or None)
    if not observed["observations"]:
        raise Refused("the capture holds no API traffic to show the model", "engine_failure")
    origins = sorted({o["url"].split("/", 3)[0] + "//" + o["url"].split("/", 3)[2] for o in observed["observations"]})
    console.print(
        f" [dim]isolated · {escape(model)} on {escape(endpoint)} · {len(observed['observations'])} endpoints of "
        f"{escape(', '.join(origins))} · values replaced · nothing run · nothing copied[/dim]"
    )
    if observed.get("other_origins"):
        console.print(
            f" [dim]left out {observed['left_out']['other_origin']} requests to other sites, such as "
            f"{escape(', '.join(observed['other_origins'][:4]))}: add those the client needs to allowed_origins[/dim]"
        )
    with _client(endpoint) as client:
        context_length = _check_model(client, model)
        answer, usage = _ask(client, model, _messages(goal, additional, observed, language), context_length)
    files = _files(answer, language)
    client_path = _write(files, get_scripts_dir(run_id, output_dir))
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
