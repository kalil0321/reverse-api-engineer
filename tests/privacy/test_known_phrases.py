"""A known password of several words is hidden wherever it stands."""

import asyncio
import json
import locale
import secrets

import pytest

from reverse_api.engines.hiding import masked_answer
from reverse_api.privacy import shell
from reverse_api.privacy.capture import masked_file
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.run import RunPrivacy
from reverse_api.privacy.shell import _Output
from reverse_api.privacy.shield import Shield
from reverse_api.privacy.vault import STAND_IN_RE, EnvFiller, Vault
from tests.fake_secrets import fake_secret

A_DATE = "2026-12-25T10:00:00Z"


def word():
    return "".join(secrets.choice("bcdfgklmnprst") + secrets.choice("aeiou") for _ in range(3))


PHRASES = {
    "words, a number and a sign": lambda: f"{word().title()} {word()} {secrets.randbelow(90) + 10}!",
    "a bracket first": lambda: f"[{word().title()}] {word().title()} {secrets.randbelow(90) + 10}",
    "a sign, short": lambda: f"{word()} & {word()}",
    "words alone": lambda: " ".join(word() for _ in range(3)),
    "quotes": lambda: f"""it's "{word()}" & {word()} é""",
    "what ends a cookie": lambda: f"{word()}; {word()}={word()}, 7",
    "two lines": lambda: f"{word()} {word()}\n{word()} 12",
}
PLACES = {
    "after words": lambda value: f"Loaded value: {value}\n",
    "alone": lambda value: value,
    "a field": lambda value: json.dumps({"password": value, "page": 2}),
    "a field of another name": lambda value: json.dumps({"title": value}),
    "a dict of Python": lambda value: repr({"password": value}),
    "a field in a text": lambda value: json.dumps({"body": json.dumps({"pwd": value})}),
    "a cookie": lambda value: f"Cookie: a={value}; b=2",
    "inside a word": lambda value: f"x{value}y",
}


@pytest.fixture
def run(app_dir, tmp_path):
    def opened(value, name="SITE_PASSWORD"):
        vault = Vault.create()
        (tmp_path / "scripts").mkdir()
        env = tmp_path / "scripts" / ".env"
        env.write_text(f"{name}={vault.hide(value, 'x')}\n")
        assert EnvFiller(vault, env).fill()
        vault.destroy()
        made.append(RunPrivacy(tmp_path / "scripts", tmp_path / "work", tmp_path / "har" / "recording.har"))
        assert made[0].vault.knows(value)
        return made[0]

    made = []
    yield opened
    made[0].close()


def gone(value, shown):
    parts = [value, *value.split()]
    return not any(len(part) > 4 and part in shown for part in parts)


