"""Every way a page, a tool or a command may write a credential, in what a browser shows and in a command's output."""

import base64
import html
import json
import secrets
from urllib.parse import quote, quote_plus

import pytest

from reverse_api.privacy.masking import _COOKIE_PAIR_RE, Masker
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


CARRIERS = {
    "meta": '<meta name="csrf-token" content="{}">',
    "meta without quotes": "<meta name=csrf-token content={}>",
    "meta http-equiv": '<meta http-equiv="x-csrf-token" content="{}">',
    "hidden input without quotes": "<input type=hidden name=csrf value={}>",
    "SAML input": '<input type="hidden" name="SAMLResponse" value="{}">',
    "data attribute": '<div data-csrf-token="{}" data-page="3"></div>',
    "JSON in an attribute": '<div data-props="{{&quot;accessToken&quot;:&quot;{}&quot;}}"></div>',
    "script object": 'const cfg={{apiKey:"{}",lang:"en"}}',
    "script index": 'window["apiKey"]="{}"',
    "script header": 'xhr.setRequestHeader("X-CSRF-Token","{}")',
    "script storage": "localStorage.setItem('access_token', '{}')",
    "script cookie": 'document.cookie="odd_name={}; path=/"',
    "page data": '<script id="__NEXT_DATA__">{{"props":{{"accessToken":"{}"}}}}</script>',
    "JSON in JSON in JSON": '"{{\\\\\\"accessToken\\\\\\":\\\\\\"{}\\\\\\"}}"',
    "unicode escapes": '"{{\\u0022accessToken\\u0022:\\u0022{}\\u0022}}"',
    "query": "https://a.example/x?access_token={}&a=1",
    "fragment": "https://a.example/cb#access_token={}&token_type=bearer",
    "address in an address": "next=https%3A%2F%2Fa.example%2Fcb%3Faccess_token%3D{}%26a%3D1",
    "encoded JSON": "%7B%22accessToken%22%3A%22{}%22%7D",
    "OAuth code": "https://a.example/cb?code={}&x=1",
    "OAuth state": "https://a.example/cb?x=1&state={}",
    "PKCE": "code_verifier={}&grant_type=authorization_code",
    "SAML form": "SAMLResponse={}&RelayState=x",
    "signed address": "https://a.example/f?X-Amz-Signature={}&X-Amz-Date=20261225",
    "multipart": '--b\r\nContent-Disposition: form-data; name="csrf_token"\r\n\r\n{}\r\n--b--',
    "GraphQL": 'mutation {{ login(email:"a", password:"{}") {{ id }} }}',
    "websocket": '42["auth",{{"token":"{}"}}]',
    "two cookies set in one header": "{{'Set-Cookie': 'lang=en; Path=/, odd_name={}; HttpOnly'}}",
    "HTTP/2 cookie": "* [HTTP/2] [1] [cookie: odd_name={}]",
    "HTTP/2 header": "* [HTTP/2] [1] [authorization: Bearer {}]",
    "curl cookie": "curl 'https://a.example' -b 'lang=en; odd_name={}'",
    "curl header": "curl 'https://a.example' -H 'x-api-key: {}'",
    "curl user": "curl -u 'ana:{}' https://a.example",
    "digest": 'Authorization: Digest username="ana", realm="x", response="{}"',
    "header without x": "csrf-token: {}",
    "headers as tuples": "[('Set-Cookie', 'odd_name={}; Path=/'), ('X', 'y')]",
    "headers as bytes": "[(b'cookie', b'odd_name={}'), (b'x', b'y')]",
    "cookie jar": "<RequestsCookieJar[<Cookie odd_name={} for a.example/>]>",
    "cookie object": "Cookie(version=0, name='odd_name', value='{}', port=None, domain='a.example')",
    "cookie as a dict": "{{'sid': '{}', 'lang': 'en'}}",
    "traceback": "requests.exceptions.HTTPError: 403 for url: https://a.example/i?api_key={}&p=1",
    "env file": "ACME_LANG=en\nexport ACME_API_KEY={}",
    "env cookie": 'ACME_COOKIE="odd_name={}; lang=en"',
    "grep": ".env:3:ACME_API_KEY={}",
    "cookie file": "#HttpOnly_.a.example\tTRUE\t/\tTRUE\t1799999999\todd_name\t{}",
    "storage state": '{{"cookies":[{{"name":"odd_name","value":"{}","domain":"a.example"}}]}}',
    "storage state, value first": '{{"cookies":[{{"value":"{}","name":"odd_name","domain":"a.example"}}]}}',
    "local storage": '{{"localStorage":[{{"name":"auth_token","value":"{}"}}]}}',
    "printed": "CSRF token: {}",
    "printed key": "API key: {}",
    "YAML": "  api_key: {}\n  lang: en",
    "XML": "<ns:accessToken>{}</ns:accessToken>",
}


