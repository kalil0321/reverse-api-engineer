"""`rae check`: a refusal is told from an answer, whatever the site wraps it in."""

import json

import pytest

from reverse_api.checks.health import failure_in, holds_no_answer
from tests.test_check_command import JOBS, client  # noqa: F401

ENVELOPE = {"data": [], "count": 0, "offset": 0, "limit": 10}


@pytest.mark.parametrize("answer", [
    {"success": False, "message": "Unauthorized"},
    {"error": "HTTP 403", "data": [], "meta": {"items": [{"id": 1}]}},
    {"error": "HTTP 403", "data": [], "links": [{"href": "help"}]},
    {"error": "HTTP 403", "data": [], "suggested": [{"id": 1}]},
    {"error": "HTTP 403", "data": None, "alternatives": [{"id": 1, "name": "x"}]},
    {"error": "HTTP 403", "data": {"jobs": [], "total": 0}},
    {"error": "HTTP 403", "related": [{"id": 1}]},
    {"error": "HTTP 403", "meta": {"links": [{"href": "help"}]}},
    {"status": 403, "message": "Forbidden"},
    {"status": 403, "message": "Forbidden", "error_code": "E1", "request_path": "/jobs"},
    {"status": 403, "message": "Forbidden", "region": "eu", "attempts": 3, "node": "a"},
    {"status": 403, "错误": "无权访问"},
    {"statusCode": "403", "message": "no"},
    {"title": "Forbidden", "status": 403, "type": "about:blank", "instance": "/jobs"},
    {"response": {"status": 403, "message": "Forbidden"}},
    [{"status": 403, "message": "Forbidden"}],
    [{"error": "HTTP 403", "id": 1}, {"status": 403, "message": "Forbidden"}],
])  # fmt: skip
@pytest.mark.parametrize("accept", [(), ("--accept",)])
def test_an_explicit_refusal_is_never_a_good_answer(client, answer, accept):  # noqa: F811
    code, result = client(answer, *accept)
    assert (code, result["status"]) == (1, "blocked"), result
    assert client(JOBS)[1]["compared_with"] is None


@pytest.mark.parametrize(("answer", "status"), [
    ({"code": 403, "message": "You may not read this"}, "blocked"),
    ({"status": "error", "message": "HTTP 401"}, "blocked"),
    ({"message": "Forbidden"}, "blocked"),
    ({"detail": "Unauthorized", "request_id": "x"}, "blocked"),
    ([{"message": "Unauthorized"}, {"message": "Unauthorized"}], "blocked"),
    ({"error": "HTTP 403", "alternatives": [{"id": 1, "name": "x"}]}, "blocked"),
    ({"error": "HTTP 403 on page 3", "jobs": JOBS}, "blocked"),
    ({"success": False, "message": "no such market"}, "failed"),
    ({"error": "no such market", "request_id": "x"}, "failed"),
    ({"ok": False}, "failed"),
    ({"status": "failed"}, "failed"),
    ({"status": 404, "message": "Not Found"}, "failed"),
])  # fmt: skip
def test_what_reads_like_a_failure_is_an_answer_only_when_the_user_says_so(client, answer, status):  # noqa: F811
    code, result = client(answer)
    assert (code, result["status"]) == (1, status) and "--accept" in result["error"]
    assert client(answer, "--accept")[1]["status"] == "ok"
    code, result = client(answer)
    assert (code, result["status"], result["findings"]) == (0, "ok", []) and result["compared_with"]


def test_a_doubtful_answer_in_place_of_a_good_one_says_why(client):  # noqa: F811
    client(JOBS)
    assert client({"message": "Forbidden"})[1]["status"] == "blocked"
    client({"name": "Chair", "price": 5}, "--accept")
    assert client({"success": False, "message": "Unauthorized"})[1]["status"] == "blocked"
    assert client({"success": False, "message": "sold out"})[1]["status"] == "changed"


