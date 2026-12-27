"""Find the Mermaid diagram in a code block of a wiki, and write it as a fenced block (#462).

Confluence and Jira keep a diagram in a code macro, not in a ```` ```mermaid ```` fence.
:func:`mermaid_block` turns the content of such a macro into the fence that
:mod:`polder_sdk.diagram_chunks` keeps in one chunk and that the chat can draw. The diagram itself
is copied as it is; only Windows line endings and blank lines around it go.
"""

from __future__ import annotations

import re

from polder_sdk.diagram_chunks import split_mermaid_blocks

#: How far to look for the first statement, past front matter, directives, and comments.
_HEAD_CHARS = 4000
_FRONT_MATTER = re.compile(r"---[ \t]*\n.*?\n---[ \t]*(?:\n|$)", re.DOTALL)
_SKIPPED = re.compile(r"\s+|%%\{.*?\}%%|%%[^\n]*", re.DOTALL)
#: The whole first line of a diagram, so that DOT (``graph {``) or code (``pie = 3``) is not one.
#: The newest types only with ``-beta``: ``block`` or ``packet`` alone is an ordinary word.
_FIRST_LINE = re.compile(
    r"""(?:
        (?:flowchart(?:-elk)?|graph)(?:[ \t]+(?:TB|TD|BT|RL|LR|[<>^v]))?
      | (?:sequence|er|requirement)Diagram
      | (?:class|state)Diagram(?:-v2)?
      | gitGraph(?:[ \t]+(?:LR|TB|BT))?[ \t]*:?
      | gantt | journey | mindmap | timeline | kanban | quadrantChart
      | pie(?:[ \t]+showData)?(?:[ \t]+title[ \t].*)?
      | C4(?:Context|Container|Component|Dynamic|Deployment)
      | (?:architecture|block|packet|radar|sankey|treemap|venn|xychart)-beta(?:[ \t]+horizontal)?
    )[ \t]*(?:;.*|%%.*)?""",
    re.VERBOSE,
)
_BACKTICKS = re.compile(r"`+")


def _starts_as_mermaid(text: str) -> bool:
    head = text[:_HEAD_CHARS].lstrip()
    match = _FRONT_MATTER.match(head)
    at = match.end() if match else 0
    while (skipped := _SKIPPED.match(head, at)) is not None:
        at = skipped.end()
    return _FIRST_LINE.fullmatch(head[at:].split("\n", 1)[0].rstrip()) is not None


def fenced_block(text: str, language: str = "") -> str:
    """``text`` in a fence that nothing in it can close: longer than any run of backticks."""
    fence = "`" * max(3, 1 + max(map(len, _BACKTICKS.findall(text)), default=0))
    return f"{fence}{language}\n{text}\n{fence}"


def mermaid_block(content: str, named: bool = False) -> str | None:
    """The content of a code macro as a fenced Mermaid block; None when it is not a diagram.

    It is one when the macro says so (``named``: its name or its language is ``mermaid``), or when
    its first statement can only start a Mermaid diagram. Content that has a fenced Mermaid block
    of its own (Markdown in a macro) comes back as written.
    """
    text = content.replace("\r\n", "\n").strip("\n")
    if not text.strip():
        return None
    if any(is_diagram for _, is_diagram in split_mermaid_blocks(text)):
        return text
    if not named and not _starts_as_mermaid(text):
        return None
    return fenced_block(text, "mermaid")
