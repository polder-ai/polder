"""Configuration file selection, validation, and path anchoring.

Covers the load order (explicit path, ``POLDER_JIRA_CONFIG``, local ``config.yaml``, the
shipped example with a warning), ``${VAR}`` resolution, the system-profile overlay under the
``jira`` component key, the loopback rule for ``server.host``, the language setting, the
shipped example configuration itself, and the rule that relative paths resolve against the
configuration file's directory. Without that rule an index rebuild started from another
working directory would find the database but not the shards, re-embed the whole corpus, and
write a stray data/ tree wherever the command ran.
"""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path
from urllib.parse import urlparse

import pytest

from polder_agent_jira import config as config_mod
from polder_agent_jira.config import (
    ENV_CONFIG,
    EXAMPLE_CONFIG_NAME,
    LOCAL_CONFIG_NAME,
    PROFILE_COMPONENT,
    Settings,
    load_config,
    resolve_config_path,
)
from polder_sdk.env import UnresolvedEnvVarError
from polder_sdk.net import is_loopback

_AGENT_ROOT = Path(__file__).resolve().parents[1]
_EXAMPLE = _AGENT_ROOT / EXAMPLE_CONFIG_NAME


def _write(directory: Path, body: str, name: str = "config.yaml") -> Path:
    config = directory / name
    config.write_text(textwrap.dedent(body), encoding="utf-8")
    return config


def _write_minimal_config(directory: Path, index_dir: str) -> Path:
    return _write(
        directory,
        f"""
        embeddings:
          index_dir: "{index_dir}"
        """,
    )


# --- Path anchoring ----------------------------------------------------------


def test_relative_index_dir_is_anchored_to_the_config_directory(tmp_path, monkeypatch):
    config = _write_minimal_config(tmp_path, "data")
    # Run from a different working directory, as a console script would.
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


def test_every_relative_path_is_anchored_to_the_config_directory(tmp_path, monkeypatch):
    config = _write(
        tmp_path,
        """
        pipeline:
          exports_dir: "exports"
        storage:
          database_path: "data/jira.db"
        media:
          dir: "data/media"
        research:
          qa_model_path: "models/qa"
          qa_model_gguf_path: "models/qa.gguf"
        logging:
          file: "logs/jira.log"
        """,
    )
    monkeypatch.chdir(tmp_path.parent)
    settings = load_config(config)
    base = tmp_path.resolve()

    assert Path(settings.pipeline.exports_dir) == base / "exports"
    assert Path(settings.storage.database_path) == base / "data" / "jira.db"
    assert Path(settings.media.dir) == base / "data" / "media"
    assert Path(settings.research.qa_model_path) == base / "models" / "qa"
    assert Path(settings.research.qa_model_gguf_path) == base / "models" / "qa.gguf"
    assert Path(settings.logging.file) == base / "logs" / "jira.log"
    assert settings.source_path == str(config.resolve())


def test_an_empty_gguf_path_stays_empty(tmp_path):
    settings = load_config(_write(tmp_path, "research:\n  qa_model_gguf_path: ''\n"))
    assert settings.research.qa_model_gguf_path == ""


# --- Load order ----------------------------------------------------------------


@pytest.fixture
def agent_dir(tmp_path) -> Path:
    """A stand-in agent directory with both a local config and the example."""
    directory = tmp_path / "agent"
    directory.mkdir()
    (directory / LOCAL_CONFIG_NAME).write_text("language: en\n", encoding="utf-8")
    (directory / EXAMPLE_CONFIG_NAME).write_text("language: en\n", encoding="utf-8")
    return directory


def test_an_explicit_path_wins_over_everything(agent_dir, tmp_path, monkeypatch):
    monkeypatch.setenv(ENV_CONFIG, str(tmp_path / "from-env.yaml"))
    explicit = tmp_path / "explicit.yaml"
    assert resolve_config_path(explicit, directory=agent_dir) == explicit


def test_the_environment_variable_wins_over_the_local_file(agent_dir, tmp_path, monkeypatch):
    from_env = tmp_path / "from-env.yaml"
    monkeypatch.setenv(ENV_CONFIG, str(from_env))
    assert resolve_config_path(directory=agent_dir) == from_env


