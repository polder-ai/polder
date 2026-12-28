"""OpenAI-compatible backend for LLM domain classification (llama-server and alike).

Selected with ``classifier.backend: openai``. It asks the same question as the Ollama backend
(the same system prompt, user message and JSON schema) through ``POST /v1/chat/completions`` on
``classifier.openai_base_url``:

* ``response_format`` carries the schema of ``OllamaBackend._build_format``: a ``json_schema``
  that pins ``domain`` to the taxonomy keys with ``classifier.structured_output`` on, plain
  ``json_object`` with it off.
* ``chat_template_kwargs: {"enable_thinking": false}`` is the counterpart of Ollama's
  ``think=False``: hybrid-reasoning models such as Qwen3 otherwise spend the ``max_tokens``
  budget on ``<think>`` tokens and return no JSON at all. Servers whose template has no such
  switch ignore it.
* There is no ``num_ctx``: llama-server fixes its context window at startup (``--ctx-size``).
* The model name: llama-server serves the one model it was started with and ignores the name in
  the request, so ``classifier.model`` may name another model altogether. On start the backend
  asks ``GET /v1/models`` once and uses the model the server names (:attr:`model_name`) in its
  log line, in the classification cache key, and in the eval report. A server that hosts
  several models and lists ``classifier.model`` selects that one by name, so it stays. When the
  route fails or lists nothing, ``classifier.model`` is used and the log line says so.
  llama-server names its model by its ``--model`` argument, a path that holds the user's
  folders; :func:`model_label` reduces such an id to its file name, so the path stays out of
  logs and reports and moving the models folder does not re-classify.

The request goes through ``polder_sdk.inference_client.InferenceClient``, the platform's shared
client for these servers. Classification excerpts are document content, so the base URL must
be on a loopback host unless ``classifier.openai_allow_remote`` says otherwise. The client
also sends the API key run-all gives its local llama-servers (``POLDER_LLAMA_API_KEY``) to a
loopback base URL, ``GET /v1/models`` included; a remote server never gets it.
"""

from __future__ import annotations

import logging
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import urlparse

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from polder_agent_filesystem.classifier.busy import is_retryable_at_once
from polder_agent_filesystem.classifier.ollama_backend import OllamaBackend
from polder_agent_filesystem.config import ClassifierConfig, message_catalog
from polder_sdk.inference_client import DEFAULT_HEALTH_TIMEOUT_S, InferenceClient
from polder_sdk.locale import Catalog
from polder_sdk.net import is_loopback

logger = logging.getLogger("filesystem.classifier.openai")

#: Name of the schema in ``response_format``; OpenAI requires one, llama-server ignores it.
SCHEMA_NAME = "domain_classification"


def check_base_url(url: str, *, allow_remote: bool) -> str:
    """Return ``url`` when it is an http(s) URL on a loopback host (or remote is allowed).

    Raises:
        ValueError: the URL is not http(s), has no host, or points at a routable host while
            ``allow_remote`` is false.
    """
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"classifier.openai_base_url must be an http(s) URL, got {url!r}")
    if not allow_remote and not is_loopback(parsed.hostname):
        raise ValueError(
            f"classifier.openai_base_url must be on a loopback host (127.0.0.1, ::1, or "
            f"localhost), got {url!r}: classification sends document excerpts to this server. "
            "Set classifier.openai_allow_remote: true to send them to another machine."
        )
    return url


def response_format(fmt: str | dict[str, Any]) -> dict[str, Any]:
    """Translate an Ollama ``format`` value ("json" or a JSON schema) to ``response_format``."""
    if isinstance(fmt, dict):
        return {"type": "json_schema", "json_schema": {"name": SCHEMA_NAME, "schema": fmt}}
    return {"type": "json_object"}


def model_label(raw: str) -> str:
    """The model id a server reports, without the folders when it is a path.

    llama-server reports its ``--model`` argument, often an absolute path under the user's
    profile. A path-like id becomes its file name: absolute on Windows (a drive, UNC, or
    long-path prefix) or POSIX, holding a backslash, starting with ``~``, ``./`` or ``../``, or
    ending in ``.gguf``. Other ids (``qwen3:14b``, ``Qwen/Qwen3-8B``, an alias) stay whole.
    The result is empty for a path without a file name, such as a drive root.
    """
    path_like = (
        PureWindowsPath(raw).is_absolute()
        or PurePosixPath(raw).is_absolute()
        or "\\" in raw
        or raw.startswith(("~", "./", "../"))
        or raw.lower().endswith(".gguf")
    )
    # PureWindowsPath splits on both separators on every platform; Path on Linux would not.
    return PureWindowsPath(raw).name if path_like else raw


