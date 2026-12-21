"""Tests for the large retrieval set (#470): eval/retrieval/large/generate_corpus.py.

Offline and cheap: the corpus is built in memory (and written once to a temporary folder); no
agent, no model, no network.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import itertools
import json
import re
import sys
import zipfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml

import eval_retrieval as er
from polder_sdk.chunking import chunk_paragraphs

REPO = Path(__file__).resolve().parents[2]
LARGE = REPO / "eval" / "retrieval" / "large"


def _load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("generate_corpus", LARGE / "generate_corpus.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look their module up there
    spec.loader.exec_module(module)
    return module


gen = _load_generator()


@pytest.fixture(scope="module")
def corpus() -> list[Any]:
    return gen.build_corpus()


@pytest.fixture(scope="module")
def questions() -> list[er.Question]:
    return er.load_set(LARGE / "filesystem" / er.SET_FILE)


def test_the_generator_is_deterministic(corpus):
    again = gen.build_corpus()
    assert [(d.id, d.data) for d in again] == [(d.id, d.data) for d in corpus]
    assert gen.render_questions(gen.build_questions()) == gen.render_questions(
        gen.build_questions()
    )


def test_a_few_hundred_documents_in_every_file_type_and_both_languages(corpus):
    assert 250 <= len(corpus) <= 400
    suffixes = Counter(d.id.rsplit(".", 1)[1] for d in corpus)
    assert set(suffixes) == {"md", "txt", "docx", "html", "json", "xml"}
    assert Counter(d.lang for d in corpus).keys() == {"en", "nl"}


def test_the_committed_manifest_and_questions_match_the_generator(corpus):
    """A change to the generator must come with --write-set, or the checksums lie."""
    assert gen.committed_differences(corpus, gen.build_questions()) == []
    manifest = gen.load_manifest()
    assert manifest == {d.id: hashlib.sha256(d.data).hexdigest() for d in corpus}


def test_check_mode_reports_current(capsys):
    assert gen.main(["--check"]) == 0
    assert "are current" in capsys.readouterr().out


def test_every_judged_document_exists_and_the_set_is_valid(questions):
    assert er.check_set(LARGE, "filesystem", questions) == []


def test_at_least_twenty_questions_per_kind(questions):
    kinds = Counter(k for q in questions for k in q.kinds)
    for kind in er.KINDS:
        assert kinds[kind] >= 20, kind


def test_follow_up_questions_have_two_or_three_earlier_turns(questions):
    follow = [q for q in questions if "follow-up" in q.kinds]
    assert follow
    assert all(2 <= len(q.history) <= 3 for q in follow)
    assert any(len(q.history) == 3 for q in follow)


def test_questions_are_mixed_dutch_and_english(questions):
    dutch = [
        q for q in questions if re.search(r"\b(?:Wat|Welke|Hoe|Hoeveel|Waarvoor)\b", q.question)
    ]
    assert 20 <= len(dutch) <= len(questions) - 20


def _chunk_settings() -> tuple[int, int, int]:
    config = yaml.safe_load(
        (REPO / "agents" / "filesystem" / "config.example.yaml").read_text(encoding="utf-8")
    )["embeddings"]
    return config["chunk_max_chars"], config["chunk_overlap_chars"], config["chunk_pack_chars"]


def test_span_anchors_are_unique_and_lie_in_different_chunks(corpus, questions):
    """Span@5 means something only when each anchor names one document and needs its own chunk."""
    texts = {d.id: " ".join(d.text.split()).casefold() for d in corpus}
    max_chars, overlap, pack = _chunk_settings()
    spans = [q for q in questions if q.span]
    assert len(spans) >= 20
    for q in spans:
        doc = max(q.relevant, key=lambda d: q.relevant[d])
        for anchor in q.span:
            folded = er._fold(anchor)
            holders = [d for d, text in texts.items() if folded in text]
            assert holders == [doc], (q.id, anchor)
        text = next(d.text for d in corpus if d.id == doc)
        chunks = [er._fold(c) for c in chunk_paragraphs(text, max_chars, overlap, pack)]
        where = [{i for i, c in enumerate(chunks) if er._fold(a) in c} for a in q.span]
        assert all(where), (q.id, "anchor split across chunks")
        assert not set.intersection(*where), (q.id, "anchors share a chunk")


def test_exact_terms_have_near_identical_neighbours(corpus):
    """The point of the set: invoice and ticket numbers one digit apart exist side by side."""
    ids = {d.id.rsplit("/", 1)[-1].split(".")[0] for d in corpus}
    invoices = sorted(int(i[4:]) for i in ids if re.fullmatch(r"INV-\d{5}", i))
    tickets = sorted(int(i[4:]) for i in ids if re.fullmatch(r"SUP-\d{4}", i))
    assert len(invoices) >= 90
    assert len(tickets) >= 70
    assert sum(1 for a, b in itertools.pairwise(invoices) if b - a == 1) >= 60
    assert tickets == list(range(tickets[0], tickets[0] + len(tickets)))


def test_only_reserved_example_addresses(corpus):
    for d in corpus:
        text = d.text
        for domain in re.findall(r"@([A-Za-z0-9.-]+)", text):
            assert domain.endswith(".example.test"), (d.id, domain)


def test_docx_files_are_stored_zips_with_pinned_metadata(corpus):
    docx = [d for d in corpus if d.id.endswith(".docx")]
    assert docx
    for d in docx:
        with zipfile.ZipFile(io.BytesIO(d.data)) as archive:
            for info in archive.infolist():
                assert info.compress_type == zipfile.ZIP_STORED
                assert info.date_time == (1980, 1, 1, 0, 0, 0)
                assert info.create_system == 3


def test_the_filesystem_agent_reads_the_docx_text_the_set_expects(tmp_path, corpus):
    """Span anchors and judgments assume the text the agent's own .docx parser extracts."""
    pytest.importorskip("docx")
    registry = pytest.importorskip("polder_agent_filesystem.processor.parser_registry")
    from polder_agent_filesystem.config import ParserExtensionConfig

    for d in [d for d in corpus if d.id.endswith(".docx")]:
        path = tmp_path / d.id.replace("/", "_")
        path.write_bytes(d.data)
        text, media = registry.parse_docx(path, ParserExtensionConfig())
        assert (text, media) == (d.text, []), d.id


