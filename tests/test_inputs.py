"""What rae refuses before a run starts, and what it says of it."""

import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from reverse_api import config as config_module
from reverse_api import inputs
from reverse_api.cli import batch, main
from reverse_api.config import ConfigManager
from reverse_api.engines import registry
from reverse_api.engines.registry import SDKS
from reverse_api.paths import get_base_output_dir
from reverse_api.runs import capture, context, engineering
from reverse_api.runs.clients import OUTPUT_LANGUAGE_EXTENSIONS, client_language
from tests.fake_secrets import fake_secret


@pytest.fixture(autouse=True)
def no_batch(monkeypatch):
    run = MagicMock(return_value={"status": "ok"})
    monkeypatch.setattr(batch, "run_batch", run)
    return run


@pytest.fixture
def saved(tmp_path, monkeypatch):
    """Runs rae with these settings in its file."""
    for variable in ("OPENCODE_BASE_URL", "RAE_OLLAMA_BASE_URL", "RAE_OPENCODE_SILENCE_LIMIT", "RAE_COPILOT_SILENCE_LIMIT"):
        monkeypatch.delenv(variable, raising=False)

    def write(**settings):
        path = tmp_path / "config.json"
        path.write_text(json.dumps(settings), encoding="utf-8")
        monkeypatch.setattr(context, "config_manager", ConfigManager(path))
        return context.config_manager

    return write


WRONG = [
    ("claude", {"output_language": "pyton"}, "output_language 'pyton' must be one of python, "),
    ("claude", {"claude_effort": "hihg"}, "claude_effort 'hihg' must be one of low, "),
    ("codex", {"codex_effort": "zz"}, "codex_effort"),
    ("antigravity", {"antigravity_thinking_level": "max"}, "antigravity_thinking_level"),
    ("hermes", {"hermes_max_turns": -3}, "hermes_max_turns -3 must be 1 or more"),
    ("cursor", {"cursor_setting_sources": ["project", 1]}, "cursor_setting_sources"),
    ("copilot", {"copilot_silence_limit": 0}, "seconds above 0"),
    ("opencode", {"opencode_silence_limit": 10**400}, "seconds above 0"),
    ("opencode", {"opencode_provider": "ollama", "opencode_base_url": "http://[::1"}, "opencode_base_url"),
    ("opencode", {"opencode_base_url": "nonsense"}, "it must start with http:// or https://"),
    ("opencode", {"opencode_provider": "ollama", "ollama_base_url": "file:///x"}, "ollama_base_url"),
    ("codx", {}, "sdk 'codx' must be one of claude, "),
]


@pytest.mark.parametrize(("sdk", "settings", "says"), WRONG, ids=[next(iter(one[1]), "sdk") for one in WRONG])
def test_a_run_with_a_setting_it_cannot_use_never_starts(saved, tmp_path, monkeypatch, sdk, settings, says):
    config = saved(sdk=sdk, **settings)
    refused = inputs.refusal(config, sdk, language=config.get("output_language"), browser=config.get("agent_provider"))
    assert says in refused["error"] and "config.json" in refused["error"] and refused["error_kind"] == "config_invalid"

    def started(*_args, **_kwargs):
        raise AssertionError("a run started")

    monkeypatch.setattr(context.session_manager, "add_run", started)
    monkeypatch.setattr("reverse_api.engines.runner.run_reverse_engineering", started)
    monkeypatch.setattr("reverse_api.browser.manual.ManualBrowser.start", started)
    ran = [
        capture.run_agent_capture(prompt="p", output_dir=str(tmp_path), headless=True),
        capture.run_manual_capture(prompt="p", output_dir=str(tmp_path)),
    ]
    if "output_language" not in settings:  # a client that is there keeps its own: see below
        ran.append(engineering.run_engineer("aaaaaaaaaaaa", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path)))
    assert {one["error"] for one in ran} == {refused["error"]}


def test_a_browser_rae_does_not_know_is_no_other_browser(saved, tmp_path):
    config = saved(agent_provider="chrome-mpc")
    ran = capture.run_agent_capture(prompt="p", output_dir=str(tmp_path), headless=True)
    dry = CliRunner().invoke(main, ["agent", "-p", "p", "-o", str(tmp_path), "--dry-run"])
    assert "agent_provider 'chrome-mpc' must be one of auto, chrome-mcp, agent-browser" in ran["error"]
    assert dry.exit_code == 1 and "'chrome-mpc' must be one of" in json.loads(dry.stdout)["error"]
    assert inputs.refusal(config, "claude") is None  # engineer drives none


