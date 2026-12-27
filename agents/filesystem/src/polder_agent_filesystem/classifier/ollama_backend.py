"""Ollama backend for LLM domain classification."""

import ipaddress
import json
import logging
import os
import urllib.parse
from typing import Any, Literal

from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from polder_agent_filesystem.classifier.busy import is_retryable_at_once
from polder_agent_filesystem.config import ClassifierConfig, message_catalog
from polder_sdk.locale import Catalog
from polder_sdk.net import is_loopback

logger = logging.getLogger("filesystem.classifier.ollama")


def is_local_ollama_host(host: str | None) -> bool:
    """True when ``host`` names this machine as the Ollama client reads it.

    Like the client: an empty value falls back to ``OLLAMA_HOST``, and a value without a host
    (empty, ``:11434``) means 127.0.0.1. The unspecified addresses ``0.0.0.0`` and ``::`` reach
    this machine as well. Anything else counts only when it is loopback.
    """
    effective = (host or os.environ.get("OLLAMA_HOST") or "").strip()
    if not effective:
        return True
    text = effective if "://" in effective else f"http://{effective}"
    try:
        name = urllib.parse.urlsplit(text).hostname
    except ValueError:
        return False
    if not name:
        return True
    try:
        if ipaddress.ip_address(name).is_unspecified:
            return True
    except ValueError:
        pass
    return is_loopback(name)


