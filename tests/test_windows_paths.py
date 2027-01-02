"""Windows paths, processes and files, as far as any system can show them; the Windows CI runs the same tests."""

import codecs
import json
import nturl2path
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from reverse_api.privacy import capture, outputs, printed, server
from reverse_api.privacy.masking import Masker
from reverse_api.privacy.vault import Vault
from reverse_api.system import node, processes
from tests.fake_secrets import fake_secret

INSTALL_LATER = node._install_later  # the real one: tests otherwise never start an install
SYMLINK, JUNCTION, ONEDRIVE, DEDUPLICATED = 0xA000000C, 0xA0000003, 0x9000601A, 0x80000013
REPARSE_POINT = 0x400


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    for flag, value in (("CREATE_NEW_PROCESS_GROUP", 0x200), ("DETACHED_PROCESS", 0x8), ("CREATE_NO_WINDOW", 0x08000000)):
        monkeypatch.setattr(subprocess, flag, value, raising=False)


@pytest.mark.parametrize(("tag", "link"), [(SYMLINK, True), (JUNCTION, True), (ONEDRIVE, False), (DEDUPLICATED, False)])
@pytest.mark.parametrize("kind", [stat.S_IFDIR, stat.S_IFREG])
def test_a_file_kept_in_onedrive_is_no_link(tag, link, kind):
    from reverse_api.system.files import names_another

    found = SimpleNamespace(st_mode=kind, st_file_attributes=REPARSE_POINT, st_reparse_tag=tag)
    assert names_another(found) is link


def test_the_secret_scan_reads_a_client_kept_in_onedrive(tmp_path, monkeypatch):
    from reverse_api.checks.secrets import scan_output_dir

    client = tmp_path / "api_client.py"
    client.write_text("print(1)\n", encoding="utf-8")
    lstat = os.lstat

    def in_onedrive(path, **kwargs):
        st = lstat(path, **kwargs)
        return SimpleNamespace(st_mode=st.st_mode, st_size=st.st_size, st_file_attributes=REPARSE_POINT, st_reparse_tag=ONEDRIVE)

    monkeypatch.setattr("reverse_api.checks.secrets.os.lstat", in_onedrive)
    assert scan_output_dir(client) == []
    value = fake_secret() * 2
    client.write_text('headers = {"Authorization": "Bearer ' + value + '"}', encoding="utf-8")
    findings = scan_output_dir(client)
    assert any(f.line == 1 and f.path == client for f in findings) and value not in str(findings)


def test_the_shield_starts_npx_by_a_path_windows_can_run(windows, monkeypatch):
    launcher = r"C:\Tools\npx.cmd"
    monkeypatch.setattr(processes.shutil, "which", lambda name: launcher if name == "npx" else None)
    with patch.object(server.subprocess, "Popen") as popen:
        server.Server(["npx", "-y", "some-mcp@1.0.0"], lambda _: None, lambda _: None)
    assert popen.call_args.args[0] == [launcher, "-y", "some-mcp@1.0.0"]


@pytest.mark.parametrize(
    ("path", "written"),
    [
        (r"C:\Users\me\pom.xml", "C:/Users/me/pom.xml"),
        (r"C:\work+one\api_client", "C:/work+one/api_client"),
        (r"C:\Users\Zoé\api_client", "C:/Users/Zoé/api_client"),
        (r"C:\Users\Zoé O'Neil & co\pom.xml", '"C:/Users/Zoé O\'Neil & co/pom.xml"'),
        (r"\\server\share\pom.xml", "//server/share/pom.xml"),
    ],
)
def test_the_run_command_survives_git_bash(windows, path, written):
    from reverse_api.engines.running import RunCommand

    assert RunCommand.quoted(PureWindowsPath(path)) == written == RunCommand.quoted(path)


def test_the_paths_in_shell_lines_of_the_prompts_are_quoted():
    from reverse_api.prompts import load, load_language_partial

    folder = r"C:\Users\Zoé Martin\runs"
    c = load_language_partial("c", scripts_dir=folder, client_filename="api_client.c", run_command="cc")
    assert f'curl -fsSL -o "{folder}/cJSON.c" ' in c and f'curl -fsSL -o "{folder}/cJSON.h" ' in c
    fields = dict.fromkeys(
        ("prompt", "start_url_block", "scripts_dir", "agent_browser_npx_package", "agent_browser_session", "agent_browser_headed_hint")
        + ("agent_browser_notes_block", "ask_user_agent_browser"), "x",
    )
    browsing = load("auto/user_agent_browser", har_path=rf"{folder}\recording.har", agent_browser_shell="agent-browser", **fields)
    assert rf'agent-browser network har stop "{folder}\recording.har"' in browsing


