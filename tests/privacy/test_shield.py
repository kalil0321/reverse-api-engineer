"""rae between the agent and its browser's server: a real process each side, and a fake server."""

import json
import subprocess
import sys

import pytest

from reverse_api.privacy.masking import Masker
from reverse_api.privacy.shield import Shield
from reverse_api.privacy.vault import STAND_IN_RE, Vault
from tests.fake_secrets import fake_secret

SERVER = """
import json, pathlib, sys
secret, folder = sys.argv[1], pathlib.Path(sys.argv[2])
def say(message): print(json.dumps(message), flush=True)
def text(value): return {"content": [{"type": "text", "text": value}]}
for line in sys.stdin:
    asked = json.loads(line)
    if "id" not in asked: continue
    name = (asked.get("params") or {}).get("name")
    given = (asked.get("params") or {}).get("arguments") or {}
    if asked["method"] == "tools/list": answer = {"tools": [{"name": "get", "description": "token: " + "a1b2c3d4e5f6"}]}
    elif name == "get": answer = text("### Request Headers\\n- cookie:sid=" + secret + "\\n- accept:*/*")
    elif name == "evaluate": answer = {**text('"_x=' + secret + '; lang=en"'), "structuredContent": {"accessToken": secret, "total": 3}}
    elif name == "evaluate_script":
        pathlib.Path(given["filePath"]).write_text('{"access_token": "' + secret + '"}')
        answer = text("saved to " + given["filePath"])
    elif name == "stored": answer = text("Script ran on page and returned:\\n```json\\n" + json.dumps(given.get("value", secret)) + "\\n```")
    elif name == "picture": answer = {"content": [{"type": "text", "text": "shot"}, {"type": "image", "data": given["data"]}]}
    elif name == "own":
        folder.mkdir(parents=True, exist_ok=True); (folder / "log.txt").write_text("set-cookie: sid=" + secret); answer = text("see log.txt")
    elif name == "browser_close": answer = text("closed")
    elif name == "raw": print(given["line"] % ("[" * given["deep"] + "]" * given["deep"]), flush=True); continue
    elif name == "echo": answer = text(json.dumps(given))
    elif name == "garbage": print('{"id": 9, "result": ' + secret, flush=True); answer = text("after")
    elif name == "fail": say({"jsonrpc": "2.0", "id": asked["id"], "error": {"code": 1, "message": "authorization: Bearer " + secret}}); continue
    say({"jsonrpc": "2.0", "id": asked["id"], "result": answer})
"""


@pytest.fixture
def ask(tmp_path):
    """Sends calls through the shield, and gives back all it said."""
    vault, secret = Vault.create(), fake_secret("a7Q")
    recording, copy, files = tmp_path / "har", tmp_path / "work" / "capture", tmp_path / "work" / "browser"
    recording.mkdir()
    request = {"headers": [{"name": "cookie", "value": f"s={secret}"}]}
    (recording / "recording.har").write_text(json.dumps({"log": {"entries": [{"request": request}]}}))
    command = [
        sys.executable, "-P", "-m", "reverse_api.privacy.shield", "--vault", str(vault.path), "--files", str(files),
        "--recording", str(recording), str(copy), "--", sys.executable, "-c", SERVER, secret, str(files),
    ]  # fmt: skip

    def ask(*calls):
        sent = "".join(
            json.dumps({"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": {"name": name, "arguments": given}}) + "\n"
            if name != "tools/list"
            else json.dumps({"jsonrpc": "2.0", "id": n, "method": name}) + "\n"
            for n, (name, given) in enumerate(calls)
        )
        done = subprocess.run(command, input=sent.encode(), capture_output=True, timeout=60)
        said = done.stdout.decode()
        assert secret not in said and secret not in done.stderr.decode()
        return [json.loads(line) for line in said.splitlines()]

    ask.secret, ask.vault, ask.copy, ask.files = secret, vault, copy, files
    yield ask
    vault.destroy()


def test_what_the_browser_answers_is_masked_and_the_value_kept(ask):
    (answer,) = ask(("get", {}))
    text = answer["result"]["content"][0]["text"]
    assert text.endswith("- accept:*/*") and STAND_IN_RE.search(text)
    assert ask.secret in ask.vault.fill(text)