def test_the_local_config_wins_over_the_example(agent_dir, caplog):
    with caplog.at_level(logging.WARNING, logger="jira.config"):
        assert resolve_config_path(directory=agent_dir) == agent_dir / LOCAL_CONFIG_NAME
    assert not caplog.records


def test_the_example_is_the_last_resort_and_warns(agent_dir, caplog):
    (agent_dir / LOCAL_CONFIG_NAME).unlink()
    with caplog.at_level(logging.WARNING, logger="jira.config"):
        assert resolve_config_path(directory=agent_dir) == agent_dir / EXAMPLE_CONFIG_NAME
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert EXAMPLE_CONFIG_NAME in caplog.records[0].getMessage()


def test_no_configuration_at_all_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError, match=ENV_CONFIG):
        resolve_config_path(directory=tmp_path)


def test_load_config_without_a_path_follows_the_environment_variable(tmp_path, monkeypatch):
    config = _write_minimal_config(tmp_path, "shards")
    monkeypatch.setenv(ENV_CONFIG, str(config))
    settings = load_config()
    assert settings.source_path == str(config.resolve())
    assert Path(settings.embeddings.index_dir) == tmp_path.resolve() / "shards"


def test_a_missing_explicit_file_is_reported(tmp_path):
    with pytest.raises(FileNotFoundError, match="does-not-exist"):
        load_config(tmp_path / "does-not-exist.yaml")


def test_the_agent_directory_of_a_source_checkout_holds_the_example():
    assert config_mod.agent_dir() == _AGENT_ROOT
    assert (config_mod.agent_dir() / EXAMPLE_CONFIG_NAME).is_file()


# --- Validation -------------------------------------------------------------------


def test_an_unset_environment_reference_stops_the_process(tmp_path, monkeypatch):
    monkeypatch.delenv("POLDER_JIRA_TEST_SECRET", raising=False)
    config = _write(tmp_path, 'api:\n  password: "${POLDER_JIRA_TEST_SECRET}"\n')
    with pytest.raises(UnresolvedEnvVarError, match="POLDER_JIRA_TEST_SECRET"):
        load_config(config)


def test_environment_references_are_resolved(tmp_path, monkeypatch):
    monkeypatch.setenv("POLDER_JIRA_TEST_SECRET", "not-a-real-secret")
    config = _write(
        tmp_path,
        """
        api:
          password: "${POLDER_JIRA_TEST_SECRET}"
          username: "${POLDER_JIRA_TEST_USER:-}"
        """,
    )
    settings = load_config(config)
    assert settings.api.password == "not-a-real-secret"
    assert settings.api.username == ""


def test_the_system_profile_overlay_uses_the_jira_component_key(tmp_path, monkeypatch):
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "test-box.yaml").write_text(
        textwrap.dedent(f"""
            profile:
              id: test-box
              role: serving
            components:
              {PROFILE_COMPONENT}:
                embeddings:
                  batch_size: 7
        """),
        encoding="utf-8",
    )
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("POLDER_PROFILE", "test-box")
    config = _write(tmp_path, "embeddings:\n  batch_size: 32\n")

    assert PROFILE_COMPONENT == "jira"
    assert load_config(config).embeddings.batch_size == 7


def test_language_defaults_to_english(tmp_path):
    assert load_config(_write(tmp_path, "pipeline: {}\n")).language == "en"
    assert Settings().language == "en"


def test_language_is_read_and_normalized(tmp_path):
    assert load_config(_write(tmp_path, 'language: " NL "\n')).language == "nl"


def test_a_language_without_a_catalog_stops_the_process(tmp_path):
    with pytest.raises(ValueError, match="no message catalog"):
        load_config(_write(tmp_path, "language: xx\n"))


def test_ocr_languages_default_to_english_and_are_configurable(tmp_path):
    assert Settings().media.ocr_languages == ["eng"]
    config = _write(tmp_path, 'media:\n  ocr_languages: ["eng", "deu"]\n')
    assert load_config(config).media.ocr_languages == ["eng", "deu"]


