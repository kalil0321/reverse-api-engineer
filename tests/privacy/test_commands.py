"""Shell status, session state and masking when a command fails."""

import os
import shlex
import shutil
import subprocess
import sys
import time

import pytest

from reverse_api.engines.runner import run_engine
from reverse_api.privacy.run import ending_well
from tests.fake_secrets import fake_secret
from tests.privacy.test_engines import build

posix = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")


def _run(shell, command, timeout=30):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    # As Claude Code runs it.
    return subprocess.run([shell, "-c", 'eval "$1" && true', "x", command], capture_output=True, text=True, timeout=timeout)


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
def test_a_failed_powershell_command_keeps_its_status_and_both_streams_are_masked(shell, tmp_path):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    secret = fake_secret("a7Q")
    commands = [
        ("Get-Item ./nothing-of-that-name", 1),
        ("Write-Error $env:VALUE", 1),
        ("throw $env:VALUE", 1),
        ("Write-Output $env:VALUE; exit 3", 3),
        ("Write-Output $env:VALUE", 0),
        ("& $env:PYTHON -c 'import sys; print(1); sys.exit(4)'", 1),
    ]

    async def look(eng):
        for command, status in commands:
            script = "[Console]::Error.WriteLine($env:VALUE); Write-Output $env:VALUE; " + command
            done = subprocess.run(
                [shell, "-NoProfile", "-NonInteractive", "-Command", script], cwd=tmp_path,
                env={**os.environ, "VALUE": secret, "PYTHON": sys.executable}, capture_output=True, text=True, timeout=30,
            )
            assert done.returncode == status and secret in done.stdout and secret in done.stderr
            given = {"tool_name": "PowerShell", "tool_input": {"command": script}, "tool_response": {"stdout": done.stdout, "stderr": done.stderr}}
            masked = (await eng._mask_answer(given, None, None))["hookSpecificOutput"]["updatedToolOutput"]
            assert secret not in str(masked) and all("hidden_" in masked[key] for key in ("stdout", "stderr"))

    assert run_engine(build("claude", tmp_path, look, secret=secret)).failure is None


def test_claude_only_rewrites_bash(tmp_path, monkeypatch):
    from reverse_api.engines.claude import engineer

    hooks = {}

    def capture(*, options):
        hooks.update(options.hooks)
        raise KeyboardInterrupt

    async def look(eng):
        await engineer.ClaudeEngineer.analyze_and_generate(eng)

    monkeypatch.setattr(engineer, "ClaudeSDKClient", capture)
    run_engine(build("claude", tmp_path, look))
    assert [hook.matcher for hook in hooks["PreToolUse"]] == ["Bash"]
    assert hooks["PostToolUse"][0].matcher is None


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
    done = _run("bash", changed["command"])
    assert changed["description"] == "try" and done.returncode == 0 and done.stdout == "a\nExit code 3\n"
    assert "rae_code" not in seen["shown"] and given["toolArgs"]["command"] == "echo a; exit 3"


@posix
@pytest.mark.parametrize("sdk", ["claude", "copilot"])
def test_a_failed_shell_command_keeps_its_status_and_masks_both_streams(tmp_path, sdk):
    secret = fake_secret("a7Q")

    async def look(eng):
        args = {"command": 'echo "$VALUE"; echo "$VALUE" >&2; false'}
        if sdk == "claude":
            hook = await eng._show_its_code({"tool_input": args}, None, None)
            command = hook["hookSpecificOutput"]["updatedInput"]["command"]
        else:
            hook = await eng._tool_hooks()["on_pre_tool_use"]({"toolName": "bash", "toolArgs": args}, {})
            command = hook["modifiedArgs"]["command"]
        done = _run("bash", f"export VALUE={secret}\n{command}")
        assert done.returncode == 1 and secret not in done.stdout + done.stderr
        assert done.stdout.count("hidden_") == 2

    run_engine(build(sdk, tmp_path, look, secret=secret))


@posix
@pytest.mark.parametrize("extra", ["", " && export QUERY='a&b'"])
def test_copilot_runs_two_commands_in_the_same_session(tmp_path, extra):
    async def look(eng):
        before = eng._tool_hooks()["on_pre_tool_use"]
        commands = []
        for line in ("cd tests && export CHECK_DIR=$PWD" + extra, 'test "$CHECK_DIR" = "$PWD" && pwd'):
            changed = await before({"toolName": "bash", "toolArgs": {"command": line}}, {})
            commands.append(changed["modifiedArgs"]["command"])
        done = _run("bash", "\n".join(commands))
        assert done.returncode == 0 and done.stdout.strip() == str(tmp_path.cwd() / "tests")

    run_engine(build("copilot", tmp_path, look))


@posix
def test_copilot_masks_a_failed_command_before_display_and_logging(tmp_path):
    secret = fake_secret("a7Q")

    async def look(eng):
        hooks = eng._tool_hooks()
        after = hooks["on_post_tool_use"]
        given = {"toolName": "bash", "toolArgs": {"command": 'echo "$VALUE"; exit 3'}}
        args = (await hooks["on_pre_tool_use"](given, {}))["modifiedArgs"]
        done = _run("bash", f"export VALUE={secret}\n{args['command']}")
        assert done.returncode == 0 and done.stdout.endswith("Exit code 3\n")
        result = {"resultType": "success", "textResultForLlm": done.stdout}
        changed = await after({"toolName": "bash", "toolArgs": args, "toolResult": result}, {})
        assert secret not in str(changed) + eng.message_store.messages_path.read_text()
        assert "hidden_" in changed["modifiedResult"]["textResultForLlm"]
        assert changed["modifiedResult"]["resultType"] == "failure"
        assert "Exit code 3" in changed["modifiedResult"]["textResultForLlm"]

    run_engine(build("copilot", tmp_path, look, secret=secret))


