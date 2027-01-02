"""What a run reports beyond its files: the agent's report, its browser's state, and the warnings drawn from them."""

from __future__ import annotations

import codecs
import json
from pathlib import Path
from typing import Any

import pytest

from reverse_api.browser.profile import SavedProfile
from reverse_api.checks.report import BrowserLog, read_report
from reverse_api.cli import runs as cli_runs
from reverse_api.cli import start as cli_start
from reverse_api.engines.claude.engineer import ClaudeEngineer
from reverse_api.engines.runner import run_engine
from reverse_api.paths import get_har_dir
from reverse_api.runs import context
from tests.fake_secrets import fake_secret
from tests.test_agent_mode import SDKS, build

REPORT: dict[str, Any] = {
    "endpoints": [{"method": "post", "url": "https://jobs.example.com/", "body": "offset=0", "purpose": "the job list"}],
    "outcome": "ok",
    "reason": None,
    "blocked_by": None,
    "to_unblock": None,
    "platform": {"vendor": "rexx systems", "tenant": "lups", "url": "https://lups.example.com"},
    "auth": "none",
    "access": {"needs": "http", "note": None},
    "pagination": {"type": "offset", "param": "offset", "page_size": 6},
    "items": {
        "count": 71, "repeated": None, "limited": False, "listed": None, "lists": None,
        "site_total": 71, "total_source": "the heading", "complete": True, "check": None,
    },
    "item": {"id_field": "id", "url_template": "https://jobs.example.com/{id}"},
    "detail": {"source": "page", "request": "GET https://jobs.example.com/12"},
    "fields": {"title": {"filled": 71, "wrong": 0, "note": None}, "town": {"filled": 70, "wrong": 0, "note": "one job names none"}},
    "sample": [{"title": "Nurse", "town": "Kriens"}],
    "other_sources": [{"type": "sitemap", "url": "https://jobs.example.com/sitemap.xml"}],
    "robots": {"status": "read", "crawl_delay": 10, "disallowed": ["/admin"], "blocked_agents": ["python-requests"], "terms_url": None},
    "notes": ["Six jobs a page"],
}


def read(tmp_path: Path, report: Any) -> tuple[dict[str, Any] | None, list[str]]:
    path = tmp_path / "report.json"
    path.write_text(report if isinstance(report, str) else json.dumps(report), encoding="utf-8")
    found, warnings = read_report(path, tmp_path)
    return found, [w["code"] for w in warnings]


def test_a_sound_report_comes_back_whole_without_warnings(tmp_path):
    report, warnings = read(tmp_path, REPORT)
    assert report == {**REPORT, "endpoints": [{**REPORT["endpoints"][0], "method": "POST"}]}
    assert warnings == []


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16-le", "utf-16-be"])
def test_report_reads_bom_marked_windows_json(tmp_path, encoding):
    # PowerShell 5 redirection writes UTF-16 with a BOM. The report is still
    # an ordinary JSON object, including non-ASCII notes and sample fields.
    data = {**REPORT, "sample": [{"title": "护士", "town": "Zürich"}], "notes": ["第一段"]}
    mark = {"utf-16-le": codecs.BOM_UTF16_LE, "utf-16-be": codecs.BOM_UTF16_BE}.get(encoding, b"")
    path = tmp_path / "report.json"
    path.write_bytes(mark + json.dumps(data, ensure_ascii=False).encode(encoding))
    report, warnings = read_report(path, tmp_path)
    assert report == {**data, "endpoints": [{**data["endpoints"][0], "method": "POST"}]}
    assert warnings == []


@pytest.mark.parametrize("content", [b'{\x00"\x00x\x00"\x00:\x001\x00}\x00', b"\xff\xfe\x00", b"\xfe\xff\x00"])
def test_report_does_not_guess_or_accept_invalid_utf16(tmp_path, content):
    path = tmp_path / "report.json"
    path.write_bytes(content)
    report, warnings = read_report(path, tmp_path)
    assert report is None and [warning["code"] for warning in warnings] == ["report_unreadable"]


@pytest.mark.parametrize("content", ["[]", json.dumps({"notes": ["x" * 140_000]})])
def test_utf16_report_keeps_shape_and_size_limits(tmp_path, content):
    path = tmp_path / "report.json"
    path.write_bytes(content.encode("utf-16"))
    report, warnings = read_report(path, tmp_path)
    assert report is None and [warning["code"] for warning in warnings] == ["report_unreadable"]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"sample": [{"title": "Intern", "place": "Klinik Luzern<br/>Kriens"}]}, "html_in_values"),
        ({"sample": [{"place": {"town": "St. Gallen &amp; Wil"}}]}, "html_in_values"),
        ({"items": {"count": 40, "site_total": 71, "complete": True}}, "incomplete_items"),
        ({"items": {"count": 40, "site_total": None, "complete": False}}, "incomplete_items"),
        ({"items": {"count": 0, "site_total": None, "complete": True}}, "no_items"),
        ({"items": {"count": 6, "complete": True}, "pagination": {"type": "none"}}, "completeness_unverified"),
        ({"items": {"count": 40, "check": {"method": "second_source", "source": "/feed", "count": 41}, "complete": True}}, "incomplete_items"),
        ({"items": {"count": 40, "check": {"method": "past_the_end", "source": "/page/8", "count": 3}, "complete": True}}, "incomplete_items"),
        ({"fields": {"town": {"filled": 12, "note": None}}}, "mostly_empty_fields"),
        ({"fields": {"town": {"filled": 71, "wrong": 4, "note": None}}}, "wrong_values"),
        ({"sample": []}, "sample_missing"),
    ],
)
def test_doubtful_data_is_a_warning(tmp_path, change, code):
    report, warnings = read(tmp_path, {**REPORT, **change})
    assert report is not None and warnings == [code]


