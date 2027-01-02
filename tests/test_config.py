"""Tests for config.py - ConfigManager."""

import json
from pathlib import Path
from typing import IO, Any

import pytest

from reverse_api import config as config_module
from reverse_api.config import DEFAULT_CONFIG, ConfigManager, seconds_setting


@pytest.fixture(autouse=True)
def without_claude(monkeypatch):
    """Claude's package would be the choice of an agent: here the defaults are those of a plain installation."""
    monkeypatch.setattr(config_module, "importable", lambda _: False)


@pytest.mark.parametrize("key", ["copilot_silence_limit", "opencode_silence_limit"])
@pytest.mark.parametrize(
    ("value", "expected"),
    [(10**400, 42.0), (-(10**400), 42.0), (float("inf"), 42.0), (float("nan"), 42.0), (0, 42.0), (600, 600.0), (12.5, 12.5)],
    ids=["huge", "negative-huge", "infinity", "nan", "zero", "integer", "decimal"],
)
def test_seconds_setting_handles_unrepresentable_values(config_path, monkeypatch, key, value, expected):
    env_var = "RAE_" + key.upper()
    monkeypatch.setenv(env_var, "invalid")
    config_path.write_text(json.dumps({key: value}), encoding="utf-8")
    cm = ConfigManager(config_path)
    assert seconds_setting(env_var, lambda: cm.get(key), 42.0) == expected
    monkeypatch.setenv(env_var, "15")
    assert seconds_setting(env_var, lambda: cm.get(key), 42.0) == 15.0


