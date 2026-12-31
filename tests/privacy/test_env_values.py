"""What the filler writes in a client's .env is what the client reads, and nothing the agent wrote is lost."""

import asyncio
import errno
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from functools import cache
from types import SimpleNamespace
from urllib.parse import quote as urlquote

import pytest

from reverse_api.checks.secrets import _parse_dotenv_line
from reverse_api.engines.hiding import masked_answer
from reverse_api.privacy import env_lines
from reverse_api.privacy import vault as module
from reverse_api.privacy.env_lines import statements
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.run import RunPrivacy
from reverse_api.privacy.vault import MISREAD, NOT_KEPT, EnvFiller, Vault
from tests.fake_secrets import fake_secret

swaps = pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot swap two files at once")


@pytest.fixture
def vault(app_dir):
    made = Vault.create()
    yield made
    made.destroy()


def token():
    return "a7" + secrets.token_hex(12) + "Q"


VALUES = {
    "plain": lambda: token(),
    "a hash sign": lambda: f"cats {token()} #1",
    "a hash sign inside": lambda: f"{token()}#1",
    "spaces": lambda: f"three plain words {token()}",
    "an apostrophe": lambda: f"it's {token()} #2",
    "double quotes": lambda: f'"{token()}" #3',
    "a cookie in JSON": lambda: f'{{"a":"{token()}"}}',
    "a backslash": lambda: f"{token()}\\n#x",
    "a backslash at the end": lambda: f"{token()} \\",
    "a space at the end": lambda: f"{token()} ",
    "an equals sign": lambda: f"{token()}==",
    "a dollar": lambda: f"$HOME{token()}",
}


@pytest.fixture
def fill(vault, tmp_path):
    def filled(text):
        (tmp_path / ".env").write_bytes(text.encode())
        assert EnvFiller(vault, tmp_path / ".env").fill()
        return (tmp_path / ".env").read_bytes().decode()

    return filled


HARD = {
    "two lines": lambda: f"{token()}\nEVIL=1\r\n\tx",
    "both quotes": lambda: f"""it's "{token()}" \\ #1""",
    "backslash letters": lambda: f"""'\\n\\t\\\\" #{token()}""",
    "a line separator": lambda: f"{token()}\u2028x\x0by\x85z",
    "anything": lambda: token() + "".join(secrets.choice("ab \\'\"`#$=\n\r\t;nrt") for _ in range(12)),
}


@pytest.mark.parametrize("quote", ["", '"', "'"])
@pytest.mark.parametrize("kind", [*VALUES, *HARD, *["anything"] * 20])
def test_a_reopened_run_knows_the_value_as_it_is(vault, fill, tmp_path, kind, quote):
    value = {**VALUES, **HARD}[kind]()
    fill(f"A=1\nSITE_VALUE={quote}{vault.hide(value, 'pass')}{quote}\n")
    later = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "har" / "recording.har")
    try:
        assert later.vault.knows(value) and {what for _, what in EnvFiller(later.vault, tmp_path / ".env").stop()} <= {MISREAD}
    finally:
        later.close()


@pytest.mark.parametrize("quote", ["", '"', "'"])
@pytest.mark.parametrize("kind", VALUES)
def test_the_client_reads_back_the_value(vault, fill, tmp_path, kind, quote):
    value = VALUES[kind]()
    text = fill(f"A=1\nexport SITE_VALUE={quote}{vault.hide(value, 'pass')}{quote}\nB=two # note\n")
    lines = text.split("\n")
    assert len(lines) == 4 and lines[0] == "A=1" and lines[2] == "B=two # note"
    assert _parse_dotenv_line(lines[1]) == ("SITE_VALUE", value)
    if _node_with_parse_env():
        assert _read_by_node(tmp_path / ".env") == {"A": "1", "SITE_VALUE": value, "B": "two"}


