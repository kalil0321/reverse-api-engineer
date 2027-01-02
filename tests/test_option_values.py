"""How a command distinguishes its options from their values."""

import json
from unittest.mock import MagicMock

import click
import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.cli.options import Amount
from tests.fake_secrets import fake_secret


@pytest.mark.parametrize(
    ("command", "option", "next_one"),
    [
        ("agent", "--url", "--dry-run"),
        ("agent", "-o", "--json"),
        ("agent", "-p", "--dry-run"),
        ("agent", "-o", "--max-cost=1"),
        ("engineer", "--output-dir", "--dry-run"),
        ("engineer", "-m", "-o"),
        ("batch", "-o", "--max-total-cost=1"),
        ("batch", "-p", "--headed"),
        ("list", "-s", "--full"),
        ("list", "--model", "--limit"),
        ("run", "-f", "--ls"),
        ("check", "--file", "--accept"),
        ("agent", "--effort", "--sandbox"),
        ("engineer", "--prompt", "--fresh"),
        ("batch", "-m", "--headed"),
        ("purge", "-o", "-h"),
        ("purge", "-o", "--dry-run"),
    ],
)
def test_an_option_is_never_the_value_of_another(command, option, next_one, monkeypatch):
    callback = MagicMock()
    monkeypatch.setattr(main.commands[command], "callback", callback)
    said = CliRunner().invoke(main, [command, option, next_one])
    assert said.exit_code == 2 and "requires an argument" in said.output and next_one not in said.output.splitlines()[-1]
    callback.assert_not_called()


@pytest.mark.parametrize("command", ["agent", "engineer", "batch"])
@pytest.mark.parametrize(
    "value",
    [
        "-old-results", "-dry-run", "-mollama/qwen3:8b", "-mgpt-4.1", "--max_cost=1", "--Max-Cost=1",
        "-max-cost=1", "\u2014max-cost=1", "\u2013\u2013json",
    ],
)
def test_a_folder_may_start_like_an_option(command, value, monkeypatch):
    callback = MagicMock()
    monkeypatch.setattr(main.commands[command], "callback", callback)
    result = CliRunner().invoke(main, [command, *(["-"] if command == "batch" else []), "-p", "p", "-o", value])
    assert result.exit_code == 0 and callback.call_args.kwargs["output_dir"] == value


@pytest.mark.parametrize("command", ["agent", "engineer"])
def test_a_missing_folder_cannot_hide_isolation(command, monkeypatch):
    callback = MagicMock()
    monkeypatch.setattr(main.commands[command], "callback", callback)
    result = CliRunner().invoke(main, [command, "-p", "p", "-o", "--isolated", "-o", "."])
    assert result.exit_code == 2 and "--output-dir=-name" in result.stderr and "--isolated" not in result.stderr
    callback.assert_not_called()


def test_an_agent_takes_dash_values_that_name_no_option():
    with main.commands["agent"].make_context("agent", ["-p", "-foo", "-o", "-test", "-u", "-a.example"]) as agent:
        assert agent.params["prompt"] == "-foo" and agent.params["output_dir"] == "-test" and agent.params["url"] == "-a.example"


def test_the_last_of_several_short_options_takes_no_option(tmp_path):
    said = CliRunner().invoke(main, ["purge", "-yo", "--dry-run", "--all"])
    assert said.exit_code == 2 and "'-o' requires an argument" in said.stderr
    said = CliRunner().invoke(main, ["purge", f"-o{tmp_path}", "--dry-run", "--all"])
    assert "requires an argument" not in said.stderr


@pytest.mark.parametrize(
    "value", ["- a list", "-5 degrees", "--json then more", "-", "-please list jobs", "--", "--privateJob42", "--max-total-cost=1"]
)
def test_a_text_that_starts_with_a_dash_is_one(value):
    said = CliRunner().invoke(main, ["agent", "--dry-run", "--headless", "-p", value])
    assert "requires an argument" not in said.stderr and json.loads(said.stdout)["prompt"] == value


@pytest.mark.parametrize("command", ["agent", "engineer"])
@pytest.mark.parametrize("mode", ["--json", "--json-stream", "--dry-run"])
def test_rejected_option_values_never_reach_the_output(command, mode, monkeypatch):
    callback = MagicMock()
    monkeypatch.setattr(main.commands[command], "callback", callback)
    secret = fake_secret()
    result = CliRunner().invoke(main, [command, mode, "--isolated", "-p", "--model=" + secret])
    payload = json.loads(result.stdout)
    assert result.exit_code == 2 and payload["status"] == "error" and payload["error_kind"] == "misuse"
    assert "--model" not in result.output and secret not in result.output and payload["prompt"] is None
    assert (payload.get("event") == "result") == (mode == "--json-stream")
    callback.assert_not_called()


