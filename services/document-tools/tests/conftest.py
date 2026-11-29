"""Test fixtures. PDFs are synthesized at runtime, so no real documents are ever needed."""

from __future__ import annotations

import io
import os
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

import polder_document_tools.app as tools_app

PdfBuilder = Callable[[Iterable[str]], bytes]
PdfRunner = Callable[..., dict[str, Any]]

# The service's bearer token in the tests (#120): obviously fake, in the token format.
SERVICE_TOKEN = "test-only-document-tools-token"

# Every bundled tool, as the JSON list the environment variable takes.
ENABLED_IN_TESTS = '["pdf-info", "pdf-origin"]'


def build_pdf(lines: Iterable[str]) -> bytes:
    """Create a PDF whose text content is the given lines."""
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    y = 800
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
        if y < 50:
            c.showPage()
            y = 800
    c.showPage()
    c.save()
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _isolated_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Run every test without a platform config file and with uploads under ``tmp_path``."""
    monkeypatch.delenv("POLDER_CONFIG", raising=False)
    # A data directory would put <data>/config/polder.yaml first in the lookup.
    monkeypatch.delenv("POLDER_DATA_DIR", raising=False)
    monkeypatch.setenv("POLDER_ROOT", str(tmp_path))
    for name in [key for key in os.environ if key.startswith("POLDER_DOCUMENT_TOOLS_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_UPLOAD_DIR", str(tmp_path / "uploads"))
    # pdf-origin is off by default; most tests drive it, so the suite enables both bundled tools.
    # Tests of the default delete this variable.
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_ENABLED_TOOLS", ENABLED_IN_TESTS)
    # Every route but /healthz needs the per-run token: the app reads it at startup.
    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_TOKEN", SERVICE_TOKEN)


@pytest.fixture
def service_token() -> str:
    """The token the test app is started with."""
    return SERVICE_TOKEN


@pytest.fixture
def make_pdf() -> PdfBuilder:
    return build_pdf


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(
        tools_app.app, headers={"Authorization": f"Bearer {SERVICE_TOKEN}"}
    ) as test_client:
        yield test_client


@pytest.fixture
def run_pdf(client: TestClient) -> PdfRunner:
    """Upload a synthesized PDF to a tool, wait for the job, and return its final status."""

    def _run(
        lines: Iterable[str], tool_id: str = "pdf-origin", timeout: float = 15.0
    ) -> dict[str, Any]:
        response = client.post(
            "/extract",
            files={"file": ("doc.pdf", build_pdf(lines), "application/pdf")},
            data={"tool_id": tool_id},
        )
        assert response.status_code == 200, response.text
        job_id = response.json()["jobId"]

        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status = client.get(f"/jobs/{job_id}")
            assert status.status_code == 200
            body: dict[str, Any] = status.json()
            if body["status"] in ("done", "error"):
                return body
            time.sleep(0.02)
        raise AssertionError(f"job did not finish within {timeout}s")

    return _run
