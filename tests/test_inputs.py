"""What rae refuses before a run starts, and what it says of it."""

import json
import os
import sys
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

from reverse_api import inputs
from reverse_api.cli import main
from reverse_api.cli.options import Amount
from reverse_api.config import ConfigManager
from reverse_api.engines.registry import SDKS
from reverse_api.runs import capture, context, engineering
from reverse_api.runs.clients import OUTPUT_LANGUAGE_EXTENSIONS, client_languages
from tests.fake_secrets import fake_secret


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


def test_an_address_with_a_password_is_not_repeated(saved):
    secret = fake_secret("p7Q")
    assert secret not in inputs.refusal(saved(sdk="opencode", opencode_base_url=f"ftp://me:{secret}@host"), "opencode")["error"]


@pytest.mark.parametrize("command", [["agent", "-p", "p"], ["engineer", "aaaaaaaaaaaa"], ["batch", "-", "-p", "p"], ["purge", "--all"]])
@pytest.mark.parametrize(
    ("option", "next_one"),
    [
        ("--url", "--dry-run"),
        ("-o", "--json"),
        ("--output-dir", "--dry-run"),
        ("-m", "-o"),
        ("-p", "--dry-run"),
        ("-o", "--max-cost=1"),
        ("-o", "--max-total-cost=1"),
        ("-o", "-h"),
        ("-p", "--"),
        ("-o", "--max_cost=1"),
        ("-o", "--Max-Cost=1"),
        ("-o", "-max-cost=1"),
        ("-o", "\u2014max-cost=1"),
        ("-o", "\u2013\u2013json"),
    ],
)
def test_an_option_is_never_the_value_of_another(command, option, next_one):
    said = CliRunner().invoke(main, [*command, option, next_one], input="https://a.example")
    assert said.exit_code == 2 and ("requires an argument" in said.stderr or "No such option" in said.stderr)


def test_the_last_of_several_short_options_takes_no_option(tmp_path):
    said = CliRunner().invoke(main, ["purge", "-yo", "--dry-run", "--all"])
    assert said.exit_code == 2 and "'-o' requires an argument" in said.stderr
    said = CliRunner().invoke(main, ["purge", f"-o{tmp_path}", "--dry-run", "--all"])
    assert "requires an argument" not in said.stderr


@pytest.mark.parametrize("value", ["- a list", "-5 degrees", "--json then more", "-"])
def test_a_text_that_starts_with_a_dash_is_one(value):
    said = CliRunner().invoke(main, ["agent", "--dry-run", "--headless", "-p", value])
    assert "requires an argument" not in said.stderr


def test_a_reopened_agent_without_a_client_needs_a_language(saved, tmp_path):
    saved(output_language="pyton")
    resume = {"run_id": "aaaaaaaaaaaa", "sdk_session": {"id": "s", "sdk": "claude"}}
    ran = capture.run_auto_capture(prompt="p", output_dir=str(tmp_path), agent_provider="auto", headless=True, resume=resume)
    assert "output_language 'pyton'" in ran["error"]
    client = tmp_path / "scripts" / "aaaaaaaaaaaa" / "api_client.py"
    client.parent.mkdir(parents=True)
    client.write_text("1")
    assert capture._refused_inputs("claude", None, str(tmp_path), resume=resume) is None


def test_a_dry_run_takes_the_language_of_the_last_client(saved, tmp_path):
    saved(output_language="pyton")
    folder = tmp_path / "scripts" / "aaaaaaaaaaaa"
    folder.mkdir(parents=True)
    for at, extension in enumerate((".py", ".js", ".go")):
        client = folder / f"api_client{extension}"
        client.write_text("1")
        os.utime(client, (1000 + at % 2, 1000 + at % 2))
    said = CliRunner().invoke(main, ["engineer", "aaaaaaaaaaaa", "--dry-run", "-o", str(tmp_path)])
    assert not [one for one in json.loads(said.stdout)["checks"] if one["name"] == "settings"]
    assert client_languages("aaaaaaaaaaaa", str(tmp_path))[0] == "javascript"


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


