"""HTTP client for a local Ollama vision model, used as an OCR second pass.

Agents can run Tesseract as their first, cheap OCR pass. Screenshots of
dialogs, diagrams and low-contrast UI text routinely defeat Tesseract; a
local vision LLM served by Ollama (for example qwen3-vl) reads those far
better. This module is the shared seam for that second pass: plain-stdlib
HTTP against Ollama's ``/api/generate`` endpoint — deliberately no
torch/transformers/faiss and no new dependencies, so importing it can never
drag ML libraries into a pipeline process.

Error handling is a single attempt on purpose: the OCR flows this plugs into
have no retry pattern of their own, and a failed OCR result is deliberately
never cached. Callers catch :class:`VlmOcrError`, log one WARNING, keep the
Tesseract result and move on; the next pipeline run simply tries the second
pass again.

The language of the short image description is a client setting
(``description_language``); the verbatim transcription is always kept in the
language of the image.
"""

from __future__ import annotations

import base64
import http.client
import json
import logging
import urllib.error
import urllib.request
from typing import Any

from polder_sdk.net import direct_opener, is_loopback_url

logger = logging.getLogger(__name__)

# Language the image description is written in unless the caller picks another.
DEFAULT_DESCRIPTION_LANGUAGE = "English"

# Marker that introduces the description line. It stays in English whatever the
# description language, so downstream code can find it with one stable string.
DESCRIPTION_MARKER = "Description: "


def _urlopen(request: urllib.request.Request, timeout: float) -> Any:
    """``urllib.request.urlopen``, without proxies for a local server.

    For a loopback URL (``polder_sdk.net.direct_opener``) the image and its text go to
    the local server only, never to a proxy from the environment or the system
    settings. A remote server is reached through the environment's proxy.
    """
    if is_loopback_url(request.full_url):
        return direct_opener().open(request, timeout=timeout)
    return urllib.request.urlopen(request, timeout=timeout)


def build_ocr_prompt(description_language: str = DEFAULT_DESCRIPTION_LANGUAGE) -> str:
    """Return the prompt sent with every image.

    The verbatim text keeps the image searchable on the words that are actually
    in it; the short description makes diagrams and photos (which carry little
    literal text) findable too. Write the description in the language of your
    corpus and its queries. The language name is upper-cased in the prompt for
    emphasis.

    Args:
        description_language: language of the description, e.g. ``"English"``
            or ``"French"``.

    Raises:
        ValueError: when ``description_language`` is empty or blank.
    """
    language = " ".join(description_language.split()).upper()
    if not language:
        raise ValueError("description_language must not be empty")
    return (
        "Extract all readable text from this image verbatim. "
        f"Then add a one-or-two-sentence description in {language} of what the image "
        "shows (diagram, screenshot, table, photo, ...). "
        "Format: first the verbatim text, then a blank line, then the "
        f"{language} description prefixed with '{DESCRIPTION_MARKER}'. "
        "If the image contains no readable text, output only the description "
        "line. Do not add any other commentary."
    )


# Default prompt (English description), for callers that do not set a language.
VLM_OCR_PROMPT = build_ocr_prompt()


class VlmOcrError(Exception):
    """A VLM OCR call failed (connection, timeout, HTTP error, bad payload).

    Raised for every failure mode of :meth:`VlmOcrClient.extract`, so callers
    need exactly one except-clause to fall back to the Tesseract result.
    """


class VlmOcrClient:
    """Minimal client for OCR through an Ollama-served vision model.

    One instance per configured endpoint; the object is stateless apart from
    its settings, so it is safe to share within a process.
    """

    def __init__(
        self,
        host: str,
        model: str,
        timeout_s: float = 120.0,
        *,
        description_language: str = DEFAULT_DESCRIPTION_LANGUAGE,
    ) -> None:
        """Args:
            host: Ollama base URL, e.g. ``http://localhost:11434``.
            model: vision model tag, e.g. ``qwen3-vl:8b``.
            timeout_s: socket timeout per request (connect + read).
            description_language: language of the short image description the
                model appends after the verbatim text, e.g. ``"French"``.

        Raises:
            ValueError: when ``description_language`` is empty or blank.
        """
        self.host = host.rstrip("/")
        self.model = model
        self.timeout_s = float(timeout_s)
        self.description_language = description_language
        self.prompt = build_ocr_prompt(description_language)

    def extract(self, image_bytes: bytes, image_ext: str = "") -> str:
        """Run the vision model over one image and return its text.

        Args:
            image_bytes: raw image bytes (png/jpg/...). Ollama sniffs the
                format from the bytes themselves.
            image_ext: extension hint ("png", "jpg", ...). Unused by the
                Ollama API today; part of the signature so an alternative
                backend that does need it can slot in without call-site
                changes.

        Returns:
            The model's response text, stripped. May be "" when the model
            genuinely returned nothing.

        Raises:
            VlmOcrError: on connection problems, timeouts, non-2xx responses
                or an unparseable/unexpected response body.
        """
        payload: dict[str, Any] = {
            "model": self.model,
            "prompt": self.prompt,
            "images": [base64.b64encode(image_bytes).decode("ascii")],
            "stream": False,
            # Ignored by non-thinking models; keeps thinking-capable models
            # from spending tokens on reasoning before the transcription.
            "think": False,
            "options": {"temperature": 0},
        }
        request = urllib.request.Request(
            f"{self.host}/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with _urlopen(request, timeout=self.timeout_s) as resp:
                raw = resp.read()
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            # URLError covers HTTPError (non-2xx) and socket timeouts alike.
            raise VlmOcrError(
                f"VLM request to {self.host} (model {self.model}) failed: {exc}"
            ) from exc

        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise VlmOcrError(
                f"VLM at {self.host} returned an unparseable response: {exc}"
            ) from exc

        if not isinstance(data, dict):
            raise VlmOcrError(f"VLM at {self.host} returned {type(data).__name__}, expected object")
        if data.get("error"):
            raise VlmOcrError(f"VLM at {self.host} reported: {data['error']}")
        response = data.get("response")
        if not isinstance(response, str):
            raise VlmOcrError(f"VLM at {self.host} response has no 'response' string field")
        return response.strip()
