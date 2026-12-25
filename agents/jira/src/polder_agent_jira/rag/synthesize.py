"""Answer synthesis for the Jira agent: one answer with inline [n] citations over the hits.

Backends, chosen by ``research.qa_backend`` (``auto`` picks the first that applies):

- ``inference_server``: a shared OpenAI-compatible server (``research.qa_inference_url``)
  through :class:`polder_sdk.inference_client.InferenceClient`, so this process loads no model;
- ``llama_cpp``: a local GGUF model (``research.qa_model_gguf_path``) on CPU;
- ``transformers``: a local Hugging Face causal LM (``research.qa_model_path``) on GPU/MPS.

Single-shot generation: no chat history, no streaming. Citations [1], [2], ... map onto issue
keys (for example PROJ-123) and link back through ``deeplink.base_url``.

The system prompt, the prompt section labels, and the fixed answers come from the message
catalog of ``settings.language`` (``locales/<language>/rag.yaml``). The raw-completion
backends stop on the same question and sources labels the prompt uses, so the stop list
always matches the prompt language.
"""

from __future__ import annotations

import importlib.util
import logging
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from polder_agent_jira.config import ResearchConfig, Settings, message_catalog
from polder_agent_jira.rag.media_filter import filter_boilerplate_images
from polder_sdk.locale import Catalog
from polder_sdk.prompt_text import escape_angle_brackets

logger = logging.getLogger("jira.rag.synthesize")


def resolve_image_source_url(image: dict, attachment_base: str = "") -> str:
    """Build the direct Jira deep link for one harvested attachment image.

    Shape (as Jira Server serves it): ``{attachment_base}/{attachment_id}/{file_name}``, for
    example ``https://issues.example.test/secure/attachment/78512564/screenshot.png``.
    Requires the Jira-native ``attachment_id`` from the chunk metadata and a file name; when
    either is missing (older shards) there is no deep link (empty string). Composed at query
    time, so a changed base URL works without a re-ingest.
    """
    base = (attachment_base or "").strip().rstrip("/")
    attachment_id = str(image.get("attachment_id") or "").strip()
    file_name = str(image.get("file_name") or "").strip()
    if not (base and attachment_id and file_name):
        return ""
    return f"{base}/{attachment_id}/{quote(file_name, safe='')}"


def enrich_images_with_source_url(
    images: list[dict],
    attachment_base: str = "",
) -> list[dict]:
    """Copy ``images[]`` entries, adding ``source_url`` where it can be resolved.

    Entries without a resolvable deep link (no attachment_id in the shard metadata, as in
    shards built before deep links existed) are passed through unchanged and never get a
    ``source_url`` key. The input dicts are never mutated: hits share their ``images`` list
    with the in-memory shard metadata records.
    """
    enriched: list[dict] = []
    for img in images:
        if not isinstance(img, dict):
            continue
        entry = dict(img)
        source_url = resolve_image_source_url(entry, attachment_base)
        if source_url:
            entry["source_url"] = source_url
        enriched.append(entry)
    return enriched


def stop_sequences(messages: Catalog) -> list[str]:
    """Stop strings for raw completion: the labels that would open a new prompt section."""
    return [
        messages.get("rag.synthesize.question_label"),
        messages.get("rag.synthesize.sources_header"),
    ]


def build_prompt(
    question: str,
    hits: list[dict],
    char_limit: int,
    messages: Catalog | None = None,
) -> tuple[str, list[dict]]:
    """Compose the full instruction prompt and a parallel sources list.

    ``hits`` is the raw output of search.search(). The order is preserved so the [n]
    citation indices match the sources list returned to the caller. ``messages`` supplies the
    prompt text (English when omitted). The issue text and fields that go into the prompt are
    escaped with :func:`polder_sdk.prompt_text.escape_angle_brackets`; the sources list keeps
    them as they are, and so does the question.
    """
    messages = messages if messages is not None else message_catalog()
    sources: list[dict] = []
    blocks: list[str] = []
    for i, h in enumerate(hits, start=1):
        chunk = (h.get("chunk") or "")[:char_limit]
        issue_key = h.get("issue_key", "?")
        status = h.get("status", "")
        updated = (h.get("updated") or "")[:10]
        header = f"[{i}] {escape_angle_brackets(str(issue_key))}"
        if status:
            header += f" ({escape_angle_brackets(str(status))})"
        if updated:
            header += f" — {escape_angle_brackets(updated)}"
        blocks.append(f"{header}\n{escape_angle_brackets(chunk)}")
        sources.append(
            {
                "n": i,
                "issue_key": issue_key,
                "project_key": h.get("project_key", ""),
                "status": status,
                "updated": h.get("updated", ""),
                "summary": h.get("summary", ""),
                "score": h.get("score", 0.0),
                # Images travel with the source, never into the prompt: the OCR
                # text is already part of the chunk itself.
                "images": h.get("images") or [],
            }
        )

    system_prompt = messages.get("rag.synthesize.system_prompt")
    sources_header = messages.get("rag.synthesize.sources_header")
    question_label = messages.get("rag.synthesize.question_label")
    answer_label = messages.get("rag.synthesize.answer_label")
    prompt = (
        f"{system_prompt}\n\n"
        f"{sources_header}\n\n"
        + "\n\n".join(blocks)
        + f"\n\n{question_label} {question}\n\n{answer_label}"
    )
    return prompt, sources


