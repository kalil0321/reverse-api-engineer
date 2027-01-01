"""`rae check`: a client run again and compared with its last good answer."""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from reverse_api.checks.health import shape_of
from reverse_api.cli import main
from reverse_api.runs import context
from reverse_api.runs.session import SessionManager
from tests.fake_secrets import fake_secret
from tests.test_check_health import JOBS

RUN = "abc123def456"


def test_the_fields_beside_a_list_are_watched(client):
    product = {"name": "Chair", "price": 5, "brand": "Acme", "reviews": JOBS}
    client(product)
    assert client({**product, "price": 9, "brand": None})[1]["status"] == "ok"  # one alone may go, as a page's next cursor does
    client(product)
    _, result = client({**product, "price": None, "brand": None})
    assert [f["message"] for f in result["findings"]] == ["brand, price are empty beside the list"]


@pytest.mark.parametrize(
    "wrap",
    [
        lambda jobs: {"data": {"jobs": jobs}},
        lambda jobs: {"by": {str(n): job for n, job in enumerate(jobs)}},
        lambda jobs: {"数据": {"items": jobs}},
        lambda jobs: {"結果": {"商品": jobs}},
        lambda jobs: {"بيانات": {"items": jobs}},
    ],
)
def test_a_list_deeper_in_the_answer_is_followed(client, wrap):
    assert client(wrap(JOBS))[1]["count"] == 10
    assert client(wrap(JOBS[:9]))[1]["removed"] == 1
    assert [f["code"] for f in client(wrap(JOBS[:2]))[1]["findings"]] == ["fewer_items"]
    assert [f["code"] for f in client(wrap([]))[1]["findings"]] == ["no_items"]


@pytest.fixture
def client(tmp_path):
    """Sets what the run's client prints, and runs `check` on it."""
    history = SessionManager(tmp_path / "history.json")
    folder = tmp_path / "scripts" / RUN
    folder.mkdir(parents=True)
    history.add_run(RUN, "the jobs api", mode="agent", paths={"script_path": str(folder / "api_client.py")})
    venv = MagicMock(is_ready=True, python=sys.executable, dir=tmp_path)

    def check(items, *args, code=0, stderr=""):
        printed = items if isinstance(items, str) else json.dumps(items)
        (folder / "api_client.py").write_text(f"import sys\nprint({printed!r})\nprint({stderr!r}, file=sys.stderr)\nsys.exit({code})\n")
        result = CliRunner().invoke(main, ["check", RUN, "--json", *args])
        return result.exit_code, json.loads(result.stdout)

    with (
        patch("reverse_api.runs.context.session_manager", history),
        patch("reverse_api.runs.context.config_manager", MagicMock(get={"output_dir": str(tmp_path)}.get)),
        patch("reverse_api.cli.run.SharedVenv.under", return_value=venv),
    ):
        yield check


def test_check_defaults_to_the_recorded_client_and_file_overrides_it(client, tmp_path):
    folder = tmp_path / "scripts" / RUN
    recorded = folder / "jobs.py"
    recorded.write_text("print('[1, 2]')")
    context.session_manager.update_run(RUN, paths={"script_path": str(recorded)})
    for name in ("cli.py", "mcp_server.py", "example.py"):
        (folder / name).write_text("print('[3]')")
    code, result = client(JOBS)
    assert (code, result["script_path"], result["count"]) == (0, str(recorded), 2)
    code, other = client(JOBS, "--file", "example.py")
    assert (code, other["script_path"], other["count"], other["compared_with"]) == (0, str(folder / "example.py"), 1, None)
    run = CliRunner().invoke(main, ["run", RUN, "--json"])
    assert run.exit_code == 1 and "--file" in json.loads(run.stdout)["error"]


