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
"""

from __future__ import annotations

import re
from collections.abc import Mapping

_WIKI_HEADING = re.compile(r"^h([1-6])\.\s*", re.MULTILINE)
_WIKI_BOLD = re.compile(r"\*([^*\n]+)\*")
_WIKI_ITALIC = re.compile(r"_([^_\n]+)_")
_WIKI_MONO = re.compile(r"\{\{([^}]+)\}\}")
_WIKI_CODE_BLOCK = re.compile(r"\{code(?::[^}]*)?\}(.*?)\{code\}", re.DOTALL)
_WIKI_NOFORMAT = re.compile(r"\{noformat\}(.*?)\{noformat\}", re.DOTALL)
_WIKI_QUOTE = re.compile(r"\{quote\}(.*?)\{quote\}", re.DOTALL)
_WIKI_PANEL = re.compile(r"\{panel(?::[^}]*)?\}(.*?)\{panel\}", re.DOTALL)
_WIKI_LINK = re.compile(r"\[([^\|\]]+)\|([^\]]+)\]")
_WIKI_BARE_LINK = re.compile(r"\[([^\]]+)\]")
_HTML_TAG = re.compile(r"<[^>]+>")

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
    out = s

    # Image tokens go first (before italic/bare-link mangle file names and
    # brackets) and are parked behind a sentinel until all other rewrites
    # are done.
    markers: list[str] = []
    lookup = _normalize_image_lookup(images)

    def _park(match: re.Match[str]) -> str:
        file_name = match.group(1).strip()
        markers.append(image_marker(file_name, lookup.get(file_name.lower())))
        return _MARKER_SENTINEL.format(len(markers) - 1)

    out = _WIKI_IMAGE.sub(_park, out)

    out = _WIKI_CODE_BLOCK.sub(lambda m: m.group(1), out)
    out = _WIKI_NOFORMAT.sub(lambda m: m.group(1), out)
    out = _WIKI_QUOTE.sub(lambda m: m.group(1), out)
    out = _WIKI_PANEL.sub(lambda m: m.group(1), out)
    out = _WIKI_HEADING.sub("", out)
    out = _WIKI_BOLD.sub(r"\1", out)
    out = _WIKI_ITALIC.sub(r"\1", out)
    out = _WIKI_MONO.sub(r"\1", out)
    out = _WIKI_LINK.sub(r"\1 (\2)", out)
    out = _WIKI_BARE_LINK.sub(r"\1", out)
    out = _HTML_TAG.sub("", out)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)

    for i, marker in enumerate(markers):
        out = out.replace(_MARKER_SENTINEL.format(i), marker)

    return out.strip()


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
            lines.append(f"[{when} {who}] {body}".strip())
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
