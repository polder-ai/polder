"""Places at the model, the queue, deadlines and disconnects of the endpoints (#300, #529).

The gate itself is tested in ``test_queue.py``. Most tests here call the app in process, so
several requests share one event loop; a client that leaves needs a real server on loopback,
because that behavior rests on uvicorn and Starlette together.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import socket
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

import polder_fusion.app as fusion_app
from polder_fusion import queue as queue_mod
from polder_fusion.config import FusionSettings
from polder_fusion.schema import FusionRequest

ENDPOINTS = ("/synthesize", "/synthesize/stream")
BUSY_MESSAGE = "The answer model is busy with other questions."


def _payload(question: str = "What is the policy?", **extra: Any) -> dict[str, Any]:
    snippet = {
        "id": "wiki-1",
        "source": "wiki",
        "title": "t",
        "url": "https://example.invalid/x",
        "score": 0.5,
        "text": "The policy states that ...",
        "metadata": {},
    }
    return {"question": question, "snippets": [snippet], **extra}


def _events(body: str) -> list[dict[str, Any]]:
    return [json.loads(line[6:]) for line in body.splitlines() if line.startswith("data: ")]


class GatedModel:
    """An inference client whose answers last until ``release`` is set.

    ``running`` and ``peak`` count the calls at the same time, ``questions`` the ones that reached
    the model, and ``ended`` whether the place was still held when a call ended.
    """

    def __init__(self, *, first_token: bool = False, hold: bool = True) -> None:
        self.release = threading.Event()
        if not hold:
            self.release.set()
        self._first_token = first_token
        self.running = 0
        self.peak = 0
        self.questions: list[str] = []
        self.ended: list[bool] = []

    async def health(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    @contextlib.contextmanager
    def _call(self, messages: list[dict[str, str]]) -> Iterator[None]:
        self.running += 1
        self.peak = max(self.peak, self.running)
        self.questions.append(messages[-1]["content"])
        try:
            yield
        finally:
            self.running -= 1
            self.ended.append(queue_mod.get_gate().locked())

    async def _until_released(self) -> None:
        while not self.release.is_set():
            await asyncio.sleep(0.005)

    async def chat_completion(self, messages: list[dict[str, str]], **_kwargs: Any) -> str:
        with self._call(messages):
            await asyncio.sleep(0.01)
            await self._until_released()
            return "The policy [wiki-1]."

    async def chat_completion_stream(
        self, messages: list[dict[str, str]], **_kwargs: Any
    ) -> AsyncIterator[str]:
        with self._call(messages):
            await asyncio.sleep(0.01)
            if self._first_token:
                yield "The policy "
            await self._until_released()
            yield "[wiki-1]."


def _run(scenario: Callable[[httpx.AsyncClient], Awaitable[None]]) -> None:
    """Run ``scenario`` with a client of the started app, all in one event loop."""

    async def run() -> None:
        async with (
            fusion_app.lifespan(fusion_app.app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=fusion_app.app), base_url="http://127.0.0.1"
            ) as client,
        ):
            await scenario(client)

    asyncio.run(asyncio.wait_for(run(), 20))


async def _until(condition: Callable[[], bool], what: str) -> None:
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0.005)
    pytest.fail(f"timed out waiting for {what}")


def _assert_busy_429(res: httpx.Response) -> None:
    assert res.status_code == 429
    assert res.headers["retry-after"] == "30"
    assert res.json() == {"detail": {"code": "busy", "message": BUSY_MESSAGE, "retryAfterS": 30}}


# --- how many answers at once ----------------------------------------------------------------


@pytest.mark.parametrize(("setting", "expected"), [(None, 1), ("2", 2)])
@pytest.mark.parametrize("path", ENDPOINTS)
def test_as_many_answers_at_once_as_the_setting_allows(
    make_client: Callable[..., TestClient], path: str, setting: str | None, expected: int
) -> None:
    """Default: one answer at a time, as before #529. All requests get their answer."""
    model = GatedModel()
    make_client(model, **({} if setting is None else {"max_concurrent_answers": setting}))

    async def scenario(client: httpx.AsyncClient) -> None:
        posts = [asyncio.create_task(client.post(path, json=_payload())) for _ in range(4)]
        gate = queue_mod.get_gate()
        await _until(lambda: gate.waiting == 4 - expected, "the queue")
        await _until(lambda: model.running == expected, "the model calls")
        model.release.set()
        responses = await asyncio.gather(*posts)
        assert [r.status_code for r in responses] == [200] * 4
        assert all("[wiki-1]" in r.text for r in responses)
        assert (gate.locked(), gate.waiting) == (False, 0)

    _run(scenario)
    assert model.peak == expected


