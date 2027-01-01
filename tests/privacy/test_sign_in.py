"""The address and the password of a sign-in, learnt from the request that sends them and hidden everywhere else."""

import base64
import json
import secrets
from urllib.parse import quote, urlencode

import pytest

from reverse_api.privacy.capture import mask_in_place, masked_file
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
    "pass": lambda e, p: posted(urlencode({"user[email]": e, "user[pass]": p}), FORM),
    "pass by name": lambda e, p: posted(json.dumps([{"name": "email", "value": e}, {"name": "pass", "value": p}])),
    "as jquery": lambda e, p: posted(f"email={quote(e)}&password=" + quote(p, safe="!*'()").replace("%20", "+"), FORM),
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


def sent_to(url, body, mime="application/json"):
    request = posted(body if isinstance(body, str) else json.dumps(body), mime)
    request["request"]["url"] = url
    return request


LOGIN, GRAPHQL = "https://www.shop.test/login", "https://www.shop.test/graphql"
SHAPES = {
    **{
        f"{user} and {name}": lambda e, p, user=user, name=name: [sent_to("https://www.shop.test/api", {user: e, name: p})]
        for user, name in [
            ("courriel", "motDePasse"), ("identifiant", "mdp"), ("email", "mot_de_passe"), ("email", "passwort"), ("benutzer", "kennwort"),
            ("correo", "contraseña"), ("usuario", "clave"), ("email", "senha"), ("email", "wachtwoord"), ("email", "haslo"),
            ("loginName", "loginPwd"), ("userName", "userPass"), ("user", "psw"), ("ctl00$Main$txtUser", "ctl00$Main$txtPwd"),
        ]
    },
    "json in a form": lambda e, p: [sent_to(LOGIN, urlencode({"data": json.dumps({"email": e, "password": p})}), FORM)],
    "json in json": lambda e, p: [sent_to(LOGIN, {"payload": json.dumps({"email": e, "mdp": p})})],
    "xml": lambda e, p: [sent_to(LOGIN, f"<login><email>{e}</email><password>{p}</password></login>", "application/xml")],
    "soap": lambda e, p: [sent_to(LOGIN, f'<m:Login><m:User>{e}</m:User><m:Password xsi:type="string">{p}</m:Password></m:Login>', "text/xml")],
    "xml attributes": lambda e, p: [sent_to(LOGIN, f'<login user="{e}" password="{p}"/>', "text/xml")],
    "graphql": lambda e, p: [sent_to(GRAPHQL, {"query": f'mutation {{ signIn(email: "{e}", password: "{p}") {{ token }} }}'})],
    "raw graphql": lambda e, p: [sent_to(GRAPHQL, f'mutation {{ signIn(email: "{e}", password: "{p}") {{ token }} }}', "application/graphql")],
    "a list": lambda e, p: [sent_to("https://www.shop.test/fr/sign-in", [e, p, "/dashboard"], "text/plain")],
    "a list for a method": lambda e, p: [sent_to("https://www.shop.test/rpc", {"method": "userLogin", "params": [e, p]})],
    "two steps": lambda e, p: [sent_to("https://www.shop.test/api/lookup", {"value": e}), sent_to("https://id.shop.test/check", {"password": p})],
}


@pytest.mark.parametrize("requests_of", SHAPES.values(), ids=SHAPES)
@pytest.mark.parametrize("password", ["sunshine", "River42!{}"])
def test_the_ways_sites_send_a_sign_in(masker, requests_of, password):
    email, password = f"{word()}@site.test", password.format(word(5))
    seen = json.dumps(shown(masker, *requests_of(email, password), answered({"hello": email})), ensure_ascii=False)
    seen += masker.known(f"SITE_PASSWORD={password}\n") + masker.known(f'sent {{"password": "{password}"}}\n')
    assert email not in seen and quote(email) not in seen and password not in seen and quote(password) not in seen
    assert {email, password} <= {masker.vault.fill(one) for one in STAND_IN_RE.findall(seen)}