def _engineer(tmp_path, monkeypatch):
    started = []
    outcome = MagicMock(stopped=False)
    monkeypatch.setattr("reverse_api.engines.runner.run_engine", lambda engineer: started.append(engineer.output_language) or outcome)
    (tmp_path / "recording.har").write_text("{}")
    ran = engineering.run_engineer("aaaaaaaaaaaa", har_path=tmp_path / "recording.har", prompt="p", output_dir=str(tmp_path), local_copy=False)
    return started, ran


def test_a_client_that_is_there_keeps_its_language_whatever_the_setting(saved, tmp_path, monkeypatch):
    saved(output_language="pyton")
    started, ran = _engineer(tmp_path, monkeypatch)
    assert started == [] and "output_language 'pyton'" in ran["error"] and ran["error_kind"] == "config_invalid"
    client = tmp_path / "scripts" / "aaaaaaaaaaaa" / "api_client.js"
    client.parent.mkdir(parents=True, exist_ok=True)
    client.write_text("1")
    assert _engineer(tmp_path, monkeypatch)[0] == ["javascript"]


def test_a_capture_alone_does_not_mind_the_language(saved, tmp_path, monkeypatch):
    saved(output_language="pyton", manual_browser="rae")
    monkeypatch.setattr("reverse_api.browser.manual.ManualBrowser.start", MagicMock(side_effect=KeyboardInterrupt))
    monkeypatch.setattr(capture, "_require_browser", lambda own_chrome: None)
    with pytest.raises(KeyboardInterrupt):
        capture.run_manual_capture(prompt="p", output_dir=str(tmp_path), reverse_engineer=False)


def test_ollama_is_looked_at_when_the_run_uses_it(saved):
    config = saved(sdk="opencode", opencode_provider="ollama", ollama_base_url="file:///x")
    assert inputs.refusal(config, "opencode", resume={"sdk_session": {"provider": "opencode"}}) is None
    config = saved(sdk="opencode", opencode_provider="opencode", ollama_base_url="file:///x")
    assert "ollama_base_url" in inputs.refusal(config, "opencode", model="ollama/example")["error"]
    config = saved(sdk="opencode", opencode_provider="ollama", ollama_base_url="file:///x", opencode_base_url="https://a.example")
    assert inputs.refusal(config, "opencode") is None


def test_a_malformed_opencode_address_is_a_json_error_for_engineer(saved, tmp_path):
    saved(sdk="opencode", opencode_provider="ollama", opencode_base_url="http://[::1")
    (tmp_path / "recording.har").write_text("{}")
    context.session_manager.add_run("abc123", "p", paths={"har_dir": str(tmp_path)})
    result = CliRunner().invoke(main, ["engineer", "abc123", "--dry-run"])
    payload = json.loads(result.stdout)
    assert result.exit_code == 1 and payload["error_kind"] == "config_invalid" and "opencode_base_url" in payload["error"]


def test_a_model_without_effort_ignores_the_saved_level(saved):
    haiku, sonnet = "claude-haiku-4-5", "claude-sonnet-5-6"
    config = saved(claude_code_model=haiku, claude_effort="hihg")
    assert inputs.refusal(config, "claude") is None
    assert "claude_effort" in inputs.refusal(config, "claude", model=sonnet)["error"]
    config = saved(claude_code_model=sonnet, claude_effort="hihg")
    assert inputs.refusal(config, "claude", model=haiku) is None
    assert inputs.refusal(config, "claude", resume={"sdk_session": {"model": haiku}}) is None


def test_an_address_with_a_password_is_not_repeated(saved):
    secret = fake_secret("p7Q")
    assert secret not in inputs.refusal(saved(sdk="opencode", opencode_base_url=f"ftp://me:{secret}@host"), "opencode")["error"]


