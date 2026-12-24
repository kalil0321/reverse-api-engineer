"""Tests for the stdio MCP server that gives Codex the report_client_verified tool."""

from __future__ import annotations

import io
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from reverse_api.checks import server as verification_mcp
from reverse_api.checks.client import ClientCheck
from reverse_api.checks.server import ALREADY_RECORDED, DESCRIPTION, RECORDED, TOOL, serve, server_config


@pytest.fixture(autouse=True)
def client(tmp_path, monkeypatch):
    path = tmp_path / "client" / "api_client.py"
    path.parent.mkdir()
    path.write_text("print(1)\n")
    monkeypatch.chdir(path.parent)
    return path


def ask(*messages: dict[str, Any], check: ClientCheck | None = None) -> list[dict[str, Any]]:
    out = io.StringIO()
    check = check or ClientCheck(Path.cwd() / "api_client.py", None, has_browser=False)
    serve(io.StringIO("".join(json.dumps(m) + "\n" for m in messages)), out, check)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def call(msg_id: int) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "method": "tools/call", "params": {"name": TOOL, "arguments": {"summary": "200 OK"}}}


def test_it_introduces_itself_in_the_clients_protocol_version():
    [reply] = ask({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}})
    assert reply["id"] == 1 and reply["result"]["protocolVersion"] == "2025-11-25"
    assert reply["result"]["capabilities"] == {"tools": {}}


def test_it_lists_the_one_tool_claude_also_has():
    [reply] = ask({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    [tool] = reply["result"]["tools"]
    assert tool["name"] == TOOL and tool["description"] == DESCRIPTION
    assert "required" not in tool["inputSchema"]


def test_a_second_report_is_acknowledged_without_counting_again():
    replies = ask(call(1), call(2))
    assert [r["result"]["content"][0]["text"] for r in replies] == [RECORDED, ALREADY_RECORDED]


def test_notifications_get_no_reply_and_unknown_requests_an_error():
    replies = ask(
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 7, "method": "resources/list"},
        {"jsonrpc": "2.0", "id": 8, "method": "ping"},
    )
    assert replies[0]["id"] == 7 and replies[0]["error"]["code"] == -32601
    assert replies[1] == {"jsonrpc": "2.0", "id": 8, "result": {}}


@pytest.mark.parametrize("params", [[], ["x"], "text", 42, True])
def test_non_object_params_are_ignored_instead_of_crashing_the_server(params: Any):
    replies = ask(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": params},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params},
        call(4),
    )
    assert [reply["id"] for reply in replies] == [1, 2, 3, 4]
    assert replies[0]["result"]["protocolVersion"] == "2025-06-18"
    assert replies[3]["result"]["content"][0]["text"] == RECORDED


def test_a_client_with_something_left_to_do_is_not_recorded_until_it_is_done(tmp_path, client):
    replies = ask(call(1), call(2), call(3), check=ClientCheck(client, tmp_path / "report.json", has_browser=True))
    first, second, third = (r["result"] for r in replies)
    assert first["isError"] and "no run report" in first["content"][0]["text"]
    assert not second["isError"] and second["content"][0]["text"] == RECORDED  # asked for once
    assert third["content"][0]["text"] == ALREADY_RECORDED


def test_codex_can_start_it_from_its_config(client):
    config = server_config(client, None, has_browser=True)
    assert config["args"][-3:] == [verification_mcp.__name__, str(client), "1"]
    lines = "".join(json.dumps(m) + "\n" for m in ({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, call(2)))
    done = subprocess.run([config["command"], *config["args"]], input=lines, capture_output=True, text=True, timeout=30)
    replies = [json.loads(line) for line in done.stdout.splitlines()]
    assert replies[0]["result"]["tools"][0]["name"] == TOOL
    assert replies[1]["result"]["content"][0]["text"] == RECORDED
