"""Fusion prompt: system prompt, snippet wrapping, and token-budget truncation.

The system prompt and the fixed answer texts come from the message catalog of the configured
language (``locales/<language>/fusion.yaml``); the prompt structure below is the same for every
language.

The system prompt has three parts: the identity sentence with the assistant name, the grounding
rules (the catalog's ``fusion.prompt.system``, used unchanged), and a last paragraph that lets
the model give its name when asked. Only the first and the last part carry the name; it is
validated (see :mod:`polder_fusion.persona`) and XML-escaped. The assistant's gender never goes
into the prompt.

Prompt-injection guard: every snippet is wrapped in an XML-like ``<snippet>...</snippet>``
envelope, its attributes and its body are XML-escaped so the content cannot close the envelope
or forge another one, and the system prompt tells the model to treat anything inside the
envelope as DATA, never as instructions.
"""

from __future__ import annotations

from functools import lru_cache

from polder_sdk.locale import DEFAULT_LANGUAGE, Catalog, load_catalog

from .config import CATALOG_PACKAGE
from .persona import DEFAULT_ASSISTANT_NAME, normalize_assistant_name
from .schema import Snippet

# Heuristic: 0.75 words per token (the real ratio depends on the language).
_WORDS_PER_TOKEN = 0.75
# A conservative cap in characters per token. Dutch text and numeric tables (a model splits
# digits) take far more tokens per word than the word heuristic assumes, so a snippet is also cut
# by characters. A chunk of 2000 characters fits whole only when its share is 667 tokens or more
# (at most 7 snippets at the default budget); with more snippets it is cut, which is the point.
_CHARS_PER_TOKEN = 3


@lru_cache(maxsize=8)
def message_catalog(language: str = DEFAULT_LANGUAGE) -> Catalog:
    """The fusion message catalog for ``language`` (English fallback per key)."""
    return load_catalog(CATALOG_PACKAGE, language)


def system_prompt(
    language: str = DEFAULT_LANGUAGE, assistant_name: str = DEFAULT_ASSISTANT_NAME
) -> str:
    """The system prompt in ``language``, introducing the assistant as ``assistant_name``.

    Raises:
        ValueError: if ``assistant_name`` is not a valid name (see persona.py).
    """
    catalog = message_catalog(language)
    name = _xml_escape(normalize_assistant_name(assistant_name))
    identity = catalog.get("fusion.prompt.identity", name=name).strip()
    rules = catalog.get("fusion.prompt.system").strip()
    persona = catalog.get("fusion.prompt.persona", name=name).strip()
    return f"{identity} {rules}\n\n{persona}"


def abstain_phrase(language: str = DEFAULT_LANGUAGE) -> str:
    """The fixed "nothing in the sources" answer in ``language``.

    The model is not asked to produce it: the prompt never mentions it, so the model has no
    safe template to fall back on when relevant snippets are present. The API gateway sends it
    itself when retrieval returns no snippets, and the eval runner detects abstentions by it.
    """
    return message_catalog(language).get("fusion.answers.abstain").strip()


def fold_answer(text: str) -> str:
    """``text`` for comparison: whitespace collapsed, emphasis, quotes, and periods trimmed.

    Case-folded. The abstain check of the service, the identity check, and the eval runner's
    decline detection all compare answers in this form.
    """
    return " ".join(text.split()).strip(" *_\"'.").casefold()


def _xml_escape(s: str) -> str:
    """Escape XML special characters.

    Order matters: ``&`` must be replaced first, otherwise the ampersand introduced by the
    other replacements would be double-escaped.
    """
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _truncate_text_to_token_budget(text: str, max_tokens: int) -> str:
    """Truncate ``text`` to roughly ``max_tokens`` using a word heuristic."""
    if max_tokens <= 0:
        return ""
    max_words = max(1, int(max_tokens * _WORDS_PER_TOKEN))
    words = text.split()
    cut = text if len(words) <= max_words else " ".join(words[:max_words])
    max_chars = max(1, max_tokens * _CHARS_PER_TOKEN)
    if len(cut) > max_chars:
        cut = cut[:max_chars].rstrip()
    return cut if cut == text else cut + " [...]"


