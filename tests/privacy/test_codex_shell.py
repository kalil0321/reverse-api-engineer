"""The wrapper that masks what a command prints: the command runs as it would without it."""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reverse_api.engines.codex.hook import hook_command
from reverse_api.privacy import shell
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.shell import WITHHELD, _Output, is_wrapped, shell_command, unwrapped, wrapped
from reverse_api.privacy.vault import Vault
from tests.fake_secrets import fake_secret

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")


@pytest.fixture
def vault(app_dir):
    made = Vault.create()
    yield made
    made.destroy()


def ran(vault, command, shell="sh", **options):
    argv = [shell, "-c", wrapped(command, shell_command(vault.path))]
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=options.pop("timeout", 60), **options)


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh"])
def test_a_command_keeps_its_input_its_folder_and_its_exit_code(vault, tmp_path, shell):
    if not shutil.which(shell):
        pytest.skip(f"no {shell} here")
    secret = fake_secret("a7Q")
    done = ran(vault, "cd sub && pwd; cat; echo \"it's\" >&2; kill -9 $$", shell, cwd=_with_sub(tmp_path), input=f"Cookie: sid={secret}\n".encode())
    folder, cookie, said = done.stdout.decode().splitlines()[:3]
    assert folder.endswith("/sub") and cookie.startswith("Cookie: sid=hidden_sid_") and said == "it's" and done.returncode == 137
    assert ran(vault, "false", shell).returncode == 1 and ran(vault, "exit 7", shell).returncode == 7


def _with_sub(folder):
    (folder / "sub").mkdir()
    return folder


def test_a_long_output_and_bytes_that_are_no_text_come_out_whole(vault):
    done = ran(vault, r"printf '\377\376\000'; i=0; while [ $i -lt 200000 ]; do echo line $i; i=$((i+1)); done")
    assert done.stdout.startswith(b"\xff\xfe\x00line 0\n") and done.stdout.endswith(b"line 199999\n") and done.stdout.count(b"\n") == 200_000


def test_output_shows_while_the_command_runs_and_a_question_too(vault):
    argv = ["sh", "-c", wrapped("echo one; sleep 30", shell_command(vault.path))]
    with subprocess.Popen(argv, stdout=subprocess.PIPE) as process:
        started = time.monotonic()
        assert process.stdout.readline() == b"one\n" and time.monotonic() - started < 25
        process.terminate()
        assert process.wait(20) == 143


def test_what_is_left_in_the_background_neither_holds_the_command_nor_dies(vault, tmp_path):
    command = "(while [ ! -f go ]; do echo tick; sleep 0.1; done; echo tick && touch lived) & echo up"
    try:
        done = ran(vault, command, cwd=tmp_path, timeout=5)
        assert done.stdout.startswith(b"up\n")
        assert not (tmp_path / "lived").exists()
    finally:
        (tmp_path / "go").touch()
    for _ in range(200):
        if (tmp_path / "lived").exists():
            return
        time.sleep(0.1)
    pytest.fail("the background command did not go on")


def test_a_command_whose_output_nothing_can_check_is_not_run(vault, tmp_path):
    vault.path.unlink()
    done = ran(vault, f"touch '{tmp_path}/ran'")
    assert done.returncode == 1 and b"was not run" in done.stdout and not (tmp_path / "ran").exists()


def _shown(capfdbinary, mask, *chunks):
    output = _Output(mask)
    for chunk in chunks:
        output.add(chunk.encode())
        output.show_all()
    return capfdbinary.readouterr().out.decode()


@pytest.fixture
def paused(vault, capfdbinary, monkeypatch):
    """Gives what is shown after each piece the command writes, with a pause as long as it takes before the next."""
    masker = Masker(vault)

    def shown(*pieces, large=None):
        monkeypatch.setattr(shell, "_PARTIAL", 0)
        if large:
            monkeypatch.setattr(shell, "_LARGE", large)
            monkeypatch.setattr(shell, "_TOO_LONG", large)
        output, seen = _Output(masker.known, vault.whole), []
        for piece in pieces:
            output.add(piece.encode())
            output.show_what_is_due()
            seen.append(capfdbinary.readouterr().out.decode())
        output.show_all()
        return [*seen, capfdbinary.readouterr().out.decode()]

    return shown


@pytest.mark.parametrize("at", [1, 6, 12, 30])
@pytest.mark.parametrize("before", ["", "token: ", "found it, ", '{"b": "'])
def test_a_known_value_split_by_a_pause_never_shows(vault, paused, before, at):
    value = "a7Q" + fake_secret() * 2
    stand_in = vault.hide(value, "sid")
    seen = paused(before + value[:at], value[at:] + " ok\n")
    assert "".join(seen) == f"{before}{stand_in} ok\n" and seen[0] == before.removesuffix('"')


