"""Research-mode synthesizer: combines Confluence FAISS chunks into one grounded answer.

Architecture:
- Backend auto-selection: a configured inference server (``research.qa_inference_url``) wins;
  otherwise CUDA/MPS → transformers, CPU + GGUF path → llama_cpp.
- Lazy-loaded singleton per process: a shared OpenAI-compatible inference server client, a
  HuggingFace causal LM (transformers backend), or any GGUF model through llama-cpp-python.
- Inline [n] citations refer to numbered Confluence sources (space + page).
- Graceful cancellation through CancellableStoppingCriteria.

The system prompt, the prompt labels, and the fixed answers come from the locale catalog
(``locales/<language>/rag.yaml``) selected by ``settings.language``, not from this module.

Memory: bge-m3 (~2GB) plus an in-process 3-4B model in bf16 (~6GB) is ~8GB. Use the inference
server, or a GGUF model on machines with little RAM (Q4_K_M ≈ 2GB).
"""

import functools
import logging
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from polder_agent_confluence.config import (
    DEFAULT_LANGUAGE,
    ResearchConfig,
    Settings,
    message_catalog,
)
from polder_sdk.locale import Catalog
from polder_sdk.prompt_text import escape_angle_brackets

# ---------------------------------------------------------------------------
# Cancellation support
# ---------------------------------------------------------------------------


class CancellableStoppingCriteria:
    """HuggingFace StoppingCriteria that can stop a generation midway.

    Usage:
        criteria = CancellableStoppingCriteria()
        # From another thread or asyncio task:
        criteria.cancel()
        # model.generate() stops after the current token.
    """

    def __init__(self):
        self._cancel_event = threading.Event()

    def cancel(self):
        """Set the cancel flag. model.generate() stops at the next token check."""
        self._cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def __call__(self, input_ids, scores, **kwargs):
        import torch

        return torch.full(
            (input_ids.shape[0],),
            self._cancel_event.is_set(),
            dtype=torch.bool,
            device=input_ids.device,
        )


logger = logging.getLogger("confluence.rag.synthesize")

#: Key prefix of this module's messages in the locale catalog.
_MSG = "rag.synthesize."


@functools.cache
def _catalog(language: str) -> Catalog:
    """Message catalog for ``language``, loaded once per process."""
    return message_catalog(language)


def _text(language: str, key: str, **params: Any) -> str:
    """One message of this module, formatted with ``params``."""
    return _catalog(language).get(_MSG + key, **params)


def _language(settings: Any) -> str:
    """The configured language, or the default for settings stand-ins without one."""
    return str(getattr(settings, "language", "") or DEFAULT_LANGUAGE)


def _root(settings: Any, project_root: Path | str | None) -> Path:
    """Directory that relative configuration paths resolve against.

    An explicit ``project_root`` wins; otherwise the configuration file's directory
    (``Settings.base_dir``), and the working directory for settings built in code.
    """
    if project_root is not None:
        return Path(project_root)
    base = getattr(settings, "base_dir", None)
    return Path(base) if base is not None else Path.cwd()


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------