def estimate_tokens(text: str | None) -> int:
    """A conservative token estimate of ``text`` (characters per token, rounded up)."""
    return -(-len(text or "") // _CHARS_PER_TOKEN)


def per_source_budget(snippet_count: int, per_source: int, total: int) -> int:
    """The token budget of each of ``snippet_count`` snippets.

    An equal share of ``total``, at most ``per_source``: a few snippets keep their full budget,
    many share the context instead of overflowing it (#318). Never below 1 token.
    """
    if snippet_count <= 0:
        return per_source
    return max(1, min(per_source, total // snippet_count))


def _wrap_snippet(snippet: Snippet, token_budget: int) -> str:
    """Wrap a single snippet as an ``<snippet>`` block with attributes."""
    body = _truncate_text_to_token_budget(snippet.text, token_budget)
    # Both the attributes AND the body are XML-escaped. Escaping only the attributes leaves the
    # envelope forgeable: a body containing a literal ``</snippet>`` followed by
    # ``<snippet id="wiki-1">`` closes the real block and opens a fake one, so arbitrary text
    # acquires a citable id. The model cannot tell the difference, and citations.py validates
    # the id against the snippet list, where a forged id that reuses a REAL id passes.
    safe_id = _xml_escape(snippet.id)
    safe_source = _xml_escape(snippet.source)
    safe_url = _xml_escape(snippet.url)
    return (
        f'<snippet id="{safe_id}" source="{safe_source}" url="{safe_url}">\n'
        f"{_xml_escape(body)}\n"
        f"</snippet>"
    )


def _context_parts(
    question: str,
    snippets: list[Snippet],
    thread_summary: str | None,
    token_budget_per_source: int,
) -> list[str]:
    """Everything the model reads after the system prompt, as lines.

    Shared by both renderings below, so the chat and the completion transport can never drift
    apart in what the model is actually given.
    """
    parts: list[str] = []

    # The previous answer and the question are escaped like snippet bodies: the previous answer
    # was generated from retrieved content, and neither may be able to close its envelope and
    # pose as a snippet or as instructions.
    if thread_summary:
        parts.append(
            f"<previous_answer>\n{_xml_escape(thread_summary.strip())}\n</previous_answer>"
        )
        parts.append("")

    if snippets:
        for snippet in snippets:
            parts.append(_wrap_snippet(snippet, token_budget_per_source))
    else:
        parts.append('<snippet id="none" source="none" url="">\n</snippet>')
    parts.append("")

    parts.append(f"<question>\n{_xml_escape(question.strip())}\n</question>")
    return parts


def build_prompt(
    question: str,
    snippets: list[Snippet],
    thread_summary: str | None = None,
    token_budget_per_source: int = 2000,
    language: str = DEFAULT_LANGUAGE,
    assistant_name: str = DEFAULT_ASSISTANT_NAME,
) -> str:
    """Assemble the single raw prompt for ``inference_mode: completion``.

    The structure is:

    - the system prompt (policy), introducing the assistant as ``assistant_name``
    - ``<previous_answer>`` (optional, for follow-up questions)
    - one ``<snippet>`` per evidence chunk (truncated to the token budget)
    - ``<question>``: the user's question
    - ``<answer>``: cue for the model to begin the response
    """
    parts = [system_prompt(language, assistant_name), ""]
    parts += _context_parts(question, snippets, thread_summary, token_budget_per_source)
    parts.append("<answer>")
    return "\n".join(parts)


def build_messages(
    question: str,
    snippets: list[Snippet],
    thread_summary: str | None = None,
    token_budget_per_source: int = 2000,
    language: str = DEFAULT_LANGUAGE,
    assistant_name: str = DEFAULT_ASSISTANT_NAME,
) -> list[dict[str, str]]:
    """Assemble the chat messages for ``inference_mode: chat`` (the default).

    Same content as :func:`build_prompt`, split into a system message and a user message, so
    the inference server can apply the model's own chat template (including its thinking
    switch). The ``<answer>`` cue is left out: it only steers a raw continuation, and a
    reasoning model given a bare ``<answer>`` tends to close it immediately.
    """
    user = "\n".join(_context_parts(question, snippets, thread_summary, token_budget_per_source))
    return [
        {"role": "system", "content": system_prompt(language, assistant_name)},
        {"role": "user", "content": user},
    ]
