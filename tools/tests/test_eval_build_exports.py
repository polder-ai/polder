"""Tests for tools/eval_build_exports.py: the exports parse with the agents' own parsers."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
import yaml

import eval_build_exports as be
import eval_retrieval as er

REPO = Path(__file__).resolve().parents[2]
CORPUS = REPO / "eval" / "retrieval"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("exports")
    assert be.main(["--out", str(out)]) == 0
    return out


def _unzip_entities(zip_path: Path, target: Path) -> Path:
    with zipfile.ZipFile(zip_path) as zf:
        assert zf.namelist() == ["entities.xml"]
        zf.extractall(target)
    return target / "entities.xml"


def test_the_jira_backup_parses_with_the_jira_parser(built, tmp_path):
    from polder_agent_jira.processor.chunker import chunk_text
    from polder_agent_jira.processor.content_extractor import compose_issue_document
    from polder_agent_jira.processor.xml_parser import iter_issues, parse_entities_xml

    snapshot = parse_entities_xml(_unzip_entities(built / "jira" / be.JIRA_ZIP, tmp_path))
    issues = {issue["issue_key"]: issue for issue in iter_issues(snapshot)}

    assert set(issues) == er.corpus_ids(CORPUS, "jira")
    assert len(issues) == 11
    assert {i["project_key"] for i in issues.values()} == {"ROTA", "OPS", "HR"}
    assert issues["OPS-201"]["issue_type"] == "Incident"
    perf = issues["ROTA-105"]
    # The two anchors of the multi-chunk question end up in different chunks of the issue.
    chunks = chunk_text("ROTA-105", perf["summary"], compose_issue_document(perf, {}), 2000)
    first = [i for i, c in enumerate(chunks) if "250 concurrent schedulers" in c]
    last = [i for i, c in enumerate(chunks) if "error rate above 2\npercent for 10" in c]
    assert first
    assert last
    assert first[0] != last[0]
    assert "Shipped in release 5.2.0" in " ".join(c["body"] for c in snapshot.comments["ROTA-104"])


def test_the_confluence_exports_parse_with_the_confluence_parser(built, tmp_path):
    from polder_agent_confluence.config import Settings
    from polder_agent_confluence.fetcher.zip_fetcher import ZipFetcher
    from polder_agent_confluence.processor.content_extractor import extract_page_text
    from polder_agent_confluence.processor.xml_parser import parse_entities_xml
    from polder_agent_confluence.storage.database import Database

    zips = sorted((built / "confluence").glob("*.zip"))
    assert [z.name for z in zips] == [
        "Confluence-space-export-ENG.zip",
        "Confluence-space-export-HANDBOOK.zip",
    ]
    fetcher = ZipFetcher(Settings(), Database(":memory:"), exports_dir=built / "confluence")
    pages: dict[str, str] = {}
    for zip_path in zips:
        entities = _unzip_entities(zip_path, tmp_path / zip_path.stem)
        assert (
            fetcher._extract_space_key_from_xml(str(entities), zip_path)
            == zip_path.stem.rsplit("-", 1)[-1]
        )
        export = parse_entities_xml(entities)
        for page_id in export.pages_by_id:
            html = "".join(export.body_map[b] for b in export.page_body_ids[page_id])
            pages[page_id] = extract_page_text(html)
        if zip_path.stem.endswith("HANDBOOK"):
            assert export.ancestors_by_page.get("910004")

    assert set(pages) == er.corpus_ids(CORPUS, "confluence")
    release = pages["920001"]
    assert "The release branch is cut on Tuesday morning" in release
    assert "A hotfix needs two approvals" in release


def test_the_build_is_deterministic(built, tmp_path):
    assert be.main(["--out", str(tmp_path)]) == 0
    for rel in ("jira/" + be.JIRA_ZIP, "confluence/Confluence-space-export-ENG.zip"):
        assert (tmp_path / rel).read_bytes() == (built / rel).read_bytes()


def test_storage_format_blocks():
    text = "## Head & tail\n\n- one\n- two <b>\n\nA line\nwrapped."
    assert be.storage_format(text) == (
        "<h2>Head &amp; tail</h2><ul><li>one</li><li>two &lt;b&gt;</li></ul><p>A line wrapped.</p>"
    )


def test_storage_format_writes_a_code_macro():
    text = "Before.\n\n```mermaid\nflowchart TD\n\n  A --> B\n```\n\n```\nx\n```\n\nAfter."
    macro = '<ac:structured-macro ac:name="code">{}<ac:plain-text-body><![CDATA[{}]] >'
    end = "</ac:plain-text-body></ac:structured-macro>"
    language = '<ac:parameter ac:name="language">mermaid</ac:parameter>'
    assert be.storage_format(text) == (
        f"<p>Before.</p>{macro.format(language, 'flowchart TD' + chr(10) * 2 + '  A --> B')}{end}"
        f"{macro.format('', 'x')}{end}<p>After.</p>"
    )


def _chunks_with_a_diagram(records):
    return [r["chunk"].split("\n\n", 1)[1] for r in records if "```mermaid" in r["chunk"]]


def test_the_diagram_of_each_corpus_is_one_chunk_as_written(built, tmp_path):
    """From the YAML through the export and the agent's own reader and chunker, byte for byte."""
    from polder_agent_confluence.config import EmbeddingsConfig as ConfluenceEmbeddings
    from polder_agent_confluence.processor.content_extractor import extract_page_text
    from polder_agent_confluence.processor.xml_parser import parse_entities_xml as read_pages
    from polder_agent_confluence.rag.index_manager import IndexManager as ConfluenceIndex
    from polder_agent_jira.config import EmbeddingsConfig as JiraEmbeddings
    from polder_agent_jira.processor.content_extractor import compose_issue_document
    from polder_agent_jira.processor.xml_parser import iter_issues
    from polder_agent_jira.processor.xml_parser import parse_entities_xml as read_issues
    from polder_agent_jira.rag.index_manager import IndexManager as JiraIndex

    pages = yaml.safe_load((CORPUS / "confluence" / "pages.yaml").read_text(encoding="utf-8"))
    (body,) = [p["body"] for p in pages["pages"] if "```mermaid" in p["body"]]
    export = read_pages(
        _unzip_entities(built / "confluence" / "Confluence-space-export-ENG.zip", tmp_path / "c")
    )
    html = "".join(export.body_map[b] for b in export.page_body_ids["920006"])
    page = {"title": "t", "text": extract_page_text(html), "metadata": {"page_id": "920006"}}
    _, records, _ = ConfluenceIndex(ConfluenceEmbeddings(), "ENG")._build_chunks([page])
    (chunk,) = _chunks_with_a_diagram(records)
    diagram = body[body.index("```mermaid") : body.rindex("```") + 3]
    assert chunk == f"Tables and relations\n--------------------\n\n{diagram}"

    backlog = yaml.safe_load((CORPUS / "jira" / "issues.yaml").read_text(encoding="utf-8"))
    (text,) = [i["description"] for i in backlog["issues"] if "{code:" in i["description"]]
    snapshot = read_issues(_unzip_entities(built / "jira" / be.JIRA_ZIP, tmp_path / "j"))
    (issue,) = [i for i in iter_issues(snapshot) if i["issue_key"] == "ROTA-106"]
    doc = {"issue_key": "ROTA-106", "text": compose_issue_document(issue), "metadata": {}}
    _, records, _ = JiraIndex(JiraEmbeddings(), "ROTA")._build_chunks([doc])
    (chunk,) = _chunks_with_a_diagram(records)
    assert chunk == f"```mermaid{text.split('{code:mermaid}')[1].split('{code}')[0]}```"