NODE = "process.stdout.write(JSON.stringify(require('util').parseEnv(require('fs').readFileSync(process.argv[1], 'utf8'))))"
ON_LINES = {
    "a key": lambda: f"-----BEGIN-----\n{token()}\n-----END-----\n",
    "an apostrophe": lambda: f"it's\n{token()} #1",
    "JSON": lambda: f'{{\n  "a": "{token()}" # b\n}}',
    "a backslash": lambda: f"{token()}\\d\n#x",
    "a backslash and quotes": lambda: f'"{token()}\\d"\nEVIL=1',
}
NO_FORM = {
    "both quotes": lambda: f"""it's "{token()}" #1""",
    "a carriage return": lambda: f"{token()} z\r\nx",
    "a backslash at the end": lambda: f"{token()} #\\",
    "a variable": lambda: f"{token()}${{HOME}}",
}


@cache
def _node_with_parse_env():
    if not (node := shutil.which("node")):
        return None
    probe = subprocess.run([node, "-p", "typeof require('util').parseEnv"], capture_output=True, text=True, check=True, timeout=60)
    return node if probe.stdout.strip() == "function" else None


def _read_by_node(path):
    if not (node := _node_with_parse_env()):
        pytest.skip("this node has no parseEnv")
    done = subprocess.run([node, "-e", NODE, str(path)], capture_output=True, text=True, check=True, timeout=60)
    return json.loads(done.stdout)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("extra", ["+v", " a word"])
def test_a_tool_rewriting_an_env_keeps_each_spelling(tmp_path, reverse, extra):
    raw = fake_secret("a7Q") + extra
    lines = [f"ACME_TOKEN={raw}\n", f"ACME_ESCAPED={urlquote(raw)}\n"]
    original = "".join(reversed(lines) if reverse else lines)
    env = tmp_path / ".env"
    env.write_text(original)
    run = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "recording.har")
    try:
        shown = asyncio.run(masked_answer(run, "Read", {"file_path": str(env)}, original))
        assert raw not in shown and urlquote(raw) not in shown
        env.write_text(shown)
    finally:
        run.close()
    assert env.read_text() == original


def test_a_writer_can_pause_between_assignments(tmp_path, vault):
    env, value = tmp_path / ".env", fake_secret()
    filler = EnvFiller(vault, env)
    filler.start()
    try:
        with env.open("w") as writer:
            writer.write(f"ACME_TOKEN={vault.hide(value, 'sid')}\n")
            writer.flush()
            time.sleep(0.6)
            assert os.path.samestat(os.fstat(writer.fileno()), env.stat())
            writer.write("CITY=Paris\n")
    finally:
        filler.stop()
    assert env.read_text() == f"ACME_TOKEN={value}\nCITY=Paris\n"


def test_an_immediately_printed_credential_is_masked(tmp_path):
    env = tmp_path / ".env"
    run = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "recording.har")
    try:
        for _ in range(2):
            value = fake_secret("a7Q")
            env.write_text(f"ACME_TOKEN={value}\n")
            os.utime(env, (1000, 1000))
            shown = asyncio.run(masked_answer(run, "Bash", {"command": "make"}, {"stdout": value}))
            assert value not in str(shown) and run.vault.fill(shown["stdout"]) == value
    finally:
        run.close()


@pytest.mark.parametrize("quote", ["", '"', "'"])
@pytest.mark.parametrize("kind", ON_LINES)
def test_a_value_on_lines_is_read_back_by_node_and_rae(vault, fill, tmp_path, kind, quote):
    value = ON_LINES[kind]()
    text = fill(f"A=1\nSITE_VALUE={quote}{vault.hide(value, 'pass')}{quote}\nB=two\n")
    assert [_parse_dotenv_line(line) for line in statements(text)] == [("A", "1"), ("SITE_VALUE", value), ("B", "two")]
    assert EnvFiller(vault, tmp_path / ".env").stop() == []
    assert _read_by_node(tmp_path / ".env") == {"A": "1", "SITE_VALUE": value, "B": "two"}


@pytest.mark.parametrize("kind", NO_FORM)
def test_a_value_no_form_carries_to_every_reader_is_listed(vault, tmp_path, kind):
    value, env = NO_FORM[kind](), tmp_path / ".env"
    env.write_text(f"A=1\nSITE_VALUE={vault.hide(value, 'pass')}\n")
    assert EnvFiller(vault, env).stop() == [(env, MISREAD)]
    assert _parse_dotenv_line(statements(env.read_text())[1]) == ("SITE_VALUE", value)


