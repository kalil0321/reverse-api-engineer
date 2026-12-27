"""The address and the password of a sign-in, learnt from the request that sends them and hidden everywhere else."""

import json
from urllib.parse import quote, urlencode

import pytest

from reverse_api.privacy.capture import masked_file
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.shield import Shield
from reverse_api.privacy.vault import STAND_IN_RE, EnvFiller, Vault
from tests.fake_secrets import fake_secret


@pytest.fixture
def masker(app_dir):
    return Masker(Vault.create())


def word(size=8):
    return fake_secret("z").translate(str.maketrans("0123456789", "ghijklmnop"))[:size]


def address():
    return word() + "+tag@site.example"


def posted(text, mime="application/json", **more):
    return {"request": {"method": "POST", "url": "https://site.example/login", "postData": {"mimeType": mime, "text": text, **more}}}


def answered(data):
    return {"response": {"content": {"mimeType": "application/json", "text": json.dumps(data)}}}


def shown(masker, *entries):
    return json.loads(masker.har({"log": {"entries": json.loads(json.dumps(entries))}}))["log"]["entries"]


def signed_in(masker, email=None, password=None):
    email, password = email or address(), password or word(4)
    shown(masker, posted(json.dumps({"email": email, "password": password})))
    return email, password


def multipart(fields):
    parts = (f'--b\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n' for name, value in fields.items())
    return "".join(parts) + "--b--\r\n"


FORM = "application/x-www-form-urlencoded"
REQUESTS = {
    "json": lambda e, p: posted(json.dumps({"email": e, "password": p})),
    "either": lambda e, p: posted(json.dumps({"emailOrUsername": e, "password": p})),
    "graphql": lambda e, p: posted(json.dumps({"query": "mutation {}", "variables": {"input": {"login": e, "credentials": {"pwd": p}}}})),
    "json in json": lambda e, p: posted(json.dumps({"body": json.dumps({"identifier": e, "password": p})})),
    "pairs": lambda e, p: posted(json.dumps([{"name": "username", "value": e}, {"name": "password", "value": p}])),
    "form": lambda e, p: posted(urlencode({"user[email]": e, "next": "", "x": "2", "user[password]": p}), FORM),
    "password first": lambda e, p: posted(urlencode({"password": p, "user[email]": e}), FORM),
    "params": lambda e, p: posted("", FORM, params=[{"name": "username", "value": e}, {"name": "pass", "value": p}]),
    "multipart": lambda e, p: posted(multipart({"email": e, "password": p}), "multipart/form-data; boundary=b"),
    "address": lambda e, p: {"request": {"url": "/login", "queryString": [{"name": "email", "value": e}, {"name": "password", "value": p}]}},
}


@pytest.mark.parametrize("request_of", REQUESTS.values(), ids=REQUESTS)
@pytest.mark.parametrize("password", ["{}", "#Pass{}", "Password{}!", "{}1()", "${}", "a%b&{}=", "é {}"], ids=lambda form: form.format("word"))
def test_a_request_teaches_what_signs_in(masker, request_of, password):
    email, password = address(), password.format(word(5))
    earlier = answered({"hello": email, "link": f"/users?email={quote(email)}"})
    seen = json.dumps(shown(masker, earlier, request_of(email, password)), ensure_ascii=False)
    later = Masker(Vault.open(masker.vault.path))
    for file in (json.dumps({"email": email, "password": password}), f"SITE_EMAIL={email}\nSITE_PASSWORD='{password}'"):
        seen += later.known(file)
    assert email not in seen and quote(email) not in seen and password not in seen
    assert {email, password} <= {masker.vault.fill(one) for one in STAND_IN_RE.findall(seen)}


