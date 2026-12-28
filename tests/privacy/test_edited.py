"""A file the model edits: each value goes back as it was written at that place."""

import json
import secrets
from urllib.parse import parse_qs, quote

import pytest

from reverse_api.checks.secrets import _parse_dotenv_line
from reverse_api.privacy.edited import put_back
from reverse_api.privacy.env_lines import filled, statements
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import Vault
from tests.fake_secrets import fake_secret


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


JSON, IN_A_URL = (lambda value: json.dumps(value)[1:-1]), (lambda value: quote(value, safe=""))
NEW_LINES = {
    "a whole value": ("{}", str),
    "a header": ("Bearer {}", str),
    "JSON": ("""'{{"user":"ada","password":"{}"}}'""", JSON),
    "a part of JSON": ("""'{{"proxy":{{"userpwd":"ada:{}"}},"retries":[1]}}'""", JSON),
    "a query": ("https://site.example/s?q={}&page=1", IN_A_URL),
    "a query without a site": ("/s?q={}", IN_A_URL),
    "a form": ("q={}&page=1", IN_A_URL),
    "a form of one field": ("q={}", IN_A_URL),
    "a cookie": ("sid={}; theme=dark", str),
    "a path of a site": ("https://site.example/of/{}/all", IN_A_URL),
}


@pytest.mark.parametrize("line", NEW_LINES)
@pytest.mark.parametrize("first", ["raw", "in a URL"])
@pytest.mark.parametrize("value", ["ada+dev{}", 'River"{}', "{}/tP5+uQ=="])
def test_a_new_value_is_written_as_its_place_takes_it(app_dir, tmp_path, line, first, value):
    value, (text, spelled) = value.format(fake_secret()), NEW_LINES[line]
    held = [f"RAW='{value}'\n", f"LINK=https://site.example/of/{quote(value, safe='')}?all=1\n"]
    held = "".join(held if first == "raw" else held[::-1]) if line != "a form of one field" else held[1]  # which may be a cookie
    vault = opened(tmp_path, held + "NEW=/s\n")
    assert filled(f"{held}NEW={text.format(vault.hide(value, 'token'))}\n", vault) == f"{held}NEW={text.format(spelled(value))}\n"


@pytest.mark.parametrize("path", ["./sessions/{}/cookies.json", "sessions/{}.json", "/home/ada/{}/cookies.json", "./R&D/{}/cookies.json"])
def test_a_file_named_after_an_address_keeps_its_name(app_dir, tmp_path, path):
    email = f"ada+{fake_secret()}@site.example"
    for link in ("https://site.example/?email=", "https://site.example/of/"):
        held = f"LINK={link}{quote(email, safe='')}\n"
        vault = opened(tmp_path, held)
        assert filled(f"{held}FILE={path.format(vault.hide(email, 'email'))}\n", vault) == f"{held}FILE={path.format(email)}\n"


@pytest.mark.parametrize("path", ["v1/files/{}", "/v1/files/{}", "{}/download"])
def test_a_token_in_a_path_does_not_cut_it(app_dir, tmp_path, path):
    token = f"{fake_secret()}/tP5+uQ=="
    held = f"TOKEN={token}\nLINK=https://site.example/share?token={quote(token, safe='')}\n"
    vault = opened(tmp_path, held)
    assert filled(f"{held}FILE={path.format(vault.hide(token, 'token'))}\n", vault) == f"{held}FILE={path.format(quote(token, safe=''))}\n"


def test_a_value_its_line_already_held_keeps_its_spelling(app_dir, tmp_path):
    email = f"ada+{fake_secret()}@site.example"
    held = f"EMAIL={email}\nPROFILE=https://site.example/of/{quote(email, safe='')}\n"
    vault = opened(tmp_path, held)
    changed = f"EMAIL={email}\nPROFILE=https://site.example/of?email="
    assert filled(f"{changed}{vault.hide(email, 'email')}\n", vault) == f"{changed}{quote(email, safe='')}\n"


def test_an_edit_beside_it_leaves_an_escaped_value(app_dir, tmp_path):
    email = "ada+dev@site.example"
    held = f"EMAIL={quote(email)}\nREGION=us\n"
    vault = opened(tmp_path, held)
    vault.hide(email, "user")
    shown = Masker(vault).known(held)
    assert quote(email) not in shown and filled(shown.replace("=us", "=eu"), vault) == held.replace("=us", "=eu")


HELD_LINES = {
    "a raw query": ("https://site.example/s?q={}", str),
    "an address in an address": ("https://site.example/in?next=%2Fprofile%3Femail%3D{}&page=1", lambda value: IN_A_URL(IN_A_URL(value))),
    "JSON on several lines": ("""'\n{{\n  "userpwd": "ada:{}",\n  "n": 1\n}}\n'""", JSON),
    "an address in JSON": ("""'{{"next":"https://site.example/s?q={}"}}'""", IN_A_URL),
}


