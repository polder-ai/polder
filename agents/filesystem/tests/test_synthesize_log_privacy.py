"""The question, the prompt and the retrieved text never reach the log, at any level (#252).

The inference server is mocked with pytest-httpx; it quotes the request in its error reply, as
some validation errors do. The log is captured at DEBUG and every field of every record is
searched, the way ``services/fusion`` checks its own logs.
"""

from __future__ import annotations

import logging

import pytest
from pytest_httpx import HTTPXMock

from polder_agent_filesystem.config import ResearchConfig, Settings
from polder_agent_filesystem.rag.synthesize import synthesize

QUESTION = "what is the severance package for employee zebra-4711"
CHUNK_TEXT = "Confidential: the reorganization plan names the quartermaster office."
INFERENCE_URL = "http://127.0.0.1:8005"


def test_an_inference_error_logs_neither_the_reply_nor_the_prompt(
    httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    httpx_mock.add_response(
        method="POST",
        url=f"{INFERENCE_URL}/v1/chat/completions",
        status_code=400,
        json={"error": {"message": f"invalid input: {QUESTION} {CHUNK_TEXT}"}},
    )
    settings = Settings()
    settings.research = ResearchConfig(qa_inference_url=INFERENCE_URL)
    hits = [{"title": "Reorganization", "domain": "hr", "path": "", "chunk": CHUNK_TEXT}]
    caplog.set_level(logging.DEBUG)

    result = synthesize(QUESTION, hits, settings)

    assert result["sources"][0]["title"] == "Reorganization"
    failed = [r for r in caplog.records if "Inference server error" in r.getMessage()]
    assert len(failed) == 1
    assert "InferenceError" in failed[0].getMessage()
    assert "400" in failed[0].getMessage()
    for record in caplog.records:
        logged = " ".join(str(value) for value in vars(record).values()) + record.getMessage()
        assert QUESTION not in logged
        assert CHUNK_TEXT not in logged
