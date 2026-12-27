"""Whether PyPI has a newer rae."""

from __future__ import annotations

import re

from .. import __version__


def check_for_updates() -> str | None:
    """Check PyPI for newer version.

    Returns:
        Update message if newer version available, None otherwise.
    """
    try:
        import httpx2

        response = httpx2.get(
            "https://pypi.org/pypi/reverse-api-engineer/json",
            timeout=2.0,
        )
        if response.status_code == 200:
            latest = response.json()["info"]["version"]
            # Only a newer release: a build ahead of PyPI, such as one about to be published, has nothing to update to.
            if version_key(latest) > version_key(__version__):
                return f"update available: {__version__} → {latest}  (pip install -U reverse-api-engineer | uv tool upgrade reverse-api-engineer)"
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