@pytest.mark.parametrize("encoding", ["utf-8", "cp1252"])
def test_agys_servers_are_listed_with_their_accents(tmp_path, monkeypatch, encoding):
    from reverse_api.engines.agy import servers

    line = r"rae-browser-1 stdio ok node C:\Users\Zoé\server.js 中"
    if encoding == "cp1252":
        line = line.removesuffix(" 中")
    child = tmp_path / "agy.py"
    child.write_text(f"import sys\nsys.stdout.buffer.write({line!r}.encode({encoding!r}))\n", encoding="utf-8")
    monkeypatch.setattr("locale.getencoding", lambda: "cp1252")
    monkeypatch.setattr(servers.program, "agy_binary", lambda: sys.executable)
    monkeypatch.setattr(servers, "resolve_windows_command", lambda argv: [argv[0], str(child)])
    assert servers._listed() == {"rae-browser-1": line.split(maxsplit=3)[3]}


@pytest.mark.parametrize(
    "command",
    [
        r"type C:\Users\me\.reverse-api\runs\har\run-1\page.json",
        r"Get-Content C:\Users\me\.reverse-api\runs\messages\run-1.jsonl",
        r"type C:/Users/me/.reverse-api/runs/har/run-1/page.json",
    ],
)
def test_a_capture_is_recognized_under_a_windows_path(command):
    assert printed.options_for(command) == [printed.ALL]
    assert printed.options_for("", json.dumps({"file_path": command.split()[-1]})) == [printed.ALL]


def test_a_link_playwright_writes_with_backslashes_names_the_file(tmp_path):
    assert outputs._names(r"- [Snapshot](..\out\Page.yml)", tmp_path / "out" / "Page.yml")
    assert not outputs._names(r"- [Snapshot](..\out\other-Page.yml)", tmp_path / "out" / "Page.yml")


def test_the_agents_folder_can_be_on_a_share(monkeypatch):
    monkeypatch.setattr(outputs, "url2pathname", nturl2path.url2pathname)
    monkeypatch.setattr(outputs, "Path", PureWindowsPath)
    monkeypatch.setattr(PureWindowsPath, "cwd", classmethod(lambda cls: cls("C:/")), raising=False)
    found = outputs.Outputs(MagicMock(), None)
    found.workspace([{"uri": "file://server/share/my%20folder"}])
    assert str(found._workspace) == r"\\server\share\my folder"
    found.workspace([{"uri": "file:///C:/my%20folder"}])
    assert str(found._workspace) == r"C:\my folder"


@pytest.fixture
def recording(tmp_path):
    source, copy = tmp_path / "har", tmp_path / "copy"
    source.mkdir()
    copy.mkdir()
    (source / "page.txt").write_text("hello")
    (copy / "page.txt").write_text("old")
    vault = Vault.create()
    try:
        yield source, copy, Masker(vault)
    finally:
        vault.destroy()


def test_a_capture_never_writes_through_a_link(recording):
    source, other, masker = recording
    link = other.with_name("link")
    try:
        link.symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("cannot make directory links here")
    with pytest.raises(OSError):
        capture.masked_copy(source, link, masker)
    assert (other / "page.txt").read_text() == "old"


def test_a_capture_never_clears_a_junction(recording, monkeypatch):
    _, copy, _ = recording
    lstat = Path.lstat
    junction = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=REPARSE_POINT, st_reparse_tag=JUNCTION)
    monkeypatch.setattr(Path, "lstat", lambda path: junction if path == copy else lstat(path))
    with pytest.raises(OSError):
        capture.masked_copy(*recording)
    assert (copy / "page.txt").read_text() == "old"


def test_a_capture_stops_if_cleanup_fails(recording, windows):
    _, copy, _ = recording
    denied = PermissionError("access denied")
    denied.winerror = 5

    def clear(path, ignore_errors=False):
        if not ignore_errors:
            raise denied

    with patch.object(shutil, "rmtree", clear), pytest.raises(PermissionError):
        capture.masked_copy(*recording)
    assert (copy / "page.txt").read_text() == "old"