@pytest.mark.parametrize(("command", "option", "value"), [("purge", "--older-than", "40000"), ("check", "--timeout", "90000")])
def test_a_large_finite_number_stays_valid(command, option, value):
    with main.commands[command].make_context(command, ["r1", option, value]) as ctx:
        assert float(value) in ctx.params.values()


@pytest.mark.parametrize("command", ["purge", "check"])
def test_a_nonfinite_number_is_also_refused_as_json(command):
    args = ["--older-than", "inf"] if command == "purge" else ["r1", "--timeout", "nan"]
    result = CliRunner().invoke(main, [command, "--json", *args])
    assert result.exit_code == 2 and json.loads(result.stdout)["error_kind"] == "misuse"


def test_the_client_can_take_its_own_options():
    with main.commands["run"].make_context("run", ["r1", "--", "-f", "--json"]) as ctx:
        assert ctx.params["script_args"] == ("-f", "--json") and not ctx.params["as_json"]


@pytest.mark.parametrize("args", [["purge", "--older-than"], ["check", "x", "--timeout"], ["list", "-n"]])
@pytest.mark.parametrize("value", ["nan", "inf", "-1", "1e400", "x"])
def test_a_number_that_is_not_one_is_refused(args, value):
    said = CliRunner().invoke(main, [*args, value])
    assert said.exit_code == 2 and "Invalid value for" in said.output


def test_an_amount_keeps_an_ordinary_number():
    assert Amount(min=0, max=5).convert("2.5", None, None) == 2.5
    with pytest.raises(click.BadParameter):
        Amount(min=0).convert("nan", None, None)


@pytest.mark.parametrize("given", ["chrome-mcp", "CHROME-MCP", "agent-browser", "manual"])
def test_list_mode_takes_the_modes_history_records(given, monkeypatch):
    callback = MagicMock()
    monkeypatch.setattr(main.commands["list"], "callback", callback)
    result = CliRunner().invoke(main, ["list", "--mode", given])
    assert result.exit_code == 0 and callback.call_args.kwargs["mode"] == given.lower()


def test_list_mode_takes_the_mode_of_a_saved_run(monkeypatch):
    callback = MagicMock()
    monkeypatch.setattr(main.commands["list"], "callback", callback)
    monkeypatch.setattr("reverse_api.runs.context.session_manager.history", [{"run_id": "r", "mode": "proxy"}])
    result = CliRunner().invoke(main, ["list", "--mode", "Proxy"])
    assert result.exit_code == 0 and callback.call_args.kwargs["mode"] == "proxy"


@pytest.mark.parametrize(
    ("saved", "given", "expected"),
    [
        (["auto", "AUTO"], "AUTO", "AUTO"),
        (["AUTO"], "AUTO", "AUTO"),
        (["Proxy", "proxy"], "Proxy", "Proxy"),
        (["proxy", "Proxy"], "proxy", "proxy"),
        (["auto", "AUTO"], "auto", "auto"),
        (["proxy"], "Proxy", "proxy"),
        (["auto"], "AUTO", "auto"),
    ],
)
def test_list_mode_prefers_the_exact_saved_spelling(saved, given, expected, tmp_path, monkeypatch):
    from reverse_api.runs import context

    monkeypatch.chdir(tmp_path)
    for i, mode in enumerate(saved):
        context.session_manager.add_run(f"r{i}", "synthetic", mode=mode)
    # Read the same persisted history as a new invocation, not just a mocked callback.
    context.session_manager.load()
    result = CliRunner().invoke(main, ["list", "--mode", given, "--json"])
    assert result.exit_code == 0, result.output
    assert [r["mode"] for r in json.loads(result.stdout)] == [expected]


@pytest.mark.parametrize("given", ["bogus", ""])
def test_list_mode_refuses_a_mode_no_run_has(given, monkeypatch):
    callback = MagicMock()
    monkeypatch.setattr(main.commands["list"], "callback", callback)
    result = CliRunner().invoke(main, ["list", "--mode", given])
    assert result.exit_code == 2 and "Invalid value for '--mode'" in result.output
    callback.assert_not_called()
