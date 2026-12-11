"""Unit tests for the shared inference_client.

These tests exercise the parsing helpers and the client's own error-mapping
logic. HTTP is served by ``httpx.MockTransport``, so they never touch the
network. Integration testing against a running llama.cpp-server is out of
scope here.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from polder_sdk.inference_client import (
    AsyncInferenceClient,
    InferenceClient,
    InferenceError,
    _chat_message_text,
    _completion_payload,
    _completion_text,
    _delta_text,
    _parse_sse_line,
    _payload,
)


def test_payload_includes_messages_and_caps() -> None:
    body = _payload(
        [{"role": "user", "content": "hi"}],
        max_tokens=512,
        temperature=0.3,
        stop=["</answer>"],
        stream=True,
    )
    assert body["messages"] == [{"role": "user", "content": "hi"}]
    assert body["max_tokens"] == 512
    assert body["temperature"] == 0.3
    assert body["stop"] == ["</answer>"]
    assert body["stream"] is True


def test_payload_omits_stop_when_none() -> None:
    body = _payload([], max_tokens=1, temperature=0.0, stop=None, stream=False)
    assert "stop" not in body


def test_payload_sends_seed_only_when_set() -> None:
    common: dict[str, Any] = {"max_tokens": 1, "temperature": 0.0, "stop": None, "stream": False}
    assert "seed" not in _payload([], **common)
    assert "seed" not in _completion_payload("p", **common)
    assert _payload([], seed=0, **common)["seed"] == 0
    assert _completion_payload("p", seed=7, **common)["seed"] == 7


def test_parse_sse_line_data_done() -> None:
    assert _parse_sse_line("data: [DONE]") is None


def test_parse_sse_line_keepalive() -> None:
    assert _parse_sse_line("") is None
    assert _parse_sse_line(":heartbeat") is None


def test_parse_sse_line_invalid_json() -> None:
    assert _parse_sse_line("data: {not-json") is None


def test_parse_sse_line_valid_chunk() -> None:
    line = 'data: {"choices":[{"delta":{"content":"hello"}}]}'
    chunk = _parse_sse_line(line)
    assert chunk is not None
    assert _delta_text(chunk) == "hello"


def test_delta_text_returns_none_when_no_choices() -> None:
    assert _delta_text({"choices": []}) is None
    assert _delta_text({}) is None


def test_delta_text_returns_none_when_no_content() -> None:
    chunk = {"choices": [{"delta": {"role": "assistant"}}]}
    assert _delta_text(chunk) is None


def test_inference_error_carries_status() -> None:
    err = InferenceError("upstream said no", status=502)
    assert err.status == 502
    with pytest.raises(InferenceError):
        raise err


def test_completion_payload_contains_prompt_and_caps() -> None:
    body = _completion_payload(
        "<system>...</system>\n<question>?",
        max_tokens=512,
        temperature=0.2,
        stop=["</answer>"],
        stream=True,
    )
    assert body["prompt"].startswith("<system>")
    assert body["max_tokens"] == 512
    assert body["temperature"] == 0.2
    assert body["stop"] == ["</answer>"]
    assert body["stream"] is True


def test_completion_payload_omits_stop_when_none() -> None:
    body = _completion_payload("p", max_tokens=1, temperature=0.0, stop=None, stream=False)
    assert "stop" not in body


def test_completion_text_extracts_from_choices_text_field() -> None:
    chunk = {"choices": [{"text": "hello"}]}
    assert _completion_text(chunk) == "hello"


def test_completion_text_returns_none_on_empty_or_wrong_shape() -> None:
    assert _completion_text({}) is None
    assert _completion_text({"choices": []}) is None
    assert _completion_text({"choices": [{}]}) is None
    # Chat-format chunk should not be picked up by the completion extractor:
    assert _completion_text({"choices": [{"delta": {"content": "x"}}]}) is None


def test_chat_message_text_extracts_the_assistant_content() -> None:
    data = {"choices": [{"message": {"role": "assistant", "content": "According to [conf-1] ..."}}]}
    assert _chat_message_text(data) == "According to [conf-1] ..."


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"choices": []},
        {"choices": {"0": {}}},
        {"choices": ["text"]},
        {"choices": [{"message": "text"}]},
        {"choices": [{"message": {"content": None}}]},
        ["not", "an", "object"],
    ],
)
def test_chat_message_text_raises_inference_error_on_any_other_shape(data: object) -> None:
    """Callers map InferenceError to an empty answer; an AttributeError from
    an odd reply would escape as an HTTP 500."""
    with pytest.raises(InferenceError):
        _chat_message_text(data)


def test_payloads_request_prefill_progress_only_when_asked() -> None:
    """Off by default: callers that do not ask for progress send the same body
    as before."""
    for build in (
        lambda **kw: _payload([], **kw),
        lambda **kw: _completion_payload("p", **kw),
    ):
        common = dict(max_tokens=1, temperature=0.0, stop=None, stream=True)
        assert "return_progress" not in build(**common)
        assert build(**common, return_progress=True)["return_progress"] is True


# SSE frames in the shape llama-server emits with ``return_progress``: one
# ``prompt_progress`` chunk per processed prompt batch, with no text, then
# the generated tokens.
_PROGRESS = {"total": 4826, "cache": 0, "processed": 2048, "time_ms": 41000}
_CHAT_FRAMES = [
    {
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": None}}],
        "prompt_progress": _PROGRESS,
    },
    {"choices": [{"index": 0, "delta": {"content": "According"}}]},
    {"choices": [{"index": 0, "delta": {"content": " [conf-1]"}}]},
]
_COMPLETION_FRAMES = [
    {"choices": [{"index": 0, "text": ""}], "prompt_progress": _PROGRESS},
    {"choices": [{"index": 0, "text": "According"}]},
    {"choices": [{"index": 0, "text": " [conf-1]"}]},
]


def _sse_handler(frames: list[dict], seen: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        body = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})

    return handler


@pytest.mark.parametrize("endpoint", ["chat", "completion"])
def test_sync_stream_skips_progress_chunks(endpoint: str) -> None:
    seen: list[dict] = []
    frames = _CHAT_FRAMES if endpoint == "chat" else _COMPLETION_FRAMES
    http = httpx.Client(transport=httpx.MockTransport(_sse_handler(frames, seen)))
    client = InferenceClient("http://inference.example.test", client=http)
    if endpoint == "chat":
        stream = client.chat_completion_stream(
            [{"role": "user", "content": "q"}], return_progress=True
        )
    else:
        stream = client.completion_stream("q", return_progress=True)
    assert list(stream) == ["According", " [conf-1]"]
    assert seen[0]["return_progress"] is True


@pytest.mark.parametrize("endpoint", ["chat", "completion"])
def test_async_stream_skips_progress_chunks(endpoint: str) -> None:
    seen: list[dict] = []
    frames = _CHAT_FRAMES if endpoint == "chat" else _COMPLETION_FRAMES

    async def collect() -> list[str]:
        http = httpx.AsyncClient(transport=httpx.MockTransport(_sse_handler(frames, seen)))
        client = AsyncInferenceClient("http://inference.example.test", client=http)
        if endpoint == "chat":
            stream = client.chat_completion_stream(
                [{"role": "user", "content": "q"}],
                return_progress=True,
            )
        else:
            stream = client.completion_stream("q", return_progress=True)
        out = [token async for token in stream]
        await http.aclose()
        return out

    assert asyncio.run(collect()) == ["According", " [conf-1]"]
    assert seen[0]["return_progress"] is True


def _capture_bodies() -> tuple[list[dict[str, object]], httpx.MockTransport]:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    return bodies, httpx.MockTransport(handler)


def test_model_name_is_sent_when_configured() -> None:
    bodies, transport = _capture_bodies()
    client = InferenceClient(
        "http://127.0.0.1:8005", client=httpx.Client(transport=transport), model="local-7b"
    )
    client.chat_completion([{"role": "user", "content": "hi"}])
    assert bodies[0]["model"] == "local-7b"


@pytest.mark.parametrize("model", [None, ""])
def test_model_name_is_omitted_by_default(model: str | None) -> None:
    bodies, transport = _capture_bodies()
    client = InferenceClient(
        "http://127.0.0.1:8005", client=httpx.Client(transport=transport), model=model
    )
    client.chat_completion([{"role": "user", "content": "hi"}])
    assert "model" not in bodies[0]


def test_async_client_sends_model_name() -> None:
    bodies, transport = _capture_bodies()

    async def run() -> None:
        client = AsyncInferenceClient(
            "http://127.0.0.1:8005", client=httpx.AsyncClient(transport=transport), model="m"
        )
        await client.chat_completion([{"role": "user", "content": "hi"}])

    asyncio.run(run())
    assert bodies[0]["model"] == "m"


def test_client_sends_seed_only_when_set() -> None:
    bodies, transport = _capture_bodies()
    client = InferenceClient("http://127.0.0.1:8005", client=httpx.Client(transport=transport))
    client.chat_completion([{"role": "user", "content": "hi"}])
    client.chat_completion([{"role": "user", "content": "hi"}], seed=3)
    assert "seed" not in bodies[0]
    assert bodies[1]["seed"] == 3


def test_async_client_sends_seed_and_temperature() -> None:
    bodies, transport = _capture_bodies()

    async def run() -> None:
        client = AsyncInferenceClient(
            "http://127.0.0.1:8005", client=httpx.AsyncClient(transport=transport)
        )
        await client.chat_completion([{"role": "user", "content": "hi"}], temperature=0.1, seed=9)

    asyncio.run(run())
    assert bodies[0]["seed"] == 9
    assert bodies[0]["temperature"] == 0.1


_SECRET_REPLY = '{"error":{"message":"cannot parse: the confidential question about ACME"}}'


def _error_transport() -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(400, text=_SECRET_REPLY))


def _sync_failure(call: str) -> InferenceError:
    client = InferenceClient(
        "http://inference.example.test", client=httpx.Client(transport=_error_transport())
    )
    messages = [{"role": "user", "content": "q"}]

    def run() -> None:
        if call == "chat":
            client.chat_completion(messages)
        elif call == "chat_stream":
            list(client.chat_completion_stream(messages))
        elif call == "completion":
            client.completion("q")
        else:
            list(client.completion_stream("q"))

    with pytest.raises(InferenceError) as excinfo:
        run()
    return excinfo.value


def _async_failure(call: str) -> InferenceError:
    async def run() -> None:
        client = AsyncInferenceClient(
            "http://inference.example.test",
            client=httpx.AsyncClient(transport=_error_transport()),
        )
        messages = [{"role": "user", "content": "q"}]
        if call == "chat":
            await client.chat_completion(messages)
        elif call == "chat_stream":
            [t async for t in client.chat_completion_stream(messages)]
        elif call == "completion":
            await client.completion("q")
        else:
            [t async for t in client.completion_stream("q")]

    with pytest.raises(InferenceError) as excinfo:
        asyncio.run(run())
    return excinfo.value


@pytest.mark.parametrize("call", ["chat", "chat_stream", "completion", "completion_stream"])
@pytest.mark.parametrize("failure", [_sync_failure, _async_failure], ids=["sync", "async"])
def test_the_servers_error_reply_stays_out_of_the_message(call: str, failure: Any) -> None:
    """The reply can quote the prompt: str() and repr() end up in logs and tracebacks."""
    err = failure(call)
    assert err.status == 400
    assert err.body == _SECRET_REPLY
    assert "confidential" not in str(err)
    assert "confidential" not in repr(err)
    assert "confidential" not in "".join(str(a) for a in err.args)
