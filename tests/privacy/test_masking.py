"""The credentials of a page, a request or a recording never reach the model, and the rest does."""

import base64
import contextlib
import json
import secrets

import pytest

from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import STAND_IN_RE, EnvFiller, Vault
from tests.fake_secrets import fake_secret


@pytest.fixture
def vault(app_dir):
    made = Vault.create()
    yield made
    made.destroy()


@pytest.fixture
def masker(vault):
    return Masker(vault)


def token(size=16):
    return "a7" + secrets.token_hex(size) + "Q"


def jwt():
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'HS256', 'typ': 'JWT'})}.{part({'sub': token(), 'name': 'x'})}.{token()}"


WHERE = {
    "a request's cookie": "cookie: lang=en; sid={}; theme=dark",
    "Chrome's list of headers": "### Request Headers\n- cookie:lang=en; sid={}\n- accept:*/*",
    "a cookie set": "set-cookie: sid={}; Path=/; HttpOnly",
    "curl's own words": "< Set-Cookie: sid={}; Path=/",
    "a bearer": "authorization: Bearer {}",
    "basic sign-in": "Authorization: Basic {}",
    "a header of the site's own": "x-api-key: {}",
    "a CSRF header": "x-csrf-token: {}",
    "JSON": '{{"user": "Ana", "accessToken": "{}", "expires": 3600}}',
    "JSON in JSON": '{{"body": "{{\\"refresh_token\\": \\"{}\\"}}"}}',
    "an address": "GET https://a.example/jobs?page=2&access_token={}&sort=date",
    "a form": "user=ana&password={}&next=%2Fhome",
    "a page's hidden field": '<form><input type="hidden" name="csrf_token" value="{}"></form>',
    "a field written the other way": '<input value="{}" name="authenticity_token" type="hidden">',
    "a page's meta": '<meta name="csrf-token" content="{}">',
    "a script": 'window.cfg={{apiKey:"{}",region:"eu"}}',
    "a sign-in in an address": "https://ana:{}@a.example/feed",
    "a password box": 'uid=3_4 textbox "Password" value="{}"',
    "headers as an object": '{{"Cookie": "sid={}; a=b", "Accept": "*/*"}}',
}


@pytest.mark.parametrize("where", WHERE, ids=str)
def test_a_credential_is_hidden_wherever_it_is(masker, vault, where):
    secret = token()
    shown = masker.text(WHERE[where].format(secret))
    assert secret not in shown and STAND_IN_RE.search(shown)
    assert vault.fill(shown) == WHERE[where].format(secret)  # nothing else changed


@pytest.mark.parametrize("make", [jwt, lambda: "ghp_" + token(), lambda: "AIza" + token(), lambda: "xoxb-" + token()])
def test_a_known_kind_of_token_is_hidden_with_no_name_beside_it(masker, make):
    secret = make()
    assert secret not in masker.text(f"the page says {secret} here") and secret not in masker.known(f"got {secret}")


@pytest.mark.parametrize(
    "text",
    [
        '{"jobs": [{"id": "R-10492", "title": "Nurse", "key": "nurse-10492", "url": "https://a.example/jobs/10492"}]}',
        '{"nextPageToken": "CAoQAA1b2c3d4e5", "page_token": "a1b2c3d4e5f6", "sortKey": "posted_at_1"}',
        '{"token_type": "Bearer", "expires_in": 3600, "auth": "required", "password": false}',
        "cookie: lang=en; tz=60",
        "content-type: application/json; charset=utf-8",
        "https://a.example/search?q=nurse+2026&page=2&sort=date",
        'heading "Sign in with your password" level=2',
        "function getToken(name){return document.cookie}",
        "author: Ana Token",
        "etag: W/\"5f3a9c1b2d\"",
    ],
)
def test_what_is_no_credential_stays(masker, text):
    assert masker.text(text) == text


def test_the_same_value_has_the_same_stand_in_in_every_run(masker, app_dir):
    secret = token()
    other = Vault.create()
    assert masker.header("cookie", f"sid={secret}") == Masker(other).header("cookie", f"sid={secret}")
    other.destroy()


def test_a_value_known_once_is_hidden_everywhere_however_it_is_written(masker):
    secret = f"{token()}/+=="
    masker.header("cookie", f"sid={secret}")
    from urllib.parse import quote

    for spelling in (secret, quote(secret, safe=""), json.dumps(secret), secret.replace("/", "\\/")):
        assert "hidden_sid_" in masker.known(f"value is {spelling} today")


