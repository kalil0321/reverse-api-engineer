"""The tokens a page keeps in its own tags, in the HTML itself or in a text that quotes it."""

import base64
import html
import json
import secrets

import pytest

from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import STAND_IN_RE, Vault


@pytest.fixture
def masker(app_dir):
    vault = Vault.create()
    yield Masker(vault)
    vault.destroy()


def _slashes(text):
    return json.dumps(text).replace("/", "\\/")


def _as_go_writes(text):
    return json.dumps(text).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _as_php_writes(text):
    return "".join(f"\\u{ord(c):04X}" if c in "<>'&=+-" else "\\u0022" if c == '"' else c for c in text).join('""')


WRITTEN = {
    "HTML": lambda text: text,
    "JSON": json.dumps,
    "JSON in JSON": lambda text: json.dumps(json.dumps(text)),
    "JSON with its slashes escaped": _slashes,
    "JSON with its tags escaped": _as_go_writes,
    "JSON in JSON with its tags escaped": lambda text: _as_go_writes(_as_go_writes(text)),
    "JSON with every sign escaped": _as_php_writes,
    "JSON with every sign escaped, in JSON": lambda text: json.dumps(_as_php_writes(text)),
    "entities": html.escape,
    "entities in JSON": lambda text: json.dumps(html.escape(text)),
    "an attribute of another tag": lambda text: f'<iframe srcdoc="{html.escape(text)}"></iframe>',
}
READ = {
    "HTML": lambda text: text,
    "JSON": json.loads,
    "JSON in JSON": lambda text: json.loads(json.loads(text)),
    "JSON with its slashes escaped": json.loads,
    "JSON with its tags escaped": json.loads,
    "JSON in JSON with its tags escaped": lambda text: json.loads(json.loads(text)),
    "JSON with every sign escaped": json.loads,
    "JSON with every sign escaped, in JSON": lambda text: json.loads(json.loads(text)),
    "entities": html.unescape,
    "entities in JSON": lambda text: html.unescape(json.loads(text)),
    "an attribute of another tag": lambda text: html.unescape(text)[len('<iframe srcdoc="') : -len('"></iframe>')],
}
TAGS = [
    '<meta name="csrf-token" content="{}">',
    "<meta content='{}' name='csrf-token'/>",
    '<input type="hidden" name="authenticity_token" value="{}" />',
    '<INPUT type="hidden" name="SAMLResponse" value="{}">',
    "<meta name=csrf-token content={}>",
]


@pytest.mark.parametrize("shown", ["text", "known"])
@pytest.mark.parametrize("tag", TAGS)
@pytest.mark.parametrize("written", WRITTEN)
@pytest.mark.parametrize("ending", ["Q", "/+x=="])
def test_a_token_in_a_tag_is_hidden_however_the_page_is_quoted(masker, shown, tag, written, ending):
    secret = "a7" + "".join(secrets.choice("0123456789") + secrets.choice("abcdef") for _ in range(16)) + ending
    page = f'<head><title>Jobs & "more"</title>{tag}</head><p class="a">text</p>'
    text = WRITTEN[written](page.format(secret))
    masked = getattr(masker, shown)(text)
    read = READ[written](masked)
    (stand_in,) = {m[0] for m in STAND_IN_RE.finditer(read)}
    assert masker.vault.fill(stand_in) == secret and read == page.format(stand_in)


@pytest.mark.parametrize("shown", ["text", "known"])
def test_a_token_of_digits_and_few_letters_is_hidden(masker, shown):
    digits = "".join(secrets.choice("0123456789") for _ in range(30))
    secret = f"a7{digits[:12]}a{digits[12:20]}c{digits[20:]}/+x=="
    assert secret not in getattr(masker, shown)(TAGS[3].format(secret))


@pytest.mark.parametrize("value", ["2026-12-25T10:30:00.000+01:00", "20261225-103000-v2-1920x1080", "0.12.3456789-20261225103000"])
def test_a_date_or_a_version_in_a_program_stays(masker, value):
    program = f'<meta name="build" content="{value}"> const BUILD = "{value}"; {{"build": "{value}"}}'
    assert masker.known(program) == program


@pytest.mark.parametrize("written", WRITTEN)
def test_the_other_tags_of_a_page_stay(masker, written):
    page = '<meta name="viewport" content="width=device-width"><meta name="build" content="{}"><input name="q" value="{}">'
    text = WRITTEN[written](page.format(secrets.token_hex(20), base64.b64encode(secrets.token_bytes(20)).decode()))
    assert masker.text(text) == text and masker.known(text) == text
