"""Text chunker for Jira issue documents.

Splits the composed issue text on paragraph boundaries (\\n\\n). Each
chunk is prefixed with `### [ISSUE-KEY] summary` so the embedding model
gets locality context, the same pattern as the Confluence agent.

A paragraph longer than ``max_chars`` becomes several chunks, and a Mermaid diagram stays in one
(polder_sdk.chunking and polder_sdk.diagram_chunks, shared with the other agents). There are no
heading paths: the issue text has no headings.

A change in chunking logic or chunk_max_chars requires an
EMBEDDING_VERSION bump in storage/versioning.py.
"""

from polder_sdk import diagram_chunks


def chunk_text(
    issue_key: str,
    summary: str,
    text: str,
    max_chars: int,
    overlap_chars: int = 0,
    diagram_max_chars: int = 0,
) -> list[str]:
    """Split issue text into chunks with an issue-key prefix.

    Args:
        issue_key:    e.g. "PROJ-123" — used as visible prefix.
        summary:      The issue summary, joined with the key in the prefix.
        text:         Composed issue document.
        max_chars:    Max chars per chunk body (excl. prefix).
        overlap_chars: How many characters the pieces of one long paragraph share.
        diagram_max_chars: A Mermaid block up to this many characters stays whole; 0 = never.

    Returns:
        List of chunk strings. Each chunk starts with the prefix line.
        Empty text → empty list.
    """
    prefix = f"### [{issue_key}] {summary}".strip()
    pieces = diagram_chunks.chunk_text(
        text, max_chars, overlap_chars, diagram_max_chars=diagram_max_chars
    )
    return [f"{prefix}\n\n{piece}" for piece in pieces]
