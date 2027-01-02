"""What comes before a run: an agent is chosen, and its package is there."""

from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from reverse_api import config as config_module
from reverse_api.cli import main, ready, start
from reverse_api.engines import registry
from reverse_api.repl.app import Session
from reverse_api.repl.state import Picker
from reverse_api.runs import context

CLAUDE_RUN = {"run_id": "aaaaaaaaaaaa", "prompt": "jobs", "sdk": "claude"}


@pytest.fixture
def rae(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """A plain installation: the package of no agent is there, and the installer adds the one it is asked for."""
    state = SimpleNamespace(there=set(), added=[], fails=0, restarts=0, answers=[], asked=[], old=False)
    modules = {sdk.package: sdk.module for sdk in registry.SDKS.values() if sdk.package}

    def importable(module: str) -> bool:
        return module in state.there

    def adding(extra: str, package: str) -> list[str]:
        return ["/bin/uv", "tool", "install", f"reverse-api-engineer[{extra}]", package]

    def run(command: list[str], **streams: Any) -> Any:
        if command[0] == sys.executable:  # looks for the module that was just installed
            return SimpleNamespace(returncode=int(command[-1] not in state.there))
        assert streams["stdout"] == 2
        state.added.append(command[3])
        state.old = state.old and bool(state.fails)
        if not state.fails:
            state.there.add(modules[command[4]])
        return SimpleNamespace(returncode=state.fails)

    def question(text: str, *args: Any, **options: Any) -> Any:
        state.asked.append(text)
        return SimpleNamespace(ask=lambda: state.answers.pop(0))

    def start_over(name: str) -> None:
        state.restarts += 1

    monkeypatch.setattr(config_module, "importable", importable)
    monkeypatch.setattr(registry, "importable", importable)
    monkeypatch.setattr(ready, "adding", adding)
    monkeypatch.setattr(ready, "by_hand", lambda *_: None)
    monkeypatch.setattr(ready, "outdated", lambda *_: state.old)
    monkeypatch.setattr(ready.sys, "prefix", str(tmp_path))
    monkeypatch.delenv("RAE_STARTED_OVER", raising=False)
    monkeypatch.setattr(ready.subprocess, "run", run)
    monkeypatch.setattr(ready, "_start_over", start_over)
    monkeypatch.setattr("questionary.select", question)
    monkeypatch.setattr("questionary.confirm", question)
    context.config_manager.load()
    return state


def saved() -> Any:
    path = context.config_manager.config_path
    return json.loads(path.read_text())["sdk"] if path.exists() else None


def test_an_agent_that_needs_no_package_starts_at_once(rae):
    rae.answers = ["opencode"]
    ready.make_ready(ask=True)
    assert (saved(), rae.added, len(rae.asked)) == ("opencode", [], 1)
    ready.make_ready(ask=True)
    assert len(rae.asked) == 1


def test_a_package_is_installed_only_after_a_yes(rae):
    rae.answers = ["claude", False, "codex", True]
    ready.make_ready(ask=True)
    assert (saved(), rae.added, rae.restarts) == ("codex", ["reverse-api-engineer[codex]"], 1)
    assert "claude-agent-sdk, from Anthropic, with a copy of Claude Code" in rae.asked[1]


def test_claude_left_by_an_older_rae_is_not_a_choice(rae):
    rae.there.add("claude_agent_sdk")
    context.config_manager.load()
    rae.answers = ["opencode"]
    ready.make_ready(ask=True)
    assert (saved(), rae.added, len(rae.asked)) == ("opencode", [], 1)


def test_a_script_takes_claude_where_its_package_is(rae):
    rae.there.add("claude_agent_sdk")
    context.config_manager.load()
    ready.make_ready(ask=False)
    assert (context.config_manager.get("sdk"), rae.added, rae.asked) == ("claude", [], [])


@pytest.mark.parametrize("agreed", [True, False])
def test_an_agent_picked_in_the_settings_is_installed_after_a_yes(rae, agreed):
    context.config_manager.set("sdk", "codex")
    rae.answers = [agreed, "opencode"]
    ready.make_ready(ask=True)
    assert rae.added == (["reverse-api-engineer[codex]"] if agreed else [])
    assert saved() == ("codex" if agreed else "opencode")


@pytest.mark.parametrize("answers", [[None], ["claude", None]])
def test_leaving_the_question_leaves_rae_and_saves_nothing(rae, answers):
    rae.answers = answers
    with pytest.raises(SystemExit) as left:
        ready.make_ready(ask=True)
    assert (left.value.code, saved(), rae.added) == (130, None, [])


@pytest.mark.parametrize("ask", [True, False])
@pytest.mark.parametrize("known_by", ["setting", "history", "old history"])
def test_claude_comes_back_without_a_question_where_it_was_in_use(rae, ask, known_by):
    if known_by == "setting":
        context.config_manager.set("sdk", "claude")
    else:
        old = {"run_id": "aaaaaaaaaaaa", "sdk_session": {"id": "x"}}
        context.session_manager.history = [{"run_id": "b"}, CLAUDE_RUN if known_by == "history" else old]
    ready.make_ready(ask=ask)
    assert (rae.asked, rae.added, rae.restarts) == ([], ["reverse-api-engineer[claude]"], 1)
    ready.make_ready(ask=ask)
    assert len(rae.added) == 1


@pytest.mark.parametrize("sdk", ["", "codex", "opencode", "no-such-sdk"])
def test_without_a_terminal_nothing_else_is_installed_or_asked(rae, sdk):
    if sdk:
        context.config_manager.set("sdk", sdk)
        context.session_manager.history = [CLAUDE_RUN]
    ready.make_ready(ask=False)
    assert (rae.asked, rae.added) == ([], [])


@pytest.mark.parametrize("failure", [3, KeyboardInterrupt])
def test_another_agent_can_be_chosen_when_the_installation_fails(rae, monkeypatch, capsys, failure):
    context.config_manager.set("sdk", "claude")
    rae.answers, rae.fails = ["cursor"], 3
    if failure is KeyboardInterrupt:
        monkeypatch.setattr(ready, "adding", lambda *_: (_ for _ in ()).throw(KeyboardInterrupt))
    ready.make_ready(ask=True)
    assert (saved(), rae.restarts) == ("cursor", 0)
    assert failure is KeyboardInterrupt or "claude-agent-sdk is not installed: uv exited with code 3" in capsys.readouterr().err


def test_an_installer_that_says_yes_and_installs_nothing_does_not_start_rae_over(rae, monkeypatch):
    context.config_manager.set("sdk", "claude")
    monkeypatch.setattr(rae, "there", frozenset())
    monkeypatch.setattr(ready.subprocess, "run", lambda command, **_: SimpleNamespace(returncode=int(command[0] == sys.executable)))
    ready.make_ready(ask=False)
    assert rae.restarts == 0


@pytest.mark.parametrize("fails", [0, 3])
def test_a_claude_too_old_for_this_rae_is_updated_and_used_anyway(rae, fails):
    rae.there.add("claude_agent_sdk")
    rae.old, rae.fails = True, fails
    context.config_manager.set("sdk", "claude")
    ready.make_ready(ask=True)
    assert (rae.added, rae.restarts, rae.asked) == (["reverse-api-engineer[claude]"], int(not fails), [])


def test_rae_starts_over_once(rae, monkeypatch, capsys):
    monkeypatch.setenv("RAE_STARTED_OVER", "claude")
    context.config_manager.set("sdk", "claude")
    ready.make_ready(ask=False)
    assert (rae.added, rae.restarts) == ([], 0)
    assert "its installation did not change that" in capsys.readouterr().err


def test_what_another_rae_installed_meanwhile_is_not_installed_again(rae, monkeypatch):
    @contextlib.contextmanager
    def held_lock(path: Path, wait: float):
        rae.there.add("claude_agent_sdk")
        yield True

    context.config_manager.set("sdk", "claude")
    monkeypatch.setattr("reverse_api.system.processes.held_lock", held_lock)
    ready.make_ready(ask=False)
    assert (rae.added, rae.restarts) == ([], 1)


def test_where_rae_cannot_install_it_gives_the_command_and_keeps_the_choice(rae, monkeypatch, capsys):
    monkeypatch.setattr(ready, "by_hand", lambda *_: "run `uvx x`")
    rae.answers = ["codex"]
    with pytest.raises(SystemExit):
        ready.make_ready(ask=True)
    assert (saved(), rae.added, len(rae.asked)) == ("codex", [], 1)
    assert "codex needs openai-codex, from OpenAI, with a copy of Codex, about 400 MB. Run `uvx x`" in capsys.readouterr().err


@pytest.mark.parametrize("terminal", [True, False])
@pytest.mark.parametrize(
    ("arguments", "asks", "installs"),
    [
        ([], True, True),
        (["agent"], True, True),
        (["agent", "-p", "p", "--json"], False, True),
        (["agent", "-p", "p", "--no-interactive"], False, True),
        (["agent", "-p", "p", "--dry-run"], True, False),
        (["engineer", "aaaaaaaaaaaa"], True, True),
        (["engineer", "aaaaaaaaaaaa", "--json"], False, True),
        (["batch", "-", "-p", "p"], False, True),
        (["list"], None, None),
        (["show", "--json"], None, None),
    ],
)
def test_the_commands_that_need_an_agent(monkeypatch, terminal, arguments, asks, installs):
    class Reached(Exception):
        pass

    def make_ready(*, ask: bool, install: bool = True) -> None:
        raise Reached((ask, install))

    monkeypatch.setattr(start, "in_terminal", lambda: terminal)
    for module in ("agent", "engineer", "commands"):
        monkeypatch.setattr(sys.modules[f"reverse_api.cli.{module}"], "make_ready", make_ready)
    result = CliRunner().invoke(main, arguments)
    if asks is None or (not arguments and not terminal):
        assert not isinstance(result.exception, Reached)
    else:
        assert result.exception.args == ((asks and terminal, installs),)


@pytest.mark.parametrize("arguments", [["agent", "-p", "p", "--json"], ["engineer", "aaaaaaaaaaaa", "--json"], []])
def test_an_isolated_run_installs_nothing(rae, monkeypatch, arguments):
    monkeypatch.setenv("RAE_ISOLATED", "1")
    monkeypatch.setattr(start, "in_terminal", lambda: True)
    context.config_manager.set("sdk", "claude")
    CliRunner().invoke(main, arguments)
    assert (rae.asked, rae.added) == ([], [])


def test_a_dry_run_says_what_is_missing_and_how_to_add_it(rae):
    context.session_manager.history = [CLAUDE_RUN]
    said = json.loads(CliRunner().invoke(main, ["agent", "-p", "p", "--dry-run", "--headless"]).stdout)
    errors = [check for check in said["checks"] if check["name"].startswith(("sdk", "settings"))]
    assert [check["name"] for check in errors] == ["sdk:claude"]
    assert "claude needs claude-agent-sdk, which is not installed; " in errors[0]["message"]
    assert rae.added == []


@pytest.mark.parametrize("extra", [[], ["--effort", "minimal"]])
def test_a_dry_run_without_an_agent_names_no_model(rae, extra):
    said = json.loads(CliRunner().invoke(main, ["agent", "-p", "p", "--dry-run", "--headless", *extra]).stdout)
    assert "no agent is chosen yet" in said["error"] and not said["would_run"]["model"]


def test_the_settings_say_when_an_agent_is_still_to_install(rae, monkeypatch):
    context.config_manager.set("sdk", "opencode")
    monkeypatch.setattr("reverse_api.repl.preferences.by_hand", lambda *_: "run `uvx x`")
    session = Session()
    notices: list[str] = []
    monkeypatch.setattr(session.view, "notice", notices.append)
    for sdk in ("codex", "cursor"):
        session.preferences.change_setting("sdk")
        assert isinstance(session.st.picker, Picker)
        session.st.picker.on_pick(sdk)
    assert len(notices) == 1 and notices[0].startswith("codex needs openai-codex, from OpenAI")
    assert notices[0].endswith("· run `uvx x`")
