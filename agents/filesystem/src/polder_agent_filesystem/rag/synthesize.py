"""LLM answer synthesis over search hits via the shared inference server.

v1 supports one backend: an OpenAI-compatible inference server
(``research.qa_inference_url``) through polder_sdk.inference_client.InferenceClient,
the same client the other agents use. Local transformers/GGUF fallbacks are
intentionally out of scope (the agent stays ~2GB: FAISS + embedder only).

The system prompt, the prompt labels and the fallback answers come from the
locale catalog (``locales/<language>/rag.yaml``), not from this module.
"""

import functools
import logging
import re

from polder_agent_filesystem.config import Settings
from polder_agent_filesystem.rag.media_filter import filter_boilerplate_images
from polder_agent_filesystem.storage.database import Database
from polder_sdk.inference_client import InferenceClient, InferenceError
from polder_sdk.locale import Catalog, load_catalog
from polder_sdk.prompt_text import escape_angle_brackets

logger = logging.getLogger("filesystem.rag.synthesize")

_PACKAGE = "polder_agent_filesystem"

#: Characters of a chunk's own text in a source of /ask.
_SNIPPET_CHARS = 300
#: The header of a chunk as rag/index_manager.py writes it: the file name, then where it stands
#: and its date (polder_sdk.structure_chunks.context_lines), then a blank line.
_HEADER = re.compile(r"### [^\n]*\n(?:Section: [^\n]*\n)?(?:Date: [^\n]*\n)?\n")
#: A header longer than this is cut: a file name of 255 characters, the longest path of headings
#: (160) and a date fit.
_MAX_HEADER_CHARS = 500


@functools.cache
def _catalog(language: str) -> Catalog:
    """Message catalog for ``language``, loaded once per process."""
    return load_catalog(_PACKAGE, language)


def _cut_chunk(chunk: str, limit: int) -> str:
    """``chunk`` with at most ``limit`` characters of its own text; its header does not count."""
    match = _HEADER.match(chunk)
    if match is None:
        return chunk[:limit]
    header = match[0]
    if len(header) > _MAX_HEADER_CHARS:
        header = header[:_MAX_HEADER_CHARS].rstrip() + "\n\n"
    return header + chunk[match.end() :][:limit]


def build_prompt(
    question: str, hits: list[dict], chunk_char_limit: int, language: str = "en"
) -> str:
    """Number the hits as sources and append the question, in ``language``.

    ``chunk_char_limit`` is for the text of a chunk; its header comes on top of it.

    Text that comes from a document (chunk, title, domain, modified date) goes through
    :func:`polder_sdk.prompt_text.escape_angle_brackets`; the question and the catalog labels
    stay as they are.
    """
    messages = _catalog(language)
    parts = [messages.get("rag.synthesize.sources_header")]
    for i, h in enumerate(hits, start=1):
        chunk = escape_angle_brackets(_cut_chunk(h.get("chunk") or "", chunk_char_limit))
        title = escape_angle_brackets(str(h.get("title") or ""))
        domain = escape_angle_brackets(str(h.get("domain") or ""))
        modified = escape_angle_brackets(str(h.get("modified_at") or ""))
        date_note = (
            messages.get("rag.synthesize.modified_note", modified=modified) if modified else ""
        )
        parts.append(f"[{i}] ({domain}{date_note}) {title}\n{chunk}")
    question_label = messages.get("rag.synthesize.question_label")
    answer_label = messages.get("rag.synthesize.answer_label")
    parts.append(f"\n{question_label} {question}\n\n{answer_label}")
    return "\n\n".join(parts)


def build_sources_payload(hits: list[dict]) -> list[dict]:
    """Sources for /ask.

    ``images`` is the chunk's image list from the shard metadata: media ids
    the caller renders via GET /v1/media/{media_id}. It is always present (empty
    for text-only chunks and for shards built before image harvesting) so
    clients never branch on its absence. The synthesis prompt deliberately
    does NOT see it: the OCR text is already inside the chunk, and the LLM
    stays text-only.
    """
    return [
        {
            "n": i,
            "title": h.get("title", ""),
            "domain": h.get("domain", ""),
            "path": h.get("path", ""),
            "url": h.get("url", ""),
            "extension": h.get("extension", ""),
            "modified_at": h.get("modified_at", ""),
            "created_at": h.get("created_at", ""),
            "score": h.get("score", 0.0),
            "snippet": _cut_chunk(h.get("chunk") or "", _SNIPPET_CHARS),
            "images": h.get("images") or [],
        }
        for i, h in enumerate(hits, start=1)
    ]


def synthesize(
    question: str, hits: list[dict], settings: Settings, db: Database | None = None
) -> dict:
    """Generate an answer over the hits. Returns {answer, sources}.

    With ``db`` given, house-style images are dropped from the hits before the
    payload is built. It sits here rather than in build_sources_payload
    so both exits (the synthesized answer and the "synthesis disabled" one)
    are covered by construction.

    ``settings.language`` selects the locale catalog for the prompt and the
    fallback answers; a key missing in that language falls back to English.
    """
    if db is not None:
        dropped = filter_boilerplate_images(hits, db, settings.media.boilerplate_ref_threshold)
        if dropped:
            logger.info("Boilerplate filter dropped %d image(s) from the answer", dropped)

    language = settings.language
    messages = _catalog(language)
    research = settings.research
    if not research.enabled or not research.qa_inference_url:
        return {
            "answer": messages.get("rag.synthesize.disabled"),
            "sources": build_sources_payload(hits),
        }

    prompt = build_prompt(question, hits, research.chunk_char_limit, language)
    client = InferenceClient(research.qa_inference_url, timeout=research.qa_inference_timeout_s)
    try:
        answer = client.chat_completion(
            messages=[
                {"role": "system", "content": messages.get("rag.synthesize.system_prompt")},
                {"role": "user", "content": prompt},
            ],
            max_tokens=research.max_new_tokens,
            temperature=0.2,
        )
    except InferenceError as e:
        # The type and status only: the server's reply can quote the prompt.
        logger.error("Inference server error (%s, status %s)", type(e).__name__, e.status)
        answer = messages.get("rag.synthesize.inference_unavailable")
    finally:
        client.close()

    return {"answer": answer.strip(), "sources": build_sources_payload(hits)}