@pytest.mark.parametrize("folder", ["-test", "-mgpt-4.1", "--isolated"])
def test_batch_keeps_dash_values_in_the_child_command(saved, no_batch, folder):
    saved(sdk="copilot")
    arg = ["-o", folder] if folder == "-test" else [f"--output-dir={folder}"]
    result = CliRunner().invoke(main, ["batch", "-", "-p", "-foo", *arg, "-mgpt-4.1"], input="https://a.example")
    assert result.exit_code == 0
    jobs, options = no_batch.call_args.args[:2]
    command = batch._command.__wrapped__(jobs[0], options, None)
    with main.commands["agent"].make_context("agent", command[5:]) as child:
        assert child.params["prompt"] == "-foo" and child.params["output_dir"] == folder
        assert child.params["model"] == "gpt-4.1"


def test_a_reopened_agent_without_a_client_needs_a_language(saved, tmp_path):
    saved(output_language="pyton")
    resume = {"run_id": "aaaaaaaaaaaa", "sdk_session": {"id": "s", "sdk": "claude"}}
    ran = capture.run_auto_capture(prompt="p", output_dir=str(tmp_path), agent_provider="auto", headless=True, resume=resume)
    assert "output_language 'pyton'" in ran["error"]
    client = tmp_path / "scripts" / "aaaaaaaaaaaa" / "api_client.py"
    client.parent.mkdir(parents=True)
    client.write_text("1")
    assert capture._refused_inputs("claude", None, str(tmp_path), resume=resume) is None


@pytest.mark.parametrize(("recorded", "expected"), [(None, "javascript"), ("py", "python"), ("go", "go")])
def test_a_dry_run_takes_the_language_of_the_last_client(saved, tmp_path, monkeypatch, recorded, expected):
    saved(output_language="pyton")
    folder = tmp_path / "scripts" / "aaaaaaaaaaaa"
    folder.mkdir(parents=True)
    for at, extension in enumerate((".py", ".js", ".go")):
        client = folder / f"api_client{extension}"
        client.write_text("1")
        os.utime(client, (1000 + at % 2, 1000 + at % 2))
    (folder / "api_client.ts").mkdir()
    (tmp_path / "recording.har").write_text("{}")
    paths = {"har_dir": str(tmp_path)}
    if recorded:
        paths["script_path"] = str(folder / f"api_client.{recorded}")
    context.session_manager.add_run("aaaaaaaaaaaa", "p", paths=paths)
    seen = []
    monkeypatch.setattr("reverse_api.engines.sandbox.refusal", lambda sdk, **kw: seen.append(kw["language"]))
    monkeypatch.setattr("reverse_api.engines.sandbox._chosen", False)
    said = CliRunner().invoke(main, ["engineer", "aaaaaaaaaaaa", "--dry-run", "--sandbox", "-o", str(tmp_path)])
    assert said.exit_code == 0 and not [one for one in json.loads(said.stdout)["checks"] if one["name"] == "settings"]
    monkeypatch.setattr("reverse_api.engines.sandbox._chosen", False)
    assert client_language("aaaaaaaaaaaa", str(tmp_path)) == expected
    assert seen == _engineer(tmp_path, monkeypatch)[0] == [expected]


def test_a_dry_run_looks_at_the_folder_it_is_given(saved, tmp_path):
    (tmp_path / "file").write_text("x")
    saved(output_dir=str(tmp_path / "file"))
    said = CliRunner().invoke(main, ["agent", "-p", "p", "--headless", "--dry-run", "-o", str(tmp_path)])
    assert not [one for one in json.loads(said.stdout)["checks"] if one["name"] == "settings"]
    # Windows takes the home of anyone for a folder.
    for folder in [str(tmp_path / "file"), *(["~no-such-user-here/runs"] if sys.platform != "win32" else [])]:
        said = CliRunner().invoke(main, ["engineer", "aaaaaaaaaaaa", "--dry-run", "-o", folder])
        assert said.exit_code == 1 and "output_dir" in json.loads(said.stdout)["error"]


def test_a_value_that_looks_like_an_option_can_be_given(tmp_path):
    said = CliRunner().invoke(main, ["agent", "--prompt=--json", "-o", str(tmp_path), "--dry-run"])
    assert json.loads(said.stdout)["prompt"] == "--json"


