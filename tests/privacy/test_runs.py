"""Where the credentials are hidden in a run, and what turns it off."""

import json

import pytest
from click.testing import CliRunner

from reverse_api.cli import main
from reverse_api.engines.runner import run_engine
from reverse_api.privacy import run as privacy
from reverse_api.runs import context
from tests.fake_secrets import fake_secret

RUN = "abc123def456"


@pytest.fixture(autouse=True)
def _default():
    yield
    privacy.choose(False)


@pytest.mark.parametrize(("setting", "hidden"), [(None, True), (True, True), ("no", True), (False, False)])
def test_credentials_are_hidden_unless_the_setting_is_false(setting, hidden):
    saved = {"hide_credentials": setting}
    assert privacy.wanted(saved) is hidden
    privacy.choose(True)
    assert not privacy.wanted(saved)


@pytest.mark.parametrize("command", ["agent", "engineer", "batch"])
def test_every_command_that_starts_a_model_has_the_option(command):
    assert "--show-credentials" in CliRunner().invoke(main, [command, "--help"]).output


def test_a_batch_passes_the_choice_to_its_runs():
    from reverse_api.cli.batch import Job, Options, _command

    options = {"model": None, "output_dir": None, "headless": True, "parallel": 1, "max_cost": None, "max_total_cost": None}
    assert "--show-credentials" in _command(Job("https://a.example", "x", {}), Options(**options, show_credentials=True), None)
    assert "--show-credentials" not in _command(Job("https://a.example", "x", {}), Options(**options), None)


def _engineer(tmp_path, secret, seen):
    from reverse_api.engines.claude.engineer import ClaudeEngineer

    har = tmp_path / "har" / RUN / "recording.har"
    har.parent.mkdir(parents=True)
    request = {"url": "https://a.example", "headers": [{"name": "Cookie", "value": f"sid={secret}"}]}
    har.write_text(json.dumps({"log": {"entries": [{"request": request}]}}))

    class Fake(ClaudeEngineer):
        async def analyze_and_generate(self):
            seen["prompts"] = self._run_prompts()
            seen["har"] = self._shown_har.read_text()
            seen["har_path"], seen["readable"] = str(self._shown_har), self._capture_dirs()
            if self.privacy:
                response = {"stdout": f"S={secret}", "interrupted": False}
                called = {"tool_name": "Bash", "tool_input": {"command": "cat .env"}, "tool_response": response}
                seen["hook"] = await self.privacy.after_tool(called, None, None)
                stand_in = self.privacy.vault.hide(secret, "sid")
                (self.scripts_dir / ".env").write_text(f"ACME_SID={stand_in}\n")
            self.message_store.save_tool_result("Bash", False, f"it printed {secret}")
            return {}

    return Fake(run_id=RUN, har_path=har, prompt="the jobs", output_dir=str(tmp_path), interactive=False)


def test_a_run_shows_the_model_no_credential_and_the_client_gets_it(tmp_path, app_dir):
    secret, seen = fake_secret("a7Q"), {}
    engineer = _engineer(tmp_path, secret, seen)
    run_engine(engineer)
    system, brief = seen["prompts"]
    assert "hidden from you" in system and str(engineer.har_path) not in brief and seen["har_path"] in brief
    assert secret not in seen["har"] and seen["readable"] == []
    shown = seen["hook"]["hookSpecificOutput"]["updatedToolOutput"]
    assert secret not in shown["stdout"] and shown["interrupted"] is False
    assert (engineer.scripts_dir / ".env").read_text() == f"ACME_SID={secret}\n"
    assert secret not in engineer.message_store.messages_path.read_text()
    assert not any((app_dir / "vaults").iterdir()) and not engineer.work_dir.exists()


def test_a_run_that_shows_them_is_as_before(tmp_path, monkeypatch):
    privacy.choose(True)
    secret, seen = fake_secret("a7Q"), {}
    engineer = _engineer(tmp_path, secret, seen)
    run_engine(engineer)
    assert secret in seen["har"] and "hidden from you" not in seen["prompts"][0] and engineer.privacy is None


@pytest.mark.parametrize(("provider", "hidden"), [("auto", True), ("chrome-mcp", True), ("agent-browser", False)])
def test_the_browsers_server_goes_through_rae(tmp_path, provider, hidden, monkeypatch):
    from reverse_api.engines.claude.agent import ClaudeAutoEngineer

    said = []

    class Fake(ClaudeAutoEngineer):
        async def analyze_and_generate(self):
            said.append((self.privacy is not None, [s["args"] for s in self._browser_servers().values()]))
            return {}

    monkeypatch.setattr(context.config_manager, "get", {"hide_credentials": True}.get)
    run_engine(Fake(run_id=RUN, prompt="x", output_dir=str(tmp_path), agent_provider=provider, headless=True, interactive=False))
    ((is_hidden, servers),) = said
    assert is_hidden is hidden
    assert all("reverse_api.privacy.shield" in args and "--vault" in args for args in servers) and bool(servers) is hidden
