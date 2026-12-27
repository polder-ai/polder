"""Settings of the fusion service.

Precedence, highest first: environment variables with the prefix ``POLDER_FUSION_``, the
``fusion`` block of the active system profile (``POLDER_PROFILE``, see :class:`_ProfileSource`),
the ``fusion`` section of the platform config file (see :mod:`polder_sdk.platform_config`), and
the defaults below. The section uses camelCase keys like the other sections, because the API gateway
reads the same file; they map onto the snake_case fields here (``inferenceUrl`` ->
``inference_url``), and snake_case spellings are accepted too. An unknown key or an invalid
value stops the service at startup.

``language`` is shared: ``fusion.language`` (or ``POLDER_FUSION_LANGUAGE``) applies to this service
first, but the API gateway refuses to start when it differs from the platform-wide ``language``
(issue #461), so the two never disagree; without it the service follows the platform-wide
``language`` at the top level of the file (or ``POLDER_LANGUAGE``), which the API gateway reads
too, and else ``en``. A request's
``language``, which the gateway sends while an admin has saved one in the web app, wins over all
of these for that request (see ``schema.FusionRequest``).

The assistant persona is shared too, as its own top-level section ``assistant`` (``name``,
``gender``) that the API gateway reads as well: :class:`AssistantSettings`, with the environment
variables ``POLDER_ASSISTANT_NAME`` and ``POLDER_ASSISTANT_GENDER``. It is not part of
:class:`FusionSettings`, so ``fusion.assistant`` is an unknown key like any other.

Both network settings are loopback-only. The service has no authentication of its own, so it
never binds to a routable interface, and its prompts carry retrieved content, so it only talks
to an inference server on the same machine.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic.alias_generators import to_snake
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from polder_sdk.locale import DEFAULT_LANGUAGE, load_catalog
from polder_sdk.net import is_loopback as is_loopback  # re-exported for existing callers
from polder_sdk.platform_config import load_section, load_value
from polder_sdk.profile import FUSION_KEYS, FUSION_PROFILE_BLOCK, load_active_profile

from .persona import (
    DEFAULT_ASSISTANT_GENDER,
    DEFAULT_ASSISTANT_NAME,
    AssistantGender,
    normalize_assistant_name,
)

logger = logging.getLogger(__name__)

SECTION = "fusion"
#: Platform-wide assistant persona: a top-level section of the platform config.
ASSISTANT_SECTION = "assistant"
#: Platform-wide language: a top-level key of the platform config, and its environment variable.
SHARED_LANGUAGE_KEY = "language"
SHARED_LANGUAGE_ENV = "POLDER_LANGUAGE"
#: Package that ships the message catalogs (``locales/<language>/fusion.yaml``).
CATALOG_PACKAGE = "polder_fusion"


class _PlatformSectionSource(PydanticBaseSettingsSource):
    """Settings source backed by one section of the platform config file (``fusion`` by default)."""

    def __init__(self, settings_cls: type[BaseSettings], section: str = SECTION) -> None:
        super().__init__(settings_cls)
        self._values = {to_snake(str(key)): value for key, value in load_section(section).items()}

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._values.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        # Unknown keys are passed on on purpose: ``extra="forbid"`` turns them into an error.
        return dict(self._values)


class _SharedLanguageSource(PydanticBaseSettingsSource):
    """The platform-wide ``language``: ``POLDER_LANGUAGE``, else the top-level file key.

    Last in the source order, so ``fusion.language`` and ``POLDER_FUSION_LANGUAGE`` win over it.
    """

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        value = os.environ.get(SHARED_LANGUAGE_ENV) or load_value(SHARED_LANGUAGE_KEY)
        self._values = {} if value is None else {"language": value}

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._values.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._values)


class _ProfileSource(PydanticBaseSettingsSource):
    """The ``fusion`` block of the active system profile (``profile.fusion`` in its YAML).

    A profile is an overlay on the base configuration, as for the agents: it wins over the
    ``fusion`` section of the file, and the environment wins over it. It only holds the keys
    :data:`polder_sdk.profile.FUSION_KEYS` allows (validated when the profile loads), so a
    profile with a larger context can bring the context budget and the answer length that match it
    (#381). No profile, or one without the block: nothing.
    """

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        profile = load_active_profile()
        block = profile.runtime.get(FUSION_PROFILE_BLOCK) if profile is not None else None
        self._values = dict(block) if isinstance(block, dict) else {}

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._values.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self._values)


class FusionSettings(BaseSettings):
    """Runtime configuration of the fusion service."""

    model_config = SettingsConfigDict(
        env_prefix="POLDER_FUSION_",
        env_file=None,
        extra="forbid",
        protected_namespaces=(),
    )

    # Bind address; loopback only, enforced by the validator below.
    host: str = "127.0.0.1"
    port: int = Field(default=8001, ge=1, le=65535)
    # Language of the system prompt and fixed answer texts (a catalog in ``locales/``). Unset:
    # the platform-wide ``language`` (see _SharedLanguageSource), else the default. A request's
    # ``language`` (saved by an admin, sent by the gateway) wins for that request.
    language: str = DEFAULT_LANGUAGE

    # OpenAI-compatible inference server (llama.cpp-server, Ollama, LM Studio, vLLM, ...).
    inference_url: str = "http://127.0.0.1:8005"
    # Sent as the request's ``model`` field. Empty: omitted, so the server uses its loaded model
    # (enough for llama.cpp-server; servers that host several models need a name).
    inference_model: str = ""
    # Read timeout: the longest silence allowed from the inference server.
    inference_timeout_s: float = Field(default=120.0, gt=0)
    # "chat": POST /v1/chat/completions with a system and a user message, so the server applies
    # the model's chat template. "completion": POST /v1/completions with one raw prompt that ends
    # in "<answer>", kept as a fallback for models without a usable chat template.
    inference_mode: Literal["chat", "completion"] = "chat"

    # Maximum tokens the model may generate per answer. A profile with a larger context sets its
    # own value (``profile.fusion.max_tokens``, see _ProfileSource), kept with
    # ``context_budget_tokens`` inside ``ctx_size``.
    max_tokens: int = Field(default=1024, ge=1)
    # Sampling temperature of the answer. Grounded answers want a low value: the model should
    # restate the snippets and cite them, not vary its wording or skip a citation. The request
    # value overrides llama-server's ``--temp``.
    temperature: float = Field(default=0.1, ge=0.0, le=2.0)
    # Sampling seed for reproducible runs (for example the evaluation set). ``None``: not sent,
    # the server picks one.
    seed: int | None = None
    # Approximate token budget per snippet; longer snippet texts are truncated.
    token_budget_per_source: int = Field(default=2000, ge=1)
    # The shortest excerpt a snippet is cut to (#381), in estimated tokens. When the snippets'
    # share of ``context_budget_tokens`` would leave each less than this, the lowest-ranked
    # snippets (the end of the request's list) are left out of the prompt instead, and the
    # response names them in ``droppedSnippetIds``. Never more than ``token_budget_per_source``.
    # 1 turns dropping off: every snippet is cut as short as the budget needs.
    min_token_budget_per_source: int = Field(default=200, ge=1)
    # Estimated token budget of the whole prompt (#318): the system prompt, the snippet
    # envelopes, the previous answer, and the question are counted first; the snippets share
    # the rest (at least half), each at most ``token_budget_per_source``. Keep it below the
    # model's context (``ctx_size``) minus ``max_tokens``, with a margin: the estimate errs on the
    # high side for prose and tables, but emoji, rare CJK, or base64 can take more tokens. 6000
    # fits ``ctx_size`` 8192 with ``max_tokens`` 1024: 6000 of the 7168 tokens left after the
    # answer, so about 16% stays as margin. A profile with a larger context sets its own value
    # (``profile.fusion.context_budget_tokens``, see _ProfileSource). A prompt the server still
    # refuses is retried with shorter snippets.
    context_budget_tokens: int = Field(default=6000, ge=1)
    # How many answers the model writes at the same time (#529). With an active system profile never
    # more than its ``llama.parallel`` (see answer_limit); a profile can set it
    # (``profile.fusion.max_concurrent_answers``). Two at once share the hardware: the second
    # starts sooner, both write slower.
    max_concurrent_answers: int = Field(default=1, ge=1)
    # How many more requests may wait for a place (#300). The next one is refused with a 429 and a
    # ``Retry-After``. 0: nobody waits.
    max_queued_answers: int = Field(default=8, ge=0)
    # Longest wait for a place (seconds), and never more than half of the request's time.
    queue_timeout_s: float = Field(default=300.0, gt=0, allow_inf_nan=False)
    # Most time one request may take (seconds), waiting included; a request's ``timeoutMs`` can
    # only shorten it. Next to ``inference_timeout_s``, which bounds the silence between two tokens.
    request_deadline_s: float = Field(default=600.0, gt=0, allow_inf_nan=False)
    # Delays between inference-server probes at startup (seconds). The server may still be
    # loading its model when every service starts at once; afterwards each request re-probes.
    startup_probe_delays_s: list[float] = Field(default=[1.0, 2.0, 4.0, 8.0, 8.0, 8.0, 8.0])

    # Relevance gate: when the best cross-encoder score among the snippets (``rerankScore`` in a
    # snippet's metadata) is below this value, the fixed abstain answer is returned without
    # asking the model. The scale depends on the rerank model and the corpus, so there is no
    # safe default. None disables the gate, and so does a request without rerank scores.
    min_rerank_score: float | None = Field(default=None, allow_inf_nan=False)

    @field_validator("host")
    @classmethod
    def _host_is_loopback(cls, value: str) -> str:
        if not is_loopback(value):
            raise ValueError(
                f"host must be a loopback address (127.0.0.1, ::1, or localhost), got {value!r}: "
                "the fusion service has no authentication and must stay behind the API gateway"
            )
        return value

    @field_validator("inference_url")
    @classmethod
    def _inference_url_is_loopback(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not is_loopback(parsed.hostname):
            raise ValueError(
                f"inference_url must be an http(s) URL on a loopback host, got {value!r}: "
                "fusion prompts carry retrieved content, which must not leave this machine"
            )
        return value

    @field_validator("language")
    @classmethod
    def _language_has_catalog(cls, value: str) -> str:
        try:
            load_catalog(CATALOG_PACKAGE, value)
        except FileNotFoundError as exc:
            raise ValueError(f"no message catalog for language {value!r}") from exc
        return value

    @field_validator("startup_probe_delays_s")
    @classmethod
    def _delays_not_negative(cls, value: list[float]) -> list[float]:
        if any(delay < 0 for delay in value):
            raise ValueError("startup_probe_delays_s must not contain negative delays")
        return value

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Environment, then the profile, then the file; the platform-wide language comes last."""
        return (
            init_settings,
            env_settings,
            _ProfileSource(settings_cls),
            _PlatformSectionSource(settings_cls),
            _SharedLanguageSource(settings_cls),
        )


def get_settings() -> FusionSettings:
    """Build a fresh settings instance (cheap; no global cache by design)."""
    return FusionSettings()


def answer_limit(settings: FusionSettings) -> int:
    """How many answers may run at once: ``max_concurrent_answers``, within the profile's slots.

    With an active system profile at most its ``llama.parallel``, the slots its inference server
    starts with, and 1 when the profile does not set that key: llama.cpp's own slots then share one
    context, which holds one full prompt and answer. An answer beyond the slots would only wait in
    the inference server, where nobody sees the queue. Without a profile the setting counts as it
    is. Logs the result once, at startup.
    """
    wanted = settings.max_concurrent_answers
    profile = load_active_profile()
    if profile is None:
        limit = wanted
    else:
        llama = profile.runtime.get("llama")
        slots = llama.get("parallel") if isinstance(llama, dict) else None
        if not isinstance(slots, int) or isinstance(slots, bool) or slots < 1:
            slots = 1
        limit = min(wanted, slots)
        if limit < wanted:
            logger.warning(
                "fusion.maxConcurrentAnswers %d is limited to %d, the inference slots "
                "(llama.parallel) of profile %s",
                wanted,
                limit,
                profile.id,
            )
    logger.info(
        "fusion_answer_limit",
        extra={"max_concurrent_answers": limit, "max_queued_answers": settings.max_queued_answers},
    )
    return limit


def log_profile_overrides(settings: FusionSettings) -> None:
    """Log, once at startup, each profile value that replaces a different ``polder.yaml`` value.

    A profile overlays the ``fusion`` section silently otherwise (#381), and an admin who set
    ``fusion.contextBudgetTokens`` or ``maxTokens`` in the file would not see why it does not
    apply. One line per key, with the profile id, the key and the two numbers only. Nothing when
    the environment sets the key (it wins over both), when the file does not set it, or when the
    values agree.
    """
    profile = load_active_profile()
    block = profile.runtime.get(FUSION_PROFILE_BLOCK) if profile is not None else None
    if profile is None or not isinstance(block, dict):
        return
    in_file = {to_snake(str(key)): value for key, value in load_section(SECTION).items()}
    prefix = str(settings.model_config.get("env_prefix", ""))
    for key in FUSION_KEYS:
        ours = block.get(key)
        theirs = in_file.get(key)
        if ours is None or theirs is None or theirs == ours:
            continue
        if os.environ.get(f"{prefix}{key.upper()}"):
            continue
        if getattr(settings, key, None) != ours:
            continue
        # The file's value is never validated while the profile wins: show a number only.
        shown = str(theirs) if isinstance(theirs, int) and not isinstance(theirs, bool) else "value"
        logger.info("profile %s sets %s=%d over polder.yaml's %s", profile.id, key, ours, shown)


class AssistantSettings(BaseSettings):
    """The platform-wide assistant persona: the top-level ``assistant`` section.

    Precedence, highest first: ``POLDER_ASSISTANT_NAME`` / ``POLDER_ASSISTANT_GENDER``, the
    section, the defaults. A key set to null and an empty variable count as unset, as in the API
    gateway. An unknown key or an invalid value stops the service at startup.
    """

    model_config = SettingsConfigDict(
        env_prefix="POLDER_ASSISTANT_",
        env_file=None,
        env_ignore_empty=True,
        extra="forbid",
    )

    # The name the assistant gives when asked, and the one the system prompt introduces when a
    # request carries no persona. Validated by persona.normalize_assistant_name.
    name: str = DEFAULT_ASSISTANT_NAME
    # Grammatical gender for UI texts that need one (none do yet). Never part of a prompt.
    gender: AssistantGender = DEFAULT_ASSISTANT_GENDER

    @field_validator("name")
    @classmethod
    def _name_is_valid(cls, value: str) -> str:
        return normalize_assistant_name(value)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Environment variables win over the ``assistant`` section of the file."""
        return (init_settings, env_settings, _AssistantSectionSource(settings_cls))


class _AssistantSectionSource(_PlatformSectionSource):
    """The ``assistant`` section, without null values (they read as unset)."""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls, ASSISTANT_SECTION)
        self._values = {key: value for key, value in self._values.items() if value is not None}


def get_assistant_settings() -> AssistantSettings:
    """Build a fresh assistant-persona instance (no global cache, like :func:`get_settings`)."""
    return AssistantSettings()
