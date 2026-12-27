"""`rae check` from end to end: a site on this machine, clients that call it as processes of their own."""

import json
import shutil
import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.runs import context
from reverse_api.runs.session import SessionManager
from tests.fake_secrets import fake_secret
from tests.fake_venv import ready_venv

RUN = "abc123def456"
JOBS = [
    {"id": n, "title": f"Job {n}", "price": 10.5 + n, "company": {"name": f"Firm {n}", "city": "Lyon"}, "tags": ["a"], "apply": f"/jobs/{n}"}
    for n in range(12)
]
BOT_PAGE = "<!DOCTYPE html><title>Just a moment...</title>"

# As clients are written: raises on a bad answer, prints the list.
PLAIN = """
import json, urllib.request
with urllib.request.urlopen({url!r}, timeout={timeout}) as answer:
    body = answer.read()
print(json.dumps(json.loads(body)["jobs"]))
"""
# Reports in its own words, with code 1 and nothing on stdout.
TIDY = """
import json, sys, urllib.error, urllib.request
try:
    answer = urllib.request.urlopen({url!r}, timeout={timeout})
    if "/login" in answer.url:
        sys.exit("error: sign-in required, the cookie has expired")
    print(json.dumps(json.loads(answer.read())))
except urllib.error.HTTPError as error:
    sys.exit(f"error: the site refused the request (got {{error.code}}, 3 tries)" if error.code < 500 else f"error: HTTP {{error.code}}")
"""
# Says what went wrong on the side and gives an empty list.
QUIET = """
import json, sys, urllib.request
jobs = []
try:
    jobs = json.loads(urllib.request.urlopen({url!r}, timeout={timeout}).read())["jobs"]
except Exception as error:
    print(f"warning: {{error}}", file=sys.stderr)
print(json.dumps(jobs))
"""
NODE = """
fetch({url!r}).then((answer) => answer.json()).then((data) => console.log(JSON.stringify(data.jobs.map((job) => ({{...job}})))));
"""


class Site:
    def __init__(self):
        self.answer = (200, {}, {"total": 12, "jobs": JOBS})
        self.wait = threading.Event()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                status, headers, body = (200, {}, "<h1>Sign in</h1>") if self.path == "/login" else site.answer
                if status == "silent":
                    site.wait.wait(20)
                    return
                raw = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/jobs"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.wait.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def site():
    held = Site()
    yield held
    held.close()


@pytest.fixture
def check(tmp_path, request):
    """Runs `check` on a client made from a template, against the site or another address."""
    history = SessionManager(tmp_path / "history.json")
    folder = tmp_path / "scripts" / RUN
    folder.mkdir(parents=True)
    history.add_run(RUN, "the jobs api", mode="agent")
    venv = MagicMock(is_ready=True, python=sys.executable, dir=tmp_path)

    def run(template=PLAIN, *args, url=None, name="api_client.py", timeout=10, as_json=True):
        for old in folder.iterdir():
            old.unlink()
        history.update_run(RUN, paths={"script_path": str(folder / name)})
        if url is None and "{url" in template:
            url = request.getfixturevalue("site").url
        (folder / name).write_text(template.format(url=url, timeout=timeout))
        result = CliRunner().invoke(main, ["check", RUN, *(["--json"] if as_json else []), *args])
        assert result.exception is None or isinstance(result.exception, SystemExit), result.output
        return (result.exit_code, json.loads(result.stdout)) if as_json else (result.exit_code, result.stdout)

    with (
        patch("reverse_api.runs.context.session_manager", history),
        patch("reverse_api.runs.context.config_manager", MagicMock(get={"output_dir": str(tmp_path)}.get)),
        patch("reverse_api.cli.run.SharedVenv.under", return_value=venv),
    ):
        yield run


def _jobs(**changes):
    return [{**job, **{name: change(job) if callable(change) else change for name, change in changes.items()}} for job in JOBS]


def test_the_life_of_a_site_raises_no_alarm(site, check):
    assert check()[1]["status"] == "ok"
    new = {**JOBS[0], "id": 99, "title": "New"}
    for jobs, added, removed in [
        (JOBS, 0, 0),
        (JOBS[::-1], 0, 0),
        (_jobs(price=lambda job: job["price"] * 3), 0, 0),
        ([*JOBS[2:], new], 1, 2),
        (JOBS[:7], 2, 6),
        (_jobs(remote=True), 5, 0),
    ]:
        site.answer = (200, {}, {"jobs": jobs})
        code, result = check()
        assert (code, result["status"], result["findings"], result["added"], result["removed"]) == (0, "ok", [], added, removed)


