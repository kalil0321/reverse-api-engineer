"""The npm packages rae starts: its own copy of an exact version, started with node, and npx until it has one."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from reverse_api import node_packages
from reverse_api.agent_mode import BrowserServer

INSTALL_LATER = node_packages._install_later  # the real one: tests otherwise never start an install
NODE = "/opt/node/bin/node"
SPEC = "chrome-devtools-mcp@1.12.0"


@pytest.fixture
def node(monkeypatch):
    monkeypatch.setattr(node_packages, "trusted_which", lambda name: {"node": NODE, "npm": "/opt/node/bin/npm"}.get(name))


def write_package(root: Path, name: str, bins: Any, version: str = "1.12.0", script: str = "bin/cli.js") -> Path:
    package_dir = root / "node_modules" / name
    (package_dir / script).parent.mkdir(parents=True, exist_ok=True)
    (package_dir / script).write_text("#!/usr/bin/env node\n")
    (package_dir / "package.json").write_text(json.dumps({"name": name, "version": version, "bin": bins}))
    return (package_dir / script).resolve()


def copy_root(app_dir: Path, spec: str = SPEC) -> Path:
    return app_dir / "node" / spec.replace("/", "+")


@pytest.mark.parametrize(
    "spec,name,bins",
    [
        (SPEC, "chrome-devtools-mcp", {"chrome-devtools": "bin/other.js", "chrome-devtools-mcp": "bin/cli.js"}),
        ("@opencode/cli@2.6.6", "@opencode/cli", "bin/cli.js"),
    ],
)
def test_an_installed_exact_version_starts_with_node(app_dir, node, spec, name, bins):
    entry = write_package(copy_root(app_dir, spec), name, bins, version=spec.rsplit("@", 1)[1])
    assert node_packages.node_command(spec, ["--headless"]) == [NODE, str(entry), "--headless"]


@pytest.mark.parametrize("spec", ["chrome-devtools-mcp", "chrome-devtools-mcp@latest", "chrome-devtools-mcp@^1.12.0"])
def test_a_version_that_can_move_goes_through_npx(app_dir, node, spec):
    assert node_packages.node_command(spec, ["--x"]) == ["npx", "-y", spec, "--x"]


def test_without_node_it_goes_through_npx(app_dir, monkeypatch):
    monkeypatch.setattr(node_packages, "trusted_which", lambda name: None)
    assert node_packages.node_command(SPEC, []) == ["npx", "-y", SPEC]


def test_a_run_without_the_copy_goes_through_npx_and_starts_installing_it_for_the_next(app_dir, node, monkeypatch):
    later: list[tuple[str, Path]] = []
    monkeypatch.setattr(node_packages, "_install_later", lambda spec, root: later.append((spec, root)))
    assert node_packages.node_command(SPEC, ["--headless"]) == ["npx", "-y", SPEC, "--headless"]
    assert later == [(SPEC, copy_root(app_dir))]


def test_the_install_runs_in_a_process_of_its_own_once_at_a_time(app_dir, monkeypatch):
    started: list[tuple[list[str], dict]] = []
    monkeypatch.setattr(node_packages.subprocess, "Popen", lambda command, **kw: started.append((command, kw)))
    root = copy_root(app_dir)

    INSTALL_LATER(SPEC, root)
    root.parent.mkdir(parents=True)
    (root.parent / f"{root.name}.lock").touch()  # another process is installing it
    INSTALL_LATER(SPEC, root)

    assert [command for command, _ in started] == [[sys.executable, "-m", "reverse_api.node_packages", SPEC, str(root)]]
    detached = started[0][1]
    assert detached.get("start_new_session") or detached.get("creationflags")
    assert detached["stdin"] == detached["stdout"] == detached["stderr"] == subprocess.DEVNULL


def fake_npm(installs: list[list[str]], version: str = "1.12.0"):
    def run(command, **kwargs):
        installs.append(command)
        staging = Path(command[command.index("--prefix") + 1])
        write_package(staging, "chrome-devtools-mcp", {"chrome-devtools-mcp": "bin/cli.js"}, version=version)
        return subprocess.CompletedProcess(command, 0)

    return run


def test_an_install_publishes_a_whole_checked_copy_without_running_install_scripts(app_dir, node, monkeypatch):
    installs: list[list[str]] = []
    monkeypatch.setattr(node_packages.subprocess, "run", fake_npm(installs))
    root = copy_root(app_dir)

    assert node_packages.install(SPEC, root) and node_packages.install(SPEC, root)

    assert len(installs) == 1 and installs[0][-1] == SPEC and "--ignore-scripts" in installs[0]
    assert node_packages.node_command(SPEC, [])[0] == NODE
    assert sorted(p.name for p in root.parent.iterdir()) == [root.name]  # no staging folder, no lock


def test_an_install_replaces_a_damaged_copy(app_dir, node, monkeypatch):
    root = copy_root(app_dir)
    write_package(root, "chrome-devtools-mcp", "bin/cli.js")
    (root / "node_modules/chrome-devtools-mcp/bin/cli.js").unlink()
    monkeypatch.setattr(node_packages.subprocess, "run", fake_npm([]))

    assert node_packages.install(SPEC, root)
    assert node_packages.node_command(SPEC, [])[0] == NODE
    assert sorted(p.name for p in root.parent.iterdir()) == [root.name]


@pytest.mark.parametrize("outcome", ["fails", "times out", "installs another version"])
def test_a_failed_install_publishes_nothing(app_dir, node, monkeypatch, outcome):
    def npm(command, **kwargs):
        if outcome == "times out":
            raise subprocess.TimeoutExpired(command, 300)
        if outcome == "fails":
            return subprocess.CompletedProcess(command, 1)
        return fake_npm([], version="1.13.0")(command)

    monkeypatch.setattr(node_packages.subprocess, "run", npm)
    root = copy_root(app_dir)
    assert not node_packages.install(SPEC, root)
    assert list(root.parent.iterdir()) == []


def test_an_install_another_process_holds_is_left_to_it(app_dir, node, monkeypatch):
    root = copy_root(app_dir)
    root.parent.mkdir(parents=True)
    lock = root.parent / f"{root.name}.lock"
    lock.touch()
    monkeypatch.setattr(node_packages.subprocess, "run", fake_npm(installs := []))
    assert not node_packages.install(SPEC, root) and installs == []

    old = time.time() - node_packages._LOCK_STALE - 1
    os.utime(lock, (old, old))  # a process that died while installing
    assert node_packages.install(SPEC, root) and len(installs) == 1


def test_a_data_directory_rae_cannot_write_goes_through_npx(app_dir, node, monkeypatch):
    (app_dir / "node").write_text("not a folder")
    assert node_packages.node_command(SPEC, [])[0] == "npx"
    assert not node_packages.install(SPEC, copy_root(app_dir))


@pytest.mark.parametrize(
    "manifest",
    [
        [],
        {"name": "chrome-devtools-mcp", "version": "0.9.9", "bin": "bin/cli.js"},
        {"name": "other", "version": "1.12.0", "bin": "bin/cli.js"},
    ],
)
def test_a_copy_that_is_not_the_pinned_package_is_not_started(app_dir, node, manifest):
    root = copy_root(app_dir)
    write_package(root, "chrome-devtools-mcp", "bin/cli.js")
    (root / "node_modules/chrome-devtools-mcp/package.json").write_text(json.dumps(manifest))
    assert node_packages.node_command(SPEC, [])[0] == "npx"


def test_a_bin_or_package_outside_the_copy_is_not_started(app_dir, node, tmp_path):
    root = copy_root(app_dir, "evil@1.0.0")
    write_package(root, "evil", "../../outside.js", version="1.0.0")
    (root / "outside.js").write_text("")
    assert node_packages.node_command("evil@1.0.0", [])[0] == "npx"

    elsewhere = tmp_path / "elsewhere"
    write_package(elsewhere, "chrome-devtools-mcp", "bin/cli.js")
    (copy_root(app_dir) / "node_modules").mkdir(parents=True)
    (copy_root(app_dir) / "node_modules" / "chrome-devtools-mcp").symlink_to(elsewhere / "node_modules" / "chrome-devtools-mcp")
    assert node_packages.node_command(SPEC, [])[0] == "npx"


def test_node_and_npm_are_never_taken_from_the_working_directory(tmp_path, monkeypatch):
    here, trusted = tmp_path / "checkout", tmp_path / "bin"
    for folder in (here, trusted):
        folder.mkdir()
        executable = folder / ("node.exe" if os.name == "nt" else "node")
        executable.write_text("")
        executable.chmod(0o755)
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", "checkout", str(trusted)]))
    assert Path(node_packages.trusted_which("node") or "").parent == trusted


def test_a_server_on_another_machine_goes_through_npx(app_dir, node):
    write_package(copy_root(app_dir), "chrome-devtools-mcp", "bin/cli.js")
    server = BrowserServer("chrome-devtools", SPEC, ["--headless"])
    assert server.command()[0] == NODE
    assert server.command(here=False) == ["npx", "-y", SPEC, "--headless"]


@pytest.mark.parametrize("base_url,starts", [("http://127.0.0.1:4096", NODE), ("http://gpu-box:4096", "npx")])
def test_opencode_starts_rae_s_copy_only_on_its_own_machine(app_dir, node, tmp_path, base_url, starts):
    from reverse_api.auto_engineer import OpenCodeAutoEngineer
    from reverse_api.chrome_mcp import CHROME_DEVTOOLS_MCP_PACKAGE

    version = CHROME_DEVTOOLS_MCP_PACKAGE.rsplit("@", 1)[1]
    write_package(copy_root(app_dir, CHROME_DEVTOOLS_MCP_PACKAGE), "chrome-devtools-mcp", "bin/cli.js", version=version)
    eng = OpenCodeAutoEngineer(
        run_id="run1", prompt="the jobs api", output_dir=str(tmp_path), agent_provider="chrome-mcp", headless=True,
        interactive=False, sdk="opencode", opencode_provider="anthropic", opencode_model="claude-opus-4-6",
    )
    eng.BASE_URL = base_url
    assert eng._get_opencode_mcp_config()["command"][0] == starts
