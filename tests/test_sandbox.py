"""--sandbox: what a held run may touch, and the runs that cannot be held in one."""

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.cli.batch import Job, Options, _command, _cost
from reverse_api.engines import sandbox
from reverse_api.engines.claude.engineer import ClaudeEngineer
from reverse_api.engines.claude.sandbox import Sandbox
from reverse_api.paths import get_scripts_dir
from reverse_api.runs import context
from reverse_api.runs.capture import run_auto_capture
from reverse_api.runs.engineering import run_engineer
from tests.fake_secrets import fake_secret


@pytest.fixture(autouse=True)
def back_to_the_setting():
    yield
    sandbox.choose(False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for folder in ("rae/scripts/r1", "rae/tmp-1", "rae/har/r1", "private"):
        (home / folder).mkdir(parents=True)
    (home / "private/note.txt").write_text("private")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


@pytest.fixture
def held(home):
    return Sandbox([home / "rae/scripts/r1"], home / "rae/tmp-1", [home / "rae/har/r1"], "http://intranet.example:3000/app", ("playwright",))


def refusal(held, tool, **given):
    return asyncio.run(held.refusal(tool, given))


def answers(*addresses):
    async def getaddrinfo(self, host, port, **kwargs):
        return [(0, 0, 0, "", (address, 0)) for address in addresses]

    return patch("asyncio.base_events.BaseEventLoop.getaddrinfo", getaddrinfo)


@pytest.mark.parametrize(
    "tool,given,allowed",
    [
        ("Write", {"file_path": "client.py"}, True),
        ("Write", {"file_path": "{home}/rae/tmp-1/page.html"}, True),
        ("Write", {"file_path": "../r2/client.py"}, False),
        ("Edit", {"file_path": "{home}/rae/har/r1/recording.har"}, False),
        ("Write", {"file_path": "/etc/hosts"}, False),
        ("Write", {}, False),
        ("Read", {"file_path": "{home}/rae/har/r1/recording.har"}, True),
        ("Read", {"file_path": "{home}/private/note.txt"}, False),
        ("Read", {"file_path": "~/private/note.txt"}, False),
        ("Read", {"file_path": "/proc/self/environ"}, False),
        ("Grep", {"pattern": "key"}, True),
        ("Grep", {"pattern": "key", "path": "{home}/.."}, False),
        ("Glob", {"pattern": "**/*.py"}, True),
        ("Glob", {"pattern": "{home}/private/*"}, False),
        ("Glob", {"pattern": "../../../private/*"}, False),
        ("Bash", {"command": "uv run client.py"}, True),
        ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True}, False),
        ("mcp__playwright__browser_click", {"ref": "e1"}, True),
        ("mcp__playwright__browser_take_screenshot", {"filename": "{home}/private/shot.png"}, False),
        ("mcp__playwright__browser_file_upload", {"paths": ["{home}/private/note.txt"]}, False),
        ("mcp__playwright__browser_navigate", {"url": "file:///etc/hosts"}, False),
        ("mcp__playwright__browser_run_code_unsafe", {"code": "1"}, False),
        ("mcp__other__anything", {}, False),
        ("mcp__verification__report_client_verified", {}, True),
        ("AToolOfTomorrow", {}, False),
    ],
)
def test_what_a_tool_may_touch(held, home, tool, given, allowed):
    given = json.loads(json.dumps(given).replace("{home}", home.as_posix()))
    assert (refusal(held, tool, **given) is None) is allowed


def test_a_link_does_not_lead_out(held, home):
    try:
        (home / "rae/scripts/r1/link").symlink_to(home / "private/note.txt")
    except OSError:
        pytest.skip("no permission to create a symbolic link")
    assert refusal(held, "Read", file_path="link") and refusal(held, "Write", file_path="link")


@pytest.mark.parametrize(
    "address,allowed",
    [
        ("93.184.216.34", True), ("127.0.0.1", False), ("10.0.0.8", False), ("169.254.169.254", False), ("100.64.0.1", False),
        ("::1", False), ("::ffff:127.0.0.1", False), ("fe80::1%en0", False),
    ],
)  # fmt: skip
def test_only_public_hosts_are_reached(held, address, allowed):
    with answers(address):
        assert (refusal(held, "SandboxNetworkAccess", host="site.example") is None) is allowed
        assert (refusal(held, "WebFetch", url="https://site.example/a") is None) is allowed
        assert (refusal(held, "mcp__playwright__browser_navigate", url="https://site.example/a") is None) is allowed