@pytest.mark.parametrize(
    ("issues", "message"),
    [
        ({"projects": [{"key": "A"}], "issues": []}, "non-empty"),
        ({"projects": [{"key": "A"}], "issues": [{"key": "B-1"}]}, "listed project"),
        ({"projects": [{"key": "A"}], "issues": [{"key": "A-1"}, {"key": "A-1"}]}, "duplicate"),
    ],
)
def test_an_unusable_jira_corpus_is_refused(tmp_path, issues, message):
    path = tmp_path / "issues.yaml"
    path.write_text(yaml.safe_dump(issues), encoding="utf-8")
    with pytest.raises(be.CorpusError, match=message):
        be.build_jira(path, tmp_path / "out")


def test_a_page_in_an_unknown_space_is_refused(tmp_path):
    path = tmp_path / "pages.yaml"
    path.write_text(
        yaml.safe_dump({"spaces": [{"key": "A"}], "pages": [{"id": "1", "space": "B"}]}),
        encoding="utf-8",
    )
    with pytest.raises(be.CorpusError, match="unknown space"):
        be.build_confluence(path, tmp_path / "out")


@pytest.mark.parametrize(
    "key",
    ["../../evil", "ENG/../X", "eng", " ENG", "E-NG", "1ENG", "A" * 33, "ENG\n", 7, ["ENG"]],
)
def test_a_space_key_that_is_no_confluence_key_is_refused(tmp_path, key):
    path = tmp_path / "pages.yaml"
    path.write_text(
        yaml.safe_dump({"spaces": [{"key": key}], "pages": [{"id": "1", "space": key}]}),
        encoding="utf-8",
    )
    with pytest.raises(be.CorpusError, match=r"must match \^\[A-Z\]"):
        be.build_confluence(path, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    assert not any(tmp_path.parent.glob("evil*"))


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("issues.yaml", {"projects": ["A"], "issues": [{"key": "A-1"}]}, "project #1 is not"),
        ("issues.yaml", {"projects": [{"key": "A"}], "issues": ["A-1"]}, "issue #1 is not"),
        (
            "issues.yaml",
            {"projects": [{"key": "A"}], "issues": [{"key": "A-1", "comments": ["hi"]}]},
            "A-1 comment #1 is not",
        ),
        ("pages.yaml", {"spaces": ["ENG"], "pages": [{"id": "1", "space": "ENG"}]}, "space #1"),
        ("pages.yaml", {"spaces": [{"key": "ENG"}], "pages": [["1"]]}, "page #1 is not"),
    ],
)
def test_an_entry_that_is_not_a_mapping_is_refused(tmp_path, name, data, message):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    build = be.build_jira if name == "issues.yaml" else be.build_confluence
    with pytest.raises(be.CorpusError, match=message):
        build(path, tmp_path / "out")