def test_a_missing_recorded_client_does_not_silently_run_another_file(client, tmp_path):
    context.session_manager.update_run(RUN, paths={"script_path": str(tmp_path / "scripts" / RUN / "missing.py")})
    code, result = client(JOBS)
    assert (code, result["error_kind"]) == (2, "misuse") and "missing.py" in result["error"]
    assert client(JOBS, "--file", "api_client.py")[0] == 0


def test_losing_half_the_items_keeps_the_last_good_count(client):
    client(JOBS)
    for _ in range(2):
        code, result = client(JOBS[:5])
        assert (code, result["status"], result["removed"]) == (1, "changed", 5)
        assert [f["code"] for f in result["findings"]] == ["fewer_items"]
    code, result = client(JOBS[:6])
    assert (code, result["status"], result["removed"], result["findings"]) == (0, "ok", 4, [])
    assert client(JOBS[:6])[1]["removed"] == 0


@pytest.mark.parametrize(("items", "exit_code"), [([1, 2], 0), (["a", "b"], 1)])
def test_a_smaller_loss_is_visible_even_without_ids(client, tmp_path, items, exit_code):
    client([1, 2, 3, 4])
    code, result = client([1, 2, 3])
    assert (code, result["status"], result["previous_count"], result["count"], result["removed"]) == (0, "ok", 4, 3, None)
    (tmp_path / "scripts" / RUN / "api_client.py").write_text(f"print({json.dumps(items)!r})")
    shown = CliRunner().invoke(main, ["check", RUN])
    assert shown.exit_code == exit_code and "2 items, down from 3" in shown.stdout


def test_a_site_that_changed_stays_changed_until_it_is_accepted(client):
    code, first = client(JOBS)
    assert (code, first["status"], first["compared_with"]) == (0, "ok", None)
    bare = [{"title": job["title"], "url": job["url"]} for job in JOBS]
    for _ in range(2):  # a break is not taken as the new normal
        code, broken = client(bare)
        assert (code, broken["status"]) == (1, "changed") and [f["code"] for f in broken["findings"]] == ["field_gone"]
    code, accepted = client(bare, "--accept")
    assert (code, accepted["status"]) == (0, "ok")
    assert client(bare)[1]["findings"] == []


def test_new_items_are_given_and_the_last_good_answer_moves_on(client):
    client(JOBS)
    more = [*JOBS, {"title": "New", "url": "https://a.example/new", "salary": 1}]
    code, result = client(more)
    assert code == 0 and (result["added"], result["removed"], result["new_items"]) == (1, 0, more[-1:])
    assert client(more)[1]["added"] == 0


def test_each_set_of_arguments_has_its_own_past(client):
    client(JOBS)
    code, result = client(JOBS[:2], "--", "--limit", "2")
    assert code == 0 and result["compared_with"] is None


@pytest.mark.parametrize(
    ("printed", "exit_code", "stderr", "code", "status"),
    [("", 1, "HTTP 403", 1, "blocked"), ("", 1, "timed out", 1, "unreachable"), ("[]", 0, "", 1, "failed"), ("all done", 0, "", 2, "failed")],
)
def test_what_is_no_answer_is_never_kept(client, printed, exit_code, stderr, code, status):
    got, result = client(printed, code=exit_code, stderr=stderr)
    assert (got, result["status"]) == (code, status) and result["error"]
    assert client(JOBS)[1]["compared_with"] is None


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        ({"error": "HTTP 403 forbidden"}, "blocked"),
        ({"error": "timed out"}, "unreachable"),
        ({"error": "no such market"}, "failed"),
        ({"errors": [{"message": "invalid request"}]}, "failed"),
    ],
)
def test_an_error_alone_is_never_a_reference_even_on_exit_zero(client, answer, status):
    code, result = client(answer)
    assert (code, result["status"], result["count"]) == (1, status, None) and result["error"]
    assert client({"jobs": JOBS})[1]["compared_with"] is None
    code, result = client(answer, "--accept")
    assert (code, result["status"]) == (1, status)
    assert client({"jobs": JOBS})[1]["removed"] == 0


