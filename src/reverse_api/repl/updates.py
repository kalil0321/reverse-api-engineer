"""Whether PyPI has a newer rae."""

from __future__ import annotations

import re

from .. import __version__
from ..system.installation import PACKAGE


def latest_version(timeout: float = 2.0) -> str:
    """The newest release on PyPI. Raises when PyPI does not answer."""
    import httpx2

    response = httpx2.get(f"https://pypi.org/pypi/{PACKAGE}/json", timeout=timeout)
    response.raise_for_status()
    return str(response.json()["info"]["version"])


def check_for_updates() -> str | None:
    """What the session says when PyPI has a newer rae, else None."""
    try:
        latest = latest_version()
        # Only a newer release: a build ahead of PyPI, such as one about to be published, has nothing to update to.
        if version_key(latest) > version_key(__version__):
            return f"update available: {__version__} → {latest}  (rae update)"
    except Exception:
        pass
    return None


_VERSION = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?(?:(a|b|rc)(\d+))?(?:\.post(\d+))?(?:\.dev(\d+))?")


def version_key(version: str) -> tuple[int, ...]:
    """A release number to compare: 0.15.0 comes after 0.9.3 and after its own 0.15.0rc1 and 0.15.0.dev1."""
    found = _VERSION.match(version.split("+")[0].strip())
    if found is None:
        return (0,)
    major, minor, micro, stage, stage_n, post, dev = found.groups()
    # dev, then a, b and rc pre-releases, then the release itself and its post-releases
    rank = {"a": 1, "b": 2, "rc": 3}.get(stage or "", 0 if (dev is not None and post is None) else 4)
    dev_rank = (0, int(dev)) if dev is not None else (1, 0)
    # A post-release numbered zero still follows the release without a post segment.
    post_rank = int(post) if post is not None else -1
    return (int(major), int(minor), int(micro or 0), rank, int(stage_n or 0), post_rank, *dev_rank)