@pytest.mark.parametrize("char", ["\x00", "\x01", "\x0b", "\x1f", "\ufffe"])
def test_a_control_character_xml_cannot_hold_is_refused(tmp_path, char):
    issues = {
        "projects": [{"key": "A"}],
        "issues": [{"key": "A-1", "comments": [{"body": f"Synthetic{char}text"}]}],
    }
    path = tmp_path / "issues.yaml"
    path.write_text(yaml.safe_dump(issues), encoding="utf-8")
    with pytest.raises(be.CorpusError, match=r"issues\.yaml\.issues\[0\]\.comments\[0\]\.body"):
        be.build_jira(path, tmp_path / "out")
    # Tab, newline and carriage return are fine.
    issues["issues"][0]["comments"][0]["body"] = "Synthetic\ttext\r\nmore"
    path.write_text(yaml.safe_dump(issues), encoding="utf-8")
    assert be.build_jira(path, tmp_path / "out").is_file()


def test_confluence_span_anchors_open_separate_chunks(built, tmp_path):
    """Under the example chunking (2000/200/1200), each anchor of the release question sits in its
    own chunk, within the 400 characters that the agent's /search returns per chunk."""
    from polder_agent_confluence.processor.content_extractor import extract_page_text
    from polder_agent_confluence.processor.xml_parser import parse_entities_xml
    from polder_sdk.chunking import chunk_paragraphs

    entities = _unzip_entities(built / "confluence" / "Confluence-space-export-ENG.zip", tmp_path)
    export = parse_entities_xml(entities)
    html = "".join(export.body_map[b] for b in export.page_body_ids["920001"])
    chunks = [
        f"### Release process\n\n{c}"
        for c in chunk_paragraphs(extract_page_text(html), 2000, 200, 1200)
    ]
    (q,) = [q for q in er.load_set(CORPUS / "confluence" / er.SET_FILE) if q.span]
    homes = [next(i for i, c in enumerate(chunks) if a in c[:400]) for a in q.span]
    assert len(set(homes)) == len(q.span)


def test_filesystem_span_anchors_sit_in_different_chunks():
    from polder_sdk.chunking import chunk_paragraphs

    for q in er.load_set(CORPUS / "filesystem" / er.SET_FILE):
        if not q.span:
            continue
        (doc,) = q.relevant
        text = (CORPUS / "filesystem" / "corpus" / doc).read_text(encoding="utf-8")
        chunks = [" ".join(c.split()) for c in chunk_paragraphs(text, 2000, 200, 1200)]
        homes = [{i for i, c in enumerate(chunks) if a in c} for a in q.span]
        assert all(homes), q.id
        assert not set.intersection(*homes), q.id
