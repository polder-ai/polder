"""Resource limits of the document-tools service (#53): page cap, render-size cap, job timeout.

PDFs are synthesized by reportlab in memory; OCR is a stand-in module, so no Tesseract runs.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import sys
import threading
import types
from pathlib import Path
from typing import Any

import pdfplumber
import pytest
from reportlab.pdfgen import canvas

from polder_document_tools import queue as queue_mod
from polder_document_tools.config import DocumentToolsSettings
from polder_document_tools.extractors import pdf_origin
from polder_sdk import tesseract


def _pdf(path: Path, pages: list[str], size: tuple[float, float] = (595, 842)) -> Path:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=size)
    for text in pages:
        c.drawString(50, size[1] - 50, text)
        c.showPage()
    c.save()
    path.write_bytes(buf.getvalue())
    return path


def test_the_settings_carry_the_limits_and_their_defaults(monkeypatch):
    defaults = DocumentToolsSettings()
    assert defaults.max_pages == 200
    assert defaults.max_render_pixels == 80_000_000
    assert defaults.job_timeout_seconds == 300

    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_MAX_PAGES", "3")
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_JOB_TIMEOUT_SECONDS", "45")
    configured = DocumentToolsSettings()
    assert configured.max_pages == 3
    assert configured.job_timeout_seconds == 45


def test_pages_past_the_cap_are_never_read(tmp_path):
    path = _pdf(tmp_path / "long.pdf", ["Introduction", "Notes", "Country of origin: Germany"])

    capped = pdf_origin.run_pdf_origin(path, max_pages=2, max_pixels=0)
    full = pdf_origin.run_pdf_origin(path, max_pages=3, max_pixels=0)

    assert capped["payload"]["origin_countries"] == []
    assert full["payload"]["origin_countries"] == ["DE"]


def test_the_page_cap_comes_from_the_settings(tmp_path, monkeypatch):
    path = _pdf(tmp_path / "long.pdf", ["Introduction", "Country of origin: Germany"])
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_MAX_PAGES", "1")

    result = pdf_origin.run_pdf_origin(path)

    assert result["payload"]["origin_countries"] == []


def test_ocr_skips_a_page_whose_render_would_exceed_the_pixel_cap(tmp_path, monkeypatch, caplog):
    # 14400 x 14400 points (the PDF maximum) renders at 220 dpi to ~1.9 gigapixels.
    huge = _pdf(tmp_path / "plan.pdf", ["floor plan"], size=(14400, 14400))
    small = _pdf(tmp_path / "memo.pdf", ["memo"])
    rendered: list[Any] = []

    def fake_to_image(self, *args, **kwargs):
        rendered.append(self.page_number)
        return types.SimpleNamespace(original=object())

    fake_tesseract = types.ModuleType("pytesseract")
    fake_tesseract.image_to_string = lambda _img, **_kw: "Country of origin: Germany"  # type: ignore[attr-defined]
    fake_tesseract.pytesseract = types.SimpleNamespace()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pytesseract", fake_tesseract)
    monkeypatch.setattr(pdfplumber.page.Page, "to_image", fake_to_image)

    with caplog.at_level(logging.WARNING, logger=pdf_origin.logger.name):
        assert pdf_origin.ocr_pdf_pages_if_needed(huge, max_pages=1, max_pixels=80_000_000) is None
    assert rendered == []
    assert any(r.getMessage() == "ocr_page_too_large" for r in caplog.records)

    assert pdf_origin.ocr_pdf_pages_if_needed(small, max_pages=1, max_pixels=80_000_000) == [
        (1, "Country of origin: Germany")
    ]
    assert rendered == [1]


def _job(tmp_path: Path, job_id: str) -> queue_mod.Job:
    upload = tmp_path / f"{job_id}.bin"
    upload.write_bytes(b"%PDF-1.4 synthetic")
    return queue_mod.Job(
        id=job_id,
        tool_id="pdf-origin",
        saved_path=upload,
        file_sha256="00",
        file_size_bytes=upload.stat().st_size,
        options={},
    )


async def _run_jobs(jobs: list[queue_mod.Job], run_tool, **kwargs) -> None:
    store = queue_mod.JobStore()
    worker = asyncio.create_task(
        queue_mod.worker_loop(store, run_tool, logging.getLogger("test"), **kwargs)
    )
    for job in jobs:
        await store.submit(job)
    try:
        async with asyncio.timeout(10):
            while any(job.status not in ("done", "error") for job in jobs):
                await asyncio.sleep(0.01)
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker


def _blocking_tool(release: threading.Event, ran: list[str]):
    """A tool like the real one: a thread (``asyncio.to_thread``) that holds the upload open.

    The slow job blocks until ``release`` is set; every other job returns at once.
    """

    def run(job: queue_mod.Job) -> dict[str, Any]:
        ran.append(job.id)
        if job.id == "slow":
            with job.saved_path.open("rb"):
                release.wait(10)
        return {"payload": {}}

    async def run_tool(job: queue_mod.Job) -> dict[str, Any]:
        return await asyncio.to_thread(run, job)

    return run_tool


async def _wait_for(predicate, seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not predicate():
            await asyncio.sleep(0.01)


def test_a_timed_out_job_fails_at_once_and_the_next_waits_for_its_thread(tmp_path):
    slow, quick = _job(tmp_path, "slow"), _job(tmp_path, "quick")
    release = threading.Event()
    ran: list[str] = []

    async def scenario() -> None:
        store = queue_mod.JobStore()
        worker = asyncio.create_task(
            queue_mod.worker_loop(
                store,
                _blocking_tool(release, ran),
                logging.getLogger("test"),
                job_timeout_seconds=0.05,
            )
        )
        await store.submit(slow)
        await store.submit(quick)
        try:
            await _wait_for(lambda: slow.status == "error")
            # Failed at once, but its thread still runs: the next job must not start yet,
            # and the upload it holds open stays until the thread lets go of it.
            assert slow.error is not None
            assert "time limit of 0.05 s" in slow.error
            assert slow.finished_at is not None
            await asyncio.sleep(0.2)
            assert quick.status == "queued"
            assert ran == ["slow"]
            assert store.current_job_id == "slow"

            release.set()
            await _wait_for(lambda: quick.status == "done")
            await _wait_for(lambda: not slow.saved_path.exists())
        finally:
            release.set()
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker

    asyncio.run(scenario())

    assert slow.status == "error"
    assert slow.result is None
    assert ran == ["slow", "quick"]
    assert not slow.saved_path.exists()
    assert not quick.saved_path.exists()


def test_the_job_timeout_comes_from_the_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_JOB_TIMEOUT_SECONDS", "1")
    slow = _job(tmp_path, "slow")
    release = threading.Event()
    ran: list[str] = []

    async def scenario() -> None:
        store = queue_mod.JobStore()
        worker = asyncio.create_task(
            queue_mod.worker_loop(store, _blocking_tool(release, ran), logging.getLogger("test"))
        )
        await store.submit(slow)
        try:
            await _wait_for(lambda: slow.status == "error")
        finally:
            release.set()
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker

    asyncio.run(scenario())

    assert slow.error is not None
    assert "time limit of 1 s" in slow.error


def test_a_timeout_the_tool_raises_itself_is_not_called_a_job_timeout(tmp_path):
    job = _job(tmp_path, "own")

    async def run_tool(_job: queue_mod.Job) -> dict[str, Any]:
        raise TimeoutError("tesseract took too long")

    asyncio.run(_run_jobs([job], run_tool, job_timeout_seconds=60))

    assert job.status == "error"
    assert job.error == "TimeoutError: tesseract took too long"


def test_stopping_the_worker_while_a_late_run_is_blocked_ends_the_worker(tmp_path):
    slow = _job(tmp_path, "slow")
    release = threading.Event()

    async def scenario() -> None:
        store = queue_mod.JobStore()
        worker = asyncio.create_task(
            queue_mod.worker_loop(
                store,
                _blocking_tool(release, []),
                logging.getLogger("test"),
                job_timeout_seconds=0.05,
            )
        )
        await store.submit(slow)
        try:
            await _wait_for(lambda: slow.status == "error")
            worker.cancel()  # the late run is still blocked: shutdown must not wait for it
            async with asyncio.timeout(2):
                with pytest.raises(asyncio.CancelledError):
                    await worker
        finally:
            release.set()

    asyncio.run(scenario())


@pytest.fixture
def pages_walked(monkeypatch) -> list[int]:
    """How many pages anything pulls out of pdfminer's page-tree walk."""
    from pdfminer.pdfpage import PDFPage

    original = PDFPage.create_pages
    pulled: list[int] = []

    def counting(cls, document):
        for page in original(document):
            pulled.append(1)
            yield page

    monkeypatch.setattr(PDFPage, "create_pages", classmethod(counting))
    return pulled