@pytest.mark.parametrize(
    "change",
    [
        {"items": {"count": 40, "limited": True, "site_total": 2807, "complete": True}},  # two pages, as asked
        {"items": {"count": 10, "limited": True, "complete": False}},
        {"items": None, "fields": None, "sample": None, "pagination": None, "item": None, "detail": None},  # no list at all
    ],
)
def test_a_task_that_wants_no_full_list_is_not_warned_about_one(tmp_path, change):
    report, warnings = read(tmp_path, {**REPORT, **change})
    assert report is not None and warnings == []


@pytest.mark.parametrize(
    ("paging", "check", "complete"),
    [
        ("page", ("past_the_end", "GET /page/8", 0), True),
        ("none", ("second_source", "GET /feed", 40), True),
        ("none", ("past_the_end", "GET /?page=2", 0), None),  # an unknown parameter is ignored, which shows nothing
        ("page", ("second_source", "GET /feed", 20), None),  # a feed of the latest ones
        ("page", ("second_source", None, 40), None),
        ("page", ("looked", "the page", 40), None),
        ("unknown", ("past_the_end", "GET /?page=2", 0), None),
        ("none", ("page_end", "Contact us  Imprint  Follow us on LinkedIn", None), True),
        ("none", ("page_end", "1 2 3 ... 9  Contact us", None), None),
        ("none", ("page_end", "Mehr anzeigen  Kontakt", None), None),
        ("none", ("page_end", "Page 1 of 2", None), None),
        ("none", ("page_end", "1 2  Contact us", None), None),
        ("none", ("page_end", "Showing 1–10 of 90", None), None),
        ("none", ("page_end", "Showing 1 to 10 of 90", None), None),
        ("none", ("page_end", "Showing 1–40 of 1,234", None), None),
        ("none", ("page_end", "Showing 1,001–1,040 of 1,234", None), None),
        ("none", ("page_end", "1–40 von 1.234", None), None),
        ("none", ("page_end", "1–40 sur 1\u202f234", None), None),
        ("none", ("page_end", "1-40 of 1’234", None), None),
        ("none", ("page_end", "1 - 40 of 1,23,456", None), None),
        ("none", ("page_end", "Page 1 of 1,200", None), None),
        ("none", ("page_end", "显示 1–40 条，共 1,234 条", None), None),
        ("none", ("page_end", "Showing 1–1,234 of 1,234", None), True),
        ("none", ("page_end", "Page 3 of 3 250 results", None), True),
        ("none", ("page_end", "Showing 1–40 of 40", None), True),
        ("none", ("page_end", "Page 1 of 1", None), True),
        ("none", ("page_end", "下一页 联系我们", None), None),
        ("none", ("page_end", "下一頁 聯絡我們", None), None),
        ("none", ("page_end", "加载更多 联系我们", None), None),
        ("none", ("page_end", "載入更多 聯絡我們", None), None),
        ("none", ("page_end", "载入更多 联系我们", None), None),
        ("none", ("page_end", "检视更多", None), None),
        ("none", ("page_end", "沒有載入更多", None), True),
        ("none", ("page_end", "没有载入更多", None), True),
        ("none", ("page_end", "没有下一页，载入更多", None), None),
        ("none", ("page_end", "查看更多", None), None),
        ("none", ("page_end", "檢視更多", None), None),
        ("none", ("page_end", "显示更多", None), None),
        ("none", ("page_end", "顯示更多", None), None),
        ("none", ("page_end", "没有下一页 联系我们", None), True),
        ("none", ("page_end", "沒有下一頁 聯絡我們", None), True),
        ("none", ("page_end", "沒有 下一頁", None), True),
        ("none", ("page_end", "无下一页", None), True),
        ("none", ("page_end", "没有显示更多", None), True),
        ("none", ("page_end", "没有下一页，顯示更多", None), None),
        ("none", ("page_end", "第 1 页 / 共 2 页", None), None),
        ("none", ("page_end", "第1頁，共2頁", None), None),
        ("none", ("page_end", "显示 1–10 条，共 90 条", None), None),
        ("none", ("page_end", "顯示 1–10 筆，共 90 筆", None), None),
        ("none", ("page_end", "第 1 页 / 共 1 页", None), True),
        ("none", ("page_end", "顯示 1–40 筆，共 40 筆", None), True),
        ("none", ("page_end", "联系我们 公司简介", None), True),
        ("page", ("page_end", "Contact us", None), None),
        ("cursor", ("end_marker", "hasNextPage: false", None), True),
        ("page", None, None),
    ],
)
def test_a_list_is_complete_only_with_something_to_show_for_it(tmp_path, paging, check, complete):
    given = dict(zip(("method", "source", "count"), check, strict=True)) if check else None
    items = {"count": 40, "complete": True, "check": given}
    report, warnings = read(tmp_path, {**REPORT, "pagination": {"type": paging}, "items": items})
    assert report and report["items"]["complete"] is complete
    assert warnings == ([] if complete else ["completeness_unverified"])


