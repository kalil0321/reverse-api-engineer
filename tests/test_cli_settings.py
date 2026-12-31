"""Tests for the settings the session's /settings reads and offers."""

from unittest.mock import MagicMock, patch

import pytest

from reverse_api.cli import commands as cli
from reverse_api.config import DEFAULT_OPENCODE_MODEL
from reverse_api.engines import models as model_choices
from reverse_api.engines.opencode import server as opencode_server
from reverse_api.engines.registry import SDKS
from reverse_api.runs import context


@pytest.mark.parametrize("sdk,key,default", [
    ("claude", "claude_code_model", "claude-sonnet-5-6"),
    ("opencode", "opencode_model", DEFAULT_OPENCODE_MODEL),
    ("copilot", "copilot_model", "gpt-5"),
    ("cursor", "cursor_model", "composer-2.5"),
    ("codex", "codex_model", ""),  # Codex picks the account's default model
    ("hermes", "hermes_model", "hermes default"),
    ("antigravity", "antigravity_model", "gemini-4-hydrogen"),
])
@pytest.mark.parametrize("saved", [None, "", "custom-model"])
@pytest.mark.parametrize("infer_sdk", [False, True])
def test_default_model_handles_empty_settings(sdk, key, default, saved, infer_sdk):
    with patch.object(context.config_manager, "get", side_effect=lambda name, fallback=None: {"sdk": sdk, key: saved}.get(name, fallback)):
        assert model_choices.default_model_for_configured_sdk(None if infer_sdk else sdk) == (saved or default)
        if sdk == "claude":
            assert SDKS[sdk].engineer_model(context.config_manager, None, None) == (saved or default)


def _catalog():
    return {
        "default": {"opencode": "big-pickle"},
        "providers": [
            {
                "id": "opencode",
                "name": "OpenCode Zen",
                "models": {
                    "big-pickle": {
                        "name": "Big Pickle",
                        "status": "active",
                        "cost": [{"input": 0, "output": 0}],
                        "capabilities": {"tools": True},
                    },
                    "no-tools": {
                        "status": "active",
                        "capabilities": {"tools": False},
                    },
                },
            }
        ],
    }


def test_opencode_models_are_the_tool_capable_ones_with_free_and_default_marked():
    assert model_choices.opencode_model_choices(_catalog(), "opencode") == [("big-pickle", "big-pickle — Big Pickle  (free, default)")]


def test_a_malformed_provider_entry_is_skipped():
    catalog = {**_catalog(), "providers": [None, "opencode", *_catalog()["providers"]]}
    assert [provider_id for provider_id, _ in model_choices.opencode_provider_choices(catalog)] == ["opencode", "ollama"]


def test_opencode_providers_always_offer_ollama():
    """Ollama can start itself even when OpenCode's catalog does not list it yet."""
    zen, ollama = ("opencode", "opencode — OpenCode Zen"), ("ollama", "ollama — installed local models")
    assert model_choices.opencode_provider_choices(_catalog()) == [zen, ollama]
    assert model_choices.opencode_provider_choices({"providers": []}) == [("ollama", "ollama — installed local models")]


def test_model_flag_takes_another_sdks_own_model_ids(monkeypatch):
    import click

    config = MagicMock()
    monkeypatch.setattr(context, "config_manager", config)
    config.get.side_effect = lambda key, default=None: {"sdk": "codex"}.get(key, default)
    assert model_choices.ModelChoice().convert("gpt-6.1-sol", None, None) == "gpt-6.1-sol"
    config.get.side_effect = lambda key, default=None: {"sdk": "claude"}.get(key, default)
    with pytest.raises(click.BadParameter):
        model_choices.ModelChoice().convert("gpt-6.1-sol", None, None)


def test_model_flag_accepts_retired_ids_but_lists_current_ones():
    from click.testing import CliRunner

    choice = model_choices.ModelChoice()
    assert choice.convert("claude-sonnet-4-6", None, None) == "claude-sonnet-4-6"
    assert choice.convert("claude-haiku-4-5", None, None) == "claude-haiku-4-5"
    assert choice.convert("claude-haiku-5-5", None, None) == "claude-haiku-5-5"
    help_text = CliRunner().invoke(cli.main, ["agent", "--help"]).output
    assert "claude-haiku-5-5" in help_text and "claude-sonnet-4-6" not in help_text


async def test_the_settings_keep_the_catalog_the_server_lists_last(monkeypatch):

    def snapshot(tools: bool) -> dict:
        model = {"status": "active", "capabilities": {"tools": tools}}
        return {"default": {}, "providers": [{"id": "opencode", "name": "OpenCode", "models": {"big-pickle": model}}]}

    # A server that just started finds the model's tools a moment later: the number of models stays the same.
    snapshots = [snapshot(False), snapshot(False), snapshot(True), snapshot(True)]

    async def catalog(*args, **kwargs):
        return snapshots.pop(0) if len(snapshots) > 1 else snapshots[0]

    monkeypatch.setattr(opencode_server, "ensure_opencode_server", MagicMock(side_effect=_started))
    monkeypatch.setattr("reverse_api.engines.opencode.catalog.get_opencode_model_catalog", catalog)
    monkeypatch.setattr(model_choices, "_CATALOG_POLL", 0.01)
    monkeypatch.setattr(model_choices, "_CATALOG_SETTLE", 0.1)

    listed = await model_choices.load_opencode_catalog()

    assert [c for c, _ in model_choices.opencode_model_choices(listed, "opencode")] == ["big-pickle"]


async def _started(*args, **kwargs):
    from reverse_api.engines.opencode.server import OpenCodeServerStatus

    return OpenCodeServerStatus(health={"version": "2.6.6"}, started=True)
