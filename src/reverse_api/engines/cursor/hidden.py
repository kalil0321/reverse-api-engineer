"""What rae answers the bridge when the credentials are hidden (see bridges/cursor/hidden.mjs)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ...privacy import edited
from ...privacy.printed import mask_for, options_for
from ...privacy.run import RunPrivacy
from ..hiding import masked_answer

SHELL_NOTE = (
    "\n\n(Your shell in this session is the `shell` tool of the `custom-user-tools` MCP server: run every command with it. "
    "Your file tools reach the whole disk by absolute path, except `/tmp`, which they and the shell do not share.)"
)


def out_of_reach(folder: Path) -> bool:
    """The SDK puts an empty folder of its own over ``/tmp`` for the file tools given to it."""
    return folder.absolute().is_relative_to("/tmp")


def put_back(hidden: RunPrivacy, path: Path, text: str) -> str:
    """A text the model edited, with the values the file itself already holds in place of their stand-ins."""
    if not path.is_file():
        return text
    mask = mask_for(hidden.masker, options_for("", str(path)))
    return edited.put_back(hidden.vault, mask, path.name, path.read_bytes().decode("utf-8"), text)


async def answer(hidden: RunPrivacy, asked: dict[str, Any]) -> bytes:
    """One line for the bridge. An error in it means that the text is not shown, or not written."""
    reply: dict[str, Any] = {"id": asked.get("id")}
    try:
        if asked["kind"] == "put_back":
            reply["answer"] = {"text": put_back(hidden, Path(asked["path"]), asked["text"])}
        else:
            reply["answer"] = await masked_answer(hidden, asked["tool"], asked["given"], asked["answer"])
    except Exception as error:
        reply["error"] = f"rae could not check this for credentials ({type(error).__name__})"
    return json.dumps(reply).encode() + b"\n"
