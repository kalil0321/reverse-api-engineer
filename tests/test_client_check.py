"""Tests for checks/client.py: what the agent hears when it reports its client as done."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from reverse_api.checks import client as client_check
from reverse_api.checks.client import ClientCheck
from reverse_api.checks.report import read_report
from tests.fake_secrets import fake_secret
from tests.test_agent_mode import build
from tests.test_run_report import REPORT

UNPROVEN = {"pagination": {"type": "none"}, "items": {"count": 7, "complete": True}, "fields": {}}


def write(tmp_path: Path, **change: Any) -> Path:
    path = tmp_path / "report.json"
    path.write_text(json.dumps({**REPORT, **change}))
    return path


def checked(scripts: Path, report_path: Path | None, *, has_browser: bool = True) -> ClientCheck:
    return ClientCheck(scripts / "api_client.py", report_path, has_browser=has_browser)


@pytest.fixture
def scripts(tmp_path):
    folder = tmp_path / "scripts"
    folder.mkdir()
    (folder / "api_client.py").write_text("print('ok')\n")
    return folder


def test_a_sound_client_has_nothing_left(tmp_path, scripts):
    assert checked(scripts, write(tmp_path)).left_to_do() is None


def test_an_unproven_list_sends_the_agent_back_to_the_page_once(tmp_path, scripts):
    check = checked(scripts, write(tmp_path, **UNPROVEN))
    asked = check.left_to_do()
    assert asked and "the 7 items" in asked and "/page/2" in asked and "valid answer" in asked
    assert check.left_to_do() is None


def test_what_shows_up_after_a_fix_is_asked_for_too(tmp_path, scripts):
    path = tmp_path / "report.json"
    check = checked(scripts, path)
    assert "no run report" in (check.left_to_do() or "")
    write(tmp_path, sample=[])
    assert "`sample` is empty" in (check.left_to_do() or "")


def test_a_hardcoded_secret_is_named_while_it_can_be_fixed_and_never_quoted(tmp_path, scripts):
    secret = fake_secret() + fake_secret("_") + fake_secret()
    (scripts / "api_client.py").write_text(f'API_KEY = "{secret}"\n')
    check = checked(scripts, None)
    said = [check.left_to_do() for _ in range(3)]
    assert said[0] and "api_client.py:1" in said[0] and secret not in said[0]
    assert said[1] and said[2] is None  # the scan at the end of the run fails it
    (scripts / "api_client.py").write_text("print('ok')\n")
    assert checked(scripts, None).left_to_do() is None


def test_advice_keeps_braces_of_a_message(tmp_path, scripts):
    path = write(tmp_path, fields={"{town}": {"filled": 71, "wrong": 5}})
    assert "{town} (5 of 71)" in (checked(scripts, path).left_to_do() or "")


def test_every_advice_is_for_a_warning_that_exists():
    source = Path(read_report.__code__.co_filename).read_text(encoding="utf-8")
    assert all(f'_warning("{code}"' in source for code in client_check._ADVICE)


def test_a_run_without_a_browser_is_sent_to_its_capture(tmp_path, scripts):
    asked = checked(scripts, write(tmp_path, **UNPROVEN), has_browser=False).left_to_do()
    assert asked and "captured response" in asked and "rendered page" not in asked


def test_a_list_the_site_says_is_longer_is_sent_back(tmp_path, scripts):
    items = {"count": 10, "site_total": 30, "total_source": "nbHits", "complete": True}
    assert "10 of the 30" in (checked(scripts, write(tmp_path, items=items, fields={})).left_to_do() or "")


def test_a_client_saved_elsewhere_is_missed(tmp_path, scripts):
    (scripts / "api_client.py").rename(scripts / "client.py")
    assert "no client at" in (checked(scripts, None).left_to_do() or "")


def test_without_a_report_none_is_asked_for(scripts):
    (scripts / "api_client.py").unlink()
    assert "update the report" not in (checked(scripts, None).left_to_do() or "")


def test_a_password_used_as_a_field_name_is_not_repeated(tmp_path, scripts):
    secret = fake_secret('a"b') + fake_secret("_")
    (scripts / ".env").write_text(f"ACME_PASSWORD='{secret}'\n")
    asked = checked(scripts, write(tmp_path, fields={secret: {"filled": 71, "wrong": 5}})).left_to_do()
    assert asked and secret not in asked


async def test_two_calls_at_once_count_once(tmp_path):
    eng = build("claude", tmp_path, "auto")
    events: list[dict[str, Any]] = []
    eng._json_event_sink = events.append
    ready(eng)
    tool = eng._build_verification_tool()
    await asyncio.gather(tool.handler({}), tool.handler({}))
    assert len(events) == 1


def ready(eng: Any) -> None:
    eng.scripts_dir.mkdir(parents=True, exist_ok=True)
    (eng.scripts_dir / "api_client.py").write_text("print('ok')\n")
    eng._report_path.parent.mkdir(exist_ok=True)
    eng._report_path.write_text(json.dumps(REPORT))


async def test_claude_hears_it_from_its_own_tool(tmp_path):
    eng = build("claude", tmp_path, "auto")
    events: list[dict[str, Any]] = []
    eng._json_event_sink = events.append
    tool = eng._build_verification_tool()
    first = await tool.handler({})
    assert first["is_error"] and "no run report" in first["content"][0]["text"] and events == []
    ready(eng)
    second = await tool.handler({})
    assert "is_error" not in second and [e["event"] for e in events] == ["client_executed"]


def test_the_end_of_a_page_nobody_opened_is_not_a_proof(tmp_path, scripts):
    seen = False
    items = {"count": 6, "complete": True, "check": {"method": "page_end", "source": "Your application  Contact", "count": None}}
    path = write(tmp_path, pagination={"type": "none"}, items=items, fields={})
    check = ClientCheck(scripts / "api_client.py", path, has_browser=True, page_seen=lambda: seen)
    asked = check.left_to_do()
    assert asked and "has not used its browser" in asked and "/page/2" not in asked
    assert check.left_to_do() is None, "asked once"
    report, warnings = read_report(path, scripts, page_seen=False)
    assert report and report["items"]["complete"] is None and [w["code"] for w in warnings] == ["completeness_unverified"]
    seen = True
    assert ClientCheck(scripts / "api_client.py", path, has_browser=True, page_seen=lambda: seen).left_to_do() is None


@pytest.mark.parametrize("provider,seen", [("auto", False), ("chrome-mcp", False), ("agent-browser", True)])
def test_a_browser_counts_as_used_once_a_call_worked(tmp_path, provider, seen):
    eng = build("claude", tmp_path, provider)
    assert eng._page_seen() is seen
    eng._browser_log.record("mcp__chrome-devtools__list_pages", False, "1: about:blank")
    assert eng._page_seen() is seen
    eng._browser_log.record("mcp__chrome-devtools__take_snapshot", False, "the list")
    assert eng._page_seen()


async def test_a_client_that_was_never_written_is_never_recorded(tmp_path):
    eng = build("claude", tmp_path, "auto")
    events: list[dict[str, Any]] = []
    eng._json_event_sink = events.append
    tool = eng._build_verification_tool()
    answers = [await tool.handler({}) for _ in range(3)]
    assert all(answer["is_error"] for answer in answers) and events == []


@pytest.mark.parametrize("written,interactive,asked", [(False, False, 1), (True, False, 0), (False, True, 0)])
async def test_a_run_that_stops_without_a_report_is_asked_for_it(tmp_path, written, interactive, asked):
    eng = build("claude", tmp_path, "auto")
    if written:
        ready(eng)
    eng.interactive = interactive
    client = AsyncMock()
    eng._process_streaming_response = AsyncMock(return_value={"usage": {"after": 2}})
    result = await eng._missing_report(client, {"usage": {"after": 1}})
    assert client.query.await_count == asked and result["usage"]["after"] == 1 + asked
