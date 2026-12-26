"""What a click in the session opens, and which paths of the agent's words can be clicked."""

import nturl2path
import os
import sys
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

from reverse_api.repl import opening, settings
from reverse_api.repl.opening import AgentMarkdown
from reverse_api.repl.transcript import Transcript

CLICK = MouseEvent(Point(0, 0), MouseEventType.MOUSE_UP, MouseButton.LEFT, frozenset())


@pytest.fixture
def started(monkeypatch):
    """The commands and the Windows openings a click asks for, none of them run."""
    calls: list = []
    monkeypatch.setattr(opening.subprocess, "Popen", lambda command, **_kwargs: calls.append(command))
    monkeypatch.setattr(opening.os, "startfile", calls.append, raising=False)
    return calls


def on(monkeypatch, platform, *editors):
    monkeypatch.setattr(opening.sys, "platform", platform)
    monkeypatch.setattr(opening, "installed_editors", lambda: list(editors))
    if platform == "linux" and os.name == "nt":  # which calls every file executable
        monkeypatch.setattr(opening.os, "access", lambda *_args: False)


@pytest.fixture
def client(tmp_path):
    folder = tmp_path / "my client (1)"
    folder.mkdir()
    for name in ("api_client.py", "README.md", "run.command"):
        (folder / name).write_text("x")
    return folder


def test_windows_file_links_become_drive_and_unc_paths(monkeypatch):
    monkeypatch.setattr(opening.sys, "platform", "win32")
    monkeypatch.setattr(opening, "url2pathname", nturl2path.url2pathname)
    assert opening.file_path("file:///C:/Users/test/api_client.py") == "C:\\Users\\test\\api_client.py"
    assert opening.file_path("file://server/share/api_client.py") == "\\\\server\\share\\api_client.py"


@pytest.mark.parametrize(("platform", "opener"), [("darwin", "open"), ("linux", "xdg-open")])
def test_without_an_editor_the_system_opens_the_folder_or_the_file(monkeypatch, started, client, platform, opener):
    on(monkeypatch, platform)
    opening.open_target(client.as_uri())
    opening.open_target((client / "README.md").as_uri())
    opening.open_target("https://example.com/a")
    assert started == [[opener, str(client)], [opener, str(client / "README.md")], [opener, "https://example.com/a"]]


def test_what_the_system_would_run_is_only_shown(monkeypatch, started, client):
    on(monkeypatch, "darwin")
    app = client / "Some.app"
    app.mkdir()
    (app / "data.bin").write_text("x")
    (client / "notes.txt").symlink_to(client / "run.command")
    (client / "folder").symlink_to(app)
    for name in ("run.command", "Some.app", "Some.app/data.bin", "notes.txt", "folder"):
        assert opening.open_target(str(client / name))
    shown = ["run.command", "Some.app", "Some.app/data.bin", "run.command", "Some.app"]
    assert started == [["open", "-R", str(client / name)] for name in shown], "a link counts for what it leads to"
    opening.open_target(str(client / "api_client.py"))
    assert started[-1] == ["open", "-t", str(client / "api_client.py")], "as text: some Macs run a .py"


def test_on_macos_a_dotted_folder_opens_unless_it_is_a_package(monkeypatch, started, client):
    on(monkeypatch, "darwin")
    (client / "jobs.example.com").mkdir()
    (client / "Odd.thing" / "Contents").mkdir(parents=True)
    opening.open_target(str(client / "jobs.example.com"))
    opening.open_target(str(client / "Odd.thing"))
    assert started == [["open", str(client / "jobs.example.com")], ["open", "-R", str(client / "Odd.thing")]]


@pytest.mark.skipif(sys.platform == "win32", reason="its files have no such mark")
def test_on_linux_a_script_marked_as_a_program_is_only_shown(monkeypatch, started, client):
    on(monkeypatch, "linux")
    opening.open_target(str(client / "api_client.py"))
    (client / "api_client.py").chmod(0o755)
    opening.open_target(str(client / "api_client.py"))
    (client / "README.md").chmod(0o755)
    opening.open_target(str(client / "README.md"))
    assert started == [["xdg-open", str(client / "api_client.py")], ["xdg-open", str(client)], ["xdg-open", str(client)]]


def test_on_linux_a_file_it_would_run_shows_its_folder_and_a_dotted_folder_opens(monkeypatch, started, client):
    on(monkeypatch, "linux")
    (client / "jobs.example.com").mkdir()
    opening.open_target(str(client / "run.command"))
    opening.open_target(str(client / "jobs.example.com"))
    assert started == [["xdg-open", str(client)], ["xdg-open", str(client / "jobs.example.com")]]


@pytest.mark.parametrize("editor", [None, "vscode"])
@pytest.mark.parametrize(
    "target",
    ["smb://host/share/x", "ms-msdt:/id x.txt", "javascript:x.html", "vscode://file/x", "--gpu-launcher=x", "-e.txt", "api_client.py"]
    + ["FILE:///nowhere/x.command", "file://host/share/x.exe", "/nowhere/x.md"],
)
def test_a_link_to_anything_but_a_page_or_a_file_here_is_left_alone(monkeypatch, started, target, editor):
    on(monkeypatch, "linux", "vscode")
    assert not opening.open_target(target, editor) and started == []


def test_the_scheme_of_a_link_counts_in_any_case(monkeypatch, started, client):
    on(monkeypatch, "darwin")
    opening.open_target((client / "run.command").as_uri().replace("file:", "FILE:"))
    opening.open_target("HTTPS://example.com/")
    assert started == [["open", "-R", str(client / "run.command")], ["open", "HTTPS://example.com/"]]


