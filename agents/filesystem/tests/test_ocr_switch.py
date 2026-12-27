"""The administrator's OCR switch and what an indexing run does with it (issues #472, #486).

Offline: files made by the test, a stub classifier, and no Tesseract (whether OCR is available is
replaced where a test needs it to be).

    uv run pytest agents/filesystem/tests/test_ocr_switch.py -q
"""

from __future__ import annotations

import io
import os
from pathlib import Path

import pytest

from polder_agent_filesystem.config import (
    MediaConfig,
    OcrConfig,
    ParserExtensionConfig,
    ParsersConfig,
    PotentialDomainsConfig,
    Settings,
    SourceRootConfig,
    SourcesConfig,
    load_config,
)
from polder_agent_filesystem.pipeline import orchestrator as orchestrator_module
from polder_agent_filesystem.pipeline import progress
from polder_agent_filesystem.pipeline.orchestrator import PipelineOrchestrator
from polder_agent_filesystem.processor.parser_registry import EMPTY_MESSAGE, SCANNED_MESSAGE
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult
from polder_sdk import ocr_choice

# --- the switch and config.yaml -----------------------------------------------------------------

_DOMAINS = (
    'domains:\n  fallback_domain: "GENERAL"\n  known:\n    - key: "GENERAL"\n      name: "G"\n'
)


