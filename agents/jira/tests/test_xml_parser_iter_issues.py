"""`iter_issues` must read the change items and the links once, not once per issue.

Regression test for #115. The resolver scanned every change item and every link for each
issue, so ingesting a large backup took time with the square of the number of issues. The
first test pins the exact output, so the linear version stays byte-for-byte equal. The
second test pins the structure: each input is iterated exactly once.
"""

from __future__ import annotations

from polder_agent_jira.processor.xml_parser import JiraSnapshot, iter_issues


class _CountingList(list[dict]):
    """A list that counts how often it is iterated."""

    def __init__(self, *args) -> None:
        super().__init__(*args)
        self.iterations = 0

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()


def _issue(key: str, **extra: str) -> dict:
    return {
        "key": key,
        "project_id": "20",
        "type_id": "1",
        "status_id": "2",
        "priority_id": "3",
        "resolution_id": "4",
        "summary": f"Summary {key}",
        "description": f"Description {key}",
        "reporter": "alice",
        "assignee": "bob",
        "created": "2026-01-01",
        "updated": "2026-01-02",
        **extra,
    }


def _snapshot() -> JiraSnapshot:
    snap = JiraSnapshot()
    snap.project_id_to_key = {"20": "PROJ"}
    snap.issue_types = {"1": "Bug"}
    snap.statuses = {"2": "Open"}
    snap.priorities = {"3": "High"}
    snap.resolutions = {"4": "Fixed"}
    snap.issues = {
        "1": _issue("PROJ-1"),
        "2": _issue("PROJ-2"),
        "3": _issue("PROJ-3"),  # no transitions, no links
    }
    snap.issue_id_to_key = {"1": "PROJ-1", "2": "PROJ-2", "3": "PROJ-3"}
    snap.comments = {"PROJ-1": [{"comment_id": "c1", "body": "First"}]}
    snap.attachments = {"PROJ-2": [{"attachment_id": "a1", "filename": "log.txt"}]}

    snap.change_groups = {
        "g1": {"issue_id": "1", "created": "2026-02-01", "author": "alice"},
        "g2": {"issue_id": "2", "created": "2026-02-02", "author": "bob"},
        "g3": {"created": "2026-02-03", "author": "carol"},  # no issue_id
    }
    # Transitions of different issues are interleaved on purpose.
    snap.change_items = [
        {"group_id": "g1", "oldstring": "Open", "newstring": "In Progress"},
        {"group_id": "g2", "oldstring": "Open", "newstring": "Closed"},
        {"group_id": "g1", "oldstring": "In Progress", "newstring": ""},
        {"group_id": "gX", "oldstring": "a", "newstring": "b"},  # unknown group
        {"group_id": None, "oldstring": "a", "newstring": "b"},  # no group, no "" group
        {"group_id": "", "oldstring": "a", "newstring": "b"},  # same
        {"group_id": "g3", "oldstring": "a", "newstring": "b"},  # group without issue
        {"group_id": "g2", "oldstring": "", "newstring": "Reopened"},
        {"group_id": "g1", "oldstring": "Done", "newstring": "Open"},
    ]

    snap.link_types = {
        "L1": {"outward": "blocks", "name": "Blocker"},
        "L2": {"name": "Duplicate"},
        "L3": {"id": "L3"},  # neither outward nor name
        "L4": {},  # an empty row is falsy, so its links are dropped
    }
    snap.links = [
        {"source": "1", "destination": "2", "link_type_id": "L1"},
        {"source": "2", "destination": "1", "link_type_id": "L2"},
        {"source": "1", "destination": "3", "link_type_id": "L3"},
        {"source": "1", "destination": "999", "link_type_id": "L1"},  # unknown destination
        {"source": "1", "destination": "2", "link_type_id": "LX"},  # unknown link type
        {"source": "1", "destination": "2", "link_type_id": "L4"},  # empty link type row
        {"source": None, "destination": "2", "link_type_id": "L1"},  # no source
        {"source": "2", "destination": "3", "link_type_id": "L1"},
    ]

    snap.custom_fields = {"cf1": "Team"}
    snap.custom_field_values = {
        "1": [
            {"customfield": "cf1", "value": "Blue"},
            {"customfield": "cf1", "value": ""},
            {"customfield": "cfX", "value": "orphan"},
        ]
    }
    return snap


