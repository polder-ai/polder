"""Content extraction for Confluence pages and attachments.

Supports:
- HTML/Confluence storage format → markdown text (via markdownify); the text of a code or noformat
  macro becomes a fenced block, copied as it is, and a Mermaid diagram a ```mermaid block
- PDF → plain text (pypdf)
- DOCX → plain text in reading order (python-docx, polder_sdk.docx_text)
- SVG → text elements (xml.etree)
- PNG/JPEG → OCR (Tesseract, offline), with an optional reuse cache: callers
  that already hold the bytes in the MediaStore pass an `OcrCache`, so the same
  image never goes through Tesseract twice.
"""

import html
import logging
import os
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NamedTuple, Protocol

from polder_sdk import docx_text, imageguard
from polder_sdk.mermaid_text import fenced_block, mermaid_block
from polder_sdk.tesseract import PROGRAM, Tesseract, find_tesseract
from polder_sdk.vlm_ocr import VlmOcrError

logger = logging.getLogger("confluence.processor.content_extractor")

# The Tesseract in use, see configure_tesseract(). When it is absent, pytesseract reports a clear
# "not found" error that is logged per image.
_tesseract = Tesseract(PROGRAM)
_timeout_s: float = 60
_OCR_ENGINE = "tesseract"
# Tesseract languages when ocr.languages is not set. The language set is part of
# the OCR cache fingerprint: changing it invalidates every cached OCR result.
DEFAULT_OCR_LANGUAGES: tuple[str, ...] = ("eng",)
_TESS_PSM = "6"

ATTACH_EXT_ALLOW: frozenset[str] = frozenset({".pdf", ".docx", ".svg", ".png", ".jpg", ".jpeg"})
MIN_ATTACH_SIZE_BYTES: int = 10 * 1024  # skip small icons/thumbnails


# --- OCR cache ---


class OcrCache(Protocol):
    """Read-through OCR cache for the bytes of one specific image.

    Implemented by the fetchers on top of the content-addressed MediaStore, so
    the same sha256 is never pushed through Tesseract twice. The parse side
    only needs these two calls:

    ``get()``  -> ``None`` when nothing is cached for the current OCR
                  parameters (OCR must run), or the cached text — which may be
                  ``""`` for an image that genuinely carries no text.
    ``put()``  -> store the freshly OCR'd text, empty results included.
    """

    def get(self) -> str | None: ...

    def put(self, text: str) -> None: ...


def configure_tesseract(path: str = "", timeout_s: float = 60) -> None:
    """Select the Tesseract: ``ocr.tesseract_path``, the one in the Polder bundle, or PATH.

    ``timeout_s`` is what one image may take (``ocr.timeout_s``); 0 = no limit.
    """
    global _tesseract, _timeout_s
    _tesseract = find_tesseract(path)
    _timeout_s = timeout_s


def _tess_lang(languages: Sequence[str] | None) -> str:
    """Tesseract ``lang`` argument for ``ocr.languages`` (``eng+deu`` style)."""
    return "+".join(languages or DEFAULT_OCR_LANGUAGES)


def ocr_params_fingerprint(
    vlm_enabled: bool = False,
    vlm_model: str = "",
    vlm_min_chars: int = 0,
    languages: Sequence[str] | None = None,
) -> str:
    """Fingerprint of the OCR settings a cached result was produced with.

    Cached text stays valid only while the engine and its parameters are
    unchanged; bump-free config changes (another ``ocr.languages``, another
    page segmentation mode) must invalidate the cache instead of silently
    having no effect.

    The VLM second pass joins the fingerprint ONLY while it is enabled: with
    the defaults the string is byte-identical to what it was before the VLM
    existed, so merely shipping the feature does not invalidate a single
    cached result — flipping ``ocr.vlm_enabled`` does.
    """
    base = f"{_OCR_ENGINE}|lang={_tess_lang(languages)}|psm={_TESS_PSM}"
    if vlm_enabled:
        return f"{base}|vlm|{vlm_model}|{vlm_min_chars}"
    return base


# --- VLM second pass (hybrid OCR) ---


class VlmClient(Protocol):
    """What the second pass needs from a VLM client (``VlmOcrClient`` provides it)."""

    def extract(self, image_bytes: bytes, image_ext: str = "") -> str: ...


