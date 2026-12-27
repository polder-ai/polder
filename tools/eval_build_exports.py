#!/usr/bin/env python3
"""Build synthetic Jira and Confluence export ZIPs from the retrieval evaluation corpus.

The Jira and Confluence agents index offline from export ZIPs (a Jira system backup and
Confluence space exports, both with an ``entities.xml``). This tool writes such ZIPs from the
plain YAML corpus in ``eval/retrieval/jira/issues.yaml`` and ``eval/retrieval/confluence/
pages.yaml``, so both agents can index the evaluation corpus without a Jira or Confluence
server. The ZIPs hold only what the agents' parsers read (projects, issues, comments; spaces,
pages, bodies), no attachments.

Output layout (pass the two folders to the pipelines with ``--exports-dir``)::

    <out>/jira/eval-jira-backup.zip
    <out>/confluence/Confluence-space-export-<SPACE>.zip     one per space

The output is deterministic: the same corpus gives byte-identical ZIPs. A space key must look
like a Confluence key (``^[A-Z][A-Z0-9]{0,31}$``) before it goes into a file name, every entry
must be a mapping, and no text may hold a character XML 1.0 does not allow (a control character
other than tab, newline and carriage return).

Usage (from the repository root)::

    uv run python tools/eval_build_exports.py --out "$TMPDIR/polder-eval/exports"

Exit codes: 0 on success, 2 when the corpus is unusable.
"""

from __future__ import annotations

import argparse
import html
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

#: Fixed timestamp for every ZIP entry, so builds are reproducible.
ZIP_DATE = (2026, 1, 1, 0, 0, 0)
JIRA_ZIP = "eval-jira-backup.zip"
CONFLUENCE_ZIP = "Confluence-space-export-{space}.zip"
CONFLUENCE_PACKAGE = "com.atlassian.confluence.pages"
#: A Confluence space key; it becomes part of a file name, so nothing else gets through.
SPACE_KEY = re.compile(r"[A-Z][A-Z0-9]{0,31}")
#: Characters XML 1.0 does not allow, which ElementTree would write unchanged.
_XML_ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


class CorpusError(Exception):
    """The YAML corpus is unusable."""


