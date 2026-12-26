"""The copy of a recording the agent reads: the same files, with stand-ins in place of the credentials."""

from __future__ import annotations

import codecs
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..system.files import names_another
from .masking import Masker
from .vault import Vault

_LARGEST = 200 * 1024 * 1024
_ALONE = 8 * 1024 * 1024
"""The most one process masks by itself: starting others takes longer than it saves."""
_HELPERS = 4
# Written by a build and the same for every visitor: only values known from elsewhere are looked for.
_BUILT = frozenset({".css", ".map"})


def _is_binary(raw: bytes) -> bool:
    """Whether bytes that are no UTF-8 are an image or an archive, and not an old page in Latin-1."""
    start = raw[:65_536]
    return b"\0" in raw or sum(byte < 32 and byte not in b"\t\n\r\f" for byte in start) * 100 > len(start)


def _decoded(raw: bytes) -> tuple[str, str] | None:
    """A file's text and its encoding, or None for an image or an archive."""
    if raw.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        encodings = ["utf-32"]
    elif raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        encodings = ["utf-16"]
    elif raw.startswith(codecs.BOM_UTF8):
        encodings = ["utf-8-sig"]
    else:
        start = raw[:65_536]
        wide = [name for name, zeros in (("utf-16-le", start[1::2]), ("utf-16-be", start[::2])) if zeros.count(0) * 2 > len(zeros)]
        encodings = [*wide, "utf-8"]
    for encoding in encodings:
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    return None if _is_binary(raw) else (raw.decode("latin-1"), "utf-8")


def masked_file(source: Path, destination: Path, masker: Masker) -> None:
    """A masked copy of a text file; a binary one is copied as it is, and one too large to check is left out."""
    if source.stat().st_size > _LARGEST:
        return
    raw = source.read_bytes()
    if (decoded := _decoded(raw)) is None:
        destination.write_bytes(raw)
        return
    text, encoding = decoded
    masked = None
    if source.suffix == ".har":
        try:
            masked = masker.har(json.loads(text))
        except (ValueError, AttributeError, TypeError, RecursionError):
            pass  # cut short: read as any other text
    if masked is None:
        masked = masker.vault.without_known(text) if source.suffix in _BUILT else masker.text(text)
    destination.write_bytes(masked.encode(encoding, "surrogatepass"))


def _check_leftovers(folder: Path) -> None:
    """An open file can stop cleanup before it reaches a link deeper in the copy."""
    for path in folder.iterdir():
        info = path.lstat()
        if names_another(info) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
            raise OSError(f"Remove the link at {path} before copying the recording.")
        if stat.S_ISDIR(info.st_mode):
            _check_leftovers(path)


def _file_in_use(error: OSError) -> bool:
    return sys.platform == "win32" and getattr(error, "winerror", None) in (32, 33)


def _prepare_copy(folder: Path) -> None:
    try:
        original = folder.lstat()
    except FileNotFoundError:
        folder.mkdir(parents=True, mode=0o700)
        return
    if names_another(original) or not stat.S_ISDIR(original.st_mode):
        raise OSError(f"Choose a folder for the recording that is not a link or junction: {folder}")
    for _ in range(3):
        try:
            shutil.rmtree(folder)
        except OSError as error:
            if not _file_in_use(error):
                raise
            time.sleep(0.1)
            current = folder.lstat()
            if names_another(current) or not os.path.samestat(original, current):
                raise OSError(f"The recording folder changed. Check {folder} and try again.") from error
        else:
            folder.mkdir(mode=0o700)
            return
    _check_leftovers(folder)


def masked_copy(source: Path, destination: Path, masker: Masker) -> None:
    """A masked copy of a recording's folder. The HAR goes first: it says which values the other files may repeat."""
    _prepare_copy(destination)
    pairs = [(p, destination / p.relative_to(source)) for p in sorted(source.rglob("*")) if p.is_file() and not p.is_symlink()]
    for _, copy in pairs:
        copy.parent.mkdir(parents=True, exist_ok=True)
    recordings = [pair for pair in pairs if pair[0].suffix == ".har"]
    _mask_all(recordings, masker)
    others = [pair for pair in pairs if pair[0].suffix != ".har"]
    # Several writers may not share a file on Windows.
    if sys.platform == "win32" or sum(p.stat().st_size for p, _ in others) < _ALONE:
        _mask_all(others, masker)
    else:
        _mask_together(others, masker)


def _mask_all(pairs: list[tuple[Path, Path]], masker: Masker) -> None:
    for path, copy in pairs:
        masked_file(path, copy, masker)


def _mask_together(pairs: list[tuple[Path, Path]], masker: Masker) -> None:
    """Shares the files between a few processes, and does here what one of them could not."""
    count = min(_HELPERS, max((os.cpu_count() or 2) // 2, 1), len(pairs))
    shares: list[list[tuple[Path, Path]]] = [[] for _ in range(count)]
    sizes = [0] * count
    for pair in sorted(pairs, key=lambda pair: -pair[0].stat().st_size):
        least = sizes.index(min(sizes))
        shares[least].append(pair)
        sizes[least] += pair[0].stat().st_size
    command = [sys.executable, "-P", "-m", "reverse_api.privacy.capture", str(masker.vault.path)]
    helpers: list[subprocess.Popen[bytes]] = []
    try:
        for share in shares[1:]:
            try:
                helper = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                helpers.append(helper)
                assert helper.stdin
                with helper.stdin:
                    helper.stdin.write(json.dumps([[str(path), str(copy)] for path, copy in share]).encode())
            except OSError:
                break  # what it did not get is done below
        _mask_all(shares[0], masker)
        for at, share in enumerate(shares[1:]):
            if at >= len(helpers) or helpers[at].wait() != 0:
                _mask_all(share, masker)
    finally:
        for helper in helpers:
            if helper.poll() is None:
                helper.kill()
                helper.wait()


def mask_in_place(path: Path, masker: Masker) -> bool:
    """Masks a file a browser tool wrote for the agent. False when it was left as it is, too large or compressed."""
    if path.is_symlink():
        raise OSError(f"{path} is a link")
    if path.suffix == ".gz" or path.stat().st_size > _LARGEST:
        return False
    staging = Path(tempfile.mkdtemp(prefix=".rae-", dir=path.parent))
    try:
        staged = staging / path.name
        masked_file(path, staged, masker)
        if not staged.exists():
            return False
        shutil.copymode(path, staged)
        staged.replace(path)
        return True
    finally:
        shutil.rmtree(staging, ignore_errors=True)


if __name__ == "__main__":
    _mask_all([(Path(path), Path(copy)) for path, copy in json.load(sys.stdin)], Masker(Vault.open(Path(sys.argv[1]))))
