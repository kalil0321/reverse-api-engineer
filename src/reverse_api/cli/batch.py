"""`rae batch`: one agent run per site, several at a time, each in a process of its own."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from .. import __version__
from ..browser.address import normalize_url
from ..output.payload import AGENT_JSON_SCHEMA_VERSION, _build_agent_payload
from ..system.processes import NEW_PROCESS_GROUP, stop_process_tree

# How long an interrupted run has to save what it did and print its result.
STOP_GRACE = 15.0


@dataclass(frozen=True)
class Job:
    url: str
    prompt: str
    input: dict[str, Any] = field(default_factory=dict)
    """Its line of the file as given, for the result to be joined on."""

    @property
    def key(self) -> tuple[str, str, str]:
        """What makes it the same site of the same file from one batch to the next."""
        return self.url, self.prompt, json.dumps(self.input, sort_keys=True)


def _physical_lines(text: str) -> list[str]:
    """Split on file line endings, not Unicode separators that are allowed inside a JSON string."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def read_jobs(text: str, prompt: str | None) -> list[Job]:
    """The sites of a batch file: a URL a line, or a JSON object with ``url``, its own ``prompt`` if it has one, and
    whatever else its result should repeat. Blank lines and those starting with # are skipped; ``{url}`` in a prompt
    is the site's address."""
    jobs = []
    for number, raw in enumerate(_physical_lines(text.lstrip("\ufeff")), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        item: dict[str, Any] = {"url": line}
        if line.startswith("{"):
            try:
                item = json.loads(line)
            except ValueError as e:
                raise ValueError(f"line {number} is not valid JSON") from e
        url, own = item.get("url"), item.get("prompt")
        if not isinstance(url, str) or not url.strip() or any(c.isspace() for c in url.strip()):
            raise ValueError(f"line {number} has no usable url")
        if own is not None and not isinstance(own, str):
            raise ValueError(f"the prompt of line {number} is not a string")
        goal = (own or prompt or "").strip()
        if "\0" in url + goal:
            raise ValueError(f"line {number} holds a null character")
        if not goal:
            raise ValueError(f"line {number} has no prompt: give one with --prompt, or in the line")
        address = normalize_url(url.strip())
        jobs.append(Job(address, goal.replace("{url}", address), item))
    if not jobs:
        raise ValueError("the file lists no site")
    return jobs


# Nothing refused the run: the site did not answer, so the same run can work later.
UNREACHABLE = ("dns", "timeout", "site_down")


def succeeded(row: dict[str, Any]) -> bool:
    """Whether a result brought something: a client can be left by a run the site kept out."""
    nothing = any(isinstance(w, dict) and w.get("code") == "no_items" for w in row.get("warnings") or [])
    return row.get("status") == "ok" and not nothing and row.get("outcome") not in ("blocked", "unreachable", "not_found", "empty")


def finished_jobs(results: str) -> Counter[tuple[str, str, str]]:
    """The jobs an earlier batch succeeded on, with how often; those that failed or never started are not among them."""
    done: Counter[tuple[str, str, str]] = Counter()
    for line in _physical_lines(results):
        try:
            row = json.loads(line)
        except ValueError:  # cut short when its batch was killed
            continue
        if isinstance(row, dict) and row.get("event") == "result" and succeeded(row) and isinstance(row.get("input"), dict):
            done[Job(str(row.get("url")), str(row.get("prompt")), row["input"]).key] += 1
    return done


def outcome_of(payload: dict[str, Any]) -> tuple[str, str | None]:
    """A run's result in one word, with why when it is not ok: the agent's own word, unless the numbers say otherwise."""
    report = payload.get("report") or {}
    said, reason = report.get("outcome"), report.get("reason")
    if payload["status"] == "error":
        if payload.get("error_kind") == "budget_exceeded":
            return "budget", payload.get("error")
        # A site that refuses everyone, or has nothing of the kind, leaves no client to write.
        if said not in ("blocked", "not_found"):
            return "error", payload.get("error")
        reason = reason or payload.get("error")
    if said == "blocked" and report.get("blocked_by") in UNREACHABLE:
        return "unreachable", reason
    warnings: dict[str, str] = {w["code"]: w["message"] for w in payload.get("warnings") or []}
    if said == "partial" and "no_items" in warnings:
        return "empty", reason or warnings["no_items"]
    if said not in (None, "ok"):
        return str(said), reason
    judged = {"no_items": "empty", "browser_failed": "partial", "incomplete_items": "partial", "completeness_unverified": "unverified"}
    if (report.get("items") or {}).get("complete") is True:
        del judged["browser_failed"]  # the whole list came without it
    for code, outcome in judged.items():
        if code in warnings:
            return outcome, warnings[code]
    return "ok", None


_UNITS = 10_000  # to the dollar: whole ones, so that the shares of a batch never add up to more than its budget
_CENT = _UNITS // 100


@dataclass
class Budget:
    """Shares ``total`` USD between the runs. A run's share is held while it runs, so runs going at the same time cannot
    spend the same money twice; what it does not spend goes back to the ones not started yet."""

    total: float | None
    per_run: float | None
    waiting: int
    _spent: Decimal = Decimal(0)
    _unreported: int = 0
    _held: dict[int, int] = field(default_factory=dict)

    def available_units(self) -> int:
        remaining = Decimal(str(self.total or 0)) - self._spent
        return int(remaining * _UNITS) - self._unreported - sum(self._held.values())

    def wait_for_settlement(self) -> bool:
        return bool(self._held) and self.available_units() < _CENT

    def shortage(self) -> str:
        if self.total is not None and self._spent >= Decimal(str(self.total)):
            return "the batch has spent its budget"
        return "less than one cent is available from the batch budget"

    def share(self, index: int) -> float | None:
        """The most run ``index`` may spend: None without a limit, 0 when nothing is left for it."""
        left = self.waiting
        self.waiting -= 1
        if self.total is None:
            return self.per_run
        available = self.available_units()
        if available < _CENT:
            return 0.0
        share = max(_CENT, available // max(left, 1))
        if self.per_run is not None and self.per_run < share / _UNITS:
            self._held[index] = math.ceil(Decimal(str(self.per_run)) * _UNITS)
            return self.per_run
        self._held[index] = share
        return share / _UNITS

    def settle(self, index: int, cost: float | None) -> None:
        """A run that did not say what it cost is taken to have spent its share."""
        held = self._held.pop(index, 0)
        if cost is None:
            self._unreported += held
        else:
            self._spent += Decimal(str(cost))


@dataclass(frozen=True)
class Options:
    model: str | None
    output_dir: str | None
    headless: bool
    parallel: int
    max_cost: float | None
    max_total_cost: float | None
    model_name: str | None = None
    """The model the runs use, chosen here or in the settings; None when the SDK picks it."""
    effort: str | None = None
    sandbox: bool = False


def _command(job: Job, options: Options, max_cost: float | None) -> list[str]:
    # -P keeps the working directory off the import path. Values are joined to their option: one may start with a dash.
    command = [sys.executable, "-P", "-m", "reverse_api.cli", "agent", "--json", f"--prompt={job.prompt}", f"--url={job.url}"]
    if options.headless:
        command.append("--headless")
    if options.model:
        command.append(f"--model={options.model}")
    if options.output_dir:
        command.append(f"--output-dir={options.output_dir}")
    if options.effort:
        command.append(f"--effort={options.effort}")
    if options.sandbox:
        command.append("--sandbox")
    if max_cost is not None:
        command.append(f"--max-cost={max_cost!r}")
    return command


def _cost(payload: dict[str, Any]) -> float | None:
    usage = payload.get("usage")
    cost = usage.get("total_cost_usd") if isinstance(usage, dict) else None
    if cost is None and payload.get("error_kind") == "misuse":
        return 0.0  # refused before it started
    if not isinstance(cost, (int, float)) or isinstance(cost, bool):
        return None
    try:
        amount = float(cost)
    except OverflowError:
        return None
    # Unknown costs consume the held share; an invalid cost must not credit the budget or abort the batch.
    return amount if math.isfinite(amount) and amount >= 0 else None


def _read_payload(path: Path) -> dict[str, Any] | None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
        payload = json.loads(lines[-1]) if lines else None
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) and payload.get("status") in ("ok", "error") else None


def _processes() -> dict[int, tuple[int, str]]:
    """Each process with its parent and its start time, which tells it from a later one given the same id."""
    try:
        listed = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,lstart="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    rows = (line.split(None, 2) for line in listed.splitlines())
    return {int(pid): (int(parent), start) for pid, parent, start in rows}


def _descendants(pid: int) -> dict[int, str]:
    """The processes started by ``pid``, and by those, with their start times: a run keeps some, such as an OpenCode
    server, in groups of their own."""
    processes = _processes()
    found: dict[int, str] = {}
    todo = [pid]
    while todo:
        parent = todo.pop()
        started = {child: start for child, (above, start) in processes.items() if above == parent}
        found |= started
        todo.extend(started)
    return found


async def _end(processes: dict[int, str]) -> None:
    """Ends these processes: asked first, then forced after three seconds."""
    for signum in (signal.SIGTERM, signal.SIGKILL):
        for _ in range(12):
            alive = _processes() if processes else {}
            processes = {pid: start for pid, start in processes.items() if alive.get(pid, (0, ""))[1] == start}
            if not processes:
                return
            for pid in processes:
                with contextlib.suppress(OSError):
                    os.kill(pid, signum)
            await asyncio.sleep(0.25)


async def _stop(proc: asyncio.subprocess.Process) -> None:
    """Asks the run to stop as Ctrl-C would, so that it saves what it did, then stops all it started."""
    hung: dict[int, str] = {}
    if proc.returncode is None:
        with contextlib.suppress(OSError):
            if sys.platform == "win32":
                proc.send_signal(signal.CTRL_BREAK_EVENT)  # Ctrl-C does not reach a process group of its own
            else:
                proc.send_signal(signal.SIGINT)
        try:
            await asyncio.wait_for(proc.wait(), timeout=STOP_GRACE)
        except TimeoutError:
            hung = {} if sys.platform == "win32" else _descendants(proc.pid)
    await stop_process_tree(proc)
    if sys.platform != "win32":
        await _end(hung)


def _own_opencode_url() -> str | None:
    """An address for a run's own OpenCode server, when runs would each start one at the same address; None when they
    do not use OpenCode, or share a server that is already up."""
    from ..engines.opencode.settings import opencode_auto_start, opencode_base_url
    from ..engines.opencode.urls import is_local_url
    from ..runs import context

    if context.config_manager.get("sdk") != "opencode" or not opencode_auto_start():
        return None
    parts = urllib.parse.urlsplit(url := opencode_base_url())
    if parts.scheme != "http" or not is_local_url(url):
        return None
    with contextlib.suppress(OSError), socket.create_connection((parts.hostname or "", parts.port or 80), timeout=1):
        return None
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{free.getsockname()[1]}"


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


class Batch:
    def __init__(self, jobs: list[Job], options: Options, folder: Path, emit: Callable[[dict[str, Any]], None], log: Callable[[str], None]) -> None:
        self.jobs = jobs
        self.options = options
        self.folder = folder
        self.emit = emit
        self.log = log
        self.budget = Budget(options.max_total_cost, options.max_cost, waiting=len(jobs))
        self.results: dict[int, dict[str, Any]] = {}
        self._running: set[asyncio.subprocess.Process] = set()
        self._own_servers = _own_opencode_url() is not None  # asked before any run starts one
        self._addresses: set[str] = set()

    def _warn_of_small_shares(self) -> None:
        total, most = self.options.max_total_cost, self.options.max_cost
        if self.jobs and total is not None and most is not None and total / len(self.jobs) < most:
            self.log(
                f"warning: --max-total-cost ${total:g} leaves about ${total / len(self.jobs):.2f} for each of the {len(self.jobs)} runs,"
                f" less than --max-cost ${most:g}: some may stop on their budget"
            )

    def _finish(self, index: int, payload: dict[str, Any], seconds: float, log_path: Path | None) -> None:
        job = self.jobs[index]
        outcome, reason = outcome_of(payload)
        line = {
            "event": "result",
            "index": index,
            "input": job.input,
            "outcome": outcome,
            "reason": reason,
            **payload,
            "url": job.url,
            "prompt": job.prompt,
            "cost_usd": _cost(payload),
            "duration_s": round(seconds, 1),
            "model": self.options.model_name,
            "rae_version": __version__,
            "output_dir": str(Path(payload["script_path"]).parent) if payload.get("script_path") else None,
            "log_path": str(log_path) if log_path else None,
        }
        self.results[index] = line
        with open(self.folder / "results.jsonl", "a", encoding="utf-8", opener=_private_file) as f:
            f.write(json.dumps(line) + "\n")
        self.emit(line)
        cost = _cost(payload)
        site = f"job {index}"
        with contextlib.suppress(ValueError):
            site = urllib.parse.urlsplit(job.url).hostname or site
        # A child's error can repeat the full address or prompt.
        said = payload.get("error_kind") if payload["status"] == "error" else payload.get("script_path")
        self.log(f"[{len(self.results)}/{len(self.jobs)}] {outcome} {site} {'' if cost is None else f'${cost:.2f} '}{said or ''}")

    def _failure(self, job: Job, error: str | BaseException, kind: str) -> dict[str, Any]:
        payload = _build_agent_payload({}, prompt=job.prompt, url=job.url, output_dir=self.options.output_dir, error=error)
        return {**payload, "error_kind": kind}

    async def _run(self, index: int) -> None:
        job = self.jobs[index]
        share = self.budget.share(index)
        if share == 0.0:
            payload = self._failure(job, f"not started: {self.budget.shortage()}", "budget_exceeded")
            payload["usage"] = {"total_cost_usd": 0.0}
            self._finish(index, payload, 0.0, None)
            return
        env = os.environ.copy()
        if self._own_servers:
            # A port is free again until the run's server takes it: no other run gets the same one meanwhile.
            while (url := _own_opencode_url()) in self._addresses:
                pass
            if url:
                self._addresses.add(url)
                env["OPENCODE_BASE_URL"] = url
        out, log_path = self.folder / f"{index:04d}.json", self.folder / f"{index:04d}.log"
        started = time.monotonic()
        code: int | None = None
        try:
            with open(out, "wb", opener=_private_file) as stdout, open(log_path, "wb", opener=_private_file) as stderr:
                proc = await asyncio.create_subprocess_exec(
                    *_command(job, self.options, share),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=stderr,
                    env=env,
                    **NEW_PROCESS_GROUP,  # type: ignore[arg-type]
                )
                self._running.add(proc)
                try:
                    code = await proc.wait()
                finally:
                    # What the run left behind goes too, a browser above all.
                    await asyncio.shield(_stop(proc))
                    self._running.discard(proc)
        except OSError as e:
            payload = self._failure(job, f"the run could not start: {e}", "engine_failure")
            self.budget.settle(index, 0.0)
        except asyncio.CancelledError:
            payload = _read_payload(out) or self._failure(job, KeyboardInterrupt(), "interrupted")
            self.budget.settle(index, _cost(payload))
            self._finish(index, payload, time.monotonic() - started, log_path)
            raise
        else:
            payload = _read_payload(out) or self._failure(job, f"the run ended with code {code} and no result; see {log_path}", "engine_failure")
            self.budget.settle(index, _cost(payload))
        self._finish(index, payload, time.monotonic() - started, log_path)

    async def run(self) -> None:
        self._warn_of_small_shares()
        if sys.platform != "win32" and (task := asyncio.current_task()) is not None:
            # The runs are in sessions of their own: a batch killed, or its terminal closed, would leave them going.
            for signum in (signal.SIGTERM, signal.SIGHUP):
                if signal.getsignal(signum) is not signal.SIG_IGN:  # nohup keeps the batch going without its terminal
                    asyncio.get_running_loop().add_signal_handler(signum, task.cancel)
        queue = iter(range(len(self.jobs)))

        async def work() -> None:
            # A worker holding a share will take the next site once it returns the change.
            while not self.budget.wait_for_settlement() and (index := next(queue, None)) is not None:
                await self._run(index)

        async with asyncio.TaskGroup() as workers:  # stopped, it waits for every run to be stopped too
            for _ in range(min(self.options.parallel, len(self.jobs))):
                workers.create_task(work())

    def kill_left(self) -> None:
        """Ends the runs that a second Ctrl-C kept from being stopped in order."""
        for proc in self._running:
            with contextlib.suppress(OSError):
                if sys.platform == "win32":
                    proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)

    def summary(self, interrupted: bool) -> dict[str, Any]:
        done = list(self.results.values())
        ok = sum(1 for r in done if succeeded(r))
        unpriced = any(isinstance(usage := r.get("usage"), dict) and usage.get("total_cost_usd", 0) is None for r in done)
        return {
            "event": "summary",
            "schema_version": AGENT_JSON_SCHEMA_VERSION,
            "status": "ok" if ok == len(self.jobs) else "error",
            "total": len(self.jobs),
            "ok": ok,
            "failed": len(done) - ok,
            "not_run": len(self.jobs) - len(done),
            "outcomes": dict(Counter(r["outcome"] for r in done)),
            "with_warnings": sum(1 for r in done if r.get("warnings")),
            "total_cost_usd": None if unpriced else round(sum(_cost(r) or 0.0 for r in done), 4),
            "interrupted": interrupted,
            "results_path": str(self.folder / "results.jsonl"),
        }


def run_batch(
    jobs: list[Job], options: Options, base: Path, emit: Callable[[dict[str, Any]], None], log: Callable[[str], None], skipped: int = 0
) -> dict[str, Any]:
    """Runs every job and returns the summary, which it also emits last. Ctrl-C stops the runs and keeps their results."""
    folder = base / "batch" / f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    folder.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder.mkdir(mode=0o700)
    (folder / "results.jsonl").touch(mode=0o600, exist_ok=False)
    batch = Batch(jobs, options, folder, emit, log)
    interrupted = False
    # A shell starts a background job with SIGINT ignored, and children inherit that: they could not be asked to stop.
    inherited = signal.getsignal(signal.SIGINT)
    if inherited is signal.SIG_IGN:
        signal.signal(signal.SIGINT, lambda *_: None)
    try:
        asyncio.run(batch.run())
    except (KeyboardInterrupt, asyncio.CancelledError):
        interrupted = True
    finally:
        batch.kill_left()
        if inherited is signal.SIG_IGN:
            signal.signal(signal.SIGINT, inherited)
    summary = {**batch.summary(interrupted), "skipped": skipped}
    emit(summary)
    return summary
