"""Configuration loader for the Confluence agent.

Loads the agent's YAML configuration into typed dataclasses. Operational parameters (spaces,
keyword routes, model settings, thresholds, paths) live in the configuration file, not in code.

Which file is loaded (the first match wins):

1. the path passed to :func:`load_config` (the ``--config`` option of every command);
2. the file named by the ``POLDER_CONFLUENCE_CONFIG`` environment variable;
3. with ``POLDER_DATA_DIR`` set, ``<data>/config/agents/confluence/config.yaml`` (see
   :mod:`polder_sdk.paths`);
4. ``config.yaml`` in the agent directory (a local, gitignored copy of the example);
5. ``config.example.yaml`` in the agent directory, with a warning.

``${VAR}`` references are resolved with :func:`polder_sdk.env.resolve_env_refs`, so an unset
variable without a default stops the process. The active system profile is then applied with
:func:`polder_sdk.profile.apply_overlay` under the component key ``confluence``.

Relative paths in the file (exports, database, index and media directories, the GGUF model, the
log file) resolve against the directory that holds the configuration file, so the server, the
pipeline, and the index rebuild see the same files regardless of their working directory.

``research.qa_model_path`` is the one exception: it is kept as written, because answers report
it as the model name, and it is resolved against the same directory when the model is loaded.

With ``POLDER_DATA_DIR`` set, the state the agent writes moves into the data directory instead:
exports, database, index shards and media under ``<data>/index/confluence`` and the log file
under ``<data>/logs/confluence`` (a leading ``data/`` or ``logs/`` in the configured path is
dropped, so ``data/confluence.db`` becomes ``<data>/index/confluence/confluence.db``). A relative
GGUF model path then resolves against the agent directory of the installation. Absolute paths
never move.

Usage:
    from polder_agent_confluence.config import load_config
    settings = load_config()
"""

from __future__ import annotations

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

logger = logging.getLogger("confluence.config")

#: Package that ships the message catalogs (``locales/<language>/*.yaml``).
CATALOG_PACKAGE = "polder_agent_confluence"
#: Environment variable that names the configuration file (step 2 of the load order).
ENV_CONFIG = "POLDER_CONFLUENCE_CONFIG"
#: Local configuration file in the agent directory (gitignored).
LOCAL_CONFIG_NAME = "config.yaml"
#: Example configuration shipped in the agent directory.
EXAMPLE_CONFIG_NAME = "config.example.yaml"
#: Component key of this agent in a system profile's ``components:`` block.
PROFILE_COMPONENT = "confluence"
#: Language of UI strings, prompts, and fixed answers when the configuration does not set one.
DEFAULT_LANGUAGE = "en"
#: Service name used in the loopback error message.
SERVICE_NAME = "confluence agent"


@dataclass
class SpaceConfig:
    key: str = ""
    name: str = ""


@dataclass
class RouteConfig:
    keywords: list[str] = field(default_factory=list)
    spaces: list[str] = field(default_factory=list)


@dataclass
class KeywordRoutingConfig:
    fallback_all_spaces: bool = True
    routes: list[RouteConfig] = field(default_factory=list)


@dataclass
class ApiConfig:
    enabled: bool = False
    base_url: str = ""
    username: str = ""
    token: str = ""
    timeout_seconds: int = 30
    max_retries: int = 3
    request_delay_seconds: float = 0.5
    incremental: bool = True
    # A sync that would remove more of the pages it stored in a space than this share, and more than
    # this number, removes none and reports the space as failed.
    max_removed_share: float = 0.25
    max_removed_pages: int = 10


@dataclass
class StorageConfig:
    database_path: str = "data/confluence.db"


@dataclass
class EmbeddingsConfig:
    model: str = "BAAI/bge-m3"
    device: str = "auto"
    max_seq_length: int = 384
    batch_size: int = 32
    chunk_max_chars: int = 2000
    chunk_overlap_chars: int = 200
    # Merge consecutive short paragraphs up to this many characters (0 = off). See
    # polder_sdk.chunking.pack_chunks; changing it re-embeds the affected documents.
    chunk_pack_chars: int = 0
    # A Mermaid diagram up to this many characters stays in one chunk, whatever chunk_max_chars
    # says, so a question about the diagram retrieves all of it (#462). A longer one is chunked
    # like other text; 0 = never keep whole. 6000 characters fits fusion's token_budget_per_source
    # (2000 tokens) with a margin. Changing it re-embeds the affected documents.
    chunk_diagram_max_chars: int = 6000
    # Put the headings above a chunk in its header, under the page title (#462), so a question
    # finds a passage by a word that only its heading has. See polder_sdk.structure_chunks;
    # changing it re-embeds the chunks of every page with headings.
    chunk_context: bool = True
    index_dir: str = "data"
    index_prefix: str = "confluence"
    embed_in_pipeline: bool = False
    # Optional shared embedding server. When set, QUERY encoding goes over HTTP
    # and the local sentence-transformers model is not loaded (saves a few GB
    # per agent process). Empty = encode locally.
    service_url: str = ""
    # Route CORPUS embedding (the FAISS rebuild) through that same server so it
    # can be GPU-offloaded. Requires service_url. Off by default: it changes
    # which engine produces the vectors stored in the shard, so it is a
    # deliberate per-machine choice. See rag.embedder.get_corpus_embedder().
    service_for_rebuild: bool = False


