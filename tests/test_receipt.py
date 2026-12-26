"""The section on permission and limits that ends a client's README."""

from __future__ import annotations

import pytest

from reverse_api.config import DEFAULT_CONFIG
from reverse_api.engines.base import configured_extras
from reverse_api.isolation import engineer as isolated
from tests.test_extras import engineer

TITLE = "**Permission and limits:**"


@pytest.mark.parametrize(
    "options",
    [{"output_language": language} for language in ("python", "javascript", "typescript", "go", "java", "csharp", "php", "ruby", "c", "powershell")]
    + [{"output_mode": "docs"}],
    ids=str,
)
def test_every_readme_ends_with_it(tmp_path, options):
    eng = engineer(tmp_path, extras=("receipt",), **options)
    instructions = eng._get_codegen_instructions()
    assert instructions.count(TITLE) == 1 and f"end `{eng.scripts_dir}/README.md`" in instructions
    assert eng.extras == ()  # it is no program beside the client


def test_the_agent_fills_it_in_and_leaves_the_users_permission_to_the_user(tmp_path):
    instructions = engineer(tmp_path, extras=("receipt",))._get_codegen_instructions()
    assert "You write it yourself, filled in" in instructions and "never a promise its code does not keep" in instructions
    assert "to confirm before you run it" in instructions and "Never write that the terms allow this use" in instructions


def test_the_setting_turns_it_off(tmp_path):
    assert "receipt" in configured_extras(DEFAULT_CONFIG)
    off = configured_extras({**DEFAULT_CONFIG, "generate_receipt": False})
    assert "receipt" not in off and TITLE not in engineer(tmp_path, extras=off)._get_codegen_instructions()


@pytest.mark.parametrize("language", ["python", "go"])
@pytest.mark.parametrize("wanted", [True, False])
def test_an_isolated_client_has_it_too(language, wanted):
    observed = {"observations": [{"url": "https://shop.example/api", "count": 1}]}
    system = isolated._messages("the prices", None, observed, language, wanted)[0]["content"]
    assert ("Permission and limits" in system) == wanted
    assert "requirements.txt" in system or language == "go"
