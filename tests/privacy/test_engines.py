"""What each engine is given when the credentials are hidden: its prompts, folders, browser server and tool answers."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.engines.registry import SDKS
from reverse_api.engines.runner import run_engine
from reverse_api.runs import context
from tests.fake_secrets import fake_secret
from tests.test_antigravity_engineer import fake as fake_antigravity  # noqa: F401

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


def _claude(eng, monkeypatch):
    from tests.test_auto_engineer import _sdk_result_message

    async def reply():
        yield _sdk_result_message()

    client = MagicMock(query=AsyncMock(), receive_response=reply, get_mcp_status=AsyncMock(return_value={"mcpServers": []}))
    sdk = MagicMock()
    sdk.return_value.__aenter__.return_value = client
    monkeypatch.setattr("reverse_api.engines.claude.engineer.ClaudeSDKClient", sdk)
    outcome = run_engine(eng)
    options = sdk.call_args.kwargs["options"]
    assert options.hooks["PreToolUse"] and options.hooks["PostToolUse"]
    return outcome, options.system_prompt + client.query.await_args_list[0].args[0], [options.cwd], options.mcp_servers


def _copilot(eng, monkeypatch):
    session = MagicMock(session_id="one", send=AsyncMock())
    session.on.side_effect = lambda handler: handler(SimpleNamespace(type="session.idle"))
    client = AsyncMock()
    client.create_session.return_value = session
    sdk = MagicMock(return_value=client)
    monkeypatch.setattr("copilot.CopilotClient", sdk)
    outcome = run_engine(eng)
    options = client.create_session.await_args.kwargs
    assert options["hooks"]["on_pre_tool_use"] and options["hooks"]["on_post_tool_use"]
    cwd = options.get("working_directory") or sdk.call_args.kwargs.get("working_directory") or Path.cwd()
    return outcome, session.send.await_args.args[0], [cwd], options.get("mcp_servers", {})


def _codex(eng, monkeypatch):
    from reverse_api.engines.codex import commands
    from tests.test_codex_engineer import FakeCodex, FakeTurn, turn_end

    codex = FakeCodex([FakeTurn([turn_end()])])
    monkeypatch.setattr("openai_codex.AsyncCodex", lambda config: codex)
    eng.codex_home = str(eng.scripts_dir)

    async def hooks(*args, **kwargs):
        hook = SimpleNamespace(command=commands._hook(eng.privacy.vault.path)["command"], key="one", current_hash="current")
        return SimpleNamespace(data=[SimpleNamespace(hooks=[hook])])

    codex._client = SimpleNamespace(request=hooks)
    outcome = run_engine(eng)
    options = codex.started
    if eng.masks_commands:
        assert options["config"]["hooks"]["PreToolUse"][0]["hooks"] == [commands._hook(eng.privacy.vault.path)]
    return outcome, options["developer_instructions"] + codex.messages[0], [options["cwd"]], options["config"]["mcp_servers"]


def _cursor(eng, monkeypatch):
    from tests.test_cursor_engineer import _spawn

    spawn, procs = _spawn([json.dumps({"type": "done", "runResult": {"status": "ok"}, "agentId": "a1"})], finished=True)
    monkeypatch.setenv("CURSOR_API_KEY", fake_secret())
    monkeypatch.setattr("reverse_api.engines.cursor.engineer.ensure_cursor_bridge_deps", lambda: None)
    monkeypatch.setattr("reverse_api.engines.cursor.engineer.shutil.which", lambda _: "node")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    outcome = run_engine(eng)
    sent = json.loads(procs[0].stdin.write.call_args.args[0])
    assert sent["settingSources"] == [] and sent["cwd"] == str(eng.scripts_dir)
    return outcome, sent["prompt"], [sent["cwd"]], sent.get("mcpServers", {})


def _opencode(eng, monkeypatch):
    from tests.fake_opencode import SESSION, FakeOpenCode
    from tests.privacy.test_opencode_masking import listed

    fake = FakeOpenCode(routes=listed({"id": "rae.masking", "state": {"status": "active"}})).install(monkeypatch)
    monkeypatch.setattr("reverse_api.engines.opencode.engineer.manages", lambda url: True)
    eng.opencode_provider, eng.opencode_model = "opencode", "big-pickle"
    outcome = run_engine(eng)
    prompt = fake.sent("POST", f"/api/session/{SESSION}/prompt")[0]["text"]
    cwd = fake.sent("POST", "/api/session")[0]["location"]["directory"]
    servers = {p: body["config"] for method, p, body, _ in fake.requests if method == "PUT" and "/mcp/" in p}
    return outcome, prompt, [cwd], servers


def _cli(eng, monkeypatch):
    from tests import test_agy_engineer as agy
    from tests import test_hermes_engineer as hermes

    servers = {}
    if eng.sdk == "agy":
        mcp = agy.FakeAgyMcp()
        monkeypatch.setattr("reverse_api.engines.agy.servers.subprocess.run", mcp)
        monkeypatch.setattr("reverse_api.engines.agy.servers._tool_cache", lambda: eng.work_dir / "cache")
        monkeypatch.setattr("reverse_api.engines.agy.program.agy_binary", lambda: "agy")
        monkeypatch.setattr("reverse_api.engines.agy.engineer.stop_process_tree", AsyncMock())
        proc = agy.FakeProc(agy.events(agy.result()))
    else:
        monkeypatch.setattr("reverse_api.engines.hermes.engineer.hermes_binary", lambda: "hermes")
        proc = hermes.FakeProc(hermes.events({"type": "result", "session_id": "one", "exit_code": 0, "text": "done"}))
    spawn = AsyncMock(return_value=proc)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    outcome = run_engine(eng)
    roots = [spawn.await_args.kwargs["cwd"]]
    argv = spawn.await_args.args
    text = proc.stdin.written.decode()
    if eng.sdk == "agy":
        servers = {call[1]: {"command": call[3:]} for call in mcp.calls if call[0] == "add"}
        roots.append(argv[argv.index("--add-dir") + 1])
        assert roots[-1] == str(eng._shown_har.parent)
        text = json.loads(text)["message"]["content"]
    else:
        roots.append(argv[argv.index("--in") + 1])
    return outcome, text, roots, servers


def _sent(tmp_path, sdk, provider, monkeypatch, request):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("reverse_api.engines.agent.node.node_command", lambda package, args: ["node", package, *args])
    monkeypatch.setenv("OPENCODE_BASE_URL", "http://127.0.0.1:4096")
    secret = fake_secret("a7Q")
    har = _record(tmp_path / "har" / RUN, secret)
    engine = SDKS[sdk].agent_class() if provider else SDKS[sdk].engineer_class()
    given = {"headless": True, "agent_provider": provider} if provider else {"har_path": har}
    eng = engine(run_id=RUN, prompt="the jobs", output_dir=str(tmp_path), interactive=False, sdk=sdk, verbose=False, **given)
    client = eng.scripts_dir / eng._get_client_filename()
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_text("# client")
    end = eng._run_ended
    seen = []

    def check_files():
        seen.append(eng._shown_har.parent.is_dir())
        if not provider:
            assert secret not in eng._shown_har.read_text() and eng._shown_har.is_relative_to(eng.work_dir)
        end()

    monkeypatch.setattr(eng, "_run_ended", check_files)
    if sdk == "antigravity":
        sent = request.getfixturevalue("fake_antigravity")([{"chunks": [lambda: client.write_text("# written")]}])
        outcome = run_engine(eng)
        config = sent["configs"][0]
        text, roots = config["system_instructions"] + sent["messages"][0], config["workspaces"]
        servers = {server.name: server.kwargs for server in config.get("mcp_servers", [])}
    else:
        run = {"claude": _claude, "copilot": _copilot, "codex": _codex, "cursor": _cursor, "opencode": _opencode, "agy": _cli, "hermes": _cli}
        outcome, text, roots, servers = run[sdk](eng, monkeypatch)
    assert seen == [True] and outcome.failure is None and outcome.result["script_path"] == str(client)
    assert secret not in text and "hidden from you" in text and "the jobs" in text
    assert not [path for path in _real_paths(tmp_path) if path in text]
    assert not [w for w in outcome.notes.warnings if w["code"] == "credentials_shown"]
    return eng, text, servers, roots


@pytest.mark.parametrize("sdk", ENGINEERS)
def test_an_engineer_is_told_of_masked_files_only(tmp_path, sdk, monkeypatch, request):
    eng, text, _, _ = _sent(tmp_path, sdk, None, monkeypatch, request)
    assert str(eng._shown_har) in text


@pytest.mark.parametrize("sdk", DRIVERS)
@pytest.mark.parametrize("provider", ["auto", "chrome-mcp"])
def test_an_agent_is_told_of_masked_files_and_reaches_its_browser_through_rae(tmp_path, sdk, provider, monkeypatch, request):
    eng, _, servers, roots = _sent(tmp_path, sdk, provider, monkeypatch, request)
    (server,) = [s for name, s in servers.items() if "verification" not in name]
    command = server["command"] if isinstance(server["command"], list) else [server["command"], *server["args"]]
    assert command[1:4] == ["-P", "-m", "reverse_api.privacy.shield"] and "--vault" in command
    assert command[command.index("--vault") + 1] == str(eng.privacy.vault.path)
    assert str(eng.scripts_dir) in roots


@pytest.mark.parametrize("sdk", ENGINEERS)
def test_no_engine_works_in_the_folder_of_every_recording(tmp_path, sdk, monkeypatch, request):
    eng, _, _, roots = _sent(tmp_path, sdk, None, monkeypatch, request)
    recordings = (tmp_path / "har").resolve()
    assert str(eng.scripts_dir) in roots
    assert all(not recordings.is_relative_to(Path(r).resolve()) and not Path(r).resolve().is_relative_to(recordings) for r in roots)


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