class OllamaBackend:
    """Classification backend using the Ollama chat API (format=json).

    With ``classifier.structured_output`` on, ``format`` carries a JSON schema
    instead of the bare string ``"json"``, and with a taxonomy passed in the
    schema pins ``domain`` to an enum of the known keys. The decoder can then no longer
    emit a mangled key (for example "FINANCE DEPT" or "FINANSE" for FINANCE) that
    ``DomainClassifier._resolve_key`` has to repair afterwards.

    ``suggested_new_domain`` stays deliberately UNCONSTRAINED: its whole purpose
    is to propose keys that are NOT in the taxonomy yet, so putting it in the
    enum would freeze the taxonomy forever.

    The corrective instruction sent after an unparsable answer comes from the
    message catalog (``classifier.invalid_json_retry``); without a catalog the
    English one is used.
    """

    def __init__(
        self,
        config: ClassifierConfig,
        known_keys: list[str] | None = None,
        catalog: Catalog | None = None,
    ):
        # Deferred import: `import ollama` instantiates a default client whose
        # User-Agent needs platform.machine(). On Windows that is a WMI query
        # which hangs INDEFINITELY when the Winmgmt service is wedged. Keeping
        # it out of module scope means server/pipeline/tests never touch it;
        # only actual LLM classification does (with a log line right before).
        logger.info("Connecting to Ollama at %s (model %s)...", config.ollama_host, config.model)
        import ollama as ollama_lib

        self.config = config
        # trust_env goes to the underlying httpx client. For a local Ollama: no proxy from the
        # environment or the system settings, so the excerpts never leave the machine through a
        # proxy. A remote host is reached through the environment's proxy.
        self._client = ollama_lib.Client(
            host=config.ollama_host, trust_env=not is_local_ollama_host(config.ollama_host)
        )
        self._format = self._build_format(config, known_keys)
        catalog = catalog if catalog is not None else message_catalog()
        self._retry_instruction = catalog.get("classifier.invalid_json_retry")

    @staticmethod
    def _build_format(
        config: ClassifierConfig,
        known_keys: list[str] | None,
        *,
        log: logging.Logger | None = None,
    ) -> Literal["json"] | dict[str, Any]:
        """Return the Ollama ``format`` argument: "json" or a JSON schema.

        ``log`` is the logger of the backend that asks (default: this module's), so the
        structured-output line names the backend actually in use.
        """
        log = log if log is not None else logger
        if not getattr(config, "structured_output", False):
            return "json"
        domain: dict[str, Any] = {"type": "string"}
        if known_keys:
            domain["enum"] = sorted(known_keys)
            log.info("Structured output: `domain` pinned to %d taxonomy keys.", len(known_keys))
        else:
            # An empty enum would allow no answer at all.
            log.warning(
                "classifier.structured_output is on but the taxonomy is empty; "
                "`domain` can be any text."
            )
        return {
            "type": "object",
            "properties": {
                "domain": domain,
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                # NOT enum-constrained on purpose; see the class docstring.
                "suggested_new_domain": {"type": ["string", "null"]},
                "rationale": {"type": "string"},
            },
            "required": ["domain", "confidence"],
        }

    def is_available(self) -> bool:
        """Check if Ollama is reachable and the model is present."""
        try:
            models = self._client.list()
            model_names = [m.model for m in models.models if m.model]
            available = any(self.config.model in name for name in model_names)
            if not available:
                logger.warning(
                    "Model '%s' not found. Available: %s", self.config.model, model_names
                )
            return available
        except Exception:
            logger.error("Ollama not reachable at %s", self.config.ollama_host)
            return False

    def _options(self) -> dict:
        """Sampling options for one call.

        num_ctx is not a detail: leave it out and Ollama loads the model's full
        declared window and sizes the KV cache for OLLAMA_NUM_PARALLEL slots of
        it, which can multiply the memory footprint of the model several times.
        """
        options: dict[str, Any] = {
            "temperature": self.config.temperature,
            "num_predict": self.config.max_tokens,
        }
        num_ctx = getattr(self.config, "num_ctx", 0)
        if num_ctx:
            options["num_ctx"] = num_ctx
        return options

    def _chat(self, system_prompt: str, user_message: str) -> str:
        """One Ollama chat call; returns the raw message content.

        think=False is essential: qwen3 is a hybrid-reasoning model that by
        default emits <think>...</think> tokens before the answer. Those
        tokens count against num_predict, so on a small max_tokens budget the
        model can exhaust it entirely on reasoning and return empty content
        (an "Invalid JSON from LLM: " log line with nothing after the colon).
        Classification doesn't need chain-of-thought.
        """
        response = self._client.chat(
            model=self.config.model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            format=self._format,
            think=False,
            options=self._options(),
        )
        return (response.message.content or "").strip()

    @staticmethod
    def _extract_json(raw_text: str) -> dict[str, Any] | None:
        """Best-effort JSON extraction: direct parse, then fence/prose stripping."""
        text = raw_text.strip()
        if not text:
            return None
        if text.startswith("```"):
            text = text.strip("`")
            if text.lower().startswith("json"):
                text = text[4:]
            text = text.strip()
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            pass
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return None
        return None

    @retry(
        # A busy server is not asked again here: DomainClassifier waits as long as it asks.
        retry=retry_if_exception(is_retryable_at_once),
        stop=stop_after_attempt(4),
        wait=wait_exponential(multiplier=2, min=5, max=60),
        reraise=True,
    )
    def classify(self, system_prompt: str, user_message: str) -> dict[str, Any]:
        """Send a classification request; returns the parsed JSON dict.

        On unparsable output, retries once with an explicit corrective
        instruction before giving up (the outer @retry then still covers
        transport-level failures such as a dropped connection).

        Raises:
            ValueError: the answer is not JSON, also after the corrective retry. The message
                gives only the length of the answer: model output can quote the document. The
                text itself is logged at debug level only.
        """
        raw_text = self._chat(system_prompt, user_message)
        parsed = self._extract_json(raw_text)
        if parsed is not None:
            return parsed

        logger.debug("Unparsable LLM response, retrying with correction: %s", raw_text[:500])
        corrective_message = f"{user_message}\n\n{self._retry_instruction}"
        raw_text = self._chat(system_prompt, corrective_message)
        parsed = self._extract_json(raw_text)
        if parsed is not None:
            return parsed

        logger.debug("Invalid JSON from LLM after correction retry: %s", raw_text[:200])
        raise ValueError(f"LLM returned invalid JSON ({len(raw_text)} characters)")