@pytest.mark.parametrize(("sdk", "settings"), [("claude", {"codex_effort": "zz", "opencode_base_url": "x"}), ("codex", {"claude_effort": "zz"})])
def test_a_setting_the_run_does_not_use_does_not_stop_it(saved, sdk, settings):
    assert inputs.refusal(saved(sdk=sdk, **settings), sdk) is None


@pytest.mark.parametrize("sdk", SDKS)
def test_the_defaults_start_on_every_sdk(saved, sdk):
    assert inputs.refusal(saved(sdk=sdk), sdk) is None
    assert inputs.refusal(saved(sdk=sdk, opencode_provider="ollama"), sdk) is None


def test_a_word_in_capitals_is_the_same_word(saved):
    config = saved(output_language="Python ", sdk="Claude", claude_effort="HIGH")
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


QUERIES = ["https://a.example?q=hello world", "https://a.example#hello world"]


@pytest.mark.parametrize(
    "url", ["https://a.example", "http://localhost:3000/a b?q=é", "https://[::1]:8080/", "https://münchen.example/#x", "HTTPS://A.example", *QUERIES]
)
def test_an_address_a_browser_opens(url):
    assert inputs.address_problem(url) is None


NOT_OPENED = ["file:///etc/hosts", "ftp://a.example", "javascript:alert(1)", "https://", "https://a b.example", "https://a.example:99999", "https://--json"]


@pytest.mark.parametrize("url", [*NOT_OPENED, "https://a.example:x", "https://a.example:0", "https://[::1", "https://a.example/\0"])
def test_an_address_no_browser_opens(saved, tmp_path, url):
    assert inputs.address_problem(url)
    saved()
    if "://" in url:
        run = CliRunner().invoke(main, ["agent", "-p", "p", "--json", "--headless", "-u", url])
        assert run.exit_code == 2 and json.loads(run.stdout)["error"].startswith("url cannot be opened: ")
        (tmp_path / "sites.jsonl").write_text(json.dumps({"url": url}) + "\n")
        batch = CliRunner().invoke(main, ["batch", str(tmp_path / "sites.jsonl"), "-p", "p"])
        assert batch.exit_code == 2 and "line 1 " in batch.stderr


@pytest.mark.parametrize("folder", [r"C:\Users\Zoé\my runs", r"C:\Users\RUNNER~1\x", "C:/runs", r"..\runs", "runs", "~/runs"])
@pytest.mark.parametrize("start", ["", r"\\server\share\x", r"D:\con-seil\nulle"])
def test_a_folder_windows_takes(start, folder):
    for one in (start or folder, "\\\\?\\" + folder if folder[1] == ":" else folder):
        assert "Windows" not in (inputs.folder_problem(one, windows=True) or "")


@pytest.mark.parametrize("folder", [r"C:\runs\con", r"C:\runs\NUL.txt", "a?b", 'C:\\"runs"', r"C:\a|b", r"C:\x:y", "runs.", r"a \x", "com1"])
def test_a_folder_windows_refuses(folder):
    assert "Windows takes no folder named" in inputs.folder_problem(folder, windows=True)


def test_a_folder_that_cannot_be_made(tmp_path):
    file = tmp_path / "file"
    file.write_text("x")
    assert [f"{file} is not a folder"] * 2 == [inputs.folder_problem(str(path)) for path in (file, file / "runs")]
    assert inputs.folder_problem("") and inputs.folder_problem(" ") and inputs.folder_problem("a\0b") and inputs.folder_problem("a\nb")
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


@pytest.mark.parametrize("args", [["purge", "--older-than"], ["check", "x", "--timeout"], ["list", "-n"]])
@pytest.mark.parametrize("value", ["nan", "inf", "-1", "1e400", "x"])
def test_a_number_that_is_not_one_is_refused(args, value):
    said = CliRunner().invoke(main, [*args, value])
    assert said.exit_code == 2 and "Invalid value for" in said.output


def test_an_amount_keeps_an_ordinary_number():
    assert Amount(min=0, max=5).convert("2.5", None, None) == 2.5
    with pytest.raises(click.BadParameter):
        Amount(min=0).convert("nan", None, None)


def test_every_language_and_sdk_is_a_choice():
    assert set(inputs.LANGUAGES) == set(OUTPUT_LANGUAGE_EXTENSIONS) and inputs.CHOICES["sdk"] == tuple(SDKS)