def test_a_record_can_have_an_error_field(client):
    code, result = client({"id": 1, "error": "HTTP 403 forbidden"})
    assert (code, result["status"], result["count"]) == (0, "ok", 1)


def test_a_structured_error_is_classified_without_printing_its_contents(client):
    secret = fake_secret()
    code, result = client({"error": {"status": 403, "token": secret}})
    assert (code, result["status"]) == (1, "blocked")
    assert result["error"] and secret not in json.dumps(result)


def test_the_same_list_is_read_even_when_it_is_empty(client):
    client({"jobs": JOBS[:1], "tags": ["a", "b"]})
    code, result = client({"jobs": [], "tags": ["a", "b"]})
    assert (code, result["status"]) == (1, "changed") and [f["code"] for f in result["findings"]] == ["no_items"]
    client({"jobs": [], "tags": ["a", "b"]}, "--accept")
    assert client({"jobs": JOBS, "tags": ["a", "b"]})[1]["count"] == len(JOBS)


def test_an_accepted_list_may_have_another_name(client):
    client({"jobs": JOBS})
    assert client({"results": JOBS})[1]["status"] == "changed"
    assert client({"results": JOBS}, "--accept")[1]["count"] == len(JOBS)
    assert client({"results": JOBS})[1]["status"] == "ok"


def test_a_single_record_a_line_is_still_a_record(client):
    records = [{"id": n, "tags": ["x"]} for n in range(2)]
    client("\n".join(json.dumps(r) for r in records))
    code, result = client(json.dumps(records[0]))
    assert (code, result["status"], result["count"], result["removed"]) == (1, "changed", 1, 1)
    assert [f["code"] for f in result["findings"]] == ["fewer_items"]
    client(json.dumps(records[0]), "--accept")
    assert client(json.dumps(records[0]))[1]["findings"] == []


def test_a_cookie_in_an_error_is_not_shown(client):
    secret = fake_secret()
    assert secret not in json.dumps(client("", code=1, stderr=f"HTTP 403 Cookie: sessionid={secret}")[1])


def test_an_address_in_an_error_keeps_only_its_origin(client):
    _, result = client("", code=1, stderr=f"HTTP 403 for https://a.example/jobs?token={fake_secret()}")
    assert result["status"] == "blocked" and result["error"] == "HTTP 403 for https://a.example"
    _, result = client({"error": f"HTTP 403 for https://a.example/jobs?token={fake_secret()}"})
    assert result["status"] == "blocked" and result["error"] == "HTTP 403 for https://a.example"


@pytest.mark.parametrize(
    "kept",
    [
        "{",
        pytest.param("[" * 100_000, id="too deep"),
        "[]",
        pytest.param('{"at": "x"}', id="no shape"),
        pytest.param(json.dumps({"shape": shape_of(JOBS)}), id="no date"),
        *(
            pytest.param(json.dumps({"at": "x", "shape": {k: v for k, v in shape_of(JOBS).items() if k != missing}}), id=f"no {missing}")
            for missing in ("count", "listed_in", "id_field", "ids", "fields")
        ),
        '{"at": "x", "shape": {"count": 1, "fields": {}}}',
        '{"at": "x", "shape": {}}',
        '{"at": "x", "shape": {"count": 1, "fields": {}, "ids": []}}',
        '{"at": "x", "shape": {"count": -1, "listed_in": null, "id_field": null, "ids": [], "fields": {}}}',
        '{"at": "x", "shape": {"count": 0, "listed_in": null, "id_field": null, "ids": [], "fields": {"title": {"text": 0}}}}',
        '{"at": "x", "shape": {"count": 0, "listed_in": null, "id_field": null, "ids": [], "fields": {"title": {}}}}',
        '{"at": "x", "shape": {"count": 1, "listed_in": null, "id_field": null, "ids": [], "fields": {"title": {"text": 2, "number": -1}}}}',
    ],
)
def test_a_damaged_past_is_no_past(client, tmp_path, kept):
    client(JOBS)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    past.write_text(kept)
    code, result = client(JOBS)
    assert (code, result["status"], result["compared_with"]) == (0, "ok", None)


