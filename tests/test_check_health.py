"""How check reads client output and compares the shape of two answers."""

import json

import pytest

from reverse_api.checks.envelope import is_own
from reverse_api.checks.failures import last_words, what_it_met, why_it_failed
from reverse_api.checks.health import broken_since, is_shape, items_of, news_since, shape_of
from tests.clock import clock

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


@pytest.mark.parametrize("name", ["数据", "商品", "بيانات", "status商品", "name", "id"])
def test_fields_outside_the_english_metadata_vocabulary_can_hold_data(name):
    assert is_own(name)


@pytest.mark.parametrize("name", ["status", "request_id", "next_page", "123", "_", ""])
def test_metadata_and_nonword_names_stay_excluded(name):
    assert not is_own(name)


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


def test_short_lists_report_item_and_field_losses():
    few = [{**job, "bonus": 5 if n else None} for n, job in enumerate(JOBS[:2])]
    assert [f["code"] for f in broken_since(shape_of(JOBS[:4]), shape_of(JOBS[:1]))] == ["fewer_items"]
    assert [f["code"] for f in broken_since(shape_of(few), shape_of(JOBS[5:7]))] == ["field_gone"]
    fewer = [{**job, "salary": 1 if n == 0 else None} for n, job in enumerate(JOBS[:3])]
    assert [f["code"] for f in broken_since(shape_of(JOBS[:3]), shape_of(fewer))] == ["field_emptier"]


def test_an_object_whose_keys_are_data_is_one_field():
    before, now = [{"id": 1, "rates": {"2026-01-01": 1.0}}], [{"id": 1, "rates": {"2026-01-02": 1.0}}]
    assert broken_since(shape_of(before), shape_of(now)) == []


def test_is_shape_rejects_invalid_counts_and_broken_since_handles_zero_before_count():
    assert is_shape(shape_of(JOBS))
    assert is_shape(shape_of([]))
    assert is_shape(shape_of([{"title": None}]))
    base = {"listed_in": None, "id_field": None, "ids": []}
    assert not is_shape({**base, "count": -1, "fields": {}})
    assert not is_shape({**shape_of(JOBS), "ids": shape_of(JOBS)["ids"] * 2})
    assert not is_shape({**shape_of(JOBS), "texts": {"title": 11}})
    assert not is_shape({**base, "count": 1, "fields": {"title": {"text": 2}}})
    assert not is_shape({**base, "count": 0, "fields": {"title": {}}})
    assert not is_shape({**base, "count": 1, "fields": {"title": {"text": 2, "number": -1}}})
    assert not is_shape({**base, "count": 1, "fields": {1: {"text": 1}}})
    assert not is_shape({**base, "count": 1, "fields": {"title": {1: 1}}})
    assert broken_since({**base, "count": 0, "fields": {"title": {"text": 0}}}, shape_of(JOBS)) == []


def test_many_records_a_line_are_read_in_a_time_that_follows_their_number():
    logged = "page 1\n" + "\n".join(json.dumps(job) for job in JOBS * 3000)
    started = clock()
    assert len(items_of(logged)[0]) == 30_000
    assert clock() - started < 5


@pytest.mark.parametrize("answer", [
    {"hits": [], "data": JOBS, "facets": JOBS * 2},
    {"data": JOBS, "meta": {"items": JOBS * 2}},
    {"jobs": JOBS, "metadata": {"items": JOBS * 2}},
    {"results": JOBS, "related": JOBS * 2, "data": []},
    {"items": [], "jobs": JOBS, "links": JOBS * 2},
    {"data": {"records": JOBS}, "hits": []},
])  # fmt: skip
def test_empty_and_ancillary_lists_do_not_hide_records(answer):
    assert items_of(json.dumps(answer))[0] == JOBS


@pytest.mark.parametrize(
    "answer", [{"results": [], "query": "paris", "sort": "new", "city": "paris"}, {"items": [], "category": "shoes", "sort": "price", "total": 0}]
)
def test_a_search_that_found_nothing_is_no_record(answer):
    assert items_of(json.dumps(answer))[0] == []


@pytest.mark.parametrize("record", [
    {"number": "A1", "total": 3, "state": "sent", "buyer": "Ann", "items": []},
    {"number": "A1", "total": 0, "state": "sent", "buyer": "Ann", "items": []},
    {"sku": "A1", "name": "Lamp", "price": 9, "reviews": {"results": []}},
])  # fmt: skip
def test_a_record_without_details_stays_one(record):
    assert items_of(json.dumps(record))[0] == [record]

@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_json_lines_preserve_values_with_unicode_separators(newline):
    values = [1, "中文\u0085続き\u2028下一行\u2029終わり", 2]
    output = newline.join(json.dumps(value, ensure_ascii=False) for value in values)
    assert items_of(output) == (values, None)