@pytest.mark.parametrize(("sdk", "settings", "says"), WRONG, ids=[next(iter(one[1]), "sdk") for one in WRONG])
def test_every_command_says_it_the_same_way(saved, tmp_path, sdk, settings, says):
    saved(sdk=sdk, **settings)
    (tmp_path / "sites.txt").write_text("https://a.example\n")
    batch = CliRunner().invoke(main, ["batch", str(tmp_path / "sites.txt"), "-p", "p"])
    assert batch.exit_code == 2 and says in batch.stderr and not batch.stdout
    run = CliRunner().invoke(main, ["agent", "-p", "p", "--json", "--headless"])
    payload = json.loads(run.stdout)
    assert run.exit_code == 1 and says in payload["error"] and payload["error_kind"] == "config_invalid"
    dry = json.loads(CliRunner().invoke(main, ["agent", "-p", "p", "--dry-run", "--headless"]).stdout)
    assert dry["status"] == "error" and dry["error_kind"] == "config_invalid"


def test_without_the_claude_sdk_only_a_run_on_claude_is_refused(saved, tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "importable", lambda module: module != "claude_agent_sdk")
    test_every_command_says_it_the_same_way(saved, tmp_path, "claude", {}, "needs claude-agent-sdk, which is not installed")
    for sdk in [None, *SDKS]:
        refused = inputs.refusal(saved(sdk=sdk or "claude"), sdk)
        assert (refused is not None) == (sdk == "claude"), sdk


def test_a_run_with_no_agent_chosen_is_refused(saved, tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "importable", lambda _: False)
    test_every_command_says_it_the_same_way(saved, tmp_path, "", {}, "no agent is chosen yet")


@pytest.mark.parametrize(("sdk", "settings"), [("claude", {"codex_effort": "zz", "opencode_base_url": "x"}), ("codex", {"claude_effort": "zz"})])
def test_a_setting_the_run_does_not_use_does_not_stop_it(saved, sdk, settings):
    assert inputs.refusal(saved(sdk=sdk, **settings), sdk) is None


@pytest.mark.parametrize("sdk", SDKS)
def test_the_defaults_start_on_every_sdk(saved, sdk):
    assert inputs.refusal(saved(sdk=sdk), sdk) is None
    assert inputs.refusal(saved(sdk=sdk, opencode_provider="ollama"), sdk) is None


def test_a_word_in_capitals_is_the_same_word(saved):
    config = saved(output_language="Python ", sdk="claude", claude_effort="HIGH")
    assert [config.get(key) for key in ("output_language", "sdk", "claude_effort")] == ["python", "claude", "high"]


@pytest.mark.parametrize(
    ("variable", "value", "good"),
    [
        ("OPENCODE_BASE_URL", "nonsense", "http://127.0.0.1:5000"),
        ("RAE_OPENCODE_SILENCE_LIMIT", "10m", "600"),
        ("RAE_OLLAMA_BASE_URL", "a b", "10.0.0.2:11434"),
    ],
)
def test_a_wrong_variable_is_named(saved, monkeypatch, variable, value, good):
    config = saved(sdk="opencode", opencode_provider="ollama")
    monkeypatch.setenv(variable, value)
    assert inputs.refusal(config, "opencode")["error"].startswith(f"{variable} ")
    monkeypatch.setenv(variable, good)
    assert inputs.refusal(config, "opencode") is None


QUERIES = ["https://a.example?q=hello world", "https://a.example#hello world", "https://a.example\\b%20c/"]


@pytest.mark.parametrize(
    "url", ["https://a.example", "http://localhost:3000/a b?q=é", "https://[::1]:8080/", "https://münchen.example/#x", "HTTPS://A.example", *QUERIES]
)
def test_an_address_a_browser_opens(url):
    assert inputs.address_problem(url) is None


NOT_OPENED = ["file:///etc/hosts", "ftp://a.example", "javascript:alert(1)", "https://", "https://a b.example", "https://a.example:99999", "https://--json"]
NO_HOST = ["https://a|b.example", "https://%20/", "https://a%2fb.example", "https://a b\\@c.example/", "https://\\a%20b.example/", "https://a.example/a\nb"]