def test_node_reads_back_whatever_is_not_listed(vault, tmp_path):
    env, values = tmp_path / ".env", {}
    for number in range(300):
        extra = "".join(secrets.choice("ab \\'\"`#$=\n\r\t;n{") for _ in range(number % 9))
        at = secrets.randbelow(len(extra) + 1)
        values[f"V{number}"] = extra[:at] + token() + extra[at:]
    listed = set()
    for name, value in values.items():
        env.write_text(f"{name}={vault.hide(value, name)}\n")
        if EnvFiller(vault, env).stop():
            listed.add(name)
    kept = {name: value for name, value in values.items() if name not in listed}
    assert len(kept) > 100
    env.write_text("".join(f"{name}={vault.hide(value, name)}\n" for name, value in kept.items()))
    assert EnvFiller(vault, env).stop() == [] and _read_by_node(env) == kept


def test_a_value_on_two_lines_stays_one_value(vault, fill):
    text = fill(f"KEY={vault.hide('first line of it' + chr(10) + 'EVIL=1', 'key')}\n")
    assert text == 'KEY="first line of it\\nEVIL=1"\n'


def test_the_quotes_the_agent_wrote_stay(vault, fill):
    value = token()
    assert fill(f'A="{vault.hide(value, "sid")}"\r\n') == f'A="{value}"\r\n'
    assert fill(f"A='{vault.hide(value, 'sid')}'  # the session\n") == f"A='{value}'  # the session\n"
    assert fill(f"A={vault.hide(value, 'sid')}\n") == f"A={value}\n"


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("value", ["it's hot #1", 'say "x" now', "it's 1", "plain1 #2", "a'b\nc"])
def test_a_comment_right_after_the_quote_stays_one(vault, fill, tmp_path, quote, value):
    text = fill(f"A=1\nPASSWORD={quote}{vault.hide(value, 'password')}{quote}#login\nB=2\n")
    assert text.count("#login\n") == 1 and _parse_dotenv_line(statements(text)[1]) == ("PASSWORD", value)
    assert _read_by_node(tmp_path / ".env") == {"A": "1", "PASSWORD": value, "B": "2"}


def test_a_cookie_header_made_of_two_values(vault, fill):
    one, two = token(), f"{token()}#x"
    text = fill(f"COOKIE=sid={vault.hide(one, 'sid')}; b={vault.hide(two, 'b')}\n")
    assert text == f"COOKIE='sid={one}; b={two}'\n"


def test_what_the_agent_adds_meanwhile_is_not_lost(vault, tmp_path, monkeypatch):
    env, value = tmp_path / ".env", token()
    env.write_text(f"A={vault.hide(value, 'sid')}\n")
    real, filler = vault.fill, EnvFiller(vault, env)

    def slow(text):
        if "EXTRA" not in env.read_text():
            env.write_text(env.read_text() + "EXTRA=live\n")
        return real(text)

    monkeypatch.setattr(vault, "fill", slow)
    assert not filler.fill()
    assert filler.stop() == [] and env.read_text() == f"A={value}\nEXTRA=live\n"


def test_a_replacement_with_the_same_contents_is_checked_again(vault, tmp_path, monkeypatch):
    env, other = tmp_path / ".env", tmp_path / "other"
    text = f"A={vault.hide(fake_secret(), 'sid')}\n"
    env.write_text(text)
    other.write_text(text)
    real = vault.fill

    def replace(value):
        other.replace(env)
        return real(value)

    monkeypatch.setattr(vault, "fill", replace)
    assert not EnvFiller(vault, env).fill() and env.read_text() == text


def test_an_unresolved_value_in_a_wide_env_is_reported(vault, tmp_path):
    env = tmp_path / ".env"
    lost = "hidden_sid_" + fake_secret("")[:10]
    env.write_bytes(f"A={lost}\n".encode("utf-16"))
    assert EnvFiller(vault, env).stop() == [(env, lost)]


def test_an_earlier_stand_in_works_under_the_name_it_had(vault, fill):
    value = token()
    earlier = Vault.create()
    shown = earlier.hide(value, "sid")
    earlier.destroy()
    assert vault.hide(value, "SITE_SID") != shown
    assert fill(f"A={shown}\n") == f"A={value}\n"


