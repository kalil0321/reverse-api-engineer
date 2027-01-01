"""Values the vault knows, where they stand, whatever their form, and at what cost."""

import base64
import codecs
import json
import secrets
import uuid

import pytest

from reverse_api.output.stream import StreamingUIWrapper
from reverse_api.privacy import masking
from reverse_api.privacy.capture import masked_file
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import STAND_IN_RE, Vault
from tests.clock import clock
from tests.fake_secrets import fake_secret


@pytest.fixture
def masker(app_dir):
    vault = Vault.create()
    yield Masker(vault)
    vault.destroy()


def token(size=16):
    return "a7" + secrets.token_hex(size) + "Q"


def words(count=3):
    return " ".join("".join(secrets.choice("bcdfgklmnprst") + secrets.choice("aeiou") for _ in range(3)) for _ in range(count))


@pytest.mark.parametrize("count", [1, 3])
@pytest.mark.parametrize(
    "place",
    [
        "PASSWORD={}",
        "ACME_LOGIN='{}'\nX=1",
        '.env:3:ACME_LOGIN="{}"',
        '{{"password": "{}", "a": 1}}',
        "password: {}\n",
        "{{'pwd': '{}'}}",
        "x-api-key: {}",
    ],
)
def test_a_known_password_made_of_words_is_hidden_in_its_place(masker, place, count):
    value = words(count)
    masker.vault.hide(value, "password")
    text = place.format(value)
    shown = masker.known(text)
    assert value not in shown and masker.vault.fill(shown) == text


def test_the_words_of_a_known_password_stay_elsewhere(masker):
    value = words(2)
    masker.vault.hide(value, "password")
    text = f"a story of {value}, told twice\ntitle: {value}\npassword: {value}s"
    assert masker.known(text) == text


def test_a_known_cookie_made_of_letters_is_hidden_in_a_header(masker):
    value = words(1) + words(1)
    masker.header("cookie", f"odd={value}")
    assert value not in masker.known(f"> Cookie: lang=en; odd={value}") and value not in masker.known(f"Authorization: Basic {value}")


@pytest.mark.parametrize("line", ["- cookie: SID={}\r\n- accept: */*\r\n", "- authorization: Basic {}\r\n", "x-api-key: {}\r\n"])
def test_a_header_that_ends_with_a_carriage_return(masker, line):
    value = "".join(secrets.choice("bcdfghjklmnp") for _ in range(16))
    shown = masker.text(line.format(value))
    assert value not in shown and masker.vault.fill(shown) == line.format(value)


def _har(**log):
    return {"log": {"entries": [], **log}}


def test_the_address_of_a_page_is_masked(masker):
    secret = token()
    pages = [{"id": "page_1", "title": f"https://a.example/cb#access_token={secret}", "pageTimings": {"onLoad": 12}}]
    shown = json.loads(masker.har(_har(pages=pages, _from=f"https://a.example/?access_token={secret}")))
    assert secret not in json.dumps(shown) and shown["log"]["pages"][0]["pageTimings"] == {"onLoad": 12}


def test_a_number_that_is_a_password_is_masked(masker):
    code, pin = str(secrets.randbelow(900_000) + 100_000), "4" + str(secrets.randbelow(900) + 100)
    body = f'{{"otp":{code},"pin": {pin},"id":{code}9,"expires_in":3600}}'
    entry = {"request": {"url": "https://a.example", "headers": [], "postData": {"text": body}}, "response": {"content": {}}}
    entry["_note"] = {"otp": int(code)}
    shown = json.loads(masker.har({"log": {"entries": [entry]}}))["log"]["entries"][0]
    held = json.loads(shown["request"]["postData"]["text"])
    assert STAND_IN_RE.fullmatch(held["otp"]) and STAND_IN_RE.fullmatch(held["pin"]) and STAND_IN_RE.fullmatch(shown["_note"]["otp"])
    assert held["id"] == int(f"{code}9") and held["expires_in"] == 3600
    assert code not in masker.known(f'{{"otp": {code}}}') and masker.known('{"retries": 482910}') == '{"retries": 482910}'