class _QwenSynthesizer:
    """Lazy-loaded wrapper around a HuggingFace causal LM (a small instruct model)."""

    def __init__(self, config: ResearchConfig, project_root: Path | None):
        self.config = config
        self.project_root = project_root
        self._model: Any = None
        self._tokenizer: Any = None
        self._device: Any = None
        self._lock = threading.Lock()

    def _load(self):
        import os

        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")

        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        _raw_path = self.config.qa_model_path
        if not os.path.isabs(_raw_path):
            root = Path(self.project_root) if self.project_root is not None else Path.cwd()
            model_path = (root / _raw_path).resolve()
        else:
            model_path = Path(_raw_path)

        if self.config.qa_device == "auto":
            if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
                device = "mps"
            elif torch.cuda.is_available():
                device = "cuda"
            else:
                device = "cpu"
        else:
            device = self.config.qa_device

        if self.config.qa_dtype == "auto":
            if device == "cuda":
                dtype = torch.float16
            elif (
                device in ("mps", "cpu")
                and hasattr(torch.backends, "mps")
                and torch.backends.mps.is_available()
            ):
                dtype = torch.bfloat16
            else:
                dtype = torch.float32
        else:
            dtype_map = {
                "float32": torch.float32,
                "float16": torch.float16,
                "bfloat16": torch.bfloat16,
            }
            dtype = dtype_map.get(self.config.qa_dtype, torch.float32)

        logger.info(
            "Loading research QA model: %s (device=%s, dtype=%s)",
            model_path,
            device,
            self.config.qa_dtype,
        )
        t0 = time.time()

        self._tokenizer = AutoTokenizer.from_pretrained(
            model_path,
            use_fast=True,
            local_files_only=True,
        )
        self._model = AutoModelForCausalLM.from_pretrained(
            model_path,
            local_files_only=True,
            torch_dtype=dtype,
        )
        self._model = self._model.to(device)
        self._model.eval()

        if hasattr(self._model.config, "use_cache"):
            self._model.config.use_cache = True
        if hasattr(self._model.config, "sliding_window"):
            self._model.config.sliding_window = None
        if hasattr(self._model.config, "use_sliding_window"):
            self._model.config.use_sliding_window = False
        for _attr in ("temperature", "top_p", "top_k"):
            if hasattr(self._model.generation_config, _attr):
                setattr(self._model.generation_config, _attr, None)

        self._device = device
        logger.info("Research QA model loaded in %.1fs", time.time() - t0)

    def ensure_loaded(self):
        if self._model is not None:
            return
        with self._lock:
            if self._model is None:
                self._load()

    def generate(
        self,
        prompt: str,
        max_new_tokens: int,
        cancel_criteria: CancellableStoppingCriteria | None = None,
    ) -> str:
        import torch

        self.ensure_loaded()

        inputs = self._tokenizer(
            prompt,
            return_tensors="pt",
            truncation=True,
            max_length=8192,
        )
        inputs = {k: v.to(self._device) for k, v in inputs.items()}

        gen_kwargs = dict(
            max_new_tokens=max_new_tokens,
            do_sample=False,
            eos_token_id=self._tokenizer.eos_token_id,
            pad_token_id=self._tokenizer.eos_token_id,
            use_cache=True,
        )
        if cancel_criteria is not None:
            gen_kwargs["stopping_criteria"] = [cancel_criteria]

        t0 = time.time()
        with torch.inference_mode():
            out_ids = self._model.generate(**inputs, **gen_kwargs)
        new_tokens = out_ids[0, inputs["input_ids"].shape[1] :]
        text = self._tokenizer.decode(new_tokens, skip_special_tokens=True).strip()

        cancelled = cancel_criteria.is_cancelled if cancel_criteria else False
        logger.info(
            "Research QA generation took %.1fs (%d new tokens%s)",
            time.time() - t0,
            new_tokens.shape[0],
            ", CANCELLED" if cancelled else "",
        )
        return text


class _LlamaCppSynthesizer:
    """Lazy-loaded wrapper around llama-cpp-python for GGUF models.

    Best for CPU-only hardware: Q4_K_M ≈ 2 GB RAM, faster than float32
    transformers. Requires the llama-cpp-python package.
    """

    def __init__(self, config: ResearchConfig):
        self.config = config
        self._llm: Any = None
        self._lock = threading.Lock()

    def _load(self):
        import os

        from llama_cpp import Llama  # type: ignore[import-not-found]

        n_threads = min(os.cpu_count() or 1, 8)
        logger.info(
            "Loading GGUF model: %s (n_threads=%d)",
            self.config.qa_model_gguf_path,
            n_threads,
        )
        t0 = time.time()
        self._llm = Llama(
            model_path=self.config.qa_model_gguf_path,
            n_ctx=4096,
            n_threads=n_threads,
            n_gpu_layers=0,
            verbose=False,
        )
        logger.info("GGUF model loaded in %.1fs", time.time() - t0)

    def ensure_loaded(self):
        if self._llm is not None:
            return
        with self._lock:
            if self._llm is None:
                self._load()

    def generate(
        self,
        prompt: str,
        max_new_tokens: int,
        cancel_criteria: CancellableStoppingCriteria | None = None,
    ) -> str:
        self.ensure_loaded()
        t0 = time.time()
        output = self._llm(
            prompt,
            max_tokens=max_new_tokens,
            stop=["<|im_end|>", "</s>"],
            echo=False,
        )
        text = output["choices"][0]["text"].strip()
        logger.info("GGUF generation took %.1fs", time.time() - t0)
        return text


