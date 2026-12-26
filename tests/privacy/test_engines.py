"""What each engine is given when the credentials are hidden: its prompts, folders, browser server and tool answers."""

import asyncio
import json
from pathlib import Path

import pytest

from reverse_api.engines.registry import SDKS
from reverse_api.engines.runner import run_engine
from reverse_api.runs import context
from tests.fake_secrets import fake_secret

RUN = "abc123def456"
ENGINEERS = list(SDKS)
DRIVERS = [name for name, sdk in SDKS.items() if sdk.agent]


def _record(folder, secret):
    folder.mkdir(parents=True, exist_ok=True)
    request = {"url": "https://a.example", "headers": [{"name": "Cookie", "value": f"sid={secret}"}]}
    (folder / "recording.har").write_text(json.dumps({"log": {"entries": [{"request": request}]}}))
    return folder / "recording.har"


def build(sdk, tmp_path, look, *, mode="engineer", **options):
    """An engineer whose conversation is ``look(engineer)``: nothing reaches a model."""
    har = _record(tmp_path / "har" / RUN, options.pop("secret", None) or fake_secret("a7Q"))
    base = SDKS[sdk].engineer_class() if mode == "engineer" else SDKS[sdk].agent_class()
    given = {"har_path": har} if mode == "engineer" else {"headless": True, **options}

    class Watched(base):
        async def analyze_and_generate(self):
            found = look(self)
            return (await found if asyncio.iscoroutine(found) else None) or {}

    return Watched(run_id=RUN, prompt="the jobs", output_dir=str(tmp_path), interactive=False, sdk=sdk, verbose=False, **given)


def _real_paths(tmp_path):
    return str(tmp_path / "har"), str(tmp_path / "messages")


@pytest.mark.parametrize("sdk", ENGINEERS)
def test_an_engineer_is_told_of_masked_files_only(tmp_path, sdk):
    secret, seen = fake_secret("a7Q"), []

    def look(eng):
        text = "\n".join(eng._run_prompts())
        assert not [path for path in _real_paths(tmp_path) if path in text]
        assert "hidden from you" in text and str(eng._shown_har) in text
        assert secret not in eng._shown_har.read_text() and eng._shown_har.is_relative_to(eng.work_dir)
        seen.append(True)

    assert run_engine(build(sdk, tmp_path, look, secret=secret)).failure is None and seen


@pytest.mark.parametrize("sdk", DRIVERS)
@pytest.mark.parametrize("provider", ["auto", "chrome-mcp"])
def test_an_agent_is_told_of_masked_files_and_reaches_its_browser_through_rae(tmp_path, sdk, provider):
    seen = []

    def look(eng):
        text = "\n".join(eng._run_prompts())
        assert not [path for path in _real_paths(tmp_path) if path in text] and "hidden from you" in text
        command = eng._browser_server().command()
        assert command[1:4] == ["-P", "-m", "reverse_api.privacy.shield"] and "--vault" in command
        seen.append(True)

    outcome = run_engine(build(sdk, tmp_path, look, mode="agent", agent_provider=provider))
    assert seen and outcome.failure is None and "credentials_shown" not in [w["code"] for w in outcome.notes.warnings]


@pytest.mark.parametrize("sdk", DRIVERS)
def test_a_run_that_cannot_hide_them_says_so(tmp_path, sdk):
    seen = []
    outcome = run_engine(build(sdk, tmp_path, lambda eng: seen.append(eng.privacy), mode="agent", agent_provider="agent-browser"))
    assert seen == [None]
    assert "agent-browser" in {w["code"]: w["message"] for w in outcome.notes.warnings}["credentials_shown"]


