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

Three slips of the model are repaired before parsing (:func:`repair_answer`, and
:class:`AnswerFilter` for a stream): a retrieved id in parentheses (``(filesystem-2-0)``) becomes
a ``[filesystem-2-0]`` marker; a labeled id in brackets (``[Cite: filesystem-2-0]``,
``[back-upschema.html:filesystem-2-0]``) becomes the bare ``[filesystem-2-0]`` marker; and a
title slug in brackets (``[acme-backup-schedule]``) that is not a retrieved id becomes the
``[id]`` of the one snippet it names, or is removed when it names no snippet or several, since it
would otherwise show as raw text.

Fenced code (see :mod:`polder_fusion.code_blocks`) is not repaired: nothing in a block is
repaired, removed, or read as a citation, since a node such as ``A[step-1]`` in a diagram only
looks like one.

After the repairs, and before parsing, both paths undo the prompt's XML escape in fenced and
inline code (see :mod:`polder_fusion.entities`), so citation positions count the decoded text.

A slug names a snippet when, after :func:`slugify`, it equals or ends with one of the snippet's
names: its title, the heading lines of its text, the file name of its URL, and its ``relpath``
and ``path`` metadata (each also without a file extension). Only names of at least
:data:`MIN_NAME_PARTS` parts and :data:`MIN_NAME_LENGTH` characters count, or one-part names of
at least :data:`MIN_SINGLE_PART_NAME_LENGTH` characters, and exactly one snippet must match; see
:meth:`_SnippetNames.resolve` for truncated slugs.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import NamedTuple
from urllib.parse import unquote, urlsplit

from .code_blocks import CodeSplitter, split_code
from .entities import EntityDecoder
from .schema import Citation, Snippet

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


def _markers(answer: str) -> Iterator[tuple[str, int]]:
    """The id and offset of every ``[snippet-id]`` marker outside fenced code, in order."""
    start = 0
    for text, is_code in split_code(answer):
        if not is_code:
            for match in _MARKER_RE.finditer(text):
                if is_citation_id(match.group(1)):
                    yield match.group(1), start + match.start()
        start += len(text)


def parse_citations(answer: str) -> list[Citation]:
    """Return a ``Citation`` per distinct snippet id, with the offset of every marker.

    Fenced code holds no citations.
    """
    positions_by_id: dict[str, list[int]] = defaultdict(list)
    for snippet_id, position in _markers(answer):
        positions_by_id[snippet_id].append(position)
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
    """Remove ``[id]`` occurrences whose ids are in ``invalid_ids``, except in fenced code."""
    invalid_set = set(invalid_ids)
    if not invalid_set:
        return answer

    def _sub(match: re.Match[str]) -> str:
        token = match.group(1)
        return "" if token in invalid_set and is_citation_id(token) else match.group(0)

    return "".join(
        text if is_code else _MARKER_RE.sub(_sub, text) for text, is_code in split_code(answer)
    )


# --- Repairs before parsing --------------------------------------------------------------------

# ``(token)`` with the marker's token class: one character class, so the scan stays linear.
_PAREN_MARKER_RE = re.compile(r"\(([a-z][A-Za-z0-9-]*)\)")
#: A truncation mark inside a slug: the model shortened a long title in the middle.
_ELLIPSIS = r"(?:…|\.\.\.)"
_ELLIPSIS_RE = re.compile(_ELLIPSIS)
# ``[token]`` in the lowercase alphabet of a slug, with at most one truncation mark. Every part is
# one character class and no two adjacent parts share a character, so the scan stays linear.
_SLUG_MARKER = rf"\[([a-z0-9][a-z0-9-]*(?:{_ELLIPSIS}[a-z0-9-]*)?)\]"
_SLUG_MARKER_RE = re.compile(_SLUG_MARKER)
#: A title slug: lowercase ASCII letters and digits in at least three hyphen-separated parts.
_SLUG_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+){2,}")
#: One or more hyphen-separated parts: each side of a truncated slug.
_SLUG_PARTS_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_LETTER_RE = re.compile(r"[a-z]")
# After a bracketed token these characters make it markdown link syntax (``[text](url)``,
# ``[text][ref]``, ``[ref]: url``), which is left alone.
_LINK_FOLLOWERS = frozenset("([:")
_HORIZONTAL_SPACE = " \t"
#: Labels the model writes before an id, as in ``[Cite: fs-0-0]``; compared case-insensitively.
CITATION_LABELS = frozenset(
    {
        "cite",
        "citation",
        "source",
        "src",
        "ref",
        "reference",
        "bron",
        "bronvermelding",
        "referentie",
    }
)
# ``[text]`` with no bracket or line break inside: a candidate labeled marker. One negated
# character class that excludes ``[``, so attempts never overlap and the scan stays linear.
_BRACKETED_RE = re.compile(r"\[([^\[\]\n]*)\]")