@pytest.mark.parametrize("shown", ["text", "known"])
@pytest.mark.parametrize("carrier", CARRIERS)
def test_a_new_credential_is_hidden_in_every_carrier(masker, carrier, shown):
    secret = token()
    masked = getattr(masker, shown)(CARRIERS[carrier].format(secret))
    assert secret not in masked and STAND_IN_RE.search(masked)
    assert masker.vault.fill(masked) == CARRIERS[carrier].format(secret)  # nothing else changed


def test_a_page_a_command_printed_gives_nothing_away(masker):
    session, csrf, key = token(), token(), token()
    page = (
        f"HTTP/1.0 200 OK\r\nSet-Cookie: shop_session={session}; Path=/; HttpOnly\r\n\r\n"
        f'<head><meta name="csrf-token" content="{csrf}"></head><script>\nconst cfg={{apiKey:"{key}",lang:"en"}};</script>'
    )
    shown = masker.known(page)
    assert not any(secret in shown for secret in (session, csrf, key)) and 'lang:"en"' in shown


@pytest.mark.parametrize("encoded", [False, True])
@pytest.mark.parametrize("end", ["\r\n--boundary--\r\n", "", "\r\n--wrong--"])
def test_multipart_values_end_at_the_boundary(masker, encoded, end):
    parts = [fake_secret() for _ in range(4)]
    password = f" {parts[0]} {parts[1]}\\{parts[2]}\r\n{parts[3]} "
    body = (
        '--boundary\r\nContent-Disposition: form-data; name="city"\r\n\r\nParis\r\n'
        '--boundary\r\nContent-Disposition: form-data; name="password"\r\nContent-Type: text/plain\r\n\r\n'
        + password + end
    )
    post = {"mimeType": 'multipart/form-data; boundary="boundary"', "params": [], "text": body}
    if encoded:
        post.update(encoding="base64", text=base64.b64encode(body.encode()).decode())
    shown = json.loads(masker.har({"log": {"entries": [{"request": {"postData": post}}]}}))
    content = shown["log"]["entries"][0]["request"]["postData"]
    text = base64.b64decode(content["text"]).decode() if encoded else content["text"]
    assert all(part not in text for part in parts)
    if end.endswith("\r\n"):
        assert "Paris" in text and masker.vault.fill(text) == body
        assert masker.vault.fill(STAND_IN_RE.search(text)[0]) == password


@pytest.mark.parametrize("method", ["known", "text"])
def test_a_multipart_body_in_tool_output(masker, method):
    password = f"{fake_secret()} {fake_secret()}\\{fake_secret()}"
    body = f'--b\nContent-Disposition: form-data; name="password"\n\n{password}\n--b--'
    shown = getattr(masker, method)(body)
    assert shown == body.replace(password, masker.vault.hide(password, "password"))


@pytest.mark.parametrize("opening", ["--b\r\n", ""])
def test_a_form_in_a_log_never_shows_a_partial_value(masker, opening):
    first, last = fake_secret(), fake_secret()
    body = f'{opening}Content-Disposition: form-data; name="password"\r\n\r\n{first} {last}\r\n--b--'
    shown = masker.known(json.dumps({"text": body}))
    assert first not in shown and last not in shown
    if opening:
        assert masker.vault.fill(json.loads(shown)["text"]) == body


@pytest.mark.parametrize(
    "line",
    ["Set-Cookie: sid={}; Path=/", "Set-Cookie: sid={}; Path=/account/(me)", "< Cookie: a={}; lang=en", "Authorization: Bearer {}", "X-Api-Key: {}"],
)
def test_a_fresh_http_header_needs_no_digits(masker, line):
    value = fake_secret("").translate(str.maketrans("0123456789", "ghijklmnop"))
    text = line.format(value)
    shown = masker.known(text)
    assert value not in shown and masker.vault.fill(shown) == text
    assert value not in masker.known(value + "\n")


@pytest.mark.parametrize(
    "code",
    [
        'API_KEY = os.environ["ACME_API_KEY"]',
        "    token: str\n    authorization: str\n    cookie: str = os.environ['ACME_COOKIE']",
        'headers = {"Cookie": f"sid={self.session_id}; lang=en", "Authorization": f"Bearer {token}"}',
        'headers = {"x-csrf-token": csrf_token, "x-api-key": "ACME_API_KEY"}',
        "Authorization: Bearer $ACME_TOKEN",
        "Authorization: Bearer <your token>",
        "Authorization: Bearer {access_token}",
        "Cookie: sid=$SESSION_ID; lang=en",
        'header = "Content-Disposition: form-data; name=title"',
        'next_page_token = data["nextPageToken"]\nsort_key = "posted_at_desc_v2"',
        'token = soup.find("meta", {"name": "csrf-token"})["content"]',
        "session = requests.Session()\nsession.cookies.get('shop_session')",
        "accessToken = getAccessTokenFromTheLoginPage2()",
        "sessionKey = '/assets/build/3f9a1c2b7d8e4f60/main.js'",
        "  api_key: 2026-12-25T10:00:00",
        "curl -u \"$ACME_USER:$ACME_PASSWORD\" -b \"sid=$ACME_SESSION\" https://a.example",
    ],
)
def test_code_in_a_commands_output_stays(masker, code):
    assert masker.known(code) == code