def test_items_that_hold_nothing_are_no_good_answer(client):
    code, result = client([{"title": None, "url": ""}] * 3)
    assert (code, result["status"], result["error"]) == (1, "failed", "every field of every item is empty")
    assert client(JOBS)[1]["compared_with"] is None


def test_a_past_that_cannot_be_written_fails_the_check(client, tmp_path):
    (tmp_path / "checks").write_text("")
    code, result = client(JOBS)
    assert (code, result["status"], result["count"]) == (1, "failed", 10) and "could not be kept" in result["error"]
    code, result = client(JOBS, "--accept")
    assert (code, result["status"], result["error_kind"]) == (1, "failed", "permission_denied")
    assert "kept as the answer" not in CliRunner().invoke(main, ["check", RUN]).output


def test_a_past_of_the_first_version_raises_no_alarm(client, tmp_path):
    """Its fields stop at the first level, and a text that stands for nothing counts as filled."""
    answer = {"data": {"name": "Chair", "price": 5}, "note": "undefined"}
    first = {"count": 1, "listed_in": None, "fields": {"data": {"object": 1}, "note": {"text": 1}}, "id_field": None, "ids": []}
    client(answer)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    past.write_text(json.dumps({"at": "2026-01-02T03:04:05", "shape": first}))
    assert [f["code"] for f in client({"note": "undefined"})[1]["findings"]] == ["field_gone"]
    code, result = client(answer)
    assert (code, result["status"], result["compared_with"]) == (0, "ok", "2026-01-02T03:04:05")
    kept = json.loads(past.read_text())["shape"]
    assert kept["version"] == 3 and "data.name" in kept["fields"]


def test_a_past_of_a_later_version_is_not_read(client, tmp_path):
    client(JOBS)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    entry = json.loads(past.read_text())
    entry["shape"]["version"] = 99
    past.write_text(json.dumps(entry))
    assert client(JOBS)[1]["compared_with"] is None


@pytest.mark.parametrize("answer", [
    {"errors": [{"message": "HTTP 403"}]},
    {"data": None, "errors": ["HTTP 403"]},
    {"error": {"message": "HTTP 403"}},
    {"error": True, "message": "HTTP 403"},
    {"error": "HTTP 403", "timestamp": 1, "request_id": "x"},
    {"error": "HTTP 403", "region": "eu", "attempts": 3, "timestamp": 1},
    [{"error": "HTTP 403", "id": 1}, {"error": "HTTP 403", "id": 2}],
])  # fmt: skip
def test_an_answer_that_is_only_an_error_is_never_a_good_one(client, answer):
    code, result = client(answer)
    assert (code, result["status"]) == (1, "blocked") and "HTTP 403" in result["error"]
    assert client(JOBS)[1]["compared_with"] is None


def test_errors_are_not_counted_as_items(client):
    answer = {"jobs": JOBS[:1], "errors": [{"message": "page 2 was skipped"}, {"message": "page 3 was skipped"}]}
    code, result = client(answer)
    assert (code, result["status"], result["count"]) == (0, "ok", 1)


def test_a_record_with_a_word_on_what_it_lacks_is_an_answer(client):
    assert client({"name": "Chair", "price": 5, "error": "no picture"})[1]["status"] == "ok"


@pytest.mark.parametrize("answer", [
    {"data": {"a/b": [{"id": 1}, {"id": 2}]}},
    {"a~1b/*": [{"id": 1}, {"id": 2}]},
    {"a.b": 1, "a": {"b": 2}},
    {"a\\.b": 1, "a.b": 2, "a": {"b": 3, "": 4}},
])  # fmt: skip
def test_the_same_answer_is_the_same_whatever_its_keys(client, answer):
    client(answer)
    code, result = client(answer)
    assert (code, result["status"], result["findings"]) == (0, "ok", []) and result["compared_with"]


