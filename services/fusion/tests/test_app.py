"""Tests for ``polder_fusion.app``: /healthz and /synthesize with a stubbed inference server."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import polder_fusion.app as fusion_app
from polder_fusion import queue as queue_mod


@pytest.fixture
def client_without_model(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> Iterator[TestClient]:
    """A ``TestClient`` whose inference server fails its health probe at startup."""
    with make_client(stub_cls(healthy=False)) as client:
        yield client


@pytest.fixture
def client_when_client_init_fails(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """A ``TestClient`` where constructing the inference client itself raises."""

    def _raise(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("Inference server not reachable at http://127.0.0.1:9")

    monkeypatch.setattr(fusion_app.llm_mod, "load_client", _raise)
    queue_mod.reset_for_tests()
    with TestClient(fusion_app.app) as client:
        yield client


def _payload(snippet_ids: list[str]) -> dict[str, Any]:
    return {
        "question": "What is the policy?",
        "snippets": [
            {
                "id": sid,
                "source": "wiki",
                "title": "t",
                "url": "https://example.invalid/x",
                "score": 0.5,
                "text": "The policy states that ...",
                "metadata": {},
            }
            for sid in snippet_ids
        ],
    }


def test_healthz_reports_model_loaded(client_with_model: TestClient) -> None:
    resp = client_with_model.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["modelLoaded"] is True


def test_healthz_reports_sampling_settings(
    client_with_model: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/healthz carries the service's own seed and temperature (#448)."""
    settings = fusion_app.state.settings
    assert settings is not None
    monkeypatch.setattr(settings, "seed", 42)
    monkeypatch.setattr(settings, "temperature", 0.3)
    body = client_with_model.get("/healthz").json()
    assert body["seed"] == 42
    assert body["temperature"] == 0.3


def test_healthz_reports_no_seed_when_unset(client_with_model: TestClient) -> None:
    body = client_with_model.get("/healthz").json()
    assert body["seed"] is None
    assert isinstance(body["temperature"], float)


def test_healthz_reports_degraded_without_model(client_without_model: TestClient) -> None:
    resp = client_without_model.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["modelLoaded"] is False


def test_healthz_reports_degraded_when_client_init_fails(
    client_when_client_init_fails: TestClient,
) -> None:
    resp = client_when_client_init_fails.get("/healthz")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "degraded"
    assert body["modelLoaded"] is False


def test_synthesize_happy_path_returns_validated_citations(
    client_with_model: TestClient,
) -> None:
    resp = client_with_model.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    body = resp.json()
    assert "According to [wiki-1]" in body["answer"]
    assert body["citations"] == [{"snippetId": "wiki-1", "positions": [13]}]
    assert body.get("invalidCitations") in (None, [])


def test_synthesize_strips_hallucinated_citation(
    monkeypatch: pytest.MonkeyPatch,
    client_with_model: TestClient,
) -> None:
    # Patch both transports so the test holds whatever fusion.inference_mode says.
    async def _bad_generate(*_a: Any, **_k: Any) -> str:
        return "According to [issues-99] and [wiki-1] this is the case."

    monkeypatch.setattr(fusion_app.llm_mod, "generate", _bad_generate)
    monkeypatch.setattr(fusion_app.llm_mod, "generate_chat", _bad_generate)

    resp = client_with_model.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    body = resp.json()
    assert "[issues-99]" not in body["answer"]
    assert "[wiki-1]" in body["answer"]
    assert body["invalidCitations"] == ["issues-99"]


