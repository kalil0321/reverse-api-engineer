"""What a run writes beside its client when generate_cli or generate_mcp is on."""

from __future__ import annotations

from pathlib import Path

import pytest

from reverse_api.cli import runs as cli_runs
from reverse_api.engines.base import configured_extras
from reverse_api.engines.claude.engineer import ClaudeEngineer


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
    assert "Tools only read by default" in instructions and "Without that variable the server does not list it" in instructions
    assert "Never put a credential" in instructions and "Importing the client must run nothing" in instructions
    assert "notifications/initialized" in instructions and "tools/list" in instructions  # and it is tested over stdio
    assert "MCPServer" in instructions  # the Python SDK's 2.x name


def test_the_files_take_the_clients_language(tmp_path):
    instructions = engineer(tmp_path, extras=("cli", "mcp"), output_language="typescript")._get_codegen_instructions()
    assert "/cli.ts`" in instructions and "/mcp_server.ts`" in instructions and "@modelcontextprotocol/sdk" in instructions


def test_without_extras_only_the_client_is_asked_for(tmp_path):
    instructions = engineer(tmp_path)._get_codegen_instructions()
    assert "Command-line tool" not in instructions and "MCP server" not in instructions


@pytest.mark.parametrize("language", ["go", "java", "csharp", "c", "php", "ruby", "powershell"])
def test_a_client_another_program_cannot_import_gets_no_extras(tmp_path, language):
    eng = engineer(tmp_path, extras=("cli", "mcp"), output_language=language)
    assert eng.extras == () and "MCP server" not in eng._get_codegen_instructions()


def test_a_docs_run_writes_a_spec_only(tmp_path):
    eng = engineer(tmp_path, extras=("cli", "mcp"), output_mode="docs")
    assert eng.extras == () and "MCP server" not in eng._get_codegen_instructions()


@pytest.mark.parametrize(
    ("settings", "extras"),
    [({}, ()), ({"generate_cli": True}, ("cli",)), ({"generate_mcp": True, "generate_cli": True}, ("cli", "mcp")), ({"generate_mcp": "yes"}, ())],
)
def test_the_settings_turn_them_on(settings, extras):
    assert configured_extras(settings) == extras


@pytest.mark.parametrize("mode", ["engineer", "agent"])
def test_the_settings_reach_the_engine(tmp_path, monkeypatch, mode):
    from tests.test_cli_engines import ENGINES, har, run_engine

    engine = run_engine(tmp_path, monkeypatch, "claude", ENGINES[(mode, "claude")], generate_mcp=True, generate_cli=True)
    if mode == "engineer":
        cli_runs.run_engineer("run1", har_path=har(tmp_path), prompt="p", output_dir=str(tmp_path), interactive=False)
    else:
        cli_runs.run_auto_capture(
            prompt="p", url="https://jobs.example", model=None, output_dir=str(tmp_path),
            agent_provider="auto", interactive=False, headless=True,
        )
    assert engine.call_args.kwargs["extras"] == ("cli", "mcp", "receipt")