def test_a_past_of_the_second_version_raises_no_alarm(client, tmp_path):
    """It joined names as they were, and forgot nothing else that is known now."""
    answer = {"total.all": 3, "page": 1, "data": {"a/b": [{"id": n, "price.eur": n + 1} for n in range(6)]}}
    client(answer)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    shape = json.loads(past.read_text())["shape"]
    shape |= {"version": 2, "listed_in": "data/a/b", "fields": {"id": {"number": 6}, "price.eur": {"number": 6}}}
    past.write_text(json.dumps({"at": "2026-01-02T03:04:05", "shape": shape}))
    code, result = client(answer)
    assert (code, result["compared_with"], result["findings"], result["count"]) == (0, "2026-01-02T03:04:05", [], 6)
    kept = json.loads(past.read_text())["shape"]
    assert (kept["version"], kept["listed_in"]) == (3, "data/a~1b")


@pytest.mark.parametrize(("said", "status"), [("HTTP 403", "blocked"), ("connection timed out", "unreachable"), ("error: no key", "failed")])
def test_an_empty_answer_after_an_error_is_never_accepted(client, said, status):
    code, result = client([], "--accept", stderr=said)
    assert (code, result["status"]) == (1, status) and said in result["error"] and "--accept does not take" in result["error"]
    client(JOBS)
    assert client([], "--accept", stderr=said)[0] == 1
    assert client(JOBS)[1]["added"] == 0
    assert client([], "--accept", stderr="0 errors, the site lists no job")[1]["status"] == "ok"


def test_an_error_beside_the_items_is_no_failure(client):
    assert client({"data": {"jobs": JOBS}, "errors": [{"message": "one page was skipped"}]})[1]["count"] == 10


def test_a_past_kept_before_texts_were_counted_is_still_read(client, tmp_path):
    client(JOBS)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    entry = json.loads(past.read_text())
    del entry["shape"]["version"], entry["shape"]["texts"], entry["shape"]["around"]
    past.write_text(json.dumps(entry))
    assert client(JOBS)[1]["compared_with"]


def test_an_empty_answer_with_a_refusal_beside_it_is_a_refusal(client):
    client(JOBS)
    _, result = client([], stderr="warning: HTTP Error 403: Forbidden")
    assert (result["status"], result["error"]) == ("blocked", "the client returned no items; it said: warning: HTTP Error 403: Forbidden")


def test_a_run_that_does_not_exist_is_misuse(client):
    result = CliRunner().invoke(main, ["check", "nosuchrun", "--json"])
    assert result.exit_code == 2 and json.loads(result.stdout)["error_kind"] == "misuse"


def test_a_client_that_prints_a_table_is_pointed_to_its_json_option(tmp_path):
    from reverse_api.cli.check import _judge

    script = tmp_path / "api_client.py"
    ran = {"run_id": RUN, "script_path": str(script), "returncode": 0, "stdout": "Job 1\t1000\n", "stderr": "1 job\n"}
    hint = f"reverse-api-engineer check {RUN} -- --json"
    script.write_text('parser.add_argument("--json", action="store_true")\n')
    assert hint in _judge(ran, (), False)["error"] and hint not in _judge(ran, ("--json",), False)["error"]
    script.write_text("print('Job 1')\n")
    assert hint not in _judge(ran, (), False)["error"]


@pytest.mark.parametrize("tag", ["[1/3]", "[*]", "[+]", "[page 1]", "[INFO]:", "[2026-12-28 10:00:00,123]", "[12:00:01] [INFO]"])
def test_progress_after_a_tag_in_brackets_does_not_hide_the_answer(client, tag):
    answer = json.dumps(JOBS, indent=2)
    code, result = client(f"{tag} Fetching jobs\n{answer}\n{tag} Done")
    assert (code, result["status"], result["count"]) == (0, "ok", 10)
    # A list cut short, or with more behind it, is no log line.
    for broken in (f"{tag} Fetching jobs\n{answer[:-1]}", f"{tag} Fetching jobs\n[1, 2]\n[3, 4] trailing"):
        code, result = client(broken)
        assert (code, result["status"], result["error_kind"]) == (2, "failed", "misuse")