def test_a_known_number_leaves_valid_json(masker):
    value = "7" + "".join(str(secrets.randbelow(10)) for _ in range(20))
    masker.header("cookie", f"visitor={value}")
    body = f'{{"id": {value}, "longer": {value}5}}'
    har = {"log": {"entries": [{"request": {"url": "https://a.example", "headers": []}, "response": {"content": {"text": body}}, "_id": int(value)}]}}
    entry = json.loads(masker.har(har))["log"]["entries"][0]
    held = json.loads(entry["response"]["content"]["text"])
    assert STAND_IN_RE.fullmatch(entry["_id"]) and STAND_IN_RE.fullmatch(held["id"]) and held["longer"] == int(f"{value}5")
    events = []
    ui = StreamingUIWrapper(None, events.append)
    ui.redact = masker.vault.without_known
    ui._emit({"event": "tool_start", "input": {"id": int(value), "n": 3, "ok": True, "text": f"it is {value}"}})
    assert value not in json.dumps(events) and events[0]["input"]["n"] == 3 and events[0]["input"]["ok"] is True


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-8-sig"])
@pytest.mark.parametrize("name", ["page.txt", "recording.har"])
def test_a_text_in_a_wide_encoding_is_masked(masker, tmp_path, encoding, name):
    secret = token()
    text = json.dumps({"log": {"entries": [], "comment": f"see ?access_token={secret}"}})
    (tmp_path / name).write_bytes(text.encode(encoding))
    masked_file(tmp_path / name, tmp_path / "copy", masker)
    shown = (tmp_path / "copy").read_bytes().decode(encoding)
    assert secret not in shown and "hidden_access_token_" in shown


def test_an_image_is_copied_as_it_is(masker, tmp_path):
    raw = b"\x89PNG\r\n\x1a\n" + codecs.BOM_UTF16_LE + bytes(range(256)) * 20
    (tmp_path / "a.png").write_bytes(raw)
    masked_file(tmp_path / "a.png", tmp_path / "b.png", masker)
    assert (tmp_path / "b.png").read_bytes() == raw


def _jwt():
    head = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    return f"{head}.{base64.urlsafe_b64encode(secrets.token_bytes(60)).decode()}.{secrets.token_urlsafe(32)}"


def _middle(_):
    return _HEAD + secrets.token_hex(4) + _TAIL


def _lengths(at):
    return _HEAD + secrets.token_hex(4) + "x" * (at % 1500) + _TAIL


_HEAD, _TAIL = "eyJhbGciOi" + "Q1w2" * 30, "z9Y8" * 45


ALIKE = {"tokens": lambda _: _jwt(), "same end": lambda _: _jwt() + _TAIL, "short middle": _middle, "lengths": _lengths}


@pytest.mark.parametrize("kind", ALIKE)
def test_many_values_alike_do_not_slow_the_search(masker, kind):
    values = [ALIKE[kind](at) for at in range(3000)]
    text = " ".join([*values[:30], *(_HEAD + secrets.token_hex(4) + _TAIL for _ in range(30))])

    def spent():
        times = []
        for _ in range(3):
            start = clock()
            shown = masker.vault.without_known(text)
            times.append(clock() - start)
        return min(times), shown

    took = {}
    for at, value in enumerate(values, 1):
        masker.vault._learn(f"hidden_jwt_{at:010x}", value)
        if at in (100, 1000, 3000):
            took[at], shown = spent()
    assert not any(value in shown for value in values[:30])
    assert took[3000] < 4 * took[100] + 0.02, took


def test_only_the_names_before_a_known_word_are_judged(masker, monkeypatch):
    stand_in = masker.vault.hide("sunshine", "password")
    judged = []
    monkeypatch.setattr(masking, "_may_name", lambda name: bool(judged.append(name)) or name == "password")
    code = " ".join(f"part{at}: {at}," for at in range(500))
    text = f"{code} password: sunshine, weather: sunshine"
    assert masker.without_known(text) == f"{code} password: {stand_in}, weather: sunshine"
    assert judged == ["password", "weather"]


