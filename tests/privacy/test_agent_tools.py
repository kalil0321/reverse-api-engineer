"""What Antigravity runs after its hooks, and what reaches the terminal and run log."""

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from reverse_api.engines.runner import run_engine
from tests import test_agy_engineer as agy
from tests import test_hermes_engineer as hermes
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import build
from tests.test_antigravity_engineer import Text, Thought, ToolCall, tool_result
from tests.test_antigravity_engineer import fake as fake_antigravity  # noqa: F401

posix = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")


def _before(eng, monkeypatch):
    if eng.sdk == "agy":
        monkeypatch.setattr("reverse_api.engines.agy.program.agy_binary", lambda: "agy")
        argv = eng._argv(None)
        roots = [Path(argv[i + 1]) for i, flag in enumerate(argv) if flag == "--add-dir"]
        hook, = [root / ".agents" / "hooks.json" for root in roots if (root / ".agents" / "hooks.json").exists()]
        assert hook.is_relative_to(eng.work_dir)
        spec, = json.loads(hook.read_text()).values()

        def before(name, args):
            command, = [item["command"] for group in spec["PreToolUse"] if re.fullmatch(group["matcher"], name) for item in group["hooks"]]
            asked = {"toolCall": {"name": name, "args": args}}
            ran = subprocess.run(["sh", "-c", command], cwd=hook.parent, input=json.dumps(asked), capture_output=True, text=True, timeout=10)
            reply = json.loads(ran.stdout)
            if reply["decision"] == "deny":
                return None
            assert reply["decision"] == "allow"
            change = reply["overwrite"]
            if name != "run_command":
                assert all(any(Path(path).is_relative_to(root) for root in roots) for path in change.values())
            return {**args, **change}

    else:
        import google.antigravity as ag

        config = eng._build_agent_config(ag, "test")
        decide, = [func for kind, func in config.kwargs["hooks"] if kind == "pre_tool_call_decide"]

        def before(name, args):
            reply = decide(ToolCall(name, args))
            return {**args, **reply.modified_args} if reply.allow else None

    return before


@posix
@pytest.mark.parametrize("sdk", ["agy", "antigravity"])
def test_commands_keep_their_shell_and_mask_both_streams_before_a_failure(tmp_path, sdk, monkeypatch, request):
    if sdk == "antigravity":
        request.getfixturevalue("fake_antigravity")([])
    secret = fake_secret("a7Q")

    def look(eng):
        before = _before(eng, monkeypatch)
        (tmp_path / "sub").mkdir()
        lines = ["cd sub; sleep 0.1 &", 'wait; echo "$VALUE"; echo second >&2; pwd; false']
        commands = []
        for line in lines:
            args = before("run_command", {"CommandLine": line, "Cwd": str(tmp_path), "RunPersistent": True})
            assert args["RunPersistent"] and args["Cwd"] == str(tmp_path) and args["CommandLine"] != line
            commands.append(args["CommandLine"])
        done = subprocess.run(
            ["bash", "-c", "\n".join(commands)], env={**os.environ, "VALUE": secret}, cwd=tmp_path, text=True,
            capture_output=True, timeout=10,
        )
        assert done.returncode == 1 and not done.stderr and secret not in done.stdout
        assert eng.privacy.vault.fill(done.stdout).splitlines() == [secret, "second", str((tmp_path / "sub").resolve())]
        assert before("run_command", {}) is None
        line = 'echo "$VALUE" >&2; exit 7'
        failed = before("run_command", {"CommandLine": line})
        done = subprocess.run(
            ["bash", "-c", failed["CommandLine"]], env={**os.environ, "VALUE": secret}, capture_output=True, text=True, timeout=10,
        )
        assert done.returncode == 7 and not done.stderr and "hidden_" in done.stdout and secret not in done.stdout

    run_engine(build(sdk, tmp_path, look, secret=secret))