def test_the_text_pass_stops_walking_the_page_tree_at_the_cap(tmp_path, pages_walked):
    path = _pdf(tmp_path / "ten.pdf", [f"Page {n}" for n in range(1, 11)])

    pages = list(pdf_origin.iter_pdf_pages_text(path, 2))

    assert [number for number, _ in pages] == [1, 2]
    assert len(pages_walked) <= 3  # the walk may look one page ahead, never at all ten


def test_the_ocr_pass_stops_walking_the_page_tree_at_the_cap(tmp_path, monkeypatch, pages_walked):
    path = _pdf(tmp_path / "ten.pdf", [f"Page {n}" for n in range(1, 11)])
    fake_tesseract = types.ModuleType("pytesseract")
    fake_tesseract.image_to_string = lambda _img, **_kw: "text"  # type: ignore[attr-defined]
    fake_tesseract.pytesseract = types.SimpleNamespace()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pytesseract", fake_tesseract)
    monkeypatch.setattr(
        pdfplumber.page.Page,
        "to_image",
        lambda self, *a, **k: types.SimpleNamespace(original=object()),
    )

    result = pdf_origin.ocr_pdf_pages_if_needed(path, max_pages=2, max_pixels=0)

    assert result == [(1, "text"), (2, "text")]
    assert len(pages_walked) <= 3