class _Synthesizer(Protocol):
    def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str: ...


class _QwenSynthesizer:
    """Lazy-loaded Hugging Face causal LM (transformers backend)."""

    def __init__(self, config: ResearchConfig, project_root: Path | None = None):
        self.config = config
        self.project_root = project_root
        self._model: Any = None
        self._tokenizer: Any = None
        self._device: str | None = None
        self._lock = threading.Lock()

    def _load(self) -> None:
        import os

        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")

        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        model_path = Path(self.config.qa_model_path)
        if not model_path.is_absolute() and self.project_root is not None:
            model_path = (self.project_root / model_path).resolve()

        # Fail fast on a missing or incomplete model directory. Without this,
        # transformers silently treats the path as a Hugging Face repo id, which
        # then fails inside huggingface_hub.validate_repo_id with a misleading
        # "Repo id must use alphanumeric chars" error.
        if not model_path.is_dir() or not (model_path / "config.json").is_file():
            raise FileNotFoundError(
                f"Transformers model not found at {model_path}. Check research.qa_model_path "
                "in the configuration and place a complete model directory there "
                "(config.json, tokenizer, and weights), or set research.qa_inference_url."
            )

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
            dtype = (
                torch.bfloat16
                if device == "mps"
                else torch.float16
                if device == "cuda"
                else torch.float32
            )
        else:
            dtype = getattr(torch, self.config.qa_dtype, torch.float32)

        logger.info(
            "Loading transformers synthesizer: %s (device=%s, dtype=%s)", model_path, device, dtype
        )
        tokenizer = AutoTokenizer.from_pretrained(str(model_path))
        model = AutoModelForCausalLM.from_pretrained(str(model_path), torch_dtype=dtype)
        # transformers types `.to()` through a decorator that rejects a device string.
        model = model.to(device)  # type: ignore[arg-type, unused-ignore]
        model.eval()

        self._tokenizer = tokenizer
        self._model = model
        self._device = device

    def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
        """Generate an answer. ``stop`` is unused: the chat template ends the turn."""
        if self._model is None:
            with self._lock:
                if self._model is None:
                    self._load()

        import torch

        messages = [{"role": "user", "content": prompt}]
        text = self._tokenizer.apply_chat_template(
            messages, tokenize=False, add_generation_prompt=True
        )
        inputs = self._tokenizer(text, return_tensors="pt").to(self._device)
        with torch.no_grad():
            out = self._model.generate(
                **inputs,
                max_new_tokens=max_new_tokens,
                do_sample=False,
                pad_token_id=self._tokenizer.eos_token_id,
            )
        gen = out[0][inputs["input_ids"].shape[1] :]
        return str(self._tokenizer.decode(gen, skip_special_tokens=True)).strip()


class _LlamaCppSynthesizer:
    """Lazy-loaded GGUF backend for CPU-only machines."""

    def __init__(self, config: ResearchConfig):
        self.config = config
        self._llm: Any = None
        self._lock = threading.Lock()

    def _load(self) -> None:
        from llama_cpp import Llama  # type: ignore[import-not-found, unused-ignore]

        gguf_path = self.config.qa_model_gguf_path
        if not gguf_path:
            raise RuntimeError("qa_model_gguf_path is empty — cannot load llama_cpp backend")
        logger.info("Loading GGUF synthesizer: %s", gguf_path)
        self._llm = Llama(model_path=gguf_path, n_ctx=4096, verbose=False)

    def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
        if self._llm is None:
            with self._lock:
                if self._llm is None:
                    self._load()
        out = self._llm(
            prompt,
            max_tokens=max_new_tokens,
            temperature=0.0,
            stop=list(stop),
        )
        return str(out["choices"][0]["text"]).strip()