@pytest.mark.parametrize(
    "items",
    [
        {"count": 40, "site_total": 40, "total_source": None},  # its own count again
        {"count": 24, "site_total": 24, "total_source": "JSON-LD ItemList numberOfItems"},  # the count of that page
        {"count": 24, "site_total": 24, "total_source": "JSON LD of the page"},
        {"count": 24, "check": {"method": "second_source", "source": "the JSON-LD of the page", "count": 24}},
        {"count": 60, "site_total": 40, "total_source": "nbHits"},  # some came twice
        {"count": 10, "repeated": 10, "site_total": 20, "total_source": "20 jobs"},  # page 2 gave page 1 again
        {"count": 60, "repeated": 10, "site_total": 70, "total_source": "70 jobs"},  # a page of unknown size, again
        {"count": 40, "site_total": 40, "total_source": "nbHits", "check": {"method": "past_the_end", "source": "/page/8", "count": 3}},
    ],
)
def test_a_total_alone_does_not_settle_what_other_facts_contradict(tmp_path, items):
    report, warnings = read(tmp_path, {**REPORT, "pagination": {"type": "page"}, "items": {**items, "complete": True}})
    assert report and report["items"]["complete"] is None and len(warnings) == 1


@pytest.mark.parametrize(
    "items",
    [
        {"count": "90", "site_total": "90"},
        {"count": 61, "repeated": 5, "site_total": 66},
        {"count": 10, "repeated": 1, "site_total": 10},
    ],
)
def test_a_total_settles_it_when_quoted_or_when_the_site_repeats_items(tmp_path, items):
    report, warnings = read(tmp_path, {**REPORT, "items": {**items, "total_source": "nbHits", "complete": True}, "fields": {}})
    assert report and report["items"]["complete"] is True and warnings == []


@pytest.mark.parametrize("template", ["{url}", "https://jobs.example.com/list", ""])
def test_a_template_that_builds_no_address_is_null(tmp_path, template):
    report, _ = read(tmp_path, {**REPORT, "item": {"id_field": "id", "url_template": template}})
    assert report and report["item"] == {"id_field": "id", "url_template": None}


@pytest.mark.parametrize("status", [None, "unreadable"])
def test_robots_that_were_not_read_allow_nothing_by_silence(tmp_path, status):
    report, _ = read(tmp_path, {**REPORT, "robots": {"status": status, "disallowed": [], "blocked_agents": []}})
    assert report and (report["robots"]["status"], report["robots"]["disallowed"], report["robots"]["blocked_agents"]) == (status, None, None)


@pytest.mark.parametrize("text", ["R&D lead", "a < b and c > d", "Salary <100k", "AT&T; Bell"])
def test_ordinary_text_is_not_taken_for_html(tmp_path, text):
    assert read(tmp_path, {**REPORT, "sample": [{"title": text}]})[1] == []


@pytest.mark.parametrize(
    "content",
    ["", "not json", "[1]", "[" * 100_000, '{"a": ' + '"x"' * 200_000 + "}"],
    ids=["empty", "text", "list", "deep", "large"],
)
def test_an_unusable_report_is_a_warning_not_a_failure(tmp_path, content):
    assert read(tmp_path, content) == (None, ["report_unreadable"])


def test_a_report_of_the_wrong_shapes_keeps_its_keys(tmp_path):
    report, _ = read(tmp_path, {"endpoints": [1, {"url": 5}], "items": [], "fields": {"a": 1}, "sample": {}, "notes": [3], "pagination": "none",
                                "outcome": "great", "access": {"needs": 1}, "other_sources": [5], "robots": []})
    assert report == {
        "outcome": None, "reason": None, "blocked_by": None, "to_unblock": None, "endpoints": [],
        "platform": None, "auth": None, "access": None, "pagination": None,
        "items": None, "item": None, "detail": None,
        "fields": {}, "sample": [], "other_sources": [], "robots": None, "notes": [],
    }  # fmt: skip


def test_a_report_with_a_credential_of_its_own_is_left_out(tmp_path):
    assert read(tmp_path, {**REPORT, "notes": [f"Authorization: Bearer {fake_secret('a1B2c3')}{fake_secret()}"]}) == (None, ["secret_in_report"])


@pytest.mark.parametrize("shape", ['{{"user": "me", "password": "{0}"}}', "user=me&password={0}"])
def test_credentials_in_an_example_request_are_masked(tmp_path, shape):
    secret = fake_secret()
    call = {"method": "POST", "url": f"https://x.example/login?lang=en&token={secret}", "body": shape.format(secret), "purpose": "sign in"}
    report, warnings = read(tmp_path, {**REPORT, "endpoints": [call]})
    assert report and warnings == [] and secret not in json.dumps(report)
    assert report["endpoints"][0]["url"].endswith("lang=en&token=***") and "me" in report["endpoints"][0]["body"]


@pytest.mark.parametrize(
    "body",
    [
        '{{"user": "me", "token": {{"value": "{0}"}}}}',
        '{{"user": "me", "credentials": ["{0}"]}}',
        '{{"user": "me", "redirect": "https://x.example/cb?a=1", "password": "{0}"}}',
    ],
)
def test_nested_credentials_in_an_example_request_are_masked(tmp_path, body):
    secret = fake_secret()
    call = {"method": "POST", "url": "https://x.example/login", "body": body.format(secret), "purpose": "sign in"}
    report, warnings = read(tmp_path, {**REPORT, "endpoints": [call]})
    assert report and warnings == [] and secret not in json.dumps(report)
    assert "me" in report["endpoints"][0]["body"]


def test_urls_in_a_json_body_keep_only_their_public_parameters(tmp_path):
    token, session = fake_secret(), fake_secret()
    body = {
        "redirect": f"https://x.example/cb?token={token}&lang=en",
        "steps": [{"urls": [f"https://x.example/#state=x&access_token={session}"]}],
        "hint": f"Open https://x.example/cb?token={fake_secret() * 320} to continue",
    }
    call = {**REPORT["endpoints"][0], "body": json.dumps(body)}
    report, warnings = read(tmp_path, {**REPORT, "endpoints": [call], "notes": [f"Used {token} and {session}"]})
    assert report and warnings == []
    expected = {
        "redirect": "https://x.example/cb?token=***&lang=en",
        "steps": [{"urls": ["https://x.example/#state=x&access_token=***"]}],
        "hint": "Open https://x.example/cb?token=*** to continue",
    }
    assert report["endpoints"][0]["body"] == json.dumps(expected)
    assert report["notes"] == ["Used *** and ***"]