@pytest.mark.parametrize(
    "name", ["sha256Hash", "buildId", "productId", "cursor", "nextPageToken", "critical_css_key", "cacheKey", "photoKey", "listingKey", "etag"]
)
def test_generated_values_the_client_needs_stay(masker, name):
    text = json.dumps({name: secrets.token_hex(32)})
    assert masker.text(text) == text and masker.known(text) == text


def test_the_parameters_of_an_address_are_no_cookies(masker):
    text = "https://a.example/list?page_id=12345678&category=shoes99"
    assert masker.text(text, cookies=True) == text


@pytest.mark.parametrize("value", ["2026-12-25T10:00:00Z", "/jobs/nurse/page/22", "nurse-job-10492", "2.13.4-beta.12"])
def test_a_cookie_that_holds_a_common_value_does_not_hide_it_elsewhere(masker, value):
    masker.header("cookie", f"last={value}")
    assert masker.text(f"see {value} here") == f"see {value} here"


def test_a_word_in_a_cookie_stays_in_page_text_and_source_code(masker):
    masker.header("cookie", "topic=internationalization")
    page = "a guide to internationalization"
    code = "def internationalization():\n    return True"
    assert masker.text(page) == page and masker.known(code) == code


def _escaped(value):
    return value.replace("&", "\\u0026").replace("=", "\\u003D").replace("-", "\\u002D")


SPELLINGS = {
    "lower-case percent": lambda v: quote(v, safe="").lower() if v.islower() else quote(v, safe="").replace("%2F", "%2f").replace("%3D", "%3d"),
    "twice percent": lambda v: quote(quote(v, safe=""), safe=""),
    "HTML": html.escape,
    "unicode": _escaped,
    "base64": lambda v: base64.b64encode(f'{{"a":"{v}"}}'.encode()).decode(),
    "base64, one letter later": lambda v: base64.b64encode(f'{{"ab":"{v}"}}'.encode()).decode(),
    "base64, two letters later": lambda v: base64.b64encode(f'{{"abc":"{v}"}}'.encode()).decode(),
}


@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_known_value_is_found_however_it_is_spelled(masker, spelling):
    secret = f"{token()}/=&-x9"
    masker.header("cookie", f'sid="{secret}"')
    assert STAND_IN_RE.search(masker.known(f"it is {SPELLINGS[spelling](secret)} today"))


def test_known_values_are_replaced_wherever_they_start(masker):
    first = token()
    longer = first + token()
    masker.header("cookie", f"a={first}; b={longer}")
    for before in range(12):
        shown = masker.known("." * before + longer + " " + first)
        assert first not in shown and masker.vault.fill(shown) == "." * before + longer + " " + first


RUNS = [
    "a", "9", '"', "'", "=", " ", "<", "\\", "\t", "\n", "-",
    "%22", "a=", 'token:"', "cookie", "cookie=", '"a":"', "<meta ", 'name="a",', "Bearer ",
    "&lt;meta ", "\\u003cinput a=\\u0022", "<meta a=&quot;", "&",
]


def _once(holds):
    """Whether it holds on one of five tries: a busy machine slows some measures, a slow program slows them all."""
    return any(holds() for _ in range(5))


def _least(work):
    times = []
    for _ in range(3):
        start = clock()
        work()
        times.append(clock() - start)
    return min(times)


