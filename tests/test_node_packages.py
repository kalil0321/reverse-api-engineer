"""The npm packages rae starts: its own copy of an exact version, started with node, and npx otherwise."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from reverse_api import node_packages
from reverse_api.agent_mode import BrowserServer

INSTALL = node_packages._install  # the real one: tests otherwise never install
NODE = "/opt/node/bin/node"


@pytest.fixture
def node(monkeypatch):
    monkeypatch.setattr(node_packages.shutil, "which", lambda name: {"node": NODE, "npm": "/opt/node/bin/npm"}.get(name))


def write_package(root: Path, name: str, bins: Any, script: str = "bin/cli.js") -> Path:
    package_dir = root / "node_modules" / name
    (package_dir / script).parent.mkdir(parents=True, exist_ok=True)
    (package_dir / script).write_text("#!/usr/bin/env node\n")
    (package_dir / "package.json").write_text(json.dumps({"name": name, "bin": bins}))
    return (package_dir / script).resolve()


@pytest.mark.parametrize(
    "spec,name,bins",
    [
        ("chrome-devtools-mcp@1.12.0", "chrome-devtools-mcp", {"chrome-devtools": "bin/other.js", "chrome-devtools-mcp": "bin/cli.js"}),
        ("@opencode/cli@2.6.6", "@opencode/cli", "bin/cli.js"),
    ],
)
def test_an_installed_exact_version_starts_with_node(app_dir, node, spec, name, bins):
    root = app_dir / "node" / spec.replace("/", "+")
    entry = write_package(root, name, bins)
    assert node_packages.node_command(spec, ["--headless"]) == [NODE, str(entry), "--headless"]


@pytest.mark.parametrize("spec", ["chrome-devtools-mcp", "chrome-devtools-mcp@latest", "chrome-devtools-mcp@^1.12.0"])
def test_a_version_that_can_move_goes_through_npx(app_dir, node, spec):
    assert node_packages.node_command(spec, ["--x"]) == ["npx", "-y", spec, "--x"]


def test_without_node_it_goes_through_npx(app_dir, monkeypatch):
    monkeypatch.setattr(node_packages.shutil, "which", lambda name: None)
    assert node_packages.node_command("chrome-devtools-mcp@1.12.0", []) == ["npx", "-y", "chrome-devtools-mcp@1.12.0"]


def test_the_first_use_installs_the_copy_whole_and_only_once(app_dir, node, monkeypatch):
    monkeypatch.setattr(node_packages, "_install", INSTALL)
    installs: list[list[str]] = []

    def npm(command, **kwargs):
        installs.append(command)
        staging = Path(command[command.index("--prefix") + 1])
        write_package(staging, "chrome-devtools-mcp", {"chrome-devtools-mcp": "bin/cli.js"})
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(node_packages.subprocess, "run", npm)

    first = node_packages.node_command("chrome-devtools-mcp@1.12.0", [])
    second = node_packages.node_command("chrome-devtools-mcp@1.12.0", [])

    root = app_dir / "node" / "chrome-devtools-mcp@1.12.0"
    assert first == second == [NODE, str((root / "node_modules/chrome-devtools-mcp/bin/cli.js").resolve())]
    assert len(installs) == 1 and installs[0][-1] == "chrome-devtools-mcp@1.12.0"
    assert sorted(p.name for p in (app_dir / "node").iterdir()) == ["chrome-devtools-mcp@1.12.0"]


@pytest.mark.parametrize("outcome", ["fails", "times out"])
def test_a_failed_install_goes_through_npx_and_leaves_nothing(app_dir, node, monkeypatch, outcome):
    monkeypatch.setattr(node_packages, "_install", INSTALL)

    def npm(command, **kwargs):
        if outcome == "times out":
            raise subprocess.TimeoutExpired(command, 300)
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(node_packages.subprocess, "run", npm)
    assert node_packages.node_command("chrome-devtools-mcp@1.12.0", [])[0] == "npx"
    assert list((app_dir / "node").iterdir()) == []


def test_a_bin_outside_its_package_is_not_started(app_dir, node):
    root = app_dir / "node" / "evil@1.0.0"
    write_package(root, "evil", "../../outside.js", script="bin/cli.js")
    (root / "outside.js").write_text("")
    assert node_packages.node_command("evil@1.0.0", [])[0] == "npx"


def test_a_server_on_another_machine_goes_through_npx(app_dir, node):
    write_package(app_dir / "node" / "chrome-devtools-mcp@1.12.0", "chrome-devtools-mcp", "bin/cli.js")
    server = BrowserServer("chrome-devtools", "chrome-devtools-mcp@1.12.0", ["--headless"])
    assert server.command()[0] == NODE
    assert server.command(here=False) == ["npx", "-y", "chrome-devtools-mcp@1.12.0", "--headless"]


@pytest.mark.parametrize("base_url,starts", [("http://127.0.0.1:4096", NODE), ("http://gpu-box:4096", "npx")])
def test_opencode_starts_rae_s_copy_only_on_its_own_machine(app_dir, node, tmp_path, monkeypatch, base_url, starts):
    from reverse_api.auto_engineer import OpenCodeAutoEngineer
    from reverse_api.chrome_mcp import CHROME_DEVTOOLS_MCP_PACKAGE

    write_package(app_dir / "node" / CHROME_DEVTOOLS_MCP_PACKAGE, "chrome-devtools-mcp", "bin/cli.js")
    eng = OpenCodeAutoEngineer(
        run_id="run1", prompt="the jobs api", output_dir=str(tmp_path), agent_provider="chrome-mcp", headless=True,
        interactive=False, sdk="opencode", opencode_provider="anthropic", opencode_model="claude-opus-4-6",
    )
    eng.BASE_URL = base_url
    assert eng._get_opencode_mcp_config()["command"][0] == starts