@pytest.mark.parametrize("url", [*NOT_OPENED, *NO_HOST, "https://a.example:x", "https://a.example:0", "https://[::1", "https://a.example/\0"])
def test_an_address_no_browser_opens(saved, tmp_path, url):
    assert inputs.address_problem(url)
    saved()
    if "://" in url:
        run = CliRunner().invoke(main, ["agent", "-p", "p", "--json", "--headless", "-u", url])
        assert run.exit_code == 2 and json.loads(run.stdout)["error"].startswith("url cannot be opened: ")
        (tmp_path / "sites.jsonl").write_text(json.dumps({"url": url}) + "\n")
        batch = CliRunner().invoke(main, ["batch", str(tmp_path / "sites.jsonl"), "-p", "p"])
        assert batch.exit_code == 2 and "line 1 " in batch.stderr


def test_an_address_without_its_scheme_opens(saved):
    saved()
    ran = CliRunner().invoke(main, ["agent", "-p", "p", "--dry-run", "--headless", "-u", "//a.example/jobs"])
    assert json.loads(ran.stdout)["url"] == "https://a.example/jobs"


@pytest.mark.parametrize("folder", [r"C:\Users\Zoé\my runs", r"C:\Users\RUNNER~1\x", "C:/runs", r"..\runs", "runs", "~/runs"])
@pytest.mark.parametrize("start", ["", r"\\server\share\x", r"D:\con-seil\nulle"])
def test_a_folder_windows_takes(start, folder, monkeypatch, tmp_path):
    monkeypatch.setattr(inputs, "Path", lambda _: tmp_path)
    for one in (start or folder, "\\\\?\\" + folder if folder[1] == ":" else folder):
        assert inputs.folder_problem(one, windows=True) is None


@pytest.mark.parametrize("folder", [r"C:\runs\con", r"C:\runs\NUL.txt", "a?b", 'C:\\"runs"', r"C:\a|b", r"C:\x:y", "runs.", r"a \x", "com1"])
def test_a_folder_windows_refuses(folder):
    assert "Windows takes no folder named" in inputs.folder_problem(folder, windows=True)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows asks for a right to make links")
def test_a_link_to_a_folder_still_to_make_is_a_folder(tmp_path):
    (tmp_path / "latest").symlink_to(tmp_path / "next")
    assert inputs.folder_problem(str(tmp_path / "latest")) is None


def test_a_folder_that_cannot_be_made(tmp_path):
    file = tmp_path / "file"
    file.write_text("x")
    assert [f"{file} is not a folder"] * 2 == [inputs.folder_problem(str(path)) for path in (file, file / "runs")]
    assert inputs.folder_problem("") and inputs.folder_problem(" ") and inputs.folder_problem("a\0b") and inputs.folder_problem("a\nb", windows=True)
    assert inputs.folder_problem(str(tmp_path / "not" / "there" / "yet")) is None


@pytest.mark.parametrize("command", [["agent", "-p", "p"], ["engineer", "aaaaaaaaaaaa"], ["purge", "--all"], ["batch", "-", "-p", "p"]])
@pytest.mark.parametrize("folder", ["", " ", "a\0b"])
def test_an_empty_output_dir_is_not_the_default_one(command, folder):
    said = CliRunner().invoke(main, [*command, "-o", folder], input="https://a.example")
    assert said.exit_code != 0 and ("cannot be used" in said.output or "is empty" in said.output)


@pytest.mark.parametrize("extra", [["--json"], ["--dry-run"], ["--json-stream"]])
@pytest.mark.parametrize("command", [["agent", "-p", "p", "--headless"], ["engineer", "aaaaaaaaaaaa"]])
def test_a_file_in_place_of_the_folder_is_a_json_error(saved, tmp_path, command, extra):
    file, har = tmp_path / "there", tmp_path / "har" / "recording.har"
    file.write_text("x")
    har.parent.mkdir()
    har.write_text("{}")
    saved()
    context.session_manager.add_run(run_id="aaaaaaaaaaaa", prompt="p", mode="manual", paths={"har_dir": str(har.parent)})
    said = CliRunner().invoke(main, [*command, "-o", str(file), *extra])
    last = json.loads(said.stdout.strip().splitlines()[-1]) if "--dry-run" not in extra else json.loads(said.stdout)
    assert said.exit_code == (1 if "--dry-run" in extra else 2) and last["status"] == "error"
    assert "output" in last["error"]