@pytest.mark.parametrize("run", [*RUNS, pytest.param(secrets.token_urlsafe(3000), id="random")], ids=lambda run: repr(run[:10]))
def test_an_odd_text_takes_no_longer_than_an_ordinary_one(app_dir, run):
    ordinary = '{"id": 10492, "title": "Night nurse", "url": "https://a.example/jobs?page=2"},\n'

    def spent(unit, size):
        text = (unit * (size // len(unit) + 1))[:size]
        maskers = iter([Masker(Vault.create()) for _ in range(3)])  # what one measure learns would slow the next
        return _least(lambda: ((masker := next(maskers)).text(text, cookies=True), masker.known(text)))

    assert _once(lambda: spent(run, 40_000) < 3 * spent(run, 20_000) + 0.02)
    assert _once(lambda: spent(run, 40_000) < 12 * spent(ordinary, 40_000) + 0.02)


def test_a_long_word_is_read_once_when_looking_for_cookies():
    words = _least(lambda: _COOKIE_PAIR_RE.sub("", "word " * 80_000))
    assert _least(lambda: _COOKIE_PAIR_RE.sub("", "a" * 400_000)) < 5 * words + 0.02


@pytest.mark.parametrize(
    "name, form", [("Set-Cookie", "version={}; Path=/"), ("Authorization", "Bearer {}"), ("X-Api-Key", "{}"), ("Cookie", "path={}")]
)
@pytest.mark.parametrize(
    "written", [repr, json.dumps, lambda data: "const headers = " + json.dumps(data), lambda data: ": ".join(next(iter(data.items())))]
)
@pytest.mark.parametrize("letters", [True, False])
def test_headers_keep_their_meaning_in_a_dictionary(masker, name, form, written, letters):
    value = fake_secret("a7Q") * 2
    if letters:
        value = value.lower().translate(str.maketrans("0123456789", "ghijklmnop"))
    text = written({name: form.format(value)})
    shown = masker.known(text)
    assert value not in shown and masker.vault.fill(shown) == text
    for repeated in (json.dumps([value]), f"prefix{value}!"):
        assert value not in masker.known(repeated) and value not in masker.text(repeated)


@pytest.mark.parametrize("extra", [{"domain": "a.example"}, {}])
def test_a_browser_cookie_needs_no_special_name(masker, extra):
    value = fake_secret("").translate(str.maketrans("0123456789", "ghijklmnop"))
    item = {"name": "other", **extra, "value": value}
    data = {"cookies": [item]}
    assert value not in str(masker.json(data))
    assert value not in masker.known(json.dumps(data))
    if extra:
        assert value not in str(masker.json([item]))


def test_cookie_names_can_be_attributes(masker):
    first, second = fake_secret(), fake_secret()
    cookie = f"version={first}; path={second}"
    assert masker.header("Cookie", cookie).count("hidden_") == 2
    assert masker.header("Set-Cookie", cookie).endswith(f"; path={second}")


def test_set_cookie_attributes_are_not_cookies_in_command_output(masker):
    value = fake_secret()
    line = f"Set-Cookie: version={value}; Domain=shop.example; Path=/orders"
    assert masker.known(line).endswith("; Domain=shop.example; Path=/orders")


def test_a_cookie_list_read_by_a_script_needs_no_domain(masker):
    value = fake_secret()
    item = {"name": "other", "value": value}
    assert value not in str(masker.json([item], cookies=True))


@pytest.mark.parametrize("format_value", [lambda v: v + "\\", lambda v: "{" + v + "}!", lambda v: "[" + v + "]!"])
def test_json_passwords_are_strings_even_with_brackets_and_backslashes(masker, format_value):
    value = format_value(fake_secret("a7Q"))
    body = json.dumps({"password": value, "country": "FR"})
    shown = json.loads(masker.har({"log": {"entries": [{"request": {"postData": {"text": body}}}]}}))
    text = shown["log"]["entries"][0]["request"]["postData"]["text"]
    hold = json.loads(text)
    assert hold["country"] == "FR" and STAND_IN_RE.fullmatch(hold["password"]) and masker.vault.fill(hold["password"]) == value
    printed = format_value(fake_secret("a7Q")[:8])
    assert STAND_IN_RE.fullmatch(json.loads(masker.known(json.dumps({"password": printed})))["password"])


@pytest.mark.parametrize("name", ["password", "user%5Bpassword%5D", "user[password]", "user%5Bnew+password%5D"])
def test_the_password_of_a_form_is_kept_as_the_client_sends_it(masker, name):
    password = "Up" + secrets.token_hex(4) + "! é+1~*"
    for sent in (quote(password, safe=""), quote_plus(password), quote(password, safe="!~*"), quote_plus(password, safe="*").replace("~", "%7E")):
        shown = masker.text(f"user=alex&{name}={sent}&page=2")
        assert shown == f"user=alex&{name}={STAND_IN_RE.search(shown)[0]}&page=2"
        assert masker.vault.fill(STAND_IN_RE.search(shown)[0]) == password


def test_the_plus_of_a_token_in_an_address_is_no_space(masker):
    value = token() + "+" + token() + "=="
    shown = masker.text(f"https://a.example/feed?access_token={value.replace('=', '%3D')}")
    assert " " not in masker.vault.fill(shown) and value[:20] not in shown


@pytest.mark.parametrize("code", ['{"Authorization": "Bearer " + token}', "headers['authorization'] = 'JWT ' + key", "Authorization: Bearer"])
def test_the_scheme_alone_is_no_credential(masker, code):
    assert masker.known(code) == code and masker.text(code) == code