@pytest.mark.parametrize("works", [True, False])
def test_a_large_recording_is_masked_by_several_processes(masker, tmp_path, monkeypatch, works):
    from reverse_api.privacy import capture

    if not works:
        monkeypatch.setattr(capture.sys, "executable", "/nowhere/python")
    monkeypatch.setattr(capture, "_ALONE", 1)
    early, own = token(), [token() for _ in range(9)]
    source, copy = tmp_path / "source", tmp_path / "copy"
    (source / "files").mkdir(parents=True)
    (source / "recording.har").write_text(json.dumps(_har(comment=f"?access_token={early}")))
    for at, secret in enumerate(own):
        (source / "files" / f"{at}.txt").write_text(f'{{"accessToken": "{secret}", "said": "{early}", "n": {at}}}')
    (source / "files" / "a.css").write_text(f"a{{background:url(/x?{early})}}")
    capture.masked_copy(source, copy, masker)
    shown = {path.name: path.read_text() for path in copy.rglob("*") if path.is_file()}
    assert len(shown) == 11 and not any(secret in text for text in shown.values() for secret in (early, *own))
    for at, secret in enumerate(own):
        assert json.loads(masker.vault.fill(shown[f"{at}.txt"])) == {"accessToken": secret, "said": early, "n": at}


@pytest.mark.parametrize("digits", [21, 18, 10, 6])
@pytest.mark.parametrize(
    "body",
    ["[{}]", '{{"ids": [1, {}], "sid": {}}}', '{{"said": "[1, {}, 2]", "tokens": [{}]}}', '{{"inner": "{{\\"tokens\\": [{}]}}"}}', " {} "],
)
@pytest.mark.parametrize("encoded", [False, True])
def test_json_in_a_recording_stays_json(masker, digits, body, encoded):
    number = "7" + "".join(str(secrets.randbelow(10)) for _ in range(digits - 1))
    masker.vault.hide(number, "sid")
    text = body.format(*[number] * body.count("{}"))
    content = {"mimeType": "application/json", "text": text}
    if encoded:
        content = {**content, "text": base64.b64encode(text.encode()).decode(), "encoding": "base64"}
    shown = json.loads(masker.har({"log": {"entries": [{"request": {}, "response": {"content": content}}]}}))
    held = shown["log"]["entries"][0]["response"]["content"]["text"]
    held = base64.b64decode(held).decode() if encoded else held
    data = json.loads(held)
    if isinstance(data, dict) and "inner" in data:
        json.loads(data["inner"])
    assert number not in held
    assert number not in masker.known(text)
    assert number not in json.dumps(masker.json(json.loads(text)))
    if "{" in body[:1]:
        json.loads(masker.known(text))


def test_numbers_drawn_at_random_in_a_list_of_tokens(masker):
    number = "7" + "".join(str(secrets.randbelow(10)) for _ in range(24))
    text = f'{{"tokens": [{number}, {number}], "page": 1.5}}'
    for shown in (masker.text(text), masker.known(text)):
        data = json.loads(shown)
        assert number not in shown and data["page"] == 1.5


A_DATE = "2026-12-25T10:00:00Z"
FIELDS = {
    "a password": ("password", lambda: "spring4" + secrets.token_hex(2) + "!"),
    "a word and digits": ("userPassword", lambda: "sunny" + str(1000 + secrets.randbelow(9000))),
    "a passphrase": ("password", lambda: words(4)),
    "a passphrase with capitals": ("password", lambda: words(4).title()),
    "a passphrase, a number and a sign": ("password", lambda: f"{words(2).capitalize()} {10 + secrets.randbelow(90)}!"),
    "a passphrase that starts with a bracket": ("password", lambda: f"[{words(1).title()}] {words(1).title()} {10 + secrets.randbelow(90)}"),
    "a passphrase with an apostrophe": ("passphrase", lambda: "it's " + words(4)),
    "a password with signs": ("pwd", lambda: "a[" + secrets.token_hex(3) + "$b"),
    "a hexadecimal token": ("access_token", lambda: secrets.token_hex(16)),
    "a short token": ("csrf_token", lambda: "x94" + secrets.token_hex(3)[:5]),
    "a UUID": ("session_token", lambda: str(uuid.uuid4())),
    "a code": ("otp", lambda: str(100000 + secrets.randbelow(900000))),
}


