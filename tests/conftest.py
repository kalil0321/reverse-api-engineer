"""Shared test fixtures."""

import json
import sys

import pytest


@pytest.fixture(autouse=True)
def app_dir(tmp_path_factory, monkeypatch):
    """rae's data directory for the test, so runs, messages and settings never reach the user's ~/.reverse-api."""
    from reverse_api import utils

    app = tmp_path_factory.mktemp("reverse-api")
    real = utils.get_app_dir
    for name, module in list(sys.modules.items()):
        if name.startswith("reverse_api") and getattr(module, "get_app_dir", None) is real:
            monkeypatch.setattr(module, "get_app_dir", lambda: app)
    # Tests never install npm packages: a browser server without rae's own copy goes through npx.
    monkeypatch.setattr("reverse_api.node_packages._install", lambda spec, root: False)
    if (cli := sys.modules.get("reverse_api.cli")) is not None:
        from reverse_api.config import ConfigManager
        from reverse_api.session import SessionManager

        monkeypatch.setattr(cli, "config_manager", ConfigManager(app / "config.json"))
        monkeypatch.setattr(cli, "session_manager", SessionManager(app / "history.json"))
    return app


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
    monkeypatch.setattr("reverse_api.chrome_mcp._configured_browser_url", lambda: None)


@pytest.fixture(autouse=True)
def quick_opencode_turns(monkeypatch):
    """An OpenCode turn ends after its sessions have stayed quiet for a moment; tests need not wait that long."""
    monkeypatch.setattr("reverse_api.opencode_engineer.SETTLE", 0.01)
    monkeypatch.setattr("reverse_api.opencode_engineer.SILENCE_LIMIT", 5.0)  # a turn that never ends fails fast
    monkeypatch.setattr("reverse_api.opencode_engineer.MODEL_WAIT", 0.05)