@dataclass
class ResearchConfig:
    enabled: bool = True
    # In-process fallback models, used only when no inference server is configured.
    # Relative paths resolve against the configuration file's directory.
    qa_model_path: str = "../../models/local-llm-qwen3.5-4b"
    qa_device: str = "auto"
    qa_dtype: str = "auto"
    qa_backend: str = "auto"  # "auto", "transformers", "llama_cpp", "inference_server"
    qa_model_gguf_path: str = ""
    # Shared OpenAI-compatible inference server. When set, "auto" prefers this
    # backend over transformers/llama_cpp, so the agent process does not map a
    # model of its own. The agent talks to it through
    # polder_sdk.inference_client.InferenceClient. Empty = off.
    qa_inference_url: str = ""  # for example "http://127.0.0.1:8005"
    qa_inference_timeout_s: float = 120.0
    top_k: int = 6
    max_new_tokens: int = 300
    chunk_char_limit: int = 1000
    auto_rebuild_index_after_pipeline: bool = True
    max_concurrent_research: int = 1


@dataclass
class LoggingConfig:
    level: str = "INFO"
    format: str = "json"
    file: str = "logs/confluence.log"
    max_bytes: int = 10_485_760
    backup_count: int = 5


@dataclass
class PipelineConfig:
    name: str = "Polder Confluence agent"  # title of the web UI and the OpenAPI docs
    run_on_startup: bool = False
    # Directory with the space exports (ZIP files or a snapshot with manifest.json).
    # Relative paths resolve against the configuration file's directory; the
    # pipeline's --exports-dir option overrides it.
    exports_dir: str = "exports"


@dataclass
class SpacesConfig:
    known: list[SpaceConfig] = field(default_factory=list)


@dataclass
class LooseFilesConfig:
    """Standalone document files (PDF/DOCX/...) directly in the exports directory, outside a ZIP.

    For spaces that cannot be exported as ZIP/XML, for example because the
    Confluence space export fails for that particular space.
    """

    enabled: bool = False
    space_key: str = ""
    space_name: str = ""


@dataclass
class DeeplinkConfig:
    """Base URL used to build clickable Confluence page links at query time.

    Links are constructed on the fly (never stored in the FAISS shards), so a
    changed base URL takes effect without a re-ingest. Empty = no links are
    built for pages whose export carried no URL of its own.
    """

    base_url: str = ""


@dataclass
class MediaConfig:
    """Harvest filters and storage location for page images (contract C2).

    ``dir`` resolves against the configuration file's directory when it is not
    absolute. ``max_per_source`` caps how many images a single chunk reports
    back in the API payload; the store itself keeps everything it harvested.

    ``boilerplate_ref_threshold`` is applied at QUERY time (C2), never during
    ingest, so it can be retuned without re-ingesting a single page.
    """

    dir: str = "data/media"
    min_bytes: int = 5120
    max_bytes: int = 10_485_760
    # Pixels, not bytes, decide what a decode costs: a flat 10000x7000 diagram
    # compresses well under max_bytes and still expands to hundreds of MB as
    # RGB. See polder_sdk.imageguard. 0 disables the ceiling.
    max_pixels: int = 80_000_000
    min_dimensions: int = 64
    allowed_ext: list[str] = field(
        default_factory=lambda: ["png", "jpg", "jpeg", "gif", "webp", "svg"]
    )
    max_per_source: int = 4
    # Hide images referenced by more than this many distinct sources: an image
    # on dozens of pages is house style (logo, letterhead), not content.
    # 0 disables the filter.
    boilerplate_ref_threshold: int = 20
    # Only sources scoring at least this fraction of the best hit carry their
    # images (contract C5). Otherwise every source in the payload brings its
    # screenshots along, so a weak fifth hit about a different subject ships
    # pictures next to the answer, and a wrong screenshot misleads more than
    # no screenshot. 0 disables the floor.
    min_score_ratio_for_images: float = 0.0