@dataclass
class VlmSecondPass:
    """Configured VLM second pass over a weak Tesseract result.

    ``client`` is a ``polder_sdk.vlm_ocr.VlmOcrClient`` (duck-typed: anything with
    ``extract(image_bytes, image_ext) -> str`` that raises ``VlmOcrError``
    works, which is what the tests exploit). The pass only runs when the
    stripped Tesseract text is shorter than ``min_tesseract_chars`` —
    Tesseract stays the first, cheap pass for the whole corpus.
    """

    client: VlmClient
    min_tesseract_chars: int = 32


def _vlm_second_pass(text: str, img_path: str, vlm: VlmSecondPass | None) -> tuple[str, bool]:
    """Run the optional VLM pass when the Tesseract text is too short.

    Returns ``(text, cache_ok)``. ``cache_ok`` is False only when the pass
    was needed but failed: the Tesseract text still flows into the marker,
    but the caller must NOT cache it — caching would pin the poor result
    under the vlm-enabled fingerprint and the pass would never be retried
    (same rule as "a failed OCR run is never cached").
    """
    if vlm is None or len(text.strip()) >= vlm.min_tesseract_chars:
        return text, True
    try:
        with open(img_path, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        logger.warning("VLM second pass could not read image | %s | %s", img_path, exc)
        return text, False
    try:
        vlm_text = vlm.client.extract(data, _lower_ext(img_path).lstrip("."))
    except VlmOcrError as exc:
        logger.warning(
            "VLM second pass failed | %s | %s — keeping Tesseract result, not caching",
            img_path,
            exc,
        )
        return text, False
    logger.debug(
        "VLM second pass used | %s | tesseract=%d chars vlm=%d chars",
        img_path,
        len(text.strip()),
        len(vlm_text),
    )
    return vlm_text, True


# --- Image markers ---
#
# Every harvested image leaves a readable, embeddable marker behind at its
# original position in full_text:
#
#     [image: screenshot.png — first 200 characters of OCR text]
#
# The marker is stored in the indexed text: changing its spelling changes
# full_text and calls for an EXTRACTION_VERSION bump.
#
# The OCR excerpt (and the separating em dash) is omitted when the image
# produced no text. rag/index_manager.py maps the markers back to media ids with
# IMAGE_MARKER_RE, so both sides must stay in sync.
IMAGE_MARKER_RE = re.compile(r"\[image: (?P<name>[^\n\]]+?)(?: — [^\]]*)?\]")
MARKER_EXCERPT_CHARS: int = 200


def build_image_marker(file_name: str, ocr_text: str = "") -> str:
    """Render the image marker for one image."""
    excerpt = " ".join((ocr_text or "").split())[:MARKER_EXCERPT_CHARS].strip()
    if excerpt:
        return f"[image: {file_name} — {excerpt}]"
    return f"[image: {file_name}]"


# --- Code and Mermaid diagrams in macros ---
#
# <ac:structured-macro ac:name="code"><ac:parameter ac:name="language">mermaid</ac:parameter>
#   <ac:plain-text-body><![CDATA[flowchart TD ...]]></ac:plain-text-body></ac:structured-macro>
#
# Read with patterns, before any HTML parser: markdownify writes the body as ordinary text, where a
# "# comment" is a heading, and html.parser ends the CDATA in different places in different Python
# versions.
_MACRO_START = re.compile(
    r"<ac:(?:structured-macro|macro)\b(?P<attrs>[^<>]*)>"
    r"(?P<params>(?:\s*<ac:parameter\b[^<>]*>[^<]*</ac:parameter>)*)"
    r"\s*<ac:plain-text-body>"
)
_MACRO_BODY_END = "</ac:plain-text-body>"
_MACRO_END = re.compile(r"\s*</ac:(?:structured-macro|macro)>")
_MACRO_NAME = re.compile(r"""\bac:name=["']([^"']*)["']""")
_MACRO_PARAMETER = re.compile(r"<ac:parameter\b([^<>]*)>([^<]*)</ac:parameter>")
_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.DOTALL)
# A space export writes the end of a CDATA section inside entities.xml as "]] >". Newer Python
# versions no longer read that as the end, and the rest of the page would become part of the code.
_EXPORTED_CDATA_END = re.compile(r"\]\]\s+>(?=\s*</ac:plain-text-body>)")
#: The macros whose body is text as typed. Another one with such a body, for example with Markdown
#: or HTML in it, is converted like the page itself.
_CODE_MACROS = frozenset({"code", "noformat"})
_LANGUAGE = re.compile(r"[\w+#./-]{1,40}")


