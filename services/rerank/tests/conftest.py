"""Pytest configuration: keep the suite independent of the machine's platform config."""

from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run every test without a platform config file and without ``POLDER_RERANK_*`` overrides."""
    monkeypatch.delenv("POLDER_CONFIG", raising=False)
    # A data directory would put <data>/config/polder.yaml first in the lookup.
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))
    for name in [key for key in os.environ if key.startswith("POLDER_RERANK_")]:
        monkeypatch.delenv(name)