def _split_truncation(token: str) -> tuple[str, str | None]:
    """Split ``token`` at its first truncation mark: ``(head, tail)``, or ``(token, None)``.

    The hyphens next to the mark are dropped, so ``acme-…-schedule`` gives ``acme`` and
    ``schedule``.
    """
    mark = _ELLIPSIS_RE.search(token)
    if mark is None:
        return token, None
    return token[: mark.start()].rstrip("-"), token[mark.end() :].lstrip("-")


def _part_count(slug: str) -> int:
    return slug.count("-") + 1 if slug else 0


def is_title_slug(token: str) -> bool:
    """True when ``token`` (without brackets) looks like a slug the model made from a title.

    Lowercase letters and digits in at least three hyphen-separated parts, at least one letter
    (so a bracketed date such as ``2024-03-15`` stays), and not citation-shaped: a citation-shaped
    token goes through :func:`validate` instead. One truncation mark (``…`` or ``...``) may stand
    for an elided middle or end, as in ``acme-finance-…-per-kilometer``; the parts on both sides
    together count.
    """
    if (
        len(token) > MAX_CITATION_ID_LENGTH
        or _LETTER_RE.search(token) is None
        or is_citation_id(token)
    ):
        return False
    head, tail = _split_truncation(token)
    if tail is None:
        return _SLUG_RE.fullmatch(token) is not None
    return (
        _SLUG_PARTS_RE.fullmatch(head) is not None
        and (not tail or _SLUG_PARTS_RE.fullmatch(tail) is not None)
        and _part_count(head) + _part_count(tail) >= 3
    )


# --- Mapping a slug to the snippet it names ----------------------------------------------------

#: A name must have at least this many hyphen-separated parts and this many characters before a
#: slug can map to it, so a short or generic word (``budget``, ``notes``, ``handbook``) never
#: turns a slug into a citation.
MIN_NAME_PARTS = 2
MIN_NAME_LENGTH = 8
#: A name of one part (no hyphen) counts from this many characters, so a long single word such as
#: ``verlofregeling`` or ``reiskostenregeling`` can name a snippet. Truncated heads still need
#: :data:`MIN_NAME_PARTS` parts.
MIN_SINGLE_PART_NAME_LENGTH = 12
_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")
# A file extension at the end: a dot and one to five letters or digits, at least one a letter.
_EXTENSION_RE = re.compile(r"\.(?=[A-Za-z0-9]{1,5}$)[0-9]*[A-Za-z][A-Za-z0-9]*$")
# A heading line in snippet text: a markdown heading (``### back-upschema.html``) or a section
# label such as ``[title] ...`` or ``[h2] ...`` that the filesystem agent writes for HTML.
_HEADING_RE = re.compile(r"^[ \t]*(?:#{1,6}|\[[a-z][a-z0-9]{0,15}\])[ \t]+([^\n]+)$", re.MULTILINE)
_PATH_SEPARATOR_RE = re.compile(r"[\\/]")
#: Snippet metadata keys whose value is a file path; the gateway fills them for the filesystem
#: agent. The file name is a name of the snippet, and so is the whole of ``relpath``.
_PATH_KEYS = ("relpath", "path")
_RELATIVE_PATH_KEY = "relpath"


