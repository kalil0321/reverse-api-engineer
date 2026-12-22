"""What a run writes beside its client when generate_cli or generate_mcp is on."""

from __future__ import annotations

from pathlib import Path

import pytest

from reverse_api.base_engineer import configured_extras
from reverse_api.engineer import ClaudeEngineer


def engineer(tmp_path: Path, **kwargs) -> ClaudeEngineer:
    har = tmp_path / "har" / "r1" / "recording.har"
    har.parent.mkdir(parents=True)
    har.write_text('{"log": {"entries": []}}')
    return ClaudeEngineer(run_id="r1", har_path=har, prompt="the jobs api", output_dir=str(tmp_path), interactive=False, **kwargs)


def test_a_cli_and_an_mcp_server_are_asked_for_beside_the_client(tmp_path):
    eng = engineer(tmp_path, extras=("mcp", "cli"))
    instructions = eng._get_codegen_instructions()
    assert f"`{eng.scripts_dir}/cli.py`" in instructions and f"`{eng.scripts_dir}/mcp_server.py`" in instructions
    assert instructions.index("Command-line tool") < instructions.index("MCP server")  # in a set order, whatever the settings
    # The server reads; a change to the user's account needs an opt-in, and no credential leaves the .env.
    assert "MCP_ALLOW_WRITES" in instructions and "Never put a credential" in instructions
    assert "tools/list" in instructions  # and it is tested over stdio


def test_the_files_take_the_clients_language(tmp_path):
    instructions = engineer(tmp_path, extras=("cli", "mcp"), output_language="typescript")._get_codegen_instructions()
    assert "/cli.ts`" in instructions and "/mcp_server.ts`" in instructions and "@modelcontextprotocol/sdk" in instructions


def test_without_extras_only_the_client_is_asked_for(tmp_path):
    instructions = engineer(tmp_path)._get_codegen_instructions()
    assert "Command-line tool" not in instructions and "MCP server" not in instructions


def test_a_docs_run_writes_a_spec_only(tmp_path):
    eng = engineer(tmp_path, extras=("cli", "mcp"), output_mode="docs")
    assert eng.extras == () and "MCP server" not in eng._get_codegen_instructions()


@pytest.mark.parametrize(
    ("settings", "extras"),
    [({}, ()), ({"generate_cli": True}, ("cli",)), ({"generate_mcp": True, "generate_cli": True}, ("cli", "mcp")), ({"generate_mcp": "yes"}, ())],
)
def test_the_settings_turn_them_on(settings, extras):
    assert configured_extras(settings) == extras
