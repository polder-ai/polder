"""Configuration file selection and path anchoring.

Covers the load order (explicit path, ``POLDER_FILESYSTEM_CONFIG``, local ``config.yaml``, the
shipped example with a warning), the shipped example configuration itself, and the rule that
relative paths resolve against the configuration file's directory. Without that rule an index
rebuild started from another working directory would find the database but not the shards,
re-embed the whole corpus, and write a stray data/ tree wherever the command ran.
"""

from __future__ import annotations

import logging
import textwrap
from pathlib import Path
from urllib.parse import urlparse

import pytest

from polder_agent_filesystem import config as config_mod
from polder_agent_filesystem.config import (
    ENV_CONFIG,
    EXAMPLE_CONFIG_NAME,
    LOCAL_CONFIG_NAME,
    ClassifierConfig,
    ParsersConfig,
    load_config,
    resolve_config_path,
)

_AGENT_ROOT = Path(__file__).resolve().parents[1]
_EXAMPLE = _AGENT_ROOT / EXAMPLE_CONFIG_NAME
_API_KEY_ENV = "POLDER_FILESYSTEM_API_KEY"
_ROOT_ENV = "POLDER_FILESYSTEM_ROOT"
_REPO_ROOT = _AGENT_ROOT.parents[1]


def _write_minimal_config(directory: Path, index_dir: str) -> Path:
    config = directory / "config.yaml"
    config.write_text(
        textwrap.dedent(f"""
            embeddings:
              index_dir: "{index_dir}"
        """),
        encoding="utf-8",
    )
    return config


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
    config = tmp_path / "config.yaml"
    config.write_text(
        textwrap.dedent("""
            sources:
              roots:
                - key: "docs"
                  path: "./share/docs"
            storage:
              database_path: "data/filesystem.db"
            media:
              dir: "data/media"
            potential_domains:
              log_file: "logs/potential-domains.log"
              summary_file: "logs/potential-domains.csv"
            logging:
              file: "logs/filesystem.log"
            parsers:
              libreoffice_path: "soffice"
        """),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path.parent)
    settings = load_config(config)
    base = tmp_path.resolve()

    assert Path(settings.sources.roots[0].path) == base / "share" / "docs"
    assert Path(settings.storage.database_path) == base / "data" / "filesystem.db"
    assert Path(settings.media.dir) == base / "data" / "media"
    assert Path(settings.potential_domains.log_file) == base / "logs" / "potential-domains.log"
    assert Path(settings.potential_domains.summary_file) == base / "logs" / "potential-domains.csv"
    assert Path(settings.logging.file) == base / "logs" / "filesystem.log"
    # A bare executable name stays a PATH lookup.
    assert settings.parsers.libreoffice_path == "soffice"
    assert settings.source_path == str(config.resolve())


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
    with caplog.at_level(logging.WARNING, logger="filesystem.config"):
        assert resolve_config_path(directory=agent_dir) == agent_dir / LOCAL_CONFIG_NAME
    assert not caplog.records


def test_the_example_is_the_last_resort_and_warns(agent_dir, caplog):
    (agent_dir / LOCAL_CONFIG_NAME).unlink()
    with caplog.at_level(logging.WARNING, logger="filesystem.config"):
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


# --- The shipped example ---------------------------------------------------------


@pytest.fixture
def example_settings(monkeypatch, tmp_path):
    """The shipped example, loaded from an unrelated working directory."""
    monkeypatch.setenv(_API_KEY_ENV, "test-key-not-a-secret")
    monkeypatch.chdir(tmp_path)
    return load_config(_EXAMPLE)


def test_the_example_config_loads(example_settings):
    s = example_settings
    assert s.language == "en"
    assert s.server.api_key == "test-key-not-a-secret"
    keys = s.domains.keys()
    assert s.domains.fallback_domain in keys
    assert len(keys) >= 6
    assert all(key == key.upper() for key in keys)
    assert s.parsers.enabled_extensions()
    assert s.source_path == str(_EXAMPLE.resolve())


