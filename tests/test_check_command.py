"""`rae check`: a client run again and compared with its last good answer."""

import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from reverse_api.checks.failures import last_words, what_it_met, why_it_failed
from reverse_api.checks.health import broken_since, items_of, news_since, shape_of
from reverse_api.cli import main
from reverse_api.runs import context
from reverse_api.runs.session import SessionManager
from tests.clock import clock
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
        ("\ufeff" + json.dumps(JOBS), 10),
        ("page 1\n" + json.dumps({"level": "info"}) + "\n" + json.dumps({"jobs": JOBS}), 10),
        ("1\n2\n3", 3),
        ('{"id": 1}\n{"name": "two"}', 2),
        ('{"id": 1}\n42', 2),
        ('page 1\n{"id": 1}\n{"name": "two"}', 2),
        ("[3] pages read", None),
        ('{"jobs": [', None),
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
        ("urllib.error.URLError: <urlopen error [Errno 8] nodename nor servname provided, or not known>", "unreachable"),
        ("requests.exceptions.ConnectionError: Max retries exceeded (Caused by NameResolutionError(...))", "unreachable"),
        ("URLError: <urlopen error [WinError 10061] No connection could be made because the target machine actively refused it>", "unreachable"),
        ("TypeError: fetch failed\n    at node:internal/deps/undici:1:2\n  [cause]: Error: connect ECONNREFUSED 127.0.0.1:1", "unreachable"),
        ("refused: the site asks for its browser check again (403, 3 sessions tried)", "blocked"),
        ("error: the browser did not get past the site's check: Page.goto: Timeout 45000ms exceeded.", "blocked"),
        ("error: the session cookie has expired", "blocked"),
        ("urllib.error.HTTPError: HTTP Error 429: ", "blocked"),
        ("error: 500 jobs were expected, 3 came", "failed"),
        ("error: no job with the number 403", "failed"),
        ("KeyError: 'captcha'", "failed"),
        ("KeyError: 'jobs' at https://a.example/item/403", "failed"),
        ("Traceback (most recent call last):\n  File \"c.py\", line 3\n    get(url, timeout=30)\nKeyError: 'captcha'", "failed"),
        ("Traceback (most recent call last):\n  File \"c.py\", line 3\n    main()\nRuntimeError: HTTP 403", "blocked"),
        ("", "failed"),
    ],
)
def test_why_a_client_stopped(said, status):
    assert why_it_failed(said) == status


NODE_FAULT = """/home/me/api_client.js:3
    const jobs = data.jobs.map((job) => job.id);
                           ^

TypeError: Cannot read properties of undefined (reading 'map')
    at main (/home/me/api_client.js:3:28)

Node.js v22.4.0"""
PYTHON_FAULT = """Traceback (most recent call last):
  File "/home/me/api_client.py", line 3, in <module>
    page.goto(url)
playwright._impl._errors.TimeoutError: Page.goto: Timeout 45000ms exceeded.
Call log:
  - navigating to "https://a.example/", waiting until "load"
"""


@pytest.mark.parametrize(
    ("output", "words"),
    [
        (NODE_FAULT, "TypeError: Cannot read properties of undefined (reading 'map')"),
        (PYTHON_FAULT, "playwright._impl._errors.TimeoutError: Page.goto: Timeout 45000ms exceeded."),
        ("page 1\nerror: HTTP 403\n\n", "error: HTTP 403"),
        ("", ""),
    ],
)
def test_the_words_shown_are_those_that_say_why(output, words):
    assert last_words(output) == words


@pytest.mark.parametrize(
    ("words", "code"),
    [
        ("AttributeError: 'list' object has no attribute 'get'", "unexpected_answer"),
        ("KeyError: 'jobs'", "unexpected_answer"),
        ("json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)", "not_json"),
        ("requests.exceptions.HTTPError: 404 Client Error: Not Found for url: https://a.example/jobs", "not_found"),
        ("ValueError: bad date", None),
    ],
)
def test_what_the_client_met_is_named(words, code):
    assert (what_it_met(words) or {}).get("code") == code


def test_a_product_is_one_record_whatever_the_number_of_its_pictures():
    product = {"name": "Chair", "price": 5, "stock": 3, "pictures": ["a", "b", "c", "d", "e", "f", "g"]}
    items, _ = items_of(json.dumps(product))
    now, _ = items_of(json.dumps({**product, "pictures": ["a"]}), shape_of(items))
    assert broken_since(shape_of(items), shape_of(now)) == []
    empty, _ = items_of(json.dumps({**product, "price": None}), shape_of(items))
    assert [f["message"] for f in broken_since(shape_of(items), shape_of(empty))] == ["price is empty everywhere, 100% of the items had it"]


