"""Fusion prompt: system prompt, snippet wrapping, and token-budget truncation.

The system prompt and the fixed answer texts come from the message catalog of the configured
language (``locales/<language>/fusion.yaml``); the prompt structure below is the same for every
language.

The system prompt has three parts: the identity sentence with the assistant name, the grounding
rules (the catalog's ``fusion.prompt.system``, used unchanged), and a last paragraph that lets
the model give its name when asked. Only the first and the last part carry the name; it is
validated (see :mod:`polder_fusion.persona`) and XML-escaped. The assistant's gender never goes
into the prompt. When the request carries a previous answer, the rule on ``<previous_answer>``
(``fusion.prompt.previous_answer_rule``) follows the grounding rules; without one it is left
out, so it cannot crowd a small model's prompt (#446).

Prompt-injection guard: every snippet is wrapped in an XML-like ``<snippet>...</snippet>``
envelope, its attributes and its body are XML-escaped so the content cannot close the envelope
or forge another one, and the system prompt tells the model to treat anything inside the
envelope as DATA, never as instructions.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from functools import lru_cache
from typing import TypeGuard

from polder_sdk.locale import DEFAULT_LANGUAGE, Catalog, load_catalog

from .config import CATALOG_PACKAGE
from .persona import DEFAULT_ASSISTANT_NAME, normalize_assistant_name
from .schema import Snippet

# Token estimate (#318). Fusion does not run the model's tokenizer, so it estimates by character
# class, for the tokenizers of small local models:
#
# - a run of letters costs one token per 3 ASCII letters (rounded up, so every word costs at least
#   one) plus one per other letter; a single space before a word is part of it;
# - every digit is a token of its own (most tokenizers split numbers into digits);
# - every other symbol is a token, and ``&``, ``<``, ``>`` and ``"`` cost 3, because the prompt
#   escapes them (``&amp;`` is ``&``, ``amp``, ``;``); a repeated symbol (dot leaders, ``____``
#   form fields, box-drawing lines) costs a token per 4, as tokenizers merge such runs;
# - any other whitespace costs a token per 4 characters (newlines, tabs, a space before a digit).
#
# Prose comes out at about 3 characters per token, the ratio fusion assumed before; a digit
# table at about 1.1, where llama-server measured 1.2 (a flat 3 overflowed an 8192-token context
# with 13 such snippets). It errs on the high side for prose, tables and figures, not for every
# text: emoji, rare CJK characters, or base64 can take more tokens than estimated. The retry after
# a refused prompt (see app.py) covers those.
_ASCII_LETTERS_PER_TOKEN = 3
_SPACES_PER_TOKEN = 4
_REPEATED_SYMBOLS_PER_TOKEN = 4
_ESCAPED_SYMBOL_TOKENS = {"&": 3, "<": 3, ">": 3, '"': 3}
# One piece per match: a letter run, a symbol run (both with an optional leading space), a digit,
# or a whitespace run. Together they cover every character.
_PIECE = re.compile(r" ?([^\W\d_]+)| ?((?:[^\w\s]|_)+)|(\d)|(\s+)")
# Appended to a snippet that was cut.
_CUT_MARKER = " [...]"
# The chat template's role markers and the generation cue, which the rendered text leaves out.
_TEMPLATE_TOKENS = 32


@lru_cache(maxsize=8)
def message_catalog(language: str = DEFAULT_LANGUAGE) -> Catalog:
    """The fusion message catalog for ``language`` (English fallback per key)."""
    return load_catalog(CATALOG_PACKAGE, language)


def has_previous_answer(thread_summary: str | None) -> TypeGuard[str]:
    """Whether the prompt carries a ``<previous_answer>`` envelope for ``thread_summary``.

    The envelope and the system prompt's rule on it both follow this, so neither appears
    without the other.
    """
    return bool(thread_summary)


def system_prompt(
    language: str = DEFAULT_LANGUAGE,
    assistant_name: str = DEFAULT_ASSISTANT_NAME,
    previous_answer: bool = False,
) -> str:
    """The system prompt in ``language``, introducing the assistant as ``assistant_name``.

    With ``previous_answer`` it includes the rule that ``<previous_answer>`` is data that only
    helps to understand the question; pass it when the prompt carries that envelope.

    Raises:
        ValueError: if ``assistant_name`` is not a valid name (see persona.py).
    """
    catalog = message_catalog(language)
    name = _xml_escape(normalize_assistant_name(assistant_name))
    identity = catalog.get("fusion.prompt.identity", name=name).strip()
    paragraphs = [catalog.get("fusion.prompt.system").strip()]
    if previous_answer:
        paragraphs.append(catalog.get("fusion.prompt.previous_answer_rule").strip())
    paragraphs.append(catalog.get("fusion.prompt.persona", name=name).strip())
    return f"{identity} " + "\n\n".join(paragraphs)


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


def _letter_tokens(run: str) -> int:
    ascii_letters = sum(1 for c in run if c.isascii())
    return -(-ascii_letters // _ASCII_LETTERS_PER_TOKEN) + len(run) - ascii_letters


def _symbol_costs(run: str, escape: bool) -> Iterator[int]:
    """The cost of each character of a symbol ``run``, in order."""
    previous, repeats = "", 0
    for char in run:
        if escape and char in _ESCAPED_SYMBOL_TOKENS:
            # Escaped to an entity each time: nothing merges.
            previous, repeats = "", 0
            yield _ESCAPED_SYMBOL_TOKENS[char]
            continue
        repeats = repeats + 1 if char == previous else 0
        previous = char
        yield 1 if repeats % _REPEATED_SYMBOLS_PER_TOKEN == 0 else 0


def _symbol_tokens(run: str, escape: bool) -> int:
    return sum(_symbol_costs(run, escape))


def _piece_tokens(piece: re.Match[str], escape: bool) -> int:
    letters, symbols, digit, space = piece.groups()
    if letters is not None:
        return _letter_tokens(letters)
    if symbols is not None:
        return _symbol_tokens(symbols, escape)
    if digit is not None:
        return 1
    return -(-len(space) // _SPACES_PER_TOKEN)


def _run_prefix(run: str, room: int, letters: bool, escape: bool) -> tuple[int, int]:
    """The longest prefix of a letter or symbol ``run`` within ``room`` tokens: (length, tokens)."""
    used = ascii_letters = length = 0
    symbol_costs = _symbol_costs(run, escape)
    for char in run:
        if not letters:
            cost = next(symbol_costs)
        elif char.isascii():
            cost = 1 if ascii_letters % _ASCII_LETTERS_PER_TOKEN == 0 else 0
            ascii_letters += 1
        else:
            cost = 1
        if used + cost > room:
            break
        used += cost
        length += 1
    return length, used


def _prefix_within(text: str, max_tokens: int, escape: bool) -> int:
    """Length of the longest prefix of ``text`` whose estimate is at most ``max_tokens``."""
    used = 0
    for piece in _PIECE.finditer(text):
        cost = _piece_tokens(piece, escape)
        if used + cost <= max_tokens:
            used += cost
            continue
        # A letter or symbol run may be cut inside, so one long word cannot empty a snippet.
        group = 1 if piece.group(1) is not None else 2 if piece.group(2) is not None else 0
        if group:
            length, _ = _run_prefix(piece.group(group), max_tokens - used, group == 1, escape)
            if length:
                return piece.start(group) + length
        return piece.start()
    return len(text)


def _estimate(text: str, escape: bool) -> int:
    return sum(_piece_tokens(piece, escape) for piece in _PIECE.finditer(text))


def _truncate_text_to_token_budget(text: str, max_tokens: int) -> str:
    """Cut ``text`` to at most about ``max_tokens`` estimated tokens, as it will be escaped."""
    if max_tokens <= 0:
        return ""
    end = _prefix_within(text, max_tokens, escape=True)
    if end >= len(text):
        return text
    return text[:end].rstrip() + _CUT_MARKER


def estimate_tokens(text: str | None) -> int:
    """A token estimate of ``text`` once it is XML-escaped into the prompt.

    See the comment on ``_ASCII_LETTERS_PER_TOKEN`` for the weights.
    """
    return _estimate(text or "", escape=True)


def estimate_prompt_tokens(rendered: str | list[dict[str, str]]) -> int:
    """A token estimate of a rendered prompt or of rendered chat messages.

    The text is taken as it is sent (already escaped); the chat template adds a fixed allowance.
    """
    texts = [rendered] if isinstance(rendered, str) else [m["content"] for m in rendered]
    return sum(_estimate(text, escape=False) for text in texts) + _TEMPLATE_TOKENS


def cut_marker_tokens() -> int:
    """Estimated tokens of the marker appended to a snippet that was cut."""
    return _estimate(_CUT_MARKER, escape=False)


def per_source_budget(snippet_count: int, per_source: int, total: int) -> int:
    """The token budget of each of ``snippet_count`` snippets.

    An equal share of ``total``, at most ``per_source``: a few snippets keep their full budget,
    many share the context instead of overflowing it (#318). Never below 1 token; how many
    snippets share ``total`` at all is :func:`kept_snippet_count`'s choice (#381).
    """
    if snippet_count <= 0:
        return per_source
    return max(1, min(per_source, total // snippet_count))


def kept_snippet_count(snippet_count: int, share: Callable[[int], int], min_per_source: int) -> int:
    """How many of ``snippet_count`` snippets, best first, the prompt keeps (#381).

    ``share(k)`` is the token budget of each snippet when the first ``k`` share the context; it
    must not grow with ``k`` (more snippets, more envelopes, a smaller share each). The result
    is the largest ``k`` whose share is at least ``min_per_source``: the snippets after it are
    left out rather than cut below that excerpt length. At least one snippet is kept, cut as
    short as the budget needs, so a question is never sent without its best evidence.
    """
    if snippet_count <= 0:
        return 0
    if share(snippet_count) >= min_per_source:
        return snippet_count
    if share(1) < min_per_source:
        return 1
    # share(low) reaches the floor and share(high) does not; halve the gap between them.
    low, high = 1, snippet_count
    while high - low > 1:
        middle = (low + high) // 2
        if share(middle) >= min_per_source:
            low = middle
        else:
            high = middle
    return low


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
    if has_previous_answer(thread_summary):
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
    parts = [system_prompt(language, assistant_name, has_previous_answer(thread_summary)), ""]
    parts += _context_parts(question, snippets, thread_summary, token_budget_per_source)
    parts.append("<answer>")
    return "\n".join(parts)


def fixed_prompt_tokens(
    question: str,
    snippets: list[Snippet],
    thread_summary: str | None = None,
    language: str = DEFAULT_LANGUAGE,
    assistant_name: str = DEFAULT_ASSISTANT_NAME,
) -> int:
    """Estimated tokens of everything the model reads except the snippet texts (#318).

    The system prompt, every snippet envelope, the previous answer, the question, and the
    template allowance; what is left of the context budget goes to the snippet texts. Counted on
    the raw prompt, which holds the same text as the chat messages plus the ``<answer>`` cue.
    """
    parts = [system_prompt(language, assistant_name, has_previous_answer(thread_summary)), ""]
    parts += _context_parts(question, snippets, thread_summary, 0)
    parts.append("<answer>")
    # Rendered without its text, an envelope's two newlines form one whitespace run (one token);
    # a text between them splits that run into two, one token more per snippet (#446).
    return estimate_prompt_tokens("\n".join(parts)) + len(snippets)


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
        {
            "role": "system",
            "content": system_prompt(language, assistant_name, has_previous_answer(thread_summary)),
        },
        {"role": "user", "content": user},
    ]
