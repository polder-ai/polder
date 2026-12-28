"""Embedding module using BAAI/bge-m3 for the Confluence agent.

Module-level cache for the SentenceTransformer instance: all IndexManager
shards (HR, IT, FIN, ...) share one model load. Otherwise the index rebuild
would load ~2GB of bge-m3 weights N times, which does not fit in RAM.

Hardware detection via polder_sdk.device.
Environment overrides:
  POLDER_CONFLUENCE_EMBED_DEVICE     — device override (mps / cuda / cpu)
  POLDER_CONFLUENCE_EMBED_BATCH_SIZE — batch size override
"""

import contextlib
import logging
import os
import sys
import threading
from collections.abc import Callable
from typing import Any

import numpy as np

from polder_agent_confluence.config import EmbeddingsConfig

logger = logging.getLogger("confluence.rag.embedder")

# sys.platform, not platform.system(): the latter routes through WMI on
# Windows (Python 3.12+) and hangs indefinitely when Winmgmt is wedged.
IS_MACOS = sys.platform == "darwin"

#: Environment variable that overrides the embedding device.
ENV_EMBED_DEVICE = "POLDER_CONFLUENCE_EMBED_DEVICE"
#: Environment variable that overrides the embedding batch size.
ENV_EMBED_BATCH_SIZE = "POLDER_CONFLUENCE_EMBED_BATCH_SIZE"

# Env vars BEFORE torch/sentence_transformers imports (fork-safety on macOS)
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
os.environ.setdefault("LOKY_MAX_CPU_COUNT", "1")

if IS_MACOS:
    os.environ.setdefault("OBJC_DISABLE_INITIALIZE_FORK_SAFETY", "YES")
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
else:
    _THREADS = str(min(os.cpu_count() or 4, 10))
    os.environ.setdefault("OMP_NUM_THREADS", _THREADS)
    os.environ.setdefault("MKL_NUM_THREADS", _THREADS)


def _detect_device(configured: str) -> str:
    """Resolve the device through the canonical polder_sdk.device implementation."""
    if configured not in ("auto", "cpu"):
        return configured

    if override := os.environ.get(ENV_EMBED_DEVICE):
        return override

    try:
        from polder_sdk.device import detect_device

        return detect_device(configured=configured, env_var=ENV_EMBED_DEVICE)
    except ImportError:
        pass

    # Fallback when polder_sdk.device is unavailable
    try:
        import torch

        if IS_MACOS and torch.backends.mps.is_available():
            return "mps"
        if not IS_MACOS and torch.cuda.is_available():
            return "cuda"
    except ImportError:
        pass
    return "cpu"


def _safe_batch_size(config: EmbeddingsConfig, device: str) -> int:
    """Pick a safe batch size for the device and platform."""
    if override := os.environ.get(ENV_EMBED_BATCH_SIZE):
        return int(override)
    if device == "mps":
        return min(config.batch_size, 16)
    return config.batch_size


# --- Shared model cache (per process) ---
_shared_models: dict[tuple[str, str, int], tuple[Any, str]] = {}
_shared_lock = threading.Lock()


def _get_shared_model(config: EmbeddingsConfig) -> tuple[Any, str]:
    """Lazy load + cache the SentenceTransformer. Thread-safe."""
    resolved_device = _detect_device(config.device)
    key = (config.model, resolved_device, config.max_seq_length)
    cached = _shared_models.get(key)
    if cached is not None:
        return cached

    with _shared_lock:
        cached = _shared_models.get(key)
        if cached is not None:
            return cached

        import torch
        from sentence_transformers import SentenceTransformer

        if resolved_device == "cpu":
            if IS_MACOS:
                # Fork-safety: keep torch single-threaded on macOS.
                torch.set_num_threads(1)
            else:
                # Match the intra-op pool to the OMP value from the module
                # header (or the rebuild command's env block). An explicit
                # call is required: an unconditional set_num_threads(1) here
                # would override the env setting and throttle bge-m3 to one
                # core on a many-core machine (the filesystem agent follows the
                # same policy). On a missing or invalid value, keep the torch
                # default: one thread per physical core.
                with contextlib.suppress(KeyError, ValueError):
                    torch.set_num_threads(int(os.environ["OMP_NUM_THREADS"]))

        logger.info("Loading embedding model: %s (device=%s)", config.model, resolved_device)
        model = SentenceTransformer(config.model, device=resolved_device)
        model.max_seq_length = config.max_seq_length
        logger.info(
            "Embedding model loaded (max_seq_length=%d, device=%s, threads=%s) "
            "— cached as shared singleton",
            config.max_seq_length,
            resolved_device,
            torch.get_num_threads() if resolved_device == "cpu" else "n/a",
        )
        entry = (model, resolved_device)
        _shared_models[key] = entry
        return entry