def test_the_example_names_the_parse_limits_and_the_classifier_retries_at_their_defaults(
    example_settings,
):
    """#383: the keys are in the example, and the example does not change the defaults."""
    text = _EXAMPLE.read_text(encoding="utf-8")
    for key in ("file_timeout_s", "file_memory_limit_mb", "max_failed_classifications"):
        assert f"\n  {key}: " in text
    s = example_settings
    assert s.parsers.file_timeout_s == ParsersConfig.file_timeout_s
    assert s.parsers.file_memory_limit_mb == ParsersConfig.file_memory_limit_mb
    assert s.classifier.max_failed_classifications == ClassifierConfig.max_failed_classifications


def test_the_example_resolves_its_data_inside_the_agent(example_settings):
    s = example_settings
    agent = _AGENT_ROOT.resolve()
    assert Path(s.embeddings.index_dir) == agent / "data"
    assert Path(s.storage.database_path) == agent / "data" / "filesystem.db"
    assert Path(s.media.dir).is_relative_to(agent)


def test_the_example_root_is_the_sample_corpus_from_any_working_directory(
    example_settings, monkeypatch
):
    """The default root resolves to examples/corpus however the agent is started."""
    monkeypatch.delenv(_ROOT_ENV, raising=False)
    corpus = _REPO_ROOT / "examples" / "corpus"
    roots = example_settings.sources.roots
    assert [r.key for r in roots] == ["corpus"]
    assert Path(roots[0].path) == corpus
    assert ".." not in Path(roots[0].path).parts
    assert corpus.is_dir()
    # The same result from the repository root, as the rebuild CLI is run there.
    monkeypatch.chdir(_REPO_ROOT)
    assert Path(load_config(_EXAMPLE).sources.roots[0].path) == corpus


def test_one_environment_variable_redirects_the_example_root(monkeypatch, tmp_path):
    mine = tmp_path / "my docs"
    mine.mkdir()
    monkeypatch.setenv(_ROOT_ENV, str(mine))
    monkeypatch.chdir(tmp_path)
    roots = load_config(_EXAMPLE).sources.roots
    assert [Path(r.path) for r in roots] == [mine]


