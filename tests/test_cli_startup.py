"""Commands that only read history start without the agent SDKs or the session UI."""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import reverse_api

# Each of these costs tens to hundreds of milliseconds at startup.
HEAVY = ["claude_agent_sdk", "mcp", "questionary", "prompt_toolkit", "watchdog", "httpx2", "markdown_it", "pygments", "asyncio"]
# The engineer stack belongs to the commands that run a model, not to history reads.
ENGINE = [
    "reverse_api.runs.capture",
    "reverse_api.runs.engineering",
    "reverse_api.cli.dryrun",
    "reverse_api.engines.models",
    "reverse_api.ui.terminal",
    "reverse_api.engines.registry",
    "setproctitle",
]

RUN_ID = "abc123def456"


@pytest.fixture
def app_dir(tmp_path):
    app = tmp_path / "app"
    scripts = app / "runs" / "scripts" / RUN_ID
    scripts.mkdir(parents=True)
    (scripts / "api_client.py").write_text("print('ok')\n")
    har = app / "runs" / "har" / RUN_ID
    har.mkdir(parents=True)
    (har / "recording.har").write_text(json.dumps({"log": {"entries": [{}, {}]}}))
    run = {"run_id": RUN_ID, "prompt": "list jobs", "mode": "auto", "model": "claude-sonnet-4-6", "timestamp": "2026-12-19T10:00:00"}
    (app / "history.json").write_text(json.dumps([run]))
    return app


@pytest.mark.parametrize(
    "args",
    [["--help"], ["--version"], ["list"], ["list", "--json"], ["show", "--json"], ["run", RUN_ID, "--ls"]],
    ids=" ".join,
)
def test_read_only_commands_skip_heavy_imports(tmp_path, app_dir, args):
    # A fresh interpreter, so modules imported by earlier tests don't hide the import.
    package_root = Path(reverse_api.__file__).resolve().parent.parent
    report = tmp_path / "modules.json"
    script = textwrap.dedent(
        """
        import json
        import sys
        from pathlib import Path

        sys.path.insert(0, sys.argv[2])
        import reverse_api.paths as paths

        app, report, heavy, engine, args = Path(sys.argv[1]), Path(sys.argv[3]), json.loads(sys.argv[4]), json.loads(sys.argv[5]), sys.argv[6:]
        # unittest.mock would import asyncio itself.
        paths.get_app_dir = lambda: app
        from reverse_api.cli import main

        try:
            main(args, prog_name="reverse-api-engineer")
        except SystemExit as e:
            if e.code not in (0, None):
                raise
        report.write_text(json.dumps({
            "heavy": sorted({m.split(".")[0] for m in sys.modules} & set(heavy)),
            "engine": sorted(set(engine) & set(sys.modules)),
        }))
        """
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", script, str(app_dir), str(package_root), str(report), json.dumps(HEAVY), json.dumps(ENGINE), *args],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(report.read_text()) == {"heavy": [], "engine": []}