@pytest.mark.parametrize("sdk", [pytest.param("agy", marks=posix), "antigravity"])
def test_readers_only_open_checked_copies_and_never_fall_back_to_the_original(tmp_path, sdk, monkeypatch, request):
    if sdk == "antigravity":
        request.getfixturevalue("fake_antigravity")([])
    secret = fake_secret("a7Q")

    def look(eng):
        before = _before(eng, monkeypatch)
        env = eng.scripts_dir / ".env"
        env.parent.mkdir(parents=True, exist_ok=True)
        env.write_text(f"ACME_TOKEN={secret}\n")
        for name, key in [("view_file", "AbsolutePath"), ("read_file", "Path"), ("view_file", "file_path")]:
            args = before(name, {key: str(env), "StartLine": 1})
            shown = Path(args[key])
            assert args["StartLine"] == 1 and shown.is_relative_to(eng.work_dir)
            assert secret not in shown.read_text() and "hidden_" in shown.read_text()
        assert secret in env.read_text()
        assert before("grep_search", {"SearchPath": str(eng.scripts_dir)}) is None
        assert before("view_file", {"AbsolutePath": str(env.with_name("missing"))}) is None
        assert before("read_file", {}) is None
        outside = tmp_path / "outside"
        outside.write_text(secret)
        assert before("read_file", {"Path": str(outside)}) is None
        # An unreadable vault must not grant access to the same file on a later call.
        if sdk == "agy":
            eng.privacy.vault.path.unlink()
        else:
            eng.privacy.masker.known = MagicMock(side_effect=OSError(secret))
        assert before("read_file", {"Path": str(env)}) is None

    eng = build(sdk, tmp_path, look)
    run_engine(eng)
    assert not eng.work_dir.exists()


@pytest.mark.parametrize("sdk", ["agy", "antigravity", "hermes"])
@pytest.mark.parametrize("broken", [True, False])
def test_verbose_tools_text_and_failures_are_checked_before_display_and_logging(tmp_path, sdk, monkeypatch, request, broken):
    secret = fake_secret("a7Q")
    args, error = {"path": secret}, f"cannot read {secret}"
    saved = []

    async def look(eng):
        eng.ui = MagicMock(verbose=True)
        if broken:
            eng.privacy.masker.known = MagicMock(side_effect=OSError(secret))
        if sdk == "antigravity":
            captured = request.getfixturevalue("fake_antigravity")([{"chunks": [
                Thought(secret[:6]), Thought(secret[6:]), ToolCall("view_file", args),
                tool_result("view_file", error=error), Text(secret), RuntimeError(error),
            ]}])
        elif sdk == "agy":
            monkeypatch.setattr("reverse_api.engines.agy.program.agy_binary", lambda: "agy")
            monkeypatch.setattr("reverse_api.engines.agy.engineer.stop_process_tree", AsyncMock())
            proc = agy.FakeProc(agy.events(
                agy.step(1, "agent_response", "ACTIVE", text_delta=secret),
                agy.step(2, "tool", "ACTIVE", tool_name="view_file", tool_info={"parameters": args}),
                agy.step(2, "tool", "ERROR", tool_info={"output": error}),
                {"event": "result", "result": {"status": "ERROR", "error": error}},
            ), stderr=secret.encode())
        else:
            monkeypatch.setattr("reverse_api.engines.hermes.engineer.hermes_binary", lambda: "hermes")
            proc = hermes.FakeProc(hermes.events(
                {"type": "text", "text": secret},
                {"type": "tool_use", "name": "read_file", "input": args},
                {"type": "tool_result", "name": "read_file", "output": error, "is_error": True},
                {"type": "result", "exit_code": 1, "error": error},
            ))
            proc.stderr.read = AsyncMock(side_effect=[secret.encode(), b""])
        if sdk != "antigravity":
            monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=proc))
        await type(eng).__mro__[1].analyze_and_generate(eng)
        if sdk == "antigravity":
            hook, = [fn for kind, fn in captured["configs"][0]["hooks"] if kind == "on_tool_error"]
            saved.append(hook(RuntimeError(error)))
        assert eng.ui.tool_result.called and eng.ui.error.called
        # What the model says is shown as it comes; the model saw no credential.
        shown = [call for call in eng.ui.method_calls if not call[0].startswith("stream_")]
        saved.extend([str(shown), eng.message_store.messages_path.read_text()])

    run_engine(build(sdk, tmp_path, look, secret=secret))
    for shown in saved:
        assert secret not in shown and ("not shown" if broken else "hidden_") in shown
        assert secret[6:] not in shown


def test_copilot_masks_successful_powershell_output_but_can_only_log_a_failure_safely(tmp_path):
    secret = fake_secret("a7Q")

    async def look(eng):
        hooks = eng._tool_hooks()
        given = {"toolName": "powershell", "toolArgs": {"command": "Get-Content .env"}}
        result = {"resultType": "success", "textResultForLlm": secret}
        changed = await hooks["on_post_tool_use"]({**given, "toolResult": result}, {})
        assert secret not in str(changed) and "hidden_" in changed["modifiedResult"]["textResultForLlm"]
        assert await hooks["on_post_tool_use_failure"]({**given, "error": secret}, {}) == {}
        assert secret not in eng.message_store.messages_path.read_text()

    run_engine(build("copilot", tmp_path, look, secret=secret))