# --- a full queue ----------------------------------------------------------------------------


@pytest.mark.parametrize("path", ENDPOINTS)
def test_a_full_queue_is_a_429_with_retry_after(
    make_client: Callable[..., TestClient], path: str
) -> None:
    model = GatedModel()
    make_client(model, max_queued_answers="1")

    async def scenario(client: httpx.AsyncClient) -> None:
        posts = [asyncio.create_task(client.post(path, json=_payload())) for _ in range(2)]
        await _until(lambda: queue_mod.get_gate().full(), "a full queue")
        _assert_busy_429(await client.post(path, json=_payload()))
        model.release.set()
        assert [r.status_code for r in await asyncio.gather(*posts)] == [200, 200]

    _run(scenario)
    assert len(model.questions) == 2


def test_a_queue_that_fills_after_the_stream_started_is_a_busy_event(
    make_client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests that arrive together all pass the check before the stream; one finds it full."""
    model = GatedModel()
    make_client(model, max_queued_answers="0")

    async def scenario(client: httpx.AsyncClient) -> None:
        first = asyncio.create_task(client.post("/synthesize/stream", json=_payload()))
        await _until(lambda: model.running == 1, "the model call")
        gate = queue_mod.get_gate()
        really_full = gate.full
        answers = iter([False])
        monkeypatch.setattr(gate, "full", lambda: next(answers, None) is None and really_full())
        late = await client.post("/synthesize/stream", json=_payload())
        assert late.status_code == 200
        assert _events(late.text) == [
            {"type": "error", "code": "busy", "message": BUSY_MESSAGE, "retryAfterS": 30}
        ]
        model.release.set()
        assert _events((await first).text)[-1]["type"] == "done"

    _run(scenario)
    assert len(model.questions) == 1


@pytest.mark.parametrize("env", [{"queue_timeout_s": "0.05"}, {"request_deadline_s": "0.1"}])
@pytest.mark.parametrize("path", ENDPOINTS)
def test_no_place_in_time_is_busy(
    make_client: Callable[..., TestClient], path: str, env: dict[str, str]
) -> None:
    """The wait ends at ``queue_timeout_s``, and at half of the request's time."""
    model = GatedModel()
    make_client(model, **env)

    async def scenario(client: httpx.AsyncClient) -> None:
        async with queue_mod.get_gate().slot(1):
            started = time.monotonic()
            res = await client.post(path, json=_payload())
            assert time.monotonic() - started >= 0.045
        if path == "/synthesize":
            _assert_busy_429(res)
        else:
            assert [(e["type"], e["code"], e["retryAfterS"]) for e in _events(res.text)] == [
                ("error", "busy", 30)
            ]
        assert queue_mod.get_gate().waiting == 0

    _run(scenario)
    assert model.questions == []


@pytest.mark.parametrize(
    ("timeout_ms", "total_s", "wait_s"),
    [(None, 600, 300), (100_000, 100, 50), (10**400, 600, 300)],
)
def test_a_request_never_waits_for_more_than_half_of_its_time(
    timeout_ms: int | None, total_s: float, wait_s: float
) -> None:
    """The defaults, a shorter ``timeoutMs``, and one too long for a float."""

    async def scenario() -> None:
        request = FusionRequest(question="q", snippets=[], timeoutMs=timeout_ms)
        budget = fusion_app._budget(request, FusionSettings())
        left = budget.expires_at - asyncio.get_running_loop().time()
        assert total_s - 5 < left <= total_s
        assert budget.wait_s == wait_s

    asyncio.run(scenario())


# --- deadlines -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("env", "extra"),
    [
        ({"request_deadline_s": "0.15"}, {}),
        ({}, {"timeoutMs": 150}),
        ({"request_deadline_s": "0.15"}, {"timeoutMs": 60_000}),  # A request cannot extend it.
    ],
)
@pytest.mark.parametrize("first_token", [False, True])
def test_a_stream_ends_at_its_deadline(
    make_client: Callable[..., TestClient],
    env: dict[str, str],
    extra: dict[str, int],
    first_token: bool,
) -> None:
    """Before the first token and between tokens; the model call ends inside the held place."""
    model = GatedModel(first_token=first_token)
    make_client(model, **env)

    async def scenario(client: httpx.AsyncClient) -> None:
        started = time.monotonic()
        res = await client.post("/synthesize/stream", json=_payload(**extra))
        assert 0.14 <= time.monotonic() - started < 5
        events = _events(res.text)
        assert [e["type"] for e in events] == ["token"] * first_token + ["error"]
        assert events[-1]["code"] == "inference_failed"
        assert model.ended == [True]
        assert not queue_mod.get_gate().locked()

    _run(scenario)