def _expected_issue(key: str, **extra: object) -> dict:
    return {
        "issue_key": key,
        "project_key": "PROJ",
        "issue_type": "Bug",
        "status": "Open",
        "priority": "High",
        "resolution": "Fixed",
        "summary": f"Summary {key}",
        "description": f"Description {key}",
        "reporter": "alice",
        "assignee": "bob",
        "created": "2026-01-01",
        "updated": "2026-01-02",
        "comments": [],
        "attachments": [],
        "transitions": [],
        "links": [],
        "custom_fields": [],
        **extra,
    }


def test_iter_issues_output_is_pinned() -> None:
    expected = [
        _expected_issue(
            "PROJ-1",
            comments=[{"comment_id": "c1", "body": "First"}],
            transitions=[
                {
                    "from_status": "Open",
                    "to_status": "In Progress",
                    "at": "2026-02-01",
                    "by": "alice",
                },
                {
                    "from_status": "In Progress",
                    "to_status": None,
                    "at": "2026-02-01",
                    "by": "alice",
                },
                {
                    "from_status": "Done",
                    "to_status": "Open",
                    "at": "2026-02-01",
                    "by": "alice",
                },
            ],
            links=[("PROJ-2", "blocks"), ("PROJ-3", "relates")],
            custom_fields=[("Team", "Blue")],
        ),
        _expected_issue(
            "PROJ-2",
            attachments=[{"attachment_id": "a1", "filename": "log.txt"}],
            transitions=[
                {
                    "from_status": "Open",
                    "to_status": "Closed",
                    "at": "2026-02-02",
                    "by": "bob",
                },
                {
                    "from_status": None,
                    "to_status": "Reopened",
                    "at": "2026-02-02",
                    "by": "bob",
                },
            ],
            links=[("PROJ-1", "Duplicate"), ("PROJ-3", "blocks")],
        ),
        _expected_issue("PROJ-3"),
    ]

    out = list(iter_issues(_snapshot()))

    assert out == expected
    # Equal dicts are not enough: also pin the key order of every dict.
    assert repr(out) == repr(expected)


def test_iter_issues_reads_each_input_once() -> None:
    n = 50
    snap = JiraSnapshot()
    snap.project_id_to_key = {"20": "PROJ"}
    change_items = _CountingList()
    links = _CountingList()
    for i in range(n):
        iid = str(i)
        snap.issues[iid] = _issue(f"PROJ-{i}")
        snap.issue_id_to_key[iid] = f"PROJ-{i}"
        snap.change_groups[f"g{i}"] = {"issue_id": iid, "created": "2026-02-01", "author": "a"}
        change_items.append({"group_id": f"g{i}", "oldstring": "Open", "newstring": "Closed"})
        change_items.append({"group_id": f"g{i}", "oldstring": "Closed", "newstring": "Open"})
        links.append({"source": iid, "destination": str((i + 1) % n), "link_type_id": "L1"})
    snap.link_types = {"L1": {"outward": "blocks"}}
    snap.change_items = change_items
    snap.links = links

    gen = iter_issues(snap)
    # The generator is lazy: nothing is read before the first item is requested.
    assert change_items.iterations == 0
    assert links.iterations == 0

    out = list(gen)

    assert change_items.iterations == 1
    assert links.iterations == 1
    assert len(out) == n
    assert all(len(issue["transitions"]) == 2 for issue in out)
    assert all(len(issue["links"]) == 1 for issue in out)