def _config(tmp_path: Path, ocr: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(f"{_DOMAINS}parsers:\n  ocr: {ocr}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("in_config", "choice", "state"),
    [
        ("{enabled: true}", None, "on"),
        ("{enabled: true}", False, "off"),
        ("{enabled: true}", True, "on"),
        ("{enabled: false}", None, "config_off"),
        ("{enabled: false}", True, "config_off"),
        ("{max_pages: 3}", None, "off"),
        ("{max_pages: 3}", True, "on"),
    ],
)
def test_the_switch_decides_unless_the_config_says_off(tmp_path, in_config, choice, state):
    path = _config(tmp_path, in_config)
    if choice is not None:
        ocr_choice.write_choice(ocr_choice.choice_file(path), choice)

    ocr = load_config(path).parsers.ocr

    assert ocr.enabled is (state == "on")
    assert progress._ocr_switch(ocr) == state


def test_a_damaged_switch_leaves_the_config_in_charge(tmp_path, caplog):
    path = _config(tmp_path, "{enabled: true}")
    ocr_choice.choice_file(path).write_text("{", encoding="utf-8")

    with caplog.at_level("WARNING"):
        assert load_config(path).parsers.ocr.enabled is True
    assert "Ignoring the OCR switch" in caplog.text


@pytest.mark.parametrize("available", [True, False])
def test_the_status_says_whether_scans_are_read(monkeypatch, available):
    monkeypatch.setattr(progress, "ocr_available", lambda _config: available)
    settings = Settings()
    settings.parsers.ocr = OcrConfig(enabled=True)
    db = Database(":memory:")
    db.initialize()
    try:
        status = progress.index_status(db, settings, lambda _pid: False)
    finally:
        db.close()

    assert (status["ocr_available"], status["ocr_switch"]) == (available, "on")


# --- reading files again ------------------------------------------------------------------------


class _Classifier:
    def classify_file(self, file_id, relpath, filename, full_text):
        return ClassificationResult(
            domain="GENERAL", confidence=0.9, method="keyword", input_hash="stub"
        )

    def log_resolve_stats(self):
        return {}


def _picture() -> io.BytesIO:
    """A PNG of noise: too large to count as decoration, and without text."""
    from PIL import Image

    data = io.BytesIO()
    Image.frombytes("RGB", (200, 200), os.urandom(200 * 200 * 3)).save(data, "PNG")
    data.seek(0)
    return data


def _docx(path: Path, text: str, picture: bool = False) -> None:
    import docx

    document = docx.Document()
    if text:
        document.add_paragraph(text)
    if picture:
        document.add_picture(_picture())
    document.save(str(path))


def _scanned_pdf(path: Path) -> None:
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    page = canvas.Canvas(str(path))
    page.drawImage(ImageReader(_picture()), 50, 50, 400, 600)
    page.save()


class _Ocr:
    """Whether the orchestrator believes that OCR is available."""

    available = False

    def __call__(self, _config) -> bool:
        return self.available


@pytest.fixture
def ocr(monkeypatch, parse_fakes) -> _Ocr:
    fake = _Ocr()
    monkeypatch.setattr(orchestrator_module, "ocr_available", fake)
    # As in the bundle: without PyMuPDF a scan ends as an error, not as a file with a picture.
    monkeypatch.setattr(orchestrator_module, "parse_worker", parse_fakes.parse_worker_without_fitz)
    return fake


@pytest.fixture
def env(tmp_path, ocr):
    """An index made without OCR: two files that failed for lack of it, and four others."""
    root = tmp_path / "share"
    root.mkdir()
    _scanned_pdf(root / "scan.pdf")
    _docx(root / "empty.docx", "")
    _docx(root / "letter.docx", "A letter with a picture.", picture=True)
    _docx(root / "plain.docx", "A plain letter.")
    (root / "broken.pdf").write_bytes(b"not a PDF at all")
    (root / "blank.txt").write_text(" \n \n", encoding="utf-8")

    settings = Settings()
    settings.sources = SourcesConfig(roots=[SourceRootConfig(key="share", path=str(root))])
    settings.parsers = ParsersConfig(
        extensions={ext: ParserExtensionConfig(enabled=True) for ext in ("pdf", "docx", "txt")},
        min_file_size_bytes=1,
    )
    settings.potential_domains = PotentialDomainsConfig(enabled=False)
    settings.media = MediaConfig(dir=str(tmp_path / "media"))
    db = Database(":memory:")
    db.initialize()
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    yield settings, db
    db.close()


def _rows(db: Database) -> dict[str, dict]:
    return {Path(p).name: dict(r) for p, r in db.get_files_index().items()}


def _to_read(settings: Settings, db: Database) -> set[str]:
    """The files the next run would parse again; nothing is stored."""
    part, _ = PipelineOrchestrator(settings, db).partition(dry_run=True)
    return {Path(w.scanned.abspath).name for w in part.work if w.needs_parse}


def test_the_index_without_ocr_holds_the_errors_the_switch_looks_for(env):
    _, db = env
    rows = _rows(db)
    assert rows["scan.pdf"]["error_message"] == SCANNED_MESSAGE
    assert rows["empty.docx"]["error_message"] == EMPTY_MESSAGE
    assert rows["blank.txt"]["error_message"] == EMPTY_MESSAGE
    assert rows["broken.pdf"]["status"] == "error"
    assert rows["letter.docx"]["status"] == rows["plain.docx"]["status"] == "active"
    assert db.get_state("ocr") == "off"


def test_only_the_files_ocr_can_help_are_read_again_and_only_once(env, ocr):
    settings, db = env
    assert _to_read(settings, db) == set()

    ocr.available = True
    assert _to_read(settings, db) == {"scan.pdf", "empty.docx", "letter.docx"}

    result = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert result.files_resumed == 3
    assert db.get_state("ocr") == "on"
    assert _to_read(settings, db) == set()


def test_a_dry_run_after_the_switch_stores_nothing(env, ocr):
    settings, db = env
    before = _rows(db)

    ocr.available = True
    result = PipelineOrchestrator(settings, db).run(dry_run=True)

    assert result.files_resumed == 3
    assert _rows(db) == before
    assert db.get_state("ocr") == "off"


def test_a_database_that_remembers_nothing_counts_as_read_without_ocr(env, ocr):
    """An index of an earlier release (its bundle had no OCR)."""
    settings, db = env
    db._execute("DELETE FROM agent_state WHERE key = 'ocr'")

    ocr.available = True
    assert "scan.pdf" in _to_read(settings, db)


def test_switching_ocr_off_reads_nothing_again_and_keeps_the_text(env, ocr):
    settings, db = env
    ocr.available = True
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    before = _rows(db)

    ocr.available = False
    result = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()

    assert result.files_resumed == 0
    assert _rows(db) == before
    assert db.get_state("ocr") == "off"