def _check_text(value: Any, where: str) -> None:
    """Refuse a text (key or value, at any depth) with a character XML cannot hold."""
    if isinstance(value, dict):
        for key, item in value.items():
            _check_text(key, where)
            _check_text(item, f"{where}.{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            _check_text(item, f"{where}[{i}]")
    elif isinstance(value, str) and _XML_ILLEGAL.search(value):
        # The position only: the text itself is not printed.
        raise CorpusError(f"{where}: holds a control character that XML does not allow")


def _load(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise CorpusError(f"{path}: unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise CorpusError(f"{path}: the top level must be a mapping")
    _check_text(data, path.name)
    return data


def _mappings(value: Any, what: str) -> list[Mapping[str, Any]]:
    """``value`` as a list of mappings; a CorpusError for anything else."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise CorpusError(f"'{what}' must be a list")
    for i, entry in enumerate(value, start=1):
        if not isinstance(entry, dict):
            raise CorpusError(f"{what} #{i} is not a mapping")
    return value


def _xml_bytes(root: ET.Element) -> bytes:
    ET.indent(root)
    data: bytes = ET.tostring(root, encoding="UTF-8", xml_declaration=True)
    return data + b"\n"


def _write_zip(path: Path, members: Mapping[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    return path


# --- Jira ------------------------------------------------------------------------------------


def jira_entities(data: Mapping[str, Any]) -> bytes:
    """``entities.xml`` of a Jira system backup for the issues of the corpus."""
    projects = data.get("projects") or []
    issues = data.get("issues") or []
    if not isinstance(projects, list) or not isinstance(issues, list) or not issues:
        raise CorpusError("issues.yaml needs 'projects:' and a non-empty 'issues:' list")
    projects = _mappings(projects, "project")
    issues = _mappings(issues, "issue")
    root = ET.Element("entity-engine-xml")
    project_ids: dict[str, str] = {}
    for i, entry in enumerate(projects, start=1):
        key = str(entry.get("key") or "").strip()
        if not key:
            raise CorpusError(f"project #{i} needs a 'key'")
        project_ids[key] = str(10000 + i)
        ET.SubElement(
            root, "Project", id=project_ids[key], key=key, name=str(entry.get("name") or key)
        )

    lookups: dict[str, dict[str, str]] = {"IssueType": {}, "Status": {}, "Priority": {}}
    fields = {"IssueType": "type", "Status": "status", "Priority": "priority"}
    defaults = {"IssueType": "Task", "Status": "Open", "Priority": "Medium"}
    for issue in issues:
        for tag, name in fields.items():
            value = str(issue.get(name) or defaults[tag])
            lookups[tag].setdefault(value, str(len(lookups[tag]) + 1))
    for tag, values in lookups.items():
        for value, vid in values.items():
            ET.SubElement(root, tag, id=vid, name=value)

    seen: set[str] = set()
    comment_id = 40000
    for n, issue in enumerate(issues, start=1):
        key = str(issue.get("key") or "").strip()
        project = key.rsplit("-", 1)[0]
        if not key or project not in project_ids:
            raise CorpusError(f"issue #{n}: key {key!r} does not belong to a listed project")
        if key in seen:
            raise CorpusError(f"duplicate issue key {key}")
        seen.add(key)
        issue_id = str(20000 + n)
        created = str(issue.get("created") or "2026-01-05 09:00:00.0")
        element = ET.SubElement(
            root,
            "Issue",
            id=issue_id,
            key=key,
            project=project_ids[project],
            type=lookups["IssueType"][str(issue.get("type") or defaults["IssueType"])],
            status=lookups["Status"][str(issue.get("status") or defaults["Status"])],
            priority=lookups["Priority"][str(issue.get("priority") or defaults["Priority"])],
            reporter=str(issue.get("reporter") or "reporter"),
            assignee=str(issue.get("assignee") or ""),
            summary=str(issue.get("summary") or key),
            created=created,
            updated=str(issue.get("updated") or created),
        )
        ET.SubElement(element, "description").text = str(issue.get("description") or "").strip()
        for comment in _mappings(issue.get("comments"), f"{key} comment"):
            comment_id += 1
            action = ET.SubElement(
                root,
                "Action",
                id=str(comment_id),
                issue=issue_id,
                type="comment",
                author=str(comment.get("author") or "commenter"),
                created=str(comment.get("created") or created),
            )
            ET.SubElement(action, "body").text = str(comment.get("body") or "").strip()
    return _xml_bytes(root)


def build_jira(corpus: Path, out: Path) -> Path:
    """Write the Jira backup ZIP; returns its path."""
    entities = jira_entities(_load(corpus))
    return _write_zip(out / JIRA_ZIP, {"entities.xml": entities})


# --- Confluence ------------------------------------------------------------------------------


_CODE_BLOCK = re.compile(r"^```(\w*)\n(.*?)\n```$", re.DOTALL | re.MULTILINE)


def _code_macro(language: str, code: str) -> str:
    """A Confluence code macro, its CDATA section closed as a real space export writes it."""
    parameter = f'<ac:parameter ac:name="language">{language}</ac:parameter>' if language else ""
    return (
        f'<ac:structured-macro ac:name="code">{parameter}<ac:plain-text-body>'
        f"<![CDATA[{code}]] ></ac:plain-text-body></ac:structured-macro>"
    )


def storage_format(text: str) -> str:
    """Plain corpus text as Confluence storage format (XHTML).

    Blank lines separate blocks; a block starting with ``## `` is a heading, a block whose lines
    all start with ``- `` is a list, anything else is a paragraph. Lines between two fences of
    three backticks become a code macro, copied as they are.
    """
    # Text and code take turns: text, language, code, text, ...
    parts = _CODE_BLOCK.split(str(text))
    out = [_text_blocks(parts[0])]
    for language, code, after in zip(parts[1::3], parts[2::3], parts[3::3], strict=True):
        out += [_code_macro(language, code), _text_blocks(after)]
    return "".join(out)


def _text_blocks(text: str) -> str:
    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    out = []
    for block in blocks:
        lines = [line.strip() for line in block.splitlines()]
        if block.startswith("## "):
            out.append(f"<h2>{html.escape(block[3:].strip())}</h2>")
        elif all(line.startswith("- ") for line in lines):
            items = "".join(f"<li>{html.escape(line[2:].strip())}</li>" for line in lines)
            out.append(f"<ul>{items}</ul>")
        else:
            out.append(f"<p>{html.escape(' '.join(lines))}</p>")
    return "".join(out)


def _object(root: ET.Element, cls: str, oid: str, package: str = CONFLUENCE_PACKAGE) -> ET.Element:
    obj = ET.SubElement(root, "object", {"class": cls, "package": package})
    ET.SubElement(obj, "id", name="id").text = oid
    return obj


def _prop(obj: ET.Element, name: str, value: str) -> None:
    ET.SubElement(obj, "property", name=name).text = value


def confluence_entities(space: Mapping[str, Any], pages: list[Mapping[str, Any]]) -> bytes:
    """``entities.xml`` of one Confluence space export."""
    root = ET.Element("hibernate-generic", datetime="2026-01-01 00:00:00")
    space_obj = _object(root, "Space", "1", "com.atlassian.confluence.spaces")
    _prop(space_obj, "key", str(space["key"]))
    _prop(space_obj, "name", str(space.get("name") or space["key"]))
    for n, page in enumerate(pages, start=1):
        page_id = str(page["id"])
        body_id = str(800000 + n)
        body = _object(root, "BodyContent", body_id, "com.atlassian.confluence.core")
        _prop(body, "body", storage_format(str(page.get("body") or "")))
        _prop(body, "bodyType", "2")
        obj = _object(root, "Page", page_id)
        _prop(obj, "title", str(page.get("title") or page_id))
        _prop(obj, "contentStatus", "current")
        parent = str(page.get("parent") or "").strip()
        if parent:
            ref = ET.SubElement(
                obj, "property", {"name": "parent", "class": "Page", "package": CONFLUENCE_PACKAGE}
            )
            ET.SubElement(ref, "id", name="id").text = parent
        coll = ET.SubElement(
            obj, "collection", name="bodyContents", attrib={"class": "java.util.Collection"}
        )
        element = ET.SubElement(
            coll, "element", {"class": "BodyContent", "package": "com.atlassian.confluence.core"}
        )
        ET.SubElement(element, "id", name="id").text = body_id
    return _xml_bytes(root)


def build_confluence(corpus: Path, out: Path) -> list[Path]:
    """Write one space export ZIP per space; returns their paths."""
    data = _load(corpus)
    spaces = data.get("spaces") or []
    pages = data.get("pages") or []
    if not isinstance(spaces, list) or not isinstance(pages, list) or not pages:
        raise CorpusError("pages.yaml needs 'spaces:' and a non-empty 'pages:' list")
    spaces = _mappings(spaces, "space")
    pages = _mappings(pages, "page")
    keys = [s.get("key") for s in spaces]
    if not all(keys):
        raise CorpusError("every space needs a 'key'")
    for i, key in enumerate(keys, start=1):
        # Checked as written: the key goes into a file name unchanged.
        if not isinstance(key, str) or not SPACE_KEY.fullmatch(key):
            raise CorpusError(f"space #{i}: the key must match ^[A-Z][A-Z0-9]{{0,31}}$")
    ids = [str(p.get("id") or "").strip() for p in pages]
    if not all(ids) or len(set(ids)) != len(ids):
        raise CorpusError("every page needs a unique 'id'")
    unknown = {str(p.get("space")) for p in pages} - set(keys)
    if unknown:
        raise CorpusError(f"pages in unknown space(s): {sorted(unknown)}")
    written = []
    for space in spaces:
        mine = [p for p in pages if str(p.get("space")) == space["key"]]
        if not mine:
            continue
        name = CONFLUENCE_ZIP.format(space=space["key"])
        written.append(_write_zip(out / name, {"entities.xml": confluence_entities(space, mine)}))
    return written


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Write Jira and Confluence export ZIPs from the evaluation corpus."
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=root / "eval" / "retrieval",
        help="directory with jira/issues.yaml and confluence/pages.yaml (default: eval/retrieval)",
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="output directory (gets jira/ and confluence/)"
    )
    args = parser.parse_args(argv)
    try:
        jira = build_jira(args.corpus / "jira" / "issues.yaml", args.out / "jira")
        confluence = build_confluence(
            args.corpus / "confluence" / "pages.yaml", args.out / "confluence"
        )
    except CorpusError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    for path in [jira, *confluence]:
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