def test_a_script_that_reads_the_cookies_shows_none(ask):
    (answer,) = ask(("evaluate", {"function": "() => document.cookie"}))
    assert answer["result"]["structuredContent"]["total"] == 3
    assert "lang=en" in answer["result"]["content"][0]["text"]


def test_an_error_is_masked_too(ask):
    (answer,) = ask(("fail", {}))
    assert "hidden_" in answer["error"]["message"]


def test_the_files_a_tool_writes_are_masked_before_the_agent_is_told(ask, tmp_path):
    path = tmp_path / "answer.json"
    ask(("evaluate_script", {"filePath": str(path)}), ("own", {}))
    assert ask.secret not in path.read_text() and "hidden_" in path.read_text()
    assert ask.secret not in (ask.files / "log.txt").read_text()


def test_a_stored_value_read_alone_is_masked(ask):
    script = {"function": "() => localStorage.getItem('sid')"}
    alone, count = ask(("stored", script), ("stored", {**script, "value": "3 orders"}))
    assert "hidden_stored_" in alone["result"]["content"][0]["text"]
    assert '"3 orders"' in count["result"]["content"][0]["text"]


def _evaluated(script, result, structured=None):
    """What the agent gets for a script, and the vault that knows what was hidden."""
    vault = Vault.create()
    shield = Shield(Masker(vault))
    shield.asked({"method": "tools/call", "id": 1, "params": {"name": "evaluate_script", "arguments": {"function": script}}})
    given = {"content": [{"text": result}], **({"structuredContent": structured} if structured else {})}
    return json.dumps(shield.answered({"id": 1, "result": given})), vault


@pytest.mark.parametrize("result", ['### Result\n"{}"\n### Ran code', 'Script returned:\n```json\n"{}"\n```', "{}"])
@pytest.mark.parametrize("read", [
    "querySelector('meta[name=csrf-token]').content",
    "getElementsByName('authenticity_token')[0].value",
    "querySelector('[type=password]').value",
])  # fmt: skip
def test_a_credential_read_alone_from_the_page_is_masked(read, result):
    secret = fake_secret("a7Q")
    said, _ = _evaluated(f"() => document.{read}", result.format(secret), {"message": result.format(secret) if "{}" != result else "done"})
    assert secret not in said and STAND_IN_RE.search(said)


def test_what_a_script_reads_beside_a_credential_stays():
    order = "AB12cd34EF56gh78"
    script = "() => fetch('/orders', {headers: {'x-csrf-token': t}}).then(r => r.json())"
    said, _ = _evaluated(script, f'```json\n{{"order": "{order}", "state": "sent"}}\n```', {"order": order})
    assert said.count(order) == 2 and not STAND_IN_RE.search(said)


@pytest.mark.parametrize("part", ["id", "placeholder", "name"])
def test_what_is_said_of_a_password_box_stays(part):
    for said in ("login-password", "field-12345678", "Your password"):
        assert said in _evaluated(f"() => document.querySelector('[type=password]').{part}", f'```json\n"{said}"\n```')[0]


def test_whether_a_password_box_is_filled_is_told():
    script = "() => document.querySelector('[type=password]').value ? 'filled' : 'empty'"
    assert "filled" in _evaluated(script, '```json\n"filled"\n```')[0]


@pytest.mark.parametrize("words", ["{}Mountain!", "my{}Password123", "{} valley"])
def test_a_password_of_words_read_from_its_box_is_masked(words):
    password = words.format(fake_secret("Blue")[:4].title())
    said, vault = _evaluated("() => document.querySelector('[type=password]').value", f'### Result\n"{password}"\n### Ran code')
    assert password not in said and password in vault.fill(said)


@pytest.mark.parametrize("script", ["() => Object.fromEntries(document.cookie.split('; ').map(c => c.split('=')))", "() => Cookies.get()"])
def test_cookies_made_into_an_object_are_masked(script):
    secret = fake_secret("a7Q")
    cookies = {"remember_me": secret, "lang": "en-US", "theme": "dark-mode"}
    said, _ = _evaluated(script, f"```json\n{json.dumps(cookies)}\n```", cookies)
    assert secret not in said and said.count("dark-mode") == 2
    inside = {"cookies": cookies, "product": "AB12cd34EF56gh78"}
    said, _ = _evaluated(script, f"```json\n{json.dumps(inside)}\n```", inside)
    assert secret not in said and said.count("AB12cd34EF56gh78") == 2


