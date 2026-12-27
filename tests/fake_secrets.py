"""Fake credentials for the tests, made as they run: no test holds a password or a token written out."""

import os
import random
import secrets

# Test names hold some of these values, and pytest's parallel processes must all find the same names.
_random = random.Random(os.environ.get("PYTEST_XDIST_TESTRUNUID") or secrets.token_hex())


def fake_secret(prefix: str = "s") -> str:
    """A value standing for a password or a token, new on every run."""
    return f"{prefix}{_random.getrandbits(48):012x}"
