"""Hiding a site's credentials from the model for one run, and what a run says where it cannot."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .confines import PATH_KEYS

if TYPE_CHECKING:
    from pathlib import Path

    from ..privacy.run import RunPrivacy
    from .base import BaseEngineer
    from .messages import MessageStore

_WITHHELD = "rae could not check this answer for credentials, so it is not shown. Try again, or write less at once."
GIVEN = "the prompt or the start address seems to hold a credential, and the model sees them as they are"
HARD_TO_READ = (
    "a credential in .env cannot be written so that every reader takes it whole: python-dotenv needs interpolate=False for one with ${, "
    "and node misreads some with quotes, backslashes or line ends; check what the client reads"
)
_SHAPE_KEYS = frozenset({"type", "status", "resultType", *PATH_KEYS, "filePath"})
EARLIER_TURNS = "the earlier turns of this conversation were not hidden, and the model still reads them; a new run starts without them"
_SLOW = 10_000_000
"""Bytes of a recording that takes long enough to say what the run is waiting for."""


class HidesCredentials:
    """The part of an engineer that knows whether its model sees the credentials, and which files it reads instead."""

    har_path: Path
    message_store: MessageStore

    # Its vault and masked files, when the credentials are hidden from the model.
    privacy: RunPrivacy | None = None
    # What shows them to the model all the same, when they were to be hidden.
    credentials_shown: str | None = None
    # Whether the conversation being reopened may hold them already.
    credentials_in_earlier_turns = False
    # The stand-ins the client was left with, and their files.
    stand_ins_left: tuple[tuple[Path, str], ...] = ()
    # Whether the user's own words hold one: the prompt and the address go to the model as they are.
    credentials_given = False
    # Whether rae masks what the agent's own commands print before the model sees it.
    masks_commands = False

    def _redacted(self, value: Any) -> Any:
        """Check the whole event before a terminal preview or a log can split a value."""
        if not self.privacy or not value:
            return value
        from ..privacy.vault import in_every_text

        return in_every_text(value, self.privacy.redact)

    def _credentials_shown_by(self) -> str | None:
        """What gives the agent the credentials without passing through rae, when they cannot be hidden."""
        return None

    def _privacy_warnings(self) -> list[dict[str, str]]:
        from ..privacy.vault import MISREAD

        warnings = []
        if self.credentials_shown:
            warnings.append({"code": "credentials_shown", "message": f"the model saw the site's credentials: {self.credentials_shown}"})
        if self.credentials_in_earlier_turns:
            warnings.append({"code": "credentials_in_earlier_turns", "message": EARLIER_TURNS})
        if self.credentials_given:
            warnings.append({"code": "credentials_in_prompt", "message": GIVEN})
        if any(what == MISREAD for _, what in self.stand_ins_left):
            warnings.append({"code": "credential_misread", "message": HARD_TO_READ})
        if files := ", ".join(sorted({path.name for path, what in self.stand_ins_left if what != MISREAD})):
            message = f"the client still holds stand-ins in place of credentials, and cannot work until they are replaced: {files}"
            warnings.append({"code": "stand_ins_left", "message": message})
        return warnings

    @property
    def _shown_har(self) -> Path:
        """The recording the agent reads."""
        return self.privacy.shown_har if self.privacy else self.har_path

    def _shown_logs(self) -> Path:
        """Where the agent finds what was said in the runs before."""
        log = self.message_store.messages_path
        return self.privacy.show_log(log) if self.privacy else log.parent


class CannotHide(Exception):
    """The run must not start: its model would see credentials the user wants hidden."""


def hide_credentials(engineer: BaseEngineer) -> None:
    """Sets the run up so that the model sees no credential, unless the user wants it to."""
    from ..privacy import run as privacy
    from ..runs import context

    if not privacy.wanted(context.config_manager):
        mark_session(engineer, hidden=False)
        return
    if way := engineer._credentials_shown_by():
        engineer.credentials_shown = way
        mark_session(engineer, hidden=False)
        engineer.ui.console.print(f"  [yellow]credentials are not hidden from the model[/yellow] [dim]with {way}[/dim]")
        return
    try:
        _start(engineer, privacy.RunPrivacy(engineer.scripts_dir, engineer.work_dir, engineer.har_path))
    except (OSError, MemoryError) as error:
        why = getattr(error, "strerror", None) or str(error) or type(error).__name__
        raise CannotHide(f"could not hide the credentials from the model: {why}. --show-credentials runs without hiding them") from error
    if engineer.resume_session and not _saved_session(engineer).get("hidden"):
        engineer.credentials_in_earlier_turns = True
        engineer.ui.console.print(f"  [yellow]credentials hidden from now on[/yellow] [dim]· {EARLIER_TURNS}[/dim]")
    from ..privacy.given import holds_a_credential

    if holds_a_credential(engineer.prompt, engineer._start_url(), engineer.additional_instructions):
        engineer.credentials_given = True
        engineer.ui.console.print(f"  [yellow]{GIVEN}[/yellow]")
    if not engineer.masks_commands:
        gap = "the output of its own commands"
        if engineer.sdk == "copilot":
            gap += " when PowerShell reports a failure"
        elif engineer.sdk in ("agy", "hermes", "cursor"):
            gap += " and file reads"
        engineer.ui.console.print(f"  [yellow]with {engineer.sdk}, the model may see credentials in {gap}[/yellow]")


def _saved_session(engineer: BaseEngineer) -> dict[str, Any]:
    from ..runs import context

    session = (context.session_manager.get_run(engineer.run_id) or {}).get("sdk_session")
    return session if isinstance(session, dict) else {}


def mark_session(engineer: BaseEngineer, *, hidden: bool) -> None:
    """Keeps on the run's session whether every turn of it hid the credentials."""
    from ..runs import context

    session = _saved_session(engineer)
    if session and bool(session.get("hidden")) is not hidden:
        changed = {**session, "hidden": True} if hidden else {key: value for key, value in session.items() if key != "hidden"}
        context.session_manager.update_run(engineer.run_id, sdk_session=changed)