def test_a_url_as_the_whole_json_body_keeps_its_query_and_fragment(tmp_path):
    body = json.dumps(f"https://x.example/cb?token={fake_secret()}&lang=en#access_token={fake_secret()}&state=x")
    report, warnings = read(tmp_path, {"endpoints": [{"url": "https://x.example/login", "body": body}]})
    assert report and warnings == []
    assert report["endpoints"][0]["body"] == json.dumps("https://x.example/cb?token=***&lang=en#access_token=***&state=x")


def test_request_credentials_are_masked_even_in_earlier_notes(tmp_path):
    token, password, session = fake_secret(), fake_secret(), fake_secret()
    call = {
        **REPORT["endpoints"][0],
        "url": f"https://x.example/login?token={token}",
        "body": json.dumps({"user": "me", "credentials": [{"value": password, "redirect": f"https://x.example/#token={session}"}]}),
    }
    report, warnings = read(tmp_path, {"notes": [f"Used {token}, {password} and {session}"], "endpoints": [call]})
    assert report and warnings == []
    assert report["endpoints"][0]["body"] == json.dumps({"user": "me", "credentials": "***"})
    assert report["notes"] == ["Used ***, *** and ***"]


def test_a_short_value_is_masked_in_its_request_only(tmp_path):
    call = {**REPORT["endpoints"][0], "url": "https://x.example/jobs?token=1&page=1", "body": json.dumps({"session": "a"})}
    report, _warnings = read(tmp_path, {"notes": ["Page 1 has all 21 jobs"], "endpoints": [call]})
    assert report and report["notes"] == ["Page 1 has all 21 jobs"]
    assert report["endpoints"][0]["url"] == "https://x.example/jobs?token=***&page=1"
    assert report["endpoints"][0]["body"] == json.dumps({"session": "***"})


def test_a_credential_in_a_url_fragment_is_masked_not_dropped(tmp_path):
    secret = fake_secret()
    call = {"method": "GET", "url": f"https://x.example/cb#state=x&access_token={secret}", "body": "", "purpose": "callback"}
    report, warnings = read(tmp_path, {**REPORT, "endpoints": [call]})
    assert report and warnings == [] and secret not in json.dumps(report)
    assert report["endpoints"][0]["url"].endswith("#state=x&access_token=***")


@pytest.mark.parametrize(
    ("userinfo", "expected_userinfo", "leaked"),
    [
        ("alice:{secret}", "***:***", "{secret}"),
        ("{secret}", "***", "{secret}"),
        ("{secret}:", "***:", "{secret}"),
        (":{secret}", ":***", "{secret}"),
        ("alice:p@{secret}", "***:***", "p@{secret}"),
        ("alice:p%40{secret}", "***:***", "p@{secret}"),
    ],
)
def test_credentials_in_url_userinfo_are_masked_not_dropped(tmp_path, userinfo, expected_userinfo, leaked):
    secret = fake_secret()
    url = f"https://{userinfo.format(secret=secret)}@api.acme.test/v1/items?page=1"
    quoted = leaked.format(secret=secret)
    call = {"method": "GET", "url": url, "body": "", "purpose": "list"}
    report, warnings = read(tmp_path, {**REPORT, "notes": [f"Used {quoted}"], "endpoints": [call]})
    assert report is not None and warnings == []
    assert report["endpoints"][0]["url"] == f"https://{expected_userinfo}@api.acme.test/v1/items?page=1"
    assert report["notes"] == ["Used ***"]
    assert secret not in json.dumps(report)


def test_url_userinfo_in_json_body_is_masked_and_path_at_signs_stay(tmp_path):
    secret = fake_secret()
    call = {
        "method": "POST",
        "url": "https://api.acme.test/users/@alice/posts?email=alice@acme.test",
        "body": json.dumps({"redirect": f"https://alice:{secret}@api.acme.test/cb?next=/@alice"}),
        "purpose": "create",
    }
    report, warnings = read(tmp_path, {**REPORT, "endpoints": [call]})
    assert report is not None and warnings == []
    assert report["endpoints"][0]["url"] == "https://api.acme.test/users/@alice/posts?email=alice@acme.test"
    assert report["endpoints"][0]["body"] == json.dumps({"redirect": "https://***:***@api.acme.test/cb?next=/@alice"})
    assert secret not in json.dumps(report)


def test_url_userinfo_with_apostrophe_in_json_body_is_masked(tmp_path):
    secret = fake_secret()
    password = f"pa'{secret}"
    call = {
        "method": "POST",
        "url": "https://api.acme.test/login",
        "body": json.dumps(
            {
                "redirect": f"https://alice:{password}@api.acme.test/cb",
                "hint": f"Use 'https://bob:{password}@api.acme.test/alt' next",
            }
        ),
        "purpose": "login",
    }
    report, warnings = read(tmp_path, {**REPORT, "notes": [f"Used {password}"], "endpoints": [call]})
    assert report is not None and warnings == []
    assert report["endpoints"][0]["body"] == json.dumps(
        {
            "redirect": "https://***:***@api.acme.test/cb",
            "hint": "Use 'https://***:***@api.acme.test/alt' next",
        }
    )
    assert report["notes"] == ["Used ***"]
    assert secret not in json.dumps(report)