def slugify(text: str) -> str:
    """The slug rule the model follows: accents folded, lowercase, other characters to ``-``.

    ``Dijkzicht Conserven B.V. — Financiën`` gives ``dijkzicht-conserven-b-v-financien``.
    Characters without an ASCII base letter (``ß``, ``ø``, non-Latin scripts) become separators.
    """
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    return _NON_SLUG_RE.sub("-", folded).strip("-")


def _is_specific(slug: str) -> bool:
    return len(slug) >= MIN_NAME_LENGTH and _part_count(slug) >= MIN_NAME_PARTS


def _is_specific_name(name: str) -> bool:
    """True when ``name`` may name a snippet: specific, or one long part."""
    return _is_specific(name) or len(name) >= MIN_SINGLE_PART_NAME_LENGTH


def _first_part(slug: str) -> str:
    return slug.partition("-")[0]


def _with_stem(value: str) -> Iterator[str]:
    """``value``, and ``value`` without its file extension when it has one."""
    yield value
    extension = _EXTENSION_RE.search(value)
    if extension is not None and extension.start() > 0:
        yield value[: extension.start()]


def _last_segment(path: str) -> str:
    return _PATH_SEPARATOR_RE.split(path.rstrip("\\/"))[-1]


def _url_file_name(url: str) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:  # a malformed URL names nothing
        return ""
    return _last_segment(unquote(path))


def _snippet_names(snippet: Snippet) -> Iterator[str]:
    """Every string a model might slug to name ``snippet``, before slugging."""
    yield from _with_stem(snippet.title)
    for heading in _HEADING_RE.finditer(snippet.text):
        yield from _with_stem(heading.group(1))
    yield from _with_stem(_url_file_name(snippet.url))
    for key in _PATH_KEYS:
        value = snippet.metadata.get(key)
        if isinstance(value, str):
            yield from _with_stem(_last_segment(value))
    relative = snippet.metadata.get(_RELATIVE_PATH_KEY)
    if isinstance(relative, str):
        yield from _with_stem(relative)


class _SnippetNames:
    """The retrieved snippet ids, and the slugged names that point at each snippet.

    A snippet given as a bare id string has no names: a slug never maps to it.
    """

    def __init__(self, snippets: Iterable[str | Snippet]) -> None:
        ids: set[str] = set()
        owners: dict[str, set[str]] = defaultdict(set)
        for snippet in snippets:
            if isinstance(snippet, str):
                ids.add(snippet)
                continue
            ids.add(snippet.id)
            for name in {slugify(raw) for raw in _snippet_names(snippet)}:
                if _is_specific_name(name):
                    owners[name].add(snippet.id)
        self.ids = frozenset(ids)
        self._owners = dict(owners)
        # Names by their first part: a specific truncated head (two parts or more) always holds a
        # whole first part, so only names in its bucket can start with it.
        self._by_first_part: dict[str, list[str]] = defaultdict(list)
        for name in self._owners:
            self._by_first_part[_first_part(name)].append(name)
        self._resolved: dict[str, str | None] = {}

    def resolve(self, slug: str) -> str | None:
        """The id of the one snippet ``slug`` names; None when no snippet or several do.

        ``slug`` names a snippet when it equals one of the snippet's names or ends with ``-`` and
        a name (a prefix such as an organization name is tolerated). A truncated slug
        ``head…tail`` also names a snippet when one name starts with ``head`` and ends with
        ``tail``; ``head`` must then itself be specific (see :data:`MIN_NAME_PARTS`). Results are
        cached per slug, and a truncated slug only compares names that share its first part, so
        the cost per marker is bounded by the slug length and the number of names.
        """
        if slug in self._resolved:
            return self._resolved[slug]
        head, tail = _split_truncation(slug)
        owners: set[str] = set()
        if tail is None:
            self._add_suffix_owners(slug, owners)
        else:
            if tail:
                self._add_suffix_owners(tail, owners)
            if _is_specific(head):
                shortest = len(head) + len(tail)
                for name in self._by_first_part.get(_first_part(head), ()):
                    if len(owners) > 1:
                        break
                    if len(name) >= shortest and name.startswith(head) and name.endswith(tail):
                        owners |= self._owners[name]
        resolved = next(iter(owners)) if len(owners) == 1 else None
        self._resolved[slug] = resolved
        return resolved

    def _add_suffix_owners(self, slug: str, owners: set[str]) -> None:
        """Add the owners of every name that ``slug`` equals or ends with after a hyphen."""
        start = 0
        while start >= 0 and len(owners) <= 1:
            owners |= self._owners.get(slug[start:], set())
            hyphen = slug.find("-", start)
            start = hyphen + 1 if hyphen >= 0 else -1