def _macro_name(attributes: str) -> str:
    match = _MACRO_NAME.search(attributes)
    return match[1].strip().lower() if match else ""


class _Block(NamedTuple):
    """The text of a macro."""

    fenced: str
    #: On one line, for a table cell; None for a diagram, which only a fence can hold.
    in_cell: str | None = None


def _code_block(text: str, language: str) -> _Block | None:
    """The text of a code macro; None when it is empty."""
    text = text.replace("\r\n", "\n").strip("\n")
    if not text.strip():
        return None
    fenced = fenced_block(text, language if _LANGUAGE.fullmatch(language) else "")
    return _Block(fenced, " ".join(text.split()).replace("|", "\\|"))


def _park_blocks(html_body: str) -> tuple[str, dict[str, _Block]]:
    """Replace each macro that holds code or a Mermaid diagram by a word of its own.

    Returns the new body and the blocks by word. The title of the macro stays, as a paragraph
    before the block.
    """
    word = "PolderBlock"
    while word in html_body:
        word += "X"
    blocks: dict[str, _Block] = {}
    parts: list[str] = []
    done = 0
    while (start := _MACRO_START.search(html_body, done)) is not None:
        body_end = html_body.find(_MACRO_BODY_END, start.end())
        if body_end < 0:
            break
        raw = html_body[start.end() : body_end]
        parameters = {
            _macro_name(attributes): value.strip()
            for attributes, value in _MACRO_PARAMETER.findall(start["params"])
        }
        language = parameters.get("language") or parameters.get("") or ""
        name = _macro_name(start["attrs"])
        text = "".join(_CDATA.findall(raw)) if "<![CDATA[" in raw else html.unescape(raw)
        diagram = mermaid_block(text, named="mermaid" in name or language.lower() == "mermaid")
        block = _Block(diagram) if diagram is not None else None
        if block is None and name in _CODE_MACROS:
            block = _code_block(text, language)
        end = body_end + len(_MACRO_BODY_END)
        if block is None:
            parts.append(html_body[done:end])
            done = end
            continue
        if (macro_end := _MACRO_END.match(html_body, end)) is not None:
            end = macro_end.end()
        key = f"{word}N{len(blocks)}N"
        blocks[key] = block
        title = f"<p>{parameters['title']}</p>" if parameters.get("title") else ""
        parts.append(f"{html_body[done : start.start()]}{title}<p>{key}</p>")
        done = end
    return "".join(parts) + html_body[done:], blocks


def _restore_blocks(text: str, blocks: dict[str, _Block]) -> str:
    """Put the blocks back, each on lines of its own, where a fence is a fence.

    Code in a table row stays in its cell, on one line. A diagram there, and any block in a quote,
    moves below that table or quote, which stays whole.
    """
    if not blocks:
        return text
    word = re.compile("|".join(blocks))
    lines: list[str] = []
    waiting: list[str] = []
    for line in [*text.split("\n"), ""]:
        found = word.findall(line)
        if found and line.strip() == found[0]:
            lines += ["", blocks[found[0]].fenced, ""]
            continue
        if found and line.startswith("|"):
            line = word.sub(lambda match: blocks[match[0]].in_cell or "", line)
            found = [key for key in found if blocks[key].in_cell is None]
        if waiting and not line.strip():
            for key in waiting:
                lines += ["", blocks[key].fenced]
            waiting = []
        lines.append(word.sub("", line) if found else line)
        waiting += found
    return "\n".join(lines).strip("\n")


