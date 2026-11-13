"""Parse, validate, and strip ``[id]`` citation markers in fused answers.

The model cites evidence with ``[snippet-id]`` markers that match ``Snippet.id``. A snippet id
starts with the id of the agent that minted it, followed by a hyphen, optional alphanumeric
segments, and a numeric tail::

    wiki-1            <agent>-<index>
    filesystem-2-19   <agent>-<index>-<chunk>
    issues-ABC-385-0  <agent>-<key segments>-<seq>

The agent id is any lowercase id (``[a-z][a-z0-9-]*``), so new agents need no change here.
Bracketed prose without a numeric tail (``[note]``, ``[TODO]``, ``[wiki-setup]``) is never a
citation. A citation-shaped marker whose id was not among the retrieved snippets is treated as
hallucinated: it is stripped from the answer and reported in ``invalidCitations``. That also
applies to prose that merely looks like an id (``[stage-1]``); stripping it is the safe side.

Two slips of the model are repaired before parsing (:func:`normalize_answer`, and
:class:`AnswerFilter` for a stream): a retrieved id in parentheses (``(filesystem-2-0)``) becomes
a ``[filesystem-2-0]`` marker, and a title slug in brackets (``[acme-backup-schedule]``) that is
not a retrieved id is removed, since it would otherwise show as raw text.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Iterator

from .schema import Citation

#: Lowercase agent id, as in :data:`polder_fusion.schema.AGENT_ID_PATTERN`.
_AGENT_ID = r"[a-z][a-z0-9-]*"
#: Snippet id: agent id, hyphen, optional ``<alnum>-`` segments, numeric tail.
CITATION_ID = rf"{_AGENT_ID}-(?:[A-Za-z0-9]+-)*[0-9]+"
#: Longer bracketed tokens are never citations. The bound keeps the shape check cheap: the
#: model's output is shaped by retrieved text, and an unbounded id would make it quadratic.
MAX_CITATION_ID_LENGTH = 200

_CITATION_ID_RE = re.compile(CITATION_ID)
# Candidate markers: one character class, so scanning stays linear in the answer length.
_MARKER_RE = re.compile(r"\[([a-z][A-Za-z0-9-]*)\]")


def is_citation_id(token: str) -> bool:
    """True when ``token`` (without brackets) has the shape of a snippet id."""
    return len(token) <= MAX_CITATION_ID_LENGTH and _CITATION_ID_RE.fullmatch(token) is not None


def _markers(answer: str) -> Iterator[re.Match[str]]:
    """Every ``[snippet-id]`` marker in ``answer``, in order."""
    for match in _MARKER_RE.finditer(answer):
        if is_citation_id(match.group(1)):
            yield match


def parse_citations(answer: str) -> list[Citation]:
    """Return a ``Citation`` per distinct snippet id, with the offset of every marker."""
    positions_by_id: dict[str, list[int]] = defaultdict(list)
    for match in _markers(answer):
        positions_by_id[match.group(1)].append(match.start())
    return [
        Citation(snippetId=snippet_id, positions=positions)
        for snippet_id, positions in positions_by_id.items()
    ]


def validate(
    citations: list[Citation],
    valid_snippet_ids: Iterable[str],
) -> tuple[list[Citation], list[str]]:
    """Split ``citations`` into (valid, invalid_ids): valid ids were actually retrieved."""
    valid_set = set(valid_snippet_ids)
    valid: list[Citation] = []
    invalid_ids: list[str] = []
    for citation in citations:
        if citation.snippetId in valid_set:
            valid.append(citation)
        else:
            invalid_ids.append(citation.snippetId)
    return valid, invalid_ids


def strip_invalid(answer: str, invalid_ids: Iterable[str]) -> str:
    """Remove ``[id]`` occurrences whose ids are in ``invalid_ids``."""
    invalid_set = set(invalid_ids)
    if not invalid_set:
        return answer

    def _sub(match: re.Match[str]) -> str:
        token = match.group(1)
        return "" if token in invalid_set and is_citation_id(token) else match.group(0)

    return _MARKER_RE.sub(_sub, answer)


# --- Repairs before parsing --------------------------------------------------------------------

# ``(token)`` with the marker's token class: one character class, so the scan stays linear.
_PAREN_MARKER_RE = re.compile(r"\(([a-z][A-Za-z0-9-]*)\)")
# ``[token]`` in the lowercase alphabet of a slug; the same single-class, linear shape.
_SLUG_MARKER_RE = re.compile(r"\[([a-z0-9][a-z0-9-]*)\]")
#: A title slug: lowercase ASCII letters and digits in at least three hyphen-separated parts.
_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+){2,}")
_LETTER_RE = re.compile(r"[a-z]")
# After a bracketed token these characters make it markdown link syntax (``[text](url)``,
# ``[text][ref]``, ``[ref]: url``), which is left alone.
_LINK_FOLLOWERS = frozenset("([:")
_HORIZONTAL_SPACE = " \t"


def is_title_slug(token: str) -> bool:
    """True when ``token`` (without brackets) looks like a slug the model made from a title.

    Lowercase letters and digits in at least three hyphen-separated parts, at least one letter
    (so a bracketed date such as ``2024-03-15`` stays), and not citation-shaped: a citation-shaped
    token goes through :func:`validate` instead.
    """
    return (
        len(token) <= MAX_CITATION_ID_LENGTH
        and _SLUG_RE.fullmatch(token) is not None
        and _LETTER_RE.search(token) is not None
        and not is_citation_id(token)
    )


def _parenthesized_ids_to_markers(answer: str, snippet_ids: frozenset[str]) -> str:
    """Rewrite ``(id)`` as ``[id]`` when ``id`` is one of ``snippet_ids``; same length."""

    def _sub(match: re.Match[str]) -> str:
        token = match.group(1)
        return f"[{token}]" if token in snippet_ids else match.group(0)

    return _PAREN_MARKER_RE.sub(_sub, answer)


def _strip_title_slugs(answer: str, snippet_ids: frozenset[str], next_char: str | None) -> str:
    """Remove ``[slug]`` markers that are no retrieved id, with the spaces or tabs before them.

    ``next_char`` is the character that follows ``answer`` (None at the end of the answer), so a
    marker at the very end can still be recognized as a link label.
    """
    pieces: list[str] = []
    last = 0
    for match in _SLUG_MARKER_RE.finditer(answer):
        token = match.group(1)
        if token in snippet_ids or not is_title_slug(token):
            continue
        end = match.end()
        follower = answer[end] if end < len(answer) else next_char
        if follower is not None and follower in _LINK_FOLLOWERS:
            continue
        pieces.append(answer[last : match.start()].rstrip(_HORIZONTAL_SPACE))
        last = end
    if not pieces:
        return answer
    pieces.append(answer[last:])
    return "".join(pieces)


def normalize_answer(
    answer: str, snippet_ids: Iterable[str], *, next_char: str | None = None
) -> str:
    """Repair citation slips in ``answer`` before :func:`parse_citations` reads it.

    - ``(id)`` becomes ``[id]`` when ``id`` is exactly one of ``snippet_ids``; any other
      parenthesized text is left alone.
    - A bracketed title slug (see :func:`is_title_slug`) that is not one of ``snippet_ids`` is
      removed together with the spaces or tabs before it. Bracketed prose (``[see appendix]``,
      ``[1]``, ``[wiki-setup]``) and markdown link labels are left alone.

    ``next_char`` is for :class:`AnswerFilter`, which repairs a stream piece by piece.
    """
    ids = frozenset(snippet_ids)
    return _strip_title_slugs(_parenthesized_ids_to_markers(answer, ids), ids, next_char)


# A tail that may still grow into a marker: an opening bracket and token characters.
_OPEN_TAIL_RE = re.compile(r"[\[(][A-Za-z0-9-]*")
# A closed slug marker at the end: the character after it decides whether it is a link label.
_CLOSED_TAIL_RE = re.compile(r"\[([a-z0-9][a-z0-9-]*)\]")
#: Spaces held back so a slug marker in the next piece can take them along. Bounded, so a
#: long run of spaces cannot make every piece rescan it.
_MAX_HELD_SPACE = 16


class AnswerFilter:
    """Apply :func:`normalize_answer` to a streamed answer, one piece at a time.

    A piece is passed on at once, except for a tail that may still change: an unclosed ``[`` or
    ``(`` with marker characters after it (at most :data:`MAX_CITATION_ID_LENGTH` of them), a
    closed slug marker whose next character is unknown, and the spaces or tabs before either
    (a removed slug takes them along). Concatenating every :meth:`feed` result and :meth:`flush`
    gives ``normalize_answer(whole_answer, snippet_ids)``, except that a removed slug takes at
    most ``_MAX_HELD_SPACE`` spaces before it along.
    """

    def __init__(self, snippet_ids: Iterable[str]) -> None:
        self._ids = frozenset(snippet_ids)
        self._pending = ""

    def feed(self, piece: str) -> str:
        """Add ``piece`` and return the repaired text that is safe to pass on now."""
        self._pending += piece
        return self._emit(self._safe_cut())

    def flush(self) -> str:
        """Return the repaired remainder at the end of the stream."""
        return self._emit(len(self._pending))

    def _safe_cut(self) -> int:
        pending = self._pending
        cut = len(pending)
        opener = max(pending.rfind("["), pending.rfind("("))
        if opener >= 0 and cut - opener <= MAX_CITATION_ID_LENGTH + 2:
            if _OPEN_TAIL_RE.fullmatch(pending, opener) is not None:
                cut = opener
            else:
                closed = _CLOSED_TAIL_RE.fullmatch(pending, opener)
                if closed is not None and self._strippable(closed.group(1)):
                    cut = opener
        floor = max(0, cut - _MAX_HELD_SPACE)
        while cut > floor and pending[cut - 1] in _HORIZONTAL_SPACE:
            cut -= 1
        return cut

    def _strippable(self, token: str) -> bool:
        return token not in self._ids and is_title_slug(token)

    def _emit(self, cut: int) -> str:
        head, self._pending = self._pending[:cut], self._pending[cut:]
        if not head:
            return ""
        next_char = self._pending[0] if self._pending else None
        ids = self._ids
        return _strip_title_slugs(_parenthesized_ids_to_markers(head, ids), ids, next_char)