def test_an_answer_ends_at_its_deadline(make_client: Callable[..., TestClient]) -> None:
    model = GatedModel()
    make_client(model)

    async def scenario(client: httpx.AsyncClient) -> None:
        res = await client.post("/synthesize", json=_payload(timeoutMs=150))
        assert res.status_code == 502
        assert res.json()["detail"]["code"] == "inference_failed"
        assert model.ended == [True]
        assert not queue_mod.get_gate().locked()

    _run(scenario)


def test_the_deadline_also_stops_tokens_that_are_always_ready() -> None:
    """A timeout only fires while a task waits, so the clock is checked before every token."""

    async def ready() -> Any:
        while True:
            yield "x"

    async def scenario() -> None:
        tokens = ready()
        now = asyncio.get_running_loop().time()
        assert await fusion_app._next_token(tokens, now + 10) == "x"
        with pytest.raises(fusion_app._DeadlineExceeded):
            await fusion_app._next_token(tokens, now)
        await tokens.aclose()
        assert await fusion_app._next_token(tokens, now + 10) is None

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout_ms", [0, -1, "soon"])
def test_an_invalid_timeout_is_422(client_with_model: TestClient, timeout_ms: Any) -> None:
    for path in ENDPOINTS:
        assert client_with_model.post(path, json=_payload(timeoutMs=timeout_ms)).status_code == 422


# --- a client that leaves --------------------------------------------------------------------


def _wait_until(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.01)


@pytest.fixture
def serve() -> Iterator[Callable[[], str]]:
    """Start the app on a free loopback port and return its URL."""
    stops: list[Callable[[], None]] = []

    def start() -> str:
        server = uvicorn.Server(
            uvicorn.Config(fusion_app.app, log_config=None, timeout_graceful_shutdown=1)
        )
        sock = socket.create_server(("127.0.0.1", 0))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)

        def stop() -> None:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()

        stops.append(stop)
        thread.start()
        _wait_until(lambda: server.started, "the server")
        return f"http://127.0.0.1:{sock.getsockname()[1]}"

    yield start
    for stop in stops:
        stop()


