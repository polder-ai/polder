"""The embedding preflight of ``polder-filesystem-rebuild-index`` fails in two lines.

One line of cause (logged) and one command to run (printed); the traceback appears only
when the configuration asks for DEBUG logging. Nothing is loaded or downloaded here.
"""

import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_AGENT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_AGENT_ROOT))
sys.path.insert(0, str(_AGENT_ROOT.parent))

from polder_agent_filesystem.cli import rebuild_index  # noqa: E402

LOGGER = "filesystem.rebuild_index"
CACHE_MISS = OSError(
    "We couldn't connect to 'https://huggingface.co' to load the files, and couldn't find them "
    "in the cached files.\nCheck your internet connection or see how to run the library in "
    "offline mode."
)


def test_a_cache_miss_names_the_cause_and_one_command_from_the_repository_root():
    cause, command = rebuild_index._explain_preflight_failure(
        CACHE_MISS, model="BAAI/bge-m3", offline="1", profile="cpu-16gb"
    )

    assert "\n" not in cause
    assert "BAAI/bge-m3" in cause
    assert "HF_HUB_OFFLINE='1'" in cause
    assert command == "uv run python tools/download-models.py download --profile cpu-16gb"


def test_the_command_never_enables_a_runtime_download():
    _, command = rebuild_index._explain_preflight_failure(
        CACHE_MISS, model="BAAI/bge-m3", offline="1", profile="cpu-16gb"
    )

    assert command is not None
    assert "HF_HUB_OFFLINE" not in command
    assert "polder-filesystem-rebuild-index" not in command


def test_without_a_known_profile_the_command_says_which_value_is_missing():
    _, command = rebuild_index._explain_preflight_failure(
        CACHE_MISS, model="BAAI/bge-m3", offline="1", profile=""
    )

    assert command is not None
    assert command.endswith("--profile <your-profile>")


def test_another_failure_gets_its_cause_and_no_download_command():
    cause, command = rebuild_index._explain_preflight_failure(
        RuntimeError("CUDA out of memory\nTried to allocate 2 GiB"),
        model="BAAI/bge-m3",
        offline="1",
        profile="cpu-16gb",
    )

    assert command is None
    assert "\n" not in cause
    assert "CUDA out of memory" in cause
    assert "Tried to allocate" not in cause
    assert "DEBUG" in cause


class _FakeDatabase:
    def __init__(self, _path):
        self.closed = False

    def initialize(self):
        pass

    def get_domains_needing_embedding(self, _version):
        return ["general"]

    def close(self):
        self.closed = True


@pytest.fixture
def failing_preflight(monkeypatch, private_environ):
    # main() prepares the environment; private_environ keeps that, and the setenv calls
    # below, in a copy for this test.
    settings = SimpleNamespace(
        embeddings=SimpleNamespace(model="BAAI/bge-m3"),
        logging=None,
        storage=SimpleNamespace(database_path="unused.db"),
    )
    monkeypatch.setattr("polder_agent_filesystem.config.load_config", lambda _path: settings)
    monkeypatch.setattr("polder_agent_filesystem.logging_config.setup_logging", lambda _cfg: None)
    monkeypatch.setattr("polder_agent_filesystem.storage.database.Database", _FakeDatabase)

    def refuse(_config):
        raise CACHE_MISS

    monkeypatch.setattr("polder_agent_filesystem.rag.embedder.get_corpus_embedder", refuse)
    monkeypatch.setenv("POLDER_PROFILE", "cpu-16gb")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")


def test_the_cli_exits_with_one_cause_line_one_command_and_no_traceback(
    failing_preflight, caplog, capsys
):
    caplog.set_level(logging.INFO, logger=LOGGER)

    with pytest.raises(SystemExit) as stop:
        rebuild_index.main([])

    assert stop.value.code == 1
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert "BAAI/bge-m3" in errors[0].getMessage()
    assert all(r.exc_info is None for r in caplog.records)
    assert capsys.readouterr().out.splitlines() == [
        "uv run python tools/download-models.py download --profile cpu-16gb"
    ]


def test_the_traceback_comes_back_with_debug_logging(failing_preflight, caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)

    with pytest.raises(SystemExit):
        rebuild_index.main([])

    traced = [r for r in caplog.records if r.exc_info]
    assert len(traced) == 1
    assert traced[0].levelno == logging.DEBUG