def test_multiple_urls_in_non_json_body_mask_every_userinfo(tmp_path):
    first, second, third = fake_secret(), fake_secret(), fake_secret()
    form_call = {
        "method": "POST",
        "url": "https://api.acme.test/sync",
        "body": f"next=https://alice:{first}@a.acme.test/1&fallback=https://bob:{second}@b.acme.test/2&password={third}",
        "purpose": "sync",
    }
    multiline_call = {
        "method": "POST",
        "url": "https://api.acme.test/proxy",
        "body": f"GET https://alice:{first}@a.acme.test/1?token={third} HTTP/1.1\nReferer: https://bob:{second}@b.acme.test/2",
        "purpose": "proxy",
    }
    pathless_call = {
        "method": "POST",
        "url": "https://api.acme.test/hosts",
        "body": f"primary=https://alice:{first}@a.acme.test&backup=https://bob:{second}@b.acme.test",
        "purpose": "hosts",
    }
    report, warnings = read(
        tmp_path,
        {**REPORT, "notes": [f"Saw {first}, {second}, {third}"], "endpoints": [form_call, multiline_call, pathless_call]},
    )
    assert report is not None and warnings == []
    assert report["endpoints"][0]["body"] == "next=https://***:***@a.acme.test/1&fallback=https://***:***@b.acme.test/2&password=***"
    assert report["endpoints"][1]["body"] == "GET https://***:***@a.acme.test/1?token=*** HTTP/1.1\nReferer: https://***:***@b.acme.test/2"
    assert report["endpoints"][2]["body"] == "primary=https://***:***@a.acme.test&backup=https://***:***@b.acme.test"
    assert report["notes"] == ["Saw ***, ***, ***"]
    dumped = json.dumps(report)
    assert first not in dumped and second not in dumped and third not in dumped


def test_an_env_value_is_masked_even_where_the_text_is_cut(tmp_path):
    secret = fake_secret("s3ss")
    (tmp_path / ".env").write_text(f"SESSION_TOKEN={secret}\n")
    report, _ = read(tmp_path, {**REPORT, "notes": ["x" * 990 + secret]})
    assert report and secret[:6] not in json.dumps(report)


def test_a_link_is_not_read(tmp_path):
    (tmp_path / "real.json").write_text(json.dumps(REPORT))
    (tmp_path / "report.json").symlink_to(tmp_path / "real.json")
    assert read_report(tmp_path / "report.json", tmp_path)[0] is None


@pytest.mark.parametrize(
    "name",
    ["mcp__chrome-devtools__new_page", "playwright-run1_browser_navigate", "chrome-devtools.new_page", "new_page", "browser_click"],
)
def test_browser_calls_are_known_by_every_sdks_name_for_them(name):
    log = BrowserLog()
    log.record("Bash", True, "exit 1")
    assert log.summary() == {"status": "unused", "calls": 0, "error": None}
    log.record(name, True, "The browser is already\nrunning")
    assert log.summary() == {"status": "failed", "calls": 1, "error": "The browser is already running"}
    log.record(name, False, "ok")
    assert log.summary() == {"status": "ok", "calls": 2, "error": None}


@pytest.mark.parametrize(
    "name,read",
    [
        ("playwright-run1_browser_snapshot", True), ("chrome-devtools-run1_take_snapshot", True),
        ("mcp__rae-browser-run1__browser_navigate", True), ("playwright-run1_browser_close", False),
        ("playwright-browser_snapshot", True), ("playwright-browser_close", False),
    ],
)  # fmt: skip
def test_a_page_counts_as_read_under_every_sdks_name_for_it(name, read):
    log = BrowserLog()
    log.record(name, False, "ok")
    assert log.page_read is read


def test_another_servers_tool_of_the_same_name_is_not_the_browsers():
    log = BrowserLog()
    log.record("mcp__macos-control__take_screenshot", False, "ok")
    assert log.summary()["status"] == "unused" and not log.page_read


def test_one_run_at_a_time_takes_the_saved_profile():
    first, second = SavedProfile(), SavedProfile()
    assert first.claim() and first.claim()
    assert not second.claim()
    first.release()
    assert second.claim()
    second.release()


def test_a_playwright_run_beside_another_gets_its_own_profile(tmp_path):
    first, second = (build("claude", tmp_path / str(i), "auto") for i in range(2))
    assert "--isolated" not in first._browser_server().args
    assert "--isolated" in second._browser_server().args
    first._run_ended()
    assert "--isolated" not in second._browser_server().args
    second._run_ended()


@pytest.mark.parametrize("sdk", SDKS)
def test_every_sdks_run_is_told_to_check_values_and_report(tmp_path, sdk):
    eng = build(sdk, tmp_path, "chrome-mcp")
    system, _ = eng._run_prompts()
    assert "Check the values" in system and str(eng.work_dir) in system and str(eng._report_path) in system


def test_a_session_run_is_not_asked_for_a_report(tmp_path):
    eng = build("claude", tmp_path, "chrome-mcp")
    eng.interactive = True
    system, _ = eng._run_prompts()
    assert "Run report" not in system and "Check the values" in system
    assert eng.run_notes().report is None and eng.run_notes().warnings == []