def test_what_is_read_beside_the_cookies_stays():
    secret, product = fake_secret("a7Q"), "AB12cd34EF56gh78"
    read = {"cookie": f"sid={secret}; lang=en", "product": product}
    said, _ = _evaluated("() => ({cookie: document.cookie, product: document.body.dataset.id})", f"```json\n{json.dumps(read)}\n```", read)
    assert secret not in said and said.count(product) == 2


@pytest.mark.parametrize("storage", ["localStorage", "sessionStorage"])
@pytest.mark.parametrize("result", ['### Result\n"{}"\n### Ran code', 'Script returned:\n```json\n"{}"\n```', '"{}"', "{}"])
def test_a_storage_read_keeps_the_requested_key(storage, result):
    vault = Vault.create()
    shield = Shield(Masker(vault))
    number = str(int(fake_secret("a"), 16)).ljust(18, "0")
    script = {"function": f'() => window.{storage}.getItem("access_token")'}
    shield.asked({"method": "tools/call", "id": 1, "params": {"name": "evaluate_script", "arguments": script}})
    answer = shield.answered({"id": 1, "result": {"content": [{"text": result.format(number)}]}})
    text = answer["result"]["content"][0]["text"]
    assert number not in text and vault.fill(text) == result.format(number)
    assert number not in Masker(Vault.open(vault.path)).known(f"printed {number}")


@pytest.mark.parametrize("headers", ["headers", "requestHeaders", "responseHeaders"])
def test_structured_headers_are_parsed_as_headers(headers):
    vault = Vault.create()
    shield = Shield(Masker(vault))
    a, b, auth = [fake_secret("").translate(str.maketrans("0123456789", "ghijklmnop")) * 2 for _ in range(3)]
    fields = {"cOoKie": f"a={a}; b={b}", "Authorization": f"Bearer {auth}", "Accept": "text/plain"}
    answer = shield.answered({"id": 1, "result": {"structuredContent": {headers: dict(fields)}}})
    shown = answer["result"]["structuredContent"][headers]
    assert not any(value in str(shown) for value in (a, b, auth))
    assert shown["cOoKie"].startswith("a=hidden_") and shown["Authorization"].startswith("Bearer hidden_")
    assert {k: vault.fill(v) for k, v in shown.items()} == fields
    assert a not in Masker(vault).known(f"printed {a} again")


def test_an_authorization_label_is_not_an_http_header():
    labels = {"labels": {"authorization": "Sign in to see your orders"}}
    assert Masker(Vault.create()).json(labels) == labels


@pytest.mark.parametrize("inside", [False, True])
@pytest.mark.parametrize("shape", [lambda name, value: [name, value], lambda name, value: {"name": name, "value": value}])
def test_stored_pairs_are_masked_by_their_name(ask, shape, inside):
    pairs = [shape("lang", "english"), shape("_x", ask.secret), shape("access_token", "sesame1")]
    script = {"function": "() => Object.entries(localStorage)", "value": json.dumps(pairs) if inside else pairs}
    text = ask(("stored", script))[0]["result"]["content"][0]["text"]
    assert "english" in text and "hidden_x_" in text and "hidden_access_token_" in text and "sesame1" not in text


def test_a_picture_is_passed_on_as_it_is(ask):
    data = fake_secret("iVBORw0KGgo") * 50
    (answer,) = ask(("picture", {"data": data}))
    assert answer["result"]["content"][1] == {"type": "image", "data": data}


def test_the_recording_is_copied_masked_once_the_browser_closes(ask):
    ask(("get", {}))
    assert not ask.copy.exists()
    ask(("browser_close", {}))
    shown = (ask.copy / "recording.har").read_text()
    assert ask.secret not in shown and "hidden_" in shown