def test_one_private_address_is_enough_to_refuse_a_host(held):
    with answers("93.184.216.34", "127.0.0.1"):
        assert refusal(held, "SandboxNetworkAccess", host="site.example")


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1\\@site.example/secret",
        "http://127.0.0.1\\foo",
        "http:/\\127.0.0.1/secret",
        "http:\\\\127.0.0.1/secret",
        "http:\\127.0.0.1/secret",
        "http:/127.0.0.1/secret",
        "HTTP:127.0.0.1/secret",
        "http://[::1]\\@site.example/secret",
    ],
)
def test_a_backslash_in_the_authority_does_not_reach_a_private_host(held, url):
    async def getaddrinfo(self, host, port, **kwargs):
        return [(0, 0, 0, "", (host if host in ("127.0.0.1", "::1") else "93.184.216.34", 0))]

    with patch("asyncio.base_events.BaseEventLoop.getaddrinfo", getaddrinfo):
        assert refusal(held, "mcp__playwright__browser_navigate", url=url)
        assert refusal(held, "WebFetch", url=url)


def test_the_run_reaches_the_host_it_starts_at(held):
    assert refusal(held, "SandboxNetworkAccess", host="intranet.example") is None
    assert refusal(held, "mcp__playwright__browser_navigate", url="http://intranet.example.:3000/") is None


def test_the_session_is_held(held, home, monkeypatch):
    monkeypatch.setenv("SHOP_API_TOKEN", "made-up")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up")
    context.config_manager.set("claude_setting_sources", ["user"])
    options = held.options()
    system = options["sandbox"]
    assert options["permission_mode"] == "default" and options["setting_sources"] == [] and options["hooks"]["PreToolUse"]
    assert system["enabled"] and system["failIfUnavailable"] and not system["allowUnsandboxedCommands"]
    assert str(home) in system["filesystem"]["denyRead"] and str(home) not in system["filesystem"]["allowRead"]
    assert options["env"]["SHOP_API_TOKEN"] == "" and "ANTHROPIC_API_KEY" not in options["env"]


def test_a_tool_kept_in_the_home_folder_does_not_open_it(home, monkeypatch):
    monkeypatch.setattr("reverse_api.engines.confines.shutil.which", lambda name: str(home / name))
    held = Sandbox([home / "rae/scripts/r1"], home / "rae/tmp-1", [], None, ())
    assert refusal(held, "Read", file_path=str(home / "private/note.txt"))