def test_the_report_and_a_dead_browser_reach_the_json_result(tmp_path, monkeypatch):
    """The whole path of `agent --json`: the work folder exists for the run, its report is read, then it goes."""
    from click.testing import CliRunner

    from reverse_api.cli import commands as cli

    seen: dict[str, Any] = {}

    async def analyze(self: Any) -> dict[str, Any]:
        seen["dir"], seen["sync"] = self.work_dir, self.enable_sync
        assert self.work_dir.is_dir()
        self._report_path.write_text(json.dumps(REPORT))
        self.scripts_dir.mkdir(parents=True, exist_ok=True)
        client = self.scripts_dir / "api_client.py"
        client.write_text("")
        self.message_store.save_tool_result("mcp__chrome-devtools__new_page", True, "The browser is already running")
        return {"script_path": str(client), "usage": {"estimated_cost_usd": 0.1}}

    monkeypatch.setattr("reverse_api.engines.claude.agent.ClaudeAutoEngineer.analyze_and_generate", analyze)
    monkeypatch.chdir(tmp_path)
    context.config_manager.set("real_time_sync", True)
    result = CliRunner().invoke(cli.main, ["agent", "-p", "jobs", "--headless", "-o", str(tmp_path / "out"), "--json"])
    payload = json.loads(result.stdout.splitlines()[-1])
    assert result.exit_code == 0 and payload["status"] == "ok"
    assert payload["report"]["items"]["count"] == 71
    assert payload["browser"] == {"status": "failed", "calls": 1, "error": "The browser is already running"}
    assert [w["code"] for w in payload["warnings"]] == ["browser_failed"]
    assert not seen["dir"].exists()
    assert seen["sync"] is False and not (tmp_path / "scripts").exists()


def test_a_run_over_budget_keeps_its_cost_and_its_unchecked_client(tmp_path):
    class Engineer(ClaudeEngineer):
        async def analyze_and_generate(self) -> dict[str, Any] | None:
            (self.scripts_dir / "api_client.py").write_text("")
            self.usage_metadata = {"estimated_cost_usd": 0.6}
            assert self._over_budget()
            self.ui.error(self._budget_error())
            return None

    eng = Engineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    eng.max_cost = 0.5
    failed = run_engine(eng).failed()
    assert failed is not None
    assert failed["error_kind"] == "budget_exceeded" and "$0.5" in failed["error"] and "$0.60" in failed["error"]
    assert failed["usage"] == {"estimated_cost_usd": 0.6} and Path(failed["script_path"]).name == "api_client.py"


async def test_claude_stops_at_the_budget_and_reports_what_it_spent(tmp_path):
    from unittest.mock import MagicMock

    from claude_agent_sdk import ResultMessage

    eng = ClaudeEngineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    eng.ui = MagicMock()
    eng.max_cost = 0.5

    async def answers():
        yield ResultMessage(
            subtype="error_max_budget_usd", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=3, session_id="s",
            total_cost_usd=0.53, usage={"input_tokens": 10, "output_tokens": 5},
        )  # fmt: skip

    client = MagicMock()
    client.receive_response = answers
    assert await eng._process_streaming_response(client) is None
    assert eng.budget_exceeded and eng.usage_metadata["estimated_cost_usd"] == 0.53
    assert "budget of $0.5" in eng.ui.error.call_args.args[0]


@pytest.mark.parametrize("costs,interactive", [([0.5], True), ([0.1, 0.6], True), ([0.1, 0.6], False)])
async def test_a_successful_claude_result_at_the_limit_stops_further_turns(tmp_path, costs, interactive):
    from unittest.mock import AsyncMock, MagicMock, patch

    from claude_agent_sdk import ResultMessage

    eng = ClaudeEngineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path), interactive=interactive)
    eng.ui = MagicMock()
    eng.max_cost = 0.5
    replies = iter(costs)

    async def answers():
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False, num_turns=1, session_id="s", total_cost_usd=next(replies)
        )

    with (
        patch("reverse_api.engines.claude.engineer.ClaudeSDKClient") as sdk,
        patch.object(eng, "_run_prompts", return_value=("system", "start")),
        patch.object(eng, "_prompt_follow_up", new_callable=AsyncMock, side_effect=["again", None]) as follow_up,
    ):
        client = sdk.return_value.__aenter__.return_value
        client.query = AsyncMock()
        client.receive_response = answers
        await eng.analyze_and_generate()
    assert eng.budget_exceeded and eng.usage_metadata["estimated_cost_usd"] == costs[-1]
    assert client.query.await_count == len(costs)
    assert follow_up.await_count == (len(costs) - 1 if interactive else 0)
    assert "budget" in eng.ui.error.call_args.args[0]


async def test_opencode_is_interrupted_at_the_budget(tmp_path, monkeypatch):
    from tests.fake_opencode import FakeOpenCode, pause, started, succeeded, usage

    fake = FakeOpenCode(turn=[started(), usage(cost=0.2), usage(cost=0.6), pause(0.2), succeeded()]).install(monkeypatch)
    eng = build("opencode", tmp_path, "agent-browser")
    eng.max_cost = 0.5
    assert await eng.analyze_and_generate() is None
    assert eng.budget_exceeded and eng.usage_metadata["estimated_cost_usd"] == 0.6
    assert any(path.endswith("/interrupt") for path in fake.paths())


@pytest.mark.parametrize("command", [["agent", "-p", "x"], ["engineer", "run1"]])
def test_a_budget_the_sdk_cannot_hold_is_refused_before_the_run(command):
    from click.testing import CliRunner

    from reverse_api.cli import commands as cli

    context.config_manager.set("sdk", "codex")
    context.session_manager.add_run("run1", "x", mode="manual")
    har = get_har_dir("run1", None) / "recording.har"
    har.parent.mkdir(parents=True, exist_ok=True)
    har.write_text("{}")
    result = CliRunner().invoke(cli.main, [*command, "--json", "--max-cost", "1"])
    payload = json.loads(result.stdout.splitlines()[-1])
    assert result.exit_code == 2 and payload["error_kind"] == "misuse" and "codex" in payload["error"]


