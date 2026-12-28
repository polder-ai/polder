"""Configuration loader for the Jira agent.

Loads the agent's YAML configuration into typed dataclasses. Operational parameters (paths,
model settings, thresholds, deep-link hosts) live in the configuration file, not in code.

Which file is loaded (the first match wins):

1. the path passed to :func:`load_config` (the ``--config`` option of every command);
2. the file named by the ``POLDER_JIRA_CONFIG`` environment variable;
3. with ``POLDER_DATA_DIR`` set, ``<data>/config/agents/jira/config.yaml`` (see
   :mod:`polder_sdk.paths`);
4. ``config.yaml`` in the agent directory (a local, gitignored copy of the example);
5. ``config.example.yaml`` in the agent directory, with a warning.

``${VAR}`` references are resolved with :func:`polder_sdk.env.resolve_env_refs`, so an unset
variable without a default stops the process. The active system profile is then applied with
:func:`polder_sdk.profile.apply_overlay` (component key ``jira``).

Relative paths in the file (exports, database, index and media directories, local model
files, log file) resolve against the directory that holds the configuration file, so the
server, the pipeline, and the index rebuild see the same files regardless of their working
directory.

With ``POLDER_DATA_DIR`` set, the state the agent writes moves into the data directory instead:
exports, database, index shards and media under ``<data>/index/jira`` and the log file under
``<data>/logs/jira`` (a leading ``data/`` or ``logs/`` in the configured path is dropped, so
``data/jira.db`` becomes ``<data>/index/jira/jira.db``). Relative local model files then resolve
against the agent directory of the installation. Absolute paths never move.

Usage:
    from polder_agent_jira.config import load_config
    settings = load_config()
"""

from __future__ import annotations

import functools
import logging
import os
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from polder_sdk import paths
from polder_sdk.env import resolve_env_refs
from polder_sdk.hybrid_search import HybridSearchConfig, validate_hybrid_config
from polder_sdk.locale import Catalog, load_catalog
from polder_sdk.net import require_loopback
from polder_sdk.profile import apply_overlay, project_root

logger = logging.getLogger("jira.config")

#: Package that ships the message catalogs (``locales/<language>/*.yaml``).
CATALOG_PACKAGE = "polder_agent_jira"
#: Environment variable that names the configuration file (step 2 of the load order).
ENV_CONFIG = "POLDER_JIRA_CONFIG"
#: Local configuration file in the agent directory (gitignored).
LOCAL_CONFIG_NAME = "config.yaml"
#: Example configuration shipped in the agent directory.
EXAMPLE_CONFIG_NAME = "config.example.yaml"
#: Component key of this agent in a system profile's ``components:`` block.
PROFILE_COMPONENT = "jira"
#: Language of UI strings and prompts when the configuration does not set ``language``.
DEFAULT_LANGUAGE = "en"
#: Service name used in the loopback error message.
SERVICE_NAME = "jira agent"


@dataclass
class ProjectConfig:
    key: str = ""
    name: str = ""


@dataclass
class RouteConfig:
    keywords: list[str] = field(default_factory=list)
    projects: list[str] = field(default_factory=list)


@dataclass
class KeywordRoutingConfig:
    fallback_all_projects: bool = True
    routes: list[RouteConfig] = field(default_factory=list)


@dataclass
class DeeplinkConfig:
    base_url: str = "https://issues.example.test/browse"
    # Base URL for per-attachment deep links. Jira Server serves an attachment
    # directly at {attachment_base_url}/{attachment_id}/{file_name}; the full
    # source_url is composed at QUERY time (synthesize + /search), so changing
    # this never requires a re-ingest or re-embed.
    attachment_base_url: str = "https://issues.example.test/secure/attachment"


@dataclass
class ApiConfig:
    """Jira REST API sync. Not implemented yet: ``enabled`` must stay false."""

    enabled: bool = False
    base_url: str = ""
    username: str = ""
    password: str = ""
    timeout_seconds: int = 30
    max_retries: int = 3
    request_delay_seconds: float = 0.5
    incremental: bool = True
    jql_lookback_days: int = 7


