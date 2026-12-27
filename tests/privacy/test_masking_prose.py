"""A credential shown in a sentence, a private key or the address of a database is hidden, and what a site says of a password is not."""

import base64
import json
import secrets
import time

import pytest

from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import STAND_IN_RE, Vault
from tests.fake_secrets import fake_secret


@pytest.fixture
def vault(app_dir):
    made = Vault.create()
    yield made
    made.destroy()


@pytest.fixture
def masker(vault):
    return Masker(vault)


def key():
    return "a7" + secrets.token_hex(16) + "Q"


def password():
    return "Lake!" + secrets.token_hex(4) + "7z"


def one_time():
    return str(secrets.randbelow(900_000) + 100_000)


def private_key():
    drawn = base64.b64encode(secrets.token_bytes(208)).decode()
    return [drawn[at : at + 64] for at in range(0, len(drawn), 64)]


KEYS = {
    "a page": "<h2>Developers</h2><p>Your API key is <b>{}</b>. Keep it private.</p>",
    "a page in JSON": '{{"html": "<p>Your API key is: <code class=\\"k\\">{}</code></p>"}}',
    "a page in JSON, its tags escaped": '{{"html": "\\u003cp\\u003eYour secret key is \\u003cb\\u003e{}\\u003c/b\\u003e"}}',
    "a list of terms": "<dt>Access token</dt>\n<dd>{}</dd>",
    "French": "Paramètres > Développeurs\nVotre clé d'API : {}\nNe la partagez pas.",
    "French, a curly apostrophe": "Votre clé d’API est « {} ».",
    "French in JSON": '{{"message": "Votre cl\\u00e9 secr\\u00e8te : {}"}}',
    "French in HTML": "<p>Votre cl&eacute; d&#39;acc&egrave;s : <b>{}</b></p>",
    "a token in French": "Jeton d'accès : {}",
    "the end of a sentence": "The new token is {}.",
}
PASSWORDS = {
    "a message": '{{"body": "the wifi password is {}, see you tomorrow"}}',
    "French": "Votre mot de passe est {}.",
    "a colon": "Login: kim\nPassword: {}\n",
    "a page": "<p>Temporary password: <strong>{}</strong></p>",
    "Postgres": "DB=postgres://shop:{}@db.internal:5432/shop",
    "Mongo": '{{"uri": "mongodb+srv://shop:{}@cluster0.example.net/app"}}',
    "Redis, no user": "redis://:{}@cache.internal:6379/0",
    "slashes escaped": '{{"uri": "amqp:\\/\\/shop:{}@queue.internal\\/"}}',
    "a site": "https://kim:{}@shop.example.com/",
}
CODES = {
    "a message": '{{"sms": "Your verification code is {}. Do not share it."}}',
    "a colon": "Security code: {}",
    "the number first": "{} is your Shop verification code",
    "French": "Votre code de vérification est {}",
    "French, the number first": "{} est votre code de connexion",
    "a one-time password": "Your one-time password is <b>{}</b>",
}


@pytest.mark.parametrize(
    ("text", "make"),
    [(text, make) for texts, make in ((KEYS, key), (PASSWORDS, password), (CODES, one_time)) for text in texts.values()],
    ids=[f"{kind}: {name}" for kind, texts in (("key", KEYS), ("password", PASSWORDS), ("code", CODES)) for name in texts],
)
def test_a_sentence_shows_its_credential_as_a_stand_in(vault, masker, text, make):
    before, _, after = text.format("\0").partition("\0")
    value = make()
    shown = masker.text(before + value + after)
    stand_in = STAND_IN_RE.search(shown)[0]
    assert shown == before + stand_in + after
    assert vault.fill(stand_in) == value


@pytest.mark.parametrize("text", [KEYS["a page"], KEYS["French"], PASSWORDS["a message"], PASSWORDS["Postgres"]])
def test_a_command_prints_it_as_a_stand_in_too(masker, text):
    value = password() if text in PASSWORDS.values() else key()
    assert value not in masker.known(text.format(value))


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\\n", "\\\\n"], ids=["lines", "Windows", "JSON", "JSON in JSON"])
@pytest.mark.parametrize("ends", [True, False], ids=["whole", "cut"])
def test_a_private_key_keeps_its_lines(vault, masker, newline, ends):
    lines = private_key()
    head, tail = f"-----BEGIN {'RSA'} PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----" if ends else ""
    text = newline.join([head, *lines, tail])
    for shown in (masker.text(text), masker.known(text)):
        assert not any(line in shown for line in lines)
        assert vault.fill(shown) == text


@pytest.mark.parametrize("start", ["", "/", "//"], ids=["drawn", "a slash first", "two slashes first"])
@pytest.mark.parametrize("escape", [str, lambda text: text.replace("/", "\\/")], ids=["plain", "slashes escaped"])
def test_a_private_key_in_a_field(masker, escape, start):
    lines = [start + line[len(start) :] for line in private_key()]
    pem = "\n".join([f"-----BEGIN {'EC'} PRIVATE KEY-----", *lines, "-----END EC PRIVATE KEY-----"])
    shown = masker.text(escape(json.dumps({"pem": pem, "id": 7})))
    assert json.loads(shown)["id"] == 7
    assert not any(line in json.loads(shown)["pem"] for line in lines)


@pytest.mark.parametrize(
    "text",
    [
        '{"errors": {"password": "must be at least 12 characters"}}',
        '{"errors": {"password": ["This field may not be blank."]}}',
        '{"password": "Password is required"}',
        '{"password": "required"}',
        '{"password": "Your password is incorrect"}',
        '{"password_confirmation": "Passwords do not match"}',
        '{"labels": {"password": "Mot de passe", "passwordAgain": "Confirmez votre mot de passe"}}',
        '{"password": "Le mot de passe doit contenir au moins 8 caractères"}',
        "The password is required. Your password is SHA256-hashed.",
        "Password: at least 8 characters",
        "The API key is generated in your account's settings.",
        "const url = `postgres://${user}:${password}@${host}/db`;",
        "-----BEGIN PUBLIC KEY-----",
        'if (pem.includes("-----BEGIN PRIVATE KEY-----")) return "-----END PRIVATE KEY-----";',
        "Your zip code is 75001, promo code: 202612, error code 40013.",
        "Security code: 3-digit number",
    ],
)
def test_what_is_said_of_a_credential_stays(masker, text):
    assert masker.text(text) == text
    assert masker.known(text) == text


@pytest.mark.parametrize("words", ["you must be kidding me", "this must be the place", "the lake is too deep", "correct horse battery staple"])
def test_a_password_made_of_words_is_no_message(masker, words):
    shown = masker.text(json.dumps({"email": "kim@example.com", "password": f"{words} {fake_secret()}"}))
    assert words not in shown
    assert words not in masker.text(json.dumps({"password": words}))


def test_a_variable_in_an_address_of_the_code_stays(masker):
    code = 'DSN = "postgres://user:password@localhost/db"'
    assert masker.known(code) == code


@pytest.mark.parametrize("unit", ["api key ", "password is ", "clé d'", "a://b:", "your code is ", "token<a ", "-----BEGIN PRIVATE KEY-----A/"])
def test_a_long_text_is_read_in_a_short_time(masker, unit):
    text = unit * (200_000 // len(unit)) + "@"
    began = time.process_time()
    masker.known(text)
    assert time.process_time() - began < 5


def test_a_long_value_under_a_password_is_read_in_a_short_time(masker):
    began = time.process_time()
    masker.text(json.dumps({"password": "must a " * 9_000}))
    assert time.process_time() - began < 5