@pytest.mark.parametrize("command", [["agent", "-p", "x", "--headless"], ["engineer", "run1"]])
@pytest.mark.parametrize("sdk", ["cursor", "claude", "opencode"])
def test_dry_run_checks_the_same_budget_as_the_run(command, sdk, monkeypatch):
    from unittest.mock import patch

    from click.testing import CliRunner

    from reverse_api.cli import main
    from reverse_api.engines.registry import budget_refusal

    context.config_manager.set("sdk", sdk)
    har = get_har_dir("run1", None) / "recording.har"
    har.parent.mkdir(parents=True, exist_ok=True)
    har.write_text("{}")
    monkeypatch.setattr("shutil.which", lambda name: name)
    with patch("subprocess.run") as node:
        node.return_value.stdout = "v22"
        result = CliRunner().invoke(main, [*command, "--dry-run", "--max-cost", "1"])
    payload = json.loads(result.stdout)
    check = next(c for c in payload["checks"] if c["name"] == "max_cost")
    refusal = budget_refusal(sdk, 1)
    if refusal:
        assert result.exit_code == 1 and payload["error_kind"] == "misuse"
        assert check["status"] == payload["status"] == "error"
        assert check["message"] == refusal["error"] and refusal["error"] in payload["error"]
    else:
        assert result.exit_code == 0 and check["status"] == payload["status"] == "ok"


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "x"])
def test_a_budget_is_a_positive_amount(value):
    from click.testing import CliRunner

    from reverse_api.cli import commands as cli

    assert CliRunner().invoke(cli.main, ["agent", "-p", "x", "--json", "--max-cost", value]).exit_code == 2


def test_a_browser_error_never_shows_a_credential(tmp_path):
    eng = build("claude", tmp_path, "chrome-mcp")
    secret = fake_secret("tok")
    (eng.scripts_dir / ".env").write_text(f"SESSION={secret}\n")
    padding = "x" * 295
    eng.message_store.save_tool_result("new_page", True, f"{padding} {secret} could not be opened")
    notes = eng.run_notes()
    assert notes.browser and secret[:4] not in json.dumps(notes.fields())
    assert notes.browser["error"] == "the browser's error held a credential, so it is left out"


def test_a_browser_error_never_shows_a_cookie(tmp_path):
    eng = build("claude", tmp_path, "chrome-mcp")
    secret = fake_secret()
    eng.message_store.save_tool_result("new_page", True, f"request failed, sent Cookie: session={secret}; theme=dark")
    assert secret not in json.dumps(eng.run_notes().fields())


async def test_a_reopened_session_is_told_its_new_work_folder(tmp_path, monkeypatch):
    eng = build("opencode", tmp_path, "auto")
    eng.resume_session = "s1"

    async def typed() -> str:
        return "add paging"

    monkeypatch.setattr(eng, "_prompt_follow_up", typed)
    message = await eng._opening_message("brief")
    assert message and message.startswith("add paging") and str(eng.work_dir) in message


def test_a_failed_later_turn_counts_in_the_runs_cost(tmp_path):
    class Engineer(ClaudeEngineer):
        async def analyze_and_generate(self) -> dict[str, Any] | None:
            self.usage_metadata = {"estimated_cost_usd": 0.4}
            return {"script_path": "x", "usage": {"estimated_cost_usd": 0.2}}

    eng = Engineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    assert run_engine(eng).result == {"script_path": "x", "usage": {"estimated_cost_usd": 0.4}}


async def test_opencode_usage_that_never_came_is_unknown(tmp_path, monkeypatch):
    from tests.fake_opencode import FakeOpenCode, failed

    FakeOpenCode(turn=[failed("no")]).install(monkeypatch)
    eng = build("opencode", tmp_path, "agent-browser")

    async def nothing(client: Any) -> None:
        eng.sessions.update_usage()

    monkeypatch.setattr(eng.sessions, "final_usage", nothing)
    assert await eng.analyze_and_generate() is None
    assert "estimated_cost_usd" not in eng.usage_metadata


def test_two_runs_of_one_id_do_not_share_a_work_folder(tmp_path):
    first, second = build("claude", tmp_path, "auto"), build("claude", tmp_path, "auto")
    assert first.run_id == second.run_id and first.work_dir != second.work_dir


def test_a_follow_up_past_the_budget_ends_the_run_with_its_whole_cost(tmp_path):
    class Engineer(ClaudeEngineer):
        async def analyze_and_generate(self) -> dict[str, Any] | None:
            self.usage_metadata = {"estimated_cost_usd": 0.56}
            assert self._over_budget()
            return {"script_path": "x", "usage": {"estimated_cost_usd": 0.2}}  # the turn before

    eng = Engineer(run_id="run1", har_path=tmp_path / "x.har", prompt="p", output_dir=str(tmp_path), interactive=False)
    eng.max_cost = 0.5
    outcome = run_engine(eng)
    failed = outcome.failed()
    assert outcome.result is None and failed is not None
    assert failed["error_kind"] == "budget_exceeded" and failed["usage"] == {"estimated_cost_usd": 0.56}


@pytest.mark.parametrize(("seen", "final"), [(0.4, 0.65), (0.52, 0.65)])
async def test_what_opencode_reports_last_counts_against_the_budget(tmp_path, monkeypatch, seen, final):
    from tests.fake_opencode import FakeOpenCode, started, succeeded, usage

    fake = FakeOpenCode(turn=[started(), usage(cost=seen), succeeded()]).install(monkeypatch)
    eng = build("opencode", tmp_path, "agent-browser")
    eng.max_cost = 0.5
    real = eng.sessions.final_usage

    async def late(client: Any) -> None:
        for session in fake.sessions.values():
            session["cost"] = final
        await real(client)

    monkeypatch.setattr(eng.sessions, "final_usage", late)
    assert await eng.analyze_and_generate() is None
    assert eng.budget_exceeded and eng.usage_metadata["estimated_cost_usd"] == final