class _InferenceServerSynthesizer:
    """HTTP-based synthesizer for the shared OpenAI-compatible inference server.

    Replaces the in-process llama_cpp/transformers backends with calls to the
    local inference server configured in ``research.qa_inference_url`` (for
    example 127.0.0.1:8005). The agent's process memory drops from ~6-8 GB
    (model + FAISS) to ~2 GB (FAISS only) while this backend is active.

    This class touches no agent data on disk; every prompt goes over loopback
    to the inference server, which the operator runs locally.
    """

    def __init__(self, config: ResearchConfig):
        self.config = config
        self._client: Any = None  # lazy
        self._lock = threading.Lock()

    def _load(self):
        # Lazy import: only needed when this backend is actually selected.
        from polder_sdk.inference_client import InferenceClient

        timeout = float(self.config.qa_inference_timeout_s or 120.0)
        logger.info(
            "Loading InferenceClient: %s (timeout=%.1fs)",
            self.config.qa_inference_url,
            timeout,
        )
        self._client = InferenceClient(self.config.qa_inference_url, timeout=timeout)

    def ensure_loaded(self):
        if self._client is not None:
            return
        with self._lock:
            if self._client is None:
                self._load()

    def generate(
        self,
        prompt: str,
        max_new_tokens: int,
        cancel_criteria: CancellableStoppingCriteria | None = None,
    ) -> str:
        self.ensure_loaded()
        # CancellableStoppingCriteria is HuggingFace-specific (a StoppingCriteria
        # subclass). Over HTTP a generation cannot be aborted midway without the
        # streaming API; for now this is a best-effort post-call check, so
        # existing callers keep their semantics.
        t0 = time.time()
        try:
            text = self._client.completion(
                prompt,
                max_tokens=max_new_tokens,
                stop=["<|im_end|>", "</s>"],
            )
        except Exception as exc:  # log and degrade, never crash the caller
            # The type and status only: the server's reply can quote the prompt.
            logger.error(
                "InferenceServer call failed (%s, status %s)",
                type(exc).__name__,
                getattr(exc, "status", None),
            )
            return ""
        cancelled = cancel_criteria.is_cancelled if cancel_criteria else False
        logger.info(
            "InferenceServer generation took %.1fs%s",
            time.time() - t0,
            ", CANCELLED" if cancelled else "",
        )
        return text


# Module-level singleton: one process, one model/client in memory
_synthesizer: _QwenSynthesizer | _LlamaCppSynthesizer | _InferenceServerSynthesizer | None = None
_synth_lock = threading.Lock()


def _resolve_backend(config: ResearchConfig) -> str:
    """Pick the backend from the hardware and the configuration.

    Priority:
    1. Explicit configuration (qa_backend != "auto"): always respected.
    2. qa_inference_url set → inference_server. Preferred over
       transformers/llama_cpp because the agent's process memory then stays
       separate from the model weights.
    3. CUDA/MPS available → transformers.
    4. CPU only + GGUF path configured + llama-cpp-python available → llama_cpp.
    5. Fallback → transformers.
    """
    import os

    if config.qa_backend != "auto":
        return config.qa_backend

    if config.qa_inference_url:
        return "inference_server"

    try:
        import torch

        if torch.cuda.is_available():
            return "transformers"
        if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
            return "transformers"
    except ImportError:
        pass

    if config.qa_model_gguf_path and os.path.isfile(config.qa_model_gguf_path):
        try:
            import llama_cpp  # noqa: F401

            return "llama_cpp"
        except ImportError:
            logger.warning(
                "llama-cpp-python is not available; falling back to transformers. "
                "Install the llama-cpp-python package to use the GGUF model."
            )

    return "transformers"


