"""The isolation policy (#223): how it is switched on, what it accepts, and that a run it refuses starts nothing."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from reverse_api import capture, cli, context, engineering, isolation
from reverse_api.config import ConfigManager
from reverse_api.isolation import IsolationError, Policy, resolve


class Settings(dict[str, Any]):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        return super().get(key, default)


def on(**settings: Any) -> Policy:
    return resolve(Settings(isolated=True, **settings), environ={})


def configure(**settings: Any) -> None:
    for key, value in settings.items():
        context.config_manager.set(key, value)


class TestSwitch:
    def test_it_is_off_unless_something_turns_it_on(self):
        assert resolve(Settings(), environ={}) == Policy(False)

    @pytest.mark.parametrize(
        ("settings", "environ", "flag", "by"),
        [
            ({"isolated": True}, {}, False, "the isolated setting"),
            ({}, {"RAE_ISOLATED": "1"}, False, "RAE_ISOLATED"),
            ({}, {"RAE_ISOLATED": " Yes "}, False, "RAE_ISOLATED"),
            ({}, {}, True, "--isolated"),
        ],
    )
    def test_the_setting_the_variable_or_the_flag_turns_it_on(self, settings, environ, flag, by):
        policy = resolve(Settings(settings), flag=flag, environ=environ)
        assert policy.enabled and policy.switched_on_by == by

    def test_nothing_turns_it_off(self):
        assert resolve(Settings(isolated=True), environ={"RAE_ISOLATED": "0"}).enabled

    @pytest.mark.parametrize("value", ["true", 1, "yes", [], {}])
    def test_a_setting_that_is_not_a_boolean_is_refused_rather_than_read_as_off(self, value):
        with pytest.raises(IsolationError, match="must be true or false"):
            resolve(Settings(isolated=value), environ={})

    def test_a_variable_that_is_neither_on_nor_off_is_refused(self):
        with pytest.raises(IsolationError, match="RAE_ISOLATED must be 1 or 0"):
            resolve(Settings(), environ={"RAE_ISOLATED": "maybe"})

    def test_once_on_it_stays_on_when_the_settings_change(self):
        configure(isolated=True)
        assert isolation.current().enabled
        configure(isolated=False)
        assert isolation.current().enabled


class TestOrigins:
    @pytest.mark.parametrize(
        ("entry", "origin"),
        [
            ("https://App.Example.com", "https://app.example.com"),
            ("https://app.example.com/", "https://app.example.com"),
            ("https://app.example.com:443", "https://app.example.com"),
            ("http://app.example.com:80", "http://app.example.com"),
            ("https://app.example.com:8443", "https://app.example.com:8443"),
            ("https://app.example.com.", "https://app.example.com"),
            ("https://bücher.example", "https://xn--bcher-kva.example"),
            ("http://[::1]:8080", "http://[::1]:8080"),
            ("http://127.0.0.1:3000", "http://127.0.0.1:3000"),
        ],
    )
    def test_origins_are_kept_in_one_canonical_form(self, entry, origin):
        assert on(allowed_origins=[entry]).allowed_origins == (origin,)

    @pytest.mark.parametrize(
        "entry",
        [
            "https://*.example.com",
            "https://user:pass@app.example.com",
            "https://app.example.com/login",
            "https://app.example.com?x=1",
            "https://app.example.com#top",
            "https://app.example.com?",
            "ftp://app.example.com",
            "app.example.com",
            "https://",
            "https://app..example.com",
            "https://app_example.com",
            "https://app.example.com:99999",
            "",
            3,
        ],
    )
    def test_anything_that_could_match_more_than_one_site_is_refused(self, entry):
        with pytest.raises(IsolationError, match="allowed_origins holds"):
            on(allowed_origins=[entry])

    def test_the_list_must_be_a_list(self):
        with pytest.raises(IsolationError, match="must be a list"):
            on(allowed_origins="https://app.example.com")

    def test_duplicates_collapse(self):
        assert on(allowed_origins=["https://a.example", "https://A.example/"]).allowed_origins == ("https://a.example",)

    def test_a_capture_reaches_the_listed_origins_and_its_start_url_must_be_one(self):
        policy = on(allowed_origins=["https://app.example.com", "https://api.example.com"])
        assert isolation.allowed_origins(policy, "https://app.example.com/jobs?q=1") == policy.allowed_origins
        with pytest.raises(IsolationError, match="https://evil.example is not in allowed_origins"):
            isolation.allowed_origins(policy, "https://evil.example/")

    def test_without_a_list_a_capture_reaches_its_start_urls_origin_alone(self):
        assert isolation.allowed_origins(on(), "https://app.example.com/jobs") == ("https://app.example.com",)

    def test_without_a_list_or_a_url_a_capture_is_refused(self):
        with pytest.raises(IsolationError, match="needs --url"):
            isolation.allowed_origins(on(), None)


def test_the_model_must_be_named_when_given():
    with pytest.raises(IsolationError, match="isolated_model must name"):
        on(isolated_model="  ")
    assert on(isolated_model=" qwen3-coder:30b ").model == "qwen3-coder:30b"


class TestUnreadableSettings:
    def write(self, tmp_path: Path, text: bytes) -> ConfigManager:
        path = tmp_path / "config.json"
        path.write_bytes(text)
        return ConfigManager(path)

    def test_a_broken_file_that_mentions_isolated_refuses_every_run(self, tmp_path, capsys):
        config = self.write(tmp_path, b'{"isolated": true,')
        with pytest.raises(IsolationError, match="mentions isolated but cannot be read"):
            resolve(config, environ={})
        assert "using default settings" in capsys.readouterr().err

    def test_a_file_that_is_not_an_object_and_mentions_isolated_refuses_every_run(self, tmp_path):
        with pytest.raises(IsolationError, match="mentions isolated"):
            resolve(self.write(tmp_path, b'["isolated"]'), environ={})

    def test_a_broken_file_that_does_not_mention_it_runs_on_the_defaults_as_before(self, tmp_path):
        assert resolve(self.write(tmp_path, b'{"sdk": "claude",'), environ={}) == Policy(False)

    def test_a_file_that_cannot_be_opened_refuses_every_run(self, tmp_path, monkeypatch):
        path = tmp_path / "config.json"
        path.write_text("{}")
        monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError("denied")))
        with pytest.raises(IsolationError, match="cannot be read"):
            resolve(ConfigManager(path), environ={})


@pytest.fixture
def nothing_starts(monkeypatch):
    """Fails the test if a refused run gets as far as a browser, an engine or the session."""

    def started(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a refused run started")

    for target in (
        "reverse_api.engineer.run_reverse_engineering",
        "reverse_api.runner.run_engine",
        "reverse_api.repl.app.run_session",
        "reverse_api.chrome_mcp.check_chrome_connection",
    ):
        monkeypatch.setattr(target, started, raising=False)


def history() -> list[Any]:
    return list(context.session_manager.history)


@pytest.mark.usefixtures("nothing_starts")
class TestRefusedRuns:
    def test_an_isolated_agent_run_is_refused_without_echoing_its_prompt_or_url(self):
        before = history()
        result = CliRunner().invoke(cli.agent, ["--isolated", "-p", "the jobs", "-u", "https://app.example.com/?t=1", "--json"])
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["status"] == "error" and payload["error_kind"] == "config_invalid"
        assert "cannot run agent capture in isolation yet" in payload["error"]
        assert payload["prompt"] is None and payload["url"] is None
        assert "the jobs" not in result.stdout and "t=1" not in result.stdout
        assert history() == before

    def test_the_stream_ends_with_its_result(self):
        result = CliRunner().invoke(cli.agent, ["--isolated", "-p", "the jobs", "--json-stream"])
        assert result.exit_code == 1
        assert json.loads(result.stdout)["event"] == "result"

    def test_in_text_the_refusal_goes_to_stderr(self, monkeypatch):
        monkeypatch.setenv("RAE_ISOLATED", "1")
        result = CliRunner().invoke(cli.agent, ["-p", "the jobs", "--no-interactive"])
        assert result.exit_code == 1
        assert "error: isolated: rae cannot run agent capture in isolation yet" in result.stderr

    def test_an_isolated_engineer_run_is_refused(self):
        configure(isolated=True)
        result = CliRunner().invoke(cli.engineer, ["abc123", "-p", "add paging", "--json"])
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["error_kind"] == "config_invalid" and "cannot run engineering in isolation yet" in payload["error"]
        assert payload["prompt"] is None and payload["run_id"] == "abc123"

    def test_settings_that_leave_the_policy_unknown_refuse_an_ordinary_run(self, monkeypatch):
        monkeypatch.setattr(context.config_manager, "isolation_unknown", "isolated: config.json cannot be read")
        result = CliRunner().invoke(cli.agent, ["-p", "the jobs", "--json"])
        assert result.exit_code == 1
        assert json.loads(result.stdout)["error"] == "isolated: config.json cannot be read"

    def test_the_session_does_not_open(self, monkeypatch):
        monkeypatch.setenv("RAE_ISOLATED", "1")
        with pytest.raises(SystemExit) as stopped:
            cli.open_session()
        assert stopped.value.code == 1

    def test_runs_started_another_way_are_refused_before_they_touch_the_history(self, monkeypatch):
        configure(isolated=True)
        before = history()
        for start in (
            lambda: capture.run_agent_capture(prompt="the jobs", url="https://app.example.com"),
            lambda: capture.run_auto_capture(prompt="the jobs", url="https://app.example.com"),
            lambda: capture.run_manual_capture(prompt="the jobs", url="https://app.example.com"),
            lambda: engineering.run_engineer("abc123"),
            lambda: engineering.engineer_from_prompt("abc123"),
            lambda: cli.resume_run("abc123"),
        ):
            with pytest.raises(IsolationError, match="in isolation yet"):
                start()
        assert history() == before


class TestDryRuns:
    def run(self, *args: str) -> tuple[int, dict[str, Any]]:
        result = CliRunner().invoke(cli.agent if args[0] == "agent" else cli.engineer, list(args[1:]))
        return result.exit_code, json.loads(result.stdout)

    def checks(self, payload: dict[str, Any]) -> dict[str, str]:
        return {c["name"]: c["status"] for c in payload["checks"]}

    @pytest.mark.usefixtures("nothing_starts")
    def test_an_isolated_agent_dry_run_checks_the_policy_and_probes_nothing(self, tmp_path):
        configure(isolated_model="qwen3-coder:30b", output_dir=str(tmp_path / "out"))
        code, payload = self.run("agent", "--isolated", "--dry-run", "-p", "the jobs", "-u", "https://app.example.com/jobs")
        assert code == 1
        assert self.checks(payload) == {"isolated": "ok", "isolated:origins": "ok", "isolated:model": "ok", "isolated:agent": "error"}
        assert payload["would_run"]["isolation"]["allowed_origins"] == ["https://app.example.com"]
        assert payload["prompt"] is None and payload["url"] is None
        assert payload["error_kind"] == "config_invalid"
        assert not (tmp_path / "out").exists()  # the ordinary dry-run writes a probe file there

    def test_an_isolated_dry_run_names_what_is_missing(self, monkeypatch):
        monkeypatch.setenv("RAE_OLLAMA_BASE_URL", "http://gpu.example.com:11434")
        configure(isolated=True, isolated_model="qwen3-coder:30b")
        _, payload = self.run("agent", "--dry-run", "-p", "the jobs")
        messages = {c["name"]: c["message"] for c in payload["checks"]}
        assert "needs --url" in messages["isolated:origins"]
        assert "ollama_base_url must be on this machine" in messages["isolated:model"]
        configure(isolated_model=None)
        isolation._active = None
        _, payload = self.run("agent", "--dry-run", "-p", "the jobs")
        assert "set isolated_model" in {c["name"]: c["message"] for c in payload["checks"]}["isolated:model"]

    def test_a_dry_run_with_unknown_settings_says_why(self):
        configure(isolated="yes")
        code, payload = self.run("agent", "--dry-run", "-p", "the jobs")
        assert code == 1 and payload["checks"] == [
            {"name": "isolated", "status": "error", "message": "isolated: the isolated setting must be true or false, not 'yes'"}
        ]

    def test_an_engineer_dry_run_checks_the_run_its_har_and_the_sdk(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        har_dir = tmp_path / "har"
        har_dir.mkdir()
        (har_dir / "recording.har").write_text("{}")
        context.session_manager.add_run("abc123", "the jobs", paths={"har_dir": str(har_dir)})
        code, payload = self.run("engineer", "abc123", "--dry-run")
        assert code == 0, payload
        assert self.checks(payload) == {"run": "ok", "har": "ok", "sdk:claude": "ok"}
        assert payload["would_run"]["sdk"] == "claude"

    def test_an_engineer_dry_run_without_a_run_is_misuse(self):
        code, payload = self.run("engineer", "--dry-run")
        assert code == 1 and payload["error_kind"] == "misuse" and payload["error"] == "run: RUN_ID is required"
        code, payload = self.run("engineer", "nope", "--dry-run")
        assert payload["error"] == "run: no run nope"
        assert not (context.config_manager.config_path.parent / "runs" / "har" / "nope").exists()
        code, payload = self.run("engineer", "../x", "--dry-run")
        assert payload["error"] == "run: '../x' is not a run id"

    def test_an_isolated_engineer_dry_run_checks_the_run_and_the_policy(self):
        configure(isolated_model="qwen3-coder:30b")
        code, payload = self.run("engineer", "nope", "--dry-run", "--isolated")
        assert code == 1
        assert self.checks(payload) == {"isolated": "ok", "run": "error", "isolated:model": "ok", "isolated:engineer": "error"}
        assert payload["error_kind"] == "misuse"


def test_an_isolated_run_may_name_a_local_model_that_is_not_claudes():
    result = CliRunner().invoke(cli.agent, ["--isolated", "-m", "qwen3-coder:30b", "-p", "the jobs", "--json"])
    assert "Invalid value" not in result.output
    assert "in isolation yet" in json.loads(result.stdout)["error"]
