"""An SDK gives its model what a failed command printed without letting rae mask it: the command says its code and ends with 0."""

import shutil
import subprocess
import sys

import pytest

from reverse_api.engines.runner import run_engine
from reverse_api.privacy.run import ending_well, ending_well_in_powershell
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import build

posix = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")


def _run(shell, command):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    # As Claude Code runs it.
    return subprocess.run([shell, "-c", 'eval "$1" && true', "x", command], capture_output=True, text=True, timeout=30)


COMMANDS = [
    ("echo a; exit 3; echo b", "a\nExit code 3\n"),
    ("echo a", "a\n"),
    ("false", "Exit code 1\n"),
    ("cat <<'X'\nb\nX", "b\n"),
    ("cat <<'X'; false\nb\nX", "b\nExit code 1\n"),
    ("(exit 4)", "Exit code 4\n"),
    ("false # a note", "Exit code 1\n"),
    ("echo 'it''s'; # a note", "its\n"),
    ("sleep 0 & false", "Exit code 1\n"),
    ("exec sh -c 'echo a; exit 2'", "a\nExit code 2\n"),
    ("echo a && exec sh -c 'exit 5' # a note", "a\nExit code 5\n"),
    ("exec sh <<'X'\necho \"b's\"\nexit 6\nX", "b's\nExit code 6\n"),
    ("exec 2>&1; echo a >&2; exit 7", "a\nExit code 7\n"),
    ("sleep 0 & exec false", "Exit code 1\n"),
    ("trap 'echo bye' EXIT; exit 8", "bye\nExit code 8\n"),
    ("exec true", ""),
]


@posix
@pytest.mark.parametrize("shell", ["bash", "zsh", "sh"])
@pytest.mark.parametrize("apart", [False, True])
@pytest.mark.parametrize(("command", "said"), COMMANDS)
def test_a_failed_command_ends_well_and_says_its_code(shell, apart, command, said):
    done = _run(shell, ending_well(command, apart=apart))
    assert (done.returncode, done.stdout) == (0, said)


@posix
@pytest.mark.parametrize("shell", ["bash", "zsh", "sh"])
@pytest.mark.parametrize("command", ["echo a\nif then", "exec echo (", "exec echo 'a"])
def test_a_command_the_shell_cannot_read_shows_only_itself(shell, command):
    done = _run(shell, ending_well(command))
    assert done.stdout in ("", "a\n", "a\nExit code 1\n", "a\nExit code 2\n", "Exit code 1\n", "Exit code 2\n", "Exit code 126\n")
    assert done.stderr


@posix
def test_a_change_of_folder_lasts_unless_the_command_may_skip_the_end():
    assert _run("sh", ending_well("cd /") + "\npwd").stdout == "/\n"


@posix
@pytest.mark.parametrize("shell", ["bash", "zsh", "sh"])
def test_a_shell_that_stays_open_is_still_there_after_a_command(shell):
    """Copilot can run one command after another in the same shell."""
    script = "\n".join([ending_well("echo a; exit 3", apart=True), ending_well("exec false", apart=True), "echo still here"])
    assert _run(shell, script).stdout == "a\nExit code 3\nExit code 1\nstill here\n"


@pytest.mark.parametrize("shell", ["pwsh", "powershell"])
def test_a_failed_powershell_command_ends_well_too(shell):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    fails = f"& '{sys.executable}' -c 'import sys; print(1); sys.exit(4)'"
    commands = [fails, f"{fails}; if ($false) {{ exit }}", "throw 'no'", "'a'; exit 3", "'fine'", "Get-Item ./nothing-of-that-name"]
    script = "\n".join(f"{ending_well_in_powershell(command)}\n'--'" for command in commands)
    done = subprocess.run([shell, "-NoProfile", "-Command", script], capture_output=True, text=True, timeout=110)
    native, apart, thrown, left, fine, last = (part.split() for part in done.stdout.split("--\n")[:6])
    assert done.returncode == 0 and native == apart
    assert (native, left, fine) == (["1", "Exit", "code", "4"], ["a", "Exit", "code", "3"], ["fine"])
    assert "no" in thrown and thrown[-3:] == ["Exit", "code", "1"] and "Exit" not in last


def test_claude_gives_each_shell_its_own_ending(tmp_path):
    async def look(engineer):
        for tool, ended in (("Bash", ending_well), ("PowerShell", ending_well_in_powershell)):
            given = {"tool_name": tool, "tool_input": {"command": "exit 3", "timeout": 5}}
            answer = await engineer._show_its_code(given, None, None)
            seen.append(answer["hookSpecificOutput"]["updatedInput"] == {"command": ended("exit 3"), "timeout": 5})

    seen = []
    run_engine(build("claude", tmp_path, look))
    assert seen == [True, True]


def _before(tmp_path, given, secret=None):
    seen = {}

    async def look(eng):
        seen["done"] = await eng._tool_hooks()["on_pre_tool_use"](given, {})
        seen["shown"] = eng.message_store.messages_path.read_text()

    run_engine(build("copilot", tmp_path, look, secret=secret))
    return seen


@posix
def test_copilots_shell_command_is_changed_so_that_its_failure_is_masked(tmp_path, monkeypatch):
    given = {"toolName": "bash", "toolArgs": {"command": "echo a; exit 3", "description": "try"}}
    seen = _before(tmp_path, given)
    changed = seen["done"]["modifiedArgs"]
    assert changed["description"] == "try" and _run("bash", changed["command"]).stdout == "a\nExit code 3\n"
    assert "rae_code" not in seen["shown"] and given["toolArgs"]["command"] == "echo a; exit 3"


@pytest.mark.parametrize("tool", ["view", "powershell"])
def test_copilots_other_tools_are_left_alone(tmp_path, tool):
    given = {"toolName": tool, "toolArgs": {"command": "Get-Item x"}}
    assert _before(tmp_path, given)["done"]["modifiedArgs"] == given["toolArgs"]



def test_what_a_failed_copilot_tool_said_is_masked_in_the_log(tmp_path):
    secret, seen = fake_secret("a7Q"), {}

    async def look(eng):
        await eng._tool_hooks()["on_post_tool_use_failure"]({"toolName": "view", "error": f"no file {secret}"}, {})
        seen["log"] = eng.message_store.messages_path.read_text()

    run_engine(build("copilot", tmp_path, look, secret=secret))
    assert "no file" in seen["log"] and secret not in seen["log"]


@pytest.mark.skipif(sys.platform != "win32", reason="Copilot runs PowerShell on Windows only")
def test_copilot_on_windows_says_what_is_not_masked(tmp_path):
    assert build("copilot", tmp_path, None).masks_commands is False