def test_the_hook_refuses_what_claude_code_would_run_without_asking(held, home):
    given = {"tool_name": "Read", "tool_input": {"file_path": str(home / "private/note.txt")}}
    answer = asyncio.run(held._before_tool(given, None, None))
    assert answer["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("sandboxed", [True, False])
def test_an_engineer_run_starts_its_session_in_the_sandbox(tmp_path, sandboxed):
    har = tmp_path / "har" / "recording.har"
    har.parent.mkdir()
    har.write_text("{}")
    engineer = ClaudeEngineer(run_id="abc123def456", har_path=har, prompt="jobs", output_dir=str(tmp_path / "out"), interactive=False)
    engineer.sandboxed = sandboxed
    seen = []
    with patch("reverse_api.engines.claude.engineer.ClaudeSDKClient", side_effect=lambda options: seen.append(options) or 1 / 0):
        asyncio.run(engineer.analyze_and_generate())
    assert bool(seen[0].sandbox) is sandboxed
    assert seen[0].permission_mode == ("default" if sandboxed else "acceptEdits")
    assert ("**Sandbox:**" in str(seen[0].system_prompt) + "".join(engineer._run_prompts())) is sandboxed


@pytest.mark.parametrize("live", [True, False], ids=["agent-sync", "engineer-final-copy"])
def test_sandbox_names_the_copy_without_a_second_claude_client(tmp_path, monkeypatch, live):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHOP_API_TOKEN", fake_secret())
    context.config_manager.set("claude_setting_sources", ["user", "project"])
    context.config_manager.set("real_time_sync", live)
    sandbox.choose(True)

    async def write(engineer, client):
        script = engineer.scripts_dir / "api_client.py"
        script.write_text("print([])")
        return {"script_path": str(script)}

    with (
        patch("reverse_api.engines.sandbox._missing_programs", return_value=None),
        patch("reverse_api.runs.sync.Observer"),
        patch("claude_agent_sdk.ClaudeSDKClient") as sdk,
        patch("reverse_api.engines.claude.engineer.ClaudeSDKClient", sdk),
        patch.object(ClaudeEngineer, "_process_streaming_response", write),
    ):
        if live:
            run_auto_capture("list jobs", headless=True, interactive=False)
        else:
            har = tmp_path / "recording.har"
            har.write_text("{}")
            run_engineer("run1", har_path=har, prompt="list jobs", interactive=False)

    sdk.assert_called_once()
    options = sdk.call_args.kwargs["options"]
    assert options.sandbox["enabled"] and options.setting_sources == [] and options.env["SHOP_API_TOKEN"] == ""
    assert (tmp_path / "scripts/list_jobs/api_client.py").read_text() == "print([])"


@pytest.mark.parametrize(
    "settings,flags,said",
    [
        ({"sdk": "codex"}, ["--headless"], "sdk codex"),
        ({"sdk": "claude", "agent_provider": "agent-browser"}, ["--headless"], "agent-browser"),
        ({"sdk": "claude", "agent_provider": "chrome-mcp"}, [], "--headless"),
        ({"sdk": "claude", "output_language": "go"}, ["--headless"], "go clients"),
    ],
)
@pytest.mark.parametrize("dry", [[], ["--dry-run"]])
def test_a_run_that_cannot_be_held_does_not_start(settings, flags, said, dry):
    for key, value in settings.items():
        context.config_manager.set(key, value)
    with patch("reverse_api.engines.runner.run_engine") as started:
        result = CliRunner().invoke(main, ["agent", "-p", "jobs", "-u", "https://example.com", "--json", "--sandbox", *flags, *dry])
    payload = json.loads(result.stdout)
    assert payload["error_kind"] == "misuse" and said in payload["error"]
    assert result.exit_code == (1 if dry else 2) and not started.called


@pytest.mark.parametrize(
    "system,missing,said", [("Windows", False, "WSL"), ("Linux", True, "bubblewrap"), ("Linux", False, None), ("Darwin", True, None)]
)
def test_the_machine_must_have_a_sandbox(system, missing, said):
    with (
        patch("reverse_api.engines.sandbox.platform.system", return_value=system),
        patch("reverse_api.engines.sandbox.shutil.which", return_value=None if missing else "/usr/bin/x"),
    ):
        refused = sandbox.refusal("claude")
    assert (refused is None) if said is None else (said in refused["error"])


@pytest.mark.parametrize("value,on", [(True, True), ("yes", True), (False, False), (None, False)])
def test_the_setting_turns_it_on(value, on):
    assert sandbox.wanted({"sandbox": value}) is on


def test_a_reopened_run_stays_held_and_one_that_was_not_is_refused():
    assert sandbox.wanted({}, {"sdk_session": {"sandbox": True}})
    with patch("reverse_api.engines.sandbox._missing_programs", return_value=None):
        assert sandbox.refusal("claude", resume={"sdk_session": {"sandbox": True}}) is None
        assert "cannot be reopened" in sandbox.refusal("claude", resume={"sdk_session": {}})["error"]


def test_batch_hands_the_sandbox_to_each_run():
    options = Options(None, None, True, 1, None, None, sandbox=True)
    assert "--sandbox" in _command(Job("https://example.com", "jobs"), options, None)


def test_isolated_and_sandbox_do_not_mix():
    result = CliRunner().invoke(main, ["engineer", "abc123def456", "--json", "--isolated", "--sandbox"])
    assert result.exit_code == 2 and "--sandbox" in json.loads(result.stdout)["error"]


@pytest.mark.parametrize(
    "url,reached",
    [
        ("https://example.com/a", True), (None, True), ("https://example.com/a\\b", True),
        ("http://localhost:3000", False), ("http://127.0.0.1", False),
        ("http://[::1]:80/", False), ("http://10.0.0.8", False),
        ("http://127.0.0.1\\@example.com/secret", False), ("http://127.0.0.1\\foo", False),
        ("http://localhost\\foo", False), ("http:/\\127.0.0.1/secret", False),
        ("http:\\127.0.0.1/secret", False), ("http:///127.0.0.1/secret", False),
    ],
)  # fmt: skip
def test_a_site_on_this_machine_is_refused_before_the_run(url, reached):
    assert (sandbox.site_refusal(url) is None) is reached


@pytest.mark.parametrize("fresh,refused", [([], False), (["--fresh"], True)])
def test_the_check_of_an_engineer_run_reads_the_language_of_its_client(tmp_path, fresh, refused):
    context.config_manager.set("output_language", "go")
    client = get_scripts_dir("abc123def456", str(tmp_path)) / "api_client.py"
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_text("")
    command = ["engineer", "abc123def456", "--dry-run", "--sandbox", "-o", str(tmp_path), *fresh]
    checks = {check["name"]: check["message"] for check in json.loads(CliRunner().invoke(main, command).stdout)["checks"]}
    assert ("go clients" in checks["sandbox"]) is refused


def test_a_run_refused_before_it_starts_costs_a_batch_nothing():
    assert _cost({"status": "error", "error_kind": "misuse", "usage": {}}) == 0.0
    assert _cost({"status": "error", "error_kind": "runtime", "usage": {}}) is None