@pytest.mark.parametrize("path", [
    "/api/auth/send-code", "/idp/idx/identify", "/u/login/identifier", "/v1/client/signIns", "/auth/magic-link", "/users/password",
])
def test_an_address_alone_signs_in_where_the_site_does(masker, path):
    email = address()
    assert email not in json.dumps(shown(masker, sent_to(f"https://www.shop.test{path}", {"email": email}), answered({"hello": email})))


def test_a_common_word_stays_under_another_name(masker):
    body = {"pass": "monthly", "renewalPeriod": "monthly", "user": address(), "tags": [{"plan": "monthly"}]}
    sent = json.loads(shown(masker, sent_to(LOGIN, body))[0]["request"]["postData"]["text"])
    assert STAND_IN_RE.fullmatch(sent["pass"]) and sent["renewalPeriod"] == sent["tags"][0]["plan"] == "monthly"
    element = "<a><password><![CDATA[monthly]]></password><plan>monthly</plan></a>"
    xml = shown(masker, sent_to(LOGIN, element, "text/xml"))[0]["request"]["postData"]["text"]
    assert "<plan>monthly</plan>" in xml and "[monthly]" not in xml


def test_an_import_of_accounts_is_no_sign_in(masker):
    people = [{"email": f"{word()}{at}@site.test"} for at in range(300)]
    request = sent_to("https://www.shop.test/api/import", {"password": word(5), "people": people})
    assert json.loads(shown(masker, request)[0]["request"]["postData"]["text"])["people"] == people


def test_a_basic_header_teaches_what_it_holds(masker):
    email, password = address(), word(5)
    request = sent_to("https://www.shop.test/api", "")
    request["request"]["headers"] = [{"name": "Authorization", "value": "Basic " + base64.b64encode(f"{email}:{password}".encode()).decode()}]
    assert email not in json.dumps(shown(masker, request, answered({"hello": email}))) and masker.vault.knows(password)


@pytest.mark.parametrize("path, body", [
    ("/contact", {"email": "{}", "message": "hello"}), ("/team/invite", {"email": "{}", "role": "viewer"}), ("/rows", ["{}", "viewer"]),
    ("/catalog_in_stock", {"supplier": "{}"}), ("/designing", {"owner": "{}"}), ("/authors", {"email": "{}"}), ("/login", ["/dashboard", "fr"]),
    ("/graphql", {"query": '{{ user(email: "{}") {{ id }} }}'}), ("/productos", {"clave": "tornillo"}), ("/passes", {"seasonPass": "monthly"}),
    ("/reportes", {"clienteId": 7, "usuarioId": 8, "columnas": [{"clave": "tornillo"}]}), ("/carrito", {"productoId": 12345678}),
    ("/labels", {"passwort": "Passwort eingeben"}), ("/orders", "<order><email>{}</email><note>blue</note></order>"),
])
def test_what_is_no_sign_in_stays(masker, path, body):
    email = address()
    body = (body if isinstance(body, str) else json.dumps(body)).replace("{}", email).replace("{{", "{").replace("}}", "}")
    people = answered([{"email": email, "plan": "monthly", "part": "tornillo", "role": "viewer", "clave": 12345678}])
    assert not STAND_IN_RE.search(json.dumps(shown(masker, sent_to(f"https://www.shop.test{path}", body), people)))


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