def test_an_answer_that_broke_is_changed_and_says_how(site, check):
    check()
    for jobs, code in [
        ([{("name" if key == "title" else key): value for key, value in job.items()} for job in JOBS], "field_gone"),
        (_jobs(title=""), "field_gone"),
        (_jobs(title="undefined"), "field_gone"),
        (_jobs(title="Access restricted"), "field_same"),
        (_jobs(price="on request"), "field_changed"),
        (_jobs(company={"name": None, "city": "Lyon"}), "field_gone"),
        (_jobs(company="Firm"), "field_gone"),
        (JOBS[:3], "fewer_items"),
        ([], "no_items"),
    ]:
        site.answer = (200, {}, {"jobs": jobs})
        exit_code, result = check()
        assert (exit_code, result["status"]) == (1, "changed") and code in [f["code"] for f in result["findings"]], (jobs[:1], result)
    site.answer = (200, {}, {"jobs": JOBS})
    assert check()[1]["added"] == 0  # none of these became the good answer


@pytest.mark.parametrize("template", [PLAIN, TIDY, QUIET], ids=["plain", "tidy", "quiet"])
def test_a_site_that_refuses_or_is_down_is_told_apart(site, check, template):
    for status, headers, said in [
        (401, {}, "blocked"),
        (403, {}, "blocked"),
        (429, {"Retry-After": "30"}, "blocked"),
        (500, {}, "unreachable"),
        (503, {}, "unreachable"),
    ]:
        site.answer = (status, headers, BOT_PAGE)
        code, result = check(template)
        assert (code, result["status"]) == (1, said) and str(status) in result["error"], (status, result)