def _leave_after(url: str, payload: dict[str, Any], ready: Callable[[], bool]) -> None:
    """Send a request and close the connection, without an answer, once ``ready`` holds."""
    body = json.dumps(payload).encode()
    host, port = url.split("/")[2].split(":")
    path = "/" + url.split("/", 3)[3]
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        head = (
            f"POST {path} HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        )
        sock.sendall(head.encode() + body)
        _wait_until(ready, "the request to be taken")


@pytest.mark.parametrize("path", ENDPOINTS)
def test_a_client_that_leaves_while_the_model_works_frees_the_place(
    make_client: Callable[..., TestClient], serve: Callable[[], str], path: str
) -> None:
    """An abandoned /synthesize used to keep the only place until the model was done."""
    model = GatedModel()
    make_client(model)
    url = serve()
    _leave_after(url + path, _payload(), lambda: model.running == 1)
    _wait_until(lambda: model.ended == [True], "the model call to end inside the held place")
    _wait_until(lambda: not queue_mod.get_gate().locked(), "a free place")
    model.release.set()
    with httpx.Client(trust_env=False, timeout=10) as client:
        assert "[wiki-1]" in client.post(url + path, json=_payload()).text


@pytest.mark.parametrize("path", ENDPOINTS)
def test_a_client_that_leaves_the_queue_never_reaches_the_model(
    make_client: Callable[..., TestClient], serve: Callable[[], str], path: str
) -> None:
    model = GatedModel()
    make_client(model)
    url = serve()

    def post(question: str) -> str:
        with httpx.Client(trust_env=False, timeout=10) as client:
            return client.post(url + path, json=_payload(question)).text

    answers: list[str] = []
    first = threading.Thread(target=lambda: answers.append(post("first question")))
    first.start()
    _wait_until(lambda: model.running == 1, "the first model call")
    _leave_after(url + path, _payload("abandoned"), lambda: queue_mod.get_gate().waiting == 1)
    _wait_until(lambda: queue_mod.get_gate().waiting == 0, "an empty queue")
    model.release.set()
    first.join(timeout=10)
    answers.append(post("third question"))
    assert all("[wiki-1]" in answer for answer in answers)
    assert len(model.questions) == 2
    assert not any("abandoned" in question for question in model.questions)


@pytest.mark.parametrize("leaves", [True, False])
def test_a_client_that_stops_reading_a_frame_frees_the_place(
    make_client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch, leaves: bool
) -> None:
    """The generator is then suspended at its ``yield``: nothing but the response closes it.

    Without that, the only place is held until the garbage collector finds the generator or,
    when the client stays connected, for as long as it likes: the deadline is only looked at
    between two frames.
    """
    model = GatedModel(first_token=True)
    make_client(model)
    if not leaves:
        monkeypatch.setattr(fusion_app, "_SEND_GRACE_S", 0.1)
    payload = _payload() if leaves else _payload(timeoutMs=1000)
    body = json.dumps(payload).encode()

    async def scenario(_client: httpx.AsyncClient) -> None:
        sending = asyncio.Event()
        requests = iter([{"type": "http.request", "body": body, "more_body": False}])

        async def receive() -> dict[str, Any]:
            message = next(requests, None)
            if message is None:
                await sending.wait()
                if not leaves:
                    await asyncio.Event().wait()
                return {"type": "http.disconnect"}
            return message

        async def send(message: Any) -> None:
            if message["type"] == "http.response.body":
                sending.set()
                await asyncio.Event().wait()  # A client that does not read.

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/synthesize/stream",
            "raw_path": b"/synthesize/stream",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 8001),
        }
        await fusion_app.app(scope, receive, send)
        assert sending.is_set()
        assert model.ended == [True]
        assert not queue_mod.get_gate().locked()

    gc.disable()
    try:
        _run(scenario)
    finally:
        gc.enable()


def test_a_failing_disconnect_check_does_not_look_like_a_client_that_left() -> None:
    """The error surfaces, and the work has ended before it does."""

    class Broken:
        async def is_disconnected(self) -> bool:
            raise RuntimeError("no receive channel")

    ended: list[bool] = []

    async def work() -> None:
        try:
            await asyncio.sleep(10)
        finally:
            ended.append(True)

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="no receive channel"):
            await fusion_app._while_connected(Broken(), work())  # type: ignore[arg-type]
        assert ended == [True]

    asyncio.run(scenario())