@pytest.mark.parametrize("already", ["", "LOGIN_JSON=\n", "LOGIN_JSON='{}'\n", """LOGIN_JSON='{"email": "", "password": "%s"}'\n"""])
def test_a_new_value_is_not_written_as_another_line_has_it(masker, tmp_path, already):
    email, password, env = address(), word(5), tmp_path / ".env"
    link = f"LINK=https://site.example/of/{quote(email)}\n"
    env.write_text(link + already.replace("%s", password) + "PATH_2=/orders\n")
    masker.vault.env_file = env
    masker.vault.refresh()
    hidden = json.loads(shown(masker, posted(json.dumps({"email": email, "password": password})))[0]["request"]["postData"]["text"])
    where = {"LINK_2": "https://site.example/?email=", "PATH_2": "/orders?of="}
    env.write_text(f"{link}LOGIN_JSON='{json.dumps(hidden)}'\n" + "".join(f"{key}={text}{hidden['email']}\n" for key, text in where.items()))
    assert EnvFiller(masker.vault, env).stop() == []
    lines = dict(line.split("=", 1) for line in env.read_text().splitlines())
    assert json.loads(lines["LOGIN_JSON"].strip("'")) == {"email": email, "password": password}
    assert {key: lines[key] for key in where} == {key: text + quote(email) for key, text in where.items()}


def test_a_request_kept_in_base64_teaches_too(masker):
    email, password = address(), word(5)
    body = base64.b64encode(json.dumps({"email": email, "password": password}).encode()).decode()
    masked = shown(masker, posted(body, encoding="base64"))[0]["request"]["postData"]["text"]
    assert masker.vault.knows(email) and email.encode() not in base64.b64decode(masked)


@pytest.mark.parametrize("name", ["login.network-request", "request.txt"])
def test_a_request_the_browser_saves_teaches_too(masker, tmp_path, name):
    email, password, path = address(), word(5), tmp_path / name
    body = json.dumps({"email": email, "pass": password})
    path.write_text(body if name.endswith("request") else f"[POST] https://site.example/login => [200]\n  Request body: {body}\n")
    assert mask_in_place(path, masker)
    assert email not in path.read_text() and password not in path.read_text()


@pytest.mark.parametrize("row", [{"hasPassword": 0}, {"hasPassword": 1}, {"pass": "30-day"}, {"season_pass": "monthly"}, {"zone": 3}])
def test_people_in_an_answer_stay(masker, row):
    data = {"email": address(), "zone": 3, **row}
    signed_in(masker)
    assert json.loads(shown(masker, answered(data))[0]["response"]["content"]["text"])["email"] == data["email"]


@pytest.mark.parametrize("password", ["sunshine", "482133", "Zx9!{}", "{}"])
@pytest.mark.parametrize("form", [
    "{address}:{token}", "{token}:{address}", "{password}:{token}", "{token} {password}", '{{"password":"{password}","key":"{token}"}}',
])
def test_a_saved_credential_that_holds_the_sign_in_goes_whole(masker, tmp_path, password, form):
    password, token = password.format(word()), secrets.token_urlsafe(12)
    email = f"{word()}+tag@site.test"  # a saved value with "example" in it is one to fill in
    held = f"API_AUTH='{form.format(address=email, password=password, token=token)}'\n"
    masker.vault.env_file = tmp_path / ".env"
    masker.vault.env_file.write_text(held)
    signed_in(masker, email, password)
    masker.vault.refresh()
    masked = masker.known(held)
    assert token not in masked and email not in masked and masker.vault.fill(masked) == held


@pytest.mark.parametrize("path", ["./sessions/{}.json", "cache/{}_cookies.json", "cookies_{}.txt", "session-{}.har.gz"])
def test_the_address_is_hidden_in_the_name_of_a_file(masker, path):
    signed_in(masker, email := address())
    assert email not in masker.known(f"Saved to {path.format(email)}\n")


def test_other_addresses_stay_after_a_sign_in(masker):
    email, _ = signed_in(masker)
    for text in ("b" + email, "a." + email, email + ".uk", "support@site.example"):
        assert masker.text(text) == masker.known(text) == text
    for text in ("%3D" + quote(email), "\\n" + email, f"<{email}>", email + ".", email.replace("@", "&#64;")):
        assert STAND_IN_RE.search(masker.known(text))