@dataclass
class OcrConfig:
    """The Tesseract program, its languages, and the optional VLM second pass (hybrid OCR).

    The page-segmentation mode is a constant in ``processor/content_extractor.py``.
    ``languages`` is part of the OCR cache fingerprint: changing it re-OCRs every
    image on the next run, and changes full_text. With ``vlm_enabled`` False (the
    default) the VLM pass stays out of the behavior and out of the fingerprint.
    """

    # Tesseract binary: an absolute path or a name looked up on PATH.
    # "" = the one in the Polder bundle, else "tesseract" on PATH.
    tesseract_path: str = ""
    # Tesseract language codes; install the traineddata for each one.
    languages: list[str] = field(default_factory=lambda: ["eng"])
    timeout_s: int = 60  # per-image Tesseract timeout; 0 = no limit
    vlm_enabled: bool = False
    vlm_host: str = "http://localhost:11434"
    vlm_model: str = "qwen3-vl:8b"
    vlm_min_tesseract_chars: int = 32  # stripped Tesseract text shorter than this triggers the VLM
    vlm_timeout_s: int = 120  # per-image VLM request timeout
    # Language of the short image description the VLM appends after the verbatim
    # transcription (the transcription itself is never translated). Changing it
    # changes full_text for VLM-processed images.
    vlm_description_language: str = "English"


@dataclass
class BoostConfig:
    """Weights of the document-context bonus at search time.

    The defaults are deliberately conservative: a few hundredths per matching
    label, less for an ancestor page, and a cap well below a typical score gap,
    so context can lift a page by a few ranks but never outvote a clearly better
    content match. Tune them on your own corpus with a small evaluation set. A
    heavier ancestor weight tends to hurt, because sibling pages under the same
    parent rise by the same amount. All zeros disable the bonus.
    """

    label: float = 0.08
    ancestor: float = 0.02
    kind: float = 0.02
    cap: float = 0.15


@dataclass
class RetrievalConfig:
    """Search behavior after the vector search."""

    # The bonus must work on a wider field than the final top-k: cut off first,
    # and the page the bonus was meant to rescue is already gone.
    candidate_factor: int = 5
    boost: BoostConfig = field(default_factory=BoostConfig)


@dataclass
class SearchConfig:
    # Keyword (BM25) search next to the dense search (#478); the same keys as the other agents.
    hybrid: HybridSearchConfig = field(default_factory=HybridSearchConfig)


@dataclass
class TopicsConfig:
    # Keys of the spaces the start screen of the web app may propose questions about. Everyone who
    # may search this source sees their names, so the default is none: opt in per space.
    spaces: list[str] = field(default_factory=list)


@dataclass
class ServerConfig:
    # Loopback only: the agent has no authentication of its own and is reached
    # through the API gateway. load_config() rejects any other address.
    host: str = "127.0.0.1"
    port: int = 8888