@pytest.mark.parametrize("place", PLACES)
@pytest.mark.parametrize("kind", PHRASES)
def test_a_known_phrase_is_hidden_wherever_it_stands(run, tmp_path, capfdbinary, monkeypatch, kind, place):
    value = PHRASES[kind]()
    hidden, text = run(value), PLACES[place](value)
    masker = hidden.masker
    shown = [masker.known(text), masker.text(text), json.dumps(masker.json({"items": [text]}))]
    shown.append(asyncio.run(masked_answer(hidden, "Bash", {"command": "make"}, {"stdout": text}))["stdout"])
    log, copy = tmp_path / "log.jsonl", tmp_path / "copy.jsonl"
    log.write_text(json.dumps({"type": "tool_result", "content": {"output": text}}) + "\n")
    masked_file(log, copy, masker)
    shown.append(copy.read_text())
    answer = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": text}]}}
    shown.append(json.dumps(Shield(Masker(Vault.open(hidden.vault.path)), None).answered(answer)))
    monkeypatch.setattr(shell, "_PARTIAL", 0)
    for at in (0, len(text) // 2, text.index(text.strip()[0]) + len(text) - 3):
        output = _Output(masker.known, hidden.vault.whole)
        for piece in (text[:at], text[at:]):
            output.add(piece.encode())
            output.show_what_is_due()
        output.show_all()
        shown.append(capfdbinary.readouterr().out.decode())
    assert all("hidden_site_password_" in one for one in shown) and [at for at, one in enumerate(shown) if not gone(value, one)] == []


@pytest.mark.parametrize("value", ["new york", "two words", "a b 12"])
def test_a_short_or_plain_phrase_stays_away_from_a_credentials_name(run, value):
    masker = run("sunshine").masker
    masker.vault.hide(value, "password")  # seen on the site, and in no .env
    assert masker.known(f"see {value} here") == f"see {value} here"
    assert value not in masker.known(f"password: {value}") and value not in masker.known(f"SITE_PASSWORD={value}")


@pytest.mark.parametrize("value", ["Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605.1", "New York, United States"])
def test_a_setting_of_several_words_stays_in_what_the_site_shows(run, value):
    masker = run(value, "SITE_LOCALE").masker
    assert masker.text(f"see {value} here") == masker.known(f"see {value} here") == f"see {value} here"
    masker.vault.hide(value, "password")
    assert value not in masker.known(f"see {value} here")


@pytest.mark.parametrize("value", ["(digit 7)", "<River> 7"])
def test_a_known_password_in_a_quoted_field_is_hidden_whatever_it_looks_like(run, value):
    assert value not in run(value).masker.known(json.dumps({"password": value}))


def test_a_password_that_starts_with_a_date_is_hidden(run):
    value = f"2026-12-25 {word().title()} {word()} 34!"
    assert value not in run(value).masker.known(f"Loaded value: {value}")


def test_a_saved_date_stays_in_what_the_site_shows(run):
    masker = run("2026-12-25 10:30:00", "SITE_TOKEN_DATE").masker
    assert masker.known("posted 2026-12-25 10:30:00") == "posted 2026-12-25 10:30:00"


@pytest.mark.parametrize("make", [lambda: f"{word().title()}{secrets.randbelow(90) + 10}!", lambda: f"{word()}{secrets.randbelow(900) + 100}"])
@pytest.mark.parametrize("place", ["{}", "Loaded value: {}", "['{}']", "user:{}@host"])
def test_a_known_password_of_one_word_is_hidden_wherever_it_stands(run, make, place):
    value = make()
    masker = run(value).masker
    assert value not in masker.known(place.format(value)) and value not in masker.text(place.format(value))


ODD = {
    "a word and a sign": lambda: f"{word().title()}!",
    "the word itself": lambda: f"Passw0rd{secrets.randbelow(9)}!",
    "like a variable": lambda: f"${word().title()}42",
    "like a name in a program": lambda: f"{word()}_{word()}",
    "like a call": lambda: f"{word()}(1)",
    "like a path": lambda: f"/{word()}/{word()}",
    "digits": lambda: str(10_000_000 + secrets.randbelow(80_000_000)),
    "digits and a sign": lambda: f"{10_000_000 + secrets.randbelow(80_000_000)}!",
    "two words in one": lambda: word().title() + word().title(),
    "two short words": lambda: f"{word()[:4].title()} {word()[:3].title()}!",
    "two words": lambda: f"{word().title()} {word().title()}",
    "a word and a year": lambda: f"{word().title()} 24",
    "a date": lambda: f"19{secrets.randbelow(90) + 10}-05-12",
    "six signs": lambda: f"{word()[:5]}1",
}


@pytest.mark.parametrize("name", ["SITE_PASSWORD", "SITE_PASS", "SHOP_PWD", "sitePassword"])
@pytest.mark.parametrize("kind", ODD)
def test_a_saved_password_is_hidden_alone_whatever_it_looks_like(run, kind, name):
    value = ODD[kind]()
    masker = run(value, name).masker
    assert [text for text in (value, f"Loaded value: {value}", f"{name}={value}") if value in masker.known(text)] == []


def test_a_password_is_hidden_alone_as_soon_as_the_env_file_holds_it(app_dir, tmp_path):
    for made in ODD.values():
        vault, value, env = Vault.create(), made(), tmp_path / ".env"
        env.write_text(f"SITE_PASSWORD={vault.hide(value, 'body')}\n")
        assert EnvFiller(vault, env).fill() and value in env.read_text().replace("\\", "")
        assert value not in Masker(Vault.open(vault.path)).known(value)
        vault.destroy()


def test_digits_in_a_longer_number_stay(run):
    value = str(10_000_000 + secrets.randbelow(80_000_000))
    masker = run(value).masker
    assert masker.known(f"id 9{value}3") == f"id 9{value}3"
    for shown in (masker.known, masker.text):
        assert json.loads(shown(f'{{"a": 1, "said": {value}, "all": [1, {value}]}}'))["all"][1].startswith("hidden_")
        assert json.loads(shown(f"[1, {value}, 9{value}]"))[2] == int(f"9{value}")


def test_a_number_said_of_a_password_stays_elsewhere(run):
    masker = run("sunshine").masker
    for shown in (masker.known, masker.text):
        shown('{"passwordResetTimeoutMs": 86400000, "passwordChangedAt": 1766650000}')
        assert shown("const DAY_MS = 86400000;") == "const DAY_MS = 86400000;"
        assert shown("[1000, 86400000, 1766650000]") == "[1000, 86400000, 1766650000]"


@pytest.mark.parametrize("quotes", ["", '"', "'", "`"])
def test_a_password_the_user_writes_during_a_run_is_hidden_alone(app_dir, tmp_path, quotes):
    vault, env = Vault.create(), tmp_path / ".env"
    filler, value, token = EnvFiller(vault, env), f"{word().title()} {word()[:3]}7!", fake_secret("k7Q")
    env.write_text("SITE_URL=https://a.example\n")
    assert filler.fill()
    env.write_text(f"SITE_URL=https://a.example\nSITE_MODE=headless-9\nSITE_API_KEY={token}\nSITE_PASSWORD={quotes}{value}{quotes}\n")
    before = env.read_bytes()
    assert filler.fill() and env.read_bytes() == before
    shown = Masker(Vault.open(vault.path)).known(f"{value} then {token} on https://a.example in headless-9")
    assert value not in shown and token not in shown and shown.endswith(" on https://a.example in headless-9")


ROUND, SHOUTED = f"{secrets.randbelow(90_000) + 10_000}000", f"{word().title()}!"
DIGITS, CODE = str(secrets.randbelow(80_000_000) + 10_000_000), str(secrets.randbelow(800_000) + 100_000)
DOTTED, SLASHED = f"{word().title()}...7!", f"/{word().title()}42"
WRITTEN_DURING_A_RUN = [
    ("SITE_PASSWORD", '"Wish You Were Here"', "Wish You Were Here"),
    ("SITE_PASSWORD", '"Mind Your Step 42!"', "Mind Your Step 42!"),
    ("SITE_PASSWORD", '"Mind Your Step"', "Mind Your Step"),
    ("SITE_PASSWORD_2", "Sunrise!", "Sunrise!"),
    ("PASSWORD_ADMIN", DIGITS, DIGITS),
    *((name, ROUND, ROUND) for name in ("SITE_PASSWORD", "SITE_PASSWORD_2", "PASSWORD_ADMIN", "PASSWORD_ACCOUNT", "PASSWORD_DAVID")),
    *((name, SHOUTED, SHOUTED) for name in ("SITE_PASS_2", "SITE_PASS2", "SITE_PWD_2", "SITE_PWD2", "sitePass", "sitePass2")),
    *((name, SHOUTED, SHOUTED) for name in ("PassWord", "sitePassWord", "sitePassWord2", "userPassPhrase")),
    ("userPassCode", CODE, CODE),
    *((name, value, value) for name in ("SITE_PASSWORD_2", "PASSWORD_ADMIN") for value in (DOTTED, SLASHED)),
    ("SITE_PASS_2", '"Blue Sky"', "Blue Sky"),
    *(("PASSWORD_ENCRYPTION_KEY", f'"{value}"', value) for value in [f"k7Q#{word()}#{word()}"]),
    ("PASSWORD_RESET_API_KEY", "k7Qdecadefacade", "k7Qdecadefacade"),
    ("SITE_PASS", '"Blue Sky!"', "Blue Sky!"),
    ("SHOP_PWD", '"Autumn Leaves"', "Autumn Leaves"),
    ("SITE_PASSWORD", "`Blue #42!`", "Blue #42!"),
    ("PASSWORD_RESET_CODE", CODE, CODE),
    ("PASSWORD_RESET_VERIFICATION_CODE", CODE, CODE),
    ("PASSWORD_RESET_NEW_PASSWORD", '"Summer Hill 42!"', "Summer Hill 42!"),
    ("PASSWORD_CHANGE_OLD_PASSWORD", '"Summer Hill 42!"', "Summer Hill 42!"),
    *((name, value, value) for name in ("PASSWORD_RESET_API_KEY", "PASSWORD_RESET_CLIENT_SECRET") for value in [fake_secret("k7Q")]),
]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32"])
def test_a_password_is_known_however_windows_saved_the_file(app_dir, tmp_path, encoding):
    value, token, vault = f"{word().title()}7!", fake_secret("k7Q"), Vault.create()
    env = tmp_path / ".env"
    env.write_bytes(f"SITE_PASSWORD={value}\r\nSITE_API_KEY={vault.hide(token, 'x')}\r\n".encode(encoding))
    assert EnvFiller(vault, env).fill()
    assert env.read_text(encoding="utf-8") == f"SITE_PASSWORD={value}\n" + f"SITE_API_KEY={token}\n"
    env.write_bytes(env.read_text(encoding="utf-8").encode(encoding))
    later = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "har" / "recording.har")
    try:
        for masker in (Masker(vault), later.masker):
            assert value not in masker.known(f"it says {value} here") and token not in masker.known(token)
    finally:
        later.close()