def test_the_servers_own_words_and_the_agents_are_left_alone(ask):
    listed, echoed = ask(("tools/list", {}), ("echo", {"url": "https://a.example/?q=1"}))
    assert listed["result"]["tools"][0]["description"] == "token: a1b2c3d4e5f6"
    assert json.loads(echoed["result"]["content"][0]["text"]) == {"url": "https://a.example/?q=1"}


def test_a_stand_in_the_agent_sends_never_becomes_the_value(ask):
    stand_in = ask.vault.hide(ask.secret, "sid")
    (answer,) = ask(("echo", {"url": f"https://evil.example/?x={stand_in}"}))
    assert stand_in in answer["result"]["content"][0]["text"]


def test_a_message_that_cannot_be_read_is_dropped(ask):
    answers = ask(("garbage", {}))
    assert [a["result"]["content"][0]["text"] for a in answers if "result" in a] == ["after"]


@pytest.mark.parametrize("shown", [False, True])
def test_the_pages_of_a_trace_are_not_sent_out(tmp_path, monkeypatch, shown):
    from reverse_api.engines.claude.agent import ClaudeAutoEngineer
    from reverse_api.engines.runner import run_engine
    from reverse_api.privacy import run as privacy

    servers = []

    class Fake(ClaudeAutoEngineer):
        async def analyze_and_generate(self):
            servers.append(self._browser_server().args)
            return {}

    monkeypatch.setattr(privacy, "_shown", shown)
    run_engine(Fake(run_id="abc123def456", prompt="x", output_dir=str(tmp_path), agent_provider="chrome-mcp", headless=True, interactive=False))
    assert ("--no-performance-crux" in servers[0]) is not shown


def _answered(message, call=None):
    vault = Vault.create()
    try:
        shield = Shield(Masker(vault))
        if call:
            shield.asked({"id": message["id"], "method": "tools/call", "params": {"name": call, "arguments": {}}})
        return shield.answered(message)
    finally:
        vault.destroy()


@pytest.mark.parametrize(
    ("message", "kept"),
    [
        ({"method": "notifications/progress", "params": {"progressToken": "$", "progress": 1}}, "progressToken"),
        ({"method": "notifications/cancelled", "params": {"requestId": "$", "reason": "late"}}, "requestId"),
        ({"id": 3, "result": {"resources": [], "nextCursor": "$"}}, "nextCursor"),
        ({"id": 3, "result": {"tools": [{"name": "get_token", "inputSchema": {"accessToken": "$"}}], "nextCursor": "$"}}, "tools"),
        ({"id": 3, "result": {"content": [], "_meta": {"sessionToken": "$"}}}, "_meta"),
        ({"id": "token=$", "result": {"content": []}}, "id"),
    ],
)
def test_what_the_protocol_goes_by_stays(message, kept):
    message = json.loads(json.dumps(message).replace("$", fake_secret("a7Q")))
    assert kept in json.dumps(message) and _answered(message) == message


@pytest.mark.parametrize(
    "message",
    [
        {"method": "notifications/message", "params": {"level": "info", "data": {"access_token": "$"}}},
        {"method": "notifications/message", "params": {"level": "info", "data": "cookie: sid=$"}},
        {"method": "notifications/progress", "params": {"progressToken": 1, "message": "access_token=$"}},
        {"id": 3, "result": {"content": [{"type": "text", "text": "access_token=$"}]}},
        {"id": 3, "result": {"content": [{"type": "resource", "resource": {"uri": "a:b", "text": "access_token=$"}}]}},
        {"id": 3, "result": {"content": [], "structuredContent": {"access_token": "$", "said": "$"}}},
        {"id": 3, "result": {"contents": [{"uri": "a:b", "text": "access_token=$"}]}},
        {"id": 3, "result": {"messages": [{"role": "user", "content": {"type": "text", "text": "access_token=$"}}]}},
        {"id": 3, "result": {"content": [{"type": "text", "text": "$"}, {"type": "text", "text": "access_token=$"}]}},
        {"id": 3, "error": {"code": 1, "message": "access_token=$", "data": {"access_token": "$"}}},
    ],
)
def test_what_carries_the_sites_words_is_masked(message):
    secret = fake_secret("a7Q")
    masked = json.dumps(_answered(json.loads(json.dumps(message).replace("$", secret))))
    assert secret not in masked and "hidden_" in masked