def _parenthesized_ids_to_markers(answer: str, snippet_ids: frozenset[str]) -> str:
    """Rewrite ``(id)`` as ``[id]`` when ``id`` is one of ``snippet_ids``; same length."""

    def _sub(match: re.Match[str]) -> str:
        token = match.group(1)
        return f"[{token}]" if token in snippet_ids else match.group(0)

    return _PAREN_MARKER_RE.sub(_sub, answer)


def _labeled_id(token: str, snippet_ids: frozenset[str]) -> str | None:
    """The id that the bracketed ``token`` cites after a label, or None.

    ``token`` (without brackets) cites the id after its last ``:``, with spaces or tabs around
    it allowed, in two cases:

    - the text before the colon is one of :data:`CITATION_LABELS` (``Cite: fs-9-9``) and the id
      is citation-shaped; it is returned whether or not it was retrieved, so an unretrieved id is
      reported and removed by :func:`validate` like a bare ``[fs-9-9]``;
    - the id is one of ``snippet_ids``, whatever comes before the colon
      (``back-upschema.html:fs-0-0``).

    Anything else, such as ``Note: see appendix`` or a time ``10:30``, cites nothing. Only one id
    is read: the parser has no ``[a, b]`` list form either.
    """
    if len(token) > MAX_CITATION_ID_LENGTH:
        return None
    label, colon, cited = token.rpartition(":")
    if not colon:
        return None
    cited = cited.strip(_HORIZONTAL_SPACE)
    if cited in snippet_ids:
        return cited
    if label.strip(_HORIZONTAL_SPACE).lower() in CITATION_LABELS and is_citation_id(cited):
        return cited
    return None


def _labeled_ids_to_markers(answer: str, snippet_ids: frozenset[str]) -> str:
    """Rewrite ``[label: id]`` and ``[text:id]`` as ``[id]`` (see :func:`_labeled_id`).

    Unlike a slug, a labeled marker is rewritten whatever follows it: two adjacent citations
    ``[Cite: a][Cite: b]`` have the shape of a markdown reference link.
    """

    def _sub(match: re.Match[str]) -> str:
        cited = _labeled_id(match.group(1), snippet_ids)
        return match.group(0) if cited is None else f"[{cited}]"

    return _BRACKETED_RE.sub(_sub, answer)


def _marker_repairs(answer: str, snippet_ids: frozenset[str]) -> str:
    """The repairs that turn a near-marker of an id into ``[id]``: parentheses, then labels."""
    return _labeled_ids_to_markers(_parenthesized_ids_to_markers(answer, snippet_ids), snippet_ids)


def _repairs_slug(token: str, snippet_ids: frozenset[str]) -> bool:
    """True when the bracketed ``token`` is a title slug that the repair maps or removes."""
    return token not in snippet_ids and is_title_slug(token)


def _repair_slugs(
    answer: str, names: _SnippetNames, next_char: str | None, stripped: list[str]
) -> tuple[str, int]:
    """Map or remove ``[slug]`` markers that are no retrieved id; return the text and the maps.

    A slug that names exactly one snippet becomes that snippet's ``[id]`` marker. Any other slug
    is removed with the spaces or tabs before it and appended to ``stripped``. ``next_char`` is
    the character that follows ``answer`` (None at the end of the answer), so a marker at the
    very end can still be recognized as a link label.
    """
    pieces: list[str] = []
    last = 0
    mapped = 0
    for match in _SLUG_MARKER_RE.finditer(answer):
        token = match.group(1)
        if not _repairs_slug(token, names.ids):
            continue
        end = match.end()
        follower = answer[end] if end < len(answer) else next_char
        if follower is not None and follower in _LINK_FOLLOWERS:
            continue
        snippet_id = names.resolve(token)
        if snippet_id is not None:
            pieces.append(answer[last : match.start()])
            pieces.append(f"[{snippet_id}]")
            mapped += 1
        else:
            pieces.append(answer[last : match.start()].rstrip(_HORIZONTAL_SPACE))
            stripped.append(token)
        last = end
    if not pieces:
        return answer, 0
    pieces.append(answer[last:])
    return "".join(pieces), mapped