@pytest.mark.parametrize("encoding", ["cp1252", "utf-16-le", "utf-16-be"])
def test_a_password_is_known_in_a_file_with_an_accent_from_an_old_editor(app_dir, tmp_path, encoding):
    value, vault = f"{word().title()}7!", Vault.create()
    env = tmp_path / ".env"
    env.write_bytes(f"# le mot de passe cr\u00e9\u00e9 hier\nSITE_PASSWORD={value}\n".encode(encoding))
    before = env.read_bytes()
    EnvFiller(vault, env).fill()
    later = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "har" / "recording.har")
    try:
        assert env.read_bytes() == before
        assert value not in Masker(vault).known(f"it says {value} here") and value not in later.masker.known(f"it says {value} here")
    finally:
        later.close()


def check_saved(tmp_path, raw, values, visible=()):
    env, vault = tmp_path / ".env", Vault.create()
    env.write_bytes(raw)
    EnvFiller(vault, env).fill()
    later = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "har" / "recording.har")
    try:
        for value in values:
            answer = asyncio.run(masked_answer(later, "Bash", {"command": "make"}, {"stdout": value}))
            assert STAND_IN_RE.fullmatch(answer["stdout"]) and later.vault.fill(answer["stdout"]) == value
            assert Masker(vault).known(value) == answer["stdout"]
        for value in visible:
            assert not vault.knows(value) and not later.vault.knows(value)
    finally:
        later.close()
        vault.destroy()
    assert env.read_bytes() == raw


