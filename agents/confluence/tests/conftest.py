"""Pytest fixtures for the Confluence agent test suite.

Keeps the suite machine-independent: without this guard the outcome would depend on whether a
``POLDER_PROFILE`` happens to be set in the environment.
"""

import os

import pytest

from polder_sdk import net as polder_net

# Offline by default for the whole session, on purpose (#103): the command modules used to set
# this at import, during pytest collection, and now set it in main() only. A test that loads a
# model by accident then fails on the local cache instead of downloading. A shell value wins.
os.environ.setdefault("HF_HUB_OFFLINE", "1")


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


@pytest.fixture(autouse=True)
def _no_local_llama_key(monkeypatch, tmp_path):
    """No llama-server key from this machine (#53).

    The SDK's inference and embedding clients take the key from ``POLDER_LLAMA_API_KEY``, else
    from the key file of the installed inference tiers, else from the run file of a Polder that
    runs on this machine. Every test starts without the variable, with a key file that does not
    exist, and the run-file lookup finds nothing, so no test reads a real file.
    ``POLDER_DATA_DIR`` stays cleared (see ``_no_machine_profile``): a data directory would move
    every state path. A test that sets ``POLDER_LLAMA_API_KEY`` itself wins.
    """
    monkeypatch.delenv("POLDER_LLAMA_API_KEY", raising=False)
    monkeypatch.setenv("POLDER_LLAMA_API_KEY_FILE", str(tmp_path / "no-llama-key"))
    monkeypatch.setattr(polder_net, "run_file_key", lambda environ=None: "")


@pytest.fixture
def private_environ(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Replace ``os.environ`` with a copy for one test (#103).

    A command's ``main()`` prepares the process environment (fork safety, thread counts,
    ``HF_HUB_OFFLINE``); in-process, that would leak into the rest of the suite. Request this
    fixture in every test that calls a ``main()`` or ``_prepare_environment()``. Deliberately not
    autouse, and no session-wide environment restore: one taken before the package ``__init__``
    ran would drop its ``KMP_DUPLICATE_LIB_OK``, and torch would then abort on macOS.
    """
    env = dict(os.environ)
    monkeypatch.setattr(os, "environ", env)
    return env


def pytest_report_header(config):
    """Show in the test output that the profile is deliberately ignored."""
    active = os.environ.get("POLDER_PROFILE", "")
    if active:
        return f"system profile '{active}' detected: ignored during tests"
    return None
