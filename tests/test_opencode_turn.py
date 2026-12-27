"""One OpenCode turn, end to end, against an OpenCode 2 server in memory (tests/fake_opencode.py)."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2 as httpx
import pytest

from reverse_api.engines.opencode import client as http_client
from reverse_api.engines.opencode import engineer as opencode_engineer
from reverse_api.engines.opencode import events as opencode_events
from reverse_api.engines.opencode import sessions as opencode_sessions
from reverse_api.engines.opencode import stream as opencode_stream
from reverse_api.engines.opencode.engineer import OpenCodeEngineer
from tests.fake_opencode import MODELS as FAKE_MODELS
from tests.fake_opencode import (
    SESSION,
    FakeOpenCode,
    broken,
    event,
    failed,
    gate,
    jobs,
    pause,
    running,
    said,
    started,
    succeeded,
    tool,
    usage,
    waiting,
    zero,
)
from tests.fake_secrets import fake_secret

SECRET, TOKEN = fake_secret(), fake_secret("t")


def make(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cls: type = OpenCodeEngineer, **kwargs: Any) -> Any:
    monkeypatch.setenv("OPENCODE_BASE_URL", "http://127.0.0.1:4096")
    monkeypatch.delenv("OPENCODE_PASSWORD", raising=False)
    monkeypatch.delenv("OPENCODE_SERVER_PASSWORD", raising=False)
    har = tmp_path / "recording.har"
    har.write_text('{"log": {"entries": []}}')
    options = {"opencode_provider": "opencode", "opencode_model": "big-pickle", **kwargs}
    eng = cls(run_id="run1", har_path=har, prompt="the jobs api", output_dir=str(tmp_path), **options)
    eng.ui = eng.opencode_ui = MagicMock()
    return eng


def errors(eng: Any) -> list[str]:
    return [str(c.args[0]) for c in eng.opencode_ui.error.call_args_list]


async def test_a_turn_opens_a_session_sends_the_prompt_and_streams_what_the_agent_does(tmp_path, monkeypatch):
    turn = [
        *tool("call_1", "shell", {"command": "ls"}, output="recording.har"),
        *said("I found the search endpoint and wrote the client."),
        usage(input=1200, output=300, cost=0.0),
        succeeded(),
    ]
    fake = FakeOpenCode(turn=turn).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    result = await eng.analyze_and_generate()

    assert result == {"script_path": str(eng.scripts_dir / "api_client.py"), "usage": eng.usage_metadata, "session_id": SESSION}
    session = fake.sent("POST", "/api/session")[0]
    assert session["model"] == {"providerID": "opencode", "id": "big-pickle"}
    assert "permissions" not in session  # the user's own OpenCode rules decide; requests are answered once
    assert session["location"] == {"directory": str(Path.cwd())}
    prompt = fake.sent("POST", f"/api/session/{SESSION}/prompt")[0]
    assert "the jobs api" in prompt["text"]
    eng.opencode_ui.tool_start.assert_called_once_with("shell", {"command": "ls"}, call_id="call_1")
    eng.opencode_ui.tool_result.assert_called_once_with("shell", False, "recording.har", call_id="call_1")
    shown = [c.args[0] for c in eng.opencode_ui.update_text.call_args_list]
    assert shown[-1] == "I found the search endpoint and wrote the client."
    assert eng.usage_metadata["input_tokens"] == 1200 and eng.usage_metadata["output_tokens"] == 300
    eng.opencode_ui.model_info.assert_called_once_with("opencode", "big-pickle")
    assert errors(eng) == []


async def test_every_request_carries_the_password_and_the_working_directory(tmp_path, monkeypatch):
    fake = FakeOpenCode().install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENCODE_PASSWORD", SECRET)

    await eng.analyze_and_generate()

    assert fake.authorizations == {httpx.BasicAuth("opencode", SECRET)._auth_header}
    assert fake.params("GET", "/api/model") == [{"location[directory]": str(Path.cwd())}]
    assert fake.params("GET", "/api/event") == [{"location[directory]": "/work"}]  # the session's own directory


async def test_a_failed_tool_shows_its_error(tmp_path, monkeypatch):
    FakeOpenCode(turn=[*tool("call_1", "webfetch", {"url": "https://x"}, error="403 Forbidden"), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    await eng.analyze_and_generate()

    eng.opencode_ui.tool_result.assert_called_once_with("webfetch", True, "403 Forbidden", call_id="call_1")
    assert [m["content"] for m in eng.message_store.load() if m["type"] == "tool_result"][0]["is_error"] is True


async def test_a_subagent_counts_for_usage_and_tools_but_its_text_is_not_the_agents(tmp_path, monkeypatch):
    child = "ses_child"
    turn = [
        event("session.created", sessionID=child, parentID=SESSION),
        *said("subagent chatter", sid=child, message="msg_c1"),
        *tool("call_9", "read", {"filePath": "a.py"}, sid=child),
        usage(input=100, output=10, sid=SESSION),
        usage(input=50, output=5, sid=child),
        event("session.text.delta", sessionID="ses_someone_else", assistantMessageID="m", ordinal=0, delta="not ours"),
        succeeded(),
    ]
    FakeOpenCode(turn=turn).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    await eng.analyze_and_generate()

    assert eng.opencode_ui.update_text.call_count == 0
    eng.opencode_ui.tool_start.assert_called_once()
    assert eng.usage_metadata["input_tokens"] == 150 and eng.usage_metadata["output_tokens"] == 15


async def test_a_paid_model_reporting_no_cost_is_priced_from_its_tokens(tmp_path, monkeypatch):
    FakeOpenCode(turn=[usage(input=1_000_000, output=0, cost=0.0), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_provider="anthropic", opencode_model="claude-opus-4-6")

    await eng.analyze_and_generate()

    assert eng.usage_metadata["cost"] > 0
    assert eng.usage_metadata["estimated_cost_usd"] == eng.usage_metadata["cost"]


async def test_a_priced_model_can_start_at_zero_and_be_charged_for_cache_reads(tmp_path, monkeypatch):
    FakeOpenCode(turn=[usage(), usage(cache_read=1_000_000), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_provider="anthropic", opencode_model="claude-opus-4-6")
    eng.max_cost = 1
    assert await eng.analyze_and_generate()
    assert eng.usage_metadata["estimated_cost_usd"] == 0.5


@pytest.mark.parametrize("record", [{}, {"cost": None}, {"cost": False}, {"cost": "0"}, {"cost": -1}, {"cost": float("nan")}, {"cost": float("inf")}])
def test_missing_or_invalid_opencode_cost_is_unknown(record):
    assert opencode_events.usage_of(record).get("cost") is None
    assert opencode_events.usage_of({"cost": 0})["cost"] == 0


@pytest.mark.parametrize("reported", [None, 0, 0.25])
@pytest.mark.parametrize("limit", [None, 1])
async def test_an_unpriced_model_needs_a_reported_cost_to_run_with_a_limit(tmp_path, monkeypatch, limit, reported):
    update = usage(input=100)
    update["data"]["cost"] = reported
    model = {"providerID": "gateway", "id": "unpriced"}
    fake = FakeOpenCode(models=[model], turn=[started(), update, succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_provider="gateway", opencode_model="unpriced")
    eng.max_cost = limit
    result = await eng.analyze_and_generate()
    assert eng.usage_metadata["input_tokens"] == 100
    assert eng.usage_metadata["estimated_cost_usd"] == eng.usage_metadata["cost"] == (reported or None)
    if limit and not reported:
        assert result is None and eng.budget_exceeded
        assert "--max-cost" in errors(eng)[-1] and "unknown" in errors(eng)[-1]
        assert fake.sent("POST", f"/api/session/{SESSION}/interrupt")
    else:
        assert result and not errors(eng)


@pytest.mark.parametrize("provider,model", [("opencode", "big-pickle"), ("opencode", "another"), ("ollama", "claude-opus-4-6")])
async def test_free_and_local_models_keep_zero_cost_under_a_limit(tmp_path, monkeypatch, provider, model):
    entry = {"providerID": provider, "id": model, "cost": [{"input": 0, "output": 0}] if provider == "opencode" else []}
    FakeOpenCode(models=[entry], turn=[usage(input=1_000_000), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_provider=provider, opencode_model=model)
    eng.BASE_URL = "https://opencode.example.com"
    eng.max_cost = 0.01
    assert await eng.analyze_and_generate()
    assert eng.usage_metadata["cost"] == eng.usage_metadata["estimated_cost_usd"] == 0


@pytest.mark.parametrize("unavailable", [False, True])
async def test_a_missing_final_cost_also_stops_a_capped_run(tmp_path, monkeypatch, unavailable):
    model = {"providerID": "gateway", "id": "unpriced"}
    routes = {("GET", f"/api/session/{SESSION}"): httpx.Response(404)} if unavailable else {}
    FakeOpenCode(models=[model], session_info={"id": SESSION, "tokens": {"output": 10}}, routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_provider="gateway", opencode_model="unpriced")
    eng.max_cost = 1
    assert await eng.analyze_and_generate() is None
    assert eng.budget_exceeded and eng.usage_metadata["estimated_cost_usd"] is None
    assert "--max-cost" in errors(eng)[-1]


async def test_a_paid_session_does_not_hide_an_unpriced_subagent(tmp_path, monkeypatch):
    model = {"providerID": "gateway", "id": "unpriced"}
    child = "child"
    created = event("session.created", parentID=SESSION, sessionID=child)
    turn = [started(), usage(input=100, cost=0.1), created, usage(input=5, sid=child), succeeded()]
    FakeOpenCode(models=[model], turn=turn, sessions={child: {"id": child, "parentID": SESSION}}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_provider="gateway", opencode_model="unpriced")
    eng.max_cost = 1
    assert await eng.analyze_and_generate() is None
    assert eng.budget_exceeded and eng.usage_metadata["estimated_cost_usd"] is None
    assert eng.usage_metadata["input_tokens"] == 105


async def test_usage_events_are_totals_and_are_not_added_up(tmp_path, monkeypatch):
    FakeOpenCode(turn=[usage(input=100, cost=0.5), usage(input=300, cost=1.5), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    await eng.analyze_and_generate()

    assert eng.usage_metadata["input_tokens"] == 300
    assert eng.usage_metadata["cost"] == 1.5


async def test_a_reopened_session_counts_only_this_turn_and_takes_the_model_chosen_now(tmp_path, monkeypatch):
    earlier = {"id": SESSION, "cost": 2.0, "tokens": {"input": 1000, "output": 100, "reasoning": 0, "cache": {"read": 0, "write": 0}}}
    fake = FakeOpenCode(turn=[usage(input=1500, output=150, cost=3.0), succeeded()], session_info=earlier).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.resume_session = SESSION
    monkeypatch.setattr(eng, "_prompt_follow_up", AsyncMock(return_value="now the pagination"))

    await eng.analyze_and_generate()

    assert fake.sent("POST", "/api/session") == []
    assert fake.sent("POST", f"/api/session/{SESSION}/model") == [{"model": {"providerID": "opencode", "id": "big-pickle"}}]
    assert fake.sent("POST", f"/api/session/{SESSION}/prompt") == [{"text": "now the pagination" + eng._work_dir_note()}]
    assert (eng.usage_metadata["input_tokens"], eng.usage_metadata["output_tokens"], eng.usage_metadata["cost"]) == (500, 50, 1.0)


async def test_a_provider_refusal_ends_the_run_with_its_message(tmp_path, monkeypatch):
    message = "Free usage limit reached. Connect a provider or subscribe to OpenCode Go to keep going, or switch models."
    FakeOpenCode(turn=[failed(message, kind="provider.free-limit", status=429)]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == [f"The provider refused the request: {message}"]
    assert [m["content"] for m in eng.message_store.load() if m["type"] == "error"] == [f"The provider refused the request: {message}"]


async def test_another_failure_says_its_kind_and_status(tmp_path, monkeypatch):
    FakeOpenCode(turn=[failed("model not found", kind="provider.model-not-found", status=404)]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == ["provider.model-not-found (404): model not found"]


async def test_a_retry_that_waiting_cannot_fix_stops_the_turn_and_its_subagents(tmp_path, monkeypatch):
    child = "ses_child"
    retry = event(
        "session.retry.scheduled",
        sessionID=child,
        assistantMessageID="m",
        attempt=1,
        at=0,
        error={"type": "provider.error", "message": "Insufficient credits", "status": 402},
    )
    fake = FakeOpenCode(turn=[event("session.created", sessionID=child, parentID=SESSION), retry], hold=True).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert errors(eng) == ["The provider refused the request: Insufficient credits"]
    assert {p for p in fake.paths() if p.endswith("/interrupt")} == {
        f"POST /api/session/{child}/interrupt",
        f"POST /api/session/{SESSION}/interrupt",
    }


async def test_a_retry_that_waiting_can_fix_is_shown_and_the_turn_goes_on(tmp_path, monkeypatch):
    retry = event(
        "session.retry.scheduled",
        sessionID=SESSION,
        assistantMessageID="m",
        attempt=2,
        at=0,
        error={"type": "provider.overloaded", "message": "Overloaded"},
    )
    FakeOpenCode(turn=[retry, succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    eng.opencode_ui.session_retry.assert_called_once_with(2, "Overloaded")


async def test_a_turn_opencode_stopped_by_itself_is_a_failure(tmp_path, monkeypatch):
    FakeOpenCode(turn=[event("session.execution.interrupted", sessionID=SESSION, reason="inactivity")]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == ["OpenCode stopped the turn (inactivity)."]


async def test_a_permission_still_asked_is_granted_for_this_once(tmp_path, monkeypatch):
    child = "ses_child"
    turn = [
        event("session.created", sessionID=child, parentID=SESSION),
        event("permission.asked", id="per_1", sessionID=SESSION, action="shell", resources=["rm -rf build"]),
        event("permission.asked", id="per_2", sessionID=child, action="edit", resources=["a.py"]),
        event("permission.asked", id="per_3", sessionID="ses_other", action="edit", resources=["b.py"]),
        succeeded(),
    ]
    fake = FakeOpenCode(turn=turn).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    await eng.analyze_and_generate()

    assert fake.sent("POST", f"/api/session/{SESSION}/permission/per_1/reply") == [{"decision": "once"}]
    assert fake.sent("POST", f"/api/session/{child}/permission/per_2/reply") == [{"decision": "once"}]
    assert fake.sent("POST", "/api/session/ses_other/permission/per_3/reply") == []


async def test_a_refused_permission_answer_ends_the_turn(tmp_path, monkeypatch):
    route = (
        "POST",
        f"/api/session/{SESSION}/permission/per_1/reply",
    )
    turn = [event("permission.asked", id="per_1", sessionID=SESSION, action="shell", resources=[]), succeeded()]
    FakeOpenCode(turn=turn, routes={route: httpx.Response(500)}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == ["Permission approval failed for shell: OpenCode returned HTTP 500."]


async def test_a_refused_permission_answer_for_a_subagent_stops_every_session_of_the_run(tmp_path, monkeypatch):
    child, sibling = "ses_child", "ses_sibling"
    turn = [
        event("session.created", sessionID=child, parentID=SESSION),
        event("session.created", sessionID=sibling, parentID=SESSION),
        event("permission.asked", id="per_2", sessionID=child, action="shell", resources=[]),
        succeeded(),
    ]
    route = ("POST", f"/api/session/{child}/permission/per_2/reply")
    fake = FakeOpenCode(turn=turn, routes={route: httpx.Response(500)}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == ["Permission approval failed for shell: OpenCode returned HTTP 500."]
    interrupted = {p for p in fake.paths() if p.endswith("/interrupt")}
    assert interrupted == {f"POST /api/session/{sid}/interrupt" for sid in (SESSION, child, sibling)}


async def test_a_permission_answer_lost_on_the_network_ends_the_turn_and_stops_the_session(tmp_path, monkeypatch):
    def lost(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset", request=request)

    turn = [event("permission.asked", id="per_1", sessionID=SESSION, action="shell", resources=[]), succeeded()]
    route = ("POST", f"/api/session/{SESSION}/permission/per_1/reply")
    fake = FakeOpenCode(turn=turn, routes={route: lost}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert len(errors(eng)) == 1 and "connection reset" in errors(eng)[0]
    assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()


async def test_a_refused_event_stream_fails_the_run_before_the_prompt_goes(tmp_path, monkeypatch):
    fake = FakeOpenCode(routes={("GET", "/api/event"): httpx.Response(502)}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert len(errors(eng)) == 1 and "OpenCode refused its event stream (HTTP 502)" in errors(eng)[0]
    assert fake.sent("POST", f"/api/session/{SESSION}/prompt") == []


def form(*fields: dict[str, Any], sid: str = SESSION) -> dict[str, Any]:
    return event("form.created", form={"id": "frm_1", "sessionID": sid, "title": "Login", "fields": list(fields)})


async def test_an_agents_question_is_put_to_the_user_and_answered_in_the_forms_terms(tmp_path, monkeypatch):
    field = {
        "key": "account",
        "type": "string",
        "title": "Which account?",
        "options": [{"value": "acc_a", "label": "Work"}, {"value": "acc_b", "label": "Home"}],
    }
    scopes = {
        "key": "scopes",
        "type": "multiselect",
        "title": "Which scopes?",
        "options": [{"value": "r", "label": "Read"}, {"value": "w", "label": "Write"}],
    }
    fake = FakeOpenCode(turn=[form(field, scopes), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    asked = AsyncMock(return_value={"Which account?": "Home", "Which scopes?": "Read, Write"})
    monkeypatch.setattr(eng, "_ask_user_questions", asked)

    await eng.analyze_and_generate()
    await asyncio.sleep(0)

    questions = asked.call_args.args[0]
    assert [q["question"] for q in questions] == ["Which account?", "Which scopes?"]
    assert questions[1]["multiSelect"] is True and [o["label"] for o in questions[0]["options"]] == ["Work", "Home"]
    assert fake.sent("POST", f"/api/session/{SESSION}/form/frm_1/reply") == [{"answer": {"account": "acc_b", "scopes": ["r", "w"]}}]


async def test_a_question_rae_cannot_put_is_cancelled_so_the_agent_goes_on(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[form({"key": "age", "type": "number", "title": "Age?"}), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    monkeypatch.setattr(eng, "_ask_user_questions", AsyncMock())

    await eng.analyze_and_generate()
    await asyncio.sleep(0)

    eng._ask_user_questions.assert_not_called()
    assert "DELETE /api/session/ses_test1/form/frm_1" in fake.paths()


async def test_an_answer_the_form_refuses_cancels_it(tmp_path, monkeypatch):
    reply = ("POST", f"/api/session/{SESSION}/form/frm_1/reply")
    fake = FakeOpenCode(turn=[form({"key": "q", "type": "string", "title": "Q?"}), succeeded()], routes={reply: httpx.Response(400)}).install(
        monkeypatch
    )
    eng = make(tmp_path, monkeypatch)
    monkeypatch.setattr(eng, "_ask_user_questions", AsyncMock(return_value={"Q?": "x"}))

    await eng.analyze_and_generate()
    await asyncio.sleep(0)

    assert "DELETE /api/session/ses_test1/form/frm_1" in fake.paths()


async def test_a_silent_server_ends_the_turn_and_stops_the_session(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_engineer, "SILENCE_LIMIT", 1.0)
    fake = FakeOpenCode(turn=[], hold=True).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert len(errors(eng)) == 1
    assert re.fullmatch(r"OpenCode sent nothing for \d+\.\d+s after 1 attempt; the turn was stopped\.", errors(eng)[0])
    assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()


async def test_the_silence_limit_can_be_configured_with_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("RAE_OPENCODE_SILENCE_LIMIT", "1")
    FakeOpenCode(turn=[], hold=True).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert eng.silence_limit == 1
    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert len(errors(eng)) == 1
    assert re.fullmatch(r"OpenCode sent nothing for \d+\.\d+s after 1 attempt; the turn was stopped\.", errors(eng)[0])


async def test_the_silence_timeout_reports_the_provider_retry_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_engineer, "SILENCE_LIMIT", 1.0)
    retry = event(
        "session.retry.scheduled",
        sessionID=SESSION,
        assistantMessageID="m",
        attempt=3,
        at=0,
        error={"type": "provider.overloaded", "message": "Overloaded"},
    )
    FakeOpenCode(turn=[started(), retry], hold=True).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert len(errors(eng)) == 1
    assert re.fullmatch(r"OpenCode sent nothing for \d+\.\d+s after 3 attempts; the turn was stopped\.", errors(eng)[0])


async def test_the_silence_timeout_reports_the_stream_attempts(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_engineer, "SILENCE_LIMIT", 1.0)
    counts = {"stream": 0}
    fake: FakeOpenCode

    async def stream_route(request: httpx.Request) -> httpx.Response:
        counts["stream"] += 1
        if counts["stream"] == 1:
            return httpx.Response(503, headers={"Retry-After": "0"})
        fake.routes.pop(("GET", "/api/event"), None)
        return await fake.handle(request)

    fake = FakeOpenCode(turn=[], hold=True, routes={("GET", "/api/event"): stream_route}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert len(errors(eng)) == 1
    assert re.fullmatch(r"OpenCode sent nothing for \d+\.\d+s after 2 attempts; the turn was stopped\.", errors(eng)[0])


async def test_a_stream_that_closes_before_the_turn_ends_is_a_failure(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[started(), *said("half")], hold=False).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == ["OpenCode closed its event stream before the turn ended."]
    assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()  # the prompt would go on running without rae


async def test_garbage_in_the_stream_is_skipped(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[succeeded()])
    real_sse = fake._sse
    fake._sse = lambda item: (b"data: {not json\n\n" if item.get("type") == "session.execution.succeeded" else b"") + real_sse(item)  # type: ignore[method-assign]
    fake.install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None


async def test_non_object_json_in_the_stream_is_skipped(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[succeeded()])
    real_sse = fake._sse
    garbage = b'data: 123\n\ndata: null\n\ndata: []\n\ndata: ["session.created"]\n\ndata: "text"\n\n'
    fake._sse = lambda item: (garbage if item.get("type") == "session.execution.succeeded" else b"") + real_sse(item)  # type: ignore[method-assign]
    fake.install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None


async def test_a_stop_interrupts_the_session_and_its_subagents(tmp_path, monkeypatch):
    child = "ses_child"
    fake = FakeOpenCode(turn=[event("session.created", sessionID=child, parentID=SESSION)], hold=True).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    task = asyncio.create_task(eng.analyze_and_generate())
    await asyncio.wait_for(fake.prompted.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as stopped:
        await task

    assert stopped.value.partial_result is None  # type: ignore[attr-defined]
    assert {p for p in fake.paths() if p.endswith("/interrupt")} == {
        f"POST /api/session/{child}/interrupt",
        f"POST /api/session/{SESSION}/interrupt",
    }
    assert errors(eng) == []


async def test_a_server_without_a_route_rae_needs_names_the_version_gap(tmp_path, monkeypatch):
    route = ("POST", f"/api/session/{SESSION}/prompt")
    FakeOpenCode(version="2.9.0", routes={route: httpx.Response(404, json={"_tag": "NotFound"})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng)[0].startswith(f"OpenCode answered 404 to POST /api/session/{SESSION}/prompt (OpenCode v2.9.0; rae is tested with v2.6.6)")


async def test_an_opencode_1_server_is_refused_with_what_to_do(tmp_path, monkeypatch):
    routes = {
        ("GET", "/api/info"): httpx.Response(404, json={"name": "NotFoundError"}),
        ("GET", "/global/health"): httpx.Response(200, json={"healthy": True, "version": "1.19.6"}),
    }
    fake = FakeOpenCode(routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == [
        "OpenCode v1.19.6 answers at http://127.0.0.1:4096, but rae needs OpenCode 2 (tested with v2.6.6). "
        "Stop that server so rae can start its own, or update it: npm i -g @opencode/cli."
    ]
    assert fake.sent("POST", "/api/session") == []


async def test_a_server_that_wants_another_password_says_where_to_find_it(tmp_path, monkeypatch):
    FakeOpenCode(routes={("GET", "/api/info"): httpx.Response(401, json={"_tag": "UnauthorizedError"})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == [
        "OpenCode at http://127.0.0.1:4096 wants a password: set OPENCODE_PASSWORD to the one `opencode serve` printed "
        "(user opencode), or stop that server so rae can start its own. "
        "If that server is OpenCode 1, update it: rae needs OpenCode 2 (npm i -g @opencode/cli)."
    ]


async def test_a_model_the_server_does_not_offer_is_refused_before_the_session(tmp_path, monkeypatch):
    fake = FakeOpenCode().install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_model="gone-model")

    assert await eng.analyze_and_generate() is None

    assert "opencode/gone-model is not available" in errors(eng)[0]
    assert fake.sent("POST", "/api/session") == []


async def test_a_password_protected_server_on_another_machine_runs_the_model_its_config_names(tmp_path, monkeypatch):
    password = f"pw-{tmp_path.name}"

    def info(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != httpx.BasicAuth("opencode", password)._auth_header:
            return httpx.Response(401, json={"_tag": "UnauthorizedError"})
        return httpx.Response(200, json={"version": "2.6.6"})

    local = {"id": "qwen38-flash", "providerID": "llama-server-local", "capabilities": {"tools": True}, "cost": [], "status": "active"}
    fake = FakeOpenCode(models=[*FAKE_MODELS, local], routes={("GET", "/api/info"): info}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_model="llama-server-local/qwen38-flash")
    eng.BASE_URL = "https://opencode.example.com"
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", password)

    assert await eng.analyze_and_generate() is not None

    session = fake.sent("POST", "/api/session")[0]
    assert session["model"] == {"providerID": "llama-server-local", "id": "qwen38-flash"}
    assert "location" not in session  # the server works in its own directory
    assert errors(eng) == []


async def test_an_ollama_model_written_with_its_provider_gets_rae_s_ollama_checks(tmp_path, monkeypatch):
    from reverse_api.engines.ollama.runtime import OllamaSetupError

    fake = FakeOpenCode().install(monkeypatch)
    prepare = AsyncMock(side_effect=OllamaSetupError("Ollama checked"))
    monkeypatch.setattr(opencode_engineer, "prepare_ollama_model", prepare)
    eng = make(tmp_path, monkeypatch, opencode_model="ollama/qwen3:4b")

    assert await eng.analyze_and_generate() is None

    prepare.assert_awaited_once_with("ollama/qwen3:4b")
    assert errors(eng) == ["Ollama checked"]
    assert fake.sent("POST", "/api/session") == []


async def test_a_refused_password_names_the_variable_it_came_from(tmp_path, monkeypatch):
    FakeOpenCode(routes={("GET", "/api/info"): httpx.Response(401, json={"_tag": "UnauthorizedError"})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.BASE_URL = "https://opencode.example.com"
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", f"stale-{tmp_path.name}")

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == [
        "OpenCode at https://opencode.example.com refused the password in OPENCODE_SERVER_PASSWORD (user opencode): "
        "set it to the server's. If that server is OpenCode 1, update it: rae needs OpenCode 2 (npm i -g @opencode/cli)."
    ]


async def test_credentials_in_the_server_address_are_neither_shown_nor_saved(tmp_path, monkeypatch):
    FakeOpenCode(routes={("GET", "/api/info"): httpx.Response(401, json={"_tag": "UnauthorizedError"})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.BASE_URL = f"https://opencode:{SECRET}@server.example"

    assert await eng.analyze_and_generate() is None

    assert errors(eng) and all(SECRET not in e for e in errors(eng))
    assert SECRET not in eng.message_store.messages_path.read_text()


async def test_the_engine_reaches_a_server_on_this_machine_without_the_environments_proxy(tmp_path, monkeypatch):
    eng = make(tmp_path, monkeypatch)
    async with eng._client() as client:
        assert client._trust_env is False


@pytest.mark.parametrize(
    "base_url,warned",
    [("http://gpu-box:4096", True), ("https://gpu-box", False), ("http://127.0.0.1:4096", False)],
)
async def test_a_password_sent_over_plain_http_to_another_machine_is_warned_about_once(tmp_path, monkeypatch, base_url, warned):
    monkeypatch.setattr(http_client, "_WARNED_PLAIN", set())
    FakeOpenCode().install(monkeypatch)
    monkeypatch.setenv("OPENCODE_PASSWORD", f"pw-{tmp_path.name}")
    for _ in range(2):
        eng = make(tmp_path, monkeypatch)
        monkeypatch.setenv("OPENCODE_PASSWORD", f"pw-{tmp_path.name}")
        eng.BASE_URL = base_url
        assert await eng.analyze_and_generate() is not None
        shown = [c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list if "plain http" in c.args[0]]
        assert shown == (
            [f"the OpenCode password goes to {base_url} over plain http, readable on the way: use https to reach a server on another machine."]
            if warned and _ == 0
            else []
        )


async def test_a_remote_servers_ollama_model_is_checked_in_its_catalog_and_not_on_this_machine(tmp_path, monkeypatch):
    theirs = {"id": "qwen3:4b", "providerID": "ollama", "capabilities": {"tools": True}, "cost": [], "status": "active"}
    fake = FakeOpenCode(models=[*FAKE_MODELS, theirs]).install(monkeypatch)
    monkeypatch.setattr(opencode_engineer, "prepare_ollama_model", AsyncMock(side_effect=AssertionError("probed this machine")))
    monkeypatch.setattr(opencode_engineer, "validate_opencode_ollama_provider", AsyncMock(side_effect=AssertionError("compared")))
    eng = make(tmp_path, monkeypatch, opencode_provider="ollama", opencode_model="qwen3:4b")
    eng.BASE_URL = "https://gpu.example"

    assert await eng.analyze_and_generate() is not None

    assert fake.sent("POST", "/api/session")[0]["model"] == {"providerID": "ollama", "id": "qwen3:4b"}
    assert [c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list] == [
        "OpenCode at https://gpu.example runs ollama/qwen3:4b on the Ollama it reaches: rae cannot check that it gives "
        "the model the 65,536-token context OpenCode needs."
    ]


async def test_a_model_named_like_a_shorthand_keeps_its_own_name(tmp_path, monkeypatch):
    private = {"id": "opus", "providerID": "private", "capabilities": {"tools": True}, "cost": [], "status": "active"}
    fake = FakeOpenCode(models=[*FAKE_MODELS, private]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_model="private/opus")

    assert await eng.analyze_and_generate() is not None

    assert fake.sent("POST", "/api/session")[0]["model"] == {"providerID": "private", "id": "opus"}


async def test_a_shorthand_names_the_model_it_stands_for(tmp_path, monkeypatch):
    fake = FakeOpenCode().install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_provider="anthropic", opencode_model="opus")

    assert await eng.analyze_and_generate() is not None

    assert fake.sent("POST", "/api/session")[0]["model"] == {"providerID": "anthropic", "id": "claude-opus-4-6"}


async def test_a_model_without_tools_is_refused(tmp_path, monkeypatch):
    FakeOpenCode().install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_model="no-tools")

    assert await eng.analyze_and_generate() is None

    assert "does not support tool calling" in errors(eng)[0]


async def test_heartbeats_do_not_count_as_the_run_working(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_engineer, "SILENCE_LIMIT", 1.0)
    fake = FakeOpenCode(turn=[started()], heartbeat=0.05).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert len(errors(eng)) == 1
    assert re.fullmatch(r"OpenCode sent nothing for \d+\.\d+s after 1 attempt; the turn was stopped\.", errors(eng)[0])
    assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()


async def test_another_sessions_events_do_not_count_as_the_run_working(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_engineer, "SILENCE_LIMIT", 1.0)
    other = event("session.text.delta", sessionID="ses_other", assistantMessageID="m", ordinal=0, delta="x")
    FakeOpenCode(turn=[started(), *[item for _ in range(200) for item in (pause(0.005), other)]]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert len(errors(eng)) == 1
    assert re.fullmatch(r"OpenCode sent nothing for \d+\.\d+s after 1 attempt; the turn was stopped\.", errors(eng)[0])


async def test_a_turn_waits_for_a_background_subagent_and_the_agents_next_execution(tmp_path, monkeypatch):
    child = "ses_child"
    turn = [
        started(),
        event("session.created", sessionID=child, parentID=SESSION),
        started(child),
        succeeded(),  # the agent waits for its background subagent without an execution of its own
        pause(0.1),
        usage(input=40, sid=child),
        succeeded(child),
        event("session.inbox.enqueued", sessionID=SESSION, inboxID="msg_r1", item={}),
        pause(0.05),
        event("session.inbox.delivered", sessionID=SESSION, inboxID="msg_r1"),
        started(),
        *said("The subagent found the endpoint."),
        usage(input=100),
        succeeded(),
    ]
    sessions = {child: {"id": child, "parentID": SESSION, **zero()}}
    FakeOpenCode(turn=turn, sessions=sessions).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    assert eng.opencode_ui.update_text.call_args_list[-1].args[0] == "The subagent found the endpoint."
    assert eng.usage_metadata["input_tokens"] == 140


async def test_a_turn_is_not_over_while_opencode_still_lists_the_session_as_running(tmp_path, monkeypatch):
    turn = [running(SESSION), started(), succeeded(), pause(0.2), started(), *said("done for real"), running(), succeeded()]
    FakeOpenCode(turn=turn).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    assert eng.opencode_ui.update_text.call_args_list[-1].args[0] == "done for real"


async def test_usage_reported_after_the_execution_ends_is_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.2)
    FakeOpenCode(turn=[started(), usage(input=100), succeeded(), pause(0.05), usage(input=230, cost=0.0)]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    assert eng.usage_metadata["input_tokens"] == 230


async def test_a_subagent_reopened_without_a_new_session_is_found_through_its_parent(tmp_path, monkeypatch):
    child = "ses_earlier_child"
    tokens = {"input": 100, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    earlier = {"id": child, "parentID": SESSION, "cost": 0, "tokens": tokens}
    turn = [
        started(),
        started(child),
        pause(0.05),  # rae looks the subagent up on its first event, before its usage moves
        *tool("call_7", "read", {"filePath": "a.py"}, sid=child),
        usage(input=150, sid=child),
        succeeded(child),
        succeeded(),
    ]
    fake = FakeOpenCode(turn=turn, sessions={child: earlier}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    eng.opencode_ui.tool_start.assert_called_once_with("read", {"filePath": "a.py"}, call_id="call_7")
    assert eng.usage_metadata["input_tokens"] == 50  # only this turn's part of the subagent's total
    assert fake.paths().count(f"GET /api/session/{child}") >= 1


async def test_a_stream_that_does_not_connect_sends_no_prompt(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_engineer, "CONNECT_WAIT", 0.1)
    fake = FakeOpenCode(connect_after=0.5).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert "OpenCode's event stream did not connect within 0s." in errors(eng)[0]
    assert fake.sent("POST", f"/api/session/{SESSION}/prompt") == []


async def test_a_refused_prompt_stops_the_stream_and_its_display(tmp_path, monkeypatch):
    route = ("POST", f"/api/session/{SESSION}/prompt")
    FakeOpenCode(routes={route: httpx.Response(400, json={"_tag": "InvalidRequestError", "message": "bad"})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    eng.opencode_ui.stop_streaming.assert_called()
    assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()] == []


async def test_a_finished_turn_stays_finished_when_its_details_cannot_be_read(tmp_path, monkeypatch):
    route = ("GET", f"/api/session/{SESSION}")
    FakeOpenCode(routes={route: httpx.Response(500)}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None
    assert errors(eng) == []


@pytest.mark.parametrize("details", [None, [], "not-an-object"])
async def test_a_finished_turn_stays_finished_when_its_details_are_not_an_object(tmp_path, monkeypatch, details):
    route = ("GET", f"/api/session/{SESSION}")
    FakeOpenCode(routes={route: httpx.Response(200, json={"data": details})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None
    assert errors(eng) == []


async def test_a_reopened_session_works_in_its_own_directory(tmp_path, monkeypatch):
    info = {"id": SESSION, "location": {"directory": "/projects/elsewhere"}, **zero()}
    fake = FakeOpenCode(session_info=info).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.resume_session = SESSION
    monkeypatch.setattr(eng, "_prompt_follow_up", AsyncMock(return_value="go on"))

    await eng.analyze_and_generate()

    assert fake.params("GET", "/api/event") == [{"location[directory]": "/projects/elsewhere"}]


async def test_a_question_is_its_description_and_its_title_the_header(tmp_path, monkeypatch):
    first = {"key": "a", "type": "string", "title": "Account", "description": "Which account do you want?"}
    second = {"key": "b", "type": "string", "title": "Account", "description": "Which account do you want?"}
    fake = FakeOpenCode(turn=[form(first, second), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    asked = AsyncMock(return_value={"Which account do you want?": "work", "Which account do you want? (2)": "home"})
    monkeypatch.setattr(eng, "_ask_user_questions", asked)

    await eng.analyze_and_generate()
    await asyncio.sleep(0)

    questions = asked.call_args.args[0]
    assert [(q["question"], q["header"]) for q in questions] == [
        ("Which account do you want?", "Account"),
        ("Which account do you want? (2)", "Account"),
    ]
    assert fake.sent("POST", f"/api/session/{SESSION}/form/frm_1/reply") == [{"answer": {"a": "work", "b": "home"}}]


def test_a_multiselect_label_with_a_comma_is_one_choice():
    from reverse_api.engines.opencode.events import form_value

    field = {
        "type": "multiselect",
        "options": [{"value": "par", "label": "Paris, France"}, {"value": "fr", "label": "France"}, {"value": "ber", "label": "Berlin"}],
    }
    assert form_value(field, "Paris, France") == ["par"]
    assert form_value(field, "Berlin, Paris, France") == ["ber", "par"]
    assert form_value(field, "France, Berlin") == ["fr", "ber"]
    assert form_value({**field, "custom": True}, "Berlin, Rome") == ["ber", "Rome"]


async def test_reasoning_counts_as_the_run_working(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_engineer, "SILENCE_LIMIT", 1.0)
    thinking = event("session.reasoning.delta", sessionID=SESSION, assistantMessageID="m", ordinal=0, delta="hmm")
    FakeOpenCode(turn=[started(), *[item for _ in range(15) for item in (pause(0.1), thinking)], succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None


async def test_an_unrelated_event_during_the_final_check_does_not_lose_the_turn(tmp_path, monkeypatch):
    other = event("session.created", sessionID="ses_other", parentID=None)
    FakeOpenCode(turn=[started(), succeeded(), pause(0.03), other], active_delay=0.1).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 3) is not None


async def test_a_server_that_cannot_say_what_runs_is_not_taken_as_idle(tmp_path, monkeypatch):
    calls = {"n": 0}

    def active(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(503) if calls["n"] <= 2 else httpx.Response(200, json={"data": {}})

    fake = FakeOpenCode(routes={("GET", "/api/session/active"): active}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None
    assert fake.paths().count("GET /api/session/active") == 4  # two failed, then idle twice


async def test_a_stream_closed_while_the_session_still_runs_is_a_failure(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[running(SESSION), started(), succeeded()], hold=False).install(monkeypatch)
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.5)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == ["OpenCode closed its event stream before the turn ended."]
    assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()


async def test_a_prompt_accepted_after_the_stream_failed_is_interrupted(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[], hold=False).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    paths = fake.paths()
    prompt = paths.index(f"POST /api/session/{SESSION}/prompt")
    assert f"POST /api/session/{SESSION}/interrupt" in paths[prompt + 1 :]


async def test_two_questions_at_once_are_put_one_after_the_other(tmp_path, monkeypatch):
    def question(form_id: str, text: str) -> dict:
        field = {"key": "q", "type": "string", "title": text}
        return event("form.created", form={"id": form_id, "sessionID": SESSION, "title": "Q", "fields": [field]})

    fake = FakeOpenCode(turn=[question("frm_1", "First?"), question("frm_2", "Second?"), pause(0.2), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    showing = {"now": 0, "most": 0}

    async def ask(questions: list[dict]) -> dict[str, str]:
        showing["now"] += 1
        showing["most"] = max(showing["most"], showing["now"])
        await asyncio.sleep(0.05)
        showing["now"] -= 1
        return {questions[0]["question"]: "yes"}

    monkeypatch.setattr(eng, "_ask_user_questions", ask)

    await eng.analyze_and_generate()

    assert showing["most"] == 1
    assert fake.sent("POST", f"/api/session/{SESSION}/form/frm_1/reply") == [{"answer": {"q": "yes"}}]
    assert fake.sent("POST", f"/api/session/{SESSION}/form/frm_2/reply") == [{"answer": {"q": "yes"}}]


async def test_a_reply_that_cannot_be_sent_cancels_the_question(tmp_path, monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("reset", request=request)

    reply = ("POST", f"/api/session/{SESSION}/form/frm_1/reply")
    turn = [form({"key": "q", "type": "string", "title": "Q?"}), pause(0.05), succeeded()]
    fake = FakeOpenCode(turn=turn, routes={reply: refuse}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    monkeypatch.setattr(eng, "_ask_user_questions", AsyncMock(return_value={"Q?": "x"}))

    await eng.analyze_and_generate()

    assert f"DELETE /api/session/{SESSION}/form/frm_1" in fake.paths()


async def test_a_subagent_still_running_from_an_earlier_turn_holds_the_reopened_turn(tmp_path, monkeypatch):
    child = "ses_old_child"
    tokens = {"input": 100, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}
    sessions = {child: {"id": child, "parentID": SESSION, "cost": 0, "tokens": tokens}}
    turn = [running(child), started(), succeeded(), pause(0.15), usage(input=160, sid=child), succeeded(child), running(), succeeded()]
    fake = FakeOpenCode(turn=turn, sessions=sessions).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.resume_session = SESSION
    monkeypatch.setattr(eng, "_prompt_follow_up", AsyncMock(return_value="go on"))

    assert await eng.analyze_and_generate() is not None

    assert eng.usage_metadata["input_tokens"] == 60  # the subagent's part of this turn only
    assert fake.params("GET", "/api/session")[0] == {"parentID": SESSION}


async def test_a_session_that_could_not_be_looked_up_is_asked_about_again(tmp_path, monkeypatch):
    child = "ses_child"
    lookups = {"n": 0}

    def child_info(request: httpx.Request) -> httpx.Response:
        lookups["n"] += 1
        if lookups["n"] == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": {"id": child, "parentID": SESSION, **zero()}})

    ask = event("permission.asked", id="per_1", sessionID=child, action="read", resources=[".env"])
    turn = [started(), started(child), ask, succeeded(child), succeeded()]
    fake = FakeOpenCode(turn=turn, routes={("GET", f"/api/session/{child}"): child_info}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    await eng.analyze_and_generate()

    assert fake.sent("POST", f"/api/session/{child}/permission/per_1/reply") == [{"decision": "once"}]


async def test_a_reopened_session_checks_its_model_in_its_own_directory(tmp_path, monkeypatch):
    info = {"id": SESSION, "location": {"directory": "/projects/elsewhere"}, **zero()}
    fake = FakeOpenCode(session_info=info).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.resume_session = SESSION
    monkeypatch.setattr(eng, "_prompt_follow_up", AsyncMock(return_value="go on"))

    await eng.analyze_and_generate()

    assert fake.params("GET", "/api/model") == [{"location[directory]": "/projects/elsewhere"}]


SHELL = {"kind": "shell", "id": "sh_1", "sessionID": SESSION, "status": "running"}


async def test_a_background_command_reporting_back_starts_the_agent_again_within_the_turn(tmp_path, monkeypatch):
    turn = [started(), jobs(SHELL), succeeded(), pause(0.1), jobs(), started(), *said("The command finished."), succeeded()]
    FakeOpenCode(turn=turn).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    assert eng.opencode_ui.update_text.call_args_list[-1].args[0] == "The command finished."


async def test_a_stop_cancels_background_jobs_and_interrupts_sessions_rae_had_not_heard_of(tmp_path, monkeypatch):
    unseen = {"kind": "subagent", "id": "job_2", "sessionID": "ses_unseen_child", "status": "running"}
    fake = FakeOpenCode(turn=[started(), jobs(SHELL, unseen)], hold=True).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    task = asyncio.create_task(eng.analyze_and_generate())
    await asyncio.wait_for(fake.prompted.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    paths = fake.paths()
    assert "POST /api/experimental/job/sh_1/cancel" in paths and "POST /api/experimental/job/job_2/cancel" in paths
    assert "POST /api/session/ses_unseen_child/interrupt" in paths and f"POST /api/session/{SESSION}/interrupt" in paths


async def test_a_job_that_cannot_be_cancelled_leaves_the_others_cancelled_and_is_warned_about(tmp_path, monkeypatch):
    def broken(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("reset", request=request)

    second = {"kind": "subagent", "id": "job_2", "sessionID": SESSION, "status": "running"}
    routes = {("POST", "/api/experimental/job/sh_1/cancel"): broken}
    fake = FakeOpenCode(turn=[started(), jobs(SHELL, second)], hold=True, routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    task = asyncio.create_task(eng.analyze_and_generate())
    await asyncio.wait_for(fake.prompted.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    paths = fake.paths()
    assert paths.count("POST /api/experimental/job/sh_1/cancel") == 2  # tried again once
    assert "POST /api/experimental/job/job_2/cancel" in paths and f"POST /api/session/{SESSION}/interrupt" in paths
    assert [c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list] == [
        "rae could not cancel background job sh_1 of the run in OpenCode (reset): it may still be running there."
    ]


async def test_other_sessions_streaming_all_the_time_do_not_keep_a_finished_turn_open(tmp_path, monkeypatch):
    other = event("session.text.delta", sessionID="ses_other", assistantMessageID="m", ordinal=0, delta="x")
    traffic = [item for _ in range(600) for item in (pause(0.005), other)]
    FakeOpenCode(turn=[started(), succeeded(), *traffic], active_delay=0.02).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 1.5) is not None


async def test_an_earlier_execution_ending_does_not_end_the_new_turn(tmp_path, monkeypatch):
    turn = [
        succeeded(),  # the previous turn's execution, before this prompt reaches the agent
        pause(0.1),
        event("session.inbox.delivered", sessionID=SESSION, inboxID="msg_u1"),
        started(),
        *said("This turn's answer."),
        succeeded(),
    ]
    FakeOpenCode(turn=turn, deliver=False).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    assert eng.opencode_ui.update_text.call_args_list[-1].args[0] == "This turn's answer."


async def test_a_refused_prompt_leaves_earlier_work_alone(tmp_path, monkeypatch):
    child = "ses_old_child"
    sessions = {child: {"id": child, "parentID": SESSION, **zero()}}
    route = ("POST", f"/api/session/{SESSION}/prompt")
    fake = FakeOpenCode(sessions=sessions, routes={route: httpx.Response(413)}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.resume_session = SESSION
    monkeypatch.setattr(eng, "_prompt_follow_up", AsyncMock(return_value="a very long message"))

    assert await eng.analyze_and_generate() is None

    assert not [p for p in fake.paths() if p.endswith("/interrupt") or p.endswith("/cancel")]


async def test_a_reopened_session_finds_all_its_earlier_subagents_across_pages(tmp_path, monkeypatch):
    sessions = {f"ses_c{i}": {"id": f"ses_c{i}", "parentID": SESSION, **zero()} for i in range(5)}
    fake = FakeOpenCode(sessions=sessions, page_size=2).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.resume_session = SESSION
    monkeypatch.setattr(eng, "_prompt_follow_up", AsyncMock(return_value="go on"))

    await eng.analyze_and_generate()

    assert eng._child_sessions >= set(sessions)
    assert [params.get("cursor") for params in fake.params("GET", "/api/session")][:3] == [None, "2", "4"]


async def test_a_result_waiting_in_the_agents_inbox_keeps_the_turn_open(tmp_path, monkeypatch):
    result = {"id": "msg_r1", "sessionID": SESSION, "type": "user", "payload": {"text": "<background-result/>"}}
    turn = [started(), succeeded(), waiting(result), pause(0.1), waiting(), started(), *said("Now with the result."), succeeded()]
    FakeOpenCode(turn=turn).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    assert eng.opencode_ui.update_text.call_args_list[-1].args[0] == "Now with the result."


async def test_a_stream_closed_while_settling_needs_two_quiet_answers(tmp_path, monkeypatch):
    calls = {"n": 0}

    def active(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1  # quiet at first, then the agent is working again
        return httpx.Response(200, json={"data": {} if calls["n"] == 1 else {SESSION: {"type": "running"}}})

    monkeypatch.setattr(opencode_stream, "SETTLE", 0.2)
    turn = [started(), succeeded(), pause(0.25)]
    fake = FakeOpenCode(turn=turn, hold=False, routes={("GET", "/api/session/active"): active}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) == ["OpenCode closed its event stream before the turn ended."]
    assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()


async def test_a_turn_over_before_the_prompts_answer_arrives_still_ends_at_once(tmp_path, monkeypatch):
    FakeOpenCode(turn=[started(), *said("Quick."), succeeded()], prompt_delay=0.2).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 2) is not None


async def test_a_failure_before_the_prompts_answer_arrives_is_reported(tmp_path, monkeypatch):
    FakeOpenCode(turn=[started(), failed("model not found", kind="provider.model-not-found", status=404)], prompt_delay=0.2).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 2) is None

    assert errors(eng) == ["provider.model-not-found (404): model not found"]


async def test_a_stop_while_the_prompt_is_being_sent_stops_what_it_started(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[started()], prompt_delay=1.0).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    task = asyncio.create_task(eng.analyze_and_generate())
    await asyncio.wait_for(fake.prompted.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert f"POST /api/session/{SESSION}/interrupt" in fake.paths()


async def test_a_failure_that_comes_in_during_the_last_check_is_not_taken_for_success(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    opened = asyncio.Event()
    turn = [started(), succeeded(), gate(opened), started(), failed("the subagent's result broke the agent")]
    fake = FakeOpenCode(turn=turn).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    fake.routes[("GET", "/api/session/active")] = last_check(eng, opened)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 10) is None

    assert errors(eng) == ["provider.error: the subagent's result broke the agent"]

async def test_a_route_the_server_lacks_ends_the_turn_at_once_with_what_it_answered(tmp_path, monkeypatch):
    routes = {("GET", "/api/experimental/job"): httpx.Response(404, json={"_tag": "NotFound"})}
    FakeOpenCode(routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 3) is None

    assert errors(eng) == ["OpenCode answered HTTP 404 to GET /api/experimental/job, which rae reads to know when a turn is over."]


async def test_a_run_state_that_stays_unreadable_ends_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    monkeypatch.setattr(opencode_sessions, "STATE_RETRY_LIMIT", 0.3)
    FakeOpenCode(routes={("GET", "/api/session/active"): httpx.Response(503)}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert errors(eng) == ["OpenCode could not say for 0s whether the run still works (HTTP 503 from GET /api/session/active)."]


@pytest.mark.parametrize("active", [None, [], "ses_other", 5])
async def test_an_active_sessions_answer_that_is_not_an_object_is_not_taken_as_idle(tmp_path, monkeypatch, active):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    monkeypatch.setattr(opencode_sessions, "STATE_RETRY_LIMIT", 0.3)
    routes = {("GET", "/api/session/active"): httpx.Response(200, json={"data": active})}
    FakeOpenCode(turn=[started(), succeeded()], routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    assert errors(eng) == [
        "OpenCode could not say for 0s whether the run still works "
        "(OpenCode answered GET /api/session/active without a list of active sessions)."
    ]


@pytest.mark.parametrize("prompt_delay,hold", [(0.0, True), (0.2, True), (0.2, False)])
async def test_a_prompt_cancelled_before_the_agent_got_it_ends_the_turn_at_once(tmp_path, monkeypatch, prompt_delay, hold):
    turn = [
        event("session.inbox.enqueued", sessionID=SESSION, inboxID="msg_u1", item={}),
        event("session.inbox.cancelled", sessionID=SESSION, inboxID="msg_u1"),
    ]
    fake = FakeOpenCode(turn=turn, deliver=False, prompt_delay=prompt_delay, jobs=[SHELL], hold=hold).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 3) is None

    assert errors(eng) == ["OpenCode cancelled the prompt before the agent got it: another client of that server may have done it."]
    # The prompt never started anything: the work already running is not the run's to stop.
    assert not [p for p in fake.paths() if p.endswith(("/interrupt", "/cancel")) or "/inbox/" in p]


async def test_a_stop_before_the_prompt_reached_the_agent_takes_it_out_of_the_inbox(tmp_path, monkeypatch):
    fake = FakeOpenCode(turn=[], deliver=False).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    task = asyncio.create_task(eng.analyze_and_generate())
    await asyncio.wait_for(fake.prompted.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert f"DELETE /api/session/{SESSION}/inbox/msg_u1" in fake.paths()
    assert fake.inbox == []


async def until(condition: Callable[[], bool]) -> None:
    """Waits for a state of the run, however slow the machine: the tests below order events by it, never by time."""
    for _ in range(10_000):
        if condition():
            return
        await asyncio.sleep(0.001)
    raise AssertionError("the run never got there")


def last_check(eng: Any, opened: asyncio.Event, *, queued: int = 0, late: asyncio.Event | None = None) -> Callable[..., Any]:
    """``/api/session/active`` that answers idle; its second answer, the turn's last check, waits for the events the
    test plays meanwhile: ``queued`` lines in rae's queue, or an end of the turn that ``late`` lets come in."""
    checks = {"n": 0}

    async def active(request: httpx.Request) -> httpx.Response:
        checks["n"] += 1
        if checks["n"] == 2:
            opened.set()
            if queued:
                await until(lambda: eng._lines is not None and eng._lines.qsize() >= queued)
            else:
                await until(lambda: bool(eng._pending_ends))
        return httpx.Response(200, json={"data": {}})

    return active