def test_every_run_of_a_session_is_held_to_its_budget(monkeypatch):
    from unittest.mock import patch

    from click.testing import CliRunner

    from reverse_api.cli import commands as cli

    context.config_manager.set("sdk", "claude")
    monkeypatch.setattr(cli_start, "in_terminal", lambda: True)
    with patch("reverse_api.repl.entry.run_session") as session, patch.object(cli_runs, "engineer_from_prompt") as later:
        CliRunner().invoke(cli.main, ["engineer", "run1", "--max-cost", "0.5"])
        session.call_args.kwargs["runner"]("again", None)
    assert session.call_args.kwargs["max_cost"] == 0.5
    assert later.call_args.kwargs["max_cost"] == 0.5


def test_a_second_source_settles_many_repeats(tmp_path):
    check = {"method": "second_source", "source": "GET /sitemap.xml", "count": 90}
    items = {"count": 90, "repeated": 10, "site_total": 100, "total_source": "100 jobs", "complete": True, "check": check}
    report, _ = read(tmp_path, {**REPORT, "pagination": {"type": "page", "page_size": 10}, "items": items, "fields": {}})
    assert report and report["items"]["complete"] is True


@pytest.mark.parametrize(
    ("items", "complete", "codes"),
    [
        ({"limited": True, "listed": 694}, True, []),
        ({"limited": True, "listed": 400}, None, ["incomplete_items"]),
        ({"limited": True}, None, []),
        ({"limited": False, "listed": 694}, None, ["incomplete_items"]),  # a full run that returned 5
        ({"limited": True, "listed": 3}, None, []),  # shorter than the part that was opened
        ({"limited": True, "listed": 694, "site_total": None}, None, ["completeness_unverified"]),
        ({"limited": True, "listed": 694, "lists": {"found": 8, "read": 1}}, None, ["incomplete_items"]),
        ({"limited": True, "listed": 694, "lists": {"found": 2, "read": 3}}, None, ["completeness_unverified"]),
    ],
)
def test_a_list_read_to_its_end_is_complete_without_opening_every_item(tmp_path, items, complete, codes):
    counts = {"count": 5, "site_total": 694, "total_source": "the API's total field", "complete": True, **items}
    report, warnings = read(tmp_path, {**REPORT, "fields": {}, "items": counts})
    assert report and report["items"]["complete"] is complete
    assert warnings == codes


@pytest.mark.parametrize(
    ("said", "kept"),
    [
        ({"found": 8, "read": 7}, {"found": 8, "read": 7}),
        ({"found": 8, "read": 0}, {"found": 8, "read": 0}),
        ({"found": 2, "read": 3}, None),
        ("7 of 8", None),
    ],
)
def test_the_share_of_the_sites_lists_is_kept_when_it_makes_sense(tmp_path, said, kept):
    report, _ = read(tmp_path, {**REPORT, "items": {**REPORT["items"], "lists": said}})
    assert report and report["items"]["lists"] == kept


def test_a_session_quoted_to_explain_a_refusal_is_masked(tmp_path):
    session = fake_secret() + fake_secret()
    reason = f"403 even with Cookie: sessionid={session}; lang=de"
    report, _ = read(tmp_path, {**REPORT, "outcome": "blocked", "reason": reason, "notes": ["cookie: from the home page, renewed daily"]})
    assert report and session not in json.dumps(report) and "lang=de" in report["reason"]
    assert report["notes"] == ["cookie: from the home page, renewed daily"]


@pytest.mark.parametrize(
    ("outcome", "said", "kept"),
    [
        ("blocked", "challenge", "challenge"),
        ("blocked", "site_down", "site_down"),
        ("blocked", "a wall", "other"),
        ("blocked", None, "other"),
        ("ok", "timeout", None),
    ],
)
def test_what_kept_the_run_out_is_one_of_a_few_words(tmp_path, outcome, said, kept):
    report, _ = read(tmp_path, {**REPORT, "outcome": outcome, "blocked_by": said})
    assert report and report["blocked_by"] == kept
    assert bool(report["to_unblock"]) is (kept in ("challenge", "site_down"))


@pytest.mark.parametrize("blocked_by", ["refused", "challenge", "login"])
def test_a_run_in_the_users_own_chrome_is_not_told_to_try_it(tmp_path, blocked_by):
    path = tmp_path / "report.json"
    path.write_text(json.dumps({**REPORT, "outcome": "blocked", "blocked_by": blocked_by}), encoding="utf-8")
    elsewhere, own = (read_report(path, tmp_path, own_chrome=o)[0] for o in (False, True))
    assert elsewhere and "chrome-mcp" in elsewhere["to_unblock"]
    assert own and own["to_unblock"] and "chrome-mcp" not in own["to_unblock"]


@pytest.mark.parametrize(("source", "complete"), [
    ("显示 1～10 条，共 90 条", None),
    ("顯示 1〜10 筆，共 90 筆", None),
    ("显示 1~10 条，共 90 条", None),
    ("全90件中 1～10件", None),
    ("1〜10件 / 全90件", None),
    ("全1,234件中 1,001～1,040件", None),
    ("顯示 1～40 筆，共 40 筆", True),
    ("全40件中 1～40件", True),
    ("1〜40件 / 全40件", True),
    ("联系我们 公司简介", True),
])
def test_page_end_recognizes_explicit_east_asian_item_ranges(tmp_path, source, complete):
    items = {"count": 40, "complete": True, "check": {"method": "page_end", "source": source}}
    report, warnings = read(tmp_path, {**REPORT, "pagination": {"type": "none"}, "items": items})
    assert report and report["items"]["complete"] is complete
    assert warnings == ([] if complete else ["completeness_unverified"])
