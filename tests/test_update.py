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
from reverse_api.system import installation


@pytest.fixture
def rae(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SimpleNamespace:
    """rae 1.0.0 from PyPI in an environment of its own, whose installer brings `gets`; PyPI has 1.1.0."""
    state = SimpleNamespace(version="1.0.0", gets="1.1.0", code=0, ran=[], direct_url=None, installer="pip\n", requires=[], others=set())

    def version(name: str) -> str:
        if name == installation.PACKAGE and state.version:
            return state.version
        if name in state.others:
            return "1"
        raise installation.metadata.PackageNotFoundError(name)

    def run(command: list[str]) -> Any:
        state.ran.append(command)
        state.version = state.gets
        return SimpleNamespace(returncode=state.code)

    monkeypatch.setattr(update, "__version__", "1.0.0")
    monkeypatch.setattr(update, "latest_version", lambda timeout: "1.1.0")
    monkeypatch.setattr(installation.metadata, "version", version)
    files = {"direct_url.json": lambda: state.direct_url, "INSTALLER": lambda: state.installer}
    monkeypatch.setattr(installation.metadata, "distribution", lambda _: SimpleNamespace(read_text=lambda name: files[name]()))
    monkeypatch.setattr(installation.metadata, "requires", lambda _: state.requires)
    monkeypatch.setattr(installation.importlib.util, "find_spec", lambda _: object())
    monkeypatch.setattr(installation, "trusted_which", lambda name: f"/bin/{name}")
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
        ("pipx_metadata.json", ["/bin/pipx", "upgrade", "--include-injected", "reverse-api-engineer@work"]),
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
        monkeypatch.setattr(installation, "trusted_which", lambda _: None)
        assert "not on your PATH: run `uv tool upgrade reverse-api-engineer" in self.refused(rae)

    def test_windows(self, rae, monkeypatch, tmp_path):
        (tmp_path / "uv-receipt.toml").touch()
        monkeypatch.setattr(sys, "platform", "win32")
        assert "run `uv tool upgrade reverse-api-engineer" in self.refused(rae)


class TestAdding:
    """The command that adds an agent's package, next to what rae already has."""

    REQUIRES = ["click>=8", "claude-agent-sdk>=0.2; extra == 'claude'", "starlette>=1; extra == 'claude'", "openai-codex<1,>=0.1; extra == 'codex'"]

    def added(self, tmp_path: Path, receipt: str) -> list[str]:
        (tmp_path / "uv-receipt.toml").write_text(f"[tool]\n{receipt}", encoding="utf-8")
        return installation.adding("claude", "claude-agent-sdk")[3:]

    @pytest.mark.parametrize(
        ("receipt", "arguments"),
        [
            ('requirements = [{ name = "reverse-api-engineer" }]', "reverse-api-engineer[claude]"),
            (
                'requirements = [{ name = "reverse-api-engineer", extras = ["manual", "codex"], specifier = "==1.0.0" }]\npython = "3.13"',
                "reverse-api-engineer[claude,codex,manual]==1.0.0 --python 3.13",
            ),
            (
                'requirements = [{ name = "six" }, { name = "reverse-api-engineer" }, { name = "httpie", extras = ["socks"], specifier = ">3" }]\n'
                'entrypoints = [{ name = "rae", from = "reverse-api-engineer" }, { name = "http", from = "httpie" }]',
                "--with six reverse-api-engineer[claude] --with-executables-from httpie[socks]>3",
            ),
            (
                'requirements = [{ name = "reverse-api-engineer" }]\n[tool.options]\nindex = [\n'
                '{ name = "corp", url = "https://a.example", explicit = false, default = false, format = "simple", authenticate = "auto" },\n'
                '{ url = "https://b.example", default = true }]\nfind-links = ["/wheels"]\ncompile-bytecode = true\n'
                'exclude-newer = "2026-12-26T11:10:02Z"\nexclude-newer-span = "P7D"',
                "reverse-api-engineer[claude] --index corp=https://a.example --default-index https://b.example --find-links /wheels "
                "--compile-bytecode --exclude-newer P7D",
            ),
        ],
        ids=["plain", "extras", "other packages", "options"],
    )
    def test_uv_is_told_again_what_it_forgets(self, rae, tmp_path, receipt, arguments):
        assert self.added(tmp_path, receipt) == arguments.split()

    @pytest.mark.parametrize(
        "receipt",
        [
            'requirements = [{ name = "reverse-api-engineer" }]\noverrides = [{ name = "six" }]',
            'requirements = [{ name = "reverse-api-engineer" }, { name = "six", git = "https://a.example" }]',
            'requirements = [{ name = "reverse-api-engineer" }]\n[tool.options]\nno-build = false',
            'requirements = [{ name = "reverse-api-engineer" }]\n[tool.options]\nindex = [{ url = "https://a.example", explicit = true }]',
            'requirements = [{ name = "reverse-api-engineer" }]\n[tool.options]\n'
            'index = [{ url = "https://a.example", ignore-error-codes = [403] }]',
            "requirements = 3",
            "cut = ",
        ],
    )
    def test_what_rae_cannot_repeat_is_left_to_the_user(self, rae, tmp_path, receipt):
        with pytest.raises(installation.ByHand, match=r"run `uv tool install 'reverse-api-engineer\[claude\]'` with them again"):
            self.added(tmp_path, receipt)

    def test_pipx_gets_the_package_of_the_agent(self, rae, tmp_path):
        rae.requires = self.REQUIRES
        (tmp_path / "pipx_metadata.json").touch()
        assert installation.adding("claude", "claude-agent-sdk") == ["/bin/pipx", "inject", tmp_path.name, "claude-agent-sdk>=0.2"]

    def test_a_package_that_lost_its_files_is_installed_again(self, rae, tmp_path):
        rae.requires, rae.others = self.REQUIRES, {"claude-agent-sdk"}
        pip = installation.adding("claude", "claude-agent-sdk")
        assert pip[3:] == ["pip", "install", "--force-reinstall", "claude-agent-sdk>=0.2"]
        (tmp_path / "pipx_metadata.json").touch()
        assert installation.adding("claude", "claude-agent-sdk")[1:-1] == ["runpip", tmp_path.name, "install", "--force-reinstall"]
        receipt = '[tool]\nrequirements = [{ name = "reverse-api-engineer" }]'
        (tmp_path / "uv-receipt.toml").write_text(receipt, encoding="utf-8")
        assert installation.adding("claude", "claude-agent-sdk")[-2:] == ["--reinstall-package", "claude-agent-sdk"]

    @pytest.mark.parametrize(("there", "old"), [("0.1.99", True), ("0.2", False), ("0.10.1", False), (None, False)])
    def test_outdated(self, rae, monkeypatch, there, old):
        rae.requires = self.REQUIRES
        monkeypatch.setattr(installation, "version_of", {"claude-agent-sdk": there, "reverse-api-engineer": "1.0.0"}.get)
        assert installation.outdated("claude", "claude-agent-sdk") is old

    def test_pip(self, rae):
        assert installation.adding("claude", "claude-agent-sdk") == [sys.executable, "-P", "-m", "pip", "install", "reverse-api-engineer[claude]"]

    def test_a_command_to_copy_names_this_python(self, rae):
        assert installation.how_to_add("claude", "claude-agent-sdk").startswith(f"run `{sys.executable} -P -m pip install ")

    def test_windows_does_not_take_a_version_for_a_file(self, rae, monkeypatch, tmp_path):
        rae.requires = self.REQUIRES
        (tmp_path / "pipx_metadata.json").touch()
        monkeypatch.setattr(sys, "platform", "win32")
        assert f'run `pipx inject {tmp_path.name} "claude-agent-sdk>=0.2"`' in installation.how_to_add("claude", "claude-agent-sdk")

    def test_by_hand(self, rae, monkeypatch, tmp_path):
        rae.direct_url = '{"url": "file:///src"}'
        assert "uv sync --inexact --extra claude" in installation.how_to_add("claude", "claude-agent-sdk")
        rae.direct_url = None
        monkeypatch.setattr(sys, "prefix", str(tmp_path / "archive-v0" / "abc"))
        assert "run `uvx --from 'reverse-api-engineer[claude]' reverse-api-engineer`" in installation.how_to_add("claude", "claude-agent-sdk")


def test_a_package_left_in_pieces_is_not_installed(monkeypatch, tmp_path):
    (tmp_path / "left_in_pieces" / "__pycache__").mkdir(parents=True)
    monkeypatch.syspath_prepend(str(tmp_path))
    assert not installation.importable("left_in_pieces")
    assert not installation.importable("no_such_parent.module")
    assert installation.importable("json.decoder")
