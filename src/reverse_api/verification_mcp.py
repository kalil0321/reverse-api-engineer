"""report_client_verified as a stdio MCP server, for an SDK that takes MCP servers but no in-process tools.

The engine sees the call in the agent's own events; this server only answers it.
Run with ``python -m reverse_api.verification_mcp CLIENT BROWSER [REPORT_PATH]``, with BROWSER 1 or 0.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, TextIO

from .client_check import ClientCheck

SERVER = "verification"
TOOL = "report_client_verified"
DESCRIPTION = (
    "Call this after you have actually run the generated "
    "client live against the target and personally confirmed it works. "
    "Do not call this speculatively or before a real run. Call it again "
    "only when it answers that something is left to do."
)
# Models often call it with no arguments, which must count: the summary is optional.
INPUT_SCHEMA: dict[str, Any] = {"type": "object", "properties": {"summary": {"type": "string"}}}
RECORDED = "Recorded — thanks for confirming."
ALREADY_RECORDED = "Already recorded earlier in this session — no need to call this again."


def server_config(client: Path, report_path: Path | None, *, has_browser: bool) -> dict[str, Any]:
    """The MCP server entry an SDK launches: this module, on the Python running rae."""
    args = [str(client), "1" if has_browser else "0", *([str(report_path)] if report_path else [])]
    return {"command": sys.executable, "args": ["-I", "-m", __name__, *args]}


def serve(stdin: TextIO, stdout: TextIO, check: ClientCheck) -> None:
    """Answers MCP requests, one JSON-RPC message per line, until stdin closes."""
    reported = False

    def send(message: dict[str, Any]) -> None:
        stdout.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        stdout.flush()

    for line in stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or msg.get("id") is None:
            continue  # notifications need no answer
        method = msg.get("method")
        params = msg.get("params")
        if not isinstance(params, dict):
            params = {}
        if method == "initialize":
            result: dict[str, Any] = {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER, "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [{"name": TOOL, "description": DESCRIPTION, "inputSchema": INPUT_SCHEMA}]}
        elif method == "tools/call" and params.get("name") == TOOL:
            left = None if reported else check.left_to_do()
            result = {"content": [{"type": "text", "text": left or (ALREADY_RECORDED if reported else RECORDED)}], "isError": left is not None}
            reported = reported or left is None
        elif method == "ping":
            result = {}
        else:
            send({"id": msg["id"], "error": {"code": -32601, "message": f"unknown method {method}"}})
            continue
        send({"id": msg["id"], "result": result})


if __name__ == "__main__":
    client_arg, browser_arg, *report_arg = sys.argv[1:]
    report = Path(report_arg[0]) if report_arg else None
    serve(sys.stdin, sys.stdout, ClientCheck(Path(client_arg), report, has_browser=browser_arg == "1"))
