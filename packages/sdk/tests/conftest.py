"""Pytest fixtures for the SDK test suite."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _no_local_llama_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No llama-server key from this machine (#53).

    The inference and embedding clients take the key from ``POLDER_LLAMA_API_KEY``, else from
    the key file of the installed inference tiers, else from the run file of a Polder that runs on
    this machine. Every test starts without the variable, with a key file that does not exist, and
    with ``POLDER_DATA_DIR`` on a folder of its own (not created), so no test reads a real file. A
    test that sets one of these variables itself wins: this fixture runs first.
    """
    monkeypatch.delenv("POLDER_LLAMA_API_KEY", raising=False)
    monkeypatch.setenv("POLDER_LLAMA_API_KEY_FILE", str(tmp_path / "no-llama-key"))
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "polder-data"))