@pytest.mark.parametrize("written", [json.dumps, repr, lambda data: json.dumps(json.dumps(data)), lambda data: json.dumps(data, indent=2)])
@pytest.mark.parametrize("kind", FIELDS)
def test_a_field_a_command_prints_is_hidden_like_in_an_answer(masker, kind, written):
    name, make = FIELDS[kind]
    value = make()
    text = "answer: " + written({"id": 1, name: value, "city": "Paris"})
    shown = masker.known(text)
    assert value not in shown and "Paris" in shown and masker.vault.fill(shown).replace("\\", "") == text.replace("\\", "")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(("password", value) for value in ("string", "String!", "str", "SecretStr", "string | null", "varchar(255)", "Optional[str]")),
        *(("password", value) for value in ("your-password", "changeme", "<password>", "${ACME_PASSWORD}", "{{ password1 }}", "$PASS1", "%s", "***")),
        *(("password", value) for value in ("new_password", "user.password1", "ACME_PASSWORD", "form.password.value", "getPassword(form1)")),
        *(("password", value) for value in ("#password", "#login-pass2", ".field input", "input[name=password]", "input[type='password']")),
        *(("password", value) for value in ("Password", "Your password", "Mot de passe", "enter your password", "At least 8 characters")),
        *(("password", value) for value in ("Minimum 8 characters!", "Ce champ est obligatoire.", "Must hold 1 digit.")),
        *(("password", value) for value in ("[object Object]", "[hidden]")),
        ("password", "^(?=.*[0-9]).{8,}$"),
        *(("token", value) for value in ("string", "csrf_token", "ACME_TOKEN_2", "oauth2-token-v2", "self.token1", "your-token-here")),
        *(("password", value) for value in ("process.env.AUTH0_PASSWORD!", "import.meta.env.VITE_PASS2!", "input#password1", "minlength=8")),
        ("token", "X-Csrf-Token"),
        *(("api_key", value) for value in ("ACME_API_KEY", "x-api-key-2024", "header", "process.env.KEY_12")),
        ("passwordHint", "eight letters, 2 digits"),
        ("passwordUpdatedAt", A_DATE),
        ("tokenType", "oauth2-bearer-25"),
        ("access_token_url", "https://a.example/oauth2/v2/token"),
    ],
)
def test_what_a_program_or_a_form_says_of_a_credential_stays(masker, name, value):
    for text in (json.dumps({name: value}), repr({name: value}), f"const a = {{'{name}': \"{value}\"}}"):
        assert masker.known(text) == text


@pytest.mark.parametrize("parallel", [True, False])
def test_files_can_name_a_credential_after_another_file_repeats_it(masker, tmp_path, monkeypatch, parallel):
    from reverse_api.privacy import capture

    if parallel:
        monkeypatch.setattr(capture, "_ALONE", 1)
    source, copy = tmp_path / "source", tmp_path / "copy"
    source.mkdir()
    secret = fake_secret("a7Q")
    (source / "a.txt").write_text(json.dumps([secret]))
    (source / "a.css").write_text(f"a{{background:url(/{secret})}}")
    (source / "recording.har").write_text(json.dumps(_har(comment=secret)))
    (source / ("b.map" if parallel else "b.json")).write_text(json.dumps({"access_token": secret}))
    capture.masked_copy(source, copy, masker)
    for path in source.iterdir():
        assert secret in path.read_text() and secret not in (copy / path.name).read_text()


def test_the_first_recording_file_is_safe_as_soon_as_it_appears(masker, tmp_path, monkeypatch):
    from reverse_api.privacy import capture

    source, copy = tmp_path / "source", tmp_path / "copy"
    source.mkdir()
    value = fake_secret("a7Q")
    (source / "a.txt").write_text(json.dumps([value]))
    (source / "b.json").write_text(json.dumps({"access_token": value}))
    mask = masker.text

    def inspect(text):
        if (first := copy / "a.txt").exists():
            assert value not in first.read_text()
        return mask(text)

    monkeypatch.setattr(masker, "text", inspect)
    capture.masked_copy(source, copy, masker)
    assert value not in (copy / "a.txt").read_text()