@dataclass
class StorageConfig:
    database_path: str = "data/jira.db"


@dataclass
class EmbeddingsConfig:
    model: str = "BAAI/bge-m3"
    device: str = "auto"
    max_seq_length: int = 384
    batch_size: int = 32
    chunk_max_chars: int = 2000
    chunk_overlap_chars: int = 200
    # A Mermaid diagram up to this many characters stays in one chunk, whatever chunk_max_chars
    # says, so a question about the diagram retrieves all of it (#462). A longer one is chunked
    # like other text; 0 = never keep whole. 6000 characters fits fusion's token_budget_per_source
    # (2000 tokens) with a margin. Changing it re-embeds the affected documents.
    chunk_diagram_max_chars: int = 6000
    index_dir: str = "data"
    index_prefix: str = "jira"
    embed_in_pipeline: bool = False
    # Optional shared embedding server. When set, QUERY encoding goes over
    # HTTP and the local sentence-transformers model is not loaded (about
    # 2.3 GB saved per agent process). Empty = encode locally.
    service_url: str = ""
    # Route CORPUS embedding (the FAISS rebuild) through that same server so
    # it can be GPU-offloaded. Requires service_url. Off by default: it
    # changes which engine produces the vectors that land in the shard, so it
    # is a deliberate per-machine choice. See get_corpus_embedder().
    service_for_rebuild: bool = False


@dataclass
class ResearchConfig:
    enabled: bool = True
    # Local Hugging Face transformers model directory (offline fallback).
    qa_model_path: str = "../models/local-llm-qwen3.5-4b"
    qa_device: str = "auto"
    qa_dtype: str = "auto"
    qa_backend: str = "auto"  # "auto", "transformers", "llama_cpp", "inference_server"
    qa_model_gguf_path: str = ""
    # Shared OpenAI-compatible inference server. When set, "auto" picks it over
    # the in-process transformers/llama_cpp backends, so this process does not
    # load a model of its own. Empty = off.
    qa_inference_url: str = ""
    qa_inference_timeout_s: float = 120.0
    top_k: int = 6
    max_new_tokens: int = 300
    chunk_char_limit: int = 1000
    auto_rebuild_index_after_pipeline: bool = True
    max_concurrent_research: int = 1


@dataclass
class MediaConfig:
    """Image harvesting and serving settings.

    The store itself is content-addressed (``{dir}/{sha256[:2]}/{sha256}.{ext}``) and
    gitignored; it can be rebuilt from the backup ZIPs.
    """

    enabled: bool = True
    dir: str = "data/media"
    # Harvest filters: skip icons and spacers, refuse oversized blobs.
    min_bytes: int = 5120
    max_bytes: int = 10_485_760
    # Pixels, not bytes, decide what a decode costs: a flat 10000x7000 diagram
    # compresses well under max_bytes and still expands to hundreds of MB as
    # RGB. See polder_sdk.imageguard. 0 disables the ceiling.
    max_pixels: int = 80_000_000
    min_dimensions: int = 64  # both width and height must reach this
    max_per_source: int = 4  # cap on images[] returned per chunk
    ocr_enabled: bool = True
    # Tesseract binary: an absolute path or a name looked up on PATH.
    # "" = the one in the Polder bundle, else "tesseract" on PATH.
    tesseract_path: str = ""
    # Tesseract language codes; install the traineddata for each one. Part of
    # the OCR cache fingerprint: changing them re-OCRs every image.
    ocr_languages: list[str] = field(default_factory=lambda: ["eng"])
    ocr_timeout_s: int = 60  # per-image Tesseract timeout; 0 = no limit
    # Extensions accepted on the octet-stream fallback path. Older Jira
    # versions record a pasted screenshot as application/octet-stream, so the
    # mimetype cannot select those attachments; the file name narrows the
    # candidates down and a magic-byte check on the leading bytes decides.
    # Only raster formats with a recognizable signature belong here: SVG is
    # XML text and can never pass that check.
    allowed_ext: list[str] = field(
        default_factory=lambda: ["png", "jpg", "jpeg", "gif", "webp"],
    )
    # Query-time corpus dedupe: an image referenced by more than this many
    # distinct sources is house style (logo, letterhead), not content, and is
    # dropped from the answer payload. 0 disables the filter. Applied at query
    # time on purpose, so the threshold can be retuned without a re-ingest.
    boilerplate_ref_threshold: int = 20
    # Optional VLM second pass (Ollama vision model) over attachments whose
    # Tesseract result is too short to be useful. Tesseract ALWAYS stays the
    # first pass; the VLM only runs where it failed. Default off: enabling it
    # changes full_text and therefore requires an EXTRACTION_VERSION bump.
    vlm_enabled: bool = False
    vlm_host: str = "http://localhost:11434"
    vlm_model: str = "qwen3-vl:8b"
    vlm_min_tesseract_chars: int = 32  # stripped Tesseract text shorter than this triggers the VLM
    vlm_timeout_s: int = 120  # per-image VLM request timeout