def test_a_remote_opencode_server_cannot_hide_them(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_BASE_URL", "https://opencode.example")
    outcome = run_engine(build("opencode", tmp_path, lambda eng: None, mode="agent"))
    assert "credentials_shown" in [w["code"] for w in outcome.notes.warnings]
    eng = build("opencode", tmp_path, lambda eng: None, mode="agent")
    eng.sandboxed = True  # it starts its own server on this machine
    assert eng._credentials_shown_by() is None


@pytest.mark.parametrize("sdk", ENGINEERS)
def test_a_run_says_when_commands_are_not_masked(tmp_path, sdk):
    said = []
    eng = build(sdk, tmp_path, lambda eng: None)
    eng.ui.console.print = lambda *text, **_: said.append(" ".join(map(str, text)))
    run_engine(eng)
    assert any("own commands" in line for line in said) is not eng.masks_commands


def test_no_engine_works_in_the_folder_of_every_recording(tmp_path):
    seen = {}
    run_engine(build("cursor", tmp_path, lambda eng: seen.update(cursor=eng._workspace_cwd(), own=str(eng.scripts_dir))))
    run_engine(build("antigravity", tmp_path, lambda eng: seen.update(roots=[Path(root) for root in eng._workspace_roots()])))
    run_engine(build("agy", tmp_path, lambda eng: seen.update(shown=eng._shown_har.parent, there=eng._shown_har.parent.is_dir())))
    assert seen["cursor"] == seen["own"] and seen["there"]
    recordings = (tmp_path / "har").resolve()
    assert not [root for root in [*seen["roots"], seen["shown"]] if recordings.is_relative_to(root) or root.is_relative_to(recordings)]


def test_agy_gets_a_folder_that_exists_before_the_browser_recorded_anything(tmp_path):
    seen = []
    run_engine(build("agy", tmp_path, lambda eng: seen.append(eng._shown_har.parent.is_dir()), mode="agent", agent_provider="auto"))
    assert seen == [True]


def test_cursor_reopens_an_agent_where_it_was_made(tmp_path):
    options = SDKS["cursor"].options
    old, new = {"sdk_session": {"id": "a"}}, {"sdk_session": {"id": "a", "in_run_folder": True}}
    assert [options(context.config_manager, None, resume)["in_run_folder"] for resume in (None, old, new)] == [True, False, True]
    from reverse_api.runs.records import session_recorder

    context.session_manager.add_run(RUN, "x")
    session_recorder(RUN, "engineer", "cursor", None, str(tmp_path))("a")
    assert context.session_manager.get_run(RUN)["sdk_session"]["in_run_folder"] is True


@pytest.mark.parametrize("mode", ["engineer", "agent"])
def test_a_reopened_session_named_anew_keeps_where_it_was_made(tmp_path, monkeypatch, mode):
    from reverse_api.runs import capture, engineering

    async def renamed(eng):
        eng._record_session("b")
        return {"script_path": None}

    monkeypatch.setitem(context.config_manager.config, "output_dir", str(tmp_path))
    har = tmp_path / "har" / RUN / "recording.har"
    har.parent.mkdir(parents=True)
    har.write_text('{"log": {"entries": []}}')
    for sdk, kept in (("cursor", {}), ("cursor", {"in_run_folder": True}), ("opencode", {"provider": "ollama"})):
        engine = SDKS[sdk].engineer_class() if mode == "engineer" else SDKS[sdk].agent_class()
        monkeypatch.setattr(engine, "analyze_and_generate", renamed)
        context.session_manager.add_run(RUN, "the jobs", sdk=sdk, mode=mode)
        old = {"id": "a", "sdk": sdk, "mode": mode, "model": "m", "output_dir": str(tmp_path), **kept}
        context.session_manager.update_run(RUN, sdk_session=old)
        resume = context.session_manager.get_run(RUN)
        if mode == "engineer":
            engineering.run_engineer(RUN, resume=resume, interactive=False)
        else:
            capture.run_auto_capture("more", resume=resume, agent_provider="auto", headless=True, interactive=False)
        saved = context.session_manager.get_run(RUN)["sdk_session"]
        assert saved["id"] == "b"
        assert saved.get("in_run_folder", False) is kept.get("in_run_folder", False) and saved.get("provider") == kept.get("provider")


def test_copilot_gives_its_model_the_masked_answer(tmp_path):
    secret, seen = fake_secret("a7Q"), {}

    async def look(eng):
        after = eng._tool_hooks()["on_post_tool_use"]
        answer = {"textResultForLlm": f"SID={secret}", "resultType": "success"}
        seen["masked"] = await after({"toolName": "bash", "toolArgs": {"command": "cat .env"}, "toolResult": answer}, {})
        plain = {"textResultForLlm": "3 jobs", "resultType": "success"}
        seen["plain"] = await after({"toolName": "bash", "toolArgs": {}, "toolResult": plain}, {})

    run_engine(build("copilot", tmp_path, look, secret=secret))
    shown = seen["masked"]["modifiedResult"]
    assert shown["resultType"] == "success" and "hidden_" in shown["textResultForLlm"] and secret not in str(shown)
    assert seen["plain"] == {}


@pytest.mark.parametrize("sdk", ["claude", "copilot"])
def test_an_answer_that_could_not_be_checked_is_withheld(tmp_path, sdk):
    secret, seen = fake_secret("a7Q"), {}

    async def look(eng):
        def broken(_text):
            raise OSError("no space left on device")

        eng.privacy.masker.known = broken
        if sdk == "claude":
            answer = {"stdout": secret, "stderr": "", "interrupted": False}
            given = {"tool_name": "Bash", "tool_input": {"command": "env"}, "tool_response": answer}
            seen["shown"] = (await eng._mask_answer(given, None, None))["hookSpecificOutput"]["updatedToolOutput"]
        else:
            answer = {"textResultForLlm": secret, "resultType": "success"}
            done = await eng._tool_hooks()["on_post_tool_use"]({"toolName": "bash", "toolArgs": {}, "toolResult": answer}, {})
            seen["shown"] = done["modifiedResult"]
        seen["keys"] = set(answer)

    run_engine(build(sdk, tmp_path, look, secret=secret))
    assert secret not in str(seen["shown"]) and set(seen["shown"]) == seen["keys"]
    assert seen["shown"].get("resultType", "success") == "success" and seen["shown"].get("interrupted", False) is False


@pytest.mark.parametrize("sdk", ["claude", "opencode"])
@pytest.mark.parametrize("mode", ["engineer", "agent"])
def test_a_sandboxed_run_reads_the_masked_files_and_not_the_recording(tmp_path, app_dir, sdk, mode):
    from reverse_api.engines.confines import Confines

    seen = []

    def look(eng):
        held = Confines([eng.scripts_dir], eng.work_dir, eng._capture_dirs(), None)
        held.hidden.append(tmp_path.resolve())  # the runs are in rae's folder, or under the home folder
        seen.append([held.may_read(str(path), below=False) for path in (eng._shown_har, eng.har_path, eng.privacy.vault.path)])

    eng = build(sdk, tmp_path, look, mode=mode, **({"agent_provider": "auto"} if mode == "agent" else {}))
    eng.sandboxed = True
    run_engine(eng)
    assert seen == [[True, False, False]]


def test_the_json_stream_shows_no_credential_not_even_half_of_one(tmp_path):
    from reverse_api.output.stream import attach_json_stream_to_engineer

    secret, events = fake_secret("a7Q"), []

    def look(eng):
        eng.ui.tool_start("Bash", {"command": f"curl -b sid={secret}"})
        eng.ui.tool_result("Bash", False, "x" * 195 + secret)
        eng.ui.thinking(f"it is {secret}")

    eng = build("codex", tmp_path, look, secret=secret)
    attach_json_stream_to_engineer(eng, events.append)
    run_engine(eng)
    ended = next(event for event in events if event["event"] == "tool_end")
    assert ended["output_preview"] == "x" * 195 + "hidde" and secret not in json.dumps(events)
