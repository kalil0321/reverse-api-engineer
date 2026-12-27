"""The isolation policy (#223): how it is switched on, what it accepts, and that a run it refuses starts nothing and
repeats nothing it was given."""

from __future__ import annotations

import inspect
import json
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from reverse_api.cli import commands as cli
from reverse_api.cli import runs as cli_runs
from reverse_api.cli import start as cli_start
from reverse_api.isolation import policy as isolation
from reverse_api.isolation.policy import IsolationError, Policy, resolve
from reverse_api.runs import capture, context, engineering
from tests.fake_secrets import fake_secret


class Settings(dict[str, Any]):
    def get(self, key: str, default: Any = None) -> Any:  # type: ignore[override]
        return super().get(key, default)


def on(**settings: Any) -> Policy:
    return resolve(Settings(isolated=True, **settings), environ={})


def configure(**settings: Any) -> None:
    for key, value in settings.items():
        context.config_manager.set(key, value)


def write_config(text: str | bytes) -> Path:
    path = context.config_manager.config_path
    path.write_bytes(text.encode() if isinstance(text, str) else text)
    return path


class TestSwitch:
    def test_it_is_off_unless_something_turns_it_on(self):
        assert resolve(Settings(), environ={}) == Policy(False)
        assert resolve(Settings(), environ={"RAE_ISOLATED": ""}) == Policy(False)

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

    @pytest.mark.parametrize("value", [None, "true", 1, 0, "yes", [], {}])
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

    def test_it_is_read_from_the_file_as_it_is_now(self):
        assert not isolation.current().enabled
        write_config('{"isolated": true}')  # another process turned it on
        assert isolation.current().enabled

    def test_the_flag_holds_even_when_the_settings_it_needs_are_wrong(self):
        configure(allowed_origins=["https://*.example.com"])
        with pytest.raises(IsolationError):
            isolation.current(flag=True)
        with pytest.raises(IsolationError):
            isolation.current()

    def test_threads_cannot_publish_it_off_over_on(self, monkeypatch):
        real = isolation.resolve
        slow = threading.Event()

        def resolving(config: Any, *, flag: bool = False, environ: Any = None) -> Policy:
            if not flag:
                slow.wait(0.2)
            return real(config, flag=flag, environ=environ)

        monkeypatch.setattr(isolation, "resolve", resolving)
        ordinary = threading.Thread(target=isolation.current)
        ordinary.start()
        flagged = isolation.current(flag=True)
        slow.set()
        ordinary.join()
        assert flagged.enabled and isolation.current().enabled