def extract_page_text(
    html_body: str,
    image_lookup: dict[str, dict] | None = None,
) -> str:
    """Convert Confluence HTML/storage-format body to plain markdown text.

    Args:
        html_body: raw storage-format (or exported HTML) page body.
        image_lookup: optional ``{file_name: {"media_id": …, "ocr_excerpt": …}}``
            map of the attachments harvested for this page. Images that appear
            in the lookup are replaced by an image marker before the markdown
            conversion; unknown images are left untouched (markdownify drops
            ``<ac:image>`` and keeps ``<img>`` exactly as it did before).

    Code in a macro becomes a fenced block, so nothing in it is taken for a heading. A Mermaid
    diagram does too (:mod:`polder_sdk.mermaid_text`), byte for byte, so the index keeps it in one
    chunk and the chat can draw it (#462).

    Headings are written with ``#``: "2. Prices" with a line under it is not one in Markdown.
    """
    if not html_body or not html_body.strip():
        return ""
    try:
        from markdownify import markdownify as md

        html_body, blocks = _park_blocks(_EXPORTED_CDATA_END.sub("]]>", html_body))
        if image_lookup:
            html_body = inject_image_markers(html_body, image_lookup)
        return _restore_blocks(md(html_body, heading_style="ATX"), blocks)
    except Exception as exc:
        logger.warning("HTML→markdown conversion failed: %s", exc)
        return ""


def inject_image_markers(html_body: str, image_lookup: dict[str, dict]) -> str:
    """Replace known image tags by image markers, pre-markdownify.

    Handles both Confluence storage format
    (``<ac:image><ri:attachment ri:filename="x.png"/></ac:image>``) and the
    plain ``<img src="…">`` tags of an HTML export (matched on basename).
    Tags whose file name is not in ``image_lookup`` are left alone.
    """
    if not image_lookup:
        return html_body

    from bs4 import BeautifulSoup
    from bs4.element import NavigableString

    # "html.parser" keeps the ac:/ri: prefixes intact; the lxml HTML parser
    # mangles namespaced tag names and would lose the <ac:image> elements.
    soup = BeautifulSoup(html_body, "html.parser")
    lookup = {marker_key(name): entry for name, entry in image_lookup.items()}
    replaced = 0

    for tag in soup.find_all("ac:image"):
        file_name = _storage_image_filename(tag)
        entry = lookup.get(marker_key(file_name)) if file_name else None
        if entry is None:
            continue
        tag.replace_with(
            NavigableString(
                build_image_marker(
                    entry.get("file_name") or file_name, entry.get("ocr_excerpt", "")
                ),
            )
        )
        replaced += 1

    for tag in soup.find_all("img"):
        src = str(tag.get("src") or "").strip()
        if not src:
            continue
        file_name = os.path.basename(src.split("?", 1)[0].split("#", 1)[0])
        entry = lookup.get(marker_key(file_name))
        if entry is None:
            continue
        tag.replace_with(
            NavigableString(
                build_image_marker(
                    entry.get("file_name") or file_name, entry.get("ocr_excerpt", "")
                ),
            )
        )
        replaced += 1

    if not replaced:
        return html_body

    logger.debug("Injected %d image marker(s)", replaced)
    return str(soup)


# Backslash + a non-alphanumeric character: markdownify's escaping (see
# marker_key). Letters and digits are never escaped, so leaving those alone
# keeps a literal backslash in a file name intact.
_MARKDOWN_ESCAPE_RE = re.compile(r"\\([^0-9A-Za-z])")


def marker_key(file_name: str) -> str:
    """Normalise a file name for marker lookup.

    Basename, case-insensitive, and free of markdown escapes. That last part
    matters: markers are injected into the HTML *before* markdownify runs, so
    the converter escapes every markdown-special character inside the file
    name it passes through — ``image2025-11-28_13-46-54.png`` comes out of
    ``extract_page_text`` as ``image2025-11-28\\_13-46-54.png``. The escape
    exists only in ``full_text``; ``media_refs.file_name`` keeps the real
    name, so both sides have to be compared with the escapes removed or the
    image markers never resolve back to their media entry.
    """
    unescaped = _MARKDOWN_ESCAPE_RE.sub(r"\1", (file_name or "").strip())
    return os.path.basename(unescaped).lower()