def test_past_the_most_it_holds_a_value_has_no_stand_in(vault, monkeypatch):
    monkeypatch.setattr(module, "_MAX_VALUES", 1)
    kept, value = vault.hide(token(), "a"), token()
    assert vault.fill(kept) != kept
    assert vault.hide(value, "b") == NOT_KEPT == vault.hide(NOT_KEPT, "b")


def test_the_stand_ins_left_in_the_client_are_listed(vault, tmp_path):
    known, lost = vault.hide(token(), "sid"), "hidden_" + "old_" + secrets.token_hex(5)
    (tmp_path / ".env").write_text(f"A={known}\n# {lost}\nB={lost}\n")
    (tmp_path / "client.py").write_text(f"SID = '{known}'\n")
    assert EnvFiller(vault, tmp_path / ".env").stop() == [(tmp_path / ".env", lost), (tmp_path / "client.py", known)]


def test_a_value_that_was_not_kept_is_listed(vault, tmp_path):
    (tmp_path / ".env").write_text(f"A={NOT_KEPT}\n")
    (tmp_path / "client.py").write_text(f"SID = '{NOT_KEPT}'\n")
    assert EnvFiller(vault, tmp_path / ".env").stop() == [(tmp_path / ".env", NOT_KEPT), (tmp_path / "client.py", NOT_KEPT)]


def test_a_value_with_a_variable_in_it_is_listed(vault, tmp_path):
    value = f"{token()}${{HOME}}"
    (tmp_path / ".env").write_text(f"A={vault.hide(value, 'pass')}\nB=${{A}}/x\n")
    assert EnvFiller(vault, tmp_path / ".env").stop() == [(tmp_path / ".env", MISREAD)]
    (tmp_path / ".env").write_text("B=${A}/x\n")
    assert EnvFiller(vault, tmp_path / ".env").stop() == []


def test_the_file_is_filled_for_good_once(vault, tmp_path):
    env, stand_in = tmp_path / ".env", vault.hide(token(), "sid")
    env.write_text("A=1\n")
    filler = EnvFiller(vault, env)
    filler.start()
    assert filler.stop() == []
    env.write_text(f"A={stand_in}\n")
    assert filler.stop() == [] and filler.fill() and env.read_text() == f"A={stand_in}\n"


@pytest.mark.parametrize("refusal, finished", [(None, True), (errno.EAGAIN, False), (errno.EINVAL, True), (errno.EACCES, True)])
def test_a_folder_without_leases_does_not_keep_the_env_file_from_being_filled(tmp_path, monkeypatch, refusal, finished):
    def fcntl(file, command, argument):
        if refusal and command == "lease":
            raise OSError(refusal, "refused")

    fake = SimpleNamespace(fcntl=fcntl, F_SETOWN="owner", F_SETLEASE="lease", F_RDLCK=0)
    monkeypatch.setitem(sys.modules, "fcntl", fake)
    monkeypatch.setattr(env_lines.sys, "platform", "linux")
    env = tmp_path / ".env"
    env.write_text("SITE=example\n", encoding="utf-8")

    assert env_lines.writer_finished(env) is finished


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize("assignment", ["ACME_AUTH=Bearer {}", "ACME_COOKIE=version={}; lang=en"])
def test_composite_values_and_their_parts_are_known_at_once(tmp_path, before, assignment):
    value = fake_secret("").translate(str.maketrans("0123456789", "ghijklmnop")) * 2
    env, text = tmp_path / ".env", assignment.format(value)
    if before:
        env.write_text(text)
    run = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "recording.har")
    try:
        if not before:
            env.write_text(text)
        shown = run.redact(f"{text}\n[{value}]")
        assert value not in shown and run.vault.fill(shown) == f"{text}\n[{value}]"
        assert run.vault.knows(text.partition("=")[2]) and run.vault.knows(value)
    finally:
        run.close()


def test_quoted_names_and_escaped_apostrophes_are_read_whole(tmp_path, vault):
    value = fake_secret("a7Q") + "'s " + fake_secret()
    raw = value.replace("'", "\\'")
    line = f"export 'ACME_PASSWORD'='{raw}' # mine"
    assert _parse_dotenv_line(line) == ("ACME_PASSWORD", value)
    vault.refresh(line.encode())
    assert vault.knows(value)
    for spelling in (value, raw):
        assert value.split()[-1] not in Masker(vault).known(f"read {spelling}")