class TestOrigins:
    @pytest.mark.parametrize(
        ("entry", "origin"),
        [
            ("https://App.Example.com", "https://app.example.com"),
            ("https://app.example.com/", "https://app.example.com"),
            (" https://app.example.com ", "https://app.example.com"),
            ("https://app.example.com:443", "https://app.example.com"),
            ("http://app.example.com:80", "http://app.example.com"),
            ("https://app.example.com:8443", "https://app.example.com:8443"),
            ("https://b\u00fccher.example", "https://xn--bcher-kva.example"),
            ("https://fa\u00df.de", "https://xn--fa-hia.de"),
            ("http://[::1]:8080", "http://[::1]:8080"),
            ("http://[0:0:0:0:0:0:0:1]", "http://[::1]"),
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
            "https://app.example.com.",
            "https://app.example.com..",
            "https://app.example.com:",
            "https://app.example.com:0",
            "https://app.example.com:99999",
            "https://app.example.com:\uff18\uff10",
            "https://a\u200db.example",
            "https://xn--a.example",
            "https://exa\nmple.com",
            "https://exa\tmple.com",
            "https://exa mple.com",
            "https://app.example.com\\@evil.example",
            "http://127.1",
            "http://2130706433",
            "http://0x7f000001",
            "http://0177.0.0.1",
            "http://[v1.site]",
            "http://[fe80::1%25en0]",
            "",
            3,
        ],
    )
    def test_anything_that_could_match_more_than_one_site_is_refused(self, entry):
        with pytest.raises(IsolationError, match="allowed_origins entry 1 is not an origin"):
            on(allowed_origins=[entry])

    def test_a_refusal_does_not_repeat_the_entry(self):
        secret = fake_secret()
        with pytest.raises(IsolationError) as refused:
            on(allowed_origins=["https://app.example.com", f"https://user:{secret}@app.example.com"])
        assert "entry 2" in str(refused.value) and secret not in str(refused.value)

    @pytest.mark.parametrize("value", ["https://app.example.com", None, {"a": 1}])
    def test_the_list_must_be_a_list(self, value):
        with pytest.raises(IsolationError, match="must be a list"):
            on(allowed_origins=value)

    def test_duplicates_collapse(self):
        assert on(allowed_origins=["https://a.example", "https://A.example/"]).allowed_origins == ("https://a.example",)

    def test_a_capture_reaches_the_listed_origins_and_its_start_url_must_be_one(self):
        policy = on(allowed_origins=["https://app.example.com", "https://api.example.com"])
        assert isolation.allowed_origins(policy, "https://app.example.com/jobs?q=1") == policy.allowed_origins
        with pytest.raises(IsolationError, match="not in allowed_origins"):
            isolation.allowed_origins(policy, "https://evil.example/")

    def test_without_a_list_a_capture_reaches_its_start_urls_origin_alone(self):
        assert isolation.allowed_origins(on(), "https://app.example.com/jobs") == ("https://app.example.com",)

    def test_without_a_list_or_a_url_a_capture_is_refused(self):
        with pytest.raises(IsolationError, match="needs --url"):
            isolation.allowed_origins(on(), None)

    def test_a_bad_start_url_is_refused_without_being_repeated(self):
        secret = fake_secret()
        with pytest.raises(IsolationError) as refused:
            isolation.origin_of(f"https://user:{secret}@app.example.com/?t={secret}")
        assert secret not in str(refused.value)


class TestLocalModel:
    def test_the_model_must_be_named_when_given(self):
        with pytest.raises(IsolationError, match="isolated_model must name"):
            on(isolated_model="  ")
        assert on(isolated_model=" qwen3-coder:30b ").model == "qwen3-coder:30b"

    @pytest.mark.parametrize("model", ["gemma4:cloud", "gpt-oss:120b-cloud", "kimi-k2-cloud"])
    def test_ollama_cloud_models_are_refused(self, model):
        assert isolation.checks(on(), "engineer", model=model)[1] == {
            "name": "isolated:model",
            "status": "error",
            "message": "an Ollama cloud model runs off this machine",
        }

    @pytest.mark.parametrize(
        "url",
        [
            "http://gpu.example.com:11434",
            "http://remote.example\\@localhost:11434",
            "http://user:{secret}@localhost:11434",
            "http://localhost:11434/?token={secret}",
            "ftp://localhost",
            "http://localhost:65536",
            "http://127.1:11434",
        ],
    )
    def test_ollama_must_be_on_this_machine_and_its_address_is_not_repeated(self, monkeypatch, url):
        secret = fake_secret()
        monkeypatch.setenv("RAE_OLLAMA_BASE_URL", url.format(secret=secret))
        check = isolation.checks(on(), "engineer", model="qwen3:8b")[1]
        assert check["status"] == "error" and check["message"].startswith("ollama_base_url must be an http address on this machine")
        assert secret not in check["message"]

    @pytest.mark.parametrize("url", ["http://127.0.0.1:11434", "http://localhost:11434/", "http://[::1]:11434"])
    def test_ollama_on_this_machine_is_accepted(self, monkeypatch, url):
        monkeypatch.setenv("RAE_OLLAMA_BASE_URL", url)
        assert isolation.checks(on(), "engineer", model="qwen3:8b")[1]["status"] == "ok"