def _storage_image_filename(tag) -> str:
    """Read the attachment file name out of an <ac:image> storage-format tag."""
    attachment = tag.find("ri:attachment")
    if attachment is not None:
        name = attachment.get("ri:filename") or attachment.get("filename") or ""
        if name:
            return name
    # <ri:url ri:value="…"> points at an external image — not an attachment.
    return ""


def extract_attachment_text(
    path: str | Path,
    content_type: str,
    file_name: str,
    ocr_cache: OcrCache | None = None,
    vlm: VlmSecondPass | None = None,
    max_pixels: int | None = None,
    ocr_languages: Sequence[str] | None = None,
) -> str:
    """Extract text from an attachment file.

    Dispatch order:
    1. DOCX (by filename extension or sniff)
    2. PDF (by filename extension or sniff)
    3. SVG (by content-type or sniff)
    4. PNG/JPEG → Tesseract OCR

    Args:
        ocr_cache: optional per-image cache. Only consulted on the
            Tesseract branch; callers that harvested the bytes into the
            MediaStore pass one so a re-parse of unchanged bytes skips OCR
            entirely. Without it the behaviour is exactly as before.
        vlm: optional VLM second pass (hybrid OCR). Only consulted on the
            Tesseract branch, and only when the Tesseract result is too
            short. None (the default) keeps behaviour exactly as before.
        max_pixels: pixel ceiling for the OCR branch (media.max_pixels).
            None falls back to polder_sdk.imageguard.MAX_PIXELS_DEFAULT. This gate is
            NOT the harvest filter: OCR here runs off attachment size and
            extension alone, so media.max_bytes never governed it and an image
            it rejected still reached Tesseract. _run_tesseract converts to
            RGBA, composites onto white and converts back — three full buffers,
            so an oversized image is a host memory event rather than one failed
            attachment.
        ocr_languages: Tesseract languages (``ocr.languages``); None means
            DEFAULT_OCR_LANGUAGES. Callers with an OCR cache must use the same
            list for its fingerprint (``ocr_params_fingerprint``).
    """
    path = str(path)
    fname_ext = _lower_ext(file_name)
    ct = (content_type or "").strip().lower()

    if fname_ext == ".docx" or _sniff_docx(path):
        return extract_text_from_docx(path)

    if fname_ext == ".pdf" or _sniff_pdf(path):
        return extract_text_from_pdf(path)

    if "svg" in ct or fname_ext == ".svg" or _is_svg(path):
        try:
            with open(path, "rb") as f:
                data = f.read()
            return _extract_svg_text(data)
        except Exception as exc:
            logger.warning("SVG extract failed | %s | %s", path, exc)
            return ""

    fmt = _detect_raster_format(path)
    if fmt in ("png", "jpeg"):
        if not _ocr_size_allowed(path, file_name, max_pixels):
            return ""
        return _ocr_cached(path, ocr_cache, vlm, ocr_languages)

    return ""


def _ocr_size_allowed(path: str, file_name: str, max_pixels: int | None) -> bool:
    """Pixel guard in front of the Tesseract decode (polder_sdk.imageguard).

    Returns False (and logs one WARNING naming the file) when the image has too
    many pixels to decode; the attachment then contributes no text rather than
    dragging the whole run into swap.

    Only the oversized verdict is acted on. An undecodable one needs no special
    handling: _detect_raster_format already read this header successfully, and
    _run_tesseract would fail on the same bytes and return "" anyway.
    """
    ceiling = imageguard.MAX_PIXELS_DEFAULT if max_pixels is None else max_pixels
    probe = imageguard.probe_pixels(path=path, max_pixels=ceiling)
    if probe.reason != imageguard.REASON_MAX_PIXELS:
        return True
    logger.warning("OCR skipped: too many pixels | file=%s | dims=%s", file_name, probe.describe())
    return False


def extract_text_from_docx(path: str) -> str:
    """Extract text from a DOCX file in reading order.

    Headers, then the body (paragraphs and tables in document order, content controls, tracked
    insertions, and text boxes included), then footers, footnotes, endnotes, and comments; see
    polder_sdk.docx_text. One line per paragraph and per table row, cells joined by " | ".
    """
    try:
        from docx import Document

        return "\n".join(docx_text.document_blocks(Document(path)))
    except Exception as exc:
        logger.warning("DOCX extract failed | %s | %s", path, exc)
        return ""