class TestConfigManagerInit:
    """Test ConfigManager initialization."""

    def test_default_config(self, config_path):
        """ConfigManager starts with default config when no file exists."""
        cm = ConfigManager(config_path)
        assert cm.config == DEFAULT_CONFIG

    def test_loads_existing_config(self, config_path):
        """ConfigManager loads config from existing file."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"sdk": "opencode", "claude_code_model": "claude-opus-4-6"}))
        cm = ConfigManager(config_path)
        assert cm.get("sdk") == "opencode"
        assert cm.get("claude_code_model") == "claude-opus-4-6"

    def test_ignores_invalid_keys(self, config_path):
        """ConfigManager ignores keys not in DEFAULT_CONFIG."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"sdk": "claude", "unknown_key": "value"}))
        cm = ConfigManager(config_path)
        assert "unknown_key" not in cm.config

    def test_corrupted_json_falls_back_to_defaults(self, config_path):
        """ConfigManager uses defaults when config file has invalid JSON."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("not valid json {{{")
        cm = ConfigManager(config_path)
        assert cm.config == DEFAULT_CONFIG

    def test_empty_file_falls_back_to_defaults(self, config_path):
        """ConfigManager uses defaults for empty file."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("")
        cm = ConfigManager(config_path)
        assert cm.config == DEFAULT_CONFIG

    @pytest.mark.parametrize("content", ["[]", '"text"', "3", "null"])
    def test_non_object_json_falls_back_to_defaults(self, config_path, capsys, content):
        """Valid JSON that is not an object must not crash every command."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(content)
        cm = ConfigManager(config_path)
        assert cm.config == DEFAULT_CONFIG
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "must contain a JSON object" in captured.err

    def test_corrupted_json_warns_on_stderr(self, config_path, capsys):
        """A config that cannot be parsed is reported, not silently dropped."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text("{oops")
        ConfigManager(config_path)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert str(config_path) in captured.err


class TestConfigMigration:
    """Test backward compatibility migrations."""

    def test_migrate_model_to_claude_code_model(self, config_path):
        """Old 'model' key migrates to 'claude_code_model'."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"model": "claude-opus-4-6"}))
        cm = ConfigManager(config_path)
        assert cm.get("claude_code_model") == "claude-opus-4-6"

    def test_no_migrate_if_claude_code_model_exists(self, config_path):
        """Migration skipped if 'claude_code_model' already set."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"model": "old", "claude_code_model": "new"}))
        cm = ConfigManager(config_path)
        assert cm.get("claude_code_model") == "new"

    def test_removed_browser_use_provider_resets_to_auto(self, config_path):
        """Legacy 'browser-use' agent_provider falls back to 'auto'."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"agent_provider": "browser-use"}))
        cm = ConfigManager(config_path)
        assert cm.get("agent_provider") == "auto"

    def test_removed_stagehand_provider_resets_to_auto(self, config_path):
        """Legacy 'stagehand' agent_provider falls back to 'auto'."""
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"agent_provider": "stagehand"}))
        cm = ConfigManager(config_path)
        assert cm.get("agent_provider") == "auto"


class TestConfigManagerOperations:
    """Test get/set/update/save operations."""

    @pytest.mark.parametrize("delete_file", [True, False])
    def test_removed_settings_go_back_to_their_defaults(self, config_path, delete_file):
        manager = ConfigManager(config_path)
        manager.update({"hide_credentials": False, "sdk": "codex", "sandbox": True})
        if delete_file:
            config_path.unlink()
        else:
            config_path.write_text("{}")
        manager.load()
        assert manager.config == DEFAULT_CONFIG

    def test_get_existing_key(self, config_path):
        """Get returns value for existing key."""
        cm = ConfigManager(config_path)
        assert cm.get("output_language") == "python"

    def test_claude_is_the_agent_only_where_its_package_is(self, config_path, monkeypatch):
        assert ConfigManager(config_path).get("sdk") == ""
        monkeypatch.setattr(config_module, "importable", lambda module: module == "claude_agent_sdk")
        assert ConfigManager(config_path).get("sdk") == "claude"
        config_path.write_text(json.dumps({"sdk": "codex"}))
        assert ConfigManager(config_path).get("sdk") == "codex"

    def test_get_missing_key_returns_default(self, config_path):
        """Get returns default for missing key."""
        cm = ConfigManager(config_path)
        assert cm.get("nonexistent", "fallback") == "fallback"

    def test_get_missing_key_returns_none(self, config_path):
        """Get returns None by default for missing key."""
        cm = ConfigManager(config_path)
        assert cm.get("nonexistent") is None

    def test_set_saves_to_disk(self, config_path):
        """Set persists value to config file."""
        cm = ConfigManager(config_path)
        cm.set("sdk", "opencode")
        assert cm.get("sdk") == "opencode"

        # Verify it was saved to disk
        with open(config_path) as f:
            data = json.load(f)
        assert data["sdk"] == "opencode"

    def test_update_multiple_keys(self, config_path):
        """Update persists multiple values."""
        cm = ConfigManager(config_path)
        cm.update({"sdk": "opencode", "claude_code_model": "claude-haiku-4-5"})
        assert cm.get("sdk") == "opencode"
        assert cm.get("claude_code_model") == "claude-haiku-4-5"

        # Verify on disk
        with open(config_path) as f:
            data = json.load(f)
        assert data["sdk"] == "opencode"

    def test_save_creates_parent_dirs(self, tmp_path):
        """Save creates parent directories if they don't exist."""
        config_path = tmp_path / "nested" / "dir" / "config.json"
        cm = ConfigManager(config_path)
        cm.save()
        assert config_path.exists()

    def test_save_format(self, config_path):
        """Saved config has indented JSON."""
        cm = ConfigManager(config_path)
        cm.save()
        content = config_path.read_text()
        # Check it's indented (not compact)
        assert "\n" in content
        assert "    " in content


class TestDefaultConfig:
    """Test DEFAULT_CONFIG has expected keys."""

    def test_has_required_keys(self):
        """DEFAULT_CONFIG contains all expected keys."""
        expected_keys = {
            "agent_provider",
            "chrome_browser_url",
            "agent_browser_notes",
            "agent_browser_npx_package",
            "antigravity_model",
            "antigravity_thinking_level",
            "claude_code_model",
            "claude_setting_sources",
            "claude_effort",
            "codex_effort",
            "codex_home",
            "codex_model",
            "copilot_model",
            "cursor_model",
            "hermes_max_turns",
            "agy_model",
            "hermes_model",
            "isolated",
            "sandbox",
            "hide_credentials",
            "allowed_origins",
            "isolated_model",
            "hermes_provider",
            "cursor_setting_sources",
            "cursor_web_search",
            "opencode_model",
            "opencode_provider",
            "opencode_auto_start",
            "opencode_base_url",
            "opencode_npx_package",
            "opencode_silence_limit",
            "copilot_silence_limit",
            "ollama_auto_start",
            "ollama_base_url",
            "output_dir",
            "output_language",
            "real_time_sync",
            "generate_cli",
            "generate_mcp",
            "generate_receipt",
            "manual_browser",
            "editor",
            "sdk",
        }
        assert set(DEFAULT_CONFIG.keys()) == expected_keys

    def test_default_values(self):
        """DEFAULT_CONFIG has expected default values."""
        assert DEFAULT_CONFIG["sdk"] == ""
        assert DEFAULT_CONFIG["output_dir"] is None
        assert DEFAULT_CONFIG["output_language"] == "python"
        assert DEFAULT_CONFIG["real_time_sync"] is True
        assert DEFAULT_CONFIG["cursor_model"] == "composer-2.5"
        assert DEFAULT_CONFIG["cursor_web_search"] is True
        assert DEFAULT_CONFIG["cursor_setting_sources"] is None
        assert DEFAULT_CONFIG["codex_model"] is None
        assert DEFAULT_CONFIG["codex_effort"] is None
        assert DEFAULT_CONFIG["codex_home"] is None
        assert DEFAULT_CONFIG["opencode_provider"] == "opencode"
        assert DEFAULT_CONFIG["opencode_model"] == "big-pickle"
        assert DEFAULT_CONFIG["opencode_auto_start"] is True
        assert DEFAULT_CONFIG["opencode_npx_package"] == "@opencode/cli@2.6.6"
        assert DEFAULT_CONFIG["opencode_silence_limit"] is None
        assert DEFAULT_CONFIG["copilot_silence_limit"] is None
        assert DEFAULT_CONFIG["ollama_auto_start"] is True
        assert DEFAULT_CONFIG["ollama_base_url"] == "http://127.0.0.1:11434"


def test_effort_defaults_to_each_models_own():
    from reverse_api.config import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["claude_effort"] is None


def test_list_defaults_are_not_shared_between_configs(tmp_path):
    from reverse_api.config import ConfigManager

    first = ConfigManager(tmp_path / "a.json")
    first.config["claude_setting_sources"].append("user")
    assert ConfigManager(tmp_path / "b.json").config["claude_setting_sources"] == []


def test_every_npx_package_rae_runs_is_an_exact_release():
    import re

    from reverse_api.browser.chrome import CHROME_DEVTOOLS_MCP_PACKAGE
    from reverse_api.config import DEFAULT_CONFIG, PLAYWRIGHT_MCP_PACKAGE

    packages = [
        DEFAULT_CONFIG["opencode_npx_package"],
        DEFAULT_CONFIG["agent_browser_npx_package"],
        CHROME_DEVTOOLS_MCP_PACKAGE,
        PLAYWRIGHT_MCP_PACKAGE,
    ]
    assert all(re.fullmatch(r"[a-z0-9@/._-]+@\d+\.\d+\.\d+", p) for p in packages), packages


def test_a_saved_floating_default_takes_the_pinned_one(tmp_path):
    import json

    from reverse_api.config import DEFAULT_CONFIG, ConfigManager

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"opencode_npx_package": "opencode-ai@latest", "agent_browser_npx_package": "agent-browser@0"}))
    config = ConfigManager(path)
    assert config.get("opencode_npx_package") == DEFAULT_CONFIG["opencode_npx_package"]
    assert config.get("agent_browser_npx_package") == DEFAULT_CONFIG["agent_browser_npx_package"]


