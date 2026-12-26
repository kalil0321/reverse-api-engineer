"""What a click in the session opens, and which paths of the agent's words can be clicked."""

import nturl2path
from pathlib import Path

import pytest
from prompt_toolkit.data_structures import Point
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType

from reverse_api.repl import opening, settings
from reverse_api.repl.transcript import Transcript
from reverse_api.repl.view import AgentMarkdown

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


def test_a_file_the_system_would_run_shows_its_folder(monkeypatch, started, client):
    on(monkeypatch, "darwin")
    opening.open_target((client / "run.command").as_uri())
    assert started == [["open", str(client)]]
    app = client / "Some.app"
    app.mkdir()
    opening.open_target(str(app))
    assert started[1:] == [["open", str(client)]]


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


@pytest.mark.parametrize("words", ["`/api/v2/jobs`", "`/`", "`//host/share`", "`api_client.py`", "`/x\0y`", "GET /tmp"])
def test_what_is_no_file_here_is_no_link(words):
    assert clickable(words) == []


def test_code_blocks_and_links_keep_their_own_meaning(client):
    assert clickable(f"```\n{client}\n```") == []
    assert [target for _, target in clickable(f"[`{client}`](https://example.com/)")] == ["https://example.com/"]
