"""The question, the prompt and the retrieved text never reach the log, at any level (#252).

Every test captures the log at DEBUG and looks for the question's words and the text of a
retrieved chunk in every field of every record, the way ``services/fusion`` checks its own
logs. No model is loaded: the synthesizer is stubbed, the inference server is mocked with
pytest-httpx, and the TestClient's worker gets a stubbed query function.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pytest_httpx import HTTPXMock

from polder_agent_confluence.config import ResearchConfig, Settings, StorageConfig
from polder_agent_confluence.rag import synthesize as synthesize_mod
from polder_agent_confluence.rag.synthesize import _InferenceServerSynthesizer, synthesize
from polder_agent_confluence.server.app import create_app

QUESTION = "what is the severance package for employee zebra-4711"
CHUNK_TEXT = "Confidential: the reorganization plan names the quartermaster office."
INFERENCE_URL = "http://127.0.0.1:8005"


def _chunk() -> dict:
    return {
        "title": "Reorganization",
        "space_key": "HANDBOOK",
        "page_id": "12345",
        "url": "",
        "score": 0.9,
        "chunk": f"### Reorganization\n\n{CHUNK_TEXT}",
        "chunk_index": 0,
    }


def _capture_debug(caplog: pytest.LogCaptureFixture) -> None:
    """DEBUG on the root and on "confluence", which a logging setup elsewhere may have raised."""
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, logger="confluence")


def _assert_not_logged(caplog: pytest.LogCaptureFixture, *texts: str) -> None:
    assert caplog.records, "the code under test logged nothing; the check would be empty"
    for record in caplog.records:
        logged = " ".join(str(value) for value in vars(record).values())
        logged += " " + record.getMessage()
        for text in texts:
            assert text not in logged


class _FakeSynth:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def generate(self, prompt: str, max_new_tokens: int, cancel_criteria=None) -> str:
        self.prompts.append(prompt)
        return "An answer [1]."


def test_synthesize_logs_the_prompt_size_not_the_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    fake = _FakeSynth()
    monkeypatch.setattr(synthesize_mod, "_get_synthesizer", lambda cfg, root: fake)
    # A short prompt that opens with the private text, so even a cut-off copy would show it.
    monkeypatch.setattr(
        synthesize_mod, "_build_prompt", lambda query, chunks, *a: f"{query}\n{CHUNK_TEXT}"
    )
    _capture_debug(caplog)

    result = synthesize(QUESTION, [_chunk()], Settings(), project_root=tmp_path)

    assert result["answer"] == "An answer [1]."
    assert QUESTION in fake.prompts[0]
    assert CHUNK_TEXT in fake.prompts[0]
    assert any("Research prompt" in r.getMessage() for r in caplog.records)
    _assert_not_logged(caplog, QUESTION, CHUNK_TEXT)


def test_an_inference_error_logs_neither_the_reply_nor_the_prompt(
    httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
) -> None:
    # A server that quotes the request in its error reply, as some validation errors do.
    httpx_mock.add_response(
        method="POST",
        url=f"{INFERENCE_URL}/v1/completions",
        status_code=400,
        json={"error": {"message": f"invalid input: {QUESTION} {CHUNK_TEXT}"}},
    )
    synth = _InferenceServerSynthesizer(ResearchConfig(qa_inference_url=INFERENCE_URL))
    _capture_debug(caplog)

    assert synth.generate(f"{CHUNK_TEXT}\n\n{QUESTION}", max_new_tokens=16) == ""

    failed = [r for r in caplog.records if "InferenceServer call failed" in r.getMessage()]
    assert len(failed) == 1
    assert "InferenceError" in failed[0].getMessage()
    assert "400" in failed[0].getMessage()
    _assert_not_logged(caplog, QUESTION, CHUNK_TEXT)


def test_an_ask_job_logs_the_question_size_not_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("polder_agent_confluence.server.app._preload_models", lambda s: None)
    monkeypatch.setattr(
        "polder_agent_confluence.server.app._run_query",
        lambda question, settings, root: {"answer": "An answer.", "sources": []},
    )
    settings = Settings()
    settings.storage = StorageConfig(database_path="confluence.db")
    _capture_debug(caplog)

    with TestClient(create_app(settings, project_root=tmp_path)) as client:
        job_id = client.post("/ask", json={"question": QUESTION}).json()["job_id"]
        deadline = time.monotonic() + 10
        while client.get(f"/job/{job_id}").json().get("status") != "done":
            assert time.monotonic() < deadline, "the job did not finish"
            time.sleep(0.02)

    start = [r for r in caplog.records if r.getMessage().startswith("JOB start")]
    assert len(start) == 1
    assert f"question={len(QUESTION)} chars" in start[0].getMessage()
    _assert_not_logged(caplog, QUESTION)
