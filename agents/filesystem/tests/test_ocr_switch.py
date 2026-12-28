"""The administrator's OCR switch and what an indexing run does with it (issues #472, #486).

Offline: files made by the test, a stub classifier, and no Tesseract (whether OCR is available is
replaced where a test needs it to be).

    uv run pytest agents/filesystem/tests/test_ocr_switch.py -q
"""

from __future__ import annotations

import io
import os
import shutil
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
from polder_agent_filesystem.pipeline.versioning import CLASSIFICATION_VERSION, parser_version_for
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


@pytest.mark.parametrize("available", [True, False, None])
def test_the_status_says_whether_scans_are_read(monkeypatch, available):
    """None: Tesseract has not answered yet. The field is left out then, as the contract allows."""
    monkeypatch.setattr(progress, "ocr_status", lambda _config: available)
    settings = Settings()
    settings.parsers.ocr = OcrConfig(enabled=True)
    db = Database(":memory:")
    db.initialize()
    try:
        status = progress.index_status(db, settings, lambda _pid: False)
    finally:
        db.close()

    assert (status.get("ocr_available"), status["ocr_switch"]) == (available, "on")
    assert ("ocr_available" in status) is (available is not None)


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
    """Whether the orchestrator believes that OCR is available, and in which languages."""

    available = False
    languages = "eng"

    def __call__(self, _config) -> bool:
        return self.available


@pytest.fixture
def ocr(monkeypatch, parse_fakes) -> _Ocr:
    fake = _Ocr()
    monkeypatch.setattr(orchestrator_module, "ocr_available", fake)
    monkeypatch.setattr(orchestrator_module, "ocr_languages", lambda _config: fake.languages)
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


def test_a_picture_read_without_ocr_is_read_again_when_ocr_is_back(env, ocr):
    """On, off, on. The text of the picture is known from before, but this file never got it."""
    settings, db = env
    root = Path(settings.sources.roots[0].path)
    ocr.available = True
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    db._execute("UPDATE media SET ocr_text = 'words'")

    ocr.available = False
    shutil.copy(root / "letter.docx", root / "copy.docx")
    for _ in range(2):  # the second run without OCR does not move the moment it went off
        PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert db.get_media_for_file(str(root / "copy.docx"))[0]["ocr_text"] == "words"

    ocr.available = True
    # Not letter.docx: it was read with OCR.
    assert _to_read(settings, db) == {"scan.pdf", "empty.docx", "copy.docx"}
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert _to_read(settings, db) == set()

    # Off and on again without a new file: the copy is not read a third time.
    ocr.available = False
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    ocr.available = True
    assert _to_read(settings, db) == {"scan.pdf", "empty.docx"}


def _pdf_with_a_scanned_page(path: Path) -> None:
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas

    page = canvas.Canvas(str(path))
    page.drawString(50, 700, "The contract runs until the end of the year.")
    page.showPage()
    page.drawImage(ImageReader(_picture()), 0, 0, *page._pagesize)
    page.save()


def _letterhead_with_a_small_picture(path: Path) -> None:
    import docx
    from PIL import Image

    document = docx.Document()
    document.sections[0].header.paragraphs[0].text = "Example Company"
    data = io.BytesIO()
    Image.new("RGB", (40, 40), "white").save(data, "PNG")  # too small for the harvest
    data.seek(0)
    document.add_picture(data)
    document.save(str(path))


@pytest.mark.parametrize("media_on", [True, False])
def test_a_file_whose_scanned_part_was_left_out_is_read_again(env, ocr, media_on):
    """It has text and no stored image, so only what the parse left out says that OCR can help."""
    settings, db = env
    if not media_on:
        settings.media.max_per_doc = settings.media.max_per_doc_pdf = 0
    root = Path(settings.sources.roots[0].path)
    _pdf_with_a_scanned_page(root / "mixed.pdf")
    _letterhead_with_a_small_picture(root / "letterhead.docx")
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert _to_read(settings, db) == set()

    ocr.available = True
    assert _to_read(settings, db) >= {"mixed.pdf", "letterhead.docx"}
    assert "plain.docx" not in _to_read(settings, db)

    settings.parsers.ocr = OcrConfig(enabled=True, tesseract_path=str(root / "no-such-program"))
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert _to_read(settings, db) == set()  # once, whatever came of it


def test_a_dry_run_on_a_database_without_the_column_still_plans(env, ocr):
    settings, db = env
    db._execute("ALTER TABLE files DROP COLUMN ocr_missing")

    ocr.available = True
    assert _to_read(settings, db) == {"scan.pdf", "empty.docx", "letter.docx"}

    db._run_migrations()
    assert db.files_to_read_with_ocr(("pdf",), (SCANNED_MESSAGE,))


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