@pytest.mark.parametrize("configured", ["", "/opt/own/tesseract"])
def test_a_scan_is_read_with_the_bundled_or_the_configured_tesseract(
    tmp_path, monkeypatch, configured
):
    program = tmp_path / "bundle" / "tesseract"
    program.parent.mkdir()
    program.write_bytes(b"")
    tessdata = program.parent / "tessdata"
    monkeypatch.setattr(
        tesseract,
        "current_bundle",
        lambda: types.SimpleNamespace(tesseract=program, tessdata_dir=tessdata),
    )
    monkeypatch.delenv("TESSDATA_PREFIX", raising=False)
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_TESSERACT_PATH", configured)
    fake_tesseract = types.ModuleType("pytesseract")
    fake_tesseract.pytesseract = types.SimpleNamespace()  # type: ignore[attr-defined]
    monkeypatch.setattr(
        tesseract.Tesseract, "languages", lambda self, _limit: frozenset({"eng", "nld", "osd"})
    )
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_JOB_TIMEOUT_SECONDS", "40")
    calls: list[tuple[str, str | None]] = []

    def read(_img: object, lang: str | None, timeout: float) -> str:
        assert lang == "eng+nld"
        assert timeout == 20  # two pages share the time of the job
        inner = fake_tesseract.pytesseract
        calls.append((inner.tesseract_cmd, inner.environ.get("TESSDATA_PREFIX")))
        return "Country of origin: Germany"

    fake_tesseract.image_to_string = read  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "pytesseract", fake_tesseract)
    monkeypatch.setattr(
        pdfplumber.page.Page,
        "to_image",
        lambda self, *a, **k: types.SimpleNamespace(original=object()),
    )

    result = pdf_origin.run_pdf_origin(_pdf(tmp_path / "scan.pdf", ["", ""]), use_ocr=True)

    assert result["payload"]["origin_countries"] == ["DE"]
    assert calls == [(configured, None) if configured else (str(program), str(tessdata))] * 2
    assert "TESSDATA_PREFIX" not in os.environ


@pytest.mark.parametrize(
    ("installed", "lang"),
    [
        ({"eng", "nld", "osd"}, "eng+nld"),
        ({"eng", "osd"}, "eng"),
        ({"nld"}, "nld"),
        ({"osd"}, None),
        (OSError("no program"), None),
    ],
)
def test_ocr_reads_the_installed_languages(monkeypatch, installed, lang):
    def languages(_self, _limit):
        if isinstance(installed, Exception):
            raise installed
        return frozenset(installed)

    monkeypatch.setattr(tesseract.Tesseract, "languages", languages)

    assert pdf_origin._ocr_language(tesseract.Tesseract("tesseract")) == lang
