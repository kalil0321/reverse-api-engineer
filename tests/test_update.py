"""`update`, and the short name of the command."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from click.testing import CliRunner

from reverse_api.cli import main, update


@pytest.fixture
def rae(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """rae 1.0.0 from PyPI in an environment of its own, whose installer brings `gets`; PyPI has 1.1.0."""
    state = SimpleNamespace(version="1.0.0", gets="1.1.0", code=0, ran=[], direct_url=None, installer="pip\n", requires=[])
    state.others = {update.CLAUDE_SDK}

    def version(name: str) -> str:
        if name == update.PACKAGE and state.version:
            return state.version
        if name in state.others:
            return "1"
        raise update.metadata.PackageNotFoundError(name)

    def run(command: list[str]) -> Any:
        state.ran.append(command)
        state.version = state.gets
        return SimpleNamespace(returncode=state.code)

    monkeypatch.setattr(update, "__version__", "1.0.0")
    monkeypatch.setattr(update, "latest_version", lambda timeout: "1.1.0")
    monkeypatch.setattr(update.metadata, "version", version)
    files = {"direct_url.json": lambda: state.direct_url, "INSTALLER": lambda: state.installer}
    monkeypatch.setattr(update.metadata, "distribution", lambda _: SimpleNamespace(read_text=lambda name: files[name]()))
    monkeypatch.setattr(update.metadata, "requires", lambda _: state.requires)
    monkeypatch.setattr(update.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(update, "trusted_which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(update.subprocess, "run", run)
    monkeypatch.setattr(sys, "prefix", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "darwin")
    return state


def call() -> Any:
    return CliRunner().invoke(main, ["update"])


def test_both_names_start_the_same_command():
    scripts = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert scripts == {"reverse-api-engineer": "reverse_api.cli:main", "rae": "reverse_api.cli:main"}


@pytest.mark.parametrize(
    ("receipt", "command"),
    [
        ("uv-receipt.toml", ["/bin/uv", "tool", "upgrade", "reverse-api-engineer", "--reinstall-package", "reverse-api-engineer"]),
        ("pipx_metadata.json", ["/bin/pipx", "upgrade", "reverse-api-engineer@work"]),
        (None, [sys.executable, "-P", "-m", "pip", "install", "--upgrade", "reverse-api-engineer"]),
    ],
)
def test_the_tool_that_installed_rae_updates_it(rae, tmp_path, monkeypatch, receipt, command):
    prefix = tmp_path / "reverse-api-engineer@work"
    prefix.mkdir()
    monkeypatch.setattr(sys, "prefix", str(prefix))
    if receipt:
        (prefix / receipt).touch()
    result = call()
    assert result.exit_code == 0, result.output
    assert rae.ran == [command]
    assert "1.0.0 → 1.1.0" in result.output and "rae is now 1.1.0" in result.output


def test_pip_is_told_the_extras_in_use(rae):
    rae.requires = [
        "click>=8",
        "openai-codex<1,>=0.1; extra == 'codex'",
        'playwright>=1; extra == "manual"',
        'playwright-stealth>=1; extra == "manual"',
    ]
    rae.others |= {"click", "openai-codex", "playwright"}
    assert call().exit_code == 0
    assert rae.ran[0][-1] == "reverse-api-engineer[codex]"


def test_uv_updates_a_rae_it_installed_without_the_claude_sdk(rae, tmp_path):
    rae.others.clear()
    (tmp_path / "uv-receipt.toml").write_text('overrides = [{ name = "claude-agent-sdk", marker = "python_version < \'0\'" }]')
    assert call().exit_code == 0
    assert rae.ran[0][:3] == ["/bin/uv", "tool", "upgrade"]


@pytest.mark.parametrize("latest", ["1.0.0", "0.9.0"])
def test_nothing_runs_when_rae_is_up_to_date(rae, monkeypatch, latest):
    monkeypatch.setattr(update, "latest_version", lambda timeout: latest)
    result = call()
    assert (result.exit_code, rae.ran) == (0, [])
    assert "1.0.0 is up to date" in result.output


def test_a_failed_update_is_not_a_success(rae):
    rae.code = 3
    result = call()
    assert result.exit_code == 1
    assert "exited with code 3" in result.output and "rae is now" not in result.output


def test_an_installer_that_cannot_start_or_leaves_nothing_is_an_error(rae, monkeypatch):
    rae.gets = None
    assert "the update failed" in call().output
    rae.version = "1.0.0"

    def broken(command: list[str]) -> Any:
        raise PermissionError("not executable")

    monkeypatch.setattr(update.subprocess, "run", broken)
    result = call()
    assert result.exit_code == 1
    assert "did not start: not executable" in result.output


def test_an_installer_that_keeps_the_old_version_is_not_a_success(rae):
    rae.gets = "1.0.0"
    result = call()
    assert result.exit_code == 1
    assert "still 1.0.0" in result.output


def test_an_unreachable_pypi_is_an_error(rae, monkeypatch):
    def refuse(timeout: float) -> str:
        raise OSError("no route")

    monkeypatch.setattr(update, "latest_version", refuse)
    result = call()
    assert (result.exit_code, rae.ran) == (1, [])
    assert "no route" in result.output


class TestByHand:
    """Where rae cannot replace itself, it runs nothing and says what to do."""

    def refused(self, rae: SimpleNamespace) -> str:
        result = call()
        assert (result.exit_code, rae.ran) == (1, [])
        return " ".join(result.output.split())

    def test_from_source(self, rae):
        rae.direct_url = '{"url": "file:///src"}'
        assert "not from PyPI" in self.refused(rae)

    def test_uvx(self, rae, monkeypatch, tmp_path):
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "archive-v0" / "abc"))
        assert "uvx reverse-api-engineer@latest" in self.refused(rae)

    def test_an_environment_of_another_tool(self, rae):
        rae.installer = "uv"
        assert f"uv pip install --python {sys.executable} --upgrade reverse-api-engineer" in self.refused(rae)

    def test_an_installer_that_is_not_on_the_path(self, rae, monkeypatch, tmp_path):
        (tmp_path / "uv-receipt.toml").touch()
        monkeypatch.setattr(update, "trusted_which", lambda _: None)
        assert "not on your PATH: run `uv tool upgrade reverse-api-engineer" in self.refused(rae)

    @pytest.mark.parametrize("receipt", [None, "uv-receipt.toml", "pipx_metadata.json"])
    def test_a_claude_sdk_removed_by_hand_does_not_come_back(self, rae, tmp_path, receipt):
        rae.others.clear()
        if receipt:
            (tmp_path / receipt).write_text('requirements = [{ name = "reverse-api-engineer" }]')
        assert "the update would install it: see https://reverseapi.dev/docs/installation#without-claude" in self.refused(rae)

    def test_windows(self, rae, monkeypatch, tmp_path):
        (tmp_path / "uv-receipt.toml").touch()
        monkeypatch.setattr(sys, "platform", "win32")
        assert "run `uv tool upgrade reverse-api-engineer" in self.refused(rae)