def _distinct(tokens: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(tokens))


class Repaired(NamedTuple):
    """Result of :func:`repair_answer`."""

    #: The repaired answer.
    text: str
    #: Slugs that were removed because they named no snippet or several, distinct, in order.
    stripped: list[str]
    #: Number of slugs that were turned into a citation.
    mapped: int


def repair_answer(
    answer: str,
    snippets: Iterable[str | Snippet],
    *,
    next_char: str | None = None,
    entities: frozenset[str] = frozenset(),
) -> Repaired:
    """Repair citation slips in ``answer`` before :func:`parse_citations` reads it.

    - ``(id)`` becomes ``[id]`` when ``id`` is exactly the id of one of ``snippets``; any other
      parenthesized text is left alone.
    - ``[label: id]`` and ``[text:id]`` become ``[id]`` (see :func:`_labeled_id`): after a label
      from :data:`CITATION_LABELS` any citation-shaped id, after other text only a retrieved id.
    - A bracketed title slug (see :func:`is_title_slug`) that is not a snippet id becomes the
      ``[id]`` of the one snippet it names (see :meth:`_SnippetNames.resolve`), or is removed
      together with the spaces or tabs before it when it names no snippet or several. Bracketed
      prose (``[see appendix]``, ``[1]``, ``[wiki-setup]``) and markdown link labels are left
      alone.
    - Fenced code is not repaired.
    - Then ``entities`` are decoded in fenced and inline code (see
      :class:`polder_fusion.entities.EntityDecoder`).

    ``snippets`` are the retrieved snippets; a bare id string stands for a snippet without names.
    ``next_char`` is the character that follows ``answer`` when it is part of a longer text.
    ``entities`` are the ones the prompt held (:func:`polder_fusion.entities.escaped_entities`).
    """
    names = _SnippetNames(snippets)
    stripped: list[str] = []
    pieces: list[str] = []
    mapped = 0
    decoder = EntityDecoder(entities)
    segments = split_code(answer)
    for index, (text, is_code) in enumerate(segments):
        if is_code:
            pieces.append(decoder.feed(text, is_code=True))
            continue
        # Prose before a block ends in a line break, so no link follows its last marker.
        follower = next_char if index == len(segments) - 1 else None
        repaired, count = _repair_slugs(_marker_repairs(text, names.ids), names, follower, stripped)
        pieces.append(decoder.feed(repaired, is_code=False))
        mapped += count
    pieces.append(decoder.flush())
    return Repaired("".join(pieces), _distinct(stripped), mapped)


def normalize_answer(
    answer: str, snippets: Iterable[str | Snippet], *, next_char: str | None = None
) -> str:
    """The repaired text of :func:`repair_answer`."""
    return repair_answer(answer, snippets, next_char=next_char).text


# Tails that may still grow into a marker: an opening parenthesis and token characters, or an
# opening bracket and any text up to a bracket or line break (a labeled marker may hold any text
# before its colon, a slug a truncation mark).
_OPEN_PAREN_TAIL_RE = re.compile(r"\([A-Za-z0-9-]*")
_OPEN_BRACKET_TAIL_RE = re.compile(r"\[[^\[\]\n]*")
#: Longest tail held back after an opener: the opener, a token, and the closing bracket.
_MAX_HELD_TAIL = MAX_CITATION_ID_LENGTH + 2
# A closed slug marker at the end: the character after it decides whether it is a link label.
_CLOSED_TAIL_RE = _SLUG_MARKER_RE
#: Spaces held back so a slug marker in the next piece can take them along. Bounded, so a
#: long run of spaces cannot make every piece rescan it.
_MAX_HELD_SPACE = 16