def slow_unknown(eng: Any, late: asyncio.Event) -> Callable[..., Any]:
    """A session rae cannot look up: the first lookup, which the last check's drain makes, lets the turn's end in."""

    async def lookup(request: httpx.Request) -> httpx.Response:
        if not late.is_set():
            late.set()
            await until(lambda: bool(eng._pending_ends))
        return httpx.Response(503)

    return lookup


def chatter(n: int) -> list[dict[str, Any]]:
    return [event("session.text.delta", sessionID="ses_slow", assistantMessageID="m", ordinal=0, delta="x") for _ in range(n)]


async def stopped_while_sending(fake: FakeOpenCode, eng: Any) -> None:
    task = asyncio.create_task(eng.analyze_and_generate())
    await asyncio.wait_for(fake.prompted.wait(), 5)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("alike", [False, True])
async def test_a_stop_before_the_prompt_s_id_came_back_takes_nothing_out_and_says_it_may_be_queued(tmp_path, monkeypatch, alike):
    fake = FakeOpenCode(turn=[], deliver=False, prompt_delay=1.0).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    if alike:  # another client queued the same words: nothing but the id tells them apart
        sent = eng._first_message(*eng._run_prompts())
        fake.inbox = [{"id": "msg_other", "sessionID": SESSION, "type": "user", "payload": {"text": sent}, "delivery": "steer"}]

    await stopped_while_sending(fake, eng)

    assert not [p for p in fake.paths() if "/inbox" in p]
    assert [c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list] == [
        "rae stopped before OpenCode said which inbox item its prompt became, so the session may still run it: "
        "check its inbox before resuming it."
    ]


