"""The terminal's update notice compares post-releases with the installed release."""

from unittest.mock import MagicMock, patch

import pytest

from reverse_api.repl import updates


@pytest.mark.parametrize(
    ("installed", "latest", "newer"),
    [
        ("0.19.0", "0.19.0.post0", True),
        ("0.19.0", "0.19.0.post0.dev1", True),
        ("0.19.0rc1", "0.19.0rc1.post0", True),
        ("0.19.0rc1", "0.19.0rc1.post0.dev1", True),
        ("0.19.0.post0.dev1", "0.19.0.post0", True),
        ("0.19.0.post0", "0.19.0.post1", True),
        ("0.19.0.post0", "0.19.0", False),
        ("0.19.0.post0", "0.19.0.post0.dev1", False),
        ("0.19.0", "0.19.0rc1.post0", False),
        ("0.19.0", "0.19.0.dev1", False),
        ("0.19.0", "0.19.0", False),
    ],
)
def test_post_release_update_notice(installed, latest, newer):
    response = MagicMock(status_code=200)
    response.json.return_value = {"info": {"version": latest}}
    with patch("httpx2.get", return_value=response), patch.object(updates, "__version__", installed):
        notice = updates.check_for_updates()
    if newer:
        assert notice is not None
        assert f"{installed} → {latest}" in notice
    else:
        assert notice is None