class AnswerFilter:
    """Apply :func:`repair_answer` to a streamed answer, one piece at a time.

    A piece is passed on at once, except for a tail that may still change: an unclosed ``[``
    with text up to a line break after it, an unclosed ``(`` with marker characters after it
    (at most :data:`MAX_CITATION_ID_LENGTH` characters after either), a closed slug marker whose
    next character is unknown, the spaces or tabs before them (a removed slug takes them along),
    and a line that may still open a code block (see :class:`CodeSplitter`). Code itself is passed
    on at once, not repaired. ``entities`` are decoded in fenced and inline code (see
    :class:`polder_fusion.entities.EntityDecoder`), which also holds back a tail of code that may
    still grow into one. Concatenating every :meth:`feed` result and :meth:`flush` gives
    ``repair_answer(whole_answer, snippets, entities=entities).text``, except that a removed slug
    takes at most ``_MAX_HELD_SPACE`` spaces before it along. :attr:`stripped` and :attr:`mapped`
    report the slug repairs so far.
    """

    def __init__(
        self, snippets: Iterable[str | Snippet], entities: frozenset[str] = frozenset()
    ) -> None:
        self._names = _SnippetNames(snippets)
        self._decoder = EntityDecoder(entities)
        self._splitter = CodeSplitter()
        self._pending = ""
        self._stripped: list[str] = []
        #: Number of slugs turned into a citation so far.
        self.mapped = 0

    @property
    def stripped(self) -> list[str]:
        """Slugs removed so far because they named no snippet or several, distinct, in order."""
        return _distinct(self._stripped)

    def feed(self, piece: str) -> str:
        """Add ``piece`` and return the repaired text that is safe to pass on now."""
        out = self._add(self._splitter.feed(piece))
        return out + self._emit(self._safe_cut())

    def flush(self) -> str:
        """Return the repaired remainder at the end of the stream."""
        out = self._add(self._splitter.flush())
        return out + self._emit(len(self._pending)) + self._decoder.flush()

    def _add(self, segments: Iterable[tuple[str, bool]]) -> str:
        """Queue prose for repair; code is not repaired and goes out after the prose before it."""
        out: list[str] = []
        for text, is_code in segments:
            if is_code:
                out.append(self._emit(len(self._pending)))
                out.append(self._decoder.feed(text, is_code=True))
            else:
                self._pending += text
        return "".join(out)

    def _safe_cut(self) -> int:
        pending = self._pending
        cut = len(pending)
        # A marker holds no opener of its own kind, so only the last ``(`` and the last ``[``
        # can start one that is still incomplete; hold back from the earlier of the two.
        paren = pending.rfind("(")
        if (
            paren >= 0
            and len(pending) - paren <= _MAX_HELD_TAIL
            and _OPEN_PAREN_TAIL_RE.fullmatch(pending, paren) is not None
        ):
            cut = paren
        bracket = pending.rfind("[")
        if 0 <= bracket < cut and len(pending) - bracket <= _MAX_HELD_TAIL:
            if _OPEN_BRACKET_TAIL_RE.fullmatch(pending, bracket) is not None:
                cut = bracket
            else:
                closed = _CLOSED_TAIL_RE.fullmatch(pending, bracket)
                if closed is not None and _repairs_slug(closed.group(1), self._names.ids):
                    cut = bracket
        floor = max(0, cut - _MAX_HELD_SPACE)
        while cut > floor and pending[cut - 1] in _HORIZONTAL_SPACE:
            cut -= 1
        return cut

    def _emit(self, cut: int) -> str:
        head, self._pending = self._pending[:cut], self._pending[cut:]
        if not head:
            return ""
        next_char = self._pending[0] if self._pending else None
        names = self._names
        text, mapped = _repair_slugs(
            _marker_repairs(head, names.ids), names, next_char, self._stripped
        )
        self.mapped += mapped
        return self._decoder.feed(text, is_code=False)