@dataclass
class SearchConfig:
    # Keyword (BM25) search next to the dense search (#478); the same keys as the other agents.
    hybrid: HybridSearchConfig = field(default_factory=HybridSearchConfig)


@dataclass
class TopicsConfig:
    # Keys of the projects the start screen of the web app may propose questions about. Everyone who
    # may search this source sees their names, so the default is none: opt in per project.
    projects: list[str] = field(default_factory=list)


@dataclass
class ServerConfig:
    # Loopback only: the agent API has no authentication of its own and is
    # reached through the API gateway. load_config() rejects anything else.
    host: str = "127.0.0.1"
    port: int = 9999


@dataclass
class LoggingConfig:
    level: str = "INFO"
    format: str = "json"
    file: str = "logs/jira.log"
    max_bytes: int = 10_485_760
    backup_count: int = 5


@dataclass
class PipelineConfig:
    name: str = "Polder Jira agent"
    run_on_startup: bool = False
    # Directory holding the Jira system backup ZIPs (``*.zip``).
    exports_dir: str = "exports"


@dataclass
class ProjectsConfig:
    known: list[ProjectConfig] = field(default_factory=list)


@dataclass
class Settings:
    # Language of UI strings and LLM prompts: selects locales/<language>/ in this package.
    language: str = DEFAULT_LANGUAGE
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    projects: ProjectsConfig = field(default_factory=ProjectsConfig)
    keyword_routing: KeywordRoutingConfig = field(default_factory=KeywordRoutingConfig)
    deeplink: DeeplinkConfig = field(default_factory=DeeplinkConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    embeddings: EmbeddingsConfig = field(default_factory=EmbeddingsConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    research: ResearchConfig = field(default_factory=ResearchConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    topics: TopicsConfig = field(default_factory=TopicsConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    # File these settings were loaded from; set by load_config(), never read from YAML.
    # Subprocesses (the index rebuild) receive it so they load the same configuration.
    source_path: str = ""


@functools.cache
def message_catalog(language: str = DEFAULT_LANGUAGE) -> Catalog:
    """The agent's message catalog (UI strings, prompts, fixed answers) for ``language``."""
    return load_catalog(CATALOG_PACKAGE, language)


def available_languages() -> list[str]:
    """Languages this package ships a message catalog for, sorted."""
    base = resources.files(CATALOG_PACKAGE).joinpath("locales")
    if not base.is_dir():
        return []
    return sorted(
        entry.name.removesuffix(".yaml")
        for entry in base.iterdir()
        if entry.is_dir() or entry.name.endswith(".yaml")
    )


def agent_dir() -> Path:
    """Directory that holds this agent's ``config.yaml`` and ``config.example.yaml``.

    In a source checkout (editable installs included) that is ``agents/jira/``, found relative
    to this module. Otherwise it is ``<project root>/agents/jira``, where the project root
    comes from :func:`polder_sdk.profile.project_root` (``POLDER_ROOT``, or the nearest
    ancestor of the working directory that has a ``profiles/`` directory).
    """
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / EXAMPLE_CONFIG_NAME).is_file():
        return checkout
    return project_root() / "agents" / "jira"


def resolve_config_path(
    explicit: str | Path | None = None, *, directory: Path | None = None
) -> Path:
    """Pick the configuration file according to the load order in the module docstring.

    Args:
        explicit: a path given by the caller; relative paths resolve against the working
            directory, like any command-line path.
        directory: the agent directory to look in for steps 3 and 4 (default: :func:`agent_dir`).

    Raises:
        FileNotFoundError: if no step yields a file. An explicit or environment path that
            does not exist is reported by :func:`load_config`.
    """
    if explicit:
        return Path(explicit)
    from_env = os.environ.get(ENV_CONFIG, "").strip()
    if from_env:
        return Path(from_env)
    in_data_dir = paths.agent_config_file(PROFILE_COMPONENT)
    if in_data_dir is not None and in_data_dir.is_file():
        return in_data_dir
    base = directory if directory is not None else agent_dir()
    local = base / LOCAL_CONFIG_NAME
    if local.is_file():
        return local
    example = base / EXAMPLE_CONFIG_NAME
    if example.is_file():
        logger.warning(
            "No %s in %s and %s is not set: using the example configuration %s. "
            "Copy it to %s and adjust it for this installation.",
            LOCAL_CONFIG_NAME,
            base,
            ENV_CONFIG,
            example,
            in_data_dir or local,
        )
        return example
    raise FileNotFoundError(
        f"No configuration found: pass --config, set {ENV_CONFIG}, or create {local} "
        f"(for example by copying {EXAMPLE_CONFIG_NAME})"
    )


def _build_dataclass(cls: Any, data: Any) -> Any:
    """Build a dataclass from a mapping, ignoring unknown keys."""
    if not isinstance(data, dict):
        return cls()
    valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    return cls(**filtered)


def _anchor(value: str, base: Path) -> str:
    """Resolve a relative path from the configuration file against ``base``."""
    if not value or value == ":memory:":
        return value
    path = Path(value)
    return value if path.is_absolute() else str(base / path)


def _validate_language(value: Any) -> str:
    """Normalize ``language`` and make sure a catalog exists for it."""
    language = str(value or DEFAULT_LANGUAGE).strip().lower()
    available = available_languages()
    if language not in available:
        raise ValueError(
            f"language {language!r} has no message catalog; available: {', '.join(available)}"
        )
    return language


def _build_topics(data: Any) -> TopicsConfig:
    """The ``topics`` section; a wrong type is refused, so a typo cannot pass for "none"."""
    topics: TopicsConfig = _build_dataclass(TopicsConfig, data)
    keys = [] if topics.projects is None else topics.projects
    # An unquoted NO is false in YAML, hence the check on the type.
    if not isinstance(keys, list) or not all(isinstance(key, str) and key for key in keys):
        raise ValueError("topics.projects must be a list of project keys")
    topics.projects = keys
    return topics


def _build_search(data: Any) -> SearchConfig:
    """The ``search`` section, with ``search.hybrid`` checked key by key."""
    section = {} if data is None else data
    hybrid = section.get("hybrid") if isinstance(section, dict) else section
    if not isinstance(section, dict) or not isinstance(hybrid, dict | None):
        raise ValueError("search.hybrid must be a section, such as {enabled: false}")
    return SearchConfig(hybrid=validate_hybrid_config(_build_dataclass(HybridSearchConfig, hybrid)))


def load_config(config_path: str | Path | None = None) -> Settings:
    """Load the configuration, resolving ``${VAR}`` references and the system profile.

    Args:
        config_path: the configuration file. When omitted, the load order in the module
            docstring applies.

    Raises:
        FileNotFoundError: the configuration file is missing.
        polder_sdk.env.UnresolvedEnvVarError: a required ``${VAR}`` is not set.
        ValueError: the file is not a mapping, ``language`` has no message catalog,
            ``topics.projects`` is not a list of keys, ``search.hybrid`` has a wrong value, or
            ``server.host`` is not a loopback address.
    """
    path = resolve_config_path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path}")
    base = path.resolve().parent

    with open(path, encoding="utf-8") as f:
        loaded = yaml.safe_load(f) or {}
    if not isinstance(loaded, dict):
        raise ValueError(f"{path}: the top level must be a mapping")

    resolved = resolve_env_refs(loaded)

    # System profile overlay, applied AFTER env resolution so a profile value is
    # never itself subject to ${VAR} substitution. Without POLDER_PROFILE this
    # returns the mapping unchanged.
    raw: dict[str, Any] = apply_overlay(resolved, PROFILE_COMPONENT) or {}

    # Writable state sits next to the config file in a checkout and under POLDER_DATA_DIR
    # otherwise; inputs then resolve against the installed agent directory (module docstring).
    state_dir = paths.agent_index_dir(PROFILE_COMPONENT)
    log_dir = paths.logs_dir(PROFILE_COMPONENT)
    inputs = base if paths.data_dir() is None else agent_dir()

    def state(value: str) -> str:
        return paths.relocate(value, checkout_base=base, target=state_dir, folder="data")

    def log(value: str) -> str:
        return paths.relocate(value, checkout_base=base, target=log_dir, folder="logs")

    projects_data = raw.get("projects") or {}
    projects = ProjectsConfig(
        known=[
            ProjectConfig(key=p.get("key", ""), name=p.get("name", ""))
            for p in projects_data.get("known") or []
        ]
    )

    routing_data = raw.get("keyword_routing") or {}
    keyword_routing = KeywordRoutingConfig(
        fallback_all_projects=routing_data.get("fallback_all_projects", True),
        routes=[
            RouteConfig(keywords=r.get("keywords", []), projects=r.get("projects", []))
            for r in routing_data.get("routes") or []
        ],
    )

    # Every path below is read by more than one entrypoint (server, pipeline,
    # rebuild subprocess) that may run with different working directories.
    # Anchoring index_dir matters most: a rebuild started from another working
    # directory would otherwise miss the existing shards, re-embed the whole
    # corpus, and write a stray data/ tree wherever the command happened to run.
    pipeline = _build_dataclass(PipelineConfig, raw.get("pipeline"))
    pipeline.exports_dir = state(pipeline.exports_dir)

    storage = _build_dataclass(StorageConfig, raw.get("storage"))
    storage.database_path = state(storage.database_path)

    embeddings = _build_dataclass(EmbeddingsConfig, raw.get("embeddings"))
    embeddings.index_dir = state(embeddings.index_dir)

    research = _build_dataclass(ResearchConfig, raw.get("research"))
    research.qa_model_path = _anchor(research.qa_model_path, inputs)
    research.qa_model_gguf_path = _anchor(research.qa_model_gguf_path, inputs)

    media = _build_dataclass(MediaConfig, raw.get("media"))
    media.dir = state(media.dir)

    logging_cfg = _build_dataclass(LoggingConfig, raw.get("logging"))
    logging_cfg.file = log(logging_cfg.file)

    server = _build_dataclass(ServerConfig, raw.get("server"))
    server.host = require_loopback(str(server.host), SERVICE_NAME)

    return Settings(
        language=_validate_language(raw.get("language")),
        pipeline=pipeline,
        projects=projects,
        keyword_routing=keyword_routing,
        deeplink=_build_dataclass(DeeplinkConfig, raw.get("deeplink")),
        api=_build_dataclass(ApiConfig, raw.get("api")),
        storage=storage,
        embeddings=embeddings,
        search=_build_search(raw.get("search")),
        research=research,
        media=media,
        server=server,
        topics=_build_topics(raw.get("topics")),
        logging=logging_cfg,
        source_path=str(path.resolve()),
    )


def resolve_media_root(media: MediaConfig, base_dir: Path | None = None) -> Path:
    """Resolve ``media.dir`` to a path.

    :func:`load_config` already anchors a relative value to the configuration directory.
    For settings built in code, absolute values are used as-is and relative ones are joined
    onto ``base_dir`` when given, otherwise they stay relative to the working directory.
    """
    path = Path(media.dir)
    if path.is_absolute() or base_dir is None:
        return path
    return Path(base_dir) / path
