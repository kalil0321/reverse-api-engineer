"""Fake credentials for the tests, made as they run: no test holds a password or a token written out."""

import secrets


def fake_secret(prefix: str = "s") -> str:
    """A value standing for a password or a token, new on every run."""
    return prefix + secrets.token_hex(6)