def _start(engineer: BaseEngineer, hidden: RunPrivacy) -> None:
    from ..output.stream import StreamingUIWrapper

    engineer.privacy = hidden
    engineer.message_store.redact = hidden.redact
    if isinstance(engineer.ui, StreamingUIWrapper):
        engineer.ui.redact = hidden.redact
    hidden.copy.mkdir(parents=True, exist_ok=True)  # an engine is given the folder before the browser has recorded anything
    if engineer.mode == "engineer":
        if (size := _size(engineer.har_path)) > _SLOW:
            engineer.ui.console.print(f"  [dim]hiding the credentials in the recording ({size // 1_000_000} MB)[/dim]")
        hidden.show_capture()
        if engineer.har_path.is_file() and not hidden.shown_har.is_file():
            raise CannotHide(
                "the recording is too large to hide the credentials it holds from the model. --show-credentials runs without hiding them"
            )
    elif engineer.resume_session and engineer.har_path.is_file():
        from ..privacy.capture import masked_copy

        masked_copy(engineer.har_path.parent, _earlier_capture(engineer), hidden.masker)
    hidden.filler.start()


def _size(path: Path) -> int:
    return path.stat().st_size if path.is_file() else 0


def _earlier_capture(engineer: BaseEngineer) -> Path:
    """The masked recording of the run being reopened: its new browser stretch gets its own."""
    return engineer.work_dir / "earlier-capture"


def reopened_note(engineer: BaseEngineer) -> str:
    """What a reopened conversation has to be told: its brief names files of the earlier run, and may say otherwise."""
    if engineer.privacy is None:
        if engineer.credentials_shown or not engineer.har_path.is_file():
            return ""
        return f"\n\n(The run's recording is `{engineer.har_path}`. Nothing in it is replaced by a stand-in: values go in `.env` as they are.)"
    from ..prompts import load

    earlier = engineer.privacy.shown_har if engineer.mode == "engineer" else _earlier_capture(engineer) / engineer.har_path.name
    places = f"The run's recording is now `{earlier}`: read it there and nowhere else." if earlier.is_file() else ""
    if engineer.mode == "agent":
        places += f" What the browser records from now on is in `{engineer.privacy.shown_har}` once you close it."
    return load("partials/_hidden_credentials", scripts_dir=str(engineer.scripts_dir)) + f"\n\n({places.strip()})"


async def masked_answer(hidden: RunPrivacy, tool: str, given: Any, answer: Any) -> Any:
    """A tool's answer as the model may see it. One that could not be checked is withheld, in the same shape."""
    try:
        done = await hidden.after_tool({"tool_name": tool, "tool_input": given, "tool_response": answer}, None, None)
    except Exception:
        return _withheld(answer)
    return done["hookSpecificOutput"]["updatedToolOutput"] if done else answer


def _withheld(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {name: _withheld(inner, name) for name, inner in value.items()}
    if isinstance(value, list):
        return [_withheld(inner, key) for inner in value]
    return _WITHHELD if isinstance(value, str) and value and key not in _SHAPE_KEYS else value
