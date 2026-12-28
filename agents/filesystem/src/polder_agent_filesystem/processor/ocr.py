"""Offline OCR fallback (Tesseract via pytesseract) for image-only documents.

Invoked by parser_registry only where the normal extraction chain produced no
text: scanned PDFs, vector-only PDFs (text converted to curves), scanned pages in
a PDF with text, and docx/xlsx files whose content is embedded screenshots.
Engine availability is probed once per process and cached; a missing Tesseract
binary logs a single warning and disables OCR for the run instead of failing the
pipeline.

The program is looked up in this order: ``parsers.ocr.tesseract_path``, the Tesseract a Polder
bundle ships (with its own language data), ``PATH`` (``polder_sdk.tesseract``).
Of ``parsers.ocr.languages`` the installed ones are used; one warning names the others.

Install (operator of a source checkout, one-time): install the Tesseract binary with your
platform's package manager, then add the traineddata files for every language listed in
``parsers.ocr.languages`` (https://github.com/tesseract-ocr/tessdata_fast, or
tessdata_best for higher accuracy). If the binary is not on PATH, point
``parsers.ocr.tesseract_path`` at it.

OCR is slow, so a parse gives it a time budget (:func:`parse_deadline`): once that is used up no
further image is read, and the text found so far is kept instead of losing the file to the hard
limit (``parsers.file_timeout_s``).
"""

import contextlib
import io
import logging
import os
import re
import threading
import time
from collections.abc import Iterator, Sequence
from contextvars import ContextVar
from typing import Any

from polder_agent_filesystem.config import OcrConfig
from polder_sdk.imageguard import MAX_PIXELS_DEFAULT, REASON_MAX_PIXELS, probe_pixels
from polder_sdk.tesseract import find_tesseract
from polder_sdk.vlm_ocr import VlmOcrClient, VlmOcrError

logger = logging.getLogger("filesystem.ocr")

# Tesseract flags used for every image. A named constant because it is part of
# the OCR cache fingerprint below: changing the flags here has to invalidate
# cached text, not silently keep serving output produced with the old ones.
TESSERACT_CONFIG = "--oem 1 --psm 3"

_engine: "TesseractOcr | _NullOcr | None" = None
_engine_lock = threading.Lock()

_vlm_client: VlmOcrClient | None = None
_vlm_client_lock = threading.Lock()

#: ``time.monotonic()`` after which the current parse starts no more tables or OCR.
_deadline: ContextVar[float | None] = ContextVar("parse_deadline", default=None)

#: A language Tesseract lists by this name; ``script/Latin`` is listed in another way on Windows.
_LISTED_LANGUAGE = re.compile(r"[a-z_]+")

#: How long :func:`ocr_status` waits for the first answer of Tesseract. A caller of GET /status
#: gives up after a few seconds.
_STATUS_WAIT_S = 1.0


@contextlib.contextmanager
def parse_deadline(seconds: float) -> Iterator[None]:
    """Give the parse inside this block ``seconds`` for its optional, slow steps."""
    token = _deadline.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        _deadline.reset(token)


def deadline_passed() -> bool:
    """True when the current parse has used up its time for tables and OCR."""
    deadline = _deadline.get()
    return deadline is not None and time.monotonic() >= deadline


def _call_timeout(configured: float) -> float:
    """``configured``, or the time left when that is less (at least a second: 0 means no limit)."""
    deadline = _deadline.get()
    if deadline is None:
        return configured
    left = max(1.0, deadline - time.monotonic())
    return min(configured, left) if configured > 0 else left