class Embedder:
    """Lazy-loaded sentence transformer for embedding Confluence text.

    Shares the model instance with every other Embedder() that uses the same
    (model, device, max_seq_length), as the per-space shards do.
    """

    def __init__(self, config: EmbeddingsConfig):
        self.config = config

    @property
    def _model_and_device(self) -> tuple[Any, str]:
        return _get_shared_model(self.config)

    @property
    def model(self) -> Any:
        return self._model_and_device[0]

    @property
    def _resolved_device(self) -> str:
        return self._model_and_device[1]

    def embed(self, texts: list[str], show_progress_bar: bool | None = None) -> np.ndarray:
        """Embed a list of texts into normalized vectors.

        ``show_progress_bar=None`` shows a bar for more than 10 texts; a caller that reports
        its own progress (the index rebuild) passes False.
        """
        model, device = self._model_and_device
        batch_size = _safe_batch_size(self.config, device)

        emb = model.encode(
            texts,
            normalize_embeddings=True,
            batch_size=batch_size,
            show_progress_bar=len(texts) > 10 if show_progress_bar is None else show_progress_bar,
            convert_to_numpy=True,
        )
        return np.asarray(emb, dtype="float32")

    @property
    def dimension(self) -> int:
        # sentence-transformers 6 renamed the method; keep both for older installs.
        dimension = getattr(self.model, "get_embedding_dimension", None)
        if dimension is None:
            dimension = self.model.get_sentence_embedding_dimension
        return int(dimension())


# --- Optional shared embedding server (query + optionally corpus over HTTP) --
# When `embeddings.service_url` points at a shared llama.cpp embedding server,
# query encoding goes over HTTP and the ~2.3GB local sentence-transformers
# model is never loaded in this process. The decision is made ONCE at first
# use and is sticky for the process lifetime: an unhealthy service or a failed
# call logs a single WARNING and permanently selects the local fallback (no
# flapping).
#
# The corpus path (the index rebuild -> IndexManager) can take the same route,
# but only when `embeddings.service_for_rebuild` is explicitly turned on: it
# changes which engine produces the vectors that end up in the shard, so it is
# opt-in per machine. See get_corpus_embedder().

_service_lock = threading.Lock()
_service_clients: dict[str, Any] = {}
_service_disabled: set[str] = set()
# Tokenizers used to cut corpus text exactly where the local model would,
# keyed by model name; models whose tokenizer failed to load are remembered
# so a rebuild does not retry the same import per shard.
_corpus_tokenizers: dict[str, Any] = {}
_corpus_tokenizer_failed: set[str] = set()
_corpus_engine_logged = False


def _load_service_client_cls() -> Any:
    """Import polder_sdk.embedding_client.EmbeddingClient lazily."""
    from polder_sdk.embedding_client import EmbeddingClient

    return EmbeddingClient


def _load_token_truncator_cls() -> Any:
    """Import polder_sdk.embedding_client.TokenWindowTruncator lazily."""
    from polder_sdk.embedding_client import TokenWindowTruncator

    return TokenWindowTruncator


def _load_corpus_tokenizer(config: EmbeddingsConfig) -> Any:
    """Load and cache the model's own tokenizer (no model weights).

    Only the tokenizer is materialized — a few MB of sentencepiece, not the
    ~2.3GB of bge-m3 weights — so this stays cheap even in a server process.
    Unit tests replace this function with a fake tokenizer.
    """
    cached = _corpus_tokenizers.get(config.model)
    if cached is not None:
        return cached
    from transformers import AutoTokenizer

    tokenizer = AutoTokenizer.from_pretrained(config.model)
    _corpus_tokenizers[config.model] = tokenizer
    return tokenizer


def _char_window(config: EmbeddingsConfig) -> Callable[[str], str]:
    """Query-path truncation: clip at roughly `max_seq_length` tokens.

    Four characters per token is an approximation, deliberately kept for
    QUERY text: queries are far shorter than the window, so nothing is ever
    cut and the estimate costs no tokenizer load. Corpus text needs the exact
    boundary instead — see _corpus_truncator().
    """
    limit = max(1, config.max_seq_length) * 4
    return lambda text: text[:limit]


def _corpus_truncator(config: EmbeddingsConfig) -> tuple[Callable[[str], str] | None, str]:
    """Build the exact token-window truncator for corpus text.

    Returns ``(truncator, "")`` on success and ``(None, reason)`` when the
    tokenizer is unavailable. Without it the server would embed the whole
    chunk while the local model only sees its first `max_seq_length` tokens,
    so "no tokenizer" must mean "no service for the corpus".
    """
    if config.model in _corpus_tokenizer_failed:
        return None, f"tokenizer of {config.model} already failed to load earlier"
    try:
        truncator = _load_token_truncator_cls()(
            _load_corpus_tokenizer(config),
            config.max_seq_length,
        )
    except Exception as exc:  # no tokenizer means no exact boundary
        _corpus_tokenizer_failed.add(config.model)
        return None, f"tokenizer of {config.model} could not be loaded ({exc})"
    return truncator, ""