def _get_synthesizer(
    config: ResearchConfig,
    project_root: Path | None,
) -> _QwenSynthesizer | _LlamaCppSynthesizer | _InferenceServerSynthesizer:
    global _synthesizer
    if _synthesizer is None:
        with _synth_lock:
            if _synthesizer is None:
                backend = _resolve_backend(config)
                logger.info("Research backend selected: %s", backend)
                if backend == "inference_server":
                    if not config.qa_inference_url:
                        raise RuntimeError(
                            "qa_backend=inference_server requires qa_inference_url "
                            "(for example http://127.0.0.1:8005)"
                        )
                    _synthesizer = _InferenceServerSynthesizer(config)
                elif backend == "llama_cpp":
                    _synthesizer = _LlamaCppSynthesizer(config)
                else:
                    _synthesizer = _QwenSynthesizer(config, project_root)
    return _synthesizer


# ---------------------------------------------------------------------------
# Prompt building
# ---------------------------------------------------------------------------


def resolve_page_url(chunk: dict, deeplink_base: str = "") -> str:
    """Determine the clickable URL of one chunk.

    The URL from the export always wins. When it is missing, the URL is built
    at query time from the deeplink base. Confluence Server/Data Center serves
    the pretty form (`{base}/display/{SPACE}/{Title+With+Plusses}`), so that
    takes precedence; attachment documents (O5) and chunks without a title fall
    back to `{base}/pages/viewpage.action?pageId={page_id}`, which Confluence
    redirects to the page itself. None of this is stored in the FAISS shard, so
    a changed base_url works without a re-ingest.
    """
    url = (chunk.get("url") or "").strip()
    if url:
        return url

    base = (deeplink_base or "").strip().rstrip("/")
    page_id = str(chunk.get("page_id") or "").strip()
    if not base or not (page_id.isascii() and page_id.isdigit()):
        return ""

    space_key = str(chunk.get("space_key") or chunk.get("space") or "").strip()
    title = str(chunk.get("title") or "").strip()
    # Attachment docs carry the parent page_id but their own file name as
    # title — the pretty URL would be wrong there, so they use the pageId form.
    if space_key and title and chunk.get("source") != "attachment":
        return f"{base}/display/{quote_plus(space_key)}/{quote_plus(title)}"
    return f"{base}/pages/viewpage.action?pageId={page_id}"


def resolve_image_source_url(chunk: dict, image: dict, deeplink_base: str = "") -> str:
    """Determine the Confluence preview deeplink of one harvested image.

    Form (as Confluence Server/Data Center serves it):
    `{page-url}?preview=/{page_id}/{attachment_id}/{file_name}`; the link opens
    the page with the image in the preview viewer. Requires a numeric page_id
    AND the Confluence attachment_id from the chunk metadata; when either is
    missing there is no preview link (empty string).
    """
    page_url = resolve_page_url(chunk, deeplink_base)
    page_id = str(chunk.get("page_id") or "").strip()
    attachment_id = str(image.get("attachment_id") or "").strip()
    file_name = str(image.get("file_name") or "").strip()
    if not (page_url and attachment_id and file_name and page_id.isascii() and page_id.isdigit()):
        return ""
    sep = "&" if "?" in page_url else "?"
    return f"{page_url}{sep}preview=/{page_id}/{attachment_id}/{quote(file_name, safe='')}"