async def test_a_failed_turn_is_cleaned_up_once(tmp_path, monkeypatch):
    routes = {("POST", "/api/experimental/job/sh_1/cancel"): httpx.Response(503)}
    fake = FakeOpenCode(turn=[started(), jobs(SHELL), pause(0.05), failed("boom")], routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None

    paths = fake.paths()
    assert paths.count("POST /api/experimental/job/sh_1/cancel") == 2  # one try, again once
    assert paths.count(f"POST /api/session/{SESSION}/interrupt") == 1
    assert len([c for c in eng.opencode_ui.compatibility_warning.call_args_list if "sh_1" in c.args[0]]) == 1


async def test_a_busy_stream_during_the_last_check_does_not_hold_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    opened = asyncio.Event()
    checks = {"n": 0}

    async def active(request: httpx.Request) -> httpx.Response:
        checks["n"] += 1
        if checks["n"] == 2:
            opened.set()
            await asyncio.sleep(0.2)
        return httpx.Response(200, json={"data": {}})

    async def slow_unknown(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)  # a session rae cannot look up for now, slower than the events come
        return httpx.Response(503)

    chatter: list[dict[str, Any]] = []
    for _ in range(400):
        chatter += [event("session.text.delta", sessionID="ses_slow", assistantMessageID="m", ordinal=0, delta="x"), pause(0.01)]
    routes = {("GET", "/api/session/active"): active, ("GET", "/api/session/ses_slow"): slow_unknown}
    FakeOpenCode(turn=[started(), succeeded(), gate(opened), *chatter], routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 3) is not None


async def test_a_stream_that_breaks_during_the_last_check_fails_the_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    opened = asyncio.Event()
    fake = FakeOpenCode(turn=[started(), succeeded(), gate(opened), broken(httpx.ReadError("stream cut"))]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    fake.routes[("GET", "/api/session/active")] = last_check(eng, opened)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 10) is None
    assert "stream cut" in errors(eng)[0]

async def test_a_failure_before_the_prompts_answer_counts_even_after_a_later_success(tmp_path, monkeypatch):
    turn = [
        event("session.inbox.delivered", sessionID=SESSION, inboxID="msg_u1"),
        started(),
        failed("the first execution broke"),
        started(),
        succeeded(),
    ]
    FakeOpenCode(turn=turn, deliver=False, prompt_delay=0.3).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None
    assert errors(eng) == ["provider.error: the first execution broke"]


async def test_a_state_check_failing_again_long_after_the_first_does_not_end_a_working_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    monkeypatch.setattr(opencode_sessions, "STATE_RETRY_LIMIT", 0.3)
    checks = {"n": 0}

    def active(request: httpx.Request) -> httpx.Response:
        checks["n"] += 1
        return httpx.Response(503) if checks["n"] in (1, 12) else httpx.Response(200, json={"data": {}})

    turn = [started(), succeeded(), jobs(SHELL), pause(1.0), jobs()]
    FakeOpenCode(turn=turn, routes={("GET", "/api/session/active"): active}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is not None
    assert checks["n"] > 12 and errors(eng) == []


async def test_an_active_session_rae_may_not_see_does_not_hold_a_finished_turn(tmp_path, monkeypatch):
    routes = {("GET", "/api/session/ses_foreign"): httpx.Response(403, json={"_tag": "Forbidden"})}
    FakeOpenCode(active={"ses_foreign"}, routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 3) is not None


async def test_a_stop_interrupts_first_then_cancels_jobs_including_one_started_meanwhile(tmp_path, monkeypatch):
    calls = {"n": 0}
    second = {"kind": "subagent", "id": "job_2", "sessionID": SESSION, "status": "running"}

    def cancel_first(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            fake.jobs = [SHELL, second]  # the agent starts more work while rae is cleaning up
            return httpx.Response(503)
        fake.jobs = [job for job in fake.jobs if job["id"] != "sh_1"]
        return httpx.Response(204)

    fake = FakeOpenCode(turn=[started(), jobs(SHELL)], routes={("POST", "/api/experimental/job/sh_1/cancel"): cancel_first})
    fake.install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    await stopped_while_sending(fake, eng)

    paths = fake.paths()
    assert paths.index(f"POST /api/session/{SESSION}/interrupt") < paths.index("POST /api/experimental/job/sh_1/cancel")
    assert "POST /api/experimental/job/job_2/cancel" in paths


async def test_a_stop_that_cannot_list_the_jobs_cancels_the_ones_it_heard_of_and_says_so(tmp_path, monkeypatch):
    update = event("experimental.job.updated", info={"id": "sh_1", "sessionID": SESSION, "status": "running"})
    routes = {
        ("GET", "/api/experimental/job"): httpx.Response(503),
        ("POST", f"/api/session/{SESSION}/interrupt"): httpx.Response(503),
    }
    fake = FakeOpenCode(turn=[started(), update], routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    await stopped_while_sending(fake, eng)

    assert "POST /api/experimental/job/sh_1/cancel" in fake.paths()
    shown = [c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list]
    assert any(m.startswith("rae could not list the run's background jobs in OpenCode (HTTP 503)") for m in shown)
    assert any(m.startswith(f"rae could not interrupt OpenCode session {SESSION} (HTTP 503)") for m in shown)


async def test_a_failed_request_s_error_shows_and_saves_no_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(opencode_events, "DEBUG", True)
    FakeOpenCode(routes={("POST", "/api/session"): httpx.Response(403, json={"_tag": "Forbidden"})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng.BASE_URL = f"https://person:{SECRET}@server.example"

    assert await eng.analyze_and_generate() is None

    assert errors(eng) and all(SECRET not in e for e in errors(eng))
    assert SECRET not in eng.message_store.messages_path.read_text()
    assert SECRET not in capsys.readouterr().out


async def test_a_password_refused_over_plain_http_was_warned_about_before_it_was_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(http_client, "_WARNED_PLAIN", set())
    FakeOpenCode(routes={("GET", "/api/info"): httpx.Response(401, json={"_tag": "UnauthorizedError"})}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    monkeypatch.setenv("OPENCODE_PASSWORD", f"pw-{tmp_path.name}")
    eng.BASE_URL = "http://gpu-box:4096"

    assert await eng.analyze_and_generate() is None

    assert any("over plain http" in c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list)


async def test_an_ollama_model_named_with_its_prefix_runs_as_the_installed_model_its_name_matches(tmp_path, monkeypatch):
    from reverse_api.engines.ollama.runtime import OllamaModel, OllamaProviderSetup, OllamaStatus

    installed = OllamaModel(name="qwen3:4b", size=1, capabilities=("tools",), context_length=262_144)
    setup = OllamaProviderSetup(status=OllamaStatus(base_url="http://127.0.0.1:11434", models=(installed,)), model=installed)
    prepare = AsyncMock(return_value=setup)
    monkeypatch.setattr(opencode_engineer, "prepare_ollama_model", prepare)
    monkeypatch.setattr(opencode_engineer, "validate_opencode_ollama_provider", AsyncMock())
    local = {"id": "qwen3:4b", "providerID": "ollama", "capabilities": {"tools": True}, "cost": [], "status": "active"}
    fake = FakeOpenCode(models=[*FAKE_MODELS, local]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch, opencode_model="ollama/qwen3:4b")

    assert await eng.analyze_and_generate() is not None

    prepare.assert_awaited_once_with("ollama/qwen3:4b")
    assert fake.sent("POST", "/api/session")[0]["model"] == {"providerID": "ollama", "id": "qwen3:4b"}


@pytest.mark.parametrize("end", ["failed", "broken"])
async def test_an_end_that_comes_in_while_the_last_check_takes_its_events_is_not_lost(tmp_path, monkeypatch, end):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    opened, late = asyncio.Event(), asyncio.Event()
    ending = [started(), failed("it broke late")] if end == "failed" else [broken(httpx.ReadError("cut late"))]
    fake = FakeOpenCode(turn=[started(), succeeded(), gate(opened), *chatter(5), gate(late), *ending]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    fake.routes[("GET", "/api/session/active")] = last_check(eng, opened, queued=5)
    fake.routes[("GET", "/api/session/ses_slow")] = slow_unknown(eng, late)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 10) is None
    assert "late" in errors(eng)[0]

async def test_a_second_stop_during_cleanup_does_not_cut_it_short(tmp_path, monkeypatch):
    interrupting = asyncio.Event()

    async def slow_interrupt(request: httpx.Request) -> httpx.Response:
        interrupting.set()
        await asyncio.sleep(0.3)
        return httpx.Response(200, json={"interrupted": True})

    routes = {("POST", f"/api/session/{SESSION}/interrupt"): slow_interrupt}
    fake = FakeOpenCode(turn=[started(), jobs(SHELL), pause(0.05), failed("boom")], routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    task = asyncio.create_task(eng.analyze_and_generate())
    await asyncio.wait_for(interrupting.wait(), 5)
    task.cancel()  # Ctrl-C while the failed turn's cleanup interrupts the session
    with pytest.raises(asyncio.CancelledError):
        await task

    assert "POST /api/experimental/job/sh_1/cancel" in fake.paths()


async def test_credentials_in_a_tool_failure_or_a_retry_are_neither_shown_nor_saved(tmp_path, monkeypatch):
    leaky = f"fetch failed for https://user:{SECRET}@host.example/api?token={TOKEN}"
    retry = event("session.retry.scheduled", sessionID=SESSION, assistantMessageID="m", attempt=1, at=0, error={"type": "x", "message": leaky})
    FakeOpenCode(turn=[*tool("call_1", "webfetch", {"url": "https://host.example"}, error=leaky), retry, succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    shown = [str(c.args) for c in eng.opencode_ui.tool_result.call_args_list + eng.opencode_ui.session_retry.call_args_list]
    assert shown and not any(SECRET in text or TOKEN in text for text in shown)
    assert SECRET not in eng.message_store.messages_path.read_text()


async def test_an_active_session_that_stays_unreadable_ends_the_turn_within_the_retry_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    monkeypatch.setattr(opencode_sessions, "STATE_RETRY_LIMIT", 0.3)
    FakeOpenCode(active={"ses_unknown"}, routes={("GET", "/api/session/ses_unknown"): httpx.Response(503)}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None
    assert errors(eng)[0].startswith("OpenCode could not say for 0s whether the run still works (HTTP 503 from GET /api/session/ses_unknown)")


@pytest.mark.parametrize("first", ["none", "some"])
async def test_a_stop_always_looks_again_for_jobs_and_says_when_it_could_not(tmp_path, monkeypatch, first):
    listings = {"n": 0}
    late = {"kind": "shell", "id": "sh_late", "sessionID": SESSION, "status": "running"}

    def listing(request: httpx.Request) -> httpx.Response:
        listings["n"] += 1
        if listings["n"] == 1:
            return httpx.Response(200, json={"data": [] if first == "none" else [SHELL]})
        if first == "none":
            return httpx.Response(200, json={"data": [late]})  # started while the first pass ran
        return httpx.Response(503)

    fake = FakeOpenCode(turn=[started()], routes={("GET", "/api/experimental/job"): listing}).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    eng._prompt_delivered = lambda: False  # type: ignore[method-assign]  # no state check lists the jobs before the stop

    await stopped_while_sending(fake, eng)

    shown = [c.args[0] for c in eng.opencode_ui.compatibility_warning.call_args_list]
    if first == "none":
        assert "POST /api/experimental/job/sh_late/cancel" in fake.paths() and shown == []
    else:
        assert any(m.startswith("rae could not list the run's background jobs in OpenCode (HTTP 503)") for m in shown)


async def test_a_quota_error_whose_only_sign_is_in_a_url_query_still_stops_the_turn(tmp_path, monkeypatch):
    message = "HTTP 402: https://provider.example/errors?code=insufficient_quota"
    error = {"type": "provider.error", "message": message}
    retry = event("session.retry.scheduled", sessionID=SESSION, assistantMessageID="m", attempt=1, at=0, error=error)
    FakeOpenCode(turn=[started(), retry], hold=True).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is None
    assert errors(eng) == ["The provider refused the request: HTTP 402: https://provider.example/errors"]


async def test_a_running_subagent_keeps_the_turn_open_whatever_unreadable_session_is_listed_first(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    monkeypatch.setattr(opencode_sessions, "STATE_RETRY_LIMIT", 0.3)
    child = "ses_child"
    active = {"ses_unknown", child}  # the unreadable one comes first

    def listed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {sid: {"type": "running"} for sid in sorted(active, reverse=True)}})

    routes = {("GET", "/api/session/active"): listed, ("GET", "/api/session/ses_unknown"): httpx.Response(503)}
    turn = [event("session.created", sessionID=child, parentID=SESSION), started(), succeeded(), pause(0.8), running()]
    fake = FakeOpenCode(turn=turn, routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    async def done_after_a_while() -> None:
        await asyncio.sleep(0.8)
        active.clear()

    helper = asyncio.create_task(done_after_a_while())
    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is not None
    await helper
    assert errors(eng) == [] and f"POST /api/session/{child}/interrupt" not in fake.paths()


async def test_a_subagent_s_fatal_retry_that_comes_in_during_the_last_check_is_not_lost(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)
    opened, late = asyncio.Event(), asyncio.Event()
    child = "ses_child"
    fatal = event(
        "session.retry.scheduled", sessionID=child, assistantMessageID="m", attempt=1, at=0,
        error={"type": "provider.free-limit", "message": "Free usage exceeded"},
    )
    ending = [event("session.created", sessionID=child, parentID=SESSION), fatal]
    fake = FakeOpenCode(turn=[started(), succeeded(), gate(opened), *chatter(5), gate(late), *ending]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)
    fake.routes[("GET", "/api/session/active")] = last_check(eng, opened, queued=5)
    fake.routes[("GET", "/api/session/ses_slow")] = slow_unknown(eng, late)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 10) is None
    assert errors(eng) == ["The provider refused the request: Free usage exceeded"]

@pytest.mark.parametrize("leaky", [f"https://a.test/api,https://u:{SECRET}@b.test/api", f"_https://u:{SECRET}@host.test/api_"])
async def test_a_tool_error_with_urls_side_by_side_or_in_emphasis_saves_no_credential(tmp_path, monkeypatch, leaky):
    FakeOpenCode(turn=[*tool("call_1", "webfetch", {"url": "https://a.test"}, error=leaky), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is not None

    assert SECRET not in str(eng.opencode_ui.tool_result.call_args_list)
    assert SECRET not in eng.message_store.messages_path.read_text()


async def test_a_failure_whose_type_carries_a_url_is_shown_and_saved_without_its_token(tmp_path, monkeypatch):
    broken_run = event("session.execution.failed", sessionID=SESSION, error={"type": f"https://errors.test/problem?token={TOKEN}", "message": "no"})
    FakeOpenCode(turn=[started(), broken_run]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await eng.analyze_and_generate() is None

    assert errors(eng) and TOKEN not in errors(eng)[0]
    assert TOKEN not in eng.message_store.messages_path.read_text()


async def test_a_word_in_a_url_s_query_is_no_quota_refusal(tmp_path, monkeypatch):
    message = "HTTP 503 Service Unavailable for https://api.test/generate?project=billing"
    error = {"type": "provider.error", "message": message}
    retry = event("session.retry.scheduled", sessionID=SESSION, assistantMessageID="m", attempt=1, at=0, error=error)
    FakeOpenCode(turn=[started(), retry, pause(0.05), succeeded()]).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 5) is not None
    assert errors(eng) == []


async def test_other_sessions_retrying_all_the_time_do_not_hold_a_finished_turn(tmp_path, monkeypatch):
    monkeypatch.setattr(opencode_stream, "SETTLE", 0.05)

    async def slow_unknown(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(503)

    error = {"type": "provider.error", "message": "HTTP 503"}
    foreign: list[dict[str, Any]] = []
    for attempt in range(300):
        retry = event("session.retry.scheduled", sessionID="ses_foreign", assistantMessageID="m", attempt=attempt, at=0, error=error)
        foreign += [retry, pause(0.01)]
    routes = {("GET", "/api/session/ses_foreign"): slow_unknown}
    FakeOpenCode(turn=[started(), succeeded(), *foreign], routes=routes).install(monkeypatch)
    eng = make(tmp_path, monkeypatch)

    assert await asyncio.wait_for(eng.analyze_and_generate(), 4) is not None