SCAN_TEXT = "[page 1 (OCR)]\nOur letter about the invoice"


def _store_ocr_text(db: Database, name: str, text: str = SCAN_TEXT, version: int | None = 1) -> int:
    """Give a file the text that OCR read in an earlier run, with parser version ``version``."""
    row = _rows(db)[name]
    stored = (row["size_bytes"], row["mtime"], row["content_hash"])
    db.update_after_parse(row["id"], text, version, *stored)
    db.update_after_classify(
        row["id"],
        ClassificationResult(domain="GENERAL", confidence=0.9, input_hash="x"),
        CLASSIFICATION_VERSION,
    )
    return row["id"]


# --- other languages ----------------------------------------------------------------------------


@pytest.fixture
def read_in_english(env, ocr):
    """The index after a run with OCR in English only: ``scan.pdf`` has text from OCR."""
    settings, db = env
    ocr.available = True
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    _store_ocr_text(db, "scan.pdf", version=parser_version_for("pdf"))
    assert db.get_state("ocr_languages") == "eng"
    assert _to_read(settings, db) == set()
    return settings, db


def test_text_from_ocr_is_read_again_once_when_the_languages_change(read_in_english, ocr):
    settings, db = read_in_english
    ocr.languages = "eng+nld"

    assert _to_read(settings, db) == {"scan.pdf", "empty.docx", "letter.docx"}
    assert db.get_state("ocr_languages") == "eng"  # a dry run stores nothing

    result = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert result.files_resumed == 3
    assert db.get_state("ocr_languages") == "eng+nld"
    assert _to_read(settings, db) == set()


def test_an_image_with_text_counts_as_read_with_ocr(read_in_english, ocr):
    settings, db = read_in_english
    db._execute("UPDATE media SET ocr_text = 'words'")

    ocr.languages = "nld"

    assert "letter.docx" in _to_read(settings, db)


def test_languages_that_were_never_stored_are_only_remembered(read_in_english, ocr):
    settings, db = read_in_english
    db._execute("DELETE FROM agent_state WHERE key = 'ocr_languages'")
    ocr.languages = "eng+nld"

    result = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()

    assert result.files_resumed == 0
    assert db.get_state("ocr_languages") == "eng+nld"


def test_the_languages_are_remembered_while_ocr_is_off(read_in_english, ocr):
    settings, db = read_in_english
    ocr.available = False
    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()
    assert db.get_state("ocr_languages") == "eng"

    ocr.available, ocr.languages = True, "eng+nld"
    assert "scan.pdf" in _to_read(settings, db)


# --- a new parser version while OCR is off ------------------------------------------------------


def test_a_new_parser_version_without_ocr_keeps_the_text_ocr_read(env, ocr):
    settings, db = env
    file_id = _store_ocr_text(db, "scan.pdf")
    plain_id = _store_ocr_text(db, "plain.docx", "An old reading of the letter.")

    result = PipelineOrchestrator(settings, db, classifier=_Classifier()).run()

    assert result.files_resumed == 1  # the file with text of its own is parsed as ever
    assert db.get_full_text(plain_id) == "A plain letter."
    assert db.get_full_text(file_id) == SCAN_TEXT
    row = _rows(db)["scan.pdf"]
    assert (row["status"], row["parser_version"]) == ("active", 1)

    # The new version still reads it, on the first run with OCR.
    ocr.available = True
    assert "scan.pdf" in _to_read(settings, db)


def test_a_changed_scan_does_not_keep_the_text_of_its_earlier_content(env):
    settings, db = env
    _store_ocr_text(db, "scan.pdf")
    _scanned_pdf(Path(settings.sources.roots[0].path) / "scan.pdf")

    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()

    assert _rows(db)["scan.pdf"]["error_message"] == SCANNED_MESSAGE


def test_kept_text_still_gets_the_redaction_of_this_version(env):
    settings, db = env
    file_id = _store_ocr_text(db, "scan.pdf", f"{SCAN_TEXT}\npassword: Zomer2026!x")

    dry, _ = PipelineOrchestrator(settings, db).partition(dry_run=True)
    assert "scan.pdf" not in {Path(w.scanned.abspath).name for w in dry.work if w.needs_parse}
    assert "Zomer2026" in db.get_full_text(file_id)

    PipelineOrchestrator(settings, db, classifier=_Classifier()).run()

    text = db.get_full_text(file_id)
    assert text.startswith(SCAN_TEXT)
    assert "Zomer2026" not in text
    assert _rows(db)["scan.pdf"]["classification_version"] == CLASSIFICATION_VERSION
