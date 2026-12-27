"""`rae batch`: its file, its budget, and its runs as real child processes."""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from reverse_api.cli import batch, main
from reverse_api.cli.batch import Budget, Job, Options, finished_jobs, outcome_of, read_jobs, succeeded
from reverse_api.runs import context
from tests.fake_secrets import fake_secret

# Stands in for `agent --json`: logs its start and end, then answers as its URL says.
CHILD = """
import json, os, sys, time, uuid
from pathlib import Path
url = next(a[6:] for a in sys.argv if a.startswith("--url="))
cost = next((float(a[11:]) for a in sys.argv if a.startswith("--max-cost=")), None)
logs = Path(os.environ["CHILD_LOGS"])
log = open(logs / f"{uuid.uuid4()}.log", "w")
def note(what):
    log.write(json.dumps([what, url, cost, time.time(), os.getpid()]) + "\\n"); log.flush()
note("start")
def answer(status, error=None):
    reported_cost = json.loads(os.environ["CHILD_REPORTED_COST"]) if "badcost" in url else 0.1
    print(json.dumps({"status": status, "error": error, "usage": {"total_cost_usd": reported_cost}, "warnings": [], "script_path": "x"}), flush=True)
try:
    if "crash" in url:
        sys.exit(3)
    time.sleep(60 if "slow" in url else 0.4)
    until = time.time() + 20
    while "together" in url and len(list(logs.iterdir())) < 2 and time.time() < until:
        time.sleep(0.05)
    answer("error", "nope") if "fail" in url else answer("ok")
except KeyboardInterrupt:
    time.sleep(1 if "slow2" in url else 0)  # the runs do not all stop at once
    answer("error", "interrupted")
note("end")
"""


@pytest.fixture
def child(tmp_path, monkeypatch):
    script = tmp_path / "child.py"
    script.write_text(CHILD)
    # One file for each run: on Windows, two processes adding to the same file can write over each other's lines.
    logs = tmp_path / "child-logs"
    logs.mkdir()
    monkeypatch.setenv("CHILD_LOGS", str(logs))
    real = batch._command
    monkeypatch.setattr(batch, "_command", lambda *a: [sys.executable, str(script), *real(*a)[4:]])
    return lambda: sorted((json.loads(line) for log in logs.iterdir() for line in log.read_text().splitlines()), key=lambda e: e[3])


def run(tmp_path: Path, text: str, *args: str) -> tuple[int, list[dict[str, Any]], str]:
    result = CliRunner().invoke(main, ["batch", "-", "-p", "list jobs", "-o", str(tmp_path / "out"), *args], input=text)
    return result.exit_code, [json.loads(line) for line in result.stdout.splitlines() if line.startswith("{")], result.stderr


def test_the_file_takes_urls_and_objects():
    text = '\ufeff# mine\nhttps://a.example/jobs\n\n{"url": "b.example", "prompt": "read {url}", "id": 12}\n'
    assert read_jobs(text, "list {url}") == [
        Job("https://a.example/jobs", "list https://a.example/jobs", {"url": "https://a.example/jobs"}),
        Job("https://b.example", "read https://b.example", {"url": "b.example", "prompt": "read {url}", "id": 12}),
    ]


def test_batch_help_explains_what_is_saved_and_when_jobs_share_chrome():
    help_text = " ".join(CliRunner().invoke(main, ["batch", "--help"]).stdout.split())
    assert "results.jsonl" in help_text and "full input" in help_text
    assert "each with its own browser" not in help_text and "all drive your own Chrome" in help_text


