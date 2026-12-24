"""The npm packages rae starts: its own copy of an exact version, started with node, and npx until it has one."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from reverse_api.engines.agent import BrowserServer
from reverse_api.system import node as node_packages

INSTALL_LATER = node_packages._install_later  # the real one: tests otherwise never start an install
NODE = "/opt/node/bin/node"
SPEC = "chrome-devtools-mcp@1.12.0"


@pytest.fixture
def node(monkeypatch):
    monkeypatch.setattr(node_packages, "trusted_which", lambda name: {"node": NODE, "npm": "/opt/node/bin/npm"}.get(name))


def npx(spec: str, *args: str) -> list[str]:
    return ["npx", "-y", "--ignore-scripts", spec, *args]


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
    assert node_packages.node_command(spec, ["--x"]) == npx(spec, "--x")


def test_without_node_it_goes_through_npx(app_dir, monkeypatch):
    monkeypatch.setattr(node_packages, "trusted_which", lambda name: None)
    assert node_packages.node_command(SPEC, []) == npx(SPEC)


def test_a_run_without_the_copy_goes_through_npx_and_starts_installing_it_for_the_next(app_dir, node, monkeypatch):
    later: list[tuple[str, Path]] = []
    monkeypatch.setattr(node_packages, "_install_later", lambda spec, root: later.append((spec, root)))
    assert node_packages.node_command(SPEC, ["--headless"]) == npx(SPEC, "--headless")
    assert later == [(SPEC, copy_root(app_dir))]


def test_the_install_runs_in_a_process_of_its_own_that_cannot_import_from_the_working_directory(app_dir, monkeypatch):
    started: list[tuple[list[str], dict]] = []

    class Started:
        def __init__(self, command, **kwargs):
            started.append((command, kwargs))

        def wait(self):
            started.append((["reaped"], {}))

    monkeypatch.setattr(node_packages.subprocess, "Popen", Started)
    root = copy_root(app_dir)
    INSTALL_LATER(SPEC, root)

    command, options = started[0]
    assert command == [sys.executable, "-P", "-m", "reverse_api.system.node", SPEC, str(root)]
    assert options["cwd"] == root.parent and (options.get("start_new_session") or options.get("creationflags"))
    assert options["stdin"] == options["stdout"] == options["stderr"] == subprocess.DEVNULL
    for _ in range(100):
        if len(started) == 2:
            break
        import time

        time.sleep(0.01)
    assert started[1][0] == ["reaped"]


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
    assert sorted(p.name for p in root.parent.iterdir()) == [root.name, f"{root.name}.lock"]  # no staging folder


def test_an_install_replaces_a_damaged_copy(app_dir, node, monkeypatch):
    root = copy_root(app_dir)
    write_package(root, "chrome-devtools-mcp", "bin/cli.js")
    (root / "node_modules/chrome-devtools-mcp/bin/cli.js").unlink()
    monkeypatch.setattr(node_packages.subprocess, "run", fake_npm([]))

    assert node_packages.install(SPEC, root)
    assert node_packages.node_command(SPEC, [])[0] == NODE
    assert sorted(p.name for p in root.parent.iterdir()) == [root.name, f"{root.name}.lock"]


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
    assert [p.name for p in root.parent.iterdir()] == [f"{root.name}.lock"]


def test_an_install_another_process_holds_is_left_to_it(app_dir, node, monkeypatch):
    root = copy_root(app_dir)
    root.parent.mkdir(parents=True)
    monkeypatch.setattr(node_packages.subprocess, "run", fake_npm(installs := []))
    with node_packages._exclusive(root.with_name(f"{root.name}.lock")) as held:
        assert held and not node_packages.install(SPEC, root) and installs == []
    assert node_packages.install(SPEC, root) and len(installs) == 1  # released with its holder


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


@pytest.mark.parametrize("bins", ["bin/cli\u0000.js", "\u0000"])
def test_a_copy_too_damaged_to_read_is_no_copy(app_dir, node, bins):
    write_package(copy_root(app_dir), "chrome-devtools-mcp", bins)
    assert node_packages.node_command(SPEC, [])[0] == "npx"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes")
def test_a_manifest_that_is_not_a_file_is_never_read(app_dir, node):
    package_dir = copy_root(app_dir) / "node_modules" / "chrome-devtools-mcp"
    package_dir.mkdir(parents=True)
    os.mkfifo(package_dir / "package.json")  # reading it would wait forever
    assert node_packages.node_command(SPEC, [])[0] == "npx"


def test_a_bin_or_package_outside_the_copy_is_not_started(app_dir, node, tmp_path):
    root = copy_root(app_dir, "evil@1.0.0")
    write_package(root, "evil", "../../outside.js", version="1.0.0")
    (root / "outside.js").write_text("")
    assert node_packages.node_command("evil@1.0.0", [])[0] == "npx"

    elsewhere = tmp_path / "elsewhere"
    write_package(elsewhere, "chrome-devtools-mcp", "bin/cli.js")
    (copy_root(app_dir) / "node_modules").mkdir(parents=True)
    try:
        (copy_root(app_dir) / "node_modules" / "chrome-devtools-mcp").symlink_to(
            elsewhere / "node_modules" / "chrome-devtools-mcp", target_is_directory=True
        )
    except OSError:
        pytest.skip("this system does not allow symlinks here")
    assert node_packages.node_command(SPEC, [])[0] == "npx"


def test_node_and_npm_are_never_taken_from_the_working_directory(tmp_path, monkeypatch):
    here, trusted = tmp_path / "checkout", tmp_path / "bin"
    for folder in (here, trusted):
        folder.mkdir()
        executable = folder / ("node.exe" if os.name == "nt" else "node")
        executable.write_text("")
        executable.chmod(0o755)
    monkeypatch.chdir(here)
    monkeypatch.setenv("PATH", os.pathsep.join([".", "", "checkout", str(here), str(trusted)]))
    assert Path(node_packages.trusted_which("node") or "").parent == trusted


def test_a_server_on_another_machine_goes_through_npx(app_dir, node):
    write_package(copy_root(app_dir), "chrome-devtools-mcp", "bin/cli.js")
    server = BrowserServer("chrome-devtools", SPEC, ["--headless"])
    assert server.command()[0] == NODE
    assert server.command(here=False) == npx(SPEC, "--headless")


@pytest.mark.parametrize("base_url,starts", [("http://127.0.0.1:4096", NODE), ("http://gpu-box:4096", "npx")])
def test_opencode_starts_rae_s_copy_only_on_its_own_machine(app_dir, node, tmp_path, base_url, starts):
    from reverse_api.browser.chrome import CHROME_DEVTOOLS_MCP_PACKAGE
    from reverse_api.engines.opencode.agent import OpenCodeAutoEngineer

    version = CHROME_DEVTOOLS_MCP_PACKAGE.rsplit("@", 1)[1]
    write_package(copy_root(app_dir, CHROME_DEVTOOLS_MCP_PACKAGE), "chrome-devtools-mcp", "bin/cli.js", version=version)
    eng = OpenCodeAutoEngineer(
        run_id="run1", prompt="the jobs api", output_dir=str(tmp_path), agent_provider="chrome-mcp", headless=True,
        interactive=False, sdk="opencode", opencode_provider="anthropic", opencode_model="claude-opus-4-6",
    )
    eng.BASE_URL = base_url
    assert eng._get_opencode_mcp_config()["command"][0] == starts


def test_a_resumed_opencode_stretch_registers_its_browser_server_under_its_own_name(app_dir, tmp_path):
    from reverse_api.engines.opencode.agent import OpenCodeAutoEngineer

    eng = OpenCodeAutoEngineer(
        run_id="run1", prompt="the jobs api", output_dir=str(tmp_path), agent_provider="chrome-mcp", headless=True,
        interactive=False, sdk="opencode", opencode_provider="anthropic", opencode_model="claude-opus-4-6",
    )
    eng.mcp_run_id = "run1-1766300000-a1b2c3"  # what the cli gives a resumed stretch
    eng._get_opencode_mcp_config()
    assert eng.mcp_name == "chrome-devtools-run1-1766300000-a1b2c3"


def test_the_installer_gets_only_the_trusted_path(app_dir, monkeypatch, tmp_path):
    started: list[dict] = []

    class Started:
        def __init__(self, command, **kwargs):
            started.append(kwargs)

        def wait(self):
            pass

    checkout, trusted = tmp_path / "checkout", tmp_path / "bin"
    checkout.mkdir()
    trusted.mkdir()
    monkeypatch.chdir(checkout)
    monkeypatch.setenv("PATH", os.pathsep.join([str(checkout), ".", str(trusted)]))
    monkeypatch.setattr(node_packages.subprocess, "Popen", Started)
    INSTALL_LATER(SPEC, copy_root(app_dir))
    assert started[0]["env"]["PATH"] == str(trusted)


def test_a_data_directory_rae_cannot_reach_goes_through_npx(node, monkeypatch):
    def unreachable():
        raise PermissionError("RAE_HOME is not readable")

    monkeypatch.setattr(node_packages, "get_app_dir", unreachable)
    assert node_packages.node_command(SPEC, [])[0] == "npx"
