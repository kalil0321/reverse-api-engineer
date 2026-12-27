"""`rae check`: a client run again and compared with its last good answer."""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from reverse_api.checks.health import broken_since, is_shape, items_of, news_since, shape_of, why_it_failed
from reverse_api.cli import main
from reverse_api.runs import context
from reverse_api.runs.session import SessionManager
from tests.fake_secrets import fake_secret

RUN = "abc123def456"
JOBS = [{"title": f"Job {n}", "url": f"https://a.example/{n}", "salary": 1000 + n} for n in range(10)]


@pytest.mark.parametrize(
    ("output", "count"),
    [
        (json.dumps(JOBS), 10),
        (json.dumps({"total": 10, "tags": ["a"], "jobs": JOBS}), 10),
        (json.dumps({"name": "one record"}), 1),
        ("\n".join(json.dumps(job) for job in JOBS), 10),
        ("[]", 0),
        ("done", None),
        ("", None),
    ],
)
def test_items_are_found_in_what_a_client_prints(output, count):
    items, _ = items_of(output)
    assert (None if items is None else len(items)) == count


@pytest.mark.parametrize(
    ("now", "codes"),
    [
        (JOBS, []),
        (JOBS[:6], []),
        ([{**job, "url": job["url"] + "/new"} for job in JOBS], []),
        ([], ["no_items"]),
        (JOBS[:5], ["fewer_items"]),
        (JOBS[:4], ["fewer_items"]),
        ([{**job, "salary": None} for job in JOBS], ["field_gone"]),
        ([{"title": job["title"], "url": job["url"]} for job in JOBS], ["field_gone"]),
        ([{**job, "salary": job["salary"] if n < 4 else ""} for n, job in enumerate(JOBS)], ["field_emptier"]),
        ([{**job, "salary": "on request"} for job in JOBS], ["field_changed"]),
        ([{**job, "salary": "on request" if n else 5} for n, job in enumerate(JOBS)], ["field_changed"]),
        ([{**job, "salary": 0.5} for job in JOBS], []),
        ([{**job, "extra": 1} for job in JOBS], []),
    ],
)
def test_a_break_is_told_from_the_life_of_the_site(now, codes):
    assert [f["code"] for f in broken_since(shape_of(JOBS), shape_of(now))] == codes


def test_a_field_that_was_rarely_filled_may_be_missing():
    before = [{**job, "bonus": 5 if n < 3 else None} for n, job in enumerate(JOBS)]
    assert broken_since(shape_of(before), shape_of(JOBS)) == []


def test_new_and_gone_items_are_counted_by_their_id():
    now = JOBS[2:] + [{"title": "New", "url": "https://a.example/new", "salary": 1}]
    assert news_since(shape_of(JOBS), shape_of(now), now) == {"added": 1, "removed": 2, "new_items": [now[-1]]}
    unnamed = [{"title": "Job"}] * 3
    assert news_since(shape_of(unnamed), shape_of(unnamed), unnamed)["added"] is None


def test_plain_values_are_compared_too():
    assert [f["code"] for f in broken_since(shape_of([1, 2]), shape_of(["a", "b"]))] == ["field_changed"]


def test_a_new_item_given_twice_is_new_once():
    now = [*JOBS, {"url": "https://a.example/new"}, {"url": "https://a.example/new"}]
    many = [{"url": f"https://a.example/x{n}"} for n in range(200)]
    news = news_since(shape_of(JOBS + many), shape_of(now + many), now + many)
    assert news["added"] == len(news["new_items"]) == 1


def test_no_value_of_the_site_is_kept():
    assert "Job 1" not in json.dumps(shape_of(JOBS)) and "a.example" not in json.dumps(shape_of(JOBS))


@pytest.mark.parametrize(
    ("said", "status"),
    [
        ("requests.exceptions.HTTPError: 403 Client Error: Forbidden for url: https://a.example", "blocked"),
        ("error: HTTP 429 for https://a.example/jobs", "blocked"),
        ("the site shows a check meant for a person", "blocked"),
        ("ConnectTimeout: Connection to a.example timed out. (connect timeout=8)", "unreachable"),
        ("socket.gaierror: [Errno 8] nodename nor servname provided, getaddrinfo failed", "unreachable"),
        ("requests.exceptions.HTTPError: 503 Server Error: Service Unavailable", "unreachable"),
        ("error: HTTP/2 403", "blocked"),
        ("error: HTTP 501", "unreachable"),
        ("KeyError: 'captcha'", "failed"),
        ("KeyError: 'jobs' at https://a.example/item/403", "failed"),
        ("Traceback (most recent call last):\n  File \"c.py\", line 3\n    get(url, timeout=30)\nKeyError: 'captcha'", "failed"),
        ("Traceback (most recent call last):\n  File \"c.py\", line 3\n    main()\nRuntimeError: HTTP 403", "blocked"),
        ("", "failed"),
    ],
)
def test_why_a_client_stopped(said, status):
    assert why_it_failed(said) == status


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


def test_an_address_in_an_error_loses_its_query(client):
    _, result = client("", code=1, stderr=f"HTTP 403 for https://a.example/jobs?token={fake_secret()}")
    assert result["status"] == "blocked" and result["error"] == "HTTP 403 for https://a.example/jobs?..."
    _, result = client({"error": f"HTTP 403 for https://a.example/jobs?token={fake_secret()}"})
    assert result["status"] == "blocked" and result["error"] == "HTTP 403 for https://a.example/jobs?..."


@pytest.mark.parametrize(
    "kept",
    [
        "{",
        "[]",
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


def test_is_shape_rejects_invalid_counts_and_broken_since_handles_zero_before_count():
    assert is_shape(shape_of(JOBS))
    assert is_shape(shape_of([]))
    assert is_shape(shape_of([{"title": None}]))
    base = {"listed_in": None, "id_field": None, "ids": []}
    assert not is_shape({**base, "count": -1, "fields": {}})
    assert not is_shape({**base, "count": 0, "fields": {"title": {}}})
    assert not is_shape({**base, "count": 1, "fields": {"title": {"text": 2, "number": -1}}})
    assert not is_shape({**base, "count": 1, "fields": {1: {"text": 1}}})
    assert not is_shape({**base, "count": 1, "fields": {"title": {1: 1}}})
    assert broken_since({**base, "count": 0, "fields": {"title": {"text": 0}}}, shape_of(JOBS)) == []


def test_a_run_that_does_not_exist_is_misuse(client):
    result = CliRunner().invoke(main, ["check", "nosuchrun", "--json"])
    assert result.exit_code == 2 and json.loads(result.stdout)["error_kind"] == "misuse"


def test_a_client_that_prints_text_is_told_how_to_print_json(client, tmp_path):
    code, result = client("Found 10 jobs")
    assert (code, result["status"], result["error_kind"]) == (2, "failed", "misuse")
    assert "did not print JSON" in result["error"] and "a new `agent` run" in result["error"]
    context.session_manager.update_run(RUN, paths={"har_dir": str(tmp_path)})
    (tmp_path / "recording.har").write_text("{}")
    assert f'engineer {RUN} -p "print the result as JSON' in client("Found 10 jobs")[1]["error"]