def test_the_fields_beside_a_list_are_watched(client):
    product = {"name": "Chair", "price": 5, "brand": "Acme", "reviews": JOBS}
    client(product)
    assert client({**product, "price": 9, "brand": None})[1]["status"] == "ok"  # one alone may go, as a page's next cursor does
    client(product)
    _, result = client({**product, "price": None, "brand": None})
    assert [f["message"] for f in result["findings"]] == ["brand, price are empty beside the list"]


@pytest.mark.parametrize("wrap", [lambda jobs: {"data": {"jobs": jobs}}, lambda jobs: {"by": {str(n): job for n, job in enumerate(jobs)}}])
def test_a_list_deeper_in_the_answer_is_followed(client, wrap):
    assert client(wrap(JOBS))[1]["count"] == 10
    assert client(wrap(JOBS[:9]))[1]["removed"] == 1
    assert [f["code"] for f in client(wrap(JOBS[:2]))[1]["findings"]] == ["fewer_items"]
    assert [f["code"] for f in client(wrap([]))[1]["findings"]] == ["no_items"]


def test_short_lists_move_without_alarm():
    few = [{**job, "bonus": 5 if n else None} for n, job in enumerate(JOBS[:2])]
    assert broken_since(shape_of(JOBS[:4]), shape_of(JOBS[:1])) == []
    assert broken_since(shape_of(few), shape_of(JOBS[5:7])) == []


def test_an_object_whose_keys_are_data_is_one_field():
    before, now = [{"id": 1, "rates": {"2026-01-01": 1.0}}], [{"id": 1, "rates": {"2026-01-02": 1.0}}]
    assert broken_since(shape_of(before), shape_of(now)) == []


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
    assert client(json.dumps(records[0]))[1]["findings"] == []


def test_a_cookie_in_an_error_is_not_shown(client):
    secret = fake_secret()
    assert secret not in json.dumps(client("", code=1, stderr=f"HTTP 403 Cookie: sessionid={secret}")[1])


def test_an_address_in_an_error_loses_its_query(client):
    _, result = client("", code=1, stderr=f"HTTP 403 for https://a.example/jobs?token={fake_secret()}")
    assert result["status"] == "blocked" and result["error"] == "HTTP 403 for https://a.example/jobs?..."


DAMAGED = {
    "cut": "{",
    "a list": "[]",
    "no shape": '{"at": "x", "shape": {}}',
    "too deep": "[" * 100_000,
    "no date": '{"at": "x", "shape": {"count": 1, "fields": {}}}',
}


@pytest.mark.parametrize("kept", DAMAGED.values(), ids=DAMAGED)
def test_a_damaged_past_is_no_past(client, tmp_path, kept):
    client(JOBS)
    (past,) = (tmp_path / "checks" / RUN).glob("*.json")
    past.write_text(kept)
    assert client(JOBS)[1]["compared_with"] is None


def test_items_that_hold_nothing_are_no_good_answer(client):
    code, result = client([{"title": None, "url": ""}] * 3)
    assert (code, result["status"], result["error"]) == (1, "failed", "every field of every item is empty")
    assert client(JOBS)[1]["compared_with"] is None


def test_a_past_that_cannot_be_written_stops_nothing(client, tmp_path):
    (tmp_path / "checks").write_text("")
    code, result = client(JOBS)
    assert (code, result["status"], result["count"]) == (0, "ok", 10) and "could not be kept" in result["error"]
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


def test_many_records_a_line_are_read_in_a_time_that_follows_their_number():
    logged = "page 1\n" + "\n".join(json.dumps(job) for job in JOBS * 3000)
    started = clock()
    assert len(items_of(logged)[0]) == 30_000
    assert clock() - started < 5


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


def test_a_client_that_prints_text_is_told_how_to_print_json(client, tmp_path):
    code, result = client("Found 10 jobs")
    assert (code, result["status"], result["error_kind"]) == (2, "failed", "misuse")
    assert "did not print JSON" in result["error"] and "a new `agent` run" in result["error"]
    context.session_manager.update_run(RUN, paths={"har_dir": str(tmp_path)})
    (tmp_path / "recording.har").write_text("{}")
    assert f'engineer {RUN} -p "print the result as JSON' in client("Found 10 jobs")[1]["error"]
