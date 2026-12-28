"""Streaming parser for Jira system XML backups (entities.xml).

Jira Server 7.x exports its full database to a single `entities.xml` file
inside the system backup ZIP. The file can be many gigabytes, so we use
`iterparse` (SAX-like streaming) and `clear()` after each handled element
to keep memory bounded.

Relevant entity element names (Jira 7.x OfBiz entity model):

    <Project id="..." key="PROJ" name="..." lead="..." />
    <Issue id="..." key="PROJ-123" project="10000" type="1" status="1"
           priority="3" reporter="alice" assignee="bob" resolution="..."
           summary="..." description="..." created="..." updated="..." />
    <Action id="..." issue="..." type="comment" author="..." body="..."
            created="..." />
    <FileAttachment id="..." issue="..." filename="..." mimetype="..." />
    <IssueLink id="..." source="..." destination="..." linktype="..." />
    <IssueLinkType id="..." linkname="blocks" outward="blocks"
                   inward="is blocked by" />
    <ChangeGroup id="..." issue="..." author="..." created="..." />
    <ChangeItem id="..." group="..." field="status" oldstring="Open"
                newstring="In Progress" />
    <IssueType id="1" name="Bug" />
    <Status id="1" name="Open" />
    <Priority id="3" name="Medium" />
    <Resolution id="1" name="Fixed" />
    <CustomField id="..." name="Story Points" />
    <CustomFieldValue id="..." issue="..." customfield="..." stringvalue="..."
                      numbervalue="..." textvalue="..." />

Attribute names sometimes vary (e.g. `linktype` vs `type`); the parser is
lenient and falls back to multiple candidate attribute names.

The output is a `JiraSnapshot` containing dicts keyed by id, plus issues
keyed by issue_key. Downstream code (orchestrator) composes the final
`full_text` per issue from these maps.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from lxml import etree as ET

logger = logging.getLogger("jira.processor.xml_parser")


# XML 1.0 forbids control chars except \t (0x09), \n (0x0A), \r (0x0D).
# Jira Server occasionally writes raw 0x07 (BEL) and similar bytes into
# comment bodies, which makes lxml fail with "Input is not proper UTF-8"
# even in recover mode. We strip them at the byte level so libxml2 only
# sees a valid UTF-8 stream.
_ILLEGAL_XML_BYTES = bytes(b for b in range(0x20) if b not in (0x09, 0x0A, 0x0D))
_ILLEGAL_TRANSLATION = bytes.maketrans(_ILLEGAL_XML_BYTES, b" " * len(_ILLEGAL_XML_BYTES))


# The root element of every Jira backup, and what XML allows after it: comments
# and processing instructions. Only the last part of the file is read to find it.
_ROOT_TAG = "entity-engine-xml"
_TAIL_BYTES = 64 * 1024
_AFTER_ROOT = re.compile(rb"<!--.*?-->|<\?.*?\?>", re.DOTALL)


def _require_closing_root(path: Path) -> None:
    """Raise ValueError unless the file ends with its closing root element.

    Recover mode hides a cut-off file: lxml closes the open elements itself and still
    reports the end of the root, and its error log is capped, so neither can tell.
    """
    with open(path, "rb") as fh:
        size = fh.seek(0, os.SEEK_END)
        fh.seek(max(0, size - _TAIL_BYTES))
        tail = fh.read().translate(_ILLEGAL_TRANSLATION)
    _, closing, rest = tail.rpartition(f"</{_ROOT_TAG}>".encode())
    if not closing or _AFTER_ROOT.sub(b"", rest).strip():
        raise ValueError(
            f"{path.name} does not end with </{_ROOT_TAG}>: the export is cut off or damaged"
        )


class _SanitizingReader:
    """File-like wrapper that strips illegal XML 1.0 control bytes on read.

    Operates on raw bytes (not text) so the XML declaration's encoding
    stays authoritative. Multi-byte UTF-8 sequences are preserved because
    every continuation/lead byte is >= 0x80 and therefore outside the
    translation table.
    """

    def __init__(self, fh: BinaryIO):
        self._fh = fh
        self.stripped = 0

    def read(self, n: int = -1) -> bytes:
        chunk = self._fh.read(n)
        if not chunk:
            return chunk
        cleaned = chunk.translate(_ILLEGAL_TRANSLATION)
        if cleaned != chunk:
            # The count runs at C speed, and only for chunks that held an illegal byte.
            self.stripped += len(chunk) - len(chunk.translate(None, _ILLEGAL_XML_BYTES))
        return cleaned

    def close(self) -> None:
        self._fh.close()


@dataclass
class JiraSnapshot:
    """In-memory result of parsing entities.xml."""

    projects: dict[str, dict] = field(default_factory=dict)  # project_id → row
    project_key_to_id: dict[str, str] = field(default_factory=dict)
    project_id_to_key: dict[str, str] = field(default_factory=dict)
    issues: dict[str, dict] = field(default_factory=dict)  # issue_id → row
    issue_id_to_key: dict[str, str] = field(default_factory=dict)
    comments: dict[str, list[dict]] = field(default_factory=dict)  # issue_key → list
    attachments: dict[str, list[dict]] = field(default_factory=dict)  # issue_key → list
    links: list[dict] = field(default_factory=list)  # raw link rows
    link_types: dict[str, dict] = field(default_factory=dict)  # link_type_id → row
    change_groups: dict[str, dict] = field(default_factory=dict)  # group_id → row
    change_items: list[dict] = field(default_factory=list)  # all changeitems
    issue_types: dict[str, str] = field(default_factory=dict)  # id → name
    statuses: dict[str, str] = field(default_factory=dict)
    priorities: dict[str, str] = field(default_factory=dict)
    resolutions: dict[str, str] = field(default_factory=dict)
    custom_fields: dict[str, str] = field(default_factory=dict)  # id → name
    custom_field_values: dict[str, list[dict]] = field(default_factory=dict)  # issue_id → list


def _attr(el: Any, *names: str, default: str | None = None) -> str | None:
    for n in names:
        if n in el.attrib:
            return el.attrib[n]
    return default


_HANDLED_TAGS = {
    "Project",
    "Issue",
    "Action",
    "FileAttachment",
    "IssueLink",
    "IssueLinkType",
    "ChangeGroup",
    "ChangeItem",
    "IssueType",
    "Status",
    "Priority",
    "Resolution",
    "CustomField",
    "CustomFieldValue",
}


def parse_entities_xml(path: str | Path) -> JiraSnapshot:
    """Stream-parse a Jira entities.xml file into a JiraSnapshot.

    Uses iterparse with `clear()` on handled top-level entity tags to keep
    memory bounded for multi-GB files. We do NOT clear arbitrary children —
    that would wipe `<description>` / `<body>` text before the parent's end
    event reads it.
    """
    path = Path(path)
    _require_closing_root(path)
    snap = JiraSnapshot()
    issue_count = 0
    pending_attachments: list[dict] = []

    # Pre-sanitize: strip illegal XML 1.0 control bytes (e.g. 0x07 BEL)
    # that Jira Server writes into comment bodies. lxml's recover mode
    # alone is not enough — libxml2's UTF-8 validator gives up after a
    # handful of these errors. huge_tree disables size limits for
    # multi-GB backups; resolve_entities is off because backups don't
    # define DTD entities.
    with contextlib.closing(_SanitizingReader(open(path, "rb"))) as reader:
        context = ET.iterparse(
            reader,
            events=("end",),
            recover=True,
            huge_tree=True,
            resolve_entities=False,
        )
        for _, el in context:
            tag = el.tag
            if "}" in tag:
                tag = tag.split("}", 1)[1]

            if tag == "Project":
                pid = _attr(el, "id")
                key = _attr(el, "key", "originalkey", default="") or ""
                if pid and key:
                    row = {
                        "id": pid,
                        "key": key,
                        "name": _attr(el, "name", default="") or "",
                        "lead": _attr(el, "lead", default=None),
                    }
                    snap.projects[pid] = row
                    snap.project_key_to_id[key] = pid
                    snap.project_id_to_key[pid] = key

            elif tag == "Issue":
                iid = _attr(el, "id")
                ikey = _attr(el, "key", default="") or ""
                if iid and ikey:
                    row = {
                        "id": iid,
                        "key": ikey,
                        "project_id": _attr(el, "project"),
                        "type_id": _attr(el, "type"),
                        "status_id": _attr(el, "status"),
                        "priority_id": _attr(el, "priority"),
                        "resolution_id": _attr(el, "resolution"),
                        "reporter": _attr(el, "reporter", default="") or "",
                        "assignee": _attr(el, "assignee", default="") or "",
                        "summary": _attr(el, "summary", default="") or "",
                        "description": _child_text(el, "description")
                        or _attr(el, "description", default="")
                        or "",
                        "created": _attr(el, "created", default="") or "",
                        "updated": _attr(el, "updated", default="") or "",
                    }
                    snap.issues[iid] = row
                    snap.issue_id_to_key[iid] = ikey
                    issue_count += 1
                    if issue_count % 1000 == 0:
                        logger.info("parsed %d issues so far", issue_count)

            elif tag == "Action":
                # Comments are Actions with type='comment'
                atype = _attr(el, "type", default="") or ""
                if atype.lower() == "comment":
                    comment_issue_id = _attr(el, "issue")
                    comment_key = (
                        snap.issue_id_to_key.get(comment_issue_id) if comment_issue_id else None
                    )
                    if comment_key:
                        snap.comments.setdefault(comment_key, []).append(
                            {
                                "comment_id": _attr(el, "id") or "",
                                "author": _attr(el, "author", default="") or "",
                                "created": _attr(el, "created", default="") or "",
                                "body": _child_text(el, "body")
                                or _attr(el, "body", default="")
                                or "",
                            }
                        )

            elif tag == "FileAttachment":
                # Buffer, resolve later. Attachments were once assumed to follow
                # their issues in the backup, but real exports can list every
                # FileAttachment before the first Issue; `issue_id_to_key` is
                # then still empty and every attachment would be dropped without
                # a trace. Element order in a Jira backup is not a contract:
                # resolve when everything is in.
                pending_attachments.append(
                    {
                        "attachment_id": _attr(el, "id") or "",
                        "file_name": _attr(el, "filename", default="") or "",
                        "mime": _attr(el, "mimetype", default="") or "",
                        "issue_id": _attr(el, "issue") or "",
                    }
                )

            elif tag == "IssueLink":
                snap.links.append(
                    {
                        "id": _attr(el, "id"),
                        "source": _attr(el, "source"),
                        "destination": _attr(el, "destination"),
                        "link_type_id": _attr(el, "linktype", "type"),
                    }
                )

            elif tag == "IssueLinkType":
                tid = _attr(el, "id")
                if tid:
                    snap.link_types[tid] = {
                        "name": _attr(el, "linkname", "name", default="") or "",
                        "outward": _attr(el, "outward", default="") or "",
                        "inward": _attr(el, "inward", default="") or "",
                    }

            elif tag == "ChangeGroup":
                gid = _attr(el, "id")
                if gid:
                    snap.change_groups[gid] = {
                        "issue_id": _attr(el, "issue"),
                        "author": _attr(el, "author", default="") or "",
                        "created": _attr(el, "created", default="") or "",
                    }

            elif tag == "ChangeItem":
                field_name = (_attr(el, "field", default="") or "").lower()
                if field_name == "status":
                    snap.change_items.append(
                        {
                            "group_id": _attr(el, "group"),
                            "field": "status",
                            "oldstring": _attr(el, "oldstring", default="") or "",
                            "newstring": _attr(el, "newstring", default="") or "",
                        }
                    )

            elif tag == "IssueType":
                tid = _attr(el, "id")
                if tid:
                    snap.issue_types[tid] = _attr(el, "name", default="") or ""

            elif tag == "Status":
                sid = _attr(el, "id")
                if sid:
                    snap.statuses[sid] = _attr(el, "name", default="") or ""

            elif tag == "Priority":
                pid = _attr(el, "id")
                if pid:
                    snap.priorities[pid] = _attr(el, "name", default="") or ""

            elif tag == "Resolution":
                rid = _attr(el, "id")
                if rid:
                    snap.resolutions[rid] = _attr(el, "name", default="") or ""

            elif tag == "CustomField":
                cid = _attr(el, "id")
                if cid:
                    snap.custom_fields[cid] = _attr(el, "name", default="") or ""

            elif tag == "CustomFieldValue":
                issue_id = _attr(el, "issue")
                if issue_id:
                    snap.custom_field_values.setdefault(issue_id, []).append(
                        {
                            "customfield": _attr(el, "customfield"),
                            "value": (
                                _attr(el, "stringvalue")
                                or _attr(el, "textvalue")
                                or _attr(el, "numbervalue")
                                or _child_text(el, "textvalue")
                                or ""
                            ),
                        }
                    )

            # Only clear handled top-level entity tags. Clearing arbitrary
            # children would wipe their text before the parent reads it.
            if tag in _HANDLED_TAGS:
                el.clear()

        if reader.stripped:
            logger.warning(
                "stripped %d illegal XML 1.0 control bytes from entities.xml",
                reader.stripped,
            )

    error_log = getattr(context, "error_log", None)
    if error_log:
        n_errors = len(error_log)
        if n_errors:
            first = error_log[0]
            logger.warning(
                "lxml recover absorbed %d XML errors (first: line %s col %s: %s)",
                n_errors,
                first.line,
                first.column,
                first.message,
            )

    # Attachments resolve here, not in the stream: see the FileAttachment
    # branch. Everything the file holds is known by now, so element order
    # cannot cost us a single row.
    unresolved = 0
    for row in pending_attachments:
        attachment_issue_id: str = row["issue_id"] or ""
        attachment_key = (
            snap.issue_id_to_key.get(attachment_issue_id) if attachment_issue_id else None
        )
        if not attachment_key:
            unresolved += 1
            continue
        row["project_id"] = (snap.issues.get(attachment_issue_id) or {}).get("project_id") or ""
        snap.attachments.setdefault(attachment_key, []).append(row)

    n_attachments = sum(len(v) for v in snap.attachments.values())
    logger.info(
        "parsed entities.xml: %d issues, %d projects, %d links, %d attachments",
        len(snap.issues),
        len(snap.projects),
        len(snap.links),
        n_attachments,
    )

    # Silence here is expensive: the wiki-markup rewrite still emits image
    # markers, so the text keeps promising images that can never resolve.
    # Say which of the two situations it is: they need different fixes, and
    # guessing costs a full re-ingest per attempt.
    if snap.issues and not pending_attachments:
        logger.warning(
            "No FileAttachment element in entities.xml although there are %d "
            "issues. The backup was probably exported without attachments; "
            "otherwise check whether this Jira version names the element "
            "differently. Without attachments no images are harvested, but "
            "wiki image tokens still become image markers in the text.",
            len(snap.issues),
        )
    elif unresolved:
        logger.warning(
            "%d of the %d attachments refer to an issue that is not in this "
            "export and were skipped.",
            unresolved,
            len(pending_attachments),
        )
    return snap


def _child_text(el: Any, child_name: str) -> str | None:
    """Some Jira fields (description, body) are stored as child elements
    rather than attributes when their value is long."""
    for child in el:
        ctag = child.tag.split("}", 1)[1] if "}" in child.tag else child.tag
        if ctag == child_name and child.text:
            return str(child.text)
    return None


def iter_issues(snap: JiraSnapshot) -> Iterator[dict]:
    """Yield resolved issue dicts with names instead of ids."""
    # Group the change items and links by issue in one pass, instead of scanning
    # all of them again for every issue.
    changes_by_issue: dict[Any, list[tuple[dict, dict]]] = {}
    for ci in snap.change_items:
        grp = snap.change_groups.get(ci.get("group_id") or "")
        if grp:
            changes_by_issue.setdefault(grp.get("issue_id"), []).append((ci, grp))
    links_by_source: dict[Any, list[dict]] = {}
    for lk in snap.links:
        links_by_source.setdefault(lk.get("source"), []).append(lk)

    for iid, raw in snap.issues.items():
        ikey = raw["key"]
        project_id = raw.get("project_id")
        project_key = snap.project_id_to_key.get(project_id, "") if project_id else ""

        comments = snap.comments.get(ikey, [])
        attachments = snap.attachments.get(ikey, [])

        # Resolve transitions for this issue
        transitions: list[dict] = []
        for ci, grp in changes_by_issue.get(iid, ()):
            transitions.append(
                {
                    "from_status": ci.get("oldstring") or None,
                    "to_status": ci.get("newstring") or None,
                    "at": grp.get("created"),
                    "by": grp.get("author"),
                }
            )

        # Resolve outgoing links for this issue
        links: list[tuple[str, str]] = []
        for lk in links_by_source.get(iid, ()):
            dest_key = snap.issue_id_to_key.get(lk.get("destination") or "")
            lt = snap.link_types.get(lk.get("link_type_id") or "")
            if dest_key and lt:
                links.append((dest_key, lt.get("outward") or lt.get("name") or "relates"))

        # Resolve custom fields for this issue
        cfvs = snap.custom_field_values.get(iid, [])
        custom_fields: list[tuple[str, str]] = []
        for cv in cfvs:
            cf_name = snap.custom_fields.get(cv.get("customfield") or "", "")
            value = cv.get("value", "") or ""
            if cf_name and value:
                custom_fields.append((cf_name, value))

        yield {
            "issue_key": ikey,
            "project_key": project_key,
            "issue_type": snap.issue_types.get(raw.get("type_id") or "", ""),
            "status": snap.statuses.get(raw.get("status_id") or "", ""),
            "priority": snap.priorities.get(raw.get("priority_id") or "", ""),
            "resolution": snap.resolutions.get(raw.get("resolution_id") or "", ""),
            "summary": raw.get("summary", ""),
            "description": raw.get("description", ""),
            "reporter": raw.get("reporter", ""),
            "assignee": raw.get("assignee", ""),
            "created": raw.get("created", ""),
            "updated": raw.get("updated", ""),
            "comments": comments,
            "attachments": attachments,
            "transitions": transitions,
            "links": links,
            "custom_fields": custom_fields,
        }