def ocr_params_fingerprint(
    config: OcrConfig, dpi: int | None = None, languages: Sequence[str] | None = None
) -> str:
    """Opaque fingerprint of the settings that decide an OCR result.

    Handed to ``MediaStore.get_ocr``/``put_ocr``: cached text whose fingerprint
    differs from the current one counts as absent, so editing
    ``parsers.ocr.languages`` in config.yaml actually takes effect instead of
    being masked by the cache forever.

    ``dpi`` belongs in the fingerprint only when the caller RENDERS the image
    itself (PDF pages). OCR over already-stored image bytes is
    resolution-independent, and folding dpi in there would throw the whole
    cache away every time an unrelated render setting is tuned.

    ``languages`` are the ones the engine really uses (``TesseractOcr.languages``): text read
    without the Dutch data is read again once that is installed. Default: all configured ones.

    The VLM second pass joins the fingerprint ONLY while it is enabled: text
    produced by (or vetted against) the vision model is not interchangeable
    with plain Tesseract output, but with ``vlm_enabled: false`` the
    fingerprint stays byte-identical to what it was before the VLM existed —
    flipping the flag is what invalidates the cache, merely shipping the
    feature must not.
    """
    parts = [config.engine, "+".join(languages or config.languages), TESSERACT_CONFIG]
    if dpi is not None:
        parts.append(f"dpi={dpi}")
    if getattr(config, "vlm_enabled", False):
        parts.append(f"vlm|{config.vlm_model}|{config.vlm_min_tesseract_chars}")
    return "|".join(parts)


def _grayscale(image: Any) -> Any:
    """The picture in gray without its file format, so pytesseract hands it over as a PNG.

    The Tesseract of the bundle reads PNG only, and pytesseract otherwise writes the format the
    image came in (JPEG, GIF, TIFF). Transparent parts become white, as pytesseract does itself.
    """
    from PIL import Image

    if "A" in image.getbands() or "transparency" in image.info:
        rgba = image.convert("RGBA")
        page = Image.new("RGB", rgba.size, "white")
        page.paste(rgba, (0, 0), rgba.getchannel("A"))
        image = page
    elif image.mode.startswith("I;16"):
        # 16 bits per pixel: convert("L") would clip everything above 255 to white.
        image = image.convert("I").point(lambda value: value * (1 / 256))
    gray = image.convert("L")
    gray.format = None
    return gray