@pytest.mark.parametrize("password", ["a", "8", "blue", "2019", "%21!"])
@pytest.mark.parametrize("held", ["", "PORT=80\n", "LINK=https://site.example/?email={}\n", "EMAIL={}\n"])
def test_the_env_gets_the_values_themselves(masker, tmp_path, password, held):
    email, env = address(), tmp_path / ".env"
    env.write_text(held.format(quote(email)))
    masker.vault.env_file = env
    masker.vault.refresh()
    fields = json.loads(shown(masker, posted(json.dumps({"email": email, "password": password})))[0]["request"]["postData"]["text"])
    env.write_text(env.read_text() + f"SITE_EMAIL={fields['email']}\nSITE_PASSWORD={fields['password']}\n")
    assert EnvFiller(masker.vault, env).stop() == []
    assert env.read_text() == held.format(quote(email)) + f"SITE_EMAIL={email}\nSITE_PASSWORD={password}\n"


@pytest.mark.parametrize("row", [{"hasPassword": 0}, {"hasPassword": 1}, {"pass": "30-day"}, {"season_pass": "monthly"}, {"zone": 3}])
def test_people_in_an_answer_stay(masker, row):
    data = {"email": address(), "zone": 3, **row}
    signed_in(masker)
    assert json.loads(shown(masker, answered(data))[0]["response"]["content"]["text"])["email"] == data["email"]


def test_other_addresses_stay_after_a_sign_in(masker):
    email, _ = signed_in(masker)
    for text in ("b" + email, "a." + email, email + ".uk", "support@site.example"):
        assert masker.text(text) == masker.known(text) == text
    for text in ("%3D" + quote(email), "\\n" + email, f"<{email}>", email + ".", email.replace("@", "&#64;")):
        assert STAND_IN_RE.search(masker.known(text))


@pytest.mark.parametrize("password", ["2019", "blue", "a", "pass"])
def test_a_common_password_is_hidden_in_its_own_place_only(masker, password):
    signed_in(masker, password=password)
    data = json.dumps({"id": password, "sku": f"ABC-{password}-L", "created": f"{password}-12-01"})
    for text in (data, f"YEAR={password}\nCOLOR={password}\n", f"a {password} day"):
        assert masker.known(text) == masker.text(text) == text
    assert password not in masker.known(f"SITE_PASSWORD={password}").removeprefix("SITE_PASSWORD=").replace("hidden_password", "")


@pytest.mark.parametrize("source", [
    "def login(email, password=None):\n    password = password or os.environ['SITE_PASSWORD']\n",
    "form.onsubmit = e => { var password=e.target.value; let pass=1; send(pass); }",
    "requests.post(url, data={'email': email, 'password': password})\n",
    "if(x){return n[this._key]=t,this}function a(){return this._userToken=e}",
])
def test_code_stays_as_it_is(masker, source):
    signed_in(masker)
    assert masker.known(source) == source


def test_a_masked_json_file_keeps_its_lines(masker, tmp_path):
    _, password = signed_in(masker)
    text = f'{{\n  "password": "{password}", "sizes": [10, 25],\n  "né": 1.50, "on": true,\n\n  "region": "Paris"\n}}\n'
    source, copy = tmp_path / "a.json", tmp_path / "b.json"
    source.write_text(text, encoding="utf-8")
    masked_file(source, copy, masker, masker.known)
    assert copy.read_text(encoding="utf-8") == text.replace(password, masker.vault.hide(password, "password"))


@pytest.mark.parametrize("body", [
    lambda e, p: "### Request Body\n" + json.dumps({"email": e, "password": p}) + "\n### Response Headers\n- a: b",
    lambda e, p: f"[POST] https://site.example/login => [200]\n  Request body: {urlencode({'email': e, 'password': p})}\n",
])
def test_a_request_the_browser_prints_teaches_too(masker, body):
    email, password = address(), "#" + word(5)
    given = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": body(email, password) + f"Hello {email}"}]}}
    seen = Shield(masker).line(json.dumps(given).encode()).decode()
    assert email not in seen and quote(email) not in seen and password not in seen and quote(password) not in seen


def test_a_password_sent_as_a_number_is_hidden(masker):
    body = {"email": address(), "password": 347}
    text = shown(masker, posted(json.dumps(body)))[0]["request"]["postData"]["text"]
    assert masker.vault.fill(json.loads(text)["password"]) == "347" and body["email"] not in text