def test_the_file_is_filled_where_two_files_cannot_be_swapped(tmp_path, vault, monkeypatch):
    env, value = tmp_path / ".env", fake_secret()
    env.write_text(f"ACME_TOKEN={vault.hide(value, 'sid')}\n")
    monkeypatch.setattr(env_lines, "swapped", lambda one, other: False)
    assert EnvFiller(vault, env).stop() == []
    assert env.read_text() == f"ACME_TOKEN={value}\n" and list(tmp_path.iterdir()) == [env]


def test_an_embedded_encoded_value_keeps_its_spelling(tmp_path):
    raw = fake_secret("a7Q") + "+v"
    original = f"ACME_TOKEN={raw}\nACME_LINK = https://a.example/?q={urlquote(raw)}&lang=en\n"
    env = tmp_path / ".env"
    env.write_text(original)
    run = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "recording.har")
    try:
        shown = run.redact(original)
        assert raw not in shown and urlquote(raw) not in shown
        env.write_text(shown.replace("lang=en", "lang=fr"))
    finally:
        run.close()
    assert env.read_text() == original.replace("lang=en", "lang=fr")


@swaps
def test_a_writer_immediately_before_replace_keeps_its_assignment(tmp_path, vault, monkeypatch):
    env, value = tmp_path / ".env", fake_secret()
    env.write_text(f"ACME_TOKEN={vault.hide(value, 'sid')}\n")
    swap = env_lines.swapped

    def competing(source, target):
        monkeypatch.setattr(env_lines, "swapped", swap)
        with env.open("a") as writer:
            writer.write("EXTRA=live\n")
        return swap(source, target)

    monkeypatch.setattr(env_lines, "swapped", competing)
    assert EnvFiller(vault, env).stop() == []
    assert env.read_text() == f"ACME_TOKEN={value}\nEXTRA=live\n"


@swaps
def test_a_writer_can_replace_the_whole_file_at_the_last_instant(tmp_path, vault, monkeypatch):
    env, value = tmp_path / ".env", fake_secret()
    hidden = vault.hide(value, "sid")
    env.write_text(f"A={hidden}\nOLD=1\n")
    replacement = tmp_path / "other"
    replacement.write_text(f"B={hidden}\nNEW=1\n")
    swap = env_lines.swapped

    def competing(source, target):
        if replacement.exists():
            replacement.replace(target)
        return swap(source, target)

    monkeypatch.setattr(env_lines, "swapped", competing)
    assert EnvFiller(vault, env).stop() == []
    assert env.read_text() == f"B={value}\nNEW=1\n" and list(tmp_path.iterdir()) == [env]


@swaps
def test_a_save_during_restore_is_kept_and_reported(tmp_path, vault, monkeypatch, capsys):
    env = tmp_path / ".env"
    env.write_text(f"A={vault.hide(fake_secret(), 'sid')}\n")
    writes, swap = iter(["FIRST=1\n", "SECOND=2\n"]), env_lines.swapped

    def competing(source, target):
        target.write_text(next(writes))
        return swap(source, target)

    monkeypatch.setattr(env_lines, "swapped", competing)
    assert not EnvFiller(vault, env).fill()
    (backup,) = (p for p in tmp_path.iterdir() if p != env)
    assert env.read_text() == "FIRST=1\n" and backup.read_text() == "SECOND=2\n"
    assert str(backup) in capsys.readouterr().err


@pytest.mark.parametrize("example", [".env.example", ".env.sample", ".env.template"])
def test_only_active_files_with_embedded_stand_ins_fail(vault, tmp_path, example):
    lost = "hidden_sid_" + fake_secret("")[:10]
    env = tmp_path / ".env"
    (tmp_path / example).write_text(f"TOKEN={lost}\n")
    env.write_text("CITY=Paris\n")
    assert EnvFiller(vault, env).stop() == []
    env.write_text(f"TOKEN={lost}abc\n")
    assert EnvFiller(vault, env).stop() == [(env, lost)]
    known = vault.hide(fake_secret(), "sid")
    env.write_text(f"TOKEN={known}abc\n")
    assert EnvFiller(vault, env).stop() == [(env, known)]