class TesseractOcr:
    """Thin pytesseract wrapper with cached availability probing."""

    def __init__(self, config: OcrConfig):
        self.config = config
        self._available: bool | None = None
        self._probe_lock = threading.Lock()
        self._prober: threading.Thread | None = None
        self._tesseract = find_tesseract(config.tesseract_path)
        #: The configured languages that are installed; all of them until ``available()`` ran.
        self.languages: list[str] = list(config.languages)

    def _command(self) -> str:
        """The program to run."""
        return self._tesseract.command

    def _selected(self, pytesseract: Any) -> contextlib.AbstractContextManager[None]:
        # One thread per Tesseract process: with parallel parse workers, OpenMP threads only
        # oversubscribe the CPU. A value the user set wins. Scoped: a lasting OMP_THREAD_LIMIT
        # overrides OMP_NUM_THREADS in the embed rebuild and caps torch to one thread (OMP
        # warning #96).
        threads = os.environ.get("OMP_THREAD_LIMIT", "1")
        return self._tesseract.selected(pytesseract, OMP_THREAD_LIMIT=threads)

    def _probe(self) -> bool:
        """Run the program once for its version and its languages, within ``timeout_s`` each."""
        import pytesseract  # noqa: F401 - an optional extra: without it there is no OCR

        version = self._tesseract.version(self.config.timeout_s)
        installed = self._tesseract.languages(self.config.timeout_s)
        wanted = [part for name in self.config.languages for part in name.split("+") if part]
        usable = [n for n in wanted if n in installed or not _LISTED_LANGUAGE.fullmatch(n)]
        missing = [name for name in wanted if name not in usable]
        if not usable:
            logger.warning(
                "OCR enabled but Tesseract has no language data for any of parsers.ocr.languages "
                "(%s). Skipping OCR this run. Install the traineddata files for them.",
                "+".join(wanted) or "none configured",
            )
            return False
        if missing:
            logger.warning(
                "Tesseract has no language data for %s (parsers.ocr.languages): OCR reads with "
                "%s only. Install the traineddata files, or remove the language from config.yaml.",
                "+".join(missing),
                "+".join(usable),
            )
        self.languages = usable
        logger.info("OCR engine ready: tesseract %s (languages: %s)", version, "+".join(usable))
        return True

    def available(self) -> bool:
        """Probe the Tesseract binary once; warn (not fail) when missing."""
        with self._probe_lock:
            if self._available is None:
                try:
                    self._available = self._probe()
                except Exception as e:
                    logger.warning(
                        "OCR enabled but Tesseract is not available (%s). Skipping OCR "
                        "this run. Install Tesseract plus the traineddata files for the "
                        "configured languages, or set parsers.ocr.tesseract_path in "
                        "config.yaml.",
                        e,
                    )
                    self._available = False
            return self._available

    def available_within(self, wait_s: float) -> bool | None:
        """:meth:`available`, or None when the answer is not there after ``wait_s`` seconds.

        The program is started in a thread of its own, once; a later call has the answer.
        """
        if self._available is None:
            with _engine_lock:
                if self._prober is None:
                    self._prober = threading.Thread(
                        target=self.available, name="ocr-probe", daemon=True
                    )
                    self._prober.start()
            self._prober.join(wait_s)
        return self._available

    def image_to_text(self, image) -> str:
        """OCR one PIL image; returns '' on any per-image failure."""
        import pytesseract

        try:
            with self._selected(pytesseract):
                text = pytesseract.image_to_string(
                    _grayscale(image),
                    lang="+".join(self.languages),
                    config=TESSERACT_CONFIG,
                    timeout=_call_timeout(self.config.timeout_s),
                )
        except Exception as e:
            logger.debug("OCR failed on image: %s", e)
            return ""
        return text.strip()

    def image_bytes_to_text(self, data: bytes) -> str:
        """OCR raw image bytes (png/jpg/...); returns '' when unreadable.

        The pixel guard sits in hybrid_image_bytes_to_text, the only caller —
        keeping it out of this signature leaves the duck-typed engine contract
        (get_ocr_engine may return any object with these two methods) intact.
        """
        from PIL import Image

        try:
            with Image.open(io.BytesIO(data)) as img:
                return self.image_to_text(img)
        except Exception as e:
            logger.debug("Cannot open embedded image for OCR: %s", e)
            return ""


class _NullOcr:
    """Placeholder for unsupported engine names — never available."""

    def available(self) -> bool:
        return False


def get_ocr_engine(config: OcrConfig):
    """Return the process-wide OCR engine, or None when OCR is disabled."""
    global _engine
    if not config.enabled:
        return None
    with _engine_lock:
        if _engine is None:
            if config.engine == "tesseract":
                _engine = TesseractOcr(config)
            else:
                logger.warning("Unsupported OCR engine '%s' — OCR disabled", config.engine)
                _engine = _NullOcr()
    return _engine


def ocr_available(config: OcrConfig) -> bool:
    """Whether this process can read scans: OCR is on, the program runs, and it has the data of at
    least one configured language. The program is started once per process; the answer is kept."""
    engine = get_ocr_engine(config)
    return engine is not None and engine.available()


def ocr_status(config: OcrConfig, wait_s: float = _STATUS_WAIT_S) -> bool | None:
    """:func:`ocr_available` for a caller that cannot wait: None while Tesseract still starts.

    The first start can take long (a virus scanner, a slow disk).
    """
    engine = get_ocr_engine(config)
    return engine.available_within(wait_s) if isinstance(engine, TesseractOcr) else False


def ocr_languages(config: OcrConfig) -> str | None:
    """The languages scans are read in now, sorted (``eng+nld``); None without OCR."""
    engine = get_ocr_engine(config)
    if engine is None or not engine.available():
        return None
    return "+".join(sorted(set(getattr(engine, "languages", config.languages))))