def test_progress_keeps_credentials_and_queries_in_the_results_only(tmp_path, monkeypatch):
    user, password, query, fragment = (fake_secret() for _ in range(4))
    url = f"https://{user}:{password}@jobs.example/list?search={query}#{fragment}"
    item = {"url": url, "prompt": "list {url}", "id": 7}

    async def fail(*args, **kwargs):
        raise OSError(f"cannot open {url}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    code, (row, summary), progress = run(tmp_path, json.dumps(item))
    assert code == 1 and "jobs.example" in progress
    assert all(value not in progress for value in (user, password, query, fragment, "search="))
    assert row["input"] == item and row["prompt"] == f"list {url}" and row["url"] == url
    assert json.loads(Path(summary["results_path"]).read_text()) == row


@pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")
def test_new_batch_folders_and_files_are_private(tmp_path, monkeypatch):
    async def fail(*args, **kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    previous = os.umask(0o022)
    try:
        _, (_, summary), _ = run(tmp_path, "jobs.example")
    finally:
        os.umask(previous)
    folder = Path(summary["results_path"]).parent
    for directory in (folder.parent, folder):
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for name in ("results.jsonl", "0000.json", "0000.log"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600


@pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
def test_batch_json_lines_preserve_unicode_separators(separator, line_end):
    item = {"url": "a.example", "prompt": f"第一段{separator}第二段", "id": f"列{separator}二"}
    text = line_end.join(["\ufeff# mine", json.dumps(item, ensure_ascii=False), "b.example", ""])
    assert read_jobs(text, "list") == [
        Job("https://a.example", item["prompt"], item),
        Job("https://b.example", "list", {"url": "b.example"}),
    ]


@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
def test_finished_jobs_preserves_raw_unicode_and_skips_a_partial_line(line_end):
    item = {"url": "a.example", "id": "列\u2028二\u2029三\u0085四"}
    job = Job("https://a.example", "第一段\u2028第二段", item)
    result = {"event": "result", "status": "ok", "url": job.url, "prompt": job.prompt, "input": job.input}
    text = line_end.join([json.dumps(result, ensure_ascii=False), '{"event": "resu'])
    assert finished_jobs(text) == {job.key: 1}


def test_batch_unicode_metadata_round_trips_and_resumes(tmp_path, child):
    item = {"url": "a.example", "prompt": "第一段\u2028第二段", "id": "列\u2029二\u0085三"}
    sites = json.dumps(item, ensure_ascii=False) + "\nhttps://b.example\n"
    code, first, _ = run(tmp_path, sites, "-j", "1")
    assert code == 0
    assert first[0]["input"] == item and first[0]["prompt"] == item["prompt"]
    results = Path(first[-1]["results_path"])
    # JSONL written by another tool can contain the same valid, unescaped Unicode characters.
    rows = [json.loads(line) for line in results.read_text().splitlines()]
    results.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows) + '{"event": "resu', encoding="utf-8")
    code, second, _ = run(tmp_path, sites, "--resume", str(results))
    assert code == 0 and second[-1]["skipped"] == 2 and second[-1]["total"] == 0
    assert len([event for event in child() if event[0] == "start"]) == 2


@pytest.mark.parametrize(
    "text",
    [
        "", "# only\n", '{"url": 5}', '{"url": "https://a.example"', "https://a.example b", '{"prompt": "x"}',
        '{"url": "https://a.example", "prompt": "a\\u0000b"}',
    ],
)
def test_a_bad_file_is_misuse(tmp_path, text):
    assert run(tmp_path, text)[0] == 2


def test_a_site_without_a_prompt_is_misuse():
    result = CliRunner().invoke(main, ["batch", "-"], input="https://a.example\n")
    assert result.exit_code == 2 and "line 1 has no prompt" in result.stderr


def test_an_sdk_that_cannot_hold_a_budget_is_refused_before_any_run(tmp_path, child):
    context.config_manager.set("sdk", "codex")
    code, lines, err = run(tmp_path, "https://a.example", "--max-total-cost", "1")
    assert code == 2 and lines == [] and "codex" in err


def test_every_site_gives_a_line_and_failures_do_not_stop_the_batch(tmp_path, child):
    code, lines, _ = run(tmp_path, "https://a.example\nhttps://fail.example\nhttps://crash.example\nhttps://b.example", "-j", "2")
    *results, summary = lines
    assert code == 1
    assert {r["index"]: r["status"] for r in results} == {0: "ok", 1: "error", 2: "error", 3: "ok"}
    crashed = next(r for r in results if r["index"] == 2)
    assert crashed["error_kind"] == "engine_failure" and "code 3" in crashed["error"] and Path(crashed["log_path"]).is_file()
    assert summary["ok"] == 2 and summary["failed"] == 2 and summary["not_run"] == 0 and summary["total_cost_usd"] == 0.3
    assert [json.loads(line) for line in Path(summary["results_path"]).read_text().splitlines()] == results


def test_no_more_than_parallel_runs_at_once(tmp_path, child):
    run(tmp_path, "\n".join(f"https://together{i}.example" for i in range(5)), "-j", "2")
    going = most = 0
    for what, *_ in sorted(child(), key=lambda e: e[3]):
        going += 1 if what == "start" else -1
        most = max(most, going)
    assert most == 2


def test_the_budget_is_shared_and_what_is_left_goes_on(tmp_path, child):
    code, lines, _ = run(tmp_path, "\n".join(f"https://{i}.example" for i in range(4)), "-j", "1", "--max-total-cost", "0.4", "--max-cost", "0.12")
    caps = [cost for what, _, cost, *_ in child() if what == "start"]
    assert code == 0 and caps == [0.1, 0.1, 0.1, 0.1] and lines[-1]["total_cost_usd"] == 0.4


@pytest.mark.parametrize("reported", ["-0.5", "1e400", "-1e400", "NaN", "1" + "0" * 400])
def test_invalid_child_cost_consumes_its_held_share(tmp_path, child, monkeypatch, reported):
    monkeypatch.setenv("CHILD_REPORTED_COST", reported)
    code, lines, _ = run(tmp_path, "https://badcost.example\nhttps://b.example", "-j", "1", "--max-total-cost", "0.20")
    caps = [cost for what, _, cost, *_ in child() if what == "start"]
    assert code == 0 and caps == [0.1, 0.1]
    assert lines[0]["cost_usd"] is None and lines[1]["cost_usd"] == 0.1
    assert lines[-1]["total_cost_usd"] == 0.1


@pytest.mark.parametrize("cost", [0, 0.125, 1])
def test_valid_child_cost_is_preserved(cost):
    assert batch._cost({"usage": {"total_cost_usd": cost}}) == cost


@pytest.mark.parametrize("total,warned", [("0.5", True), ("5", False)])
def test_a_total_too_small_for_the_limit_of_each_run_is_said_first(tmp_path, child, total, warned):
    _, _, said = run(tmp_path, "https://a.example\nhttps://b.example\n", "--max-cost", "1", "--max-total-cost", total)
    assert ("$0.25 for each of the 2 runs" in said) is warned


def test_budget_holds_what_runs_may_still_spend():
    budget = Budget(total=1.0, per_run=None, waiting=4)
    assert budget.share(0) == 0.25 and budget.share(1) == 0.25
    budget.settle(0, 0.05)
    assert budget.share(2) == 0.35
    budget.settle(1, None)  # it did not say: its whole share counts
    budget.settle(2, 0.70)
    assert budget.share(3) == 0.0


def test_small_shares_go_to_the_first_sites_and_can_be_reused():
    budget = Budget(total=0.025, per_run=None, waiting=6)
    assert budget.share(0) == budget.share(1) == 0.01
    budget.settle(0, 0.005)
    assert budget.share(2) == 0.01
    assert budget.share(3) == 0


def test_a_share_never_rounds_up_the_per_site_limit():
    budget = Budget(total=0.01, per_run=0.00001, waiting=2)
    assert budget.share(0) == 0.00001
    budget.settle(0, 0)
    assert budget.share(1) == 0.00001


@pytest.mark.parametrize(
    "total,paid,reason", [(0.005, 0, "cent"), (0.015, 0.01, "cent"), (0.01, 0.00999, "cent"), (0.01, 0.01, "has spent its budget")]
)
async def test_only_a_spent_budget_says_so(tmp_path, total, paid, reason, child):
    jobs = read_jobs("a.example\nb.example", "jobs")
    runs = batch.Batch(jobs, Options(None, None, True, 1, None, total), tmp_path, lambda _: None, lambda _: None)
    if paid:
        assert runs.budget.share(0) == 0.01
        runs.budget.settle(0, paid)
    await runs._run(1)
    assert reason in runs.results[1]["error"]
    assert runs.results[1]["cost_usd"] == 0


def test_a_parallel_batch_reuses_a_cent_held_by_a_free_run(tmp_path, child, monkeypatch):
    monkeypatch.setenv("CHILD_REPORTED_COST", "0")
    sites = "badcost.example\nb.example\nc.example"
    _, lines, _ = run(tmp_path, sites, "-j", "3", "--max-total-cost", "0.01")
    assert [(url, cost) for what, url, cost, *_ in child() if what == "start"] == [
        ("https://badcost.example", 0.01), ("https://b.example", 0.01)
    ]
    assert lines[2]["index"] == 2 and "has spent its budget" in lines[2]["error"]


def test_an_unpriced_run_keeps_its_share_and_the_batch_total_unknown(tmp_path, child, monkeypatch):
    monkeypatch.setenv("CHILD_REPORTED_COST", "null")
    _, lines, _ = run(tmp_path, "badcost.example\nb.example", "-j", "1", "--max-total-cost", "0.01")
    assert [url for what, url, *_ in child() if what == "start"] == ["https://badcost.example"]
    assert lines[0]["cost_usd"] is None and lines[-1]["total_cost_usd"] is None
    assert "has spent its budget" not in lines[1]["error"]


@pytest.mark.parametrize(("total", "runs"), [(0.03, 3), (0.05, 3), (1.0, 7), (200.0198, 2), (0.07, 7)])
def test_shares_never_add_up_to_more_than_the_budget(total, runs):
    budget = Budget(total=total, per_run=None, waiting=runs)
    shares = [budget.share(i) or 0.0 for i in range(runs)]
    assert all(share >= 0.01 for share in shares) and round(sum(shares), 6) <= total
    passed = [batch._command(Job("https://a.example", "p"), Options(None, None, True, 1, None, total), share)[-1] for share in shares]
    assert [float(option.removeprefix("--max-cost=")) for option in passed] == shares


def test_what_is_left_after_exact_costs_is_not_lost_to_rounding():
    budget = Budget(total=0.08, per_run=0.07, waiting=2)
    budget.share(0)
    budget.settle(0, 0.07)
    assert budget.share(1) == 0.01


def test_runs_that_would_each_start_opencode_get_an_address_of_their_own(monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        monkeypatch.setenv("OPENCODE_BASE_URL", f"http://127.0.0.1:{taken.getsockname()[1]}")
        assert batch._own_opencode_url() is None  # the runs use Claude
        context.config_manager.set("sdk", "opencode")
        first = batch._own_opencode_url()  # bound, but nothing listens
        assert first and first != os.environ["OPENCODE_BASE_URL"]
        taken.listen()
        assert batch._own_opencode_url() is None  # a server is up: they share it
    monkeypatch.setenv("OPENCODE_BASE_URL", "https://opencode.example.com")
    assert batch._own_opencode_url() is None


def test_a_spent_budget_starts_nothing_more(tmp_path, child):
    _, lines, _ = run(tmp_path, "https://a.example\nhttps://b.example", "-j", "1", "--max-total-cost", "0.05")
    assert [line.get("error_kind") for line in lines[:2]].count("budget_exceeded") == 1
    assert len([e for e in child() if e[0] == "start"]) == 1


def test_the_child_command_keeps_awkward_values_whole():
    command = batch._command.__wrapped__(Job("https://a.example", "--json then $(x)"), Options("m", "/out dir", True, 1, None, None), 0.5)
    assert "--prompt=--json then $(x)" in command and "--output-dir=/out dir" in command and "--max-cost=0.5" in command
    assert command[1:4] == ["-P", "-m", "reverse_api.cli"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP"])
def test_a_stopped_batch_leaves_no_run_and_keeps_their_results(tmp_path, child, name):
    sig = getattr(signal, name)
    # SIGTERM is tried with SIGINT ignored, as a shell leaves it for a job started with &.
    script = tmp_path / "go.py"
    script.write_text(
        textwrap.dedent(f"""
        import signal, sys
        signal.signal(signal.SIGINT, signal.{"default_int_handler" if sig == signal.SIGINT else "SIG_IGN"})
        from reverse_api.cli import batch
        from reverse_api.cli import main
        real = batch._command
        batch._command = lambda *a: [sys.executable, {str(tmp_path / "child.py")!r}, *real(*a)[4:]]
        main(["batch", {str(tmp_path / "sites.txt")!r}, "-p", "x", "-j", "2", "-o", {str(tmp_path / "out")!r}])
        """)
    )
    (tmp_path / "sites.txt").write_text("https://slow1.example\nhttps://slow2.example\nhttps://later.example\n")
    proc = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    deadline = time.time() + 30
    while time.time() < deadline and not len(child()) == 2:
        time.sleep(0.05)
    time.sleep(0.2)
    proc.send_signal(sig)
    lines = [json.loads(line) for line in proc.communicate(timeout=40)[0].splitlines()]
    assert proc.returncode == 1
    assert [line.get("error") for line in lines[:2]] == ["interrupted"] * 2
    assert lines[-1]["interrupted"] is True and lines[-1]["not_run"] == 1 and lines[-1]["total_cost_usd"] == 0.2
    for _, _, _, _, pid in child():
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_a_resumed_batch_runs_only_what_did_not_succeed(tmp_path, child):
    sites = '{"url": "a.example", "row": 7}\nhttps://fail.example\nhttps://b.example'
    _, first, _ = run(tmp_path, sites)
    results = Path(first[-1]["results_path"])
    results.write_text(results.read_text() + '{"event": "resu')  # as a killed batch leaves it
    _, second, _ = run(tmp_path, sites, "--resume", str(results))
    assert [line["url"] for line in second[:-1]] == ["https://fail.example"]
    assert second[-1]["skipped"] == 2 and second[-1]["total"] == 1
    joined = next(line for line in first if line["event"] == "result" and line["url"] == "https://a.example")
    assert joined["input"] == {"url": "a.example", "row": 7} and joined["cost_usd"] == 0.1 and joined["outcome"] == "ok"


@pytest.mark.parametrize(
    ("payload", "outcome"),
    [
        ({"status": "error", "error_kind": "budget_exceeded", "error": "x"}, "budget"),
        ({"status": "error", "error_kind": "network", "error": "x"}, "error"),
        ({"status": "ok", "report": {"outcome": "blocked", "reason": "captcha"}}, "blocked"),
        ({"status": "ok", "report": {"outcome": "ok"}, "warnings": [{"code": "incomplete_items", "message": "40 of 71"}]}, "partial"),
        ({"status": "error", "error": "no client", "report": {"outcome": "blocked", "reason": "403 for all"}}, "blocked"),
        ({"status": "error", "error": "no client", "report": {"outcome": "blocked", "blocked_by": "timeout"}}, "unreachable"),
        ({"status": "ok", "report": {"outcome": "blocked", "blocked_by": "site_down"}}, "unreachable"),
        ({"status": "ok", "report": {"outcome": "blocked", "blocked_by": "challenge"}}, "blocked"),
        ({"status": "error", "error": "no client", "report": {"outcome": "ok"}}, "error"),
        ({"status": "ok", "report": {"outcome": "ok"}, "warnings": [{"code": "completeness_unverified", "message": "6"}]}, "unverified"),
        ({"status": "ok", "report": None, "warnings": [{"code": "browser_failed", "message": "x"}]}, "partial"),
        ({"status": "ok", "report": {"outcome": "partial"}, "warnings": [{"code": "no_items", "message": "none"}]}, "empty"),
        (
            {"status": "ok", "report": {"outcome": "ok", "items": {"complete": True}}, "warnings": [{"code": "browser_failed", "message": "x"}]},
            "ok",
        ),
        ({"status": "ok", "report": {"outcome": "ok"}, "warnings": [{"code": "html_in_values", "message": "x"}]}, "ok"),
    ],
)
def test_the_outcome_is_the_agents_unless_the_numbers_disagree(payload, outcome):
    assert outcome_of(payload)[0] == outcome


@pytest.mark.parametrize(
    ("outcome", "counts"),
    [("ok", 1), ("partial", 1), ("unverified", 1), ("blocked", 0), ("unreachable", 0), ("not_found", 0), ("empty", 0)],
)
def test_a_client_that_brought_nothing_is_no_success(outcome, counts):
    row = {"event": "result", "status": "ok", "outcome": outcome, "url": "https://a.example", "prompt": "p", "input": {}}
    assert succeeded(row) is bool(counts)
    assert sum(finished_jobs(json.dumps(row)).values()) == counts


def test_a_site_listed_twice_is_skipped_as_often_as_it_succeeded(tmp_path, child):
    _, first, _ = run(tmp_path, "https://a.example")
    results = first[-1]["results_path"]
    _, second, _ = run(tmp_path, "https://a.example\nhttps://a.example", "--resume", results)
    assert len(second) == 2 and second[-1]["skipped"] == 1
    _, third, _ = run(tmp_path, "https://a.example", "--resume", results)
    assert len(third) == 1 and third[-1]["status"] == "ok" and Path(third[-1]["results_path"]).read_text() == ""


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
async def test_a_hung_run_takes_down_what_it_started_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "STOP_GRACE", 0.5)
    deaf = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('up', flush=True); time.sleep(60)"
    code = (
        "import signal, subprocess, sys, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        f"p = subprocess.Popen([sys.executable, '-c', {deaf!r}], start_new_session=True, stdout=subprocess.PIPE)\n"
        "p.stdout.readline(); print(p.pid, flush=True); time.sleep(60)"
    )
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, start_new_session=True)
    assert proc.stdout is not None
    pid = int(await proc.stdout.readline())
    await batch._stop(proc)
    for _ in range(40):  # init reaps it
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        await asyncio.sleep(0.05)
    pytest.fail("the worker is still running")


async def test_a_run_asked_to_stop_can_still_answer():
    """The same on Windows, where only Ctrl-Break reaches a run. As every engine does, the run waits in asyncio."""
    code = (
        "import asyncio, signal\n"
        "signal.signal(signal.SIGINT, signal.default_int_handler)\n"  # a test run started with & leaves it ignored
        "from reverse_api.cli.start import break_as_ctrl_c\n"
        "break_as_ctrl_c(); print('up', flush=True)\n"
        "try: asyncio.run(asyncio.sleep(60))\n"
        "except KeyboardInterrupt: print('answered', flush=True)"
    )
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", code, stdout=asyncio.subprocess.PIPE, **batch.NEW_PROCESS_GROUP)
    assert proc.stdout is not None
    assert (await proc.stdout.readline()).split() == [b"up"]
    await asyncio.sleep(0.5)
    await batch._stop(proc)
    assert (await proc.stdout.read()).split() == [b"answered"]


def test_the_tests_themselves_start_no_agent(tmp_path):
    said = CliRunner().invoke(main, ["batch", "-", "-p", "p", "-o", str(tmp_path / "runs")], input="https://a.example")
    assert said.exit_code == 1 and not list(tmp_path.glob("runs/messages/*"))


def test_a_production_child_reaches_the_agent_with_json_and_no_model(tmp_path):
    secret = fake_secret()
    job = Job("https://a.example", secret)
    command = batch._command.__wrapped__(job, Options(None, str(tmp_path), True, 1, None, None), None)
    env = {**os.environ, "RAE_ISOLATED": "1", "RAE_HOME": str(tmp_path)}
    done = subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    payload = json.loads(done.stdout)
    assert done.returncode == 1 and payload["error_kind"] == "config_invalid" and "in isolation yet" in payload["error"]
    assert payload["prompt"] is None and secret not in done.stdout + done.stderr


def test_batch_allows_spaces_in_the_same_parts_of_a_url_as_agent():
    url = "https://example.org/a b?q=c d"
    assert read_jobs(url, "jobs")[0].url == url
    with pytest.raises(ValueError, match="line 1"):
        read_jobs("https://bad host/a b", "jobs")