def _service_client_for(config: EmbeddingsConfig) -> Any:
    """Return a healthy shared-service client for config.service_url, or None."""
    url = (config.service_url or "").strip().rstrip("/")
    if not url or url in _service_disabled:
        return None
    client = _service_clients.get(url)
    if client is not None:
        return client
    with _service_lock:
        if url in _service_disabled:
            return None
        client = _service_clients.get(url)
        if client is not None:
            return client
        try:
            candidate = _load_service_client_cls()(url)
            healthy = candidate.is_healthy()
        except Exception as exc:  # any failure selects the local path
            logger.warning(
                "Shared embedding service %s unusable (%s) — using the local "
                "sentence-transformers model for the rest of this process",
                url,
                exc,
            )
            _service_disabled.add(url)
            return None
        if not healthy:
            logger.warning(
                "Shared embedding service %s is not healthy — using the local "
                "sentence-transformers model for the rest of this process",
                url,
            )
            _service_disabled.add(url)
            return None
        logger.info("Query encoding via shared embedding service %s", url)
        _service_clients[url] = candidate
        return candidate


def _mark_service_failed(url: str, exc: Exception) -> None:
    """Disable the service permanently after a failed call (single WARNING)."""
    with _service_lock:
        if url in _service_disabled:
            return
        logger.warning(
            "Shared embedding service %s failed (%s) — falling back to the local "
            "sentence-transformers model for the rest of this process",
            url,
            exc,
        )
        _service_disabled.add(url)
        _service_clients.pop(url, None)


def _log_corpus_engine_once(level: int, message: str, *args: Any) -> None:
    """Log which engine does the corpus embedding — exactly once per process.

    IndexManager asks per shard; an operator only needs to read it once.
    """
    global _corpus_engine_logged
    with _service_lock:
        if _corpus_engine_logged:
            return
        _corpus_engine_logged = True
    logger.log(level, message, *args)


def _reset_service_state_for_tests() -> None:
    """Clear the sticky first-use decision (unit tests only)."""
    global _corpus_engine_logged
    with _service_lock:
        _service_clients.clear()
        _service_disabled.clear()
        _corpus_tokenizers.clear()
        _corpus_tokenizer_failed.clear()
        _corpus_engine_logged = False


class _ServiceEmbedder:
    """Encoder backed by the shared llama.cpp embedding server.

    Mirrors the local Embedder contract: float32 numpy output with L2-
    normalized rows. The server's /v1/embeddings already L2-normalizes;
    we re-normalize client-side — idempotent — so the semantics stay exactly
    equal to sentence_transformers' normalize_embeddings=True. Texts are
    sent in batches of the same size the local path uses. On any failure the
    call transparently falls back to the local model, permanently.

    Args:
        truncate: How input is cut to the model's window. Defaults to the
            character estimate used for queries; the corpus path injects the
            exact token-boundary truncator instead (see get_corpus_embedder).
        role: "query" or "corpus". Only affects logging — a corpus rebuild
            that falls back mid-run reports how many chunks each engine
            produced, so a mixed shard is never a silent surprise.
    """

    def __init__(
        self,
        config: EmbeddingsConfig,
        client: Any,
        *,
        truncate: Callable[[str], str] | None = None,
        role: str = "query",
    ) -> None:
        self.config = config
        self._client = client
        self._truncate = truncate if truncate is not None else _char_window(config)
        self.role = role
        # Chunk accounting for the mid-run fallback WARNING.
        self.service_texts = 0
        self.local_texts = 0
        self._fell_back = False
        self._local: Embedder | None = None
        self._dimension: int | None = None

    def _service_url(self) -> str:
        return (self.config.service_url or "").strip().rstrip("/")

    def _local_embedder(self) -> Embedder:
        if self._local is None:
            self._local = Embedder(self.config)
        return self._local

    def _fall_back(self, n_texts: int, exc: Exception) -> None:
        """Switch to the local model for good and account for the split."""
        self._fell_back = True
        _mark_service_failed(self._service_url(), exc)
        if self.role == "corpus":
            logger.warning(
                "Corpus embedding falls back mid-run to the LOCAL "
                "sentence-transformers model: %d chunks were already embedded by "
                "the shared server, these %d and all following ones run locally. "
                "The shard therefore gets vectors from both engines. Cause: %s",
                self.service_texts,
                n_texts,
                exc,
            )
        self.local_texts += n_texts

    def embed(self, texts: list[str], show_progress_bar: bool | None = None) -> np.ndarray:
        """Embed a list of texts into normalized vectors via HTTP.

        ``show_progress_bar`` only matters for the local model this falls back to.
        """
        if not texts:
            return np.zeros((0, 0), dtype="float32")
        if self._fell_back:
            # The service is already written off for this process — go
            # straight to the local model instead of paying a timeout per batch.
            self.local_texts += len(texts)
            return self._local_embedder().embed(texts, show_progress_bar=show_progress_bar)

        batch_size = max(1, _safe_batch_size(self.config, "cpu"))
        prepared = [self._truncate(t) for t in texts]
        vectors: list[list[float]] = []
        try:
            for start in range(0, len(prepared), batch_size):
                vectors.extend(self._client.encode(prepared[start : start + batch_size]))
        except Exception as exc:  # one-shot permanent fallback
            self._fall_back(len(texts), exc)
            return self._local_embedder().embed(texts, show_progress_bar=show_progress_bar)
        self.service_texts += len(texts)
        emb = np.asarray(vectors, dtype="float32")
        # Defensive L2 normalization — idempotent on already-normalized rows.
        norms = np.linalg.norm(emb, axis=1, keepdims=True)
        np.divide(emb, norms, out=emb, where=norms > 0)
        return emb

    @property
    def dimension(self) -> int:
        # Cached: a rebuild asks per shard (and again per reuse-pool check),
        # and the server's dimensionality cannot change under us.
        if self._dimension is not None:
            return self._dimension
        if self._fell_back:
            return self._local_embedder().dimension
        try:
            probe = self._client.encode(["dimension probe"])
        except Exception as exc:  # one-shot permanent fallback
            self._fall_back(0, exc)
            return self._local_embedder().dimension
        self._dimension = len(probe[0])
        return self._dimension


