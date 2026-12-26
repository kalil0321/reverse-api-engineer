"""A credential a command prints with no name beside it, and the ordinary outputs that must not change."""

import asyncio
import base64
import json
import secrets
import string
import subprocess
import sys
import uuid

import pytest

from reverse_api.privacy.masking import Masker
from reverse_api.privacy.printed import ALL, ALONE, mask_for, options_for
from reverse_api.privacy.run import RunPrivacy
from reverse_api.privacy.shell import shell_command, wrapped
from reverse_api.privacy.vault import STAND_IN_RE, Vault

NAMING = """python - <<'EOF'
import re, requests
page = requests.get("https://a.example").text
print("meta:", re.findall(r'name="csrf-token" content="([^"]+)"', page))
EOF"""


@pytest.fixture
def masker(app_dir):
    vault = Vault.create()
    yield Masker(vault)
    vault.destroy()


def drawn(size=40):
    letters = string.ascii_letters + string.digits
    return "aB3" + "".join(secrets.choice(letters) for _ in range(size - 3))


@pytest.mark.parametrize(
    ("command", "options"),
    [
        (NAMING, [ALONE]),
        ("curl -sI https://a.example | grep -i set-cookie", [ALONE]),
        ("grep -o 'api_key.*' page.html", [ALONE]),
        ("python -c 'print(r.headers[\"Authorization\"])' < work/recording.har", [ALL, ALONE]),
        ("cat work/har/a.json", [ALL]),
        ("python api_client.py --page 2 | sort --key 2", []),
        ("python -c 'import requests; s = requests.Session(); print(s.get(u).json())'", []),
    ],
)
def test_a_command_says_how_its_output_is_masked(command, options):
    assert options_for(command) == options


@pytest.mark.parametrize("line", ["meta: ['{}']", "{}", "csrf {} (len 40)", "['{}', 200]", "<{}>", "value={}\nstatus: 200", "('{}',)"])
def test_a_value_alone_is_hidden_after_a_command_that_names_one(masker, line):
    secret = drawn()
    shown = mask_for(masker, options_for(NAMING))(line.format(secret))
    assert STAND_IN_RE.search(shown) and masker.vault.fill(shown) == line.format(secret)
    assert mask_for(masker, options_for(NAMING))(f"again {secret}!") != f"again {secret}!"  # it is known from now on


def _items():
    rows = [
        {
            "id": f"SKU-{1000 + at}", "slug": f"night-nurse-{at}-paris", "uuid": str(uuid.uuid4()), "ref": drawn(20), "price": 9.5 + at,
            "offerId": drawn(48),
            "gid": base64.b64encode(f"gid://shop/ProductVariant/{44_000_000 + at}".encode()).decode(), "image": f"https://a.example/i/{drawn(36)}.jpg?w=200",
        }
        for at in range(57)
    ]  # fmt: skip
    return json.dumps({"items": rows, "next": drawn(60), "page": 1})


ORDINARY = {
    "a list": _items,
    "a list of names alone": lambda: "\n".join(drawn(44) for _ in range(57)),
    "one record": lambda: f"first: {{'id': '{drawn(36)}', 'title': 'Lamp', 'cursor': '{drawn(50)}'}}\nuuid {uuid.uuid4()}",
    "a record in base64": lambda: base64.b64encode(f"gid://shop/Order/{secrets.randbelow(10**12)}?key=abc".encode()).decode(),
    "git log": lambda: "\n".join(f"commit {secrets.token_hex(20)}\nAuthor: Ana <ana@a.example>\n\n    fix: csrf-token\n" for _ in range(4)),
    "a lock file": lambda: f'"integrity": "sha512-{base64.b64encode(secrets.token_bytes(64)).decode()}",\n--hash=sha256:{secrets.token_hex(32)}',
    "pip install": lambda: "Collecting requests==2.32.5\n  Downloading https://files.example/packages/"
    f"{secrets.token_hex(2)}/{secrets.token_hex(30)}/requests-2.32.5-py3-none-any.whl (64 kB)\nSuccessfully installed certifi-2025.10.5",
    "a traceback": lambda: 'Traceback (most recent call last):\n'
    '  File "/tmp/work-3fA9/ApiClientV2Session3Test4Page5Final.py", line 12, in getAccessTokenFromPage2\n'
    '    token = soup.find("meta", {"name": "csrf-token"})["content"]\nKeyError: \'Authorization\'',
    "files of a build": lambda: f"/_next/static/{drawn(21)}/_buildManifest.js\nstatic/chunks/{drawn(40)}.js\nassets/{secrets.token_hex(20)}.css",
    "an address": lambda: f"GET https://a.example/p/{drawn(40)}/reviews 200 3.50 EUR 2026-12-25T10:00:00Z",
    "a captcha's public key": lambda: "sitekey 6L" + drawn(38),
    "names of the code": lambda: "X-Csrf-Token X-Api-Key2 getAccessTokenFromTheLoginPageOfTheSite2 ACME_API_KEY_FOR_THE_CATALOG_2",
}


@pytest.mark.parametrize("kind", ORDINARY)
def test_an_ordinary_output_stays_as_it_is(masker, kind):
    text = ORDINARY[kind]()
    assert mask_for(masker, options_for(NAMING))(text) == text


def test_both_ways_to_mask_a_command_use_it(app_dir, tmp_path):
    secret = drawn()
    command = f"echo csrf-token >/dev/null; echo \"meta: ['{secret}']\""
    hidden = RunPrivacy(tmp_path, tmp_path / "work", tmp_path / "recording.har")
    try:
        given = {"tool_name": "Bash", "tool_input": {"command": command}, "tool_response": {"stdout": f"meta: ['{secret}']"}}
        answer = asyncio.run(hidden.after_tool(given, None, None))
        assert secret not in json.dumps(answer) and "hidden_printed_" in json.dumps(answer)
        if sys.platform != "win32":
            other = Vault.create()
            line = wrapped(command, shell_command(other.path), "sh")
            done = subprocess.run(["sh", "-c", line], capture_output=True, text=True, timeout=60)
            other.destroy()
            assert secret not in done.stdout and "hidden_printed_" in done.stdout
    finally:
        hidden.close()
