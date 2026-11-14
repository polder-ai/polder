"""Configuration loading: load order, path anchoring, env references, language, loopback.

Regression at the core of the anchoring tests: an index rebuild started from another working
directory found the database but not the shards, re-embedded the whole corpus, and wrote a
stray data/ tree next to wherever the command ran.
"""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path

import pytest

from polder_agent_confluence import config as config_module
from polder_agent_confluence.config import (
    ENV_CONFIG,
    EXAMPLE_CONFIG_NAME,
    LOCAL_CONFIG_NAME,
    agent_dir,
    available_languages,
    load_config,
    resolve_config_path,
)
from polder_sdk.env import UnresolvedEnvVarError

_AGENT_ROOT = Path(__file__).resolve().parents[1]


def _write_config(directory: Path, body: str, name: str = "config.yaml") -> Path:
    config = directory / name
    config.write_text(textwrap.dedent(body), encoding="utf-8")
    return config


def _write_minimal_config(directory: Path, index_dir: str) -> Path:
    return _write_config(
        directory,
        f"""
        embeddings:
          index_dir: "{index_dir}"
    """,
    )


# --- path anchoring ----------------------------------------------------------


def test_relative_index_dir_is_anchored_to_the_config_directory(tmp_path, monkeypatch):
    config = _write_minimal_config(tmp_path, "data")
    # Run from a different working directory, as a rebuild from the repository root would.
    monkeypatch.chdir(tmp_path.parent)
    settings = load_config(config)
    resolved = Path(settings.embeddings.index_dir)
    assert resolved.is_absolute()
    assert resolved == tmp_path.resolve() / "data"


def test_absolute_index_dir_is_left_alone(tmp_path):
    absolute = tmp_path / "elsewhere" / "shards"
    config = _write_minimal_config(tmp_path, str(absolute).replace("\\", "/"))
    settings = load_config(config)
    assert Path(settings.embeddings.index_dir) == absolute


def test_every_relative_path_resolves_against_the_config_directory(tmp_path, monkeypatch):
    config = _write_config(
        tmp_path,
        """
        pipeline: {exports_dir: "exports"}
        storage: {database_path: "data/confluence.db"}
        media: {dir: "data/media"}
        logging: {file: "logs/confluence.log"}
        research:
          qa_model_path: "../models/qa"
          qa_model_gguf_path: "models/qa.gguf"
    """,
    )
    monkeypatch.chdir(tmp_path.parent)
    settings = load_config(config)
    base = tmp_path.resolve()
    assert Path(settings.pipeline.exports_dir) == base / "exports"
    assert Path(settings.storage.database_path) == base / "data" / "confluence.db"
    assert Path(settings.media.dir) == base / "data" / "media"
    assert Path(settings.logging.file) == base / "logs" / "confluence.log"
    assert Path(settings.research.qa_model_gguf_path) == base / "models" / "qa.gguf"
    # Kept as written: answers report it as the model name. It resolves at load time.
    assert settings.research.qa_model_path == "../models/qa"
    assert settings.base_dir == base
    assert settings.source_path == str(config.resolve())


def test_the_shipped_example_resolves_inside_the_agent(monkeypatch):
    # The example must never resolve its shards outside agents/confluence/,
    # regardless of the caller's working directory.
    monkeypatch.chdir(_AGENT_ROOT.parent.parent)
    settings = load_config(_AGENT_ROOT / EXAMPLE_CONFIG_NAME)
    resolved = Path(settings.embeddings.index_dir).resolve()
    assert resolved == (_AGENT_ROOT / "data").resolve()


def test_the_shipped_example_loads_without_any_environment(monkeypatch):
    for name in ("POLDER_CONFLUENCE_API_USER", "POLDER_CONFLUENCE_API_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    settings = load_config(_AGENT_ROOT / EXAMPLE_CONFIG_NAME)
    assert settings.language == "en"
    assert settings.api.enabled is False
    assert settings.api.token == ""
    assert settings.server.host == "127.0.0.1"


# --- load order ----------------------------------------------------------------


def test_an_explicit_path_wins_over_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_CONFIG, str(tmp_path / "from-env.yaml"))
    assert resolve_config_path(tmp_path / "explicit.yaml") == tmp_path / "explicit.yaml"


def test_the_environment_wins_over_the_agent_directory(tmp_path, monkeypatch):
    _write_config(tmp_path, "{}", LOCAL_CONFIG_NAME)
    monkeypatch.setenv(ENV_CONFIG, str(tmp_path / "from-env.yaml"))
    assert resolve_config_path(directory=tmp_path) == tmp_path / "from-env.yaml"


def test_a_local_config_wins_over_the_example(tmp_path):
    _write_config(tmp_path, "{}", LOCAL_CONFIG_NAME)
    _write_config(tmp_path, "{}", EXAMPLE_CONFIG_NAME)
    assert resolve_config_path(directory=tmp_path) == tmp_path / LOCAL_CONFIG_NAME