def test_a_system_without_an_opener_ends_nothing(monkeypatch, client):
    on(monkeypatch, "linux")
    monkeypatch.setattr(opening.subprocess, "Popen", lambda *_args, **_kwargs: (_ for _ in ()).throw(FileNotFoundError("xdg-open")))
    assert not opening.open_target(str(client))


@pytest.mark.parametrize("path", ["//host/share/x", "/\\host/share/x", "\\\\host\\share\\x", "\\/host/share/x", "\\\\?\\C:\\x", "\\\\.\\pipe\\x"])
def test_a_windows_network_path_is_not_looked_at(monkeypatch, path):
    monkeypatch.setattr(opening.sys, "platform", "win32")
    monkeypatch.setattr(Path, "exists", lambda _self: pytest.fail("looking at it signs in to that machine"))
    assert opening.on_another_machine(path)
    assert opening._existing(path) is None and not opening.open_target(path)


def test_a_windows_path_of_this_machine_is_its_own(monkeypatch):
    monkeypatch.setattr(opening.sys, "platform", "win32")
    assert not any(opening.on_another_machine(path) for path in ("C:\\Users\\me", "c:/x", "\\x"))
    monkeypatch.setattr(Path, "home", lambda: "\\\\corp\\homes\\me")
    assert not opening.on_another_machine("\\\\corp\\homes\\me\\client") and opening.on_another_machine("\\\\corp\\other\\x")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows paths")
def test_windows_opens_folders_and_documents_and_only_shows_programs(monkeypatch, started, client):
    monkeypatch.setattr(opening, "installed_editors", lambda: ["cursor"])
    for name in ("", "README.md", "api_client.py", "run.command"):
        assert opening.open_target(str(client / name))
    assert started == [f"{client}\\", str(client / "README.md"), f"{client}\\", f"{client}\\"]
    assert opening.open_target((client / "api_client.py").as_uri(), "cursor")
    assert started[-1] == (client / "api_client.py").as_uri().replace("file:///", "cursor://file/")


def test_the_chosen_editor_opens_folders_and_files_but_not_pages(monkeypatch, started, client):
    on(monkeypatch, "darwin", "cursor")
    opening.open_target(client.as_uri(), "cursor")
    opening.open_target(str(client / "api_client.py"), "cursor")
    opening.open_target("https://example.com/", "cursor")
    assert started == [
        ["open", "-a", "Cursor", str(client)],
        ["open", "-a", "Cursor", str(client / "api_client.py")],
        ["open", "https://example.com/"],
    ]


def test_an_editor_that_is_gone_or_unknown_falls_back_to_the_system(monkeypatch, started, client):
    on(monkeypatch, "darwin", "zed")
    opening.open_target(str(client), "cursor")
    opening.open_target(str(client), "rm")
    assert started == [["open", str(client)]] * 2


def test_the_settings_offer_only_the_editors_that_are_there(monkeypatch):
    monkeypatch.setattr(opening, "installed_editors", lambda: ["cursor", "zed"])
    assert [value for value, _, _ in settings.choices("editor", [], None)] == ["", "cursor", "zed"]


def clickable(markdown: str) -> list[tuple[str, str]]:
    """Each link of the message as it is drawn: its text, and what a click on it opens."""
    opened: list[str] = []
    transcript = Transcript(on_link=opened.append)
    transcript.add(AgentMarkdown(markdown))
    links: dict[str, str] = {}
    for line in transcript.lines():
        for _style, text, *handler in line:
            if handler:
                handler[0](CLICK)
                links[opened[-1]] = links.get(opened[-1], "") + text.strip()
    return [(text, target) for target, text in links.items()]


def test_a_full_path_in_the_agents_words_can_be_clicked(monkeypatch, client):
    monkeypatch.setattr("reverse_api.repl.transcript.width", lambda: 400)
    readme = client / "README.md"
    assert clickable(f"Files are in `{client}/`:\n- `api_client.py`\n- **`{readme}`**") == [
        (f"{client}/", client.as_uri()),
        (str(readme), readme.as_uri()),
    ]


def test_a_path_cut_over_two_lines_opens_whole(monkeypatch, client):
    monkeypatch.setattr("reverse_api.repl.transcript.width", lambda: 40)
    assert [target for _, target in clickable(f"Files are in `{client}`")] == [client.as_uri()]


def test_a_path_from_the_home_folder_can_be_clicked(monkeypatch, client):
    monkeypatch.setattr(Path, "expanduser", lambda self: Path(str(self).replace("~", str(client), 1)))
    assert clickable("see `~/README.md`") == [("~/README.md", (client / "README.md").as_uri())]


@pytest.mark.parametrize("words", ["`/api/v2/jobs`", "`/`", "`//host/share`", "`/\\host/share`", "`api_client.py`", "`/x\0y`", "GET /tmp"])
def test_what_is_no_file_here_is_no_link(words):
    assert clickable(words) == []


def test_code_blocks_and_links_keep_their_own_meaning(client):
    assert clickable(f"```\n{client}\n```") == []
    assert [target for _, target in clickable(f"[`{client}`](https://example.com/)")] == ["https://example.com/"]


@pytest.mark.skipif(sys.platform == "win32", reason="the names are written as on macOS and Linux")
def test_a_link_keeps_the_name_of_its_file_and_waits_for_the_whole_message(tmp_path):
    file = tmp_path / "report\U0001f1eb\U0001f1f7.md"
    file.write_text("x")
    (tmp_path / "report.md").write_text("another")

    def links(**options):
        parts = [part for token in AgentMarkdown(f"see `{file}`", **options).parsed for part in token.children or ()]
        assert not any("\U0001f1eb" in part.content for part in parts)
        return [part.attrs["href"] for part in parts if part.type == "link_open"]

    assert links() == [file.as_uri()] and links(links=False) == []