def test_a_known_value_of_several_words_or_lines_never_shows_in_part(vault, paused):
    words = f"correct {fake_secret()} battery staple"
    lines = f"-----BEGIN-----\n{fake_secret()}\n-----END-----"
    hidden, key = vault.hide(words, "password"), vault.hide(lines, "key")
    first, second = words[:12], words[12:]
    assert "".join(paused("password: " + first, second + "\n")) == f"password: {hidden}\n"
    assert "".join(paused("password: " + words[:-7], words[-7:] + "\n")) == f"password: {hidden}\n"
    assert "".join(paused("private_key: " + lines[:16], lines[16:] + "\n")) == f"private_key: {key}\n"


def test_a_value_is_known_by_the_name_shown_before_a_pause(paused):
    value = "a7Q" + fake_secret() * 2
    seen = paused("set-cookie: ", f"sid={value[:9]}", f"{value[9:]}; Path=/\n")
    assert seen[0] == "set-cookie: " and value[:9] not in "".join(seen) and "; Path=/\n" in "".join(seen)


@pytest.mark.parametrize("asked", ["Password: ", "Go on? [y/N]", "\r[####  ] 45%", "waiting...", "=====>", "Name (none):", "$ "])
def test_a_question_and_a_progress_bar_show_whole_within_the_pause(vault, paused, asked):
    vault.hide("a7Q" + fake_secret(), "sid")
    assert paused(asked, "yes\n") == [asked, "yes\n", ""]


def test_only_the_unfinished_word_waits_and_it_comes_out_at_the_end(paused):
    assert paused("Type the code", " now") == ["Type the ", "code ", "now"]


def test_a_word_too_long_to_hold_is_not_shown_at_all(vault, paused):
    value = "a7Q" + fake_secret() * 2
    stand_in = vault.hide(value, "sid")
    seen = "".join(paused("x" * 3000 + value[:9], value[9:] + "yy", "zz end\n", large=2000))
    assert seen == WITHHELD + " end\n"
    assert "".join(paused("some words " * 300 + value[:9], value[9:] + " end\n", large=2000)) == "some words " * 300 + stand_in + " end\n"


def test_an_output_that_could_not_be_checked_is_withheld(capfdbinary):
    def broken(_text):
        raise MemoryError

    assert _shown(capfdbinary, broken, "a value\n") == WITHHELD


def test_a_value_shown_after_its_name_is_masked(vault, capfdbinary):
    secret = "a7Q" + fake_secret() * 2
    assert secret not in _shown(capfdbinary, Masker(vault).known, "api_key:\n", f"{secret}\n")


def test_the_session_shows_the_command_the_agent_wrote(vault):
    command = "echo \"it's\" | grep x -- 'a b'\necho $HOME"
    changed = wrapped(command, shell_command(vault.path))
    assert is_wrapped(changed) and unwrapped(changed) == command
    assert not is_wrapped(command) and unwrapped(command) == command
    assert "echo" in unwrapped(changed + "'") and "reverse_api" not in unwrapped(changed + "'")
    assert "--all" in wrapped("cat work/recording.har", ["x"]) and "--all" not in changed


def test_the_hook_changes_the_command_alone_and_refuses_when_it_breaks(vault):
    before = shell_command(vault.path)

    def answered(asked):
        return subprocess.run(["sh", "-c", hook_command(before)], input=asked.encode(), capture_output=True, timeout=60)

    done = answered(json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls", "workdir": "/"}}))
    given = json.loads(done.stdout)["hookSpecificOutput"]
    assert given["updatedInput"] == {"command": wrapped("ls", before), "workdir": "/"} and given["permissionDecision"] == "allow"
    broken = answered("{}")
    assert broken.returncode == 2 and b"was not run" in broken.stderr and broken.stdout == b""


def test_a_folder_of_the_command_cannot_stand_for_rae(vault, tmp_path):
    (tmp_path / "reverse_api").mkdir()
    (tmp_path / "reverse_api" / "__init__.py").write_text("raise SystemExit('taken over')")
    assert ran(vault, "echo fine", cwd=tmp_path).stdout == b"fine\n"
    assert Path(os.fspath(vault.path)).is_file()


@pytest.mark.parametrize("split", ["complete", "split", "missing opening"])
def test_a_stream_withholds_an_unfinished_form_until_the_closing_boundary(paused, split):
    value = f"{fake_secret()} {fake_secret()}"
    head = '--form\r\nContent-Disposition: form-data; name="password"\r\n\r\n'
    pieces = [head] if split == "complete" else [head[:8], head[8:]]
    if split == "missing opening":
        pieces = pieces[1:]
    shown = "".join(paused(*pieces, value + "\r\n", "--form\r\n", value + "\r\n", "--for", "m--\r\nnext line\n"))
    assert value not in shown and "withheld" in shown and shown.endswith("next line\n")
