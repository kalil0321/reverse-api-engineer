"""Shared test fixtures."""

import atexit
import functools
import json
import os
import shutil
import tempfile
from unittest.mock import MagicMock

import pytest

# Before any test module imports rae, whose CLI reads its settings and history on import; subprocesses inherit it.
_SESSION_HOME = tempfile.mkdtemp(prefix="rae-tests-")
os.environ["RAE_HOME"] = _SESSION_HOME
atexit.register(shutil.rmtree, _SESSION_HOME, True)


def pytest_configure(config):
    # A Windows console encodes in cp1252: a failure report holding any other character must still print, not end
    # the run halfway through.
    import sys

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")


class _NoClaude:
    def __init__(self, *args, **kwargs):
        raise RuntimeError("tests never reach Claude")


def _no_installation(*args):
    from reverse_api.system.installation import ByHand

    raise ByHand("tests install nothing")


@pytest.fixture(autouse=True)
def app_dir(tmp_path_factory, monkeypatch):
    """rae's data directory for the test, so runs, messages and settings never reach the user's ~/.reverse-api."""
    import sys

    app = tmp_path_factory.mktemp("reverse-api")
    monkeypatch.setenv("RAE_HOME", str(app))
    # Tests never install npm packages: a browser server without rae's own copy goes through npx.
    monkeypatch.setattr("reverse_api.system.node._install_later", lambda spec, root: None)
    # Nor hold the browser profile's lock, which a real run or another test process may have.
    monkeypatch.setattr("reverse_api.browser.profile._lock_path", lambda: app / "profile.lock")
    # Nor start a relay to the user's Chrome: its own tests do.
    monkeypatch.setattr("reverse_api.browser.relay.Relay.start", lambda self: None)
    # Nor take the machine's uv for the shared venv: a test of uv says so.
    monkeypatch.setattr("reverse_api.runs.scripts._find_uv", lambda: None)
    # Nor reach Claude: naming a folder, for one, falls back to the prompt's words. Tests of a session patch this.
    monkeypatch.setattr("claude_agent_sdk.ClaudeSDKClient", _NoClaude)
    # Nor change the installation that runs them.
    monkeypatch.setattr("reverse_api.cli.ready.adding", _no_installation)
    # Nor through the processes a batch starts, which hold none of these patches.
    from reverse_api.cli import batch

    real, no_agent = batch._command, "raise SystemExit('tests start no agent')"
    command = functools.wraps(real)(lambda *given: [sys.executable, "-c", no_agent, "", *real(*given)[4:]])
    monkeypatch.setattr(batch, "_command", command)
    # What an earlier test found on the PATH stays out of this one.
    monkeypatch.setattr("reverse_api.browser.agentbrowser._SHELL_INVOKER", None)
    # Each test starts unisolated, whatever the shell running them says; a policy turned on stays in its test.
    monkeypatch.delenv("RAE_ISOLATED", raising=False)
    monkeypatch.setattr("reverse_api.isolation.policy._active", None)
    monkeypatch.setattr("reverse_api.engines.effort._chosen", {})
    monkeypatch.setattr("reverse_api.isolation.policy._flagged", False)
    if (context := sys.modules.get("reverse_api.runs.context")) is not None:
        from reverse_api.config import ConfigManager
        from reverse_api.runs.session import SessionManager

        monkeypatch.setattr(context, "config_manager", ConfigManager(app / "config.json"))
        monkeypatch.setattr(context, "session_manager", SessionManager(app / "history.json"))
    return app.resolve()


@pytest.fixture
def tmp_dir(tmp_path):
    """Provide a temporary directory."""
    return tmp_path


@pytest.fixture
def config_path(tmp_path):
    """Provide a temporary config file path."""
    return tmp_path / "config.json"


@pytest.fixture
def history_path(tmp_path):
    """Provide a temporary history file path."""
    return tmp_path / "history.json"


@pytest.fixture
def sample_config():
    """Sample configuration data."""
    return {
        "sdk": "claude",
        "claude_code_model": "claude-sonnet-4-6",
        "opencode_model": "claude-opus-4-6",
        "opencode_provider": "anthropic",
        "output_dir": None,
    }


@pytest.fixture
def sample_har_data():
    """Minimal HAR data for testing."""
    return {
        "log": {
            "version": "1.2",
            "entries": [
                {
                    "request": {
                        "method": "GET",
                        "url": "https://api.example.com/users",
                        "headers": [{"name": "Authorization", "value": "Bearer test123"}],
                    },
                    "response": {
                        "status": 200,
                        "content": {"text": '{"users": []}'},
                    },
                }
            ],
        }
    }


@pytest.fixture
def har_file(tmp_path, sample_har_data):
    """Create a temporary HAR file."""
    har_path = tmp_path / "test.har"
    har_path.write_text(json.dumps(sample_har_data))
    return har_path


@pytest.fixture(autouse=True)
def _no_chrome_browser_url(monkeypatch):
    """Keep a developer's own chrome_browser_url (config or env) out of chrome-mcp argument tests."""
    monkeypatch.delenv("RAE_CHROME_BROWSER_URL", raising=False)
    monkeypatch.setattr("reverse_api.browser.chrome._configured_browser_url", lambda: None)


@pytest.fixture(autouse=True)
def quick_opencode_turns(monkeypatch):
    """An OpenCode turn ends after its sessions have stayed quiet for a moment; tests need not wait that long."""
    monkeypatch.setattr("reverse_api.engines.opencode.stream.SETTLE", 0.01)
    monkeypatch.setattr("reverse_api.engines.opencode.engineer.SILENCE_LIMIT", 5.0)  # a turn that never ends fails fast
    monkeypatch.setattr("reverse_api.engines.opencode.engineer.MODEL_WAIT", 0.05)
    monkeypatch.setattr("reverse_api.engines.opencode.client.HTTP_RETRY_BASE_DELAY", 0.0)
    monkeypatch.setattr("reverse_api.engines.opencode.client.HTTP_RETRY_MAX_DELAY", 0.05)


@pytest.fixture
def app_session(monkeypatch):
    """A Session on a fake config and history, so commands run without touching ~/.reverse-api."""
    from reverse_api.engines import models
    from reverse_api.repl import ledger
    from reverse_api.repl.app import Session
    from reverse_api.runs import context

    config = MagicMock()
    config.get.side_effect = lambda key, default=None: default
    history = MagicMock()
    monkeypatch.setattr(context, "config_manager", config)
    monkeypatch.setattr(context, "session_manager", history)
    monkeypatch.setattr(models, "default_model_for_configured_sdk", lambda sdk: "claude-sonnet-5-5")
    yield Session(), history
    ledger.activate(None)
