"""Pytest fixtures for the filesystem agent test suite.

Keeps the suite machine-independent: without these guards the outcome would depend on whether a
``POLDER_PROFILE`` or ``POLDER_FILESYSTEM_CONFIG`` happens to be set in the environment.
"""

import os

import pytest

from polder_sdk import libreoffice
from polder_sdk import net as polder_net

# Offline by default for the whole session, on purpose (#103): the command modules used to set
# this at import, during pytest collection, and now set it in main() only. A test that loads a
# model by accident then fails on the local cache instead of downloading. A shell value wins.
os.environ.setdefault("HF_HUB_OFFLINE", "1")

# POLDER_DATA_DIR would move every state path into a per-user data directory.
_MACHINE_ENV = ("POLDER_PROFILE", "POLDER_FILESYSTEM_CONFIG", "POLDER_DATA_DIR")


@pytest.fixture(autouse=True)
def _no_machine_profile(monkeypatch):
    """Run every test without a system profile and without a configuration override.

    On a machine with a system profile, ``POLDER_PROFILE`` is set permanently. ``load_config``
    would then apply that overlay to the small synthetic configurations the tests build, and
    because an overlay may only override EXISTING keys, that raises ``ProfileKeyError`` on keys
    such a test configuration simply does not have (``embeddings``, for example). That is not a
    bug in the code under test but in its environment: the overlay is meant to be that strict.

    ``POLDER_FILESYSTEM_CONFIG`` would likewise change which file ``load_config()`` picks.

    Tests that exercise these variables themselves set them explicitly; they are unaffected,
    because this fixture only clears the variables before the test and monkeypatch restores
    them afterwards.
    """
    for name in _MACHINE_ENV:
        monkeypatch.delenv(name, raising=False)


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


#: A LibreOffice network block that adds nothing: the agent tests replace ``run_tree`` and never
#: start a program; the SDK tests check the real block (packages/sdk/tests/test_libreoffice.py).
LO_PASS_THROUGH = libreoffice.Confinement(True, "test", None, ())


@pytest.fixture(autouse=True)
def _lo_network_block(monkeypatch):
    """Every test sees a working LibreOffice network block unless it sets another.

    Without this the outcome would depend on the machine: the real self-test passes on macOS and
    fails on a Linux runner without bubblewrap, where every conversion falls back.
    """
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: LO_PASS_THROUGH)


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
    """Show in the test output that the environment overrides are deliberately ignored."""
    active = [f"{name}={os.environ[name]!r}" for name in _MACHINE_ENV if os.environ.get(name)]
    if active:
        return f"ignored during tests: {', '.join(active)}"
    return None


# --- Projects --------------------------------------------------------------------------------


class BagOfWordsEmbedder:
    """Offline stand-in for the embedding model: hashed word counts, L2-normalized.

    Deterministic and good enough to make a query about "kiwi" find the chunk about kiwis.
    """

    dimension = 64

    def embed(self, texts, show_progress_bar=None):
        import re
        import zlib

        import numpy as np

        out = np.zeros((len(texts), self.dimension), dtype="float32")
        for i, text in enumerate(texts):
            for word in re.findall(r"\w+", text.lower()):
                out[i, zlib.crc32(word.encode("utf-8")) % self.dimension] += 1.0
            norm = float(np.linalg.norm(out[i]))
            if norm:
                out[i] /= norm
        return out


@pytest.fixture
def bow_embedder(monkeypatch):
    """The stub embedder, also installed as the query embedder of project search."""
    from polder_agent_filesystem.projects import search as project_search

    embedder = BagOfWordsEmbedder()
    monkeypatch.setattr(project_search, "get_query_embedder", lambda config: embedder)
    return embedder


@pytest.fixture
def projects_settings(tmp_path):
    """Settings whose every data path (domain index, media, projects) lies in tmp_path."""
    from polder_agent_filesystem.config import EmbeddingsConfig, MediaConfig, Settings

    settings = Settings()
    settings.embeddings = EmbeddingsConfig(
        index_dir=str(tmp_path / "data"), chunk_max_chars=400, chunk_overlap_chars=0, batch_size=8
    )
    settings.media = MediaConfig(dir=str(tmp_path / "data" / "media"))
    settings.projects.dir = str(tmp_path / "data" / "projects")
    settings.projects.ephemeral_dir = str(tmp_path / "data" / "ephemeral")
    settings.logging.file = str(tmp_path / "logs" / "filesystem.log")
    return settings


# --- Parse processes (issue #244) -------------------------------------------------------------


@pytest.fixture
def parse_fakes(monkeypatch, tmp_path):
    """The ``fs_parse_fakes`` module, importable in the spawned parse processes too.

    The test directory goes on ``sys.path`` (a spawned child inherits the parent's), and the
    fakes record the files they are called with in ``parse_fakes.log`` (``calls(log)``).
    """
    import importlib
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parent))
    fakes = importlib.import_module("fs_parse_fakes")
    log = tmp_path / "parse-calls.log"
    monkeypatch.setenv(fakes.LOG_ENV, str(log))
    monkeypatch.setattr(fakes, "log", log, raising=False)
    return fakes