def get_query_embedder(config: EmbeddingsConfig) -> Embedder | _ServiceEmbedder:
    """Return the encoder for QUERY texts (search paths only).

    With `embeddings.service_url` configured AND healthy at first use this
    returns a `_ServiceEmbedder` (HTTP, no local model load); in every other
    case the plain local `Embedder`.
    """
    client = _service_client_for(config)
    if client is None:
        return Embedder(config)
    return _ServiceEmbedder(config, client)


def get_corpus_embedder(config: EmbeddingsConfig) -> Embedder | _ServiceEmbedder:
    """Return the encoder for CORPUS texts (the FAISS rebuild).

    The shared server is used only when all four conditions hold:

    1. `embeddings.service_for_rebuild` is true — opt-in, default off;
    2. `embeddings.service_url` is set;
    3. the server answers GET /health;
    4. the model's tokenizer loads, so chunks are cut on exactly the token
       boundary the local model would use.

    Anything else returns the local `Embedder`, which is what every machine
    that does not opt in keeps getting. The chosen engine is logged once, so
    an operator can tell from the log alone whether the GPU path is live.
    """
    if not getattr(config, "service_for_rebuild", False):
        _log_corpus_engine_once(
            logging.INFO,
            "Corpus embedding (rebuild) runs on the LOCAL "
            "sentence-transformers model — embeddings.service_for_rebuild is off.",
        )
        return Embedder(config)

    url = (config.service_url or "").strip().rstrip("/")
    if not url:
        _log_corpus_engine_once(
            logging.WARNING,
            "embeddings.service_for_rebuild is on but embeddings.service_url "
            "is empty — the rebuild uses the LOCAL sentence-transformers model.",
        )
        return Embedder(config)

    client = _service_client_for(config)
    if client is None:
        _log_corpus_engine_once(
            logging.WARNING,
            "Shared embedding server %s is not usable — the rebuild uses "
            "the LOCAL sentence-transformers model.",
            url,
        )
        return Embedder(config)

    truncate, reason = _corpus_truncator(config)
    if truncate is None:
        _log_corpus_engine_once(
            logging.WARNING,
            "Corpus embedding stays on the LOCAL sentence-transformers model: "
            "%s. Without the tokenizer the server would cut long chunks "
            "differently from the local model, which would put divergent "
            "vectors into the shard.",
            reason,
        )
        return Embedder(config)

    _log_corpus_engine_once(
        logging.INFO,
        "Corpus embedding (rebuild) runs on the SHARED embedding server %s "
        "— GPU offload possible. Chunks are cut on the tokenizer boundary of %s "
        "(max_seq_length=%d), identical to the local model.",
        url,
        config.model,
        config.max_seq_length,
    )
    return _ServiceEmbedder(config, client, truncate=truncate, role="corpus")