def test_every_language_and_sdk_is_a_choice():
    assert set(inputs.LANGUAGES) == set(OUTPUT_LANGUAGE_EXTENSIONS) and inputs.CHOICES["sdk"] == tuple(SDKS)


class TestEngineerDryRun:
    def har(self, root: Path, run_id: str = "abc123") -> Path:
        har_dir = root / "har" / run_id
        har_dir.mkdir(parents=True)
        (har_dir / "recording.har").write_text("{}")
        return har_dir

    def run(self, *args: str) -> tuple[int, dict[str, Any]]:
        result = CliRunner().invoke(main, ["engineer", *args])
        return result.exit_code, json.loads(result.stdout)

    def test_it_checks_the_run_its_har_and_the_sdk(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ANTHROPIC_API_KEY", fake_secret())
        context.session_manager.add_run("abc123", "the jobs", paths={"har_dir": str(self.har(tmp_path))})
        code, payload = self.run("abc123", "--dry-run", "--fresh")
        assert code == 0, payload
        assert {c["name"]: c["status"] for c in payload["checks"]} == {"run": "ok", "har": "ok", "sdk:claude": "ok"}
        assert payload["fresh"] is True and payload["would_run"]["sdk"] == "claude"

    def test_a_run_without_its_har_or_with_a_folder_in_its_place_fails(self, tmp_path):
        har_dir = tmp_path / "har"
        har_dir.mkdir()
        context.session_manager.add_run("abc123", "the jobs", paths={"har_dir": str(har_dir)})
        assert self.run("abc123", "--dry-run")[1]["error"] == "har: run abc123 has no HAR to engineer"
        (har_dir / "recording.har").mkdir()
        assert self.run("abc123", "--dry-run")[1]["error"] == "har: run abc123 has no HAR to engineer"

    def test_a_run_outside_history_is_found_after_the_saved_folder_changed(self, saved, tmp_path):
        self.har(get_base_output_dir())
        saved(output_dir=str(tmp_path / "new"))
        assert self.run("abc123", "--dry-run")[1]["checks"][1]["status"] == "ok"
        assert self.run("abc123", "--dry-run", "-o", str(tmp_path / "other"))[1]["checks"][1]["status"] == "ok"

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows asks for a right to make links")
    def test_a_folder_no_run_uses_does_not_matter(self, tmp_path):
        self.har(tmp_path / "new")
        (tmp_path / "archive").mkdir()
        get_base_output_dir().mkdir(parents=True, exist_ok=True)
        (get_base_output_dir() / "har").symlink_to(tmp_path / "archive")
        assert self.run("abc123", "--dry-run", "-o", str(tmp_path / "new"))[1]["checks"][1]["status"] == "ok"

    def test_a_run_outside_history_is_looked_for_under_the_output_dir(self, tmp_path):
        self.har(tmp_path)
        _, payload = self.run("abc123", "--dry-run", "-o", str(tmp_path))
        assert payload["checks"][:2] == [
            {"name": "run", "status": "ok", "message": "abc123 (not in history)"},
            {"name": "har", "status": "ok", "message": "recording.har"},
        ]

    @pytest.mark.parametrize("override", [False, True])
    def test_the_saved_folder_holds_the_capture_and_client(self, saved, tmp_path, monkeypatch, override):
        monkeypatch.chdir(tmp_path)
        saved(output_dir="other" if override else ".", output_language="pyton")
        self.har(tmp_path)
        client = tmp_path / "scripts" / "abc123" / "api_client.py"
        client.parent.mkdir(parents=True)
        client.touch()
        run = MagicMock(return_value={})
        monkeypatch.setattr("reverse_api.engines.runner.run_reverse_engineering", run)
        engineering.run_engineer("abc123", output_dir="." if override else None)
        run.assert_called_once()
        assert run.call_args.kwargs["output_dir"] == "."
        assert run.call_args.kwargs["har_path"] == tmp_path / "har" / "abc123" / "recording.har"
        code, payload = self.run("abc123", "--dry-run", *(["-o", "."] if override else []))
        assert code == 0 and payload["would_run"]["output_dir"] == "."

    @pytest.mark.parametrize(("asked", "expected"), [(None, "first"), ("asked", "asked")])
    def test_a_client_already_there_is_engineered_where_it_is(self, saved, tmp_path, monkeypatch, asked, expected):
        monkeypatch.chdir(tmp_path)
        client = tmp_path / "first" / "scripts" / "abc123" / "api_client.py"
        client.parent.mkdir(parents=True)
        client.touch()
        context.session_manager.add_run("abc123", "p", paths={"har_dir": str(self.har(tmp_path / "first")), "script_path": str(client)})
        saved(output_dir="set-later")
        run = MagicMock(return_value={})
        monkeypatch.setattr("reverse_api.engines.runner.run_reverse_engineering", run)
        engineering.run_engineer("abc123", output_dir=asked)
        assert (tmp_path / run.call_args.kwargs["output_dir"]) == tmp_path / expected
        _, payload = self.run("abc123", "--dry-run", *(["-o", asked] if asked else []))
        assert tmp_path / payload["would_run"]["output_dir"] == tmp_path / expected

    def test_a_client_that_was_moved_is_engineered_where_it_went(self, saved, tmp_path, monkeypatch):
        old, new = (tmp_path / base / "scripts" / "abc123" for base in ("first", "second"))
        old.mkdir(parents=True)
        new.mkdir(parents=True)
        (old / "notes.txt").touch()
        (new / "api_client.js").touch()
        har = tmp_path / "imported"
        har.mkdir()
        (har / "recording.har").write_text("{}")
        context.session_manager.add_run("abc123", "p", paths={"har_dir": str(har), "script_path": str(old / "api_client.js")})
        saved(output_dir=str(tmp_path / "second"))
        run = MagicMock(return_value={})
        monkeypatch.setattr("reverse_api.engines.runner.run_reverse_engineering", run)
        engineering.run_engineer("abc123")
        assert run.call_args.kwargs["output_dir"] == str(tmp_path / "second")

    def test_a_malformed_history_entry_is_a_missing_har(self):
        context.session_manager.add_run("abc123", "the jobs", paths=42)
        assert self.run("abc123", "--dry-run")[1]["error"] == "har: run abc123 has no HAR to engineer"

    def test_without_a_run_it_is_misuse_and_it_creates_nothing(self):
        code, payload = self.run("--dry-run")
        assert code == 1 and payload["error_kind"] == "misuse" and payload["error"] == "run: RUN_ID is required"
        assert self.run("nope", "--dry-run")[1]["error"] == "run: no run nope"
        assert not (context.config_manager.config_path.parent / "runs" / "har" / "nope").exists()
        assert self.run("../x", "--dry-run")[1]["error"] == "run: RUN_ID is not a run id"

    def test_hermes_is_checked_for_engineering_not_refused_as_for_agent_capture(self, monkeypatch, saved):
        saved(sdk="hermes")
        monkeypatch.setattr("reverse_api.engines.hermes.engineer.hermes_binary", lambda: "/usr/local/bin/hermes")
        check = next(c for c in self.run("x", "--dry-run")[1]["checks"] if c["name"] == "sdk:hermes")
        assert check["status"] == "ok"

    def test_the_model_reported_is_the_one_the_engineer_would_use(self, saved):
        saved(sdk="opencode", opencode_model="big-pickle")
        assert self.run("x", "--dry-run", "-m", "other")[1]["would_run"]["model"] == "big-pickle"


@pytest.mark.parametrize(
    ("sdk", "key", "value"),
    [
        ("codex", "codex_effort", ""), ("antigravity", "antigravity_thinking_level", ""),
        ("claude", "claude_effort", ""), ("hermes", "hermes_max_turns", 0),
    ],
)
def test_saved_default_settings_keep_the_sdks_default(saved, sdk, key, value):
    config = saved(sdk=sdk, **{key: value})
    assert config.get(key) is None and inputs.refusal(config, sdk) is None


@pytest.mark.parametrize(("key", "value"), [
    ("sdk", "Claude"), ("sdk", "Codex"), ("agent_provider", "AGENT-BROWSER"), ("agent_provider", "CHROME-MCP")])
def test_case_does_not_choose_another_backend(saved, key, value):
    config = saved(**{key: value})
    assert config.get(key) == value
    assert inputs.refusal(config, config.get("sdk"), browser=config.get("agent_provider"))["error_kind"] == "config_invalid"


@pytest.mark.parametrize("provider", ["ollama", "opencode", "other"])
def test_opencode_checks_the_model_engineering_actually_uses(saved, tmp_path, monkeypatch, provider):
    model = "organization/model" if provider == "ollama" else "big-pickle"
    saved(sdk="opencode", opencode_provider=provider, opencode_model=model, ollama_base_url="file:///x")
    (tmp_path / "recording.har").write_text("{}")
    context.session_manager.add_run("r1", "jobs", paths={"har_dir": str(tmp_path)})
    run = MagicMock(return_value={})
    monkeypatch.setattr("reverse_api.engines.runner.run_reverse_engineering", run)
    result = engineering.run_engineer("r1", model="ollama/example")
    dry = CliRunner().invoke(main, ["engineer", "r1", "--dry-run", "-m", "ollama/example"])
    if provider == "ollama":
        run.assert_not_called()
        assert "ollama_base_url" in result["error"] and "ollama_base_url" in json.loads(dry.stdout)["error"]
    else:
        assert dry.exit_code == 0 and run.call_args.kwargs["opencode_model"] == model
        assert json.loads(dry.stdout)["would_run"]["model"] == model


def test_opencode_checks_local_ollama_in_the_sandbox(saved):
    config = saved(sdk="opencode", opencode_provider="ollama", opencode_base_url="https://a.example", ollama_base_url="file:///x")
    assert inputs.refusal(config, "opencode") is None
    assert "ollama_base_url" in inputs.refusal(config, "opencode", resume={"sdk_session": {"sandbox": True}})["error"]
    config.config.update(sandbox=True, opencode_base_url="file:///unused")
    assert "ollama_base_url" in inputs.refusal(config, "opencode")["error"]


@pytest.mark.parametrize("command", [["agent", "--headless", "-p", "jobs"], ["engineer", "r1"]])
def test_a_bad_saved_folder_is_a_configuration_error(saved, tmp_path, command):
    file = tmp_path / "file"
    file.touch()
    saved(output_dir=str(file))
    for flag in ("--json", "--dry-run"):
        result = CliRunner().invoke(main, [*command, flag])
        assert result.exit_code == 1 and json.loads(result.stdout)["error_kind"] == "config_invalid"


def test_a_budget_can_stop_manual_capture_before_the_browser(saved, monkeypatch):
    saved(sdk="codex")
    browser = MagicMock(side_effect=AssertionError("browser setup started"))
    monkeypatch.setattr(capture, "_require_browser", browser)
    refused = capture.run_manual_capture("jobs", max_cost=1)
    assert refused["error_kind"] == "misuse" and "--max-cost" in refused["error"]
    browser.assert_not_called()

@pytest.mark.parametrize("recorded", [False, True])
def test_a_dry_run_skips_a_client_removed_during_discovery(saved, tmp_path, monkeypatch, recorded):
    saved(output_language="pyton")
    folder = tmp_path / "scripts" / "aaaaaaaaaaaa"
    folder.mkdir(parents=True)
    removed = folder / "api_client.py"
    surviving = folder / "api_client.js"
    removed.write_text("print(1)")
    surviving.write_text("console.log(1)")
    (tmp_path / "recording.har").write_text("{}")
    paths = {"har_dir": str(tmp_path)}
    if recorded:
        paths["script_path"] = str(removed)
    context.session_manager.add_run("aaaaaaaaaaaa", "p", paths=paths)
    original = Path.is_file

    def remove_after_check(path, *args, **kwargs):
        found = original(path, *args, **kwargs)
        if path == removed and found:
            path.unlink()
        return found

    monkeypatch.setattr(Path, "is_file", remove_after_check)
    seen = []
    monkeypatch.setattr("reverse_api.engines.sandbox.refusal", lambda sdk, **kw: seen.append(kw["language"]))
    monkeypatch.setattr("reverse_api.engines.sandbox._chosen", False)
    said = CliRunner().invoke(main, ["engineer", "aaaaaaaaaaaa", "--dry-run", "--sandbox", "-o", str(tmp_path)])
    assert said.exit_code == 0, said.exception
    assert seen == ["javascript"]
