"""Pytest fixtures for the Confluence agent test suite.

Keeps the suite machine-independent: without this guard the outcome would depend on whether a
``POLDER_PROFILE`` happens to be set in the environment.
"""

import os

import pytest


@pytest.fixture(autouse=True)
def _no_machine_profile(monkeypatch):
    """Run every test without a system profile.

    On an ingest machine ``POLDER_PROFILE`` can be set permanently. ``load_config`` would then
    apply that overlay to the small synthetic configurations the tests build, and because an
    overlay may only override EXISTING keys, that raises a ``ProfileKeyError`` for keys such a
    test configuration does not have at all (``embeddings``, for example). That is not a bug in
    the code under test but in the environment around it: the overlay is meant to be that
    strict.

    Tests that exercise the profile system itself set the variable explicitly (see the SDK's
    ``test_profile.py``); they are not affected, because this fixture only clears it before the
    test and monkeypatch restores it afterwards.
    """
    monkeypatch.delenv("POLDER_PROFILE", raising=False)
    # The configuration file named in the environment must not leak into tests either.
    monkeypatch.delenv("POLDER_CONFLUENCE_CONFIG", raising=False)
    # And neither may a data directory, which moves every state path.
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)


def pytest_report_header(config):
    """Show in the test output that the profile is deliberately ignored."""
    active = os.environ.get("POLDER_PROFILE", "")
    if active:
        return f"system profile '{active}' detected: ignored during tests"
    return None