class TestUnreadableSettings:
    @pytest.mark.parametrize(
        "text",
        [
            b'{"isolated": true,',
            b'{"\\u0069solated": true,',
            '{"isolated": true}'.encode("utf-16"),
            b'["isolated"]',
            b'{"sdk": "claude",',
            b'{"isolated": true, "isolated": false}',
            b'{"isolated": true, "n": 1' + b"0" * 5000 + b"}",
            b"[" * 100_000 + b"]" * 100_000,
        ],
        # Short ids: Windows refuses a test id over 32,767 characters in PYTEST_CURRENT_TEST.
        ids=["truncated", "escaped key", "utf-16", "not an object", "truncated defaults", "set twice", "huge number", "deep"],
    )
    def test_a_file_rae_cannot_read_refuses_every_run(self, text):
        write_config(text)
        with pytest.raises(IsolationError, match="cannot tell whether runs must be isolated"):
            isolation.current()

    def test_the_user_is_told_once_that_the_defaults_apply(self, capsys):
        from reverse_api.config import ConfigManager

        write_config(b'{"sdk": "claude",')
        ConfigManager(context.config_manager.config_path)
        with pytest.raises(IsolationError):
            isolation.current()
        assert capsys.readouterr().err.count("using default settings") == 1

    def test_a_dangling_link_refuses_every_run(self):
        path = context.config_manager.config_path
        path.unlink(missing_ok=True)
        try:
            path.symlink_to(path.parent / "gone.json")
        except OSError:
            pytest.skip("creating symlinks needs a privilege here")
        with pytest.raises(IsolationError, match="cannot tell"):
            isolation.current()

    def test_a_file_that_cannot_be_opened_refuses_every_run(self, monkeypatch):
        write_config("{}")
        monkeypatch.setattr(Path, "read_bytes", lambda self: (_ for _ in ()).throw(PermissionError("denied")))
        with pytest.raises(IsolationError, match="cannot tell"):
            isolation.current()

    def test_no_file_is_an_ordinary_run(self):
        context.config_manager.config_path.unlink(missing_ok=True)
        assert isolation.current() == Policy(False)