@pytest.mark.parametrize("answer", [
    [{"id": n, "status": "failed", "total": 5} for n in range(3)],
    {"orders": [{"id": n, "status": "failed", "message": "HTTP 403"} for n in range(3)]},
    {"success": True, "message": "", "orders": [{"id": 1, "status": "failed"}]},
    {"status": "error", "orders": [{"id": 1, "status": "failed"}]},
    [{"id": n, "message": "Unauthorized payment on my card"} for n in range(3)],
    [{"id": n, "status": "open", "message": "HTTP 403 when I sign in"} for n in range(3)],
    [{"url": f"https://a.example/{n}", "status": 403} for n in range(3)],
    [{"id": 1, "error": None, "status": "failed"}],
    {"id": 1, "status": "failed", "total": 5, "message": "card was refused"},
    {"id": 1, "status": "open", "subject": "Sign in", "message": "HTTP 403 when I sign in"},
    {"status": "ok"},
    {"status": "ok", "message": "HTTP 403 seen 0 times"},
    {"status": "healthy", "uptime": 5, "message": "all good"},
    {"status": "error", "database": "down", "cache": "up"},
    {"status": 200, "message": "OK", "data": [{"id": 1}]},
    {"code": "403", "name": "Chair", "price": 5},
    {"title": "Forbidden Planet"},
    {"title": "Forbidden", "year": 1956},
    {"message": "Forbidden fruit is on sale"},
    {"links": [{"href": f"https://a.example/{n}"} for n in range(3)]},
    {"error": "HTTP 403 on page 3", "data": {"jobs": JOBS}},
    {"error": "one page was skipped", "jobs": JOBS},
    {"code": 450, "name": "Shoes"},
    {"code": 403, "name": "Shoes", "orders": [{"id": 1}]},
    {"status": 403, "name": "Shoes", "price": 5},
    {"id": 7, "status": 403, "message": "seen by nobody"},
    {"id": 8, "success": False, "date": "2026-01-02"},
    {"id": 8, "success": False, "message": "HTTP 403"},
])  # fmt: skip
def test_an_ordinary_answer_stays_one(client, answer):  # noqa: F811
    for _ in range(2):
        code, result = client(answer)
        assert (code, result["status"], result["findings"]) == (0, "ok", []), result


@pytest.mark.parametrize("answer", [[{}], [{}, {}], [{"title": None}], ENVELOPE, {**ENVELOPE, "took": 5, "engine": "a", "version": 2}, {"data": []}])
@pytest.mark.parametrize(("said", "status"), [("HTTP 403", "blocked"), ("Forbidden", "blocked"), ("connection timed out", "unreachable")])
def test_nothing_after_an_error_is_never_accepted(client, answer, said, status):  # noqa: F811
    code, result = client(answer, "--accept", stderr=said)
    assert (code, result["status"]) == (1, status) and "--accept does not take" in result["error"]
    assert client(JOBS)[1]["compared_with"] is None


@pytest.mark.parametrize("answer", [
    {"data": [], "facets": [{"id": 1}]},
    {"items": [], "alternatives": [{"id": 1}]},
    {"success": False, "message": "no"},
])  # fmt: skip
def test_a_refusal_on_the_side_is_never_accepted(client, answer):  # noqa: F811
    code, result = client(answer, "--accept", stderr="HTTP 403")
    assert (code, result["status"]) == (1, "blocked") and "--accept does not take" in result["error"]


@pytest.mark.parametrize("record", [
    {"id": 7, "title": "A novel", "pages": 320, "tags": []},
    {"title": "A novel", "author": "Ann", "pages": 320, "tags": []},
    {"id": 7, "count": 3, "items": []},
    {"id": 7, "name": "Shoes", "data": [], "links": []},
])  # fmt: skip
def test_a_record_with_an_empty_list_is_one_record(client, record):  # noqa: F811
    code, result = client(record)
    assert (code, result["status"], result["count"]) == (0, "ok", 1)


@pytest.mark.parametrize("answer", [
    [], ENVELOPE, {"data": []}, {"jobs": [], "count": 0, "page": 1, "limit": 10}, {"data": [], "facets": [{"id": 1}]},
])  # fmt: skip
def test_an_answer_that_is_rightly_empty_can_be_accepted(client, answer):  # noqa: F811
    assert client(answer)[0] == 1
    assert client(answer, "--accept", stderr="read 1 page")[1]["status"] == "ok"
    assert client(answer)[1]["status"] == "ok"


def test_fields_that_all_emptied_are_a_change(client):  # noqa: F811
    client(JOBS)
    code, result = client([{"title": None, "url": None, "salary": None}] * 10)
    assert (code, result["status"]) == (1, "changed") and {one["code"] for one in result["findings"]} == {"field_gone"}


def test_a_failure_deep_in_an_answer_is_read_without_end():
    answer = {"status": 403}
    for _ in range(900):
        answer = {"data": answer}
    assert failure_in(json.dumps(answer)) is None and not holds_no_answer(json.dumps(answer))
