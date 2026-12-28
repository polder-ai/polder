"""Undo the prompt's XML escape in the code of an answer.

The prompt holds the snippets, the question, and the previous answer XML-escaped (see
:mod:`polder_fusion.prompt`), so the model reads ``-->`` as ``--&gt;`` and may copy it like that.
Markdown shows an entity in prose as its character, but in code it shows the entity, and a
Mermaid diagram with one is not drawn. So fenced code and inline code of the answer get the
characters back: only the four entities of the escape, and only those that the prompt which was
sent really held. Prose stays as the model wrote it, except after a backtick without a partner on
the same line (see :class:`EntityDecoder`), and the prompt is never changed.
"""

from __future__ import annotations

import re

#: The reverse of ``prompt._xml_escape``: each entity and the character it stands for.
ENTITIES = {"&amp;": "&", "&lt;": "<", "&gt;": ">", "&quot;": '"'}

#: A held tail is a proper prefix of an entity, so it is shorter than the longest one.
_LONGEST_ENTITY = max(map(len, ENTITIES))
# A backtick run, or a character that may start an entity or ends a line.
_SPECIAL_RE = re.compile(r"`+|[&\n]")


def escaped_entities(content: str | list[dict[str, str]]) -> frozenset[str]:
    """The entities of :data:`ENTITIES` that the rendered prompt ``content`` holds.

    ``content`` is the raw prompt or the chat messages, as sent. An escaped entity does not
    count as the entity itself: ``&amp;gt;`` holds ``&amp;``, not ``&gt;``.
    """
    texts = [content] if isinstance(content, str) else [message["content"] for message in content]
    return frozenset(entity for entity in ENTITIES if any(entity in text for text in texts))


class EntityDecoder:
    """Decode ``entities`` in the code of an answer that arrives in pieces.

    :meth:`feed` takes the answer in order, each piece marked as fenced code or prose (see
    :class:`polder_fusion.code_blocks.CodeSplitter`). Fenced code is decoded throughout. In prose
    only inline code is, read from left to right without looking ahead: a run of backticks opens
    a span, the next run of the same length closes it, and a line break ends it. A span that is
    never closed is therefore decoded up to the end of its line, and one that goes on over a line
    break only up to that break.

    The text is scanned once and what was decoded is not read again, so ``&amp;gt;`` gives
    ``&gt;``. A tail that may still grow into an entity is held back until the next piece. Pieces
    can be cut anywhere: the joined results are the same. Without ``entities`` every piece is
    passed on as it is.
    """

    def __init__(self, entities: frozenset[str]) -> None:
        self._characters = {
            entity: character for entity, character in ENTITIES.items() if entity in entities
        }
        self._prefixes = frozenset(
            entity[:length] for entity in self._characters for length in range(1, len(entity))
        )
        self._in_block = False
        self._held = ""
        # The length of the backtick run that the text so far ends in; it counts once another
        # character follows, since the next piece may make it longer.
        self._run = 0
        # The length of the run that opened the inline code span; 0 outside one.
        self._span = 0

    def feed(self, text: str, is_code: bool) -> str:
        """Add ``text``, fenced code when ``is_code``, and return what is decoded so far."""
        if not self._characters or not text:
            return text
        out: list[str] = []
        if is_code != self._in_block:
            # A block starts and ends at a line break: nothing carries over.
            out.append(self.flush())
            self._in_block = is_code
        text, self._held = self._held + text, ""
        copied = 0  # ``text`` up to here is in ``out``
        end = 0  # the end of what was read last
        for match in _SPECIAL_RE.finditer(text):
            start, token = match.start(), match[0]
            if start > end:
                self._end_run()
            end = match.end()
            if token.startswith("`"):
                if not is_code:
                    self._run += len(token)
                continue
            self._end_run()
            if token == "\n":
                self._span = 0
            elif is_code or self._span:
                entity = next((e for e in self._characters if text.startswith(e, start)), None)
                if entity is not None:
                    out += (text[copied:start], self._characters[entity])
                    copied = end = start + len(entity)
                # The length check first: slicing every long tail would make this quadratic.
                elif len(text) - start < _LONGEST_ENTITY and text[start:] in self._prefixes:
                    self._held = text[start:]
                    out.append(text[copied:start])
                    return "".join(out)
        if end < len(text):
            self._end_run()
        out.append(text[copied:])
        return "".join(out)

    def flush(self) -> str:
        """Return the held tail as it is, at the end of the answer, and start afresh."""
        held, self._held = self._held, ""
        self._run = self._span = 0
        return held

    def _end_run(self) -> None:
        """Count the backtick run that has just ended: it opens or closes an inline code span."""
        if not self._run:
            return
        if not self._span:
            self._span = self._run
        elif self._run == self._span:
            self._span = 0
        self._run = 0