@pytest.mark.parametrize("said", ["[{}/3] Fetching", "Fetching page {}"])
def test_pages_printed_one_by_one_among_logs_all_count(client, said):
    pages = [JOBS[:6], JOBS[6:], []]
    code, result = client("\n".join(f"{said.format(at)}\n{json.dumps(page)}" for at, page in enumerate(pages, 1)))
    assert (code, result["status"], result["count"]) == (0, "ok", 10)
    code, result = client(f"{said.format(1)}\n{json.dumps(pages[0])}\n{said.format(2)}\nno more jobs")
    assert (result["previous_count"], result["count"]) == (10, 6)


def test_pages_printed_one_a_line_all_count(client):
    code, result = client("\n".join(json.dumps(page) for page in (JOBS[:6], JOBS[6:], [])))
    assert (code, result["status"], result["count"]) == (0, "ok", 10)


@pytest.mark.parametrize("before", [JOBS[:3], [{"step": "sign in"}], [1, 2]])
def test_a_list_printed_before_the_answer_is_not_added_to_it(client, before):
    code, result = client(f"[1/2] Started\n{json.dumps(before)}\n[2/2] Done\n{json.dumps(JOBS)}")
    assert (code, result["status"], result["count"]) == (0, "ok", 10)


def test_a_client_that_prints_text_is_told_how_to_print_json(client, tmp_path):
    code, result = client("Found 10 jobs")
    assert (code, result["status"], result["error_kind"]) == (2, "failed", "misuse")
    assert "did not print JSON" in result["error"] and "a new `agent` run" in result["error"]
    context.session_manager.update_run(RUN, paths={"har_dir": str(tmp_path)})
    (tmp_path / "recording.har").write_text("{}")
    assert f'engineer {RUN} -p "print the result as JSON' in client("Found 10 jobs")[1]["error"]


@pytest.mark.parametrize("label", ["token: ", ""])
def test_check_hides_numeric_credentials_in_the_terminal_and_json(client, tmp_path, label):
    token = str(int(fake_secret("") + fake_secret(""), 16))[:18]
    (tmp_path / "scripts" / RUN / ".env").write_text(f"SITE_TOKEN={token}\n")
    code, result = client({"error": f"HTTP 403 {label}{token}"})
    assert (code, result["status"]) == (1, "blocked") and token not in json.dumps(result)
    shown = CliRunner().invoke(main, ["check", RUN])
    assert shown.exit_code == 1 and "blocked" in shown.stdout and token not in shown.stdout
    assert token not in json.dumps(client("", code=1, stderr=f"access denied {token}")[1])


def test_a_site_error_cannot_echo_an_unknown_credential(client):
    secret = fake_secret()
    for words in (f"HTTP 403 token: {secret}", f"HTTP 403 {secret}", {"status": 403, "detail": f"HTTP 403 {secret}"}):
        code, result = client({"error": words})
        assert (code, result["status"]) == (1, "blocked") and secret not in json.dumps(result)


def test_a_session_key_is_neither_kept_nor_named_in_a_finding(client, tmp_path):
    secret = "".join(chr(97 + int(c, 16)) for c in fake_secret("") + fake_secret(""))
    assert client([{"sessions": {secret: True}}])[0] == 0
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    assert secret not in past.read_text()
    assert client([{"sessions": {fake_secret(): True}}])[0] == 0
    entry = json.loads(past.read_text())
    entry["shape"]["fields"] = {f"sessions.{secret}": {"boolean": 1}}
    past.write_text(json.dumps(entry))
    code, result = client([{"id": 1}])
    assert code == 1 and result["findings"] and secret not in json.dumps(result)