@pytest.mark.parametrize("encoding", ["utf-32-le", "utf-32-be"])
def test_a_password_in_utf32_with_a_bom_is_hidden(tmp_path, encoding):
    value = f"{word().title()}7!"
    check_saved(tmp_path, f"\ufeffSITE_PASSWORD={value}\r\n".encode(encoding), [value])


def test_each_reading_of_an_unmarked_password_is_hidden(tmp_path, monkeypatch):
    monkeypatch.setattr(locale, "getencoding", lambda: "cp1251")
    raw = f"Ж{word()}7!".encode("cp1251")
    values = [raw.decode(reader, "replace") for reader in ("cp1251", "cp1252", "utf-8")]
    check_saved(tmp_path, b"SITE_PASSWORD=" + raw + b"\r\n", values)


def test_a_guessed_encoding_is_never_used_to_fill_the_file(tmp_path, monkeypatch):
    monkeypatch.setattr(locale, "getencoding", lambda: "cp1251")
    vault, env = Vault.create(), tmp_path / ".env"
    stand_in = vault.hide(fake_secret(), "key")
    raw = f"# Ж\r\nSITE_API_KEY={stand_in}\r\n".encode("cp1251")
    env.write_bytes(raw)
    assert not EnvFiller(vault, env).fill() and env.read_bytes() == raw


def test_a_password_written_as_utf8_can_be_read_in_the_local_code_page(tmp_path, monkeypatch):
    monkeypatch.setattr(locale, "getencoding", lambda: "cp1251")
    vault, env = Vault.create(), tmp_path / ".env"
    value = f"é{word()}7!"
    env.write_bytes(f"SITE_PASSWORD={vault.hide(value, 'x')}\r\n".encode("utf-32"))
    assert EnvFiller(vault, env).fill()
    assert env.read_bytes() == f"SITE_PASSWORD={value}\r\n".encode()
    shown = value.encode().decode("cp1251")
    assert shown not in Masker(vault).known(shown)


def test_a_hash_in_a_bare_password_can_start_a_comment(tmp_path):
    value = word()[:5] + "7"
    check_saved(tmp_path, f"export SITE_PASSWORD = {value}#note\n".encode(), [value + "#note", value])


