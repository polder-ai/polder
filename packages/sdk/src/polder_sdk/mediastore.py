"""Content-addressed media store shared by agents.

Stores harvested image bytes under ``{root}/{sha256[:2]}/{sha256}.{ext}`` so
identical images (logos, repeated screenshots) are deduplicated for free and
media ids are stable across re-ingests. Each consumer keeps its own store root
(for example ``data/media/`` next to its database) plus its own bookkeeping
tables; this module only handles the bytes on disk.

Writes are idempotent: an existing file for the same digest is left untouched.
New files are written to a temp path first and then renamed, so a crashed
pipeline never leaves half-written media behind.

Next to the bytes the store also caches downscaled thumbnail VARIANTS as
``{sha256}.w{width}.webp`` (see :meth:`MediaStore.ensure_variant`). The UI
renders 96 px tiles; serving the original for those means pushing several MB
over the network to paint a thumbnail. Variants are derived data: they are
rendered on first request, never during ingest, so adding or retuning them
costs no re-ingest and no version bump.

Next to the bytes the store also caches OCR text as ``{sha256}.ocr.txt``
(see :meth:`MediaStore.get_ocr` / :meth:`MediaStore.put_ocr`). Parse workers
may run without a database connection, so a database column for the OCR text
is out of reach for them; the sidecar gives the same reuse without one. The
first line of the sidecar is a fingerprint of the OCR configuration, so a
change to the OCR language or page-segmentation mode invalidates the cache
instead of silently keeping stale text.

The store confines its own paths: every path it builds goes through one
helper that accepts only a lowercase sha256 hex digest as media id and checks
that the resolved path stays inside the resolved store root. Callers such as
the ``GET /media/{media_id}`` routes validate the id too, but the store does
not rely on them.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import logging
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

# Extensions the store knows how to serve; keep in sync with the allowed
# extensions in the consumers' media configuration.
KNOWN_EXTENSIONS: tuple[str, ...] = ("png", "jpg", "jpeg", "gif", "webp", "svg")

MIME_BY_EXTENSION: dict[str, str] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "webp": "image/webp",
    "svg": "image/svg+xml",
}

# Sidecar holding the cached OCR text of ``{sha256}.{ext}``. A pruning tool that
# removes orphaned media must remove these along with the bytes.
OCR_SIDECAR_SUFFIX = ".ocr.txt"

# Widths a thumbnail variant may be rendered at. A WHITELIST rather than a free
# parameter: the width arrives from a URL query string, and an open range would
# let one crawler fill the store with hundreds of near-identical renders of
# every image. 256 is the UI tile, 512 its 2x variant for high-DPI screens.
VARIANT_WIDTHS: tuple[int, ...] = (256, 512)

# WebP for variants: alpha survives (screenshots pasted with transparency) and
# at tile size it is markedly smaller than PNG for the same visual quality.
VARIANT_EXT = "webp"
VARIANT_MIME = "image/webp"
VARIANT_QUALITY = 80

# Formats that never get a variant: svg is vector (the browser scales it for
# free) and gif may be animated (a resize would freeze it on frame one).
VARIANT_SKIP_EXTENSIONS: frozenset[str] = frozenset({"svg", "gif"})

# Marks a derived thumbnail in the store; a pruning tool strips it to recover the
# media id, so a live image never loses its variants as "orphans".
VARIANT_INFIX = ".w"

# A media id is the sha256 hex digest of the stored bytes (see MediaStore.put).
# Use is_media_id() rather than this pattern's match(): match() would let a
# trailing newline through, fullmatch() does not.
MEDIA_ID_RE = re.compile(r"[0-9a-f]{64}")

# A stored file extension: plain lowercase alphanumerics, so it can carry
# neither a path separator nor an NTFS alternate-data-stream colon.
EXTENSION_RE = re.compile(r"[a-z0-9]{1,10}")


@dataclass
class MediaRecord:
    """Bookkeeping result of storing one image."""

    media_id: str
    ext: str
    mime: str
    byte_size: int
    width: int | None
    height: int | None
    path: Path


def is_media_id(value: str) -> bool:
    """True when ``value`` is a media id: exactly 64 lowercase hex characters."""
    return MEDIA_ID_RE.fullmatch(value) is not None


def mime_for_extension(ext: str) -> str:
    """Return the content type for a known image extension ('' if unknown)."""
    return MIME_BY_EXTENSION.get(ext.lower().lstrip("."), "")


def parse_variant_width(value: str | int | None) -> int | None:
    """Read a ``?w=`` query value; None for anything that is not a known width.

    Deliberately total: a missing, malformed or unlisted value resolves to
    "serve the original" instead of an error. An <img> that 400s is a broken
    page, while a thumbnail is only ever an optimisation -- and refusing
    unlisted widths is also what keeps the store from filling up with hundreds
    of near-identical renders.
    """
    if value is None:
        return None
    try:
        width = int(value)
    except (TypeError, ValueError):
        return None
    return width if width in VARIANT_WIDTHS else None


def _normalize_params(params: str) -> str:
    """Flatten an OCR fingerprint to one line so it survives the sidecar format.

    The fingerprint is opaque to the store but occupies the sidecar's first
    line, so embedded newlines would break the split. Normalizing on both read
    and write keeps the comparison symmetric.
    """
    return " ".join(params.split()) if params else ""


def _atomic_write(path: Path, data: bytes) -> None:
    """Write bytes via temp file + rename, so readers never see a partial file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Best-effort pixel dimensions via Pillow; None for SVG/undecodable data."""
    try:
        from PIL import Image  # optional dependency, keep the import lazy

        with Image.open(io.BytesIO(data)) as im:
            return int(im.width), int(im.height)
    except Exception:
        return None, None


def _render_thumbnail(data: bytes, width: int) -> bytes:
    """Downscale image bytes to ``width`` and encode them as WebP."""
    from PIL import Image  # optional dependency, keep the import lazy

    with Image.open(io.BytesIO(data)) as original:
        # draft() lets the JPEG decoder downscale WHILE decoding, so a large
        # photo never materialises at full size just to be shrunk. Ignored by
        # every other format.
        original.draft("RGB", (width, width))
        has_alpha = original.mode in ("RGBA", "LA") or "transparency" in original.info
        thumb = original.convert("RGBA" if has_alpha else "RGB")

    # Pillow moved the resampling filters onto an enum in 9.1.
    resample = getattr(Image, "Resampling", Image).LANCZOS
    # Height is left at the source value so width is the only constraint.
    thumb.thumbnail((width, thumb.height), resample)

    buffer = io.BytesIO()
    thumb.save(buffer, format="WEBP", quality=VARIANT_QUALITY)
    return buffer.getvalue()


class MediaStore:
    """Content-addressed image store rooted at an agent's ``data/media/``."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)

    def put(self, data: bytes, *, ext: str, mime: str = "") -> MediaRecord:
        """Store image bytes; idempotent for identical content.

        Args:
            data: raw image bytes.
            ext: file extension without dot (e.g. "png"); lowercased.
            mime: content type; derived from ``ext`` when empty.

        Raises:
            ValueError: ``ext`` is not 1 to 10 lowercase letters or digits
                after lowercasing and stripping a leading dot.
        """
        ext = ext.lower().lstrip(".")
        if EXTENSION_RE.fullmatch(ext) is None:
            raise ValueError("not a plain file extension")
        media_id = hashlib.sha256(data).hexdigest()
        path = self._path(media_id, ext)
        if not path.exists():
            _atomic_write(path, data)
        width, height = _image_dimensions(data)
        return MediaRecord(
            media_id=media_id,
            ext=ext,
            mime=mime or mime_for_extension(ext),
            byte_size=len(data),
            width=width,
            height=height,
            path=path,
        )

    def find(self, media_id: str) -> Path | None:
        """Locate a stored file by media id, trying all known extensions.

        Returns None for anything that is not a media id, like a miss.
        """
        for ext in KNOWN_EXTENSIONS:
            try:
                path = self._path(media_id, ext)
            except ValueError:
                return None
            if path.exists():
                return path
        return None

    def get_ocr(self, media_id: str, *, params: str | None = "") -> str | None:
        """Return cached OCR text for media_id, or None when absent or stale.

        params is an opaque fingerprint of the OCR configuration, e.g.
        "tesseract|eng+fra|--psm 3". When the cached fingerprint differs from
        the requested one the cache counts as absent and None is returned.
        params=None takes the text whatever it was read with.
        Returns "" when the cache holds a genuinely empty result (an image
        without readable text) — callers must distinguish that from None.
        Anything that is not a media id is a miss too.
        """
        try:
            path = self._ocr_path(media_id)
        except ValueError:
            return None
        try:
            content = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            # Missing, unreadable or not valid UTF-8: re-OCR rather than raise.
            return None
        head, sep, body = content.partition("\n")
        if not sep:
            # No fingerprint line at all - a truncated or foreign file.
            return None
        if params is not None and head.rstrip("\r") != _normalize_params(params):
            return None
        return body

    def put_ocr(self, media_id: str, text: str, *, params: str = "") -> None:
        """Cache OCR text for media_id. Empty text is cached too, so an image
        without text is not re-OCR'd on every run. Atomic temp+rename write,
        same idiom as put(). Raises ValueError when media_id is not a media id."""
        payload = f"{_normalize_params(params)}\n{text}".encode()
        # Binary write on purpose: text mode would rewrite "\n" to "\r\n" on
        # Windows and the cached text would no longer round-trip.
        _atomic_write(self._ocr_path(media_id), payload)

    def variant_path(self, media_id: str, width: int) -> Path:
        """Where the ``width``-wide thumbnail of ``media_id`` lives.

        Raises ValueError when media_id is not a media id.
        """
        return self._safe_path(media_id, f"{VARIANT_INFIX}{int(width)}.{VARIANT_EXT}")

    def ensure_variant(
        self, media_id: str, width: int, *, max_pixels: int | None = None
    ) -> Path | None:
        """Return the cached thumbnail, rendering it on first request.

        Returns None whenever the ORIGINAL should be served instead, which is
        the answer for every case that is not a win: an invalid media id, an
        unknown width, a format that must not be resized (svg, gif), a source
        already narrower than the target, or a render that failed. Serving a
        large image beats serving none, so nothing here is allowed to turn
        into an error.

        Args:
            media_id: sha256 of the original bytes.
            width: target width; must be in VARIANT_WIDTHS.
            max_pixels: ceiling for the decode (polder_sdk.imageguard). Rendering
                a thumbnail decodes the whole original, so this endpoint needs
                the same guard the ingest paths have -- the store may still
                hold images from before that guard existed.
        """
        if width not in VARIANT_WIDTHS:
            return None

        source = self.find(media_id)
        if source is None:
            return None
        if source.suffix.lstrip(".").lower() in VARIANT_SKIP_EXTENSIONS:
            return None

        try:
            variant = self.variant_path(media_id, width)
        except ValueError:
            return None
        if variant.exists():
            return variant

        try:
            data = source.read_bytes()
        except OSError as exc:
            logger.warning("Variant source unreadable | %s | %s", media_id[:12], exc)
            return None

        from polder_sdk.imageguard import probe_pixels  # lazy: needs Pillow

        probe = probe_pixels(data, max_pixels=(0 if max_pixels is None else max_pixels))
        if not probe.accepted:
            logger.warning(
                "Variant refused | reason=%s | %s | dims=%s",
                probe.reason,
                media_id[:12],
                probe.describe(),
            )
            return None
        if probe.width is None or probe.width <= width:
            # Upscaling costs bytes and gains nothing.
            return None

        try:
            rendered = _render_thumbnail(data, width)
        except Exception as exc:  # a thumbnail is never worth an error
            logger.warning("Variant render failed | %s | %s", media_id[:12], exc)
            return None

        # Concurrent requests for the same variant both render; the atomic
        # write makes that a harmless duplicate of identical bytes.
        _atomic_write(variant, rendered)
        return variant

    def _path(self, media_id: str, ext: str) -> Path:
        return self._safe_path(media_id, f".{ext}")

    def _ocr_path(self, media_id: str) -> Path:
        return self._safe_path(media_id, OCR_SIDECAR_SUFFIX)

    def _safe_path(self, media_id: str, suffix: str) -> Path:
        """Return ``{root}/{id[:2]}/{id}{suffix}``, resolved and confined to the root.

        The single place where the store turns a media id into a path. Raises
        ValueError when media_id is not a media id or when the resolved path
        would leave the resolved root (for example through a symlinked shard
        directory). ``suffix`` must come from this module's constants or an
        extension the store's callers whitelist, never from a request.

        Both sides are resolved with realpath, so a root behind a symlink, a
        different drive-letter form or path case on Windows still compares
        equal. The check runs on the normalized string in this function on
        purpose: that is the shape static analysis recognizes as a path
        sanitizer.
        """
        if not is_media_id(media_id):
            raise ValueError("not a media id")
        root = os.path.realpath(self.root)
        candidate = os.path.realpath(os.path.join(root, media_id[:2], media_id + suffix))
        # join(root, "") appends exactly one separator, also for a drive or
        # filesystem root that already ends in one.
        if not candidate.startswith(os.path.join(root, "")):
            raise ValueError("media path leaves the store root")
        return Path(candidate)
