"""Files that several rae processes share."""

from __future__ import annotations

import stat
import time
from os import stat_result
from pathlib import Path

_NAMES_ANOTHER = 0x20000000


def names_another(st: stat_result) -> bool:
    """A symlink, or on Windows a reparse point that names another place, a junction included. A file that OneDrive
    keeps is a reparse point too, with a tag that lacks the bit of those."""
    if stat.S_ISLNK(st.st_mode):
        return True
    reparse = getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(reparse and getattr(st, "st_reparse_tag", _NAMES_ANOTHER) & _NAMES_ANOTHER)


def move_over(source: Path, target: Path) -> None:
    """Moves a file over another. Windows refuses while a process reads either one, so it is tried for two seconds."""
    for left in reversed(range(20)):
        try:
            source.replace(target)
            return
        except PermissionError:
            if not left:
                raise
        time.sleep(0.1)