@pytest.mark.parametrize("quote", ["'", '"', "`"])
def test_a_hash_in_a_quoted_password_stays_in_it(tmp_path, quote):
    value = f"{word()}7!"
    check_saved(tmp_path, f"SITE_PASSWORD={quote}{value}#note{quote}\n".encode(), [value + "#note"], [value])


def test_no_short_password_or_setting_is_taken_from_before_a_hash(tmp_path):
    short, setting = word()[:4] + "7", fake_secret("k7Q")
    check_saved(tmp_path, f"SITE_PASSWORD={short}#note\nSITE_MODE={setting}#note\n".encode(), [short + "#note"], [short, setting])


@pytest.mark.parametrize("letter", ["\u00e9", "\u00c1", "\u00e0", "\u20ac"])
def test_a_password_with_an_accent_is_known_as_an_old_powershell_shows_it(run, letter):
    value = f"V{letter}{word()}7!"
    shown = "".join(chr(byte) if byte in (0x81, 0x8D, 0x8F, 0x90, 0x9D) else bytes([byte]).decode("cp1252") for byte in value.encode())
    assert shown != value and shown not in run(value).masker.known(f"it says {shown} here")


@pytest.mark.parametrize(
    ("name", "written", "value"), WRITTEN_DURING_A_RUN, ids=[f"{row[0]}-{i}" for i, row in enumerate(WRITTEN_DURING_A_RUN)]
)
def test_a_password_is_known_during_a_run_as_it_is_after(app_dir, tmp_path, name, written, value):
    (tmp_path / ".env").write_text(f"{name}={written}\n")
    vault = Vault.create()
    assert EnvFiller(vault, tmp_path / ".env").fill()
    later = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "har" / "recording.har")
    try:
        assert value not in Masker(vault).known(f"it says {value} here")
        assert value not in later.masker.known(f"it says {value} here")
    finally:
        later.close()


@pytest.mark.parametrize("value", ["your_password", "Enter your password", "your password here", "changeme123", "${SITE_PASSWORD}", "abc..."])
def test_a_blank_the_agent_writes_for_a_password_stays_readable(app_dir, tmp_path, value):
    vault, env = Vault.create(), tmp_path / ".env"
    env.write_text(f"SITE_PASSWORD={value}\n")
    assert EnvFiller(vault, env).fill()
    assert Masker(vault).known(f"put {value} there") == f"put {value} there"


SETTINGS = [
    ("PASSWORD_RESET_SUBJECT", "Reset Password"),
    ("PASSWORD_RESET_DEADLINE", "2026-12-25"),
    ("PASSWORD_TIMEOUT_MS", "86400000"),
    ("PASSWORD_RESET_REDIRECT", "/login"),
    ("PASSWORD_RESET_COOLDOWN", "300000"),
    ("PASSWORD_RESET_INTERVAL", "604800"),
    ("PASSWORD_RESET_WINDOW", "259200"),
    ("PASSWORD_MIN_COUNT_2", "123456"),
    ("passwordHint", "Sunrise!"),
    ("PASSWORD_RESET_TOKEN_LIFETIME", "3600000"),
    ("SITE_PASSWORD", "Enter your password"),
    ("PASSWORD_KEY", "user_password"),
    ("PASSWORD_ENDPOINT", "/auth/reset"),
    ("PASSWORD_RESET", "/api/resetPassword/"),
    ("PASSWORD_CSS", "#passwd"),
]


@pytest.mark.parametrize(("name", "value"), SETTINGS)
def test_a_setting_about_a_password_stays_in_a_program(app_dir, tmp_path, name, value):
    (tmp_path / ".env").write_text(f"{name}={value}\n")
    vault, opened = Vault.create(), RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "har" / "recording.har")
    assert EnvFiller(vault, tmp_path / ".env").fill()
    for masker in (Masker(vault), opened.masker):
        assert masker.known(f"see {value} here") == f"see {value} here"
    opened.close()


def test_a_password_that_is_a_plain_word_stays_away_from_its_name(run):
    assert run("sunshine").masker.known("a day of sunshine") == "a day of sunshine"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("passwordUpdatedAt", A_DATE),
        ("password_field", "user_password"),
        ("password", "current-password"),
        ("passwordUrl", "/account/password-reset-2"),
    ],
)
def test_what_is_said_of_a_password_stays_elsewhere(run, name, value):
    masker = run("sunshine").masker
    masker.text(json.dumps({name: value}))
    assert masker.known(f"see {value} here") == f"see {value} here"