def test_a_non_mapping_config_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="mapping"):
        load_config(_write(tmp_path, "- just\n- a list\n"))


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_server_hosts_are_accepted(tmp_path, host):
    settings = load_config(_write(tmp_path, f'server:\n  host: "{host}"\n  port: 8012\n'))
    assert settings.server.host == host
    assert settings.server.port == 8012


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.10", "issues.example.test"])
def test_a_non_loopback_server_host_stops_the_process(tmp_path, host):
    with pytest.raises(ValueError, match="loopback"):
        load_config(_write(tmp_path, f'server:\n  host: "{host}"\n'))


# --- The shipped example ---------------------------------------------------------


@pytest.fixture
def example_settings(monkeypatch, tmp_path) -> Settings:
    """The shipped example, loaded from an unrelated working directory."""
    monkeypatch.chdir(tmp_path)
    return load_config(_EXAMPLE)


def test_the_example_config_loads_without_any_environment(example_settings):
    s = example_settings
    assert s.language == "en"
    assert s.api.enabled is False
    assert s.api.username == ""
    assert [p.key for p in s.projects.known] == ["PROJ", "OPS", "HR"]
    assert s.source_path == str(_EXAMPLE.resolve())


def test_the_example_resolves_its_data_inside_the_agent(example_settings):
    s = example_settings
    agent = _AGENT_ROOT.resolve()
    assert Path(s.embeddings.index_dir) == agent / "data"
    assert Path(s.storage.database_path) == agent / "data" / "jira.db"
    assert Path(s.media.dir) == agent / "data" / "media"
    assert Path(s.pipeline.exports_dir) == agent / "exports"
    assert Path(s.logging.file) == agent / "logs" / "jira.log"


def test_the_example_binds_and_talks_to_loopback_only(example_settings):
    s = example_settings
    assert s.server.host == "127.0.0.1"
    for url in (s.embeddings.service_url, s.research.qa_inference_url, s.media.vlm_host):
        assert is_loopback(urlparse(url).hostname), url


def test_the_example_links_to_a_reserved_test_domain(example_settings):
    for url in (example_settings.deeplink.base_url, example_settings.deeplink.attachment_base_url):
        assert (urlparse(url).hostname or "").endswith(".example.test"), url


# --- Per-user data directory (POLDER_DATA_DIR) -----------------------------------------------


def test_checkout_mode_keeps_the_example_state_inside_the_agent(example_settings):
    """Pins today's layout: without POLDER_DATA_DIR nothing moves."""
    s = example_settings
    agent = _AGENT_ROOT.resolve()
    assert Path(s.pipeline.exports_dir) == agent / "exports"
    assert Path(s.storage.database_path) == agent / "data" / "jira.db"
    assert Path(s.embeddings.index_dir) == agent / "data"
    assert Path(s.media.dir) == agent / "data" / "media"
    assert Path(s.logging.file) == agent / "logs" / "jira.log"


def test_a_data_dir_moves_the_state_and_finds_its_config(agent_dir, tmp_path, monkeypatch):
    data = tmp_path / "Zoë Müller" / "App Data" / "Polder"
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    monkeypatch.chdir(tmp_path)
    target = data / "config" / "agents" / "jira" / LOCAL_CONFIG_NAME
    target.parent.mkdir(parents=True)
    _write(
        target.parent,
        """
        pipeline: {exports_dir: "exports"}
        storage: {database_path: "data/jira.db"}
        embeddings: {index_dir: "data"}
        media: {dir: "data/media"}
        logging: {file: "logs/jira.log"}
        research: {qa_model_path: "../../models/qa"}
        """,
    )

    assert resolve_config_path(directory=agent_dir) == target
    s = load_config()
    index = data / "index" / "jira"
    assert Path(s.pipeline.exports_dir) == index / "exports"
    assert Path(s.storage.database_path) == index / "jira.db"
    assert Path(s.embeddings.index_dir) == index
    assert Path(s.media.dir) == index / "media"
    assert Path(s.logging.file) == data / "logs" / "jira" / "jira.log"
    # An input resolves against the installed agent directory, not the data directory.
    assert Path(s.research.qa_model_path) == config_mod.agent_dir() / "../../models/qa"
