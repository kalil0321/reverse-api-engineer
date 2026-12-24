"""Tests for client_check.py: what the agent hears when it reports its client as done."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from reverse_api import client_check
from reverse_api.client_check import ClientCheck
from reverse_api.run_report import read_report
from tests.fake_secrets import fake_secret
from tests.test_agent_mode import build
from tests.test_run_report import REPORT

UNPROVEN = {"pagination": {"type": "none"}, "items": {"count": 7, "complete": True}, "fields": {}}


def write(tmp_path: Path, **change: Any) -> Path:
    path = tmp_path / "report.json"
    path.write_text(json.dumps({**REPORT, **change}))
    return path


@pytest.fixture
def scripts(tmp_path):
    folder = tmp_path / "scripts"
    folder.mkdir()
    (folder / "api_client.py").write_text("print('ok')\n")
    return folder


def test_a_sound_client_has_nothing_left(tmp_path, scripts):
    assert ClientCheck(scripts, write(tmp_path)).left_to_do() is None


def test_an_unproven_list_sends_the_agent_back_to_the_page_once(tmp_path, scripts):
    check = ClientCheck(scripts, write(tmp_path, **UNPROVEN))
    asked = check.left_to_do()
    assert asked and "the 7 items" in asked and "/page/2" in asked and "valid answer" in asked
    assert check.left_to_do() is None


def test_what_shows_up_after_a_fix_is_asked_for_too(tmp_path, scripts):
    path = tmp_path / "report.json"
    check = ClientCheck(scripts, path)
    assert "no run report" in (check.left_to_do() or "")
    write(tmp_path, sample=[])
    assert "`sample` is empty" in (check.left_to_do() or "")


def test_a_hardcoded_secret_is_named_while_it_can_be_fixed_and_never_quoted(tmp_path, scripts):
    secret = fake_secret() + fake_secret("_") + fake_secret()
    (scripts / "api_client.py").write_text(f'API_KEY = "{secret}"\n')
    check = ClientCheck(scripts, None)
    said = [check.left_to_do() for _ in range(3)]
    assert said[0] and "api_client.py:1" in said[0] and secret not in said[0]
    assert said[1] and said[2] is None  # the scan at the end of the run fails it
    (scripts / "api_client.py").write_text("print('ok')\n")
    assert ClientCheck(scripts, None).left_to_do() is None


def test_advice_keeps_braces_of_a_message(tmp_path, scripts):
    path = write(tmp_path, fields={"{town}": {"filled": 71, "wrong": 5}})
    assert "{town} (5 of 71)" in (ClientCheck(scripts, path).left_to_do() or "")


def test_every_advice_is_for_a_warning_that_exists():
    source = Path(read_report.__code__.co_filename).read_text(encoding="utf-8")
    assert all(f'_warning("{code}"' in source for code in client_check._ADVICE)


async def test_claude_hears_it_from_its_own_tool(tmp_path):
    eng = build("claude", tmp_path, "auto")
    events: list[dict[str, Any]] = []
    eng._json_event_sink = events.append
    tool = eng._build_verification_tool()
    first = await tool.handler({})
    assert first["is_error"] and "no run report" in first["content"][0]["text"] and events == []
    eng._report_path.parent.mkdir(exist_ok=True)
    eng._report_path.write_text(json.dumps(REPORT))
    second = await tool.handler({})
    assert "is_error" not in second and [e["event"] for e in events] == ["client_executed"]