def test_a_relative_root_from_the_environment_resolves_against_the_config_directory(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(_ROOT_ENV, "docs")
    monkeypatch.chdir(tmp_path)
    assert Path(load_config(_EXAMPLE).sources.roots[0].path) == _AGENT_ROOT.resolve() / "docs"


def test_a_root_that_climbs_out_of_the_config_directory_is_normalized(tmp_path):
    config = tmp_path / "agent" / "config.yaml"
    config.parent.mkdir()
    config.write_text(
        textwrap.dedent("""
            sources:
              roots:
                - key: "up"
                  path: "../../shared/./docs"
        """),
        encoding="utf-8",
    )
    path = load_config(config).sources.roots[0].path
    assert Path(path) == tmp_path.resolve().parent / "shared" / "docs"
    assert ".." not in Path(path).parts


def test_the_example_enables_plain_text_and_markdown(example_settings):
    enabled = example_settings.parsers.enabled_extensions()
    assert {"txt", "md"} <= set(enabled)


def test_the_example_binds_and_talks_to_loopback_only(example_settings):
    s = example_settings
    assert s.server.host == "127.0.0.1"
    urls = [
        s.classifier.ollama_host,
        s.parsers.ocr.vlm_host,
        s.embeddings.service_url,
        s.research.qa_inference_url,
    ]
    assert {urlparse(url).hostname for url in urls if url} == {"127.0.0.1"}


def test_the_example_starts_without_an_api_key(monkeypatch, tmp_path):
    """No key is a valid quickstart setup: the admin endpoints are then disabled, not open."""
    monkeypatch.delenv(_API_KEY_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    assert load_config(_EXAMPLE).server.api_key == ""


def test_the_shipped_domains_example_matches_the_schema():
    import yaml

    data = yaml.safe_load((_AGENT_ROOT / "domains.example.yaml").read_text(encoding="utf-8"))
    assert set(data) == {"known"}
    assert 6 <= len(data["known"]) <= 10
    for domain in data["known"]:
        # ``names`` is optional; test_topics.py checks which domains have it.
        assert set(domain) - {"names"} == {"key", "name", "keywords", "path_hints"}
        assert all(isinstance(term, str) for term in domain["keywords"] + domain["path_hints"])


# --- Per-user data directory (POLDER_DATA_DIR) -----------------------------------------------

#: Spaces and non-ASCII characters, like the AppData folder of a Windows user "Zoë Müller".
_AWKWARD = Path("Zoë Müller") / "App Data" / "Polder"


def test_checkout_mode_keeps_every_example_path_inside_the_agent(example_settings):
    """Pins today's layout: without POLDER_DATA_DIR nothing moves (docs/what-lives-where.md)."""
    s = example_settings
    agent = _AGENT_ROOT.resolve()
    assert Path(s.embeddings.index_dir) == agent / "data"
    assert Path(s.storage.database_path) == agent / "data" / "filesystem.db"
    assert Path(s.media.dir) == agent / "data" / "media"
    assert Path(s.projects.dir) == agent / "data" / "projects"
    assert Path(s.logging.file) == agent / "logs" / "filesystem.log"
    assert Path(s.potential_domains.log_file) == agent / "logs" / "potential-domains.log"
    assert Path(s.potential_domains.summary_file) == agent / "logs" / "potential-domains.csv"


@pytest.fixture
def data_dir(tmp_path, monkeypatch) -> Path:
    data = tmp_path / _AWKWARD
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    monkeypatch.setenv(_API_KEY_ENV, "test-key-not-a-secret")
    monkeypatch.delenv(_ROOT_ENV, raising=False)
    monkeypatch.chdir(tmp_path)
    return data


def _assert_state_in_data_dir(s, data: Path) -> None:
    index = data / "index" / "filesystem"
    logs = data / "logs" / "filesystem"
    assert Path(s.embeddings.index_dir) == index
    assert Path(s.storage.database_path) == index / "filesystem.db"
    assert Path(s.media.dir) == index / "media"
    assert Path(s.projects.dir) == index / "projects"
    assert Path(s.logging.file) == logs / "filesystem.log"
    assert Path(s.potential_domains.log_file) == logs / "potential-domains.log"
    assert Path(s.potential_domains.summary_file) == logs / "potential-domains.csv"


def test_a_data_dir_moves_the_state_and_keeps_the_inputs(data_dir):
    s = load_config(_EXAMPLE)
    _assert_state_in_data_dir(s, data_dir)
    # Inputs still come from the installation: the sample corpus and the shipped taxonomy.
    assert Path(s.sources.roots[0].path) == _REPO_ROOT / "examples" / "corpus"
    assert len(s.domains.keys()) >= 6


def test_the_config_setup_writes_into_the_data_dir_is_found_and_works(data_dir, agent_dir):
    target = data_dir / "config" / "agents" / "filesystem" / LOCAL_CONFIG_NAME
    target.parent.mkdir(parents=True)
    target.write_bytes(_EXAMPLE.read_bytes())

    # It comes before the checkout's own config.yaml ...
    assert resolve_config_path(directory=agent_dir) == target
    s = load_config()
    assert s.source_path == str(target.resolve())
    # ... and its relative inputs still resolve against the installed agent directory.
    assert Path(s.sources.roots[0].path) == _REPO_ROOT / "examples" / "corpus"
    assert len(s.domains.keys()) >= 6
    _assert_state_in_data_dir(s, data_dir)


def test_the_environment_variable_still_wins_over_the_data_dir_config(
    data_dir, agent_dir, tmp_path, monkeypatch
):
    target = data_dir / "config" / "agents" / "filesystem" / LOCAL_CONFIG_NAME
    target.parent.mkdir(parents=True)
    target.write_text("language: en\n", encoding="utf-8")
    from_env = tmp_path / "from-env.yaml"
    monkeypatch.setenv(ENV_CONFIG, str(from_env))
    assert resolve_config_path(directory=agent_dir) == from_env


def test_absolute_state_paths_never_move(data_dir, tmp_path):
    absolute = tmp_path / "elsewhere" / "shards"
    config = _write_minimal_config(tmp_path, absolute.as_posix())
    assert Path(load_config(config).embeddings.index_dir) == absolute