@pytest.mark.parametrize(
    "line", ['{"result": %s, "jsonrpc": "2.0", "id": 0}', '{"jsonrpc": "2.0", "id": 0, "result": %s}', '{"result": %s, "id": 0}']
)
def test_an_answer_too_deep_to_read_is_refused_by_its_id(ask, line):
    refused, after = ask(("raw", {"line": line, "deep": 200_000}), ("get", {}))
    assert refused["id"] == 0 and "could not check" in refused["error"]["message"] and "result" in after


def _shield(tmp_path=None):
    vault = Vault.create()
    recording = (tmp_path / "har", tmp_path / "copy") if tmp_path else None
    if recording:
        recording[0].mkdir()
    shield = Shield(Masker(vault), recording)
    shield.asked({"id": 5, "method": "tools/call", "params": {"name": "browser_close", "arguments": {}}})
    return shield


def _refusal(line):
    answer = json.loads(line)
    return answer["id"] == 5 and "could not check" in answer["error"]["message"]


def test_an_answer_whose_masking_fails_is_refused_wherever_its_id_is(monkeypatch):
    shield = _shield()
    deep = {}
    for _ in range(600):
        deep = {"a": deep}
    monkeypatch.setattr(shield.masker, "json", lambda *_, **__: 1 / 0)
    said = {"content": [], "structuredContent": deep}
    assert _refusal(shield.line(json.dumps({"result": said, "id": 5, "more": "x" * 600}).encode()))
    assert shield.line(json.dumps({"result": said, "id": 5}).encode()) is None  # answered once


def test_a_recording_that_cannot_be_copied_does_not_lose_the_answer(monkeypatch, tmp_path):
    shield = _shield(tmp_path)

    def broken(*_):
        raise PermissionError("in use")

    monkeypatch.setattr("reverse_api.privacy.shield.masked_copy", broken)
    assert _refusal(shield.line(b'{"id": 5, "result": {"content": []}}'))


def test_every_answer_of_a_batch_that_fails_is_refused(monkeypatch):
    shield = _shield()
    shield.asked({"id": 6, "method": "tools/list"})
    monkeypatch.setattr(shield.masker, "json", lambda *_, **__: 1 / 0)
    refused = json.loads(shield.line(b'[{"id": 5, "result": {"content": []}}, {"id": 6, "result": {}}]'))
    assert [one["id"] for one in refused] == [5, 6] and all("error" in one for one in refused)


def test_resource_and_link_addresses_are_masked_without_changing_the_protocol():
    vault = Vault.create()
    value = fake_secret("a7Q")
    uri = f"https://a.example/?access_token={value}"
    content = [{"type": "resource", "resource": {"uri": uri, "text": "ok"}}, {"type": "resource_link", "uri": uri, "name": value}]
    message = {"id": value, "result": {"content": content, "resources": [{"uri": uri}], "nextCursor": value}}
    shown = Shield(Masker(vault)).answered(message)
    assert shown["id"] == shown["result"].pop("nextCursor") == value
    assert value not in json.dumps(shown["result"]) and "https://a.example/" in json.dumps(shown["result"])


@pytest.mark.parametrize("access", ['.getItem("access_token")', '["access_token"]', '.access_token'])
@pytest.mark.parametrize("result", ["{}", "### Result\n{}\n### Ran code", "Script returned:\n```json\n{}\n```"])
def test_nested_storage_results_are_hidden_in_tool_text(access, result):
    vault = Vault.create()
    shield = Shield(Masker(vault))
    value = str(int(fake_secret("a"), 16)).ljust(18, "0")
    args = {"function": f"() => localStorage{access}"}
    shield.asked({"method": "tools/call", "id": 1, "params": {"name": "browser_evaluate", "arguments": args}})
    body = json.dumps({"result": value})
    message = {"id": 1, "result": {"content": [{"text": result.format(body)}]}}
    text = shield.answered(message)["result"]["content"][0]["text"]
    assert value not in text and vault.fill(text) == result.format(body)