@pytest.fixture
def down():
    """An address nothing listens on."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{free.getsockname()[1]}/"


def test_a_site_that_does_not_answer_is_unreachable(site, check, down):
    assert check(url=down)[1]["status"] == "unreachable"
    site.answer = ("silent", {}, "")
    assert check(timeout=0.3)[1]["status"] == "unreachable"
    assert check(QUIET, url=down)[1]["status"] == "unreachable"


def test_a_page_in_place_of_json_is_named(site, check):
    check()
    site.answer = (200, {}, "<!DOCTYPE html><h1>We are moving</h1>")
    code, result = check()
    assert (code, result["status"], [f["code"] for f in result["findings"]]) == (1, "failed", ["not_json"])
    assert result["compared_with"]  # it answered well before
    site.answer = (302, {"Location": "/login"}, "")
    assert check(TIDY)[1]["status"] == "blocked"


def test_an_address_that_is_gone_is_named(site, check):
    site.answer = (404, {}, "")
    assert [f["code"] for f in check()[1]["findings"]] == ["not_found"]


def test_an_answer_of_another_form_is_named(site, check):
    site.answer = (200, {}, JOBS)
    _, result = check()
    assert (result["status"], [f["code"] for f in result["findings"]]) == ("failed", ["unexpected_answer"])
    assert result["error"].startswith("TypeError")


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_a_javascript_client_is_judged_as_a_python_one(site, check, down):
    assert check(NODE, name="api_client.js")[1]["count"] == 12
    site.answer = (200, {}, "<!DOCTYPE html><h1>We are moving</h1>")
    _, result = check(NODE, name="api_client.js")
    assert "not valid JSON" in result["error"] and [f["code"] for f in result["findings"]] == ["not_json"]
    site.answer = (200, {}, BOT_PAGE)
    assert check(NODE, name="api_client.js")[1]["status"] == "blocked"
    site.answer = (200, {}, {"items": JOBS})
    _, result = check(NODE, name="api_client.js")
    assert result["error"].startswith("TypeError") and [f["code"] for f in result["findings"]] == ["unexpected_answer"]
    assert check(NODE, name="api_client.js", url=down)[1]["status"] == "unreachable"


def test_a_client_that_needs_arguments_says_so(check):
    needy = "import argparse\nparser = argparse.ArgumentParser()\nparser.add_argument('--city', required=True)\nparser.parse_args()\nprint([1])\n"
    code, result = check(needy)
    assert (code, result["error_kind"]) == (2, "misuse") and "--city" in result["error"] and "after --" in result["error"]
    assert check(needy, "--", "--city", "Lyon")[1]["status"] == "ok"


def test_logs_beside_the_answer_are_no_trouble(check):
    logs = "print('[INFO] page 1')\nprint('[1] of 2')\nprint({answer})\nprint('done in 2 s')\n"
    assert check(logs.replace("{answer}", repr(json.dumps(JOBS, indent=1)).replace("{", "{{").replace("}", "}}")))[1]["count"] == 12
    code, result = check("print('[INFO] page 1')\nprint('[1] of 2')\n")
    assert (code, result["error_kind"]) == (2, "misuse")


def test_a_very_long_answer_is_read(check):
    many = "import json\nprint(json.dumps([{{'id': n, 'text': 'x' * 400}} for n in range(20_000)]))\n"
    assert check(many)[1]["count"] == 20_000
    assert check(many)[1]["removed"] == 0


def test_an_error_printed_as_the_answer_is_no_good_answer(check):
    code, result = check("print('{{\"error\": \"HTTP 403: Forbidden\", \"status\": 403}}')\n")
    assert (code, result["status"]) == (1, "blocked")
    assert check()[1]["compared_with"] is None


def test_an_empty_first_answer_repeats_the_client_and_may_be_accepted(site, check):
    empty = "import sys\nprint('note: the site lists no open job', file=sys.stderr)\nprint('[]')\n"
    code, result = check(empty)
    assert (code, result["status"]) == (1, "failed") and "lists no open job" in result["error"] and "--accept" in result["error"]
    assert check(empty, "--accept")[1]["status"] == "ok"
    assert check(empty)[1]["status"] == "ok"
    assert check()[1]["count"] == 12


def test_an_expired_cookie_is_a_refusal_and_is_not_shown(check):
    cookie = fake_secret()
    template = f"import sys\nsys.exit('error: the session has expired, renew SESSION_COOKIE={cookie}')\n"
    _, result = check(template)
    assert result["status"] == "blocked" and cookie not in json.dumps(result)


def test_what_a_person_reads(site, check):
    check(as_json=False)
    site.answer = (200, {}, {"jobs": []})
    code, said = check(as_json=False)
    assert code == 1 and "changed" in said and "no item came back, 12 did before" in said and "--accept" in said
    site.answer = (403, {}, "")
    assert "It last answered well on" in check(as_json=False)[1]


@pytest.mark.skipif(sys.platform == "win32", reason="stands in for the shared venv with a shell script")
def test_two_checks_at_once_leave_one_whole_past(site, app_dir):
    """The command as a user runs it, twice, in processes of its own."""
    venv = ready_venv(app_dir / "runs" / ".venv")
    venv.python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    for tool in (venv.python, venv.pip):
        tool.chmod(0o755)
    script = app_dir / "runs" / "scripts" / RUN / "api_client.py"
    script.parent.mkdir(parents=True)
    script.write_text(PLAIN.format(url=site.url, timeout=10))
    context.session_manager.add_run(RUN, "the jobs api", mode="agent", paths={"script_path": str(script)})
    command = [sys.executable, "-m", "reverse_api.cli", "check", RUN, "--json"]
    both = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
    said = [process.communicate(timeout=90) for process in both]
    assert [json.loads(out)["status"] for out, _ in said] == ["ok", "ok"], said
    (past,) = (app_dir / "runs" / "checks" / RUN).iterdir()
    assert json.loads(past.read_text())["shape"]["count"] == 12


@pytest.mark.parametrize(("detached", "wait"), [(False, 60), (True, 60), (True, 2)])
def test_a_client_that_never_ends_is_stopped_with_what_it_started(tmp_path, detached, wait):
    import os
    import time

    from reverse_api.system.processes import run_within

    child = tmp_path / "child"
    options = "creationflags=subprocess.CREATE_NEW_PROCESS_GROUP" if sys.platform == "win32" else "start_new_session=True"
    code = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], {options if detached else ''})\n"
        f"open({str(child)!r}, 'w').write(str(p.pid)); print('page 1', flush=True); time.sleep({wait})\n"
    )
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as stopped:
        run_within([sys.executable, "-c", code], 5, cwd=str(tmp_path), env=dict(os.environ))
    assert stopped.value.output.strip() == b"page 1" and time.monotonic() - started < 40
    pid = int(child.read_text())
    if sys.platform == "win32":
        import _winapi

        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # synchronize
        except OSError as error:
            assert error.winerror == 87  # the process no longer exists
        else:
            try:
                assert _winapi.WaitForSingleObject(handle, 10_000) == _winapi.WAIT_OBJECT_0
            finally:
                _winapi.CloseHandle(handle)
        return
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.1)
    pytest.fail("the process the client started is still there")


@pytest.mark.parametrize(("said", "status"), [("page 3 of 90", "failed"), ("error: HTTP 403, trying again", "blocked")])
def test_a_client_out_of_time_says_so_and_what_it_met(check, said, status):
    stuck = f"import sys, time\nprint({said!r}, file=sys.stderr, flush=True)\ntime.sleep(60)\n"
    code, result = check(stuck, "--timeout", "4")
    assert code == 1 and result["status"] == status and result["count"] is None
    assert "still running after 4 s" in result["error"] and said in result["error"]