class _ExtraBodyClient(InferenceClient):
    """The shared inference client, plus fixed extra fields in every request body.

    ``InferenceClient.chat_completion`` has no parameter for ``response_format`` or
    ``chat_template_kwargs``; every request body passes through ``_named`` on its way out,
    so the fields are added there.
    """

    def __init__(self, *args: Any, extra_body: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._extra_body = extra_body

    def _named(self, body: dict[str, Any]) -> dict[str, Any]:
        return {**super()._named(body), **self._extra_body}

    def served_models(self) -> list[str]:
        """The model ids of ``GET /v1/models``, in the server's order (the health timeout).

        Raises:
            httpx.HTTPError: the server could not be reached or answered with an error.
            ValueError: the answer is not JSON.
        """
        # llama-server asks for its API key on /v1/models as well (only /health is public).
        r = self._client.get(
            f"{self._base_url}/v1/models",
            timeout=DEFAULT_HEALTH_TIMEOUT_S,
            headers=self._headers,
        )
        r.raise_for_status()
        data = r.json()
        entries = data.get("data") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            return []
        ids = (e.get("id") for e in entries if isinstance(e, dict))
        return [i for i in ids if isinstance(i, str) and i.strip()]


class OpenAIBackend:
    """Classification backend for an OpenAI-compatible chat completions server.

    Behaves like ``OllamaBackend``: ``classify`` returns the parsed JSON dict, retries once with
    the catalog's corrective instruction on unparsable output, and retries transport failures
    with the same backoff.
    """

    def __init__(
        self,
        config: ClassifierConfig,
        known_keys: list[str] | None = None,
        catalog: Catalog | None = None,
        *,
        client: httpx.Client | None = None,
    ):
        self.config = config
        self._base_url = check_base_url(
            config.openai_base_url, allow_remote=config.openai_allow_remote
        )
        self._response_format = response_format(
            OllamaBackend._build_format(config, known_keys, log=logger)
        )
        self._client = _ExtraBodyClient(
            self._base_url,
            timeout=config.openai_timeout_s,
            client=client,
            model=config.model,
            extra_body={
                "response_format": self._response_format,
                "chat_template_kwargs": {"enable_thinking": False},
            },
        )
        catalog = catalog if catalog is not None else message_catalog()
        self._retry_instruction = catalog.get("classifier.invalid_json_retry")
        #: The model this backend classifies with: the one the server names (a path reduced
        #: to its file name by :func:`model_label`), else ``classifier.model``. Part of the
        #: classification cache key.
        self.model_name = self._served_model_name()

    def _served_model_name(self) -> str:
        """Ask the server once which model it serves; log the outcome. Never raises."""
        configured = self.config.model
        route = f"{self._base_url.rstrip('/')}/v1/models"
        try:
            served = self._client.served_models()
        except (httpx.HTTPError, ValueError) as exc:
            reason = f"{route} failed ({type(exc).__name__})"
        else:
            if configured in served:
                # A server with several models (LM Studio, vLLM, Ollama) selects one by name.
                raw = configured
            elif served:
                # llama-server: one model, whatever the request names.
                raw = served[0]
            else:
                raw = ""
            # The raw id can be a path into the user's profile: never log it, at any level.
            name = model_label(raw)
            if name:
                logger.info(
                    "Classifier backend: OpenAI-compatible server at %s (model %s, as the "
                    "server reports)",
                    self._base_url,
                    name,
                )
                return name
            if raw:
                reason = f"{route} names a path without a file name"
            else:
                reason = f"{route} lists no model"
        logger.warning(
            "Classifier backend: OpenAI-compatible server at %s (model %s from classifier.model: "
            "%s, so a model change on the server goes unnoticed by the classification cache)",
            self._base_url,
            configured,
            reason,
        )
        return configured

    def close(self) -> None:
        """Close the HTTP client when this backend created it."""
        self._client.close()

    def is_available(self) -> bool:
        """True when the server answers its health route. Never raises."""
        available = self._client.health()
        if not available:
            logger.error("Classifier inference server not reachable at %s", self._base_url)
        return available

    def _chat(self, system_prompt: str, user_message: str) -> str:
        """One chat completion; returns the raw message content."""
        text = self._client.chat_completion(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            max_tokens=self.config.max_tokens,
            temperature=self.config.temperature,
        )
        return text.strip()

    @retry(
        # A busy server is not asked again here: DomainClassifier waits as long as it asks.
        retry=retry_if_exception(is_retryable_at_once),
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=2, min=5, max=60),
        reraise=True,
    )
    def classify(self, system_prompt: str, user_message: str) -> dict[str, Any]:
        """Send a classification request; returns the parsed JSON dict.

        Raises:
            ValueError: the answer is not JSON, also after the corrective retry. The message
                gives only the length of the answer: model output can quote the document.
            polder_sdk.inference_client.InferenceError: the server answered with an error.
            httpx.HTTPError: the server could not be reached.
        """
        raw_text = self._chat(system_prompt, user_message)
        parsed = OllamaBackend._extract_json(raw_text)
        if parsed is not None:
            return parsed

        logger.debug("Unparsable LLM response, retrying with correction: %s", raw_text[:500])
        raw_text = self._chat(system_prompt, f"{user_message}\n\n{self._retry_instruction}")
        parsed = OllamaBackend._extract_json(raw_text)
        if parsed is not None:
            return parsed

        logger.debug("Invalid JSON from LLM after correction retry: %s", raw_text[:200])
        raise ValueError(f"LLM returned invalid JSON ({len(raw_text)} characters)")