def _build_prompt(
    query: str,
    chunks: list[dict],
    char_limit: int,
    deeplink_base: str = "",
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """Build the full prompt: system prompt + numbered Confluence sources + question.

    The page text and its fields (title, space, page id, URL) go through
    :func:`polder_sdk.prompt_text.escape_angle_brackets`; the question stays as it is.
    """
    lines = [_text(language, "system_prompt"), ""]
    for idx, c in enumerate(chunks, start=1):
        title = escape_angle_brackets(str(c.get("title") or _text(language, "untitled")))
        space_key = escape_angle_brackets(str(c.get("space_key") or c.get("space") or ""))
        page_id = escape_angle_brackets(str(c.get("page_id") or ""))
        url = escape_angle_brackets(resolve_page_url(c, deeplink_base))
        chunk_text = (c.get("chunk") or "")[:char_limit]

        # Strip the "### Title\n\n" prefix that index_manager adds, to save space
        if chunk_text.startswith("### "):
            nl = chunk_text.find("\n\n")
            if nl != -1:
                chunk_text = chunk_text[nl + 2 :]
        chunk_text = escape_angle_brackets(chunk_text)

        lines.append(_text(language, "source_label", idx=idx))
        lines.append(_text(language, "title_label", title=title))
        if space_key:
            lines.append(_text(language, "space_label", space=space_key))
        if page_id:
            lines.append(_text(language, "page_id_label", page_id=page_id))
        if url:
            lines.append(_text(language, "url_label", url=url))
        lines.append(_text(language, "fragment_label", fragment=chunk_text))
        lines.append("")

    lines.append(_text(language, "question_label", question=query))
    lines.append(_text(language, "answer_label"))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Corpus dedupe (C2) — boilerplate images are filtered at QUERY time
# ---------------------------------------------------------------------------
#
# Filtering here instead of during ingest keeps the threshold a config value:
# retuning media.boilerplate_ref_threshold costs no re-ingest at all. The
# counts come from one batched query per answer, cached per process and
# invalidated on the database mtime — the same pattern as the shard cache in
# rag/search.py.

_ref_count_cache: dict[str, int] = {}
_ref_count_mtime: float | None = None
_ref_count_lock = threading.Lock()


def invalidate_media_ref_cache() -> None:
    """Drop the cached media ref counts. Used by tests and admin endpoints."""
    global _ref_count_mtime
    with _ref_count_lock:
        _ref_count_cache.clear()
        _ref_count_mtime = None


def _media_ref_counts(media_ids: set[str], db_path: Path) -> dict[str, int]:
    """Return {media_id: distinct source count}, cached until the DB changes."""
    global _ref_count_mtime

    if not media_ids:
        return {}
    try:
        mtime = db_path.stat().st_mtime
    except OSError:
        return {}

    with _ref_count_lock:
        if _ref_count_mtime != mtime:
            _ref_count_cache.clear()
            _ref_count_mtime = mtime
            logger.debug("Media ref-count cache cleared (database changed)")
        missing = sorted(m for m in media_ids if m not in _ref_count_cache)

    if missing:
        from polder_agent_confluence.storage.database import Database

        db = Database(db_path)
        try:
            fresh = db.count_media_refs(missing)
        except Exception as exc:  # answering must not depend on the database
            logger.warning("Media ref-count lookup failed: %s", exc)
            return {}
        finally:
            db.close()
        with _ref_count_lock:
            _ref_count_cache.update(fresh)

    with _ref_count_lock:
        return {m: _ref_count_cache.get(m, 0) for m in media_ids}


def boilerplate_media_ids(
    chunks: list[dict],
    settings: Settings,
    project_root: Path | str | None = None,
) -> set[str]:
    """Media ids that appear in more sources than the configured threshold.

    A threshold of 0 (or a missing database) disables the filter entirely and
    returns an empty set, so nothing is ever hidden by accident.
    """
    threshold = int(getattr(getattr(settings, "media", None), "boilerplate_ref_threshold", 0) or 0)
    if threshold <= 0:
        return set()

    media_ids = {
        str(img.get("media_id"))
        for c in chunks
        for img in (c.get("images") or [])
        if img.get("media_id")
    }
    if not media_ids:
        return set()

    db_path = Path(settings.storage.database_path)
    if not db_path.is_absolute():
        db_path = _root(settings, project_root) / db_path

    counts = _media_ref_counts(media_ids, db_path)
    dropped = {m for m, n in counts.items() if n > threshold}
    if dropped:
        logger.info(
            "Boilerplate filter: %d of %d image(s) hidden (threshold=%d)",
            len(dropped),
            len(media_ids),
            threshold,
        )
    return dropped


def _build_sources_payload(
    chunks: list[dict],
    chunk_char_limit: int = 1500,
    deeplink_base: str = "",
    drop_media_ids: set[str] | frozenset[str] | None = None,
    min_score_ratio_for_images: float = 0.0,
    language: str = DEFAULT_LANGUAGE,
) -> list[dict]:
    """Build the source list for the UI: always complete, whether or not the LLM cites.

    `images` (contract C3) comes straight from the chunk metadata that
    index_manager wrote while embedding; older shards without that field simply
    yield an empty list.

    `drop_media_ids` holds the house-style images from the C2 filter; they DO
    stay in the store and the database, they just do not go along to the UI.

    `min_score_ratio_for_images` is the relevance floor of contract C5: a
    source below this fraction of the best score still delivers its text, but
    not its images. A wrong screenshot next to an answer misleads more than no
    screenshot. Relative rather than absolute, because scores are not
    comparable between questions. 0 disables the floor.

    `language` selects the placeholder title of a source that has none.
    """
    untitled = _text(language, "untitled")
    payload = []
    scores = [float(c.get("score", 0.0) or 0.0) for c in chunks]
    image_floor = (
        max(scores) * min_score_ratio_for_images
        if scores and min_score_ratio_for_images > 0
        else 0.0
    )
    dropped_by_floor = 0

    for idx, c in enumerate(chunks, start=1):
        full_text = c.get("chunk") or ""
        if full_text.startswith("### "):
            nl = full_text.find("\n\n")
            if nl != -1:
                full_text = full_text[nl + 2 :]
        images: list[dict] = []
        below_floor = image_floor > 0 and float(c.get("score", 0.0) or 0.0) < image_floor
        if below_floor and (c.get("images") or []):
            dropped_by_floor += 1
        for img in [] if below_floor else (c.get("images") or []):
            if drop_media_ids and img.get("media_id") in drop_media_ids:
                continue
            entry = dict(img)
            preview = resolve_image_source_url(c, entry, deeplink_base)
            if preview:
                entry["source_url"] = preview
            images.append(entry)
        payload.append(
            {
                "idx": idx,
                "title": c.get("title") or untitled,
                # Document context: the UI can show the labels, and it makes
                # visible WHY a source was chosen.
                "context": c.get("context") or {},
                "space_key": c.get("space_key") or c.get("space") or "",
                "page_id": c.get("page_id") or "",
                "url": resolve_page_url(c, deeplink_base),
                "score": float(c.get("score", 0.0)),
                "snippet": full_text[:300],
                "chunk": full_text[:chunk_char_limit],
                "chunk_index": c.get("chunk_index"),
                "images": images,
            }
        )
    if dropped_by_floor:
        logger.info(
            "Image relevance floor: %d of %d source(s) deliver no images (score below %.4f)",
            dropped_by_floor,
            len(chunks),
            image_floor,
        )
    return payload


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def build_sources(
    chunks: list[dict],
    settings: Settings,
    project_root: Path | str | None = None,
) -> list[dict]:
    """Numbered source list for a set of FAISS hits, without generating an answer.

    Shared by synthesize() and the retrieval-only POST /v1/search endpoint, so
    both apply the same deeplinks, C2 boilerplate filter and C5 image
    relevance floor.
    """
    deeplink_base = getattr(getattr(settings, "deeplink", None), "base_url", "") or ""
    return _build_sources_payload(
        chunks,
        settings.research.chunk_char_limit,
        deeplink_base,
        drop_media_ids=boilerplate_media_ids(chunks, settings, project_root),
        min_score_ratio_for_images=float(
            getattr(getattr(settings, "media", None), "min_score_ratio_for_images", 0.0) or 0.0
        ),
        language=_language(settings),
    )


def synthesize(
    query: str,
    chunks: list[dict],
    settings: Settings,
    project_root: Path | str | None = None,
    cancel_criteria: CancellableStoppingCriteria | None = None,
) -> dict:
    """Build a grounded answer with inline [n] citations from Confluence chunks.

    Args:
        query: the user's question.
        chunks: FAISS hits (from rag.search.search), with score + metadata.
        settings: the whole configuration (settings.research and settings.language).
        project_root: directory for relative model and database paths
            (default: the configuration file's directory).
        cancel_criteria: optional, for graceful cancellation during generation.

    Returns:
        dict with:
            - "answer": str (LLM output, possibly with [1][2] markers)
            - "sources": list[dict] (numbered source list, always complete)
            - "model": str (model name for traceability)
            - "elapsed_seconds": float
            - "cancelled": bool
    """
    t0 = time.time()
    cfg = settings.research
    language = _language(settings)
    root = _root(settings, project_root)

    if not cfg.enabled:
        return {
            "answer": _text(language, "disabled"),
            "sources": [],
            "model": cfg.qa_model_path,
            "elapsed_seconds": 0.0,
            "cancelled": False,
        }

    if not chunks:
        return {
            "answer": _text(language, "no_sources"),
            "sources": [],
            "model": cfg.qa_model_path,
            "elapsed_seconds": 0.0,
            "cancelled": False,
        }

    deeplink_base = getattr(getattr(settings, "deeplink", None), "base_url", "") or ""

    prompt = _build_prompt(query, chunks, cfg.chunk_char_limit, deeplink_base, language)
    # Sizes only: the prompt holds the question and the retrieved text (#252).
    logger.debug("Research prompt (%d chars, %d source(s))", len(prompt), len(chunks))

    # C2: build the source list once, WITH the boilerplate filter. It does not
    # depend on the answer, so every exit shares the same payload.
    sources = build_sources(chunks, settings, root)

    synth = _get_synthesizer(cfg, root)
    try:
        answer = synth.generate(prompt, cfg.max_new_tokens, cancel_criteria=cancel_criteria)
    except Exception as e:
        logger.error("Research generation failed", exc_info=True)
        return {
            "answer": _text(language, "generation_failed", error=e),
            "sources": sources,
            "model": cfg.qa_model_path,
            "elapsed_seconds": time.time() - t0,
            "cancelled": False,
            # The answer holds the exception text; callers that must not show it check this.
            "error": True,
        }

    cancelled = cancel_criteria.is_cancelled if cancel_criteria else False

    if cancelled:
        return {
            "answer": "",
            "sources": sources,
            "model": cfg.qa_model_path,
            "elapsed_seconds": round(time.time() - t0, 2),
            "cancelled": True,
        }

    if not answer:
        answer = _text(language, "empty_answer")

    return {
        "answer": answer,
        "sources": sources,
        "model": cfg.qa_model_path,
        "elapsed_seconds": round(time.time() - t0, 2),
        "cancelled": False,
    }


def synthesize_followup(
    question: str,
    sources: list[dict],
    history: list[dict],
    settings: Settings,
    project_root: Path | str | None = None,
    cancel_criteria: CancellableStoppingCriteria | None = None,
) -> dict:
    """Answer a follow-up question with the same sources as the first call.

    Args:
        question: the follow-up question.
        sources: source list of the original synthesize() call (with the chunk field).
        history: conversation history as [{role, content}, ...].
        settings: the configuration.
        project_root: directory for relative model paths (default: the
            configuration file's directory).
        cancel_criteria: optional, for graceful cancellation.

    Returns:
        dict with answer, sources, model, elapsed_seconds, cancelled.
    """
    t0 = time.time()
    cfg = settings.research
    language = _language(settings)
    root = _root(settings, project_root)

    if not sources:
        return {
            "answer": _text(language, "followup_no_sources"),
            "sources": [],
            "model": cfg.qa_model_path,
            "elapsed_seconds": 0.0,
            "cancelled": False,
        }

    prompt = _build_followup_prompt(
        sources, history, question, cfg.chunk_char_limit, language=language
    )
    logger.debug("Follow-up prompt (%d chars)", len(prompt))

    synth = _get_synthesizer(cfg, root)
    try:
        answer = synth.generate(prompt, cfg.max_new_tokens, cancel_criteria=cancel_criteria)
    except Exception as e:
        logger.error("Follow-up generation failed", exc_info=True)
        return {
            "answer": _text(language, "generation_failed", error=e),
            "sources": sources,
            "model": cfg.qa_model_path,
            "elapsed_seconds": time.time() - t0,
            "cancelled": False,
        }

    cancelled = cancel_criteria.is_cancelled if cancel_criteria else False

    if cancelled:
        return {
            "answer": "",
            "sources": sources,
            "model": cfg.qa_model_path,
            "elapsed_seconds": round(time.time() - t0, 2),
            "cancelled": True,
        }

    if not answer:
        answer = _text(language, "empty_answer")

    return {
        "answer": answer,
        "sources": sources,
        "model": cfg.qa_model_path,
        "elapsed_seconds": round(time.time() - t0, 2),
        "cancelled": False,
    }


def _build_followup_prompt(
    sources: list[dict],
    history: list[dict],
    question: str,
    char_limit: int,
    max_prompt_chars: int = 22000,
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """Build the prompt of a follow-up question with the sources + conversation history.

    Token budget through a sliding window:
    - sources always in full (their text and fields, and the history, escaped with
      escape_angle_brackets; the question as it is)
    - the original question + answer (history[0:2]) always included
    - recent follow-up turns: as many as fit, the oldest drop out first
    """
    source_lines = []
    for s in sources:
        chunk_text = s.get("chunk") or s.get("snippet") or ""
        title = escape_angle_brackets(str(s.get("title", _text(language, "untitled"))))
        source_lines.append(_text(language, "source_label", idx=s["idx"]))
        source_lines.append(_text(language, "title_label", title=title))
        if s.get("space_key"):
            space = escape_angle_brackets(str(s["space_key"]))
            source_lines.append(_text(language, "space_label", space=space))
        fragment = escape_angle_brackets(chunk_text[:char_limit])
        source_lines.append(_text(language, "fragment_label", fragment=fragment))
        source_lines.append("")
    source_block = "\n".join(source_lines)

    header = f"{_text(language, 'system_prompt')}\n\n{_text(language, 'followup_context')}\n\n"
    footer = f"\n{_text(language, 'user_turn', text=question)}\n{_text(language, 'answer_label')}"
    fixed_chars = len(header) + len(source_block) + len(footer) + 500

    history_budget = max(0, max_prompt_chars - fixed_chars)
    history_lines = []
    used_chars = 0

    def _user(text: str) -> str:
        return _text(language, "user_turn", text=escape_angle_brackets(text))

    def _assistant(text: str) -> str:
        return _text(language, "assistant_turn", text=escape_angle_brackets(text))

    if len(history) >= 2:
        orig_q = _user(history[0].get("content", ""))
        orig_a = _assistant(history[1].get("content", "")[:800])
        history_lines.extend([orig_q, orig_a])
        used_chars += len(orig_q) + len(orig_a) + 2

    followup_pairs = []
    i = 2
    while i + 1 < len(history):
        q_line = _user(history[i].get("content", ""))
        a_line = _assistant(history[i + 1].get("content", "")[:800])
        followup_pairs.append((q_line, a_line, len(q_line) + len(a_line) + 2))
        i += 2

    included = []
    remaining = history_budget - used_chars
    for pair in reversed(followup_pairs):
        if pair[2] <= remaining:
            included.append(pair)
            remaining -= pair[2]
        else:
            break
    included.reverse()

    dropped = len(followup_pairs) - len(included)
    if dropped:
        logger.info(
            "Follow-up prompt: %d older conversation turn(s) left out (token budget)", dropped
        )

    for q_line, a_line, _ in included:
        history_lines.extend([q_line, a_line])

    history_block = "\n".join(history_lines)
    conversation = _text(language, "conversation_header")
    return f"{header}{source_block}\n{conversation}\n{history_block}{footer}"