def test_a_chosen_package_version_is_kept(tmp_path):
    import json

    from reverse_api.config import ConfigManager

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"opencode_npx_package": "@opencode/cli@2.7.0"}))
    assert ConfigManager(path).get("opencode_npx_package") == "@opencode/cli@2.7.0"


@pytest.mark.parametrize("saved", ["opencode-ai", "opencode-ai@1.19.6", "opencode-ai@1.20.0"])
def test_an_opencode_1_package_gives_way_to_the_default(tmp_path, saved):
    import json

    from reverse_api.config import DEFAULT_CONFIG, ConfigManager

    path = tmp_path / "config.json"
    path.write_text(json.dumps({"opencode_npx_package": saved}))
    assert ConfigManager(path).get("opencode_npx_package") == DEFAULT_CONFIG["opencode_npx_package"]


def test_every_setting_read_without_a_check_has_a_declared_type():
    from reverse_api.config import _CONFIG_TYPES, _POLICY_KEYS, DEFAULT_CONFIG

    assert set(_CONFIG_TYPES) == set(DEFAULT_CONFIG) - {"claude_setting_sources"} - _POLICY_KEYS


@pytest.mark.parametrize("saved", [{"isolated": "yes"}, {"allowed_origins": "https://app.example.com"}, {"isolated_model": 5}])
def test_an_isolation_setting_of_another_type_reaches_the_policy_and_refuses_it(config_path, capsys, saved):
    from reverse_api.isolation.policy import IsolationError, resolve

    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"isolated": True, **saved}))
    cm = ConfigManager(config_path)
    (key,) = saved
    assert cm.get(key) == saved[key]
    assert "ignored" not in capsys.readouterr().err
    with pytest.raises(IsolationError):
        resolve(cm, environ={})


