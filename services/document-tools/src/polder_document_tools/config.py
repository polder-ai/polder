"""Settings of the document-tools service.

Precedence, highest first: environment variables with the prefix ``POLDER_DOCUMENT_TOOLS_``, the
``documentTools`` section of the platform config file (see :mod:`polder_sdk.platform_config`),
and the defaults below. The section uses camelCase keys because the API gateway reads the same
file; they map onto the snake_case fields here (``maxFileSizeMb`` -> ``max_file_size_mb``).

List values in environment variables are JSON, for example
``POLDER_DOCUMENT_TOOLS_ALLOWED_MIME_TYPES='["application/pdf"]'`` or
``POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS='["pdf-info", "pdf-origin"]'``.
"""

from __future__ import annotations

from typing import Any

from pydantic import Field, field_validator
from pydantic.alias_generators import to_snake
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from polder_sdk.imageguard import MAX_PIXELS_DEFAULT
from polder_sdk.net import require_loopback as _require_loopback
from polder_sdk.platform_config import load_section

SECTION = "documentTools"


def require_loopback(host: str) -> str:
    """Return ``host`` if it is a loopback address; raise ``ValueError`` otherwise."""
    return _require_loopback(host, "document tools")


class _PlatformSectionSource(PydanticBaseSettingsSource):
    """Settings source backed by this service's section of the platform config file."""

    def __init__(self, settings_cls: type[BaseSettings]) -> None:
        super().__init__(settings_cls)
        self._values = {to_snake(key): value for key, value in load_section(SECTION).items()}

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self._values.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return {
            name: self._values[name]
            for name in self.settings_cls.model_fields
            if name in self._values
        }


class DocumentToolsSettings(BaseSettings):
    """Runtime configuration of the document-tools service."""

    model_config = SettingsConfigDict(
        env_prefix="POLDER_DOCUMENT_TOOLS_",
        env_file=None,
        extra="ignore",
    )

    # Loopback only; enforced by the validator below.
    host: str = "127.0.0.1"
    port: int = Field(default=8007, ge=1, le=65535)
    max_file_size_mb: int = Field(default=25, ge=1)
    allowed_mime_types: list[str] = Field(default_factory=lambda: ["application/pdf"], min_length=1)
    job_retention_minutes: int = Field(default=30, ge=0)
    # The janitor wakes up at least this often, so retention never lags by more than this.
    janitor_interval_seconds: int = Field(default=30, ge=1)
    # Directory for uploads while a job runs. Empty = a private temporary directory that is
    # created at startup and removed at shutdown.
    upload_dir: str = ""
    # Language of tool labels and descriptions: selects locales/<language>/ in this package.
    language: str = Field(default="en", pattern=r"^[A-Za-z]{2,3}([_-][A-Za-z0-9]+)?$")
    # Pages of an uploaded PDF the extractor reads; later pages are ignored. The filesystem
    # agent's PDF parser has the same default.
    max_pages: int = Field(default=200, ge=1)
    # Largest page render, in pixels, that OCR decodes; a bigger page is skipped. 0 = no limit.
    max_render_pixels: int = Field(default=MAX_PIXELS_DEFAULT, ge=0)
    # Tesseract program for OCR: an absolute path or a name looked up on PATH. Empty = the one in
    # the Polder bundle, else the one on PATH.
    tesseract_path: str = ""
    # Wall-clock limit of one job; a job that runs longer is marked failed.
    job_timeout_seconds: int = Field(default=300, ge=1)
    # Ids of the registered tools to offer, in picker order. An unknown id fails at startup.
    # pdf-origin (countries of origin and dispatch in trade documents) is an optional example.
    enabled_tools: list[str] = Field(default_factory=lambda: ["pdf-info"])

    @field_validator("host")
    @classmethod
    def _host_is_loopback(cls, value: str) -> str:
        return require_loopback(value)

    @property
    def max_file_size_bytes(self) -> int:
        return self.max_file_size_mb * 1024 * 1024

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Environment variables win over the platform config file."""
        return (init_settings, env_settings, _PlatformSectionSource(settings_cls))


def get_settings() -> DocumentToolsSettings:
    """Build a fresh settings instance (cheap; no global cache by design)."""
    return DocumentToolsSettings()