class _InferenceServerSynthesizer:
    """HTTP synthesizer for a shared OpenAI-compatible inference server.

    Replaces the in-process llama_cpp/transformers backends with calls to the server at
    ``research.qa_inference_url`` (a loopback address in a standard deployment). The agent
    process then only holds FAISS and the query embedder, not a generation model.
    """

    def __init__(self, config: ResearchConfig):
        self.config = config
        self._client: Any = None  # lazy
        self._lock = threading.Lock()

    def _load(self) -> None:
        from polder_sdk.inference_client import InferenceClient

        url = self.config.qa_inference_url
        if not url:
            raise RuntimeError("qa_inference_url is empty — cannot load inference_server backend")
        timeout = float(self.config.qa_inference_timeout_s or 120.0)
        logger.info("Loading InferenceClient: %s (timeout=%.1fs)", url, timeout)
        self._client = InferenceClient(url, timeout=timeout)

    def generate(self, prompt: str, max_new_tokens: int, stop: Sequence[str] = ()) -> str:
        if self._client is None:
            with self._lock:
                if self._client is None:
                    self._load()
        try:
            return str(
                self._client.completion(
                    prompt,
                    max_tokens=max_new_tokens,
                    temperature=0.0,
                    stop=list(stop),
                )
            )
        except Exception as exc:  # log and degrade, never crash the caller
            # The type and status only: the server's reply can quote the prompt.
            logger.error(
                "InferenceServer call failed (%s, status %s)",
                type(exc).__name__,
                getattr(exc, "status", None),
            )
            return ""


_singleton_lock = threading.Lock()
_singleton: _Synthesizer | None = None


def resolved_backend_name(config: ResearchConfig) -> str:
    """Name of the backend ``auto`` would pick, without constructing it (for logging)."""
    if config.qa_backend != "auto":
        return config.qa_backend
    if config.qa_inference_url:
        return "inference_server"
    if config.qa_model_gguf_path and importlib.util.find_spec("llama_cpp") is not None:
        return "llama_cpp"
    return "transformers"


def _select_backend(config: ResearchConfig, project_root: Path | None = None) -> _Synthesizer:
    global _singleton
    if _singleton is not None:
        return _singleton

    with _singleton_lock:
        if _singleton is not None:
            return _singleton

        chosen: _Synthesizer
        backend = config.qa_backend
        if backend == "auto":
            # Preferred route: the shared inference server. The URL is only set
            # when the operator deliberately chose it; otherwise the local
            # backends keep working as before.
            if config.qa_inference_url:
                chosen = _InferenceServerSynthesizer(config)
            elif config.qa_model_gguf_path and _llama_cpp_available():
                chosen = _LlamaCppSynthesizer(config)
            else:
                chosen = _QwenSynthesizer(config, project_root)
        elif backend == "inference_server":
            if not config.qa_inference_url:
                raise RuntimeError(
                    "qa_backend=inference_server requires qa_inference_url "
                    "(for example http://127.0.0.1:8005)"
                )
            chosen = _InferenceServerSynthesizer(config)
        elif backend == "llama_cpp":
            chosen = _LlamaCppSynthesizer(config)
        else:
            chosen = _QwenSynthesizer(config, project_root)
        _singleton = chosen
        return chosen


def _llama_cpp_available() -> bool:
    try:
        import llama_cpp  # type: ignore[import-not-found, unused-ignore]  # noqa: F401
    except ImportError:
        return False
    return True


def synthesize(
    question: str,
    hits: list[dict],
    settings: Settings,
    project_root: Path | None = None,
) -> dict:
    """Run synthesis on the retrieved hits.

    Args:
        project_root: base directory for relative paths in settings built in code
            (:func:`~polder_agent_jira.config.load_config` already anchors them).

    Returns:
        ``{'answer': str, 'sources': [...]}``
    """
    messages = message_catalog(settings.language)
    cfg = settings.research
    if not cfg.enabled:
        return {"answer": messages.get("rag.synthesize.disabled"), "sources": []}
    if not hits:
        return {"answer": messages.get("rag.synthesize.no_results"), "sources": []}

    # Drop images that appear all over the corpus (logos, letterheads) before
    # they reach the caller. Query time on purpose, so the threshold is tunable
    # without a re-ingest.
    filter_boilerplate_images(hits, settings, project_root)

    prompt, sources = build_prompt(question, hits, cfg.chunk_char_limit, messages)
    backend = _select_backend(cfg, project_root)
    answer = backend.generate(prompt, cfg.max_new_tokens, stop=stop_sequences(messages))

    # Annotate sources with deep links for the caller. Image source_urls are
    # built here, at query time, from deeplink.attachment_base_url, so a URL
    # change never needs a re-ingest.
    base = settings.deeplink.base_url.rstrip("/")
    attachment_base = settings.deeplink.attachment_base_url
    for s in sources:
        s["url"] = f"{base}/{s['issue_key']}" if s.get("issue_key") else ""
        s["images"] = enrich_images_with_source_url(s.get("images") or [], attachment_base)

    return {"answer": answer, "sources": sources}