@pytest.mark.parametrize("line", HELD_LINES)
@pytest.mark.parametrize("value", ["ada+dev{}@site.example", 'River"{}', "{}/tP5+uQ=="])
def test_a_line_copied_or_renamed_keeps_its_spelling(app_dir, tmp_path, line, value):
    value, (text, spelled) = value.format(fake_secret()), HELD_LINES[line]
    first = f"FIRST={text.format(spelled(value))}\n"
    held = f"{first}LINK=https://site.example/of/{quote(value, safe='')}\nRAW='{value}'\n"
    vault = opened(tmp_path, held)
    vault.hide(value, "token")
    shown = Masker(vault).known(held)
    copied = shown + shown.split("LINK=")[0].replace("FIRST", "SECOND")
    assert filled(copied, vault) == held + first.replace("FIRST", "SECOND")
    assert filled(shown.replace("FIRST", "SECOND"), vault) == held.replace("FIRST", "SECOND")


def test_an_address_added_beside_a_value_is_escaped(app_dir, tmp_path):
    email = "ada+dev@site.example"
    link = "https://site.example/profile?email="
    held = f"LINK={link}{quote(email)}\nA='{json.dumps({'email': email})}'\n"
    vault = opened(tmp_path, held)
    hidden = vault.hide(email, "email", login=True)
    shown = Masker(vault).known(held)
    assert f'{{"email": "{hidden}"}}' in shown
    text = filled(shown.replace('"}', f'", "next": "{link}{hidden}"}}'), vault)
    assert json.loads(text.split("A=")[1].strip()[1:-1]) == {"email": email, "next": link + quote(email)}


def test_a_number_in_a_renamed_setting_stays_one(app_dir, tmp_path):
    held = """AUTH='{"pin": 482133, "user": "ada"}'\n"""
    vault = opened(tmp_path, held)
    vault.hide("482133", "pin")
    shown = Masker(vault).known(held)
    assert "482133" not in shown and filled(shown.replace("AUTH", "LOGIN"), vault) == held.replace("AUTH", "LOGIN")


def test_a_renamed_setting_is_told_from_one_that_starts_alike(app_dir, tmp_path):
    held = """AUTH='{"pin": 482133, "user": "ada"}'\nCHECK='{"pin": "482133", "method": "sms"}'\n"""
    vault = opened(tmp_path, held)
    vault.hide("482133", "pin")
    shown = Masker(vault).known(held)
    assert filled(shown.replace("CHECK", "CONFIRM"), vault) == held.replace("CHECK", "CONFIRM")


@pytest.mark.parametrize("field, spelled", [("body", quote), ("Cookie", str)])
def test_one_field_in_json_is_a_form_unless_it_is_a_cookie(app_dir, tmp_path, field, spelled):
    email = "ada+dev@site.example"
    held = f"LINK=https://site.example/profile?email={quote(email)}\n"
    vault = opened(tmp_path, held)
    text = f"{held}A='{json.dumps({field: 'email=' + vault.hide(email, 'user')})}'\n"
    assert filled(text, vault) == f"{held}A='{json.dumps({field: 'email=' + spelled(email)})}'\n"


@pytest.mark.parametrize("added", ["/api/v1", "?page=2", "&page=2"])
def test_an_address_that_gets_a_path_stays_one(app_dir, tmp_path, added):
    base = "https://app.site.test"
    held = f"BASE_URL={base}\nLOGIN_URL=https://id.site.test/authorize?redirect_uri={quote(base + '/callback', safe='')}\n"
    vault = opened(tmp_path, held)
    text = f"BASE_URL={vault.hide(base, 'base_url')}{added}\n{held.splitlines(keepends=True)[1]}"
    assert filled(text, vault) == held.replace(f"{base}\n", f"{base}{added}\n")


def test_a_new_form_spells_an_address_as_the_file_does(app_dir, tmp_path):
    email = "mira+sales42@site.test"
    held = f"EMAIL={email}\nPROFILE_URL=https://app.site.test/profile?email={quote(email, safe='')}\n"
    vault = opened(tmp_path, held)
    text = f"{Masker(vault).known(held)}FORM_BODY=email={vault.hide(email, 'email', login=True)}\n"
    assert parse_qs(filled(text, vault).split("FORM_BODY=")[1].strip()) == {"email": [email]}


def test_a_number_in_reformatted_json_stays_one(app_dir, tmp_path):
    held = """LOGIN_JSON = '{"pin": 472813, "user": "mira"}'\n"""
    vault = opened(tmp_path, held)
    vault.hide("472813", "pin")
    shown = Masker(vault).known(held)
    assert "472813" not in shown and filled(shown.replace(": ", ":").replace(", ", ","), vault) == held.replace(": ", ":").replace(", ", ",")


def opened(folder, held):
    (folder / ".env").write_text(held)
    vault = Vault.create(folder / ".env")
    vault.refresh()
    return vault