def get_vlm_client(config: OcrConfig) -> VlmOcrClient | None:
    """Process-wide VLM client for the second pass, or None when disabled.

    The client itself is a stateless stdlib-HTTP wrapper
    (``polder_sdk.vlm_ocr``), cached here only to keep the construction out of
    the per-image hot path. No availability probing: a dead Ollama endpoint
    surfaces as a VlmOcrError per image, which the hybrid pass degrades to a
    WARNING.
    """
    global _vlm_client
    if not getattr(config, "vlm_enabled", False):
        return None
    with _vlm_client_lock:
        if _vlm_client is None:
            _vlm_client = VlmOcrClient(
                host=config.vlm_host,
                model=config.vlm_model,
                timeout_s=config.vlm_timeout_s,
                description_language=config.vlm_description_language,
            )
    return _vlm_client


def _too_many_pixels(data: bytes, max_pixels: int | None) -> bool:
    """True when decoding these bytes would cost more memory than we allow.

    Matters most on the OCR-only fallback for containers without a text layer:
    those bytes come straight out of the zip and never passed ``_accept_image``,
    so nothing else stands between a 100 MP page scan and a pytesseract call
    that materialises it in memory.

    Only the oversized verdict from ``polder_sdk.imageguard`` is acted on; an
    undecodable one falls through to the decode, which fails on the same bytes
    and already yields "". None means the shared default ceiling.
    """
    ceiling = MAX_PIXELS_DEFAULT if max_pixels is None else max_pixels
    probe = probe_pixels(data, max_pixels=ceiling)
    if probe.reason != REASON_MAX_PIXELS:
        return False
    logger.warning("OCR skipped: too many pixels | bytes=%d | dims=%s", len(data), probe.describe())
    return True


def hybrid_image_bytes_to_text(
    engine,
    config: OcrConfig | None,
    data: bytes,
    ext: str = "png",
    client=None,
    max_pixels: int | None = None,
) -> tuple[str, bool]:
    """Tesseract first, optional VLM second pass where Tesseract fails.

    The second pass runs only when the VLM is enabled AND the stripped
    Tesseract result is shorter than ``vlm_min_tesseract_chars`` — the cheap
    engine keeps handling the bulk of the corpus, the expensive model only
    sees the images Tesseract could not read.

    Returns:
        ``(text, cache_ok)``. ``cache_ok`` is False when the parse is out of time (see
        :func:`parse_deadline`; the text is then "", also for a call the deadline cut short)
        and when the VLM pass was needed but failed: the Tesseract text is still returned so the
        marker keeps whatever was readable, but callers must NOT cache it —
        caching would pin the poor result under the vlm-enabled fingerprint
        and the second pass would never be retried (same rule as "a failed
        OCR run is never cached").

    The pixel guard runs HERE rather than only inside the engine, because a
    refusal must also skip the VLM: an empty Tesseract result is exactly what
    triggers the second pass, which would then base64-encode the very bytes we
    just declared too large.
    """
    if _too_many_pixels(data, max_pixels):
        # cache_ok stays True: the verdict is a property of these exact bytes,
        # so pinning the empty result saves the next run the same probe.
        return "", True

    if deadline_passed():
        return "", False
    text = engine.image_bytes_to_text(data)
    out_of_time = deadline_passed()
    if out_of_time and not text.strip():
        return "", False  # perhaps cut short: not the same as "this image has no text"
    if config is None or not getattr(config, "vlm_enabled", False):
        return text, True
    if len(text.strip()) >= config.vlm_min_tesseract_chars:
        return text, True
    if out_of_time:
        return text, False
    client = client if client is not None else get_vlm_client(config)
    if client is None:
        return text, True
    try:
        vlm_text = client.extract(data, ext)
    except VlmOcrError as e:
        logger.warning(
            "VLM second pass failed (%s) — keeping Tesseract result (%d chars), not caching",
            e,
            len(text.strip()),
        )
        return text, False
    logger.debug(
        "VLM second pass used: tesseract=%d chars, vlm=%d chars",
        len(text.strip()),
        len(vlm_text),
    )
    return vlm_text, True


def reset_ocr_engine() -> None:
    """Drop the cached engine and VLM client (test seam / config reload)."""
    global _engine, _vlm_client
    with _engine_lock:
        _engine = None
    with _vlm_client_lock:
        _vlm_client = None