def extract_text_from_pdf(path: str, max_pages: int = 50) -> str:
    """Extract text from a PDF file (up to max_pages pages)."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(path)
        parts = []
        n = min(len(reader.pages), max_pages)
        for i in range(n):
            txt = (reader.pages[i].extract_text() or "").strip()
            if txt:
                parts.append(txt)
        return "\n\n".join(parts)
    except Exception as exc:
        logger.warning("PDF extract failed | %s | %s", path, exc)
        return ""


# --- Internal helpers ---


def _lower_ext(file_name: str) -> str:
    return os.path.splitext((file_name or "").lower())[1]


def _sniff_pdf(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(5) == b"%PDF-"
    except Exception:
        return False


def _sniff_docx(path: str) -> bool:
    try:
        with zipfile.ZipFile(path, "r") as z:
            return "word/document.xml" in z.namelist()
    except Exception:
        return False


def _is_svg(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return b"<svg" in f.read(2048).lower()
    except Exception:
        return False


def _extract_svg_text(data: bytes) -> str:
    try:
        root = ET.fromstring(data)
        texts: list[str] = []
        for el in root.iter():
            tag = str(el.tag).lower()
            if tag.endswith(("text", "title", "desc")) and el.text and el.text.strip():
                texts.append(el.text.strip())
        return "\n".join(dict.fromkeys(texts))
    except Exception:
        return ""


def _detect_raster_format(path: str) -> str | None:
    try:
        from PIL import Image

        with Image.open(path) as im:
            fmt = (im.format or "").lower()
            if fmt in ("png",):
                return "png"
            if fmt in ("jpeg", "jpg"):
                return "jpeg"
    except Exception:
        pass
    return None


def _ocr_cached(
    img_path: str,
    cache: OcrCache | None,
    vlm: VlmSecondPass | None = None,
    languages: Sequence[str] | None = None,
) -> str:
    """OCR one image, reusing the content-addressed cache when there is one.

    A failed OCR run is deliberately NOT cached: a missing Tesseract binary
    would otherwise pin an empty text to those bytes for good. An empty result
    from a successful run is cached, so a textless image is only tried once.
    A failed VLM second pass is not cached either (see _vlm_second_pass).
    """
    if cache is None:
        return _ocr_tesseract(img_path, vlm, languages)

    cached = cache.get()
    if cached is not None:
        logger.debug("OCR cache hit | %s | chars=%d", img_path, len(cached))
        return cached

    try:
        text = _run_tesseract(img_path, _tess_lang(languages))
    except Exception as exc:
        logger.warning("OCR failed | %s | %s", img_path, exc)
        return ""

    text, cache_ok = _vlm_second_pass(text, img_path, vlm)
    if not cache_ok:
        return text
    cache.put(text)
    return text


def _ocr_tesseract(
    img_path: str,
    vlm: VlmSecondPass | None = None,
    languages: Sequence[str] | None = None,
) -> str:
    """OCR one image; returns '' when Tesseract is unavailable or fails."""
    try:
        text = _run_tesseract(img_path, _tess_lang(languages))
    except Exception as exc:
        logger.warning("OCR failed | %s | %s", img_path, exc)
        return ""
    text, _ = _vlm_second_pass(text, img_path, vlm)
    return text


def _run_tesseract(img_path: str, lang: str) -> str:
    """Run Tesseract on one image with ``lang`` (``eng+deu`` style).

    Raises when OCR is unavailable or fails.
    """
    import pytesseract
    from PIL import Image

    with Image.open(img_path) as opened:
        if opened.mode in ("RGBA", "LA") or ("transparency" in opened.info):
            rgba = opened.convert("RGBA")
            bg = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            im = Image.alpha_composite(bg, rgba).convert("RGB")
        else:
            im = opened.convert("RGB")
        with _tesseract.selected(pytesseract):
            text = pytesseract.image_to_string(
                im,
                lang=lang,
                config=f"--psm {_TESS_PSM}",
                timeout=_timeout_s,
            )
    logger.debug("OCR done | %s | chars=%d", img_path, len(text))
    return text