@pytest.fixture
def nothing_starts(monkeypatch):
    """Fails the test if a refused run reaches a browser, an engine, the session, an update check or the history."""

    def started(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a refused run started")

    for target in (
        "reverse_api.engines.runner.run_engine",
        "reverse_api.engines.runner.run_reverse_engineering",
        "reverse_api.browser.chrome.check_auto_connect",
        "reverse_api.browser.chrome.check_browser_url",
        "reverse_api.repl.updates.check_for_updates",
        "reverse_api.repl.entry.Session",
        "reverse_api.cli.run.run",
        "subprocess.run",
    ):
        monkeypatch.setattr(target, started)
    history = MagicMock(wraps=context.session_manager)
    monkeypatch.setattr(context, "session_manager", history)
    return history


def invoke(command: Any, *args: str) -> Any:
    return CliRunner().invoke(command, list(args))


@pytest.mark.usefixtures("nothing_starts")
class TestRefusedRuns:
    def test_an_isolated_agent_run_is_refused_without_repeating_its_prompt_or_url(self, nothing_starts):
        prompt, token = fake_secret("p"), fake_secret("t")
        result = invoke(cli.agent, "--isolated", "-p", prompt, "-u", f"https://app.example.com/?t={token}", "--json")
        assert result.exit_code == 1
        payload = json.loads(result.stdout)
        assert payload["status"] == "error" and payload["error_kind"] == "config_invalid"
        assert "cannot run agent capture in isolation yet" in payload["error"]
        assert payload["prompt"] is None and payload["url"] is None
        assert prompt not in result.output + result.stderr and token not in result.output + result.stderr
        assert nothing_starts.method_calls == []

    def test_the_stream_ends_with_the_refusal_alone(self):
        result = invoke(cli.agent, "--isolated", "-p", "the jobs", "--json-stream")
        assert result.exit_code == 1
        [line] = result.stdout.splitlines()
        event = json.loads(line)
        assert event["event"] == "result" and event["error_kind"] == "config_invalid" and "in isolation yet" in event["error"]

    def test_in_text_the_refusal_goes_to_stderr(self, monkeypatch):
        monkeypatch.setenv("RAE_ISOLATED", "1")
        result = invoke(cli.agent, "-p", "the jobs", "--no-interactive")
        assert result.exit_code == 1
        assert "error: isolated: rae cannot run agent capture in isolation yet" in result.stderr

    def test_an_isolated_engineer_run_goes_to_the_local_engine_never_an_sdk(self):
        configure(isolated=True)
        result = invoke(cli.engineer, "abc123", "-p", "add paging", "--json")
        assert result.exit_code == 1  # no such run: the isolated engine says so, and no SDK engine was reached
        payload = json.loads(result.stdout)
        assert payload["error_kind"] == "engine_failure" and payload["error"] == "no run abc123"
        assert payload["prompt"] is None and payload["run_id"] == "abc123"

    def test_an_isolated_flag_taken_as_an_options_value_still_isolates(self):
        result = invoke(cli.agent, "-p", "the jobs", "-u", "--isolated", "--json")
        assert result.exit_code == 1 and "in isolation yet" in json.loads(result.stdout)["error"]
        result = invoke(cli.engineer, "abc123", "-p", "--isolated", "--json")
        assert json.loads(result.stdout)["error"] == "no run abc123"

    def test_settings_that_leave_the_policy_unknown_refuse_an_ordinary_run(self):
        write_config(b'{"sdk": "claude",')
        result = invoke(cli.agent, "-p", "the jobs", "--json")
        assert result.exit_code == 1
        assert "cannot tell whether runs must be isolated" in json.loads(result.stdout)["error"]

    def test_a_check_is_refused_before_looking_up_the_client(self, monkeypatch, nothing_starts):
        monkeypatch.setenv("RAE_ISOLATED", "1")
        searched = fake_secret()
        result = invoke(cli.main, "check", searched, "--json")
        assert result.exit_code == 1 and searched not in result.output
        payload = json.loads(result.stdout)
        assert (payload["status"], payload["error_kind"], payload["identifier"]) == ("error", "config_invalid", "")
        assert "in isolation yet" in payload["error"] and nothing_starts.method_calls == []

    def test_a_generated_client_is_not_run_but_can_be_listed(self, monkeypatch):
        configure(isolated=True)
        result = invoke(cli.run_script, "abc123", "--json")
        payload = json.loads(result.stdout)
        assert result.exit_code == 1 and "cannot run a generated client in isolation yet" in payload["error"]
        # The refusal has the shape of every other run payload.
        assert payload["schema_version"] == 1 and payload["identifier"] == "" and payload["scripts"] == []
        assert payload["error_kind"] == "config_invalid" and payload["returncode"] is None
        for searched in (f"jobs for {fake_secret()}@example.org", fake_secret("payroll")):
            result = invoke(cli.run_script, searched, "--json")
            assert json.loads(result.stdout)["identifier"] == "" and searched not in result.output
        listed = MagicMock()
        monkeypatch.setattr("reverse_api.cli.run.run", listed)
        invoke(cli.run_script, "abc123", "--ls")
        listed.assert_called_once()

    @pytest.mark.parametrize("args", [(), ("agent",)])
    def test_the_session_does_not_open(self, monkeypatch, args):
        monkeypatch.setenv("RAE_ISOLATED", "1")
        monkeypatch.setattr(cli_start, "in_terminal", lambda: True)
        result = invoke(cli.main, *args)
        assert result.exit_code == 1 and "in isolation yet" in result.stderr

    def test_an_isolated_engineer_run_in_a_terminal_runs_once_without_the_session(self, monkeypatch):
        monkeypatch.setenv("RAE_ISOLATED", "1")
        monkeypatch.setattr(cli_start, "in_terminal", lambda: True)
        result = invoke(cli.main, "engineer", "abc123")
        assert result.exit_code == 1 and "no run abc123" in result.output + result.stderr

    def test_the_session_entry_itself_refuses(self, monkeypatch):
        from reverse_api.repl import entry

        monkeypatch.setenv("RAE_ISOLATED", "1")
        with pytest.raises(IsolationError, match="interactive session"):
            entry.run_session()

    def test_runs_started_another_way_are_refused_before_they_read_the_history(self, nothing_starts):
        configure(isolated=True)
        for start in (
            lambda: capture.run_agent_capture(prompt="the jobs", url="https://app.example.com"),
            lambda: capture.run_auto_capture(prompt="the jobs", url="https://app.example.com"),
            lambda: capture.run_manual_capture(prompt="the jobs", url="https://app.example.com"),
            lambda: cli_runs.resume_run("abc123"),
            lambda: engineering.run_engineer("abc123", resume={"run_id": "abc123"}),
        ):
            with pytest.raises(IsolationError, match="in isolation yet"):
                start()
        assert nothing_starts.method_calls == []

    def test_engineering_started_another_way_goes_to_the_local_engine(self, monkeypatch):
        configure(isolated=True)
        engine = MagicMock(return_value={"script_path": "x"})
        monkeypatch.setattr("reverse_api.isolation.engineer.run", engine)
        assert engineering.run_engineer("abc123", prompt="goal", model="m") == {"script_path": "x"}
        assert engine.call_args.args[0] == "abc123" and engine.call_args.kwargs["model"] == "m"


class TestDryRuns:
    def run(self, *args: str) -> tuple[int, dict[str, Any], str]:
        result = invoke(cli.agent if args[0] == "agent" else cli.engineer, *args[1:])
        return result.exit_code, json.loads(result.stdout), result.output + result.stderr

    def checks(self, payload: dict[str, Any]) -> dict[str, str]:
        return {c["name"]: c["status"] for c in payload["checks"]}

    def test_an_isolated_agent_dry_run_checks_the_policy_and_probes_nothing(self, nothing_starts, tmp_path):
        prompt, token = fake_secret("p"), fake_secret("t")
        configure(isolated_model="qwen3-coder:30b", output_dir=str(tmp_path / "out"))
        code, payload, output = self.run("agent", "--isolated", "--dry-run", "-p", prompt, "-u", f"https://app.example.com/jobs?t={token}")
        assert code == 1
        assert self.checks(payload) == {"isolated": "ok", "isolated:origins": "ok", "isolated:model": "ok", "isolated:agent": "error"}
        assert payload["would_run"]["isolation"]["allowed_origins"] == ["https://app.example.com"]
        assert payload["error_kind"] == "config_invalid"
        assert prompt not in output and token not in output
        assert not (tmp_path / "out").exists()  # the ordinary dry-run writes a probe file there
        assert nothing_starts.method_calls == []

    @pytest.mark.parametrize("how", ["flag", "env", "setting"])
    def test_the_model_given_with_m_is_the_one_checked(self, monkeypatch, how):
        args = ["agent", "--dry-run", "-m", "qwen3:8b", "-p", "x", "-u", "https://a.example"]
        if how == "flag":
            args.insert(1, "--isolated")
        elif how == "env":
            monkeypatch.setenv("RAE_ISOLATED", "1")
        else:
            configure(isolated=True)
        _, payload, _ = self.run(*args)
        assert payload["would_run"]["isolation"]["model"] == "qwen3:8b"
        assert self.checks(payload)["isolated:model"] == "ok"

    def test_an_isolated_dry_run_names_what_is_missing(self):
        configure(isolated=True)
        _, payload, _ = self.run("agent", "--dry-run", "-p", "the jobs")
        messages = {c["name"]: c["message"] for c in payload["checks"]}
        assert "needs --url" in messages["isolated:origins"]
        assert "set isolated_model" in messages["isolated:model"]

    def test_a_dry_run_with_unknown_settings_says_why(self):
        configure(isolated="yes")
        code, payload, _ = self.run("agent", "--dry-run", "-p", "the jobs")
        assert code == 1 and payload["checks"] == [
            {"name": "isolated", "status": "error", "message": "the isolated setting must be true or false"}
        ]
        assert payload["error"] == "isolated: the isolated setting must be true or false"

    def test_an_isolated_engineer_dry_run_does_not_repeat_a_bad_run_id(self):
        secret = fake_secret()
        _, payload, output = self.run("engineer", f"https://app.example.com/?t={secret}", "--dry-run", "--isolated")
        assert payload["run_id"] is None and secret not in output

    def test_an_isolated_engineer_dry_run_checks_the_run_and_the_policy(self):
        configure(isolated_model="qwen3-coder:30b")
        code, payload, _ = self.run("engineer", "nope", "--dry-run", "--isolated")
        assert code == 1
        assert self.checks(payload) == {"isolated": "ok", "run": "error", "isolated:model": "ok", "isolated:engineer": "ok"}
        assert payload["error_kind"] == "misuse"


class TestEngineerDryRun:
    def har(self, root: Path, run_id: str = "abc123") -> Path:
        har_dir = root / "har" / run_id
        har_dir.mkdir(parents=True)
        (har_dir / "recording.har").write_text("{}")
        return har_dir

    def run(self, *args: str) -> tuple[int, dict[str, Any]]:
        result = invoke(cli.engineer, *args)
        return result.exit_code, json.loads(result.stdout)

    def test_it_checks_the_run_its_har_and_the_sdk(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
        context.session_manager.add_run("abc123", "the jobs", paths={"har_dir": str(self.har(tmp_path))})
        code, payload = self.run("abc123", "--dry-run", "--fresh")
        assert code == 0, payload
        assert {c["name"]: c["status"] for c in payload["checks"]} == {"run": "ok", "har": "ok", "sdk:claude": "ok"}
        assert payload["fresh"] is True and payload["would_run"]["sdk"] == "claude"

    def test_a_run_without_its_har_or_with_a_folder_in_its_place_fails(self, tmp_path):
        har_dir = tmp_path / "har"
        har_dir.mkdir()
        context.session_manager.add_run("abc123", "the jobs", paths={"har_dir": str(har_dir)})
        assert self.run("abc123", "--dry-run")[1]["error"] == "har: run abc123 has no HAR to engineer"
        (har_dir / "recording.har").mkdir()
        assert self.run("abc123", "--dry-run")[1]["error"] == "har: run abc123 has no HAR to engineer"

    def test_a_run_outside_history_is_looked_for_under_the_output_dir(self, tmp_path):
        self.har(tmp_path)
        _, payload = self.run("abc123", "--dry-run", "-o", str(tmp_path))
        assert payload["checks"][:2] == [
            {"name": "run", "status": "ok", "message": "abc123 (not in history)"},
            {"name": "har", "status": "ok", "message": "recording.har"},
        ]

    def test_a_malformed_history_entry_is_a_missing_har(self):
        context.session_manager.add_run("abc123", "the jobs", paths=42)
        assert self.run("abc123", "--dry-run")[1]["error"] == "har: run abc123 has no HAR to engineer"

    def test_without_a_run_it_is_misuse_and_it_creates_nothing(self):
        code, payload = self.run("--dry-run")
        assert code == 1 and payload["error_kind"] == "misuse" and payload["error"] == "run: RUN_ID is required"
        assert self.run("nope", "--dry-run")[1]["error"] == "run: no run nope"
        assert not (context.config_manager.config_path.parent / "runs" / "har" / "nope").exists()
        assert self.run("../x", "--dry-run")[1]["error"] == "run: RUN_ID is not a run id"

    def test_hermes_is_checked_for_engineering_not_refused_as_for_agent_capture(self, monkeypatch):
        configure(sdk="hermes")
        monkeypatch.setattr("reverse_api.engines.hermes.engineer.hermes_binary", lambda: "/usr/local/bin/hermes")
        check = next(c for c in self.run("x", "--dry-run")[1]["checks"] if c["name"] == "sdk:hermes")
        assert check["status"] == "ok"

    def test_the_model_reported_is_the_one_the_engineer_would_use(self):
        configure(sdk="opencode", opencode_model="big-pickle")
        assert self.run("x", "--dry-run", "-m", "other")[1]["would_run"]["model"] == "big-pickle"


def test_wrappers_calling_the_commands_without_the_new_options_still_work():
    for command, name in ((cli.agent, "isolated"), (cli.engineer, "isolated"), (cli.engineer, "dry_run")):
        assert inspect.signature(command.callback).parameters[name].default is False


def test_an_isolation_error_is_a_configuration_error():
    from reverse_api.output.payload import _classify_error

    assert _classify_error(IsolationError("isolated: no")) == "config_invalid"
