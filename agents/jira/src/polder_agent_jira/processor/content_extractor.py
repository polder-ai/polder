"""Compose a single embedding-ready document per Jira issue.

The composed document combines summary, description, comments,
attachments, links, transitions and custom fields into one block of
plain text. This is what gets chunked + embedded.

Wiki markup (used by Jira Server 7.x descriptions and comments) is converted
to lightweight plain text: code blocks, headings, and lists are preserved
without their markup characters. We do NOT call out to a full Confluence/
Jira parser, to keep the agent dependency-light and offline-stable.

Inline image tokens (`!screenshot.png!`, `!screenshot.png|thumbnail!`) are
rewritten to the shared image marker `[{IMAGE_MARKER_LABEL}: {file_name} — {excerpt}]`
so the OCR text of the attachment is embedded at its original position in
the issue text.

A Mermaid diagram in a `{code}`, `{noformat}`, or `{mermaid}` block, or in a Markdown fence, becomes
a ```mermaid block and is copied as it is, so the index keeps it in one chunk and the chat can
draw it (#462).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from polder_sdk.diagram_chunks import split_mermaid_blocks
from polder_sdk.mermaid_text import mermaid_block

_WIKI_HEADING = re.compile(r"^h([1-6])\.\s*", re.MULTILINE)
_WIKI_BOLD = re.compile(r"\*([^*\n]+)\*")
_WIKI_ITALIC = re.compile(r"_([^_\n]+)_")
_WIKI_NOFORMAT = re.compile(r"\{noformat\}(.*?)\{noformat\}", re.DOTALL)
_WIKI_QUOTE = re.compile(r"\{quote\}(.*?)\{quote\}", re.DOTALL)
# Only at the start of a run of blanks: from every place in a long run is quadratic.
_TRAILING_BLANKS = re.compile(r"(?<![ \t])[ \t]+\n")
# The start of a block whose body is text as typed: {code:title=x|mermaid}...{code}
_WIKI_VERBATIM = re.compile(r"\{(code|noformat|mermaid)(?::([^{}\n]*))?\}")

# Jira wiki inline image: !name.png! or !name.png|thumbnail,width=200!
_WIKI_IMAGE = re.compile(
    r"!([^!|\n]+\.(?:png|jpe?g|gif|webp))(?:\|[^!\n]*)?!",
    re.IGNORECASE,
)

# Max OCR characters carried inside one image marker.
IMAGE_EXCERPT_CHARS: int = 200

# Label of the image marker. It is part of the stored corpus format, not UI
# text: it is written into every issue's full_text, hashed for re-embed
# detection, and embedded, and the other agents emit the same marker. Renaming
# it changes full_text and requires an EXTRACTION_VERSION bump plus a re-ingest.
IMAGE_MARKER_LABEL: str = "image"

# Sentinel used to shield finished markers from the remaining wiki rewrites
# (underscores in file names would otherwise be eaten by the italic rule and
# the brackets by the bare-link rule). NUL can never occur in the source:
# xml_parser strips illegal XML 1.0 control bytes on read.
_MARKER_SENTINEL = "\x00IMG{}\x00"
_DIAGRAM_SENTINEL = "\x00MMD{}\x00"
_PARKED_MARKER = re.compile(r"\x00IMG(\d+)\x00")
_PARKED_DIAGRAM = re.compile(r"\x00MMD(\d+)\x00")


def _ocr_excerpt(text: str | None) -> str:
    """Collapse OCR output to a single-line excerpt for an image marker."""
    if not text:
        return ""
    flat = " ".join(text.split())
    return flat[:IMAGE_EXCERPT_CHARS].strip()


def image_marker(file_name: str, ocr_text: str | None = None) -> str:
    """Build the shared image marker for one image.

    `[<label>: name.png — ocr excerpt]`, or `[<label>: name.png]` when there
    is no OCR text for the attachment (see IMAGE_MARKER_LABEL).
    """
    excerpt = _ocr_excerpt(ocr_text)
    if excerpt:
        return f"[{IMAGE_MARKER_LABEL}: {file_name} — {excerpt}]"
    return f"[{IMAGE_MARKER_LABEL}: {file_name}]"


def _normalize_image_lookup(
    images: Mapping[str, str] | None,
) -> dict[str, str]:
    """Lower-case the file-name keys of an OCR lookup for robust matching."""
    if not images:
        return {}
    return {str(k).lower(): (v or "") for k, v in images.items()}


def rewrite_image_tokens(
    text: str | None,
    images: Mapping[str, str] | None = None,
) -> str:
    """Replace Jira wiki image tokens with image markers (no other rewrites).

    Args:
        text:   raw wiki markup.
        images: `{file_name: ocr_text}` for this issue's attachments;
                unknown file names yield a filename-only marker.
    """
    if not text:
        return ""
    lookup = _normalize_image_lookup(images)

    def _sub(match: re.Match[str]) -> str:
        file_name = match.group(1).strip()
        return image_marker(file_name, lookup.get(file_name.lower()))

    return _WIKI_IMAGE.sub(_sub, text)


def _park_diagrams(text: str) -> tuple[str, list[str]]:
    """Replace every Mermaid diagram by a sentinel in a paragraph of its own."""
    diagrams: list[str] = []

    def _park(block: str) -> str:
        diagrams.append(block)
        return "\n\n" + _DIAGRAM_SENTINEL.format(len(diagrams) - 1) + "\n\n"

    text = text.replace("\r\n", "\n")
    parts: list[str] = []
    unclosed: set[str] = set()  # looked for once: a text can hold thousands of starts
    done = 0
    while (start := _WIKI_VERBATIM.search(text, done)) is not None:
        macro, args = start[1], (start[2] or "").lower()
        end = -1 if macro in unclosed else text.find(f"{{{macro}}}", start.end())
        if end < 0:
            unclosed.add(macro)
            parts.append(text[done : start.end()])
            done = start.end()
            continue
        named = macro == "mermaid" or any(
            arg.strip() in ("mermaid", "language=mermaid", "lang=mermaid")
            for arg in args.split("|")
        )
        block = mermaid_block(text[start.end() : end], named)
        end += len(macro) + 2
        parts.append(text[done:end] if block is None else text[done : start.start()] + _park(block))
        done = end
    segments = split_mermaid_blocks("".join(parts) + text[done:])
    return "\n".join(_park(part) if is_block else part for part, is_block in segments), diagrams


def _unwrap_macro(text: str, macro: str) -> str:
    """Replace every ``{macro}...{macro}`` and ``{macro:args}...{macro}`` by its body.

    A search, not a pattern: a pattern looks for the end again at every start, which takes hours
    for a text with many starts and no end.
    """
    opening, closing = f"{{{macro}", f"{{{macro}}}"
    parts: list[str] = []
    done = at = 0
    while (start := text.find(opening, at)) >= 0:
        at = start + len(opening)
        if not text.startswith((":", "}"), at):
            continue
        brace = text.find("}", at)
        end = text.find(closing, brace + 1) if brace >= 0 else -1
        if end < 0:
            break  # and there is none after a later start either
        parts += [text[done:start], text[brace + 1 : end]]
        done = at = end + len(closing)
    return "".join(parts) + text[done:]


def _rewrite_before(text: str, closing: str, rewrite: Callable[[str], str | None]) -> str:
    """Rewrite each stretch of ``text`` that ends at a ``closing``.

    ``rewrite`` gets the stretch without its end and returns what replaces both, or None to leave
    them. A pattern such as ``\\[[^\\]]+\\]`` reads to the end of the text again at every start that
    is not closed; this reads each stretch once.
    """
    *stretches, rest = text.split(closing)
    parts = []
    for stretch in stretches:
        new = rewrite(stretch)
        parts.append(stretch + closing if new is None else new)
    return "".join(parts) + rest


def _mono(stretch: str) -> str | None:
    """``{{text}}`` as its text."""
    start = stretch.find("{{", stretch.rfind("}") + 1)
    if start < 0 or start + 2 == len(stretch):
        return None
    return stretch[:start] + stretch[start + 2 :]


def _link(stretch: str) -> str | None:
    """``[label|target]`` as ``label (target)``."""
    start = stretch.find("[")
    while start >= 0:
        bar = stretch.find("|", start)
        if bar < 0 or bar + 1 == len(stretch):
            return None
        if bar > start + 1:
            return f"{stretch[:start]}{stretch[start + 1 : bar]} ({stretch[bar + 1 :]})"
        start = stretch.find("[", bar)
    return None


def _bare_link(stretch: str) -> str | None:
    """``[text]`` as its text."""
    start = stretch.find("[")
    if start < 0 or start + 1 == len(stretch):
        return None
    return stretch[:start] + stretch[start + 1 :]


def _html_tag(stretch: str) -> str | None:
    """``<tag>`` as nothing.

    Never across a parked marker or diagram (NUL, see _MARKER_SENTINEL): "a < b" above one and
    "c > d" below it are no tag, and removing them would remove what stands between.
    """
    start = stretch.find("<", stretch.rfind("\x00") + 1)
    return None if start < 0 or start + 1 == len(stretch) else stretch[:start]


def jira_wiki_to_text(
    s: str | None,
    images: Mapping[str, str] | None = None,
) -> str:
    """Best-effort conversion of Jira wiki markup to plain text.

    Args:
        s:      raw wiki markup.
        images: optional `{file_name: ocr_text}` lookup used to turn inline
                image tokens into image markers.
    """
    if not s:
        return ""
    # Diagrams before anything else: every rewrite below would change them.
    out, diagrams = _park_diagrams(s)

    # Image tokens go next (before italic/bare-link mangle file names and
    # brackets) and are parked behind a sentinel until all other rewrites
    # are done.
    markers: list[str] = []
    lookup = _normalize_image_lookup(images)

    def _park(match: re.Match[str]) -> str:
        file_name = match.group(1).strip()
        markers.append(image_marker(file_name, lookup.get(file_name.lower())))
        return _MARKER_SENTINEL.format(len(markers) - 1)

    out = _WIKI_IMAGE.sub(_park, out)

    out = _unwrap_macro(out, "code")
    out = _WIKI_NOFORMAT.sub(lambda m: m.group(1), out)
    out = _WIKI_QUOTE.sub(lambda m: m.group(1), out)
    out = _unwrap_macro(out, "panel")
    out = _WIKI_HEADING.sub("", out)
    out = _WIKI_BOLD.sub(r"\1", out)
    out = _WIKI_ITALIC.sub(r"\1", out)
    out = _rewrite_before(out, "}}", _mono)
    out = _rewrite_before(out, "]", _link)
    out = _rewrite_before(out, "]", _bare_link)
    out = _rewrite_before(out, ">", _html_tag)
    out = _TRAILING_BLANKS.sub("\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)

    out = _PARKED_MARKER.sub(lambda match: markers[int(match[1])], out).strip()
    return _PARKED_DIAGRAM.sub(lambda match: diagrams[int(match[1])], out)


def compose_issue_document(
    issue: dict,
    images: Mapping[str, str] | None = None,
) -> str:
    """Compose a single plain-text document for an issue.

    Shape: a header line with key and summary, followed by metadata,
    description, custom fields, comments, attachments, transitions, and links.

    Args:
        issue:  resolved issue dict from `xml_parser.iter_issues`.
        images: `{file_name: ocr_text}` for the issue's harvested images;
                used to expand inline image tokens into image markers.
    """
    parts: list[str] = []

    header = f"[{issue['issue_key']}] {issue.get('summary', '')}".strip()
    parts.append(header)

    meta_bits = []
    if issue.get("issue_type"):
        meta_bits.append(f"Type: {issue['issue_type']}")
    if issue.get("status"):
        meta_bits.append(f"Status: {issue['status']}")
    if issue.get("priority"):
        meta_bits.append(f"Priority: {issue['priority']}")
    if issue.get("resolution"):
        meta_bits.append(f"Resolution: {issue['resolution']}")
    if issue.get("reporter"):
        meta_bits.append(f"Reporter: {issue['reporter']}")
    if issue.get("assignee"):
        meta_bits.append(f"Assignee: {issue['assignee']}")
    if issue.get("created"):
        meta_bits.append(f"Created: {issue['created']}")
    if issue.get("updated"):
        meta_bits.append(f"Updated: {issue['updated']}")
    if meta_bits:
        parts.append(" | ".join(meta_bits))

    desc = jira_wiki_to_text(issue.get("description"), images)
    if desc:
        parts.append("\nDESCRIPTION:\n" + desc)

    cfs = issue.get("custom_fields") or []
    if cfs:
        cf_lines = [f"  {name}: {value}" for name, value in cfs]
        parts.append("\nCUSTOM FIELDS:\n" + "\n".join(cf_lines))

    comments = issue.get("comments") or []
    if comments:
        lines = []
        for c in comments:
            who = c.get("author") or "?"
            when = (c.get("created") or "")[:10]
            body = jira_wiki_to_text(c.get("body"), images)
            # A fence counts at the start of a line only.
            joint = "\n" if split_mermaid_blocks(body)[0][1] else " "
            lines.append(f"[{when} {who}]{joint}{body}".strip())
        parts.append("\nCOMMENTS:\n" + "\n".join(lines))

    atts = issue.get("attachments") or []
    if atts:
        # "name.png (image/png), spec.pdf (application/pdf)" — the mimetype
        # makes the attachment line searchable on file type as well.
        bits = []
        for a in atts:
            name = a.get("file_name") or ""
            if not name:
                continue
            mime = (a.get("mime") or "").strip()
            bits.append(f"{name} ({mime})" if mime else name)
        if bits:
            parts.append("\nATTACHMENTS: " + ", ".join(bits))

    transitions = issue.get("transitions") or []
    if transitions:
        lines = []
        for t in transitions:
            frm = t.get("from_status") or "—"
            to = t.get("to_status") or "—"
            when = (t.get("at") or "")[:10]
            who = t.get("by") or "?"
            lines.append(f"  {when} {who}: {frm} → {to}")
        parts.append("\nTRANSITIONS:\n" + "\n".join(lines))

    links = issue.get("links") or []
    if links:
        bits = [f"{rel} {to}" for to, rel in links]
        parts.append("\nLINKS: " + "; ".join(bits))

    return "\n".join(parts).strip()