def test_writing_the_corpus_matches_the_manifest_and_dates(tmp_path, corpus, capsys):
    out = tmp_path / "corpus"
    assert gen.main(["--out", str(out)]) == 0
    assert "every checksum matches" in capsys.readouterr().out
    assert gen.verify(out, gen.load_manifest()) == []
    sample = next(d for d in corpus if d.type == "invoice")
    path = out.joinpath(*sample.id.split("/"))
    stamp = datetime.fromtimestamp(path.stat().st_mtime, UTC).date()
    assert stamp == sample.day
    # A second run over the same folder is fine; a changed file is reported.
    assert gen.main(["--out", str(out)]) == 0
    path.write_bytes(b"changed")
    assert gen.verify(out, gen.load_manifest()) == [f"checksum differs: {sample.id}"]


def test_a_folder_with_other_files_is_refused(tmp_path, capsys):
    out = tmp_path / "corpus"
    out.mkdir()
    (out / "private-notes.md").write_text("x", encoding="utf-8")
    assert gen.main(["--out", str(out)]) == 2
    assert "not part of the corpus" in capsys.readouterr().out
    assert sorted(p.name for p in out.iterdir()) == ["private-notes.md"]


def test_the_manifest_is_one_document_per_line():
    text = (LARGE / "filesystem" / "manifest.json").read_text(encoding="utf-8")
    data = json.loads(text)
    assert data["count"] == len(data["documents"])
    assert sum(1 for line in text.splitlines() if line.strip().startswith('{"id"')) == data["count"]
