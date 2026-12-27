"""A file the model edits: each value goes back as it was written at that place."""

import json
import secrets
from urllib.parse import quote

import pytest

from reverse_api.checks.secrets import _parse_dotenv_line
from reverse_api.privacy.edited import put_back
from reverse_api.privacy.env_lines import statements
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import Vault


@pytest.fixture
def vault(app_dir):
    made = Vault.create()
    yield made
    made.destroy()


@pytest.fixture
def edit(vault):
    """Gives the file after an edit the model makes on what it sees of it."""
    mask = Masker(vault).known

    def edited(name, held, change):
        shown = mask(held)
        assert shown != held
        return put_back(vault, mask, name, held, change(shown))

    return edited


def token():
    return "a7" + secrets.token_hex(12) + "Q"


def values(text):
    return dict(filter(None, map(_parse_dotenv_line, statements(text))))


@pytest.mark.parametrize("quote", ["", '"', "'"])
@pytest.mark.parametrize("end", [" #1", "#1 b", " it's", ' "b"', "", '\n"x"'])
def test_an_env_file_is_written_so_that_it_reads_back(vault, edit, end, quote):
    value = token() + end
    stand_in = vault.hide(value, "password")
    held = "A=1\nPASSWORD=" + (f"'{value}'" if "'" not in end else f'"{value}"') + "\nB=2\n"
    text = edit(".env", held, lambda _: f"A=1\nPASSWORD={quote}{stand_in}{quote}\nB=3\n")
    assert values(text) == {"A": "1", "PASSWORD": value, "B": "3"} and text.endswith("\nB=3\n")


def test_a_comment_right_after_the_quote_stays_one(vault, edit):
    value = f"it's {token()} #1"
    stand_in = vault.hide(value, "password")
    text = edit(".env", f'PASSWORD="{value}"\n', lambda _: f"PASSWORD='{stand_in}'#login\n")
    assert values(text) == {"PASSWORD": value} and text.endswith("#login\n")


def test_a_line_left_as_it_is_keeps_the_form_only_node_reads(vault, edit):
    value = f"""it's "{token()}" #1"""
    vault.hide(value, "password")
    held = f"# mine\r\nPASSWORD=`{value}` # node\r\nB=2\r\n"
    assert edit(".env", held, lambda shown: shown.replace("B=2", "B=3")) == held.replace("B=2", "B=3")


def test_a_value_an_env_file_holds_encoded_stays_encoded(vault, edit):
    value = f"{token()}+/x=="
    vault.hide(value, "token")
    held = f"RAW_TOKEN={value}\nSITE_URL=https://a.example/?k={quote(value, safe='')}&l=en\n"
    changed = edit(".env", held, lambda shown: shown.replace("l=en", "l=fr").replace("RAW_TOKEN=", "export RAW_TOKEN="))
    assert changed == held.replace("l=en", "l=fr").replace("RAW_TOKEN=", "export RAW_TOKEN=")


def test_each_place_of_a_file_gets_what_stood_there(vault, edit):
    value = f"{token()}+/x=="
    vault.hide(value, "token")
    held = "\n".join(
        [
            f'TOKEN = "{value}"',
            f'URL = "https://a.example/?token={quote(value, safe="")}&l=en"',
            f"BODY = '{json.dumps({'t': value}).replace('/', chr(92) + '/')}'",
            f'AGAIN = "{value}"',
        ]
    )

    def change(shown):
        first, *rest, last = shown.replace("l=en", "l=fr").split("\n")
        return "\n".join(["# a client", *rest, "", first.replace("TOKEN", "KEY"), last])

    first, *rest, last = held.replace("l=en", "l=fr").split("\n")
    assert edit("client.py", held, change) == "\n".join(["# a client", *rest, "", first.replace("TOKEN", "KEY"), last])


def test_a_number_goes_back_without_the_quotes_its_stand_in_has(vault, edit):
    held = '{"pin": 48213377, "page": 1}'
    assert edit("state.json", held, lambda shown: shown.replace('"page": 1', '"page": 2')) == held.replace('"page": 1', '"page": 2')


def test_a_value_the_file_does_not_hold_stays_hidden(vault, edit):
    other = vault.hide(token(), "sid")
    held = f'Cookie: sid={token()}\n'
    assert edit("client.py", held, lambda shown: f"{shown}# {other}\n") == f"{held}# {other}\n"


def test_an_encoded_value_and_a_scheme_go_back_as_they_were(edit):
    held = f'url = "https://a.example/x?sig={token()}%3D%3D"\nheaders = {{"Authorization": "Bearer " + key}}\npage = 1\n'
    assert edit("client.py", held, lambda shown: shown.replace("page = 1", "page = 2")) == held.replace("page = 1", "page = 2")