def test_synthesize_reports_citations_of_any_agent(
    monkeypatch: pytest.MonkeyPatch,
    client_with_model: TestClient,
) -> None:
    """Agent ids are not hardcoded: a new agent's snippet ids validate like any other."""

    async def _answer(*_a: Any, **_k: Any) -> str:
        return "See [mail-archive-4-2] and [tickets-ABC-12-0], not [tickets-ABC-99-0]."

    monkeypatch.setattr(fusion_app.llm_mod, "generate_chat", _answer)
    payload = _payload(["mail-archive-4-2", "tickets-ABC-12-0"])
    payload["snippets"][0]["source"] = "mail-archive"
    payload["snippets"][1]["source"] = "tickets"

    resp = client_with_model.post("/synthesize", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert [c["snippetId"] for c in body["citations"]] == ["mail-archive-4-2", "tickets-ABC-12-0"]
    assert body["invalidCitations"] == ["tickets-ABC-99-0"]
    assert "[tickets-ABC-99-0]" not in body["answer"]


def test_synthesize_rejects_a_source_that_is_not_an_agent_id(
    client_with_model: TestClient,
) -> None:
    payload = _payload(["wiki-1"])
    payload["snippets"][0]["source"] = "Wiki Pages"
    resp = client_with_model.post("/synthesize", json=payload)
    assert resp.status_code == 422


def test_synthesize_503_when_inference_unreachable(client_without_model: TestClient) -> None:
    resp = client_without_model.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 503
    assert "not reachable" in resp.json()["detail"].lower()


def test_synthesize_503_when_client_init_fails(
    client_when_client_init_fails: TestClient,
) -> None:
    resp = client_when_client_init_fails.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 503


def test_synthesize_validation_error_on_missing_question(
    client_with_model: TestClient,
) -> None:
    bad: dict[str, Any] = {"snippets": []}
    resp = client_with_model.post("/synthesize", json=bad)
    assert resp.status_code == 422


def test_lazy_reprobe_recovers_after_startup(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    """A server that comes up after the startup budget is picked up by the next request."""
    stub = stub_cls(healthy=False)
    with make_client(stub) as client:
        assert client.get("/healthz").json()["modelLoaded"] is False
        stub._healthy = True
        resp = client.post("/synthesize", json=_payload(["wiki-1"]))
        assert resp.status_code == 200
        assert client.get("/healthz").json()["modelLoaded"] is True


def test_healthz_follows_the_inference_server(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    """No question is needed to see that the server came up late, stopped, or came back."""
    stub = stub_cls(healthy=False)
    with make_client(stub) as client:
        for healthy in (False, True, False, True):
            stub._healthy = healthy
            body = client.get("/healthz").json()
            assert (body["modelLoaded"], body["status"]) == (
                healthy,
                "ok" if healthy else "degraded",
            )
        assert stub.calls == []


@pytest.mark.parametrize("known", [True, False])
def test_healthz_does_not_wait_for_a_server_that_hangs(
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    monkeypatch: pytest.MonkeyPatch,
    known: bool,
) -> None:
    """The answer is "not loaded" within the limit, and a client made for the probe is closed."""
    monkeypatch.setattr(fusion_app, "_HEALTH_TIMEOUT_S", 0.05)
    closed: list[bool] = []

    async def _hang() -> bool:
        await asyncio.sleep(30)
        return True

    async def _aclose() -> None:
        closed.append(True)

    stub = stub_cls(healthy=known)
    with make_client(stub) as client:
        monkeypatch.setattr(stub, "health", _hang)
        monkeypatch.setattr(stub, "aclose", _aclose)
        assert client.get("/healthz").json()["modelLoaded"] is False
        assert closed == ([] if known else [True])


def test_healthz_does_not_ask_a_server_that_writes_an_answer(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    """A server that does one thing at a time does not answer then, but its model is loaded."""
    stub = stub_cls()

    async def scenario() -> tuple[bool, bool]:
        async with fusion_app.queue_mod.get_gate().slot(1):
            during = (await fusion_app.healthz()).modelLoaded
        return during, (await fusion_app.healthz()).modelLoaded

    with make_client(stub):
        stub._healthy = False
        assert asyncio.run(scenario()) == (True, False)


# --- fusion.inference_mode ----------------------------------------------------------------
#
# A raw /v1/completions prompt (ending in "<answer>", no chat template) costs citations with
# instruct models and yields empty answers with reasoning models; "chat" is the default and
# "completion" the fallback.


def test_synthesize_uses_the_chat_endpoint_by_default(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    stub = stub_cls()
    with make_client(stub) as client:
        resp = client.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    assert stub.calls == ["chat_completion"]
    assert resp.json()["citations"] == [{"snippetId": "wiki-1", "positions": [13]}]


def test_synthesize_completion_mode_is_the_fallback(
    make_client: Callable[..., TestClient], stub_cls: type[Any]
) -> None:
    stub = stub_cls()
    with make_client(stub, inference_mode="completion") as client:
        resp = client.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    assert stub.calls == ["completion"]


def test_synthesize_sends_system_and_user_messages(
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
) -> None:
    """The chat transport gets the prompt split in two, snippets in the user turn."""
    seen: list[list[dict[str, str]]] = []

    async def _capture(_client: Any, messages: list[dict[str, str]], **_k: Any) -> str:
        seen.append(messages)
        return "According to [wiki-1] this holds."

    monkeypatch.setattr(fusion_app.llm_mod, "generate_chat", _capture)
    with make_client(stub_cls(), inference_mode="chat") as client:
        resp = client.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 200
    (messages,) = seen
    assert [m["role"] for m in messages] == ["system", "user"]
    assert '<snippet id="wiki-1"' in messages[1]["content"]
    assert "What is the policy?" in messages[1]["content"]
    assert "<answer>" not in messages[1]["content"]


@pytest.mark.parametrize(
    ("language", "marker"),
    [("en", "You are Berta"), ("nl", "Je bent Berta")],
)
def test_synthesize_uses_the_configured_language(
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    language: str,
    marker: str,
) -> None:
    seen: list[list[dict[str, str]]] = []

    async def _capture(_client: Any, messages: list[dict[str, str]], **_k: Any) -> str:
        seen.append(messages)
        return "According to [wiki-1] this holds."

    monkeypatch.setattr(fusion_app.llm_mod, "generate_chat", _capture)
    with make_client(stub_cls(), language=language) as client:
        assert client.post("/synthesize", json=_payload(["wiki-1"])).status_code == 200
    assert seen[0][0]["content"].startswith(marker)


@pytest.mark.parametrize("mode", ["chat", "completion"])
def test_synthesize_503_when_inference_dies_after_startup(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str
) -> None:
    """Not an empty 200: the gateway would store that as the assistant's answer. Same 503 as
    a server that was unreachable at startup."""
    stub = stub_cls(error=httpx.ConnectError("connection refused"))
    with make_client(stub, inference_mode=mode) as client:
        resp = client.post("/synthesize", json=_payload(["wiki-1"]))
    assert resp.status_code == 503
    assert "not reachable" in resp.json()["detail"].lower()


@pytest.mark.parametrize(
    ("mode", "endpoint"),
    [
        ("chat", "/synthesize"),
        ("chat", "/synthesize/stream"),
        ("completion", "/synthesize"),
        ("completion", "/synthesize/stream"),
    ],
)
def test_configured_temperature_and_seed_reach_the_inference_client(
    make_client: Callable[..., TestClient], stub_cls: type[Any], mode: str, endpoint: str
) -> None:
    stub = stub_cls()
    with make_client(stub, inference_mode=mode, temperature="0.3", seed="42") as client:
        assert client.post(endpoint, json=_payload(["wiki-1"])).status_code == 200
    (kwargs,) = stub.call_kwargs
    assert kwargs["temperature"] == 0.3
    assert kwargs["seed"] == 42


@pytest.mark.parametrize("endpoint", ["/synthesize", "/synthesize/stream"])
def test_default_temperature_is_low_and_no_seed_is_sent(
    make_client: Callable[..., TestClient], stub_cls: type[Any], endpoint: str
) -> None:
    stub = stub_cls()
    with make_client(stub) as client:
        assert client.post(endpoint, json=_payload(["wiki-1"])).status_code == 200
    (kwargs,) = stub.call_kwargs
    assert kwargs["temperature"] == 0.1
    assert kwargs["seed"] is None


def test_many_snippets_share_the_context_budget_in_the_rendered_prompt(
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
) -> None:
    """#318: 13 snippets of 3000 words each reach the model within contextBudgetTokens.

    Without an excerpt floor (#381 turned off with 1), so all 13 share the budget.
    """
    seen: list[list[dict[str, str]]] = []

    async def _capture(_client: Any, messages: list[dict[str, str]], **_k: Any) -> str:
        seen.append(messages)
        return "According to [wiki-1] this holds."

    payload = _payload([f"wiki-{i}" for i in range(1, 14)])
    for snippet in payload["snippets"]:
        snippet["text"] = " ".join(["word"] * 3000)
    payload["threadSummary"] = "Q: earlier\nA: " + "x" * 3000
    monkeypatch.setattr(fusion_app.llm_mod, "generate_chat", _capture)
    with make_client(
        stub_cls(),
        inference_mode="chat",
        context_budget_tokens="5000",
        min_token_budget_per_source="1",
    ) as client:
        assert client.post("/synthesize", json=payload).status_code == 200
    user = seen[0][1]["content"]
    assert user.count("<snippet id=") == 13
    # Conservative bound: 3 characters per token, the question and the summary already taken.
    assert len(user) <= 5000 * 3 + 13 * 120


def test_a_long_previous_answer_cannot_starve_the_snippets(
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
) -> None:
    seen: list[list[dict[str, str]]] = []

    async def _capture(_client: Any, messages: list[dict[str, str]], **_k: Any) -> str:
        seen.append(messages)
        return "According to [wiki-1] this holds."

    payload = _payload([f"wiki-{i}" for i in range(1, 6)])
    for snippet in payload["snippets"]:
        snippet["text"] = " ".join(["word"] * 3000)
    payload["threadSummary"] = "A: " + "x" * 60_000  # far larger than the whole budget
    monkeypatch.setattr(fusion_app.llm_mod, "generate_chat", _capture)
    with make_client(stub_cls(), inference_mode="chat", context_budget_tokens="5000") as client:
        assert client.post("/synthesize", json=payload).status_code == 200
    user = seen[0][1]["content"]
    # Half of 5000 tokens shared by 5 snippets: about 500 tokens (1500 characters) each, not 3.
    assert user.count("word") >= 5 * 250


@pytest.mark.parametrize("thread_summary", [None, "Previous question: Q?\nPrevious answer: A."])
def test_the_previous_answer_rule_follows_the_request(
    monkeypatch: pytest.MonkeyPatch,
    make_client: Callable[..., TestClient],
    stub_cls: type[Any],
    thread_summary: str | None,
) -> None:
    """#446: the system prompt has the rule on <previous_answer> only when the request sends one."""
    seen: list[list[dict[str, str]]] = []

    async def _capture(_client: Any, messages: list[dict[str, str]], **_k: Any) -> str:
        seen.append(messages)
        return "According to [wiki-1] this holds."

    payload = _payload(["wiki-1"])
    if thread_summary is not None:
        payload["threadSummary"] = thread_summary
    monkeypatch.setattr(fusion_app.llm_mod, "generate_chat", _capture)
    with make_client(stub_cls(), inference_mode="chat") as client:
        assert client.post("/synthesize", json=payload).status_code == 200
    system, user = seen[0]
    assert ("<previous_answer>" in system["content"]) is (thread_summary is not None)
    assert ("<previous_answer>" in user["content"]) is (thread_summary is not None)