def test_a_common_cookie_value_is_not_hidden_everywhere(masker):
    assert "hidden_" in masker.header("cookie", "country=france")
    assert masker.text("jobs in france") == "jobs in france"


def test_the_cookies_a_script_read_are_hidden_whatever_their_name(masker):
    secret = token()
    assert secret not in masker.text(f'"_px3={secret}; lang=en"', cookies=True)


def _har(secret):
    encoded = base64.b64encode(json.dumps({"session_token": secret}).encode()).decode()
    entry = {
        "request": {
            "method": "POST",
            "url": f"https://a.example/api?access_token={secret}",
            "headers": [{"name": "Cookie", "value": f"sid={secret}"}, {"name": "X-Trace", "value": secret}],
            "cookies": [{"name": "sid", "value": secret}],
            "queryString": [{"name": "access_token", "value": secret}],
            "postData": {"text": f"password={secret}", "params": [{"name": "password", "value": secret}]},
        },
        "response": {
            "headers": [{"name": "Set-Cookie", "value": f"sid={secret}; Path=/\nb={secret}; Path=/"}],
            "redirectURL": f"/next?token={secret}",
            "content": {"text": encoded, "encoding": "base64"},
        },
    }
    early = {"request": {"url": f"https://a.example/{secret}/start", "headers": []}, "response": {"content": {"text": f"hello {secret}"}}}
    return {"log": {"entries": [early, entry]}}


def test_a_recording_holds_no_credential_and_stays_a_recording(masker):
    secret = token()
    shown = masker.har(_har(secret))
    entries = json.loads(shown)["log"]["entries"]
    assert secret not in shown and len(entries) == 2
    assert secret not in base64.b64decode(entries[1]["response"]["content"]["text"]).decode()


def test_two_processes_share_a_vault(vault):
    other = Vault.open(vault.path)
    secret = token()
    stand_in = other.hide(secret, "session")
    assert vault.fill(f"A={stand_in}") == f"A={secret}" and vault.without_known(secret) == stand_in


def test_the_vault_is_for_the_user_alone_and_goes_with_the_run(vault):
    import os
    import sys

    if sys.platform != "win32":
        assert os.stat(vault.path).st_mode & 0o077 == 0 and os.stat(vault.path.parent).st_mode & 0o077 == 0
    vault.destroy()
    assert not vault.path.parent.exists()


def test_the_clients_env_file_gets_the_values(vault, tmp_path):
    import time

    env, secret = tmp_path / ".env", token()
    filler = EnvFiller(vault, env)
    filler.start()
    env.write_text(f"ACME_SESSION={vault.hide(secret, 'sid')}\nACME_LANG=en\n")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with contextlib.suppress(PermissionError):  # Windows refuses a file that is being replaced
            if secret in env.read_text():
                break
        time.sleep(0.05)
    assert env.read_text() == f"ACME_SESSION={secret}\nACME_LANG=en\n"
    env.write_text(f"ACME_SESSION={vault.hide(secret, 'sid')}\n")
    filler.stop()  # what is written last is filled before the run ends
    assert env.read_text() == f"ACME_SESSION={secret}\n"


def test_a_link_in_place_of_the_env_file_is_left_alone(vault, tmp_path):
    target = tmp_path / "other"
    target.write_text(vault.hide(token(), "sid"))
    before = target.read_text()
    try:
        (tmp_path / ".env").symlink_to(target)
    except OSError:
        pytest.skip("no links here")
    EnvFiller(vault, tmp_path / ".env").fill()
    assert target.read_text() == before


def test_a_file_held_by_another_program_gets_its_values_in_the_end(vault, tmp_path, monkeypatch):
    from reverse_api.privacy import vault as module

    value, file, tries = fake_secret("a7Q"), tmp_path / ".env", []
    file.write_text(f"ACME={vault.hide(value, 'acme')}\n")
    replace = module._replace

    def held_twice(path, read, text):
        tries.append(1)
        if len(tries) < 3:
            raise PermissionError(13, "in use")
        return replace(path, read, text)

    monkeypatch.setattr(module, "_replace", held_twice)
    module.EnvFiller(vault, file).stop()
    assert file.read_text() == f"ACME={value}\n"


def test_no_vault_is_left_when_hiding_cannot_start(tmp_path, app_dir, monkeypatch):
    from reverse_api.privacy.run import RunPrivacy

    monkeypatch.setattr(RunPrivacy, "_know_saved_values", lambda self, env: (_ for _ in ()).throw(MemoryError()))
    with pytest.raises(MemoryError):
        RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "har" / "recording.har")
    assert not list((app_dir / "vaults").iterdir())