@pytest.mark.parametrize("password", ["2019", "blue", "a", "pass", "purple", "sunshine"])
def test_a_common_password_is_hidden_in_its_own_place_only(masker, password):
    signed_in(masker, password=password)
    data = json.dumps({"id": password, "sku": f"ABC-{password}-L", "created": f"{password}-12-01"})
    prose = f"a {password} day"
    assert masker.text(data) == data and masker.known(prose) == masker.text(prose) == prose
    for text in (f'"{password}"', f"password: {password} (old)", f"password: {password} [ok]"):  # as jq prints it, as a log has it
        assert masker.vault.hide(password, "password") in masker.known(text)
    for name in ("SITE_PASSWORD", "SITE_PW", "ACME_LOGIN"):
        assert masker.known(f"{name}={password}") == f"{name}={masker.vault.hide(password, 'password')}"


@pytest.mark.parametrize("source", [
    "def login(email, password=None):\n    password = password or os.environ['SITE_PASSWORD']\n",
    "form.onsubmit = e => { var password=e.target.value; let pass=1; send(pass); }",
    "requests.post(url, data={'email': email, 'password': password})\n",
    "if(x){return n[this._key]=t,this}function a(){return this._userToken=e}",
])
def test_code_stays_as_it_is(masker, source):
    signed_in(masker)
    assert masker.known(source) == source


def test_a_common_password_is_hidden_before_a_new_section(masker):
    signed_in(masker, password="sunshine")
    assert "sunshine" not in masker.known("[auth]\npassword = sunshine\n\n[http]\ntimeout = 15\n")
    for line in ("password: sunshine => 401 Unauthorized", "input (type=password): sunshine", "password=sunshine="):
        assert "sunshine" not in masker.known(line)


@pytest.mark.parametrize("password, source", [
    ("data", 'def login(email, password):\n    data = {"email": email}\n    return data\n'),
    ("password", 'password = password or os.getenv("SITE_PASSWORD")\ndata = {"email": email, "password": password}\n'),
    ("form", 'login(password=form.get("word"))\n'),
    ("secret", 'const {password:secret=""}=config;'),
])
def test_code_that_uses_the_word_of_the_password_stays(masker, password, source):
    signed_in(masker, password=password)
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
    lambda e, p: "### Request Body\n" + multipart({"email": e, "pass": p}),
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


@pytest.mark.parametrize(
    "mime, body",
    [
        ("application/xml", lambda e, p: f"<login><email>{e}</email><password>{p}</password></login>"),
        ("text/plain", lambda e, p: json.dumps([e, p, "/dashboard"])),
    ],
)
def test_a_base64_sign_in_body_hides_its_password(masker, mime, body):
    email, password = address(), "sunshine"
    encoded = base64.b64encode(body(email, password).encode()).decode()
    out = shown(masker, posted(encoded, mime, encoding="base64"))[0]["request"]["postData"]["text"]
    decoded = base64.b64decode(out).decode()
    assert email not in decoded and password not in decoded
    assert password in {masker.vault.fill(one) for one in STAND_IN_RE.findall(decoded)}


@pytest.mark.parametrize("field", ["pass", "senha", "mot_de_passe"])
def test_a_multipart_sign_in_with_extra_part_headers_hides_its_password(masker, field):
    email, password = address(), "sunshine"
    form = (
        f'--b\r\nContent-Disposition: form-data; name="email"\r\nContent-Type: text/plain\r\n\r\n{email}\r\n'
        f'--b\r\nContent-Disposition: form-data; name="{field}"\r\nContent-Type: text/plain\r\n\r\n{password}\r\n'
        "--b--\r\n"
    )
    har_out = shown(masker, posted(form, "multipart/form-data; boundary=b"))[0]["request"]["postData"]["text"]
    assert email not in har_out and password not in har_out

    live = Masker(Vault.create())
    given = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "### Request Body\n" + form}]}}
    shield_out = Shield(live).line(json.dumps(given).encode()).decode()
    assert email not in shield_out and password not in shield_out