@pytest.mark.parametrize(("sdk", "gap"), [
    ("copilot", "PowerShell reports a failure"),
    ("codex", "output of its own commands"),
    ("cursor", "file reads"),
    ("hermes", "file reads"),
    ("agy", "file reads"),
    ("antigravity", "output of its own commands"),
])
def test_the_warning_names_what_can_reach_the_model(tmp_path, sdk, gap):
    eng = build(sdk, tmp_path, lambda eng: None)
    if sdk == "hermes":
        assert not eng.masks_commands
    else:
        eng.masks_commands = False
    said = []
    eng.ui.console.print = lambda line, **_: said.append(line)
    run_engine(eng)
    assert any("model" in line and gap in line for line in said)


@pytest.mark.parametrize("sdk", ["codex", "cursor", "copilot"])
def test_the_terminal_never_shows_raw_tools_even_without_a_shell_wrapper(tmp_path, sdk):
    secret = fake_secret("a7Q")

    async def look(eng):
        eng.ui = MagicMock(verbose=True)
        args = {"command": f"echo {secret}"}
        if sdk == "codex":
            eng._tool_start("Bash", args, "1")
            eng._tool_result("Bash", True, secret, "1")
        elif sdk == "cursor":
            event = {"type": "tool_call", "name": "shell", "callId": "1"}
            await eng._dispatch_stream_event({**event, "status": "running", "args": args})
            await eng._dispatch_stream_event({**event, "status": "error", "result": {"text": secret}})
        else:
            hooks = eng._tool_hooks()
            event = {"toolName": "powershell", "toolArgs": args}
            assert (await hooks["on_pre_tool_use"](event, {}))["modifiedArgs"] == args
            await hooks["on_post_tool_use_failure"]({**event, "error": secret}, {})
        for call in [eng.ui.tool_start, eng.ui.tool_result]:
            assert "hidden_" in str(call.call_args) and secret not in str(call.call_args)

    eng = build(sdk, tmp_path, look, secret=secret)
    eng.masks_commands = False
    run_engine(eng)


@posix
def test_the_installed_sdk_merges_the_changed_command_and_accepts_the_error_hook(tmp_path, monkeypatch):
    ag = pytest.importorskip("google.antigravity")
    from google.antigravity import policy  # noqa: F401
    from google.antigravity.hooks.hook_runner import HookRunner
    from google.antigravity.hooks.hooks import TurnContext

    monkeypatch.setattr("reverse_api.engines.antigravity.engineer.get_app_dir", lambda: tmp_path)
    secret = fake_secret("a7Q")

    async def look(eng):
        config = eng._build_agent_config(ag, "test")
        runner = HookRunner(hooks=config.hooks)
        turn = TurnContext(runner.session_context)
        given = {"CommandLine": "true", "Cwd": str(tmp_path)}
        result, call, context = await runner.dispatch_pre_tool_call(turn, ag.types.ToolCall(name="run_command", args=given))
        assert eng.masks_commands and result.allow and result.modified_args == call.args
        assert call.args["Cwd"] == given["Cwd"] and call.args["CommandLine"] != given["CommandLine"]
        _, error = await runner.dispatch_on_tool_error(context, RuntimeError(secret))
        assert secret not in error and "hidden_" in error
        for name, server in [("ask_user_question", None), ("run_command", "browser")]:
            result, _, _ = await runner.dispatch_pre_tool_call(turn, ag.types.ToolCall(name=name, server_name=server, args=given))
            assert result.allow and result.modified_args is None
        monkeypatch.setattr(os, "mkfifo", MagicMock(side_effect=OSError(secret)))
        result, _, _ = await runner.dispatch_pre_tool_call(turn, ag.types.ToolCall(name="run_command", args=given))
        assert not result.allow and secret not in result.message

    run_engine(build("antigravity", tmp_path, look, secret=secret))


@posix
def test_agy_denies_the_call_even_if_the_hook_program_does_not_start(tmp_path, monkeypatch):
    def look(eng):
        monkeypatch.setattr(sys, "executable", str(tmp_path / "missing interpreter"))
        assert _before(eng, monkeypatch)("run_command", {"CommandLine": "echo unchecked"}) is None

    run_engine(build("agy", tmp_path, look))


@pytest.mark.parametrize("asked", [False, True])
def test_a_hook_agy_did_not_run_is_told_once(tmp_path, asked):
    def look(eng):
        eng.ui = MagicMock()
        eng._hooked = tmp_path / "hooked"
        eng._hooked.mkdir()
        if asked:
            (eng._hooked / "asked").touch()
        for _ in range(2):
            eng._check_hook("run_command")
        told = [call for call in eng.ui.method_calls if "may see" in str(call)]
        assert (len(told), bool(eng.credentials_shown)) == ((0, False) if asked else (1, True))

    run_engine(build("agy", tmp_path, look))