@pytest.mark.parametrize("accept", [(), ("--accept",)])
def test_an_empty_alternative_does_not_hide_the_answer(client, accept):
    answer = {"data": [{"id": 1}], "hits": []}
    code, result = client(answer, *accept)
    assert (code, result["count"]) == (0, 1)
    assert client({"data": [{"id": 2}], "hits": []})[1]["added"] == 1


def test_even_a_short_list_keeps_its_baseline_after_a_large_loss(client):
    client(JOBS[:4])
    for size in (1, 2):
        code, result = client(JOBS[:size])
        assert (code, result["status"], result["previous_count"]) == (1, "changed", 4)
        assert [f["code"] for f in result["findings"]] == ["fewer_items"]


@pytest.mark.parametrize("compilation", [3, 6])
def test_compiling_and_running_share_one_timeout(client, tmp_path, monkeypatch, compilation):
    import subprocess

    now = 0
    budgets = []

    def step(cmd, seconds, **kwargs):
        nonlocal now
        budgets.append(seconds)
        now += compilation
        return subprocess.CompletedProcess(cmd, 0, b"[1]", b"")

    (tmp_path / "scripts" / RUN / "api_client.c").touch()
    monkeypatch.setattr("shutil.which", lambda name: name)
    monkeypatch.setattr("reverse_api.system.processes.run_within", step)
    with patch("reverse_api.cli.run.time") as time:
        time.monotonic = lambda: now
        code, result = client([], "--file", "api_client.c", "--timeout", "6")
    if compilation < 6:
        assert code == 0 and budgets == [6, 3]
    else:
        assert code == 1 and budgets == [6] and "6 s" in result["error"]


def test_unreadable_credentials_suppress_the_clients_words(client, tmp_path):
    (tmp_path / "scripts" / RUN / ".env").mkdir()
    secret = fake_secret()
    code, result = client("", code=1, stderr=f"HTTP 403 {secret}")
    assert (code, result["status"]) == (1, "blocked") and secret not in json.dumps(result)


def test_untrusted_field_names_are_hidden_but_can_still_be_compared(client, tmp_path):
    secret = fake_secret() + fake_secret()
    answer = {secret: [{secret: 1}], "total": 1, f"other_{secret}": "x"}
    assert client(answer)[0] == client(answer)[0] == 0
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    assert secret not in past.read_text()
    code, result = client({secret: [{"title": "x"}]})
    assert code == 1 and result["findings"] and secret not in json.dumps(result)


def test_a_check_can_compare_and_replace_old_unmasked_names(client, tmp_path):
    key = fake_secret() + fake_secret()
    answer = {key: [{key: 1}]}
    client(answer)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    entry = json.loads(past.read_text())
    entry["shape"].update(listed_in=key, fields={key: {"number": 1}})
    past.write_text(json.dumps(entry))
    code, result = client(answer)
    assert (code, result["count"], result["findings"]) == (0, 1, [])
    assert key not in past.read_text()


def test_a_new_item_does_not_print_the_keys_of_a_session_map(client):
    secret = fake_secret()
    client([{"id": 1}])
    code, result = client([{"id": 2, "account": {"sessions": {secret: True}}}])
    assert code == 0 and result["new_items"][0]["id"] == 2 and secret not in json.dumps(result)

@pytest.mark.parametrize("separator", ["\u0085", "\u2028", "\u2029"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_check_json_lines_keep_unicode_line_separators_inside_strings(client, separator, newline):
    rows = [1, f"中文{separator}文本", 2]
    printed = newline.join(json.dumps(row, ensure_ascii=False) for row in rows)
    code, result = client(printed)
    assert (code, result["status"], result["count"]) == (0, "ok", 3)
    code, result = client(newline.join(json.dumps(row, ensure_ascii=False) for row in rows[:2]))
    assert (code, result["status"], result["previous_count"], result["count"]) == (0, "ok", 3, 2)