@pytest.fixture
def busy(windows):
    error = PermissionError("file in use")
    error.winerror = 32
    return error


def test_a_capture_stops_if_the_folder_changes_during_cleanup(recording, busy):
    _, copy, _ = recording

    def replace(path, **kwargs):
        path.rename(path.with_name("previous"))
        path.mkdir()
        raise busy

    with patch.object(shutil, "rmtree", replace), patch("time.sleep"), pytest.raises(OSError):
        capture.masked_copy(*recording)
    assert not list(copy.iterdir())


def test_an_open_file_does_not_allow_a_link_inside_the_copy(recording, busy):
    source, copy, masker = recording
    other = copy.with_name("other")
    other.mkdir()
    try:
        (copy / "pages").symlink_to(other, target_is_directory=True)
    except OSError:
        pytest.skip("cannot make directory links here")
    (source / "pages").mkdir()
    (source / "pages" / "new.txt").write_text("new")
    with patch.object(shutil, "rmtree", side_effect=busy), patch("time.sleep"), pytest.raises(OSError):
        capture.masked_copy(source, copy, masker)
    assert not (other / "new.txt").exists()


@pytest.mark.parametrize("stays_open", [True, False])
def test_a_capture_retries_an_open_file_and_never_reuses_a_stale_copy(recording, busy, stays_open):
    _, copy, _ = recording
    old = copy / "extra"
    old.touch()
    remove, tries = shutil.rmtree, []

    def clear(path, **kwargs):
        if path == copy:
            tries.append(path)
            if stays_open or len(tries) == 1:
                raise busy
        remove(path, **kwargs)

    with patch.object(shutil, "rmtree", clear), patch("time.sleep"):
        if stays_open:
            with pytest.raises(PermissionError):
                capture.masked_copy(*recording)
            assert len(tries) == 3 and old.exists() and (copy / "page.txt").read_text() == "old"
            return
        capture.masked_copy(*recording)
    assert len(tries) == 2
    assert not old.exists()
    assert (copy / "page.txt").read_text() == "hello"


def test_the_history_is_saved_once_its_reader_is_done(tmp_path, monkeypatch):
    from reverse_api.runs.session import SessionManager

    history, tries, replace = tmp_path / "history.json", [], Path.replace

    def held(self, target):
        tries.append(target)
        if len(tries) < 3:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return replace(self, target)

    session = SessionManager(history)
    monkeypatch.setattr(Path, "replace", held)
    session.add_run("run-1", "a prompt")
    assert [run["run_id"] for run in json.loads(history.read_text(encoding="utf-8"))] == ["run-1"]
    assert sorted(p.name for p in tmp_path.glob("*.tmp")) == []


def test_a_history_that_stays_in_use_is_still_an_error(tmp_path, monkeypatch):
    from reverse_api.runs.session import SessionManager

    def held(self, target):
        raise PermissionError(13, "Access is denied")

    session = SessionManager(tmp_path / "history.json")
    monkeypatch.setattr("reverse_api.system.files.time.sleep", lambda _: None)
    monkeypatch.setattr(Path, "replace", held)
    with pytest.raises(PermissionError):
        session.add_run("run-1", "a prompt")


def test_the_background_install_opens_no_window(windows, tmp_path, monkeypatch):
    with patch.object(node.subprocess, "Popen") as popen:
        INSTALL_LATER("some-mcp@1.0.0", tmp_path / "node" / "some-mcp@1.0.0")
    # What a detached process starts, npm for one, gets a console of its own, with its window.
    assert popen.call_args.kwargs["creationflags"] == subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW


def test_a_run_is_shown_in_a_legacy_code_page(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    run = {"run_id": "run-1", "prompt": "中文 → 🐍", "mode": "engineer", "paths": {"script_path": str(tmp_path / "gone.py")}}
    (home / "history.json").write_text(json.dumps([run]), encoding="utf-8")
    env = {**os.environ, "RAE_HOME": str(home), "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    for command in (["show", "run-1"], ["list"]):
        shown = subprocess.run([sys.executable, "-m", "reverse_api.cli", *command], capture_output=True, env=env, timeout=60)
        assert shown.returncode == 0, shown.stderr.decode("utf-8", "replace")
        assert b"run-1" in shown.stdout and b"\\u4e2d" in shown.stdout
        machine = subprocess.run([sys.executable, "-m", "reverse_api.cli", *command, "--json"], capture_output=True, env=env, timeout=60)
        assert machine.returncode == 0 and run["prompt"] in str(json.loads(machine.stdout))


def test_the_setting_a_codex_error_gives_can_be_pasted_in_the_config(tmp_path, monkeypatch):
    from reverse_api.engines.codex import engineer

    home = tmp_path / "Users" / "me"
    home.mkdir(parents=True)
    (home / "auth.json").write_text("{}", encoding="utf-8")

    class CodexHome:
        def __truediv__(self, name):
            return home / name

        def __str__(self):
            return r"C:\Users\me\.codex"

    monkeypatch.setattr(engineer, "user_codex_home", CodexHome)
    monkeypatch.setattr(Path, "symlink_to", MagicMock(side_effect=OSError("[WinError 1314] A required privilege is not held by the client")))
    with pytest.raises(engineer.CodexSetupError) as refused:
        engineer.codex_home()
    given = str(refused.value).partition('set "codex_home" to ')[2].partition(" in ~/")[0]
    assert json.loads(given) == r"C:\Users\me\.codex"


@pytest.mark.parametrize("module", ["reverse_api.engines.opencode.managed", "reverse_api.engines.ollama.runtime"])
def test_ctrl_c_is_not_for_the_servers_rae_started(module, monkeypatch):
    import importlib

    runtime = importlib.import_module(module)
    group = {"creationflags": 0x200}
    monkeypatch.setattr(runtime, "NEW_PROCESS_GROUP", group)
    monkeypatch.setattr(runtime.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(runtime, "_PROCESS", None)
    monkeypatch.setattr(runtime.atexit, "register", lambda _: None)
    with patch.object(runtime.subprocess, "Popen", side_effect=OSError("stop here")) as popen, pytest.raises(RuntimeError, match="stop here"):
        if module.endswith("managed"):
            runtime._start_managed_server("http://127.0.0.1:4096", {})
        else:
            runtime._start_managed_server("http://127.0.0.1:11434")
    assert popen.call_args.kwargs["creationflags"] == 0x200 and "start_new_session" not in popen.call_args.kwargs


def test_a_variable_named_in_small_letters_reaches_the_client(windows, monkeypatch):
    from reverse_api.runs.scripts import client_env

    value = fake_secret()
    monkeypatch.setenv("MY_SITE_TOKEN", value)
    monkeypatch.setenv("OTHER_TOKEN", value)
    monkeypatch.setenv("RAE_RUN_PASS_ENV", "my_site_token")
    env = client_env()
    assert env["MY_SITE_TOKEN"] == value and "OTHER_TOKEN" not in env


def test_windows_own_denial_is_a_permission_error():
    from reverse_api.output.payload import _classify_error

    assert _classify_error(r"[WinError 5] Access is denied: 'C:\\runs'") == "permission_denied"


@pytest.mark.parametrize("name", ["api_client.py", "api_client.js", "api_client.rb"])
def test_opening_a_client_does_not_run_it(windows, monkeypatch, name, tmp_path):
    from reverse_api.repl import opening

    opened: list[str] = []
    monkeypatch.setattr(opening, "installed_editors", lambda: [])
    monkeypatch.setattr(opening.os, "startfile", opened.append, raising=False)
    readme = tmp_path / "README.md"
    readme.touch()
    (tmp_path / name).touch()
    opening.open_target((tmp_path / name).as_uri())
    opening.open_target(readme.as_uri())
    opening.open_target("https://example.com/api_client.py")
    assert opened == [str(tmp_path.resolve()) + "\\", str(readme.resolve()), "https://example.com/api_client.py"]


def _config(path, capsys):
    from reverse_api.config import ConfigManager

    return ConfigManager(path), capsys.readouterr().err


def test_a_settings_file_written_by_powershell_is_read(tmp_path, capsys):
    path = tmp_path / "config.json"
    path.write_bytes(json.dumps({"output_language": "go", "output_dir": "C:/Zoé"}).encode("utf-16"))
    config, said = _config(path, capsys)
    assert (config.get("output_language"), config.get("output_dir"), config.isolation_unknown, said) == ("go", "C:/Zoé", None, "")
    config.set("sdk", "codex")
    again, _ = _config(path, capsys)
    assert (again.get("sdk"), again.get("output_language")) == ("codex", "go")


@pytest.mark.parametrize("encoding,bom", [("utf-32-le", codecs.BOM_UTF32_LE), ("utf-32-be", codecs.BOM_UTF32_BE)])
def test_a_settings_file_with_a_utf32_bom_is_read(tmp_path, capsys, encoding, bom):
    path = tmp_path / "config.json"
    path.write_bytes(bom + json.dumps({"output_language": "go", "output_dir": "C:/Zoé"}).encode(encoding))
    config, said = _config(path, capsys)
    assert (config.get("output_language"), config.get("output_dir"), config.isolation_unknown, said) == ("go", "C:/Zoé", None, "")


def test_a_path_with_single_backslashes_says_how_to_write_it(tmp_path, capsys):
    from reverse_api.inputs import folder_problem

    path = tmp_path / "config.json"
    path.write_text(r'{"output_dir": "C:\Users\me"}')
    config, said = _config(path, capsys)
    assert r"C:/Users or C:\\Users" in said and r"C:/Users or C:\\Users" in config.isolation_unknown
    path.write_text(r'{"output_dir": "C:\new\runs"}')  # valid JSON, with a line feed and a carriage return in it
    config, said = _config(path, capsys)
    assert said == "" and "two backslashes" in folder_problem(config.get("output_dir"), windows=True)


def test_the_settings_are_saved_once_their_reader_is_done(tmp_path, capsys, monkeypatch):
    config, _ = _config(tmp_path / "config.json", capsys)
    real, tries = Path.replace, []

    def held(self, target):
        tries.append(target)
        if len(tries) < 3:
            raise PermissionError(13, "The process cannot access the file because it is being used by another process")
        return real(self, target)

    monkeypatch.setattr("reverse_api.system.files.time.sleep", lambda _: None)
    monkeypatch.setattr(Path, "replace", held)
    config.set("sdk", "codex")
    assert len(tries) == 3 and json.loads((tmp_path / "config.json").read_text())["sdk"] == "codex"


@pytest.mark.parametrize("folder", [r"\\aux.example.org\share\Zoé Martin\runs", r"\\server\aux\runs", r"\\?\C:\runs.", "\\\\?\\C:\\runs "])
def test_windows_anchors_and_extended_paths_are_not_ordinary_filenames(tmp_path, monkeypatch, folder):
    from reverse_api import inputs

    monkeypatch.setattr(inputs, "Path", lambda _: tmp_path)
    assert inputs.folder_problem(folder, windows=True) is None


@pytest.mark.skipif(sys.platform == "win32", reason="Unix names")
def test_a_unix_directory_can_hold_whitespace(tmp_path):
    from reverse_api.inputs import folder_problem

    path = tmp_path / "runs\tand\nclients"
    path.mkdir()
    assert folder_problem(str(path)) is None


def test_an_unreadable_server_listing_keeps_the_record(monkeypatch):
    from reverse_api.engines.agy import servers

    listing = subprocess.CompletedProcess([], 0, "rae-browser-1 stdio ok node Zo\ufffd/server.js")
    monkeypatch.setattr(servers, "agy_mcp", lambda *_: listing)
    assert not servers._unregister("rae-browser-1", ["node", "Zoé/server.js"])


@pytest.mark.parametrize("shell", ["bash", "pwsh", "cmd"])
def test_a_generated_command_passes_the_path_to_the_program(tmp_path, monkeypatch, shell):
    from reverse_api.engines.running import RunCommand

    binary = shutil.which(shell)
    if not binary or (shell == "cmd" and os.name != "nt"):
        pytest.skip(f"no {shell} here")
    folder = tmp_path / "work+one"
    folder.mkdir()
    engine = SimpleNamespace(scripts_dir=folder, output_language="php", _get_client_filename=lambda: "api_client.php")
    with monkeypatch.context() as m:
        m.setattr(sys, "platform", "win32")
        command = RunCommand(engine).command()
    if shell == "bash":
        args = ["-c", 'php() { printf "%s" "$1"; }\n' + command]
    elif shell == "pwsh":
        args = ["-NoProfile", "-NonInteractive", "-Command", "function php { $args[0] }\n" + command]
    else:
        (tmp_path / "php.cmd").write_text("@echo %~1")
        args = ["/d", "/c", command]
    done = subprocess.run([binary, *args], cwd=tmp_path, capture_output=True, text=True, timeout=30)
    assert done.returncode == 0 and done.stdout.strip() == (folder.resolve() / "api_client.php").as_posix()
