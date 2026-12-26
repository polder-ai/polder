"""Pytest fixtures for the Jira agent test suite.

Keeps the suite machine-independent: without these guards the outcome would depend on whether a
``POLDER_PROFILE`` or ``POLDER_JIRA_CONFIG`` happens to be set in the environment, or whether
the optional ``ocr`` extra (pytesseract) happens to be installed.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from polder_sdk import net as polder_net

# Offline by default for the whole session, on purpose (#103): the command modules used to set
# this at import, during pytest collection, and now set it in main() only. A test that loads a
# model by accident then fails on the local cache instead of downloading. A shell value wins.
os.environ.setdefault("HF_HUB_OFFLINE", "1")

_MACHINE_ENV = (
    "POLDER_PROFILE",
    "POLDER_JIRA_CONFIG",
    "POLDER_JIRA_EMBED_DEVICE",
    "POLDER_JIRA_EMBED_BATCH_SIZE",
    # Would move every state path into a per-user data directory.
    "POLDER_DATA_DIR",
)


@pytest.fixture(autouse=True)
def _no_machine_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run every test without a system profile and without configuration overrides.

    On a machine with a system profile, ``POLDER_PROFILE`` is set permanently. ``load_config``
    would then apply that overlay to the small synthetic configurations the tests build, and
    because an overlay may only override EXISTING keys, that raises ``ProfileKeyError`` on keys
    such a test configuration simply does not have (``embeddings``, for example). That is not a
    bug in the code under test but in its environment: the overlay is meant to be that strict.

    ``POLDER_JIRA_CONFIG`` would likewise change which file ``load_config()`` picks, and the
    embedding overrides would change device and batch decisions.

    Tests that exercise these variables themselves set them explicitly; they are unaffected,
    because this fixture only clears the variables before the test and monkeypatch restores
    them afterwards.
    """
    for name in _MACHINE_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def _no_local_llama_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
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


class _TesseractNotFoundError(OSError):
    """Raised by the stub, like pytesseract does when the binary is missing."""


def _pytesseract_stub() -> types.ModuleType:
    """A stand-in for the optional ``pytesseract`` package.

    The suite never runs Tesseract: every test that reaches OCR replaces
    ``image_to_string`` (or the whole OCR call). Unpatched, the stub fails the way a missing
    binary does, which the agent must survive anyway.
    """

    def _missing(*args: Any, **kwargs: Any) -> str:
        raise _TesseractNotFoundError("tesseract is not installed (test stub)")

    module = types.ModuleType("pytesseract")
    module.image_to_string = _missing  # type: ignore[attr-defined]
    module.get_tesseract_version = _missing  # type: ignore[attr-defined]
    module.TesseractNotFoundError = _TesseractNotFoundError  # type: ignore[attr-defined]
    module.tesseract_cmd = "tesseract"  # type: ignore[attr-defined]
    # The agent sets pytesseract.pytesseract.tesseract_cmd, as on the real package.
    module.pytesseract = module  # type: ignore[attr-defined]
    return module


@pytest.fixture(autouse=True)
def _pytesseract_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide ``pytesseract`` for tests that patch it, without installing the ocr extra.

    The real package is used when it is installed. The stub lives in ``sys.modules`` for
    this test only, so other suites in the same pytest run never see it.
    """
    if "pytesseract" not in sys.modules and importlib.util.find_spec("pytesseract") is None:
        monkeypatch.setitem(sys.modules, "pytesseract", _pytesseract_stub())


def pytest_report_header(config: pytest.Config) -> str | None:
    """Show in the test output that the environment overrides are deliberately ignored."""
    active = [f"{name}={os.environ[name]!r}" for name in _MACHINE_ENV if os.environ.get(name)]
    if active:
        return f"ignored during tests: {', '.join(active)}"
    return None