def test_copilot_marks_an_explicit_exit_as_a_failure(tmp_path):
    async def look(eng):
        after = eng._tool_hooks()["on_post_tool_use"]
        result = {"resultType": "success", "textResultForLlm": "Exit code 3\n"}
        changed = await after({"toolName": "bash", "toolArgs": {"command": "exit 3"}, "toolResult": result}, {})
        assert changed["modifiedResult"]["resultType"] == "failure"
        assert "Exit code 3" in changed["modifiedResult"]["textResultForLlm"]
        assert await after({"toolName": "bash", "toolArgs": {"command": "echo Exit code 3"}, "toolResult": result}, {}) == {}

    run_engine(build("copilot", tmp_path, look))


@posix
def test_a_shell_learns_new_env_credentials_before_its_first_output(tmp_path):
    secret = fake_secret("a7Q")

    async def look(eng):
        env = shlex.quote(str(eng.scripts_dir / ".env"))
        command = eng.privacy.shell_command(f'echo "ACME_TOKEN=$VALUE" > {env}; echo "$VALUE"; false')
        done = _run("bash", f"export VALUE={secret}\n{command}")
        assert done.returncode == 1 and secret not in done.stdout + done.stderr
        assert eng.privacy.vault.fill(done.stdout) == secret + "\n"

    run_engine(build("claude", tmp_path, look))


def test_a_failed_tool_never_displays_or_logs_a_fresh_cookie(tmp_path):
    value = fake_secret("").translate(str.maketrans("0123456789", "ghijklmnop")) * 2

    async def look(eng):
        seen = []
        eng.ui.tool_result = lambda *_, **kwargs: seen.append(kwargs["output"])
        message = {"toolName": "view", "error": f"Set-Cookie: sid={value}; Path=/"}
        await eng._tool_hooks()["on_post_tool_use_failure"](message, {})
        assert seen and value not in str(seen) and value not in eng.message_store.messages_path.read_text()

    run_engine(build("copilot", tmp_path, look))


def test_claude_masks_the_whole_result_before_logging_or_showing_it(tmp_path):
    from claude_agent_sdk import ToolResultBlock

    secret = fake_secret("a7Q")
    cookie = fake_secret("").translate(str.maketrans("0123456789", "ghijklmnop")) * 2

    def look(eng):
        seen = []
        eng.ui.shows_tool_results = True
        eng.ui.tool_result = lambda name, error, text, **_: seen.append(text)
        (eng.scripts_dir / ".env").write_text(f"ACME_TOKEN={secret}\n")
        text = f"{secret}\nSet-Cookie: sid={cookie}; Path=/\n"
        eng._record_tool_results([ToolResultBlock(tool_use_id="one", content=text)])
        assert seen and all(value not in str(seen) + eng.message_store.messages_path.read_text() for value in (secret, cookie))

    run_engine(build("claude", tmp_path, look))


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


@posix
@pytest.mark.parametrize("shell", ["bash", "sh", "zsh"])
@pytest.mark.parametrize("line", ["wait", "sleep 0.1 & wait", "echo done; false"])
def test_wait_only_waits_for_the_commands_own_jobs(tmp_path, shell, line):
    def look(eng):
        folder = eng.privacy.vault.path.parent
        before = set(folder.iterdir())
        done = _run(shell, eng.privacy.shell_command(line), timeout=5)
        assert done.returncode == int("false" in line)
        assert set(folder.iterdir()) == before

    run_engine(build("claude", tmp_path, look))


@posix
@pytest.mark.parametrize("sdk", ["copilot", "claude"])
def test_a_background_writer_can_outlive_its_command(tmp_path, sdk):
    def look(eng):
        line = f"cd {shlex.quote(str(tmp_path))}; (while [ ! -f go ]; do echo tick; sleep 0.1; done; echo ok && touch lived) & echo up"
        try:
            with open(tmp_path / "said", "w+") as said:  # a job of Copilot's shell keeps the shell's own output, masked or not
                command = ["bash", "-c", eng.privacy.shell_command(line, persistent=sdk == "copilot")]
                done = subprocess.run(command, stdout=said if sdk == "copilot" else subprocess.PIPE, text=True, timeout=5)
                said.seek(0)
                assert done.returncode == 0 and "up" in (done.stdout or said.read())
        finally:
            (tmp_path / "go").touch()
        for _ in range(100):
            if (tmp_path / "lived").exists():
                break
            time.sleep(0.05)
        assert (tmp_path / "lived").exists()

    run_engine(build(sdk, tmp_path, look))


@posix
@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_a_shell_that_goes_on_keeps_its_jobs_and_folder(tmp_path, shell):
    def look(eng):
        (tmp_path / "client").mkdir()
        lines = [f"cd {shlex.quote(str(tmp_path / 'client'))}\nsleep 0.05 >/dev/null 2>&1 & job=$!", 'wait "$job"; echo "ended $?"', "pwd; false"]
        said = _run(shell, "\n".join(eng.privacy.shell_command(line, persistent=True) + '\necho "code $?"' for line in lines), timeout=10)
        assert said.stdout.splitlines() == ["code 0", "ended 0", "code 0", os.path.realpath(tmp_path / "client"), "code 1"]
        assert not said.stderr

    run_engine(build("copilot", tmp_path, look))