def test_the_example_is_the_last_resort_with_a_warning(tmp_path, caplog):
    _write_config(tmp_path, "{}", EXAMPLE_CONFIG_NAME)
    with caplog.at_level(logging.WARNING, logger="confluence.config"):
        assert resolve_config_path(directory=tmp_path) == tmp_path / EXAMPLE_CONFIG_NAME
    assert any(ENV_CONFIG in r.getMessage() for r in caplog.records)


def test_no_configuration_at_all_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError, match=ENV_CONFIG):
        resolve_config_path(directory=tmp_path)


def test_a_missing_explicit_file_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml")


def test_the_agent_directory_is_found_from_a_checkout():
    assert agent_dir() == _AGENT_ROOT


# --- env references, profile, language, loopback ---------------------------------


def test_env_references_are_resolved(tmp_path, monkeypatch):
    monkeypatch.setenv("POLDER_CONFLUENCE_API_TOKEN", "s3cret")
    config = _write_config(
        tmp_path,
        """
        api: {token: "${POLDER_CONFLUENCE_API_TOKEN}"}
    """,
    )
    assert load_config(config).api.token == "s3cret"


def test_a_missing_env_reference_stops_the_load(tmp_path, monkeypatch):
    monkeypatch.delenv("POLDER_CONFLUENCE_API_TOKEN", raising=False)
    config = _write_config(
        tmp_path,
        """
        api: {token: "${POLDER_CONFLUENCE_API_TOKEN}"}
    """,
    )
    with pytest.raises(UnresolvedEnvVarError, match="POLDER_CONFLUENCE_API_TOKEN"):
        load_config(config)


def test_the_profile_overlay_uses_the_confluence_component_key(tmp_path, monkeypatch):
    seen: list[str] = []

    def fake_overlay(raw, component):
        seen.append(component)
        return raw

    monkeypatch.setattr(config_module, "apply_overlay", fake_overlay)
    load_config(_write_config(tmp_path, "{}"))
    assert seen == ["confluence"]


def test_language_defaults_to_english_and_accepts_dutch(tmp_path):
    assert available_languages() == ["en", "nl"]
    assert load_config(_write_config(tmp_path, "{}")).language == "en"
    assert load_config(_write_config(tmp_path, "language: NL")).language == "nl"


def test_an_unknown_language_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="no message catalog"):
        load_config(_write_config(tmp_path, "language: xx"))


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_hosts_are_accepted(tmp_path, host):
    config = _write_config(
        tmp_path,
        f"""
        server: {{host: "{host}", port: 8889}}
    """,
    )
    settings = load_config(config)
    assert settings.server.host == host
    assert settings.server.port == 8889


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.10", "wiki.example.test"])
def test_a_non_loopback_host_is_refused(tmp_path, host):
    config = _write_config(
        tmp_path,
        f"""
        server: {{host: "{host}"}}
    """,
    )
    with pytest.raises(ValueError, match="loopback"):
        load_config(config)


# --- per-user data directory (POLDER_DATA_DIR) -------------------------------------------------

_STATE_BODY = """
    pipeline: {exports_dir: "exports"}
    storage: {database_path: "data/confluence.db"}
    embeddings: {index_dir: "data"}
    media: {dir: "data/media"}
    logging: {file: "logs/confluence.log"}
    research: {qa_model_gguf_path: "../../models/qa.gguf"}
"""


def test_checkout_mode_keeps_the_example_state_inside_the_agent(monkeypatch, tmp_path):
    """Pins today's layout: without POLDER_DATA_DIR nothing moves."""
    monkeypatch.chdir(tmp_path)
    s = load_config(_AGENT_ROOT / EXAMPLE_CONFIG_NAME)
    agent = _AGENT_ROOT.resolve()
    assert Path(s.pipeline.exports_dir) == agent / "exports"
    assert Path(s.storage.database_path) == agent / "data" / "confluence.db"
    assert Path(s.embeddings.index_dir) == agent / "data"
    assert Path(s.media.dir) == agent / "data" / "media"
    assert Path(s.logging.file) == agent / "logs" / "confluence.log"


def test_a_data_dir_moves_the_state_and_finds_its_config(tmp_path, monkeypatch):
    data = tmp_path / "Zoë Müller" / "App Data" / "Polder"
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    monkeypatch.chdir(tmp_path)
    target = data / "config" / "agents" / "confluence" / LOCAL_CONFIG_NAME
    target.parent.mkdir(parents=True)
    _write_config(target.parent, _STATE_BODY, LOCAL_CONFIG_NAME)
    checkout = tmp_path / "agent"
    checkout.mkdir()
    _write_config(checkout, "{}", LOCAL_CONFIG_NAME)

    assert resolve_config_path(directory=checkout) == target
    s = load_config()
    index = data / "index" / "confluence"
    assert Path(s.pipeline.exports_dir) == index / "exports"
    assert Path(s.storage.database_path) == index / "confluence.db"
    assert Path(s.embeddings.index_dir) == index
    assert Path(s.media.dir) == index / "media"
    assert Path(s.logging.file) == data / "logs" / "confluence" / "confluence.log"
    # An input resolves against the installed agent directory, not the data directory.
    assert Path(s.research.qa_model_gguf_path) == agent_dir() / "../../models/qa.gguf"
