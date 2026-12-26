"""What the filler writes in a client's .env is what the client reads, and nothing the agent wrote is lost."""

import json
import secrets
import shutil
import subprocess

import pytest

from reverse_api.checks.secrets import _parse_dotenv_line
from reverse_api.privacy import vault as module
from reverse_api.privacy.env_lines import statements
from reverse_api.privacy.run import RunPrivacy
from reverse_api.privacy.vault import MISREAD, NOT_KEPT, EnvFiller, Vault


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
    if node := shutil.which("node"):
        script = "process.stdout.write(JSON.stringify(require('util').parseEnv(require('fs').readFileSync(process.argv[1], 'utf8'))))"
        done = subprocess.run([node, "-e", script, str(tmp_path / ".env")], capture_output=True, text=True, timeout=60)
        if done.returncode == 0:
            assert json.loads(done.stdout) == {"A": "1", "SITE_VALUE": value, "B": "two"}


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


def _read_by_node(path):
    if not (node := shutil.which("node")):
        pytest.skip("no node here")
    done = subprocess.run([node, "-e", NODE, str(path)], capture_output=True, text=True, timeout=60)
    if done.returncode:
        pytest.skip("this node has no parseEnv")
    return json.loads(done.stdout)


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
