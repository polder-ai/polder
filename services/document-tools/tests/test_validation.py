"""Validation and error-path tests."""

from __future__ import annotations


def test_too_large_file_returns_413(monkeypatch, make_pdf, service_token):
    from fastapi.testclient import TestClient

    import polder_document_tools.app as tools_app

    monkeypatch.setenv("POLDER_DOCUMENT_TOOLS_MAX_FILE_SIZE_MB", "1")
    too_large = b"%PDF-" + b"0" * (1024 * 1024)
    headers = {"Authorization": f"Bearer {service_token}"}
    with TestClient(tools_app.app, headers=headers) as client:
        response = client.post(
            "/extract",
            files={"file": ("d.pdf", too_large, "application/pdf")},
            data={"tool_id": "pdf-origin"},
        )
        assert response.status_code == 413
        small = client.post(
            "/extract",
            files={"file": ("d.pdf", make_pdf(["small"]), "application/pdf")},
            data={"tool_id": "pdf-origin"},
        )
        assert small.status_code == 200


def test_disallowed_mime_returns_415(client):
    response = client.post(
        "/extract",
        files={"file": ("d.txt", b"hello world", "text/plain")},
        data={"tool_id": "pdf-origin"},
    )
    assert response.status_code == 415


def test_magic_bytes_mismatch_returns_415(client):
    # Declared as PDF, but the bytes are not a PDF.
    response = client.post(
        "/extract",
        files={"file": ("d.pdf", b"not really a pdf", "application/pdf")},
        data={"tool_id": "pdf-origin"},
    )
    assert response.status_code == 415


def test_missing_tool_id_returns_422(client, make_pdf):
    response = client.post(
        "/extract",
        files={"file": ("d.pdf", make_pdf(["x"]), "application/pdf")},
    )
    assert response.status_code == 422


def test_unknown_tool_id_returns_404(client, make_pdf):
    response = client.post(
        "/extract",
        files={"file": ("d.pdf", make_pdf(["x"]), "application/pdf")},
        data={"tool_id": "nope-not-real"},
    )
    assert response.status_code == 404


def test_options_must_be_a_json_object(client, make_pdf):
    for options in ("{not json", "[1, 2]"):
        response = client.post(
            "/extract",
            files={"file": ("d.pdf", make_pdf(["x"]), "application/pdf")},
            data={"tool_id": "pdf-origin", "options": options},
        )
        assert response.status_code == 422, options


def test_unknown_job_returns_404(client):
    response = client.get("/jobs/does-not-exist")
    assert response.status_code == 404
