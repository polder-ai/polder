"""tools/bench-inference.py: the inference benchmark, against a fake llama-server.

A small HTTP server on 127.0.0.1 (a free port) stands in for the llama-server: it counts
whitespace-separated words as tokens, adds a fixed chat-template overhead, and answers with
`timings` as llama.cpp does. Nothing leaves the machine; every key in these tests is a made-up
value.

    uv run pytest tools/tests/test_bench_inference.py -q
"""

from __future__ import annotations

import contextlib
import http.client
import importlib.util
import itertools
import json
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from polder_sdk.hardware import CpuInfo, HardwareReport
from polder_sdk.profile import load_profile

TOOLS_DIR = Path(__file__).resolve().parent.parent
# Made per run, as in test_diagnostics_llama_key.py: a fixed key-like literal is a secret-scanner
# finding, and a fresh value also proves nothing depends on one particular key.
KEY = secrets.token_urlsafe(24)
OTHER_KEY = secrets.token_urlsafe(24)
TEMPLATE_OVERHEAD = 10
REMOTE = "http://192.0.2.10:8005"
FAST = ["--sizes", "100", "--repeats", "2", "--output-tokens", "8", "--profile", "test-profile"]


def _load_bench() -> Any:
    # The file name has a hyphen, so a plain import cannot reach it.
    if "bench_inference" in sys.modules:
        return sys.modules["bench_inference"]
    spec = importlib.util.spec_from_file_location(
        "bench_inference", TOOLS_DIR / "bench-inference.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bench = _load_bench()


@dataclass
class Seen:
    """One request the fake server received."""

    method: str
    path: str
    body: dict[str, Any]
    auth: str | None


@dataclass
class FakeLlama:
    """A llama-server on 127.0.0.1 with switches for the failures a test needs."""

    n_ctx: int | None = 8192
    model_path: str | None = "/srv/example/models/Example-4B-Q4_K_M.gguf"
    build_info: str | None = "b0001-abcdef0"
    total_slots: int | None = 1
    props_status: int = 200
    key: str | None = None
    #: Chat request number (0 = the warm-up) from which the server answers with `chat_status`.
    fail_chat_from: int = 10**6
    chat_status: int = 500
    chat_error: str = "something broke"
    redirect_to: str = ""
    redirect_path: str = ""
    redirect_status: int = 307
    #: Tokens the fake tokenizer counts per word (a hostile one says something implausible).
    tokens_per_word: float = 1.0
    body_hook: Callable[[int, dict[str, Any]], dict[str, Any]] | None = None
    #: One slot for streamed answers, held for `slot_hold_s`; the next request waits for it. The
    #: `timings` say nothing about that wait, as in llama.cpp.
    one_slot: bool = False
    slot_hold_s: float = 0.0
    #: Events a stream sends instead of its own (a failure half-way, a line that is not JSON).
    stream_events: list[str] | None = None
    slot: threading.Lock = field(default_factory=threading.Lock)
    seen: list[Seen] = field(default_factory=list)
    prompt_ns: list[int] = field(default_factory=list)
    url: str = ""
    server: ThreadingHTTPServer | None = None

    def chats(self) -> list[Seen]:
        return [s for s in self.seen if s.path == "/v1/chat/completions"]

    def events(self, doc: dict[str, Any]) -> Iterator[str]:
        """The lines of a streamed answer, in the shape of llama.cpp."""
        if self.stream_events is not None:
            yield from self.stream_events
            return
        with self.slot if self.one_slot else contextlib.nullcontext():
            yield 'data: {"choices": [{"delta": {"role": "assistant", "content": null}}]}'
            yield 'data: {"choices": [{"delta": {"reasoning_content": "o"}}]}'
            time.sleep(self.slot_hold_s)
            yield 'data: {"choices": [{"delta": {"content": "k"}}]}'
            last = {"choices": [{"delta": {}, "finish_reason": "length"}]}
            yield "data: " + json.dumps({**last, "timings": doc["timings"]})
            yield "data: [DONE]"

    def _timings(self, index: int, prompt_n: int, max_tokens: int) -> dict[str, Any]:
        return {
            "cache_n": 0,
            "prompt_n": prompt_n,
            "prompt_ms": float(prompt_n),
            "prompt_per_second": 1000.0,
            "predicted_n": max_tokens,
            "predicted_per_token_ms": 20.0,
            "predicted_per_second": 50.0,
        }

    def answer(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, Any, str]:
        """(status, JSON document, Location) for one request."""
        if self.redirect_to and path == self.redirect_path:
            return self.redirect_status, {}, f"{self.redirect_to}{path}"
        if path == "/health":
            return 200, {"status": "ok"}, ""
        if path == "/props":
            if self.props_status != 200:
                return self.props_status, {"error": {"message": "no props"}}, ""
            doc: dict[str, Any] = {}
            if self.n_ctx is not None:
                doc["default_generation_settings"] = {"n_ctx": self.n_ctx}
            if self.model_path is not None:
                doc["model_path"] = self.model_path
            if self.build_info is not None:
                doc["build_info"] = self.build_info
            if self.total_slots is not None:
                doc["total_slots"] = self.total_slots
            return 200, doc, ""
        if path == "/tokenize":
            words = len(str(body.get("content", "")).split())
            return 200, {"tokens": list(range(int(words * self.tokens_per_word)))}, ""
        if path == "/v1/chat/completions":
            index = len(self.chats()) - 1
            if index >= self.fail_chat_from:
                return self.chat_status, {"error": {"message": self.chat_error}}, ""
            words = sum(len(m["content"].split()) for m in body["messages"])
            prompt_n = words + TEMPLATE_OVERHEAD
            self.prompt_ns.append(prompt_n)
            doc = {
                "choices": [{"message": {"content": "ok"}}],
                "timings": self._timings(index, prompt_n, int(body["max_tokens"])),
            }
            return 200, self.body_hook(index, doc) if self.body_hook else doc, ""
        return 404, {"error": {"message": "not found"}}, ""


@pytest.fixture
def start_fake() -> Iterator[Callable[..., FakeLlama]]:
    """Start fake llama-servers on 127.0.0.1; all are shut down after the test."""
    started: list[ThreadingHTTPServer] = []

    def start(**options: Any) -> FakeLlama:
        fake = FakeLlama(**options)

        class Handler(BaseHTTPRequestHandler):
            def _handle(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else {}
                fake.seen.append(
                    Seen(self.command, self.path, body, self.headers.get("Authorization"))
                )
                if (
                    fake.key is not None
                    and self.path != "/health"
                    and self.headers.get("Authorization") != f"Bearer {fake.key}"
                ):
                    status, doc, where = 401, {"error": {"message": "Invalid API Key"}}, ""
                else:
                    status, doc, where = fake.answer(self.command, self.path, body)
                if status == 200 and body.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    with contextlib.suppress(OSError):  # the tool may stop reading an error
                        for line in fake.events(doc):
                            self.wfile.write(f"{line}\n\n".encode())
                            self.wfile.flush()
                    return
                payload = json.dumps(doc).encode("utf-8")
                self.send_response(status)
                if where:
                    self.send_header("Location", where)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *_args: Any) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        started.append(server)
        fake.server = server
        fake.url = f"http://127.0.0.1:{server.server_address[1]}"
        return fake

    try:
        yield start
    finally:
        for server in started:
            server.shutdown()
            server.server_close()


@pytest.fixture(autouse=True)
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """No run file, profile, key, proxy, or hardware probe of this machine reaches a test."""
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("POLDER_DATA_DIR", str(data))
    for name in (
        "POLDER_PROFILE",
        "POLDER_LLAMA_API_KEY",
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(name, raising=False)
    report = HardwareReport(
        os="windows", platform="Windows", os_version="10.0.26100", cpu=CpuInfo(name="Example CPU")
    )
    monkeypatch.setattr(bench, "detect_hardware", lambda: report)
    # urllib reads the proxy settings of the system (the registry on Windows) as well.
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    return data


def run(
    capsys: pytest.CaptureFixture[str], fake_url: str, *options: str, defaults: bool = True
) -> tuple[int, str, str]:
    """Run the tool against ``fake_url``; (exit code, stdout, stderr)."""
    argv = ["--url", fake_url, *(FAST if defaults else []), *options]
    code = bench.main(argv)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def block_of(out: str) -> str:
    """The pasteable block: from `inference_by_prompt_size:` to the end of the output."""
    marker = "  inference_by_prompt_size:"
    assert marker in out, out
    return out[out.index(marker) :]


def parsed_block(out: str) -> dict[str, Any]:
    document = yaml.safe_load("measured:\n" + block_of(out))
    result: dict[str, Any] = document["measured"]["inference_by_prompt_size"]
    return result


# --- the block and the table -------------------------------------------------------------------


def test_block_is_yaml_that_a_profile_accepts(
    start_fake: Any,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches a block that is not YAML, or that a profile refuses under `measured:`."""
    fake = start_fake()
    code, out, _err = run(capsys, fake.url)
    assert code == 0, out
    assert out.isascii()

    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "test-profile.yaml").write_text(
        "profile:\n  id: test-profile\n  role: serving\n\nmeasured:\n" + block_of(out),
        encoding="utf-8",
    )
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(profiles))
    measured = load_profile("test-profile").runtime["measured"]["inference_by_prompt_size"]

    assert measured == parsed_block(out)
    assert measured["tool"] == "tools/bench-inference.py"
    assert measured["profile"] == "test-profile"
    assert measured["os"] == "windows 10.0.26100"
    assert measured["hardware"] == "Example CPU"
    assert measured["llama_cpp"] == "b0001-abcdef0"
    assert measured["model"] == "Example-4B-Q4_K_M.gguf"
    assert measured["ctx_size"] == 8192
    assert measured["skipped"] == []
    (result,) = measured["results"]
    assert set(result) == {
        "prompt_tokens",
        "prompt_tokens_per_s",
        "generation_tokens_per_s",
        "time_to_first_token_s",
    }
    assert result["prompt_tokens_per_s"] == 1000.0
    assert result["generation_tokens_per_s"] == 50.0
    # (prompt_ms 104 + 20 ms per token) / 1000 -> a time to first token in seconds.
    assert result["time_to_first_token_s"] == pytest.approx(
        (result["prompt_tokens"] + 20) / 1000, abs=0.01
    )


def test_block_reports_prompt_n_not_target(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a block that records the size asked for instead of the tokens the server counted."""
    fake = start_fake()
    code, out, _err = run(capsys, fake.url, "--sizes", "1000", defaults=True)
    assert code == 0, out

    (result,) = parsed_block(out)["results"]
    measured_runs = fake.prompt_ns[1:]  # the first request is the warm-up
    assert result["prompt_tokens"] == measured_runs[0]
    assert result["prompt_tokens"] != 1000
    assert str(result["prompt_tokens"]) in out.split("target", 1)[1]


def test_requests_disable_cache_and_fix_output(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a request that lets llama-server cache the prompt, stop early, or sample."""
    fake = start_fake()
    code, out, _err = run(capsys, fake.url)
    assert code == 0, out

    bodies = [seen.body for seen in fake.chats()]
    assert [b["max_tokens"] for b in bodies] == [bench.WARMUP_OUTPUT_TOKENS, 8, 8]
    for body in bodies:
        assert body["cache_prompt"] is False
        assert body["ignore_eos"] is True
        assert body["temperature"] == 0
        assert body["stream"] is False
    assert {seen.path for seen in fake.seen} == {
        "/health",
        "/props",
        "/tokenize",
        "/v1/chat/completions",
    }


def test_repeats_use_unique_prompts_and_warmup_is_discarded(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches repeats that share a prompt prefix (cache) and a warm-up that is averaged in."""

    def slow_warmup(index: int, doc: dict[str, Any]) -> dict[str, Any]:
        if index == 0:
            doc["timings"]["prompt_per_second"] = 1.0
            doc["timings"]["predicted_per_second"] = 1.0
        return doc

    fake = start_fake(body_hook=slow_warmup)
    code, out, _err = run(capsys, fake.url, "--sizes", "100,200", "--repeats", "3")
    assert code == 0, out

    chats = fake.chats()
    assert len(chats) == 1 + 2 * 3
    firsts = [c.body["messages"][0]["content"].split(".")[0] for c in chats]
    assert len(set(firsts)) == len(firsts), "every request starts with its own line"
    for result in parsed_block(out)["results"]:
        assert result["prompt_tokens_per_s"] == 1000.0
        assert result["generation_tokens_per_s"] == 50.0
    assert out.count(" repeat ") == 2 * 3


def test_size_beyond_context_is_skipped_with_note(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a size that does not fit the context being sent (a 400) or silently dropped."""
    fake = start_fake(n_ctx=4096)
    code, out, _err = run(capsys, fake.url, "--sizes", "100,7000")
    assert code == 0, out

    block = parsed_block(out)
    assert [r["prompt_tokens"] for r in block["results"]] != []
    assert len(block["results"]) == 1
    (skipped,) = block["skipped"]
    assert skipped["prompt_tokens"] == 7000
    assert "server context is 4096" in skipped["reason"]
    assert "skipped: needs ~" in out
    assert max(fake.prompt_ns) < 4096


def test_short_generation_and_cache_hit_are_flagged(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a measurement that hides a cut-short answer or a prompt that came from the cache."""

    def odd(index: int, doc: dict[str, Any]) -> dict[str, Any]:
        if index == 1:
            doc["timings"]["predicted_n"] = 3
            doc["timings"]["cache_n"] = 90
        return doc

    fake = start_fake(body_hook=odd)
    code, out, _err = run(capsys, fake.url)
    assert code == 0, out

    assert "short generation; prompt cache used" in out
    (result,) = parsed_block(out)["results"]
    assert result["note"] == "short generation; prompt cache used"


def test_model_path_reduced_to_file_name(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a folder (and so a user name) from the server's model path ending up in the block."""
    for path in (
        "C:\\Users\\someone\\models\\Example-4B-Q4_K_M.gguf",  # hygiene: allow
        "/home/someone/models/Example-4B-Q4_K_M.gguf",
    ):
        fake = start_fake(model_path=path)
        code, out, _err = run(capsys, fake.url)
        assert code == 0, out
        assert "someone" not in out
        assert parsed_block(out)["model"] == "Example-4B-Q4_K_M.gguf"


def test_missing_props_fields_degrade_to_unknown(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a crash, or a made-up value, when /props lacks the context, model, or build."""
    fake = start_fake(n_ctx=None, model_path=None, build_info=None)
    code, out, _err = run(capsys, fake.url, "--sizes", "100,7000")
    assert code == 0, out
    block = parsed_block(out)
    assert block["ctx_size"] is None
    assert block["model"] == "unknown"
    assert block["llama_cpp"] == "unknown"
    assert len(block["results"]) == 2, "an unknown context skips nothing"
    assert "context unknown" in out

    # An older server without /props at all is the same case.
    gone = start_fake(props_status=404)
    code, out, _err = run(capsys, gone.url)
    assert code == 0, out
    assert parsed_block(out)["model"] == "unknown"


def test_calibrated_prompt_is_close_to_target(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a passage count that drifts: the prompt the server counts must be near the size."""
    fake = start_fake()
    code, out, _err = run(capsys, fake.url, "--sizes", "1000,4000", "--repeats", "1")
    assert code == 0, out

    for target, result in zip((1000, 4000), parsed_block(out)["results"], strict=True):
        assert abs(result["prompt_tokens"] - target) <= 0.05 * target


# --- failures ----------------------------------------------------------------------------------


def test_failed_request_exits_1_and_prints_no_block(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a block built from a half-failed run, or a traceback instead of a message."""
    fake = start_fake(fail_chat_from=2)  # the warm-up and one measured request pass
    code, out, err = run(capsys, fake.url)

    assert code == 1
    assert "inference_by_prompt_size" not in out
    assert "HTTP 500" in err
    assert "something broke" in err
    assert "Traceback" not in err


def test_server_not_running_exits_3(capsys: pytest.CaptureFixture[str]) -> None:
    """Catches an unreachable server reported as a failed measurement (or as a traceback)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    code, out, err = run(capsys, f"http://127.0.0.1:{port}")

    assert code == 3
    assert "inference_by_prompt_size" not in out
    assert "cannot reach" in err
    assert "Traceback" not in err


def test_unauthorized_exits_3_with_key_hint(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a 401 that gives no way out: the hint must name how the tool finds the key."""
    fake = start_fake(key=KEY)
    code, out, err = run(capsys, fake.url)

    assert code == 3
    assert "inference_by_prompt_size" not in out
    assert "HTTP 401" in err
    assert "POLDER_LLAMA_API_KEY" in err
    assert "POLDER_DATA_DIR" in err


def test_missing_timings_is_a_clear_error(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a KeyError or a zero in the block when the server reports no usable timings."""

    def no_timings(_index: int, doc: dict[str, Any]) -> dict[str, Any]:
        del doc["timings"]
        return doc

    code, out, err = run(capsys, start_fake(body_hook=no_timings).url)
    assert code == 1
    assert "inference_by_prompt_size" not in out
    assert "timings" in err
    assert "Traceback" not in err

    for broken in ("fast", None, -1, float("nan"), True, 10**400):

        def bad(_index: int, doc: dict[str, Any], value: Any = broken) -> dict[str, Any]:
            doc["timings"]["predicted_per_second"] = value
            return doc

        code, out, err = run(capsys, start_fake(body_hook=bad).url)
        assert code == 1, broken
        assert "timings.predicted_per_second" in err
        assert "inference_by_prompt_size" not in out


@pytest.mark.parametrize(
    ("path", "status"),
    [("/props", 307), ("/v1/chat/completions", 302), ("/v1/chat/completions", 303)],
)
def test_redirect_is_not_followed(
    path: str,
    status: int,
    start_fake: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches a redirect that is followed: the prompt (and a key) would go to another place.

    urllib follows a 307 for a GET (/props) and a 302 or 303 for a POST (it turns it into a
    GET), but not a 307 for a POST; the cases are the ones urllib would follow.
    """
    monkeypatch.setenv("POLDER_LLAMA_API_KEY", KEY)
    target = start_fake()
    fake = start_fake(key=KEY, redirect_to=target.url, redirect_path=path, redirect_status=status)
    code, out, err = run(capsys, fake.url)

    assert code == 1
    assert "redirect" in err
    assert "inference_by_prompt_size" not in out
    assert target.seen == [], "nothing, and so no Authorization header, reached the target"
    assert KEY not in out + err


# --- the API key -------------------------------------------------------------------------------


def test_key_sent_as_bearer_to_loopback(
    start_fake: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a route (health, props, tokenize, chat) that goes without the key."""
    monkeypatch.setenv("POLDER_LLAMA_API_KEY", KEY)
    fake = start_fake(key=KEY)
    code, out, err = run(capsys, fake.url)

    assert code == 0, err
    assert {s.path for s in fake.seen} >= {"/props", "/tokenize", "/v1/chat/completions"}
    assert {s.auth for s in fake.seen} == {f"Bearer {KEY}"}
    assert "API key sent" in out


def test_remote_url_never_gets_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches the local key being put on a request to another machine."""
    monkeypatch.setenv("POLDER_LLAMA_API_KEY", KEY)
    requests: list[urllib.request.Request] = []

    class Recorder:
        def open(self, request: urllib.request.Request, timeout: float) -> Any:
            requests.append(request)
            raise urllib.error.URLError("not connected in this test")

    server = bench.LlamaServer(REMOTE, 5.0, opener=Recorder())
    assert server.sends_key is False
    with pytest.raises(bench.BenchError):
        server.health()
    with pytest.raises(bench.BenchError):
        server.chat([{"role": "user", "content": "synthetic"}], 8)

    assert len(requests) == 2
    for request in requests:
        assert request.get_header("Authorization") is None
        assert KEY not in repr(request.header_items()) + repr(request.unredirected_hdrs)


def test_non_loopback_refused_without_flag(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a connection to another machine before the operator allowed it."""

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("no server object may be built for a refused URL")

    monkeypatch.setattr(bench, "LlamaServer", refuse)
    code, out, err = run(capsys, REMOTE)

    assert code == 2
    assert out == ""
    assert "--allow-remote" in err
    assert "192.0.2.10" in err


def test_remote_with_flag_connects_without_key(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches --allow-remote that still sends the key: checked on the bytes http.client sends.

    The real default opener runs; only the socket is replaced (tools/tests/conftest.py would
    refuse the connection to 192.0.2.10 anyway), so the request line and headers that would
    go on the wire are recorded.
    """
    monkeypatch.setenv("POLDER_LLAMA_API_KEY", KEY)
    wire: list[bytes] = []

    def no_connect(self: http.client.HTTPConnection) -> None:
        return None

    def record(self: http.client.HTTPConnection, data: Any) -> None:
        wire.append(bytes(data))
        raise OSError("not sent in this test")

    monkeypatch.setattr(http.client.HTTPConnection, "connect", no_connect)
    monkeypatch.setattr(http.client.HTTPConnection, "send", record)
    code, out, err = run(capsys, REMOTE, "--allow-remote")

    assert code == 3
    sent = b"".join(wire)
    assert sent.startswith(b"GET /health HTTP/1.1"), "the request was built and would be sent"
    assert b"192.0.2.10:8005" in sent
    assert b"authorization" not in sent.lower()
    assert KEY.encode() not in sent
    assert "inference_by_prompt_size" not in out
    assert KEY not in out + err


def test_remote_server_is_reached_without_a_proxy(
    start_fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a remote benchmark whose traffic goes to the proxy of the environment or system."""
    proxy = start_fake()
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": proxy.url})
    monkeypatch.setenv("HTTP_PROXY", proxy.url)
    server = bench.LlamaServer(REMOTE, 5.0)

    # conftest refuses the direct connection to 192.0.2.10; a proxy would have answered.
    with pytest.raises(bench.BenchError):
        server.health()
    assert proxy.seen == []


def test_loopback_server_bypasses_the_proxy(
    start_fake: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a loopback request (and its prompt) that is handed to a configured proxy."""
    proxy = start_fake()
    fake = start_fake()
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {"http": proxy.url})
    monkeypatch.setenv("HTTP_PROXY", proxy.url)
    code, out, _err = run(capsys, fake.url)

    assert code == 0, out
    assert proxy.seen == []
    assert fake.chats() != []


@pytest.mark.parametrize("case", ["success", "unauthorized", "echoed", "refused"])
def test_key_is_never_printed(
    case: str,
    start_fake: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches the key in any output: a table, a 401, a server error that echoes it, a refusal."""
    monkeypatch.setenv("POLDER_LLAMA_API_KEY", KEY)
    if case == "success":
        fake = start_fake(key=KEY)
    elif case == "unauthorized":
        fake = start_fake(key=OTHER_KEY)
    elif case == "echoed":
        fake = start_fake(
            key=KEY, fail_chat_from=1, chat_error=f"bad request, Authorization: Bearer {KEY} sent"
        )
    else:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            fake = FakeLlama(url=f"http://127.0.0.1:{sock.getsockname()[1]}")
    code, out, err = run(capsys, fake.url)

    assert code == (0 if case == "success" else {"echoed": 1}.get(case, 3))
    assert KEY not in out + err
    assert OTHER_KEY not in out + err
    if case == "echoed":
        assert "[key]" in err or "[redacted]" in err


def test_scrub_removes_the_key_and_cuts_at_200() -> None:
    """Catches a server text that leaks a key, even one cut by the length limit, or is unbounded."""
    text = "x" * 190 + KEY + " tail"
    scrubbed = bench._scrub(text, [KEY])
    assert KEY not in scrubbed
    assert KEY[:10] not in scrubbed
    assert len(scrubbed) <= 200
    # A valid key can be as short as 16 characters, below the key-like-run filter: the key
    # itself must be removed by value.
    short = "short-key-012345"
    assert short not in bench._scrub(f"bad request {short} sent", [short])
    assert bench._scrub("line one\nline\ttwo \u00e9 \x00") == "line one line two ? ?"


# --- options -----------------------------------------------------------------------------------


def test_default_url_from_inventory_and_profile_inventory_wins(tmp_path: Path) -> None:
    """Catches a default port that ignores the per-profile inventory, or a crash on a bad file."""
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "run-all.yaml").write_text(
        "services:\n  inference:\n    port: 8123\n", encoding="utf-8"
    )
    (tools / "run-all.serving-box.yaml").write_text(
        "services:\n  inference:\n    port: 8456\n", encoding="utf-8"
    )

    assert bench.default_url(tools, "serving-box") == "http://127.0.0.1:8456"
    assert bench.default_url(tools, "other-profile") == "http://127.0.0.1:8123"
    assert bench.default_url(tools, "../escape") == "http://127.0.0.1:8123"
    assert bench.default_url(tmp_path / "empty", "serving-box") is None

    for broken in ("services: [", "services: {}", "services:\n  inference:\n    port: 70000\n"):
        (tools / "run-all.yaml").write_text(broken, encoding="utf-8")
        assert bench.default_url(tools, "other-profile") is None


def test_no_url_and_no_inventory_exits_2(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Catches a guessed port when the inventory cannot say where the server is."""
    monkeypatch.setattr(bench, "TOOLS_DIR", tmp_path)
    code = bench.main(FAST)
    captured = capsys.readouterr()

    assert code == 2
    assert "--url" in captured.err


def test_profile_id_resolution_order() -> None:
    """Catches the wrong source winning: option, run file, POLDER_PROFILE, recorded choice."""
    resolve = bench.resolve_profile_id
    assert resolve("a", "b", "c", "d") == ("a", "--profile")
    assert resolve("", "b", "c", "d") == ("b", "run file")
    assert resolve("", "", "c", "d") == ("c", "POLDER_PROFILE")
    assert resolve("", "", "", "d") == ("d", "recorded choice")
    assert resolve("", "", "", "") == ("unknown", "not recorded")
    # A value that is not a profile id (it would end up in a file name) is passed over.
    assert resolve("", "../x", "c", "") == ("c", "POLDER_PROFILE")


def test_profile_comes_from_the_environment_without_a_run_file(
    start_fake: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    isolated: Path,
) -> None:
    """Catches a profile id that is read from nowhere: the block would say `unknown`."""
    fake = start_fake()
    monkeypatch.setenv("POLDER_PROFILE", "env-profile")
    code, out, _err = run(capsys, fake.url, defaults=False)
    assert code == 0, out
    assert parsed_block(out)["profile"] == "env-profile"
    assert "profile env-profile (POLDER_PROFILE)" in out


@pytest.mark.parametrize("text", ["", "0", "-5", "abc", "10,x", "1.5", "100,,200", "9999999"])
def test_sizes_option_validation(text: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Catches a size list that starts a benchmark with nonsense instead of exit code 2."""
    with pytest.raises(bench.UsageError):
        bench.parse_sizes(text)
    with pytest.raises(SystemExit) as exit_info:
        bench.main(["--url", "http://127.0.0.1:9", "--sizes", text])
    assert exit_info.value.code == 2
    capsys.readouterr()


def test_sizes_are_deduplicated_and_sorted() -> None:
    """Catches a table out of order, or the same size measured twice."""
    assert bench.parse_sizes("4000, 100,100,1000") == (100, 1000, 4000)


@pytest.mark.parametrize(
    "url", ["ftp://127.0.0.1:8005", "http://user:pass@127.0.0.1:8005", "http://", "http://[::1"]
)
def test_unusable_urls_are_usage_errors(url: str) -> None:
    """Catches a URL with credentials (they would be printed) or one that is not http(s)."""
    with pytest.raises(bench.UsageError):
        bench.check_url(url, allow_remote=True)


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1.example.test", "http://0.0.0.0:8005", "http://127.1", "http://192.0.2.10"],
)
def test_check_url_refuses_what_is_not_loopback(url: str) -> None:
    """Catches a look-alike (127.0.0.1.example.test, 0.0.0.0, 127.1) taken as local."""
    with pytest.raises(bench.UsageError, match="allow-remote"):
        bench.check_url(url, allow_remote=False)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://[::1]:8005", "http://[::1]:8005"),
        ("http://localhost:8005/", "http://localhost:8005"),
        ("127.0.0.1:8005", "http://127.0.0.1:8005"),
    ],
)
def test_check_url_accepts_loopback(url: str, expected: str) -> None:
    """Catches a loopback spelling (IPv6, localhost, no scheme) that is refused or changed."""
    assert bench.check_url(url, allow_remote=False) == expected


def test_a_host_that_cannot_be_encoded_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    """Catches a UnicodeError traceback for a name no connection could be made to."""
    url = f"http://{'a' * 64}.example.test:8005"
    with pytest.raises(bench.UsageError):
        bench.check_url(url, allow_remote=True)
    assert bench.main(["--url", url, "--allow-remote"]) == 2
    assert "not a valid URL" in capsys.readouterr().err


@pytest.mark.parametrize("factor", [0.01, 20.0])
def test_implausible_tokenizer_is_refused_before_any_chat(
    factor: float, start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a hostile /tokenize that makes the tool build millions of passages (or none)."""
    fake = start_fake(tokens_per_word=factor)
    code, out, err = run(capsys, fake.url, "--sizes", "1000000")

    assert code == 1
    assert "not believed" in err
    assert "inference_by_prompt_size" not in out
    assert fake.chats() == []


def test_passage_count_is_capped() -> None:
    """Catches a calibration that, however it came about, asks for an unbounded prompt."""
    tiny = bench.Calibration(per_passage=0.001, frame=0)
    assert tiny.passages_for(bench.MAX_SIZE_TOKENS) == bench.MAX_SIZE_TOKENS // 5
    assert bench.Calibration(per_passage=40.0, frame=50).passages_for(1000) == 24


# --- --parallel, --prefix-reuse, --label (#464, #434, #468) -------------------------------------


def test_parallel_sends_concurrent_answers_and_reports_each(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches --parallel sending one after another, or a failed answer hidden in a median."""
    arrived = threading.Barrier(3, timeout=5)

    def hold(index: int, doc: dict[str, Any]) -> dict[str, Any]:
        if index >= 1:  # the measured requests wait until all three are in the server
            arrived.wait()
        if index == 3:
            doc["timings"]["predicted_n"] = 2
        return doc

    fake = start_fake(body_hook=hold)
    code, out, _err = run(capsys, fake.url, "--parallel", "3", *ONE_ROUND)

    assert code == 0, out
    assert len(fake.chats()) == 1 + 3
    document = yaml.safe_load("measured:\n" + out[out.index("  inference_parallel:") :])
    block = document["measured"]["inference_parallel"]
    assert block["concurrent"] == 3
    assert sorted(r["status"] for r in block["results"]) == ["cut short", "ok", "ok"]
    assert all(seen.body["cache_prompt"] is False for seen in fake.chats())


def test_parallel_keeps_a_failed_answer_and_exits_1(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches --parallel stopping at the first error or exiting 0 when one answer failed."""
    fake = start_fake(fail_chat_from=2, chat_error="Context size has been exceeded.")
    code, out, err = run(capsys, fake.url, "--parallel", "2", *ONE_ROUND)

    assert code == 1
    assert "Traceback" not in err
    assert "failed: /v1/chat/completions: HTTP 500: Context size has been exceeded." in out
    assert any(line.rstrip().endswith("  ok") for line in out.splitlines())


#: The helper `run` asks for two repeats, which are rounds in this mode.
ONE_ROUND = ("--sizes", "200", "--repeats", "1")


def _mode_block(out: str, name: str) -> dict[str, Any]:
    document = yaml.safe_load("measured:\n" + out[out.index(f"  {name}:") :])
    result: dict[str, Any] = document["measured"][name]
    return result


def test_parallel_wall_clock_holds_the_wait_for_a_slot(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a time to first token without the wait that one slot costs (#482)."""
    fake = start_fake(one_slot=True, slot_hold_s=0.4)
    code, out, _err = run(capsys, fake.url, "--parallel", "2", *ONE_ROUND)

    assert code == 0, out
    results = _mode_block(out, "inference_parallel")["results"]
    first, second = sorted(results, key=lambda r: r["wall_time_to_first_token_s"])
    # The server's own number is the same for both: it starts when a slot takes the request.
    assert first["time_to_first_token_s"] == second["time_to_first_token_s"]
    # The line that names the wait itself.
    wait = re.search(r"longest wait for a slot: ([0-9.]+) s \(request [12]\)", out)
    assert wait is not None
    longest = second["wall_time_to_first_token_s"] - second["time_to_first_token_s"]
    assert float(wait[1]) == pytest.approx(longest, abs=0.011)
    # A wide margin: the two requests do not leave at exactly the same moment.
    assert second["wall_time_to_first_token_s"] > first["wall_time_to_first_token_s"] + 0.2
    # The first text stops the first clock, also when it is reasoning; the end of the answer the
    # second (0.38: both numbers are rounded).
    for result in (first, second):
        assert result["wall_total_s"] - result["wall_time_to_first_token_s"] >= 0.38
    assert "TTFT s  wall TTFT s  wall total s  status" in out
    assert out.isascii()
    assert [seen.body["stream"] for seen in fake.chats()] == [False, True, True]


@pytest.mark.parametrize(
    ("events", "message"),
    [
        (['data: {"error": {"message": "slot lost"}}'], "/v1/chat/completions: slot lost"),
        (['error: {"message": "slot lost"}'], "/v1/chat/completions: slot lost"),
        (["data: {not json"], "an event of the stream is not JSON"),
        (['data: {"choices": [{"delta": {"role": "assistant"}}]}'], "the stream held no text"),
        (['data: {"choices": [{"delta": {"content": "x"}}]}'], "the answer has no `timings`"),
    ],
)
def test_parallel_reports_a_broken_stream(
    start_fake: Any, capsys: pytest.CaptureFixture[str], events: list[str], message: str
) -> None:
    """Catches a stream that breaks half-way and still counts as an answer."""
    fake = start_fake(stream_events=events)
    code, out, err = run(capsys, fake.url, "--parallel", "2", *ONE_ROUND)
    assert code == 1
    assert "Traceback" not in err
    assert out.count("  failed: ") == 2
    assert message in out


def test_a_stream_error_never_shows_the_key(
    start_fake: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLDER_LLAMA_API_KEY", KEY)
    events = ["data: " + json.dumps({"error": {"message": f"bad key {KEY}"}})]
    fake = start_fake(key=KEY, stream_events=events)
    code, out, err = run(capsys, fake.url, "--parallel", "2", *ONE_ROUND)
    assert code == 1
    assert "bad key [key]" in out
    assert KEY not in out + err


# --- --alternate (#512) ------------------------------------------------------------------------


def test_alternate_grows_two_conversations_in_turn_with_the_cache_on(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches turns that are not interleaved, or a follow-up that drops its earlier turns."""

    def reuse_later(index: int, doc: dict[str, Any]) -> dict[str, Any]:
        if index >= 3:  # 0 is the warm-up, 1 and 2 the first turns of A and B
            doc["timings"]["cache_n"] = 100 * index
        return doc

    fake = start_fake(body_hook=reuse_later)
    code, out, _err = run(
        capsys, fake.url, "--alternate", "--sizes", "200,600", "--repeats", "3", "--label", "ram-0"
    )

    assert code == 0, out
    chats = [seen.body for seen in fake.chats()[1:]]
    assert len(chats) == 6
    assert all(body["cache_prompt"] is True and body["stream"] is True for body in chats)
    for conversation in (chats[::2], chats[1::2]):
        for earlier, later in itertools.pairwise(conversation):
            known = len(earlier["messages"])
            assert later["messages"][:known] == earlier["messages"]
            # The answer that came back (reasoning and all), then a new question.
            assert later["messages"][known] == {"role": "assistant", "content": "ok"}
            assert [m["role"] for m in later["messages"][known:]] == ["assistant", "user"]
    assert chats[0]["messages"][0] != chats[1]["messages"][0]

    block = _mode_block(out, "inference_alternating")
    assert block["variant"] == "ram-0"
    assert (block["conversations"], block["slots"], block["turns"]) == (2, 1, 3)
    assert [(r["conversation"], r["turn"]) for r in block["results"]] == [
        ("A", 1), ("B", 1), ("A", 2), ("B", 2), ("A", 3), ("B", 3),
    ]  # fmt: skip
    assert block["results"][0]["prompt_tokens"] < block["results"][1]["prompt_tokens"]
    assert block["first_turn"]["cached_tokens"] == 0
    assert block["later_turns"]["cached_tokens"] == 450  # the median of 300, 400, 500, 600
    assert block["later_turns"]["wall_time_to_first_token_s"] >= 0
    assert "prompt cache on" in out


def test_alternate_takes_one_conversation_more_than_the_server_has_slots(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches two conversations on two slots, where each one keeps its slot (#512)."""
    fake = start_fake(total_slots=2)
    code, out, _err = run(capsys, fake.url, "--alternate", "--sizes", "200,600")
    assert code == 0, out
    assert "3 conversations take turns on a server with this many slots: 2" in out
    assert "no verdict" not in out
    block = _mode_block(out, "inference_alternating")
    assert (block["conversations"], block["slots"]) == (3, 2)
    assert [r["conversation"] for r in block["results"]] == ["A", "B", "C"] * 2
    first = [r["prompt_tokens"] for r in block["results"][:3]]
    assert first[0] == first[2] < first[1]  # the sizes are used in turn


@pytest.mark.parametrize(
    ("slots", "options", "why"),
    [
        (2, ("--conversations", "2"), "2 conversations fit in 2 slots"),
        (None, (), "the server does not say how many slots it has"),
    ],
)
def test_alternate_gives_no_verdict_when_every_conversation_can_keep_its_slot(
    slots: int | None,
    options: tuple[str, ...],
    why: str,
    start_fake: Any,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Catches "AS FAST" for a memory that no prompt had to come from (#512)."""
    stored = str(tmp_path / "ram.json")
    fake = start_fake(total_slots=slots)
    argv = ("--alternate", *options)
    code, out, _err = run(capsys, fake.url, *argv, "--json", stored)
    assert code == 0, out
    assert f"no verdict on the memory for old prompts: {why}" in out
    code, out, _err = run(capsys, fake.url, *argv, "--compare", stored)
    assert code == 0, out
    assert f"  verdict: NONE: {why}" in out
    assert "AS FAST" not in out


def test_alternate_refuses_a_conversation_that_outgrows_the_slot(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a check of the first prompt only: the last turn is the largest."""
    fake = start_fake(n_ctx=600)
    options = ("--alternate", "--sizes", "200", "--output-tokens", "100")
    code, _out, err = run(capsys, fake.url, *options, "--repeats", "8")
    assert code == 1
    assert "a conversation of 8 turns that starts with 200 tokens does not fit" in err
    assert len(fake.chats()) == 1  # the warm-up only
    assert run(capsys, fake.url, *options, "--repeats", "2")[0] == 0


# --- --fusion-url (#529, #433) -----------------------------------------------------------------


@dataclass
class FakeFusion:
    """A fusion service on 127.0.0.1: one answer at a time, like the lock of #529."""

    status: str = "ok"
    hold_s: float = 0.0
    finish: str = "stop"
    fail_from: int = 10**6
    #: Status of each measured /rewrite request; 200 with a query beyond the list.
    rewrites: list[int] = field(default_factory=list)
    rewrite_delay_s: float = 0.0
    query: str | None = "a standalone query"
    seen: list[Seen] = field(default_factory=list)
    url: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)

    def of(self, path: str) -> list[Seen]:
        return [s for s in self.seen if s.path == path]


@pytest.fixture
def start_fusion() -> Iterator[Callable[..., FakeFusion]]:
    started: list[ThreadingHTTPServer] = []

    def start(**options: Any) -> FakeFusion:
        fake = FakeFusion(**options)

        class Handler(BaseHTTPRequestHandler):
            def _json(self, status: int, doc: dict[str, Any]) -> None:
                payload = json.dumps(doc).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def _event(self, doc: dict[str, Any]) -> None:
                self.wfile.write(f"data: {json.dumps(doc)}\n\n".encode())
                self.wfile.flush()

            def _handle(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw) if raw else {}
                fake.seen.append(
                    Seen(self.command, self.path, body, self.headers.get("Authorization"))
                )
                if self.path == "/healthz":
                    self._json(200, {"status": fake.status})
                elif self.path == "/rewrite":
                    index = len(fake.of("/rewrite")) - 2  # -1 is the warm-up
                    time.sleep(fake.rewrite_delay_s if index >= 0 else 0)
                    status = fake.rewrites[index] if 0 <= index < len(fake.rewrites) else 200
                    self._json(
                        status, {"query": fake.query} if status == 200 else {"detail": "no query"}
                    )
                else:
                    index = len(fake.of("/synthesize/stream")) - 1
                    # The headers go out before the lock is free, as in fusion.
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    if index >= fake.fail_from:
                        self._event({"type": "error", "message": "The model is not reachable."})
                        return
                    with fake.lock:
                        self._event({"type": "token", "text": "Twelve "})
                        time.sleep(fake.hold_s if index else 0)
                        self._event({"type": "token", "text": "chars"})
                        self._event({"type": "done", "citations": [], "finishReason": fake.finish})

            do_GET = _handle
            do_POST = _handle

            def log_message(self, *_args: Any) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.daemon_threads = True
        threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        started.append(server)
        fake.url = f"http://127.0.0.1:{server.server_address[1]}"
        return fake

    try:
        yield start
    finally:
        for server in started:
            server.shutdown()
            server.server_close()


def run_fusion(capsys: pytest.CaptureFixture[str], url: str, *options: str) -> tuple[int, str, str]:
    code = bench.main(["--fusion-url", url, *options])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_fusion_parallel_shows_the_wait_for_the_first_answer(
    start_fusion: Any, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a clock that stops at the headers, and a llama key sent to fusion."""
    monkeypatch.setenv("POLDER_LLAMA_API_KEY", KEY)
    fake = start_fusion(hold_s=0.4)
    code, out, _err = run_fusion(
        capsys, fake.url, "--parallel", "2", "--sizes", "4000", "--label", "lock"
    )

    assert code == 0, out
    assert out.isascii()
    block = _mode_block(out, "fusion_parallel")
    assert (block["concurrent"], block["snippet_tokens_target"]) == (2, 4000)
    assert block["variant"] == "lock"
    first, second = sorted(block["results"], key=lambda r: r["wall_time_to_first_token_s"])
    assert second["wall_time_to_first_token_s"] > first["wall_time_to_first_token_s"] + 0.2
    assert first["wall_total_s"] - first["wall_time_to_first_token_s"] >= 0.38
    assert [r["characters"] for r in block["results"]] == [12, 12]
    assert {r["status"] for r in block["results"]} == {"ok"}

    assert all(seen.auth is None for seen in fake.seen)
    warmup, one, two = (seen.body for seen in fake.of("/synthesize/stream"))
    size = sum(len(s["text"]) for s in one["snippets"])
    assert size / bench.CHARS_PER_TOKEN == pytest.approx(4000, rel=0.1)
    assert sum(len(s["text"]) for s in warmup["snippets"]) < size / 5
    assert one["snippets"][0]["text"] != two["snippets"][0]["text"]


def test_the_fusion_requests_fit_the_wire_contract() -> None:
    """Catches a snippet or a turn that the real service would refuse with a 422."""
    schema = pytest.importorskip("polder_fusion.schema")
    request = schema.FusionRequest(question="Q?", snippets=bench.fusion_snippets(12000, "Tag."))
    assert len(request.snippets) == bench.FUSION_SNIPPETS
    turns = bench.rewrite_turns("0a1b", 50)
    for timeout_ms in (bench.MIN_REWRITE_TIMEOUT_MS, bench.MAX_REWRITE_TIMEOUT_MS):
        schema.RewriteRequest(question=bench.REWRITE_QUESTION, turns=turns, timeoutMs=timeout_ms)


def test_fusion_parallel_keeps_a_failed_answer_and_marks_a_cut_one(
    start_fusion: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = start_fusion(fail_from=2, finish="length")
    code, out, err = run_fusion(capsys, fake.url, "--parallel", "2")
    assert code == 1
    assert "Traceback" not in err
    assert "failed: /synthesize/stream: The model is not reachable." in out
    results = _mode_block(out, "fusion_parallel")["results"]
    assert sorted(r["status"] for r in results) == ["cut short", "failed"]


def test_fusion_without_its_inference_server_exits_3(
    start_fusion: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = start_fusion(status="degraded")
    code, _out, err = run_fusion(capsys, fake.url, "--parallel", "2")
    assert code == 3
    assert "its inference server does not answer" in err
    assert not fake.of("/synthesize/stream")


def test_rewrite_counts_outcomes_and_takes_percentiles_of_the_waits(
    start_fusion: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a timeout that ends the run or a busy answer that shortens the wait."""
    fake = start_fusion(rewrites=[200, 504, 503, 429], rewrite_delay_s=0.02)
    code, out, _err = run_fusion(
        capsys, fake.url, "--rewrite", "--repeats", "6", "--rewrite-timeout-ms", "2000"
    )
    assert code == 0, out
    block = _mode_block(out, "fusion_rewrite")
    assert block["requests"] == 6
    assert (block["rewritten"], block["timeouts"], block["busy"], block["failed"]) == (3, 1, 2, 0)
    assert 0.02 <= block["wait_p50_s"] <= block["wait_p95_s"]
    warmup, *measured = (seen.body for seen in fake.of("/rewrite"))
    assert warmup["timeoutMs"] == bench.MAX_REWRITE_TIMEOUT_MS
    assert {body["timeoutMs"] for body in measured} == {2000}
    assert all(len(body["turns"]) == 2 for body in measured)
    assert measured[0]["turns"] != measured[1]["turns"]


def test_a_rewrite_after_the_timeout_counts_as_a_timeout(
    start_fusion: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The gateway has stopped waiting by then and searches the question as typed."""
    fake = start_fusion(rewrites=[200, 503], rewrite_delay_s=0.15)
    _code, out, _err = run_fusion(
        capsys, fake.url, "--rewrite", "--repeats", "2", "--rewrite-timeout-ms", "100"
    )
    block = _mode_block(out, "fusion_rewrite")
    assert (block["rewritten"], block["timeouts"], block["busy"]) == (0, 1, 1)
    assert block["wait_p95_s"] >= 0.15


def test_rewrite_defaults_and_failures(
    start_fusion: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = start_fusion(rewrites=[502], query=None)
    code, out, _err = run_fusion(capsys, fake.url, "--rewrite")
    assert code == 1
    block = _mode_block(out, "fusion_rewrite")
    assert block["requests"] == bench.DEFAULT_REWRITE_REPEATS
    assert block["timeout_ms"] == bench.DEFAULT_REWRITE_TIMEOUT_MS
    assert (block["failed"], block["no_query"], block["rewritten"]) == (1, 19, 0)

    busy = start_fusion(rewrites=[503, 503])
    code, out, _err = run_fusion(capsys, busy.url, "--rewrite", "--repeats", "2")
    assert code == 1  # nothing was measured
    assert _mode_block(out, "fusion_rewrite")["wait_p95_s"] is None


@pytest.mark.parametrize(
    ("waits", "counts", "errors", "verdict"),
    [
        ((0.4,) * 19 + (3.0,), (19, 1, 0), (), "PASS: the p95 wait of 0.40 s is at most 1 s"),
        ((0.4,) * 18 + (1.2,) * 2, (18, 2, 0), (), "FAIL: the p95 wait of 1.20 s is above 1 s"),
        ((0.4,) * 20, (0, 0, 0), (), "FAIL: not one question was rewritten in time"),
        # An empty answer is fast too, and a few requests have no p95.
        ((0.4,) * 20, (9, 0, 0), (), "FAIL: only 9 of 20 questions were rewritten"),
        ((0.4,) * 20, (10, 0, 0), (), "PASS: "),
        ((0.4,) * 19, (19, 0, 0), (), "NONE: 19 requests are too few for a p95"),
        ((0.4,) * 19, (19, 0, 1), (), "NONE: a request failed or fusion was busy"),
        ((0.4,) * 19, (19, 0, 0), ("HTTP 502",), "NONE: a request failed or fusion was busy"),
        ((), (0, 0, 0), (), "NONE: a request failed or fusion was busy"),
    ],
)
def test_the_rewrite_verdict_follows_the_p95_wait(
    waits: tuple[float, ...],
    counts: tuple[int, int, int],
    errors: tuple[str, ...],
    verdict: str,
) -> None:
    """Catches a pass on the median, or on a run in which nothing was rewritten (#433)."""
    rewritten, timeouts, busy = counts
    result = bench.RewriteResult(1000, 20, rewritten, 0, timeouts, busy, errors, waits)
    assert bench.rewrite_verdict(result, 1.0).startswith(verdict)


def test_the_rewrite_limit_is_an_option(
    start_fusion: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = start_fusion(rewrite_delay_s=0.02)
    options = ("--rewrite", "--repeats", "20", "--rewrite-timeout-ms", "5000")
    assert "  verdict: PASS: " in run_fusion(capsys, fake.url, *options)[1]
    code, out, _err = run_fusion(capsys, fake.url, *options, "--max-wait-s", "0.01")
    assert "  verdict: FAIL: the p95 wait" in out
    assert code == 0  # a verdict is a result, not a failure of the tool


# --- --json and --compare (#512, #529) ---------------------------------------------------------


def _saved(mode: str, label: str, times: dict[str, float]) -> Any:
    return bench.SavedRun(mode, label, {"size": 4000}, times, "2026-12-28T20:00+01:00")


def _parallel(longest: float, last: float, average: float) -> dict[str, float]:
    return {
        bench.LONGEST_WAIT: longest,
        bench.LAST_ANSWER: last,
        bench.AVERAGE_ANSWER: average,
    }


@pytest.mark.parametrize(
    ("before", "now", "verdict"),
    [
        # The waits of #464: the second answer starts far sooner, and all end sooner.
        ((41.3, 66.0, 49.5), (16.8, 51.7, 51.2), "BETTER: two "),
        # Sooner started, but an answer takes much longer on average.
        ((41.3, 66.0, 49.5), (16.8, 64.0, 62.0), "NOT BETTER: two takes longer than one"),
        ((41.3, 66.0, 49.5), (40.0, 65.0, 49.0), "NOT BETTER: two makes no difference"),
    ],
)
def test_two_answers_at_once_must_shorten_the_wait_and_nothing_else_longer(
    before: tuple[float, float, float], now: tuple[float, float, float], verdict: str
) -> None:
    mode = bench.MODE_FUSION_PARALLEL
    lines = bench.format_comparison(
        _saved(mode, "two", _parallel(*now)), _saved(mode, "one", _parallel(*before)), 0.1
    )
    assert lines[-1].startswith(f"  verdict: {verdict}")
    assert "41.30 s -> " in lines[1]
    assert all(line.isascii() for line in lines)


@pytest.mark.parametrize(
    ("before", "now", "verdict"),
    [
        (2.0, 2.1, "AS FAST: ram-0 "),
        (2.0, 1.0, "AS FAST: ram-0 "),
        (2.0, 2.3, "NOT BETTER: ram-0 takes longer"),
        (0.15, 0.24, "AS FAST: ram-0 "),  # 60%, but within what a clock can tell apart
    ],
)
def test_less_cache_only_has_to_be_as_fast(before: float, now: float, verdict: str) -> None:
    mode = bench.MODE_ALTERNATE
    lines = bench.format_comparison(
        _saved(mode, "ram-0", {bench.LATER_TURN: now}),
        _saved(mode, "ram-1024", {bench.LATER_TURN: before}),
        0.1,
    )
    assert lines[-1].startswith(f"  verdict: {verdict}")


def test_parallel_times_are_medians_over_the_rounds() -> None:
    rounds = [[(1.0, 4.0), (5.0, 8.0)], [(1.0, 5.0), (7.0, 9.0)], [(30.0, 40.0), (1.0, 90.0)]]
    assert bench.parallel_times(rounds) == _parallel(7.0, 9.0, 7.0)


def _behind_fusion(monkeypatch: pytest.MonkeyPatch, llama: Any) -> None:
    """Let the tool find ``llama`` as the local inference server."""
    monkeypatch.setattr(bench, "default_url", lambda *_args: llama.url)


def test_a_stored_fusion_run_is_compared_and_must_match(
    start_fusion: Any,
    start_fake: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Catches rounds that do not run, and a comparison of two different measurements."""
    _behind_fusion(monkeypatch, start_fake())
    stored = tmp_path / "one.json"
    fake = start_fusion(hold_s=0.4)
    options = ("--parallel", "2", "--sizes", "4000", "--repeats", "2")
    code, out, _err = run_fusion(
        capsys, fake.url, *options, "--label", "one", "--json", str(stored)
    )
    assert code == 0, out
    assert "verdict" not in out
    assert len(fake.of("/synthesize/stream")) == 1 + 2 * 2
    block = _mode_block(out, "fusion_parallel")
    assert (block["concurrent"], block["rounds"], len(block["results"])) == (2, 2, 4)

    faster = start_fusion()
    code, out, _err = run_fusion(
        capsys, faster.url, *options, "--label", "two", "--compare", str(stored)
    )
    assert code == 0, out
    assert "  verdict: BETTER: two has a shorter longest wait than one" in out
    assert _mode_block(out, "fusion_parallel")["variant"] == "two"  # the block still parses

    before = len(faster.seen)
    other = ("--parallel", "2", "--sizes", "2000", "--repeats", "2")
    code, _out, err = run_fusion(capsys, faster.url, *other, "--compare", str(stored))
    assert code == 2
    assert "that run had another size" in err
    assert len(faster.seen) == before


def test_a_fusion_run_is_compared_on_the_same_model_and_profile_only(
    start_fusion: Any,
    start_fake: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Catches a verdict on two slots that is really one on another model (#529)."""
    stored = tmp_path / "one.json"
    fusion = start_fusion()
    options = ("--parallel", "2", "--profile")
    _behind_fusion(monkeypatch, start_fake())
    code, out, _err = run_fusion(capsys, fusion.url, *options, "big", "--json", str(stored))
    assert code == 0, out
    settings = json.loads(stored.read_text(encoding="utf-8"))["settings"]
    assert (settings["profile"], settings["model"]) == ("big", "Example-4B-Q4_K_M.gguf")

    asked = len(fusion.seen)
    code, _out, err = run_fusion(capsys, fusion.url, *options, "small", "--compare", str(stored))
    assert (code, "that run had another profile" in err) == (2, True), err
    _behind_fusion(monkeypatch, start_fake(model_path="/srv/example/models/Other-35B.gguf"))
    code, _out, err = run_fusion(capsys, fusion.url, *options, "big", "--compare", str(stored))
    assert (code, "that run had another model" in err) == (2, True), err
    _behind_fusion(monkeypatch, start_fake(props_status=404))
    code, _out, err = run_fusion(capsys, fusion.url, *options, "big", "--json", str(stored))
    assert (code, "need the name of the model" in err) == (2, True), err
    assert len(fusion.seen) == asked  # refused before anything is measured


def test_alternate_is_compared_on_the_same_model_only(
    start_fake: Any, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    stored = tmp_path / "ram.json"
    options = ("--alternate", "--sizes", "200,600", "--repeats", "2")
    fake = start_fake()
    code, _out, _err = run(capsys, fake.url, *options, "--label", "ram", "--json", str(stored))
    assert code == 0
    code, out, _err = run(capsys, fake.url, *options, "--label", "none", "--compare", str(stored))
    assert code == 0
    assert "  verdict: AS FAST: none costs no time against ram" in out

    other = start_fake(model_path="/srv/example/models/Other-35B.gguf")
    code, _out, err = run(capsys, other.url, *options, "--compare", str(stored))
    assert code == 2
    assert "that run had another model" in err
    code, _out, err = run(capsys, fake.url, "--parallel", "2", *ONE_ROUND, "--compare", str(stored))
    assert code == 2
    assert "of another mode (alternate)" in err


@pytest.mark.parametrize(
    "text", ["{", "[]", '{"format": 9}', '{"format": 1, "settings": {}, "times": {"a": NaN}}']
)
def test_an_unusable_file_to_compare_with_is_a_usage_error(
    text: str, start_fusion: Any, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "x.json"
    path.write_text(text, encoding="utf-8")
    fake = start_fusion()
    code, _out, err = run_fusion(capsys, fake.url, "--parallel", "2", "--compare", str(path))
    assert code == 2
    assert "error: --compare: " in err
    assert not fake.seen


def test_rewrite_percentiles_are_nearest_rank() -> None:
    waits = tuple(float(n) for n in range(20, 0, -1))
    result = bench.RewriteResult(1000, 20, 20, 0, 0, 0, (), waits)
    assert (result.wait(0.5), result.wait(0.95)) == (10.0, 19.0)


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--rewrite"], "add --fusion-url"),
        (["--fusion-url", "http://127.0.0.1:9"], "--fusion-url needs"),
        (["--fusion-url", "http://127.0.0.1:9", "--prefix-reuse"], "--fusion-url needs"),
        (
            ["--fusion-url", "http://127.0.0.1:9", "--url", "http://127.0.0.1:8", "--rewrite"],
            "--url names the inference server",
        ),
        (["--rewrite-timeout-ms", "500"], "belongs to --rewrite"),
        (["--alternate", "--repeats", "1"], "--alternate needs --repeats 2"),
        (["--max-wait-s", "1"], "--max-wait-s belongs to --rewrite"),
        (["--parallel", "2", "--conversations", "3"], "--conversations belongs to --alternate"),
        (["--json", "x.json"], "--json and --compare need"),
        (["--prefix-reuse", "--compare", "x.json"], "--json and --compare need"),
        (["--parallel", "2", "--json", "no/such/folder/x.json"], "the folder of the file"),
        (["--fusion-url", "http://192.0.2.10:8001", "--rewrite"], "not a loopback address"),
        (["--fusion-url", "ftp://127.0.0.1", "--rewrite"], "--fusion-url must look like"),
    ],
)
def test_options_that_do_not_go_together_exit_2(
    options: list[str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert bench.main(options) == 2
    assert message in capsys.readouterr().err


def test_prefix_reuse_sends_the_same_system_prompt_twice_with_cache_on(
    start_fake: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """Catches a cold and a warm question that differ in the system prompt, or cache off."""

    def warm_reuses(index: int, doc: dict[str, Any]) -> dict[str, Any]:
        if index >= 1 and index % 2 == 0:  # every second measured request is the warm one
            doc["timings"]["cache_n"] = 150
            doc["timings"]["prompt_ms"] = 10.0
        return doc

    fake = start_fake(body_hook=warm_reuses)
    code, out, _err = run(
        capsys, fake.url, "--prefix-reuse", "--sizes", "200", "--repeats", "2", "--label", "base"
    )

    assert code == 0, out
    measured = fake.chats()[1:]
    assert len(measured) == 4
    for cold, warm in zip(measured[::2], measured[1::2], strict=True):
        assert cold.body["cache_prompt"] is True
        assert warm.body["cache_prompt"] is True
        assert cold.body["messages"][0] == warm.body["messages"][0]
        assert cold.body["messages"][1] != warm.body["messages"][1]
    assert measured[0].body["messages"][0] != measured[2].body["messages"][0]
    document = yaml.safe_load("measured:\n" + out[out.index("  inference_prefix_reuse:") :])
    block = document["measured"]["inference_prefix_reuse"]
    assert block["variant"] == "base"
    assert block["warm_cached_tokens"] == 150
    assert block["warm_time_to_first_token_s"] < block["cold_time_to_first_token_s"]


def test_label_lands_in_the_block(start_fake: Any, capsys: pytest.CaptureFixture[str]) -> None:
    """Catches a variant run (#468) whose block cannot be told apart from the baseline."""
    fake = start_fake()
    code, out, _err = run(capsys, fake.url, "--label", "spec-ngram-mod")

    assert code == 0, out
    assert parsed_block(out)["variant"] == "spec-ngram-mod"


@pytest.mark.parametrize(
    "options",
    [
        ["--parallel", "1"],
        ["--parallel", "17"],
        ["--parallel", "2", "--prefix-reuse"],
        ["--parallel", "2", "--alternate"],
        ["--rewrite", "--parallel", "2"],
        ["--rewrite-timeout-ms", "99"],
        ["--parallel", "2", "--margin", "1"],
        ["--rewrite", "--max-wait-s", "0"],
        ["--label", "has space"],
        ["--label", "-x"],
    ],
)
def test_mode_options_are_validated(options: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        bench.build_parser().parse_args(options)
    assert exc.value.code == 2