class TestWrongTypes:
    """A setting saved with another JSON type falls back to its default instead of crashing a command."""

    @pytest.mark.parametrize(
        "saved",
        [
            {"sdk": ["claude"]},
            {"output_dir": 123},
            {"output_language": 7},
            {"real_time_sync": "yes"},
            {"chrome_browser_url": 9222},
            {"hermes_max_turns": "many"},
            {"hermes_max_turns": True},
            {"opencode_silence_limit": "10m"},
            {"copilot_silence_limit": True},
        ],
        ids=lambda saved: next(iter(saved)),
    )
    def test_a_wrong_type_gives_way_to_the_default(self, config_path, capsys, saved):
        from reverse_api.config import DEFAULT_CONFIG, ConfigManager

        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(saved))
        cm = ConfigManager(config_path)
        (key,) = saved
        assert cm.get(key) == DEFAULT_CONFIG[key]
        captured = capsys.readouterr()
        assert captured.out == ""
        assert f"ignored {key} in {config_path}" in captured.err
        assert "using the default" in captured.err

    def test_values_of_the_declared_type_stay(self, config_path):
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            json.dumps(
                {
                    "sdk": "opencode",
                    "output_dir": "~/out",
                    "real_time_sync": False,
                    "hermes_max_turns": 5,
                    "claude_setting_sources": ["user"],
                    "cursor_setting_sources": None,
                    "opencode_silence_limit": 900.5,
                    "copilot_silence_limit": 1200,
                }
            )
        )
        cm = ConfigManager(config_path)
        assert cm.get("opencode_silence_limit") == 900.5 and cm.get("copilot_silence_limit") == 1200
        assert cm.get("sdk") == "opencode"
        assert cm.get("output_dir") == "~/out"
        assert cm.get("real_time_sync") is False
        assert cm.get("hermes_max_turns") == 5
        assert cm.get("claude_setting_sources") == ["user"]
        assert cm.get("cursor_setting_sources") is None


class TestSavesAgainstTheFileAsItIs:
    def test_a_copy_read_earlier_never_turns_isolation_off(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text("{}")
        stale = ConfigManager(path)
        path.write_text(json.dumps({"isolated": True, "isolated_model": "qwen3:8b", "sdk": "opencode"}))
        stale.set("claude_effort", "high")
        saved = json.loads(path.read_text())
        assert saved["isolated"] is True and saved["isolated_model"] == "qwen3:8b" and saved["sdk"] == "opencode"
        assert saved["claude_effort"] == "high"

    def test_a_file_that_cannot_be_read_is_not_overwritten(self, tmp_path):
        path = tmp_path / "config.json"
        path.write_text("{}")
        manager = ConfigManager(path)
        path.write_text('{"isolated": true,')
        manager.set("claude_effort", "high")
        assert path.read_text() == '{"isolated": true,' and manager.get("claude_effort") == "high"

    def test_overlapping_saves_preserve_isolation_and_other_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A settings write based on an older read must not undo isolation enabled by a concurrent writer."""
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from reverse_api.system import processes

        path = tmp_path / "config.json"
        path.write_text('{"isolated": false}', encoding="utf-8")
        isolation = ConfigManager(path)
        preferences = ConfigManager(path)
        first_read, second_attempt, release_first = Event(), Event(), Event()
        read_bytes = Path.read_bytes
        try_lock = processes.try_lock

        def pause_first_read(file: Path) -> bytes:
            data = read_bytes(file)
            if file == path:
                if not first_read.is_set():
                    first_read.set()
                    assert release_first.wait(10)
                else:
                    second_attempt.set()
            return data

        def observe_contention(handle: IO[Any]) -> bool:
            acquired = try_lock(handle)
            if not acquired:
                second_attempt.set()
            return acquired

        monkeypatch.setattr(Path, "read_bytes", pause_first_read)
        monkeypatch.setattr(processes, "try_lock", observe_contention)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(isolation.set, "isolated", True)
            try:
                assert first_read.wait(10)
                second = pool.submit(preferences.set, "claude_effort", "high")
                assert second_attempt.wait(10)
            finally:
                release_first.set()
            first.result(timeout=15)
            second.result(timeout=15)

        assert json.loads(path.read_text(encoding="utf-8")) == {"isolated": True, "claude_effort": "high"}

    def test_save_without_lock_does_not_overwrite_config(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """If the file cannot be locked, do not risk losing another process's settings."""
        from contextlib import nullcontext

        from reverse_api.system import processes

        path = tmp_path / "config.json"
        path.write_text('{"isolated": true}', encoding="utf-8")
        manager = ConfigManager(path)
        monkeypatch.setattr(processes, "held_lock", lambda _path: nullcontext(False))
        manager.set("claude_effort", "high")
        assert path.read_text(encoding="utf-8") == '{"isolated": true}'
        assert manager.get("claude_effort") == "high"
        assert "could not lock" in capsys.readouterr().err

    def test_failed_replace_removes_temporary_config(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """An interrupted atomic replacement keeps the old settings and removes the temporary file."""
        import os

        path = tmp_path / "config.json"
        path.write_text('{"isolated": true}', encoding="utf-8")
        manager = ConfigManager(path)

        def fail_replace(*args: object) -> None:
            raise OSError("replace failed")

        monkeypatch.setattr(os, "replace", fail_replace)
        with pytest.raises(OSError, match="replace failed"):
            manager.set("claude_effort", "high")
        assert path.read_text(encoding="utf-8") == '{"isolated": true}'
        assert not list(tmp_path.glob(".config.json.*.tmp"))