@dataclass
class Settings:
    # Language of UI strings, prompts, and fixed answers: selects locales/<language>/.
    language: str = DEFAULT_LANGUAGE
    pipeline: PipelineConfig = field(default_factory=PipelineConfig)
    spaces: SpacesConfig = field(default_factory=SpacesConfig)
    loose_files: LooseFilesConfig = field(default_factory=LooseFilesConfig)
    keyword_routing: KeywordRoutingConfig = field(default_factory=KeywordRoutingConfig)
    api: ApiConfig = field(default_factory=ApiConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    embeddings: EmbeddingsConfig = field(default_factory=EmbeddingsConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    research: ResearchConfig = field(default_factory=ResearchConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    deeplink: DeeplinkConfig = field(default_factory=DeeplinkConfig)
    media: MediaConfig = field(default_factory=MediaConfig)
    ocr: OcrConfig = field(default_factory=OcrConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    topics: TopicsConfig = field(default_factory=TopicsConfig)
    # File these settings were loaded from; set by load_config(), never read from YAML.
    # Subprocesses (the index rebuild) receive it so they load the same configuration.
    source_path: str = ""

    @property
    def base_dir(self) -> Path:
        """Directory that relative paths of this configuration resolve against.

        The configuration file's directory, or the working directory for settings that were
        built in code rather than loaded from a file.
        """
        return Path(self.source_path).parent if self.source_path else Path.cwd()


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

    In a source checkout (editable installs included) that is ``agents/confluence/``, found
    relative to this module. Otherwise it is ``<project root>/agents/confluence``, where the
    project root comes from :func:`polder_sdk.profile.project_root` (``POLDER_ROOT``, or the
    nearest ancestor of the working directory that has a ``profiles/`` directory).
    """
    checkout = Path(__file__).resolve().parents[2]
    if (checkout / EXAMPLE_CONFIG_NAME).is_file():
        return checkout
    return project_root() / "agents" / "confluence"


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


def _build_dataclass(cls: Any, data: dict[str, Any] | None) -> Any:
    """Build a dataclass from a dict, ignoring unknown keys."""
    if data is None:
        return cls()
    valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
    filtered = {k: v for k, v in data.items() if k in valid_fields}
    return cls(**filtered)


def _build_retrieval(data: dict[str, Any] | None) -> RetrievalConfig:
    """Build RetrievalConfig, including its nested boost weights."""
    cfg: RetrievalConfig = _build_dataclass(RetrievalConfig, data)
    if data:
        cfg.boost = _build_dataclass(BoostConfig, data.get("boost"))
    return cfg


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
    keys = [] if topics.spaces is None else topics.spaces
    # An unquoted NO is false in YAML, hence the check on the type.
    if not isinstance(keys, list) or not all(isinstance(key, str) and key for key in keys):
        raise ValueError("topics.spaces must be a list of space keys")
    topics.spaces = keys
    return topics


def _build_embeddings(data: Any) -> EmbeddingsConfig:
    """Validate ``embeddings``: ``chunk_context`` is true or false."""
    embeddings: EmbeddingsConfig = _build_dataclass(EmbeddingsConfig, data)
    if not isinstance(embeddings.chunk_context, bool):
        raise ValueError("embeddings.chunk_context must be true or false")
    return embeddings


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
            ``topics.spaces`` is not a list of keys, ``search.hybrid`` has a wrong value, or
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

    spaces_data = raw.get("spaces", {}) or {}
    spaces = SpacesConfig(
        known=[
            SpaceConfig(key=s.get("key", ""), name=s.get("name", ""))
            for s in spaces_data.get("known", []) or []
        ]
    )

    routing_data = raw.get("keyword_routing", {}) or {}
    keyword_routing = KeywordRoutingConfig(
        fallback_all_spaces=routing_data.get("fallback_all_spaces", True),
        routes=[
            RouteConfig(keywords=r.get("keywords", []), spaces=r.get("spaces", []))
            for r in routing_data.get("routes", []) or []
        ],
    )

    pipeline = _build_dataclass(PipelineConfig, raw.get("pipeline"))
    pipeline.exports_dir = state(pipeline.exports_dir)

    storage = _build_dataclass(StorageConfig, raw.get("storage"))
    storage.database_path = state(storage.database_path)

    # Anchoring index_dir matters most: a rebuild started from another working
    # directory would otherwise miss the existing shards, re-embed the whole
    # corpus, and write a stray data/ tree wherever the command happened to run.
    embeddings = _build_embeddings(raw.get("embeddings"))
    embeddings.index_dir = state(embeddings.index_dir)

    # The media store is written by the pipeline and read by the server: two
    # entrypoints that may run with different working directories.
    media = _build_dataclass(MediaConfig, raw.get("media"))
    media.dir = state(media.dir)

    research = _build_dataclass(ResearchConfig, raw.get("research"))
    research.qa_model_gguf_path = _anchor(research.qa_model_gguf_path, inputs)

    logging_cfg = _build_dataclass(LoggingConfig, raw.get("logging"))
    logging_cfg.file = log(logging_cfg.file)

    server = _build_dataclass(ServerConfig, raw.get("server"))
    require_loopback(str(server.host), SERVICE_NAME)

    return Settings(
        language=_validate_language(raw.get("language")),
        pipeline=pipeline,
        spaces=spaces,
        loose_files=_build_dataclass(LooseFilesConfig, raw.get("loose_files")),
        keyword_routing=keyword_routing,
        api=_build_dataclass(ApiConfig, raw.get("api")),
        storage=storage,
        embeddings=embeddings,
        retrieval=_build_retrieval(raw.get("retrieval")),
        search=_build_search(raw.get("search")),
        research=research,
        logging=logging_cfg,
        deeplink=_build_dataclass(DeeplinkConfig, raw.get("deeplink")),
        media=media,
        ocr=_build_dataclass(OcrConfig, raw.get("ocr")),
        server=server,
        topics=_build_topics(raw.get("topics")),
        source_path=str(path.resolve()),
    )
