"""The setup wizard's "Test this computer" job (#313): config, recommendation, server lifecycle.

Offline: a fake llama-server (a small Python HTTP server on 127.0.0.1, written by the test)
answers /health, /props, /tokenize and /v1/chat/completions with fixed timings. No model is read.

    uv run pytest tools/tests/test_setup_bench.py -q
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import setup_bench
import setup_jobs
from polder_sdk.hardware import CpuInfo, GpuInfo, HardwareReport, MemoryInfo
from polder_sdk.profile import STATE_KEY, Profile, load_profile, record_benchmark
from setup_jobs import JobContext, JobError

TOOLS = Path(__file__).resolve().parent.parent
PROFILES = TOOLS.parent / "profiles"
PY = ("/usr/bin/python3",)
GIB = 1024**3

CONFIG = setup_bench.BenchConfig(
    prompt_tokens=400,
    output_tokens=16,
    timeout_s=60.0,
    slow_ttft_s=20.0,
    slow_generation_tok_s=8.0,
    fast_ttft_s=4.0,
    fast_generation_tok_s=40.0,
)

FAKE_SERVER = r"""
import json, os, socketserver, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

args = sys.argv[1:]
host = args[args.index("--host") + 1]
port = int(args[args.index("--port") + 1])
mode = args[args.index("--mode") + 1] if "--mode" in args else "ok"
key = os.environ.get("LLAMA_API_KEY", "")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body):
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _authorized(self):
        return not key or self.headers.get("Authorization") == f"Bearer {key}"

    def do_GET(self):
        if not self._authorized():
            return self._send(401, {"error": "no key"})
        if self.path == "/health":
            if mode == "loading":
                return self._send(503, {"error": {"message": "Loading model"}})
            return self._send(200, {"status": "ok"})
        if self.path == "/props":
            return self._send(200, {"model_path": "models/fake-model.gguf",
                                    "default_generation_settings": {"n_ctx": 8192}})
        self._send(404, {})

    def do_POST(self):
        if not self._authorized():
            return self._send(401, {"error": "no key"})
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/tokenize":
            return self._send(200, {"tokens": [0] * len(body["content"].split())})
        if self.path == "/v1/chat/completions":
            if mode == "fail":
                return self._send(500, {"error": {"message": "boom"}})
            words = sum(len(m["content"].split()) for m in body["messages"])
            return self._send(200, {"timings": {
                "prompt_n": words, "prompt_ms": 2000.0, "prompt_per_second": words / 2.0,
                "predicted_n": body["max_tokens"], "predicted_per_token_ms": 50.0,
                "predicted_per_second": 20.0, "cache_n": 0}})
        self._send(404, {})


class Server(HTTPServer):
    # On Windows SO_REUSEADDR lets a second socket bind a port that is already in use.
    allow_reuse_address = False

    def server_bind(self):
        # HTTPServer looks the host name up here, which takes tens of seconds on macOS runners.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


Server((host, port), Handler).serve_forever()
"""


@pytest.fixture(scope="module")
def bench() -> Any:
    spec = importlib.util.spec_from_file_location("bench_inference_t", TOOLS / "bench-inference.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bench_inference_t"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake(tmp_path: Path) -> Path:
    script = tmp_path / "fake_llama_server.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    return script


class Recorder:
    """``subprocess.Popen`` that remembers what it started."""

    def __init__(self) -> None:
        self.procs: list[subprocess.Popen[bytes]] = []

    def __call__(self, *args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        proc: subprocess.Popen[bytes] = subprocess.Popen(*args, **kwargs)
        self.procs.append(proc)
        return proc


def _command(fake: Path, *extra: str, host: str = "127.0.0.1") -> list[str]:
    port = setup_bench.free_port()
    return [sys.executable, str(fake), "--host", host, "--port", str(port), *extra]


# --- config and recommendation -------------------------------------------------------------------


def test_the_shipped_config_is_valid():
    config = setup_bench.load_bench_config(TOOLS.parent)
    assert config.timeout_s <= 300
    assert config.fast_ttft_s <= config.slow_ttft_s


@pytest.mark.parametrize(
    "change",
    [{"timeout_s": 5000}, {"prompt_tokens": True}, {"extra": 1}, {"fast_ttft_s": 30}],
)
def test_a_bad_config_is_refused(change):
    raw: dict[str, Any] = {
        "prompt_tokens": 4000,
        "output_tokens": 64,
        "timeout_s": 240,
        "slow_ttft_s": 20,
        "slow_generation_tok_s": 8,
        "fast_ttft_s": 4,
        "fast_generation_tok_s": 40,
        **change,
    }
    with pytest.raises(ValueError, match=r"setup_jobs\.benchmark"):
        setup_bench.parse_bench_config(raw)


LADDER = ["small", "medium", "large"]


@pytest.mark.parametrize(
    ("ttft", "gen", "current", "expected"),
    [
        (30.0, 50.0, "medium", ("slow", "smaller", "small")),
        (5.0, 5.0, "medium", ("slow", "smaller", "small")),
        (30.0, 50.0, "small", ("slow", "keep", "small")),
        (2.0, 60.0, "medium", ("fast", "larger", "large")),
        (2.0, 60.0, "large", ("fast", "keep", "large")),
        (8.0, 30.0, "medium", ("ok", "keep", "medium")),
    ],
)
def test_recommend(ttft, gen, current, expected):
    advice = setup_bench.recommend(ttft, gen, CONFIG, current, LADDER)
    assert (advice["speed"], advice["verdict"], advice["profile"]) == expected


# --- one profile per model, with the shipped profiles (#377) -------------------------------------


def _mac(memory_gb: int) -> HardwareReport:
    size = memory_gb * GIB
    return HardwareReport(
        os="macos",
        platform="Darwin",
        arch="arm64",
        cpu=CpuInfo(name="Apple M5 Pro", neon=True),
        memory=MemoryInfo(visible_bytes=size, installed_bytes=size),
        gpus=[
            GpuInfo(
                source="system_profiler",
                name="Apple M5 Pro",
                vendor="apple",
                shared_memory_bytes=size,
                unified_memory=True,
            )
        ],
    )


def _ryzen_ai_max() -> HardwareReport:
    """128 GB under Windows with 32 GB assigned to the iGPU."""
    return HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="AMD RYZEN AI MAX+ 395 w/ Radeon 8060S"),
        memory=MemoryInfo(visible_bytes=95 * GIB, installed_bytes=128 * GIB),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="AMD Radeon(TM) 8060S Graphics",
                vendor="amd",
                vendor_id="0x1002",
                dedicated_memory_bytes=32 * GIB,
                shared_memory_bytes=47 * GIB,
            )
        ],
    )


def _pc(memory_gb: float) -> HardwareReport:
    """A Windows PC with an AMD iGPU and no profile of its own besides the CPU classes (#429)."""
    size = int(memory_gb * GIB)
    return HardwareReport(
        os="windows",
        platform="Windows",
        arch="x86_64",
        cpu=CpuInfo(name="AMD Ryzen 7 8845HS w/ Radeon 780M Graphics"),
        memory=MemoryInfo(visible_bytes=size, installed_bytes=size),
        gpus=[
            GpuInfo(
                source="dxgi",
                name="AMD Radeon(TM) 780M Graphics",
                vendor="amd",
                vendor_id="0x1002",
                dedicated_memory_bytes=GIB // 2,
                shared_memory_bytes=size // 2,
            )
        ],
    )


FAST = (0.5, 500.0)
SLOW = (500.0, 0.5)


@pytest.mark.parametrize(
    ("report", "current", "speed", "expected"),
    [
        (_mac(64), "apple-silicon-16gb", FAST, ("larger", "apple-silicon-32gb")),
        (_mac(64), "apple-silicon-16gb", SLOW, ("keep", "apple-silicon-16gb")),
        (_mac(64), "cpu-16gb", FAST, ("larger", "apple-silicon-32gb")),
        (_mac(64), "apple-silicon-32gb", SLOW, ("smaller", "apple-silicon-16gb")),
        (_mac(64), "apple-silicon-32gb", FAST, ("larger", "apple-silicon-64gb")),
        (_mac(64), "apple-silicon-48gb", FAST, ("keep", "apple-silicon-48gb")),
        (_mac(64), "apple-silicon-48gb", SLOW, ("smaller", "apple-silicon-32gb")),
        (_mac(64), "apple-silicon-64gb", SLOW, ("smaller", "apple-silicon-32gb")),
        (_mac(48), "apple-silicon-32gb", FAST, ("larger", "apple-silicon-48gb")),
        (_mac(32), "apple-silicon-32gb", SLOW, ("smaller", "apple-silicon-16gb")),
        (_mac(16), "apple-silicon-16gb", FAST, ("keep", "apple-silicon-16gb")),
        # CPU-only computers (#429): a slow answer steps down one class at a time, and the
        # smallest class, cpu-16gb, is where the wizard ends up.
        (_pc(64), "cpu-48gb", SLOW, ("smaller", "cpu-32gb")),
        (_pc(64), "cpu-32gb", SLOW, ("smaller", "cpu-16gb")),
        (_pc(64), "cpu-16gb", SLOW, ("keep", "cpu-16gb")),
        (_pc(64), "cpu-16gb", FAST, ("larger", "cpu-32gb")),
        (_pc(64), "cpu-32gb", FAST, ("larger", "cpu-48gb")),
        (_pc(64), "cpu-48gb", FAST, ("keep", "cpu-48gb")),
        (_pc(32), "cpu-32gb", SLOW, ("smaller", "cpu-16gb")),
        (_pc(32), "cpu-32gb", FAST, ("keep", "cpu-32gb")),
        (_pc(16), "cpu-16gb", FAST, ("keep", "cpu-16gb")),
        # A Ryzen AI Max also runs the CPU classes, which the ladder lists by memory floor. A
        # profile that excludes the Ryzen AI Max (a negative rule) would keep them out; the
        # match rules cannot say it yet. cpu-48gb runs the same model as amd-unified-64gb, so it
        # is never the smaller choice.
        (_ryzen_ai_max(), "amd-unified-64gb", SLOW, ("smaller", "cpu-32gb")),
        (_ryzen_ai_max(), "amd-unified-64gb", FAST, ("keep", "amd-unified-64gb")),
        (_ryzen_ai_max(), "cpu-16gb", FAST, ("larger", "cpu-32gb")),
    ],
)
def test_the_job_never_advises_a_profile_with_the_same_model(
    tmp_path, monkeypatch, capsys, report, current, speed, expected
):
    """The whole job step, so the candidates are the ones real hardware facts give."""
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(PROFILES))
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("polder_sdk.hardware.detect_hardware", lambda: report)
    monkeypatch.setattr(setup_jobs, "installed_models_present", lambda tools, profile: True)
    stub = SimpleNamespace(BenchError=RuntimeError, default_url=lambda tools, profile: None)
    monkeypatch.setattr(setup_jobs, "_load_tool", lambda *args: stub)
    target = SimpleNamespace(model_file=Path("fake.gguf"), command=[], env={}, key_env="KEY")
    monkeypatch.setattr(setup_bench, "inference_spec", lambda root, profile: {})
    monkeypatch.setattr(setup_bench, "build_target", lambda *args: target)
    ttft, gen = speed
    measured = setup_bench.Measured(
        prompt_tokens=4000, prompt_tok_s=100.0, generation_tok_s=gen, ttft_s=ttft
    )
    monkeypatch.setattr(setup_bench, "run_benchmark", lambda **kwargs: (measured, "started"))

    assert setup_jobs._step_benchmark(TOOLS.parent, current) == 0

    result = json.loads(capsys.readouterr().out.splitlines()[-1])["result"]
    assert (result["verdict"], result["recommended_profile"]) == expected


def test_a_profile_without_an_inference_model_is_never_merged():
    profiles = [
        load_profile("cpu-16gb", directory=PROFILES),
        Profile(id="bare-a", role="serving"),
        Profile(id="bare-b", role="serving", runtime={"inference": {"ctx_size": 8192}}),
    ]
    ladder = setup_bench.profile_ladder(profiles, ["cpu-16gb", "bare-a", "bare-b"], "cpu-16gb")
    assert sorted(ladder) == ["bare-a", "bare-b", "cpu-16gb"]


# --- the server lifecycle ------------------------------------------------------------------------


def test_a_started_server_is_measured_and_stopped(bench, fake):
    popen = Recorder()
    phases: list[str] = []
    measured, source = setup_bench.run_benchmark(
        bench=bench,
        config=CONFIG,
        profile_id="small",
        command=_command(fake),
        model_name="fake-model.gguf",
        running_url=None,
        progress=phases.append,
        popen=popen,
    )
    assert source == "started"
    assert phases == ["loading", "measuring"]
    assert measured.generation_tok_s == 20.0
    assert measured.ttft_s == pytest.approx(2.05)
    assert measured.prompt_tokens > 300
    (proc,) = popen.procs
    assert proc.poll() is not None, "the server must be stopped after the test"


def test_a_failing_server_is_stopped_too(bench, fake):
    popen = Recorder()
    with pytest.raises(bench.BenchError):
        setup_bench.run_benchmark(
            bench=bench,
            config=CONFIG,
            profile_id="small",
            command=_command(fake, "--mode", "fail"),
            model_name="fake-model.gguf",
            running_url=None,
            progress=lambda phase: None,
            popen=popen,
        )
    (proc,) = popen.procs
    assert proc.poll() is not None


def test_a_server_that_never_gets_ready_is_stopped(bench, tmp_path, monkeypatch):
    sleeper = tmp_path / "sleeper.py"
    sleeper.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    popen = Recorder()
    monkeypatch.setattr(setup_bench, "HEALTH_POLL_S", 0.05)
    quick = setup_bench.BenchConfig(**{**CONFIG.__dict__, "timeout_s": 1.0})
    with pytest.raises(setup_bench.BenchStepError, match="did not get ready") as raised:
        setup_bench.run_benchmark(
            bench=bench,
            config=quick,
            profile_id="small",
            command=_command(sleeper),
            model_name="fake-model.gguf",
            running_url=None,
            progress=lambda phase: None,
            popen=popen,
        )
    assert raised.value.code == "benchmark_server_not_ready"
    (proc,) = popen.procs
    assert proc.poll() is not None


def test_a_running_server_with_the_model_is_measured_instead(bench, fake, monkeypatch):
    monkeypatch.delenv("POLDER_LLAMA_API_KEY", raising=False)
    monkeypatch.setenv("POLDER_DATA_DIR", str(fake.parent / "data"))
    command = _command(fake)
    env = {k: v for k, v in os.environ.items() if k != "LLAMA_API_KEY"}
    running = subprocess.Popen(command, env=env)
    try:
        url = f"http://127.0.0.1:{command[command.index('--port') + 1]}"
        setup_bench.wait_ready(bench, bench.LlamaServer(url, 10.0), time.monotonic() + 10)
        popen = Recorder()
        measured, source = setup_bench.run_benchmark(
            bench=bench,
            config=CONFIG,
            profile_id="small",
            command=None,
            model_name="fake-model.gguf",
            running_url=url,
            progress=lambda phase: None,
            popen=popen,
        )
        assert source == "running"
        assert popen.procs == []
        assert measured.generation_tok_s == 20.0
        with pytest.raises(setup_bench.BenchStepError, match="another model") as raised:
            setup_bench.run_benchmark(
                bench=bench,
                config=CONFIG,
                profile_id="large",
                command=_command(fake),
                model_name="other-model.gguf",
                running_url=url,
                progress=lambda phase: None,
                popen=popen,
            )
        assert raised.value.code == "benchmark_other_model_running"
        assert popen.procs == []
    finally:
        running.kill()
        running.wait(10)


def _wait_listening(url: str) -> None:
    deadline = time.monotonic() + 10
    while not setup_bench.port_in_use(url):
        assert time.monotonic() < deadline, "the fake server did not start"
        time.sleep(0.05)


@pytest.mark.parametrize(
    ("extra", "env_key"),
    [(("--mode", "loading"), None), ((), "a-key-this-test-does-not-send")],
    ids=["503-loading", "401-other-key"],
)
def test_an_unchecked_server_on_the_inference_port_blocks_a_second_model(
    bench, fake, monkeypatch, extra, env_key
):
    monkeypatch.delenv("POLDER_LLAMA_API_KEY", raising=False)
    monkeypatch.setenv("POLDER_DATA_DIR", str(fake.parent / "data"))
    command = _command(fake, *extra)
    env = {k: v for k, v in os.environ.items() if k != "LLAMA_API_KEY"}
    if env_key:
        env["LLAMA_API_KEY"] = env_key
    running = subprocess.Popen(command, env=env)
    try:
        url = f"http://127.0.0.1:{command[command.index('--port') + 1]}"
        _wait_listening(url)
        popen = Recorder()
        with pytest.raises(setup_bench.BenchStepError, match="could not be checked") as raised:
            setup_bench.run_benchmark(
                bench=bench,
                config=CONFIG,
                profile_id="small",
                command=_command(fake),
                model_name="fake-model.gguf",
                running_url=url,
                progress=lambda phase: None,
                popen=popen,
            )
        assert raised.value.code == "benchmark_port_answers"
        assert popen.procs == [], "no second model may start next to an unchecked server"
    finally:
        running.kill()
        running.wait(10)


def test_a_free_inference_port_lets_the_test_start_its_own_server(bench, fake):
    popen = Recorder()
    free = f"http://127.0.0.1:{setup_bench.free_port()}"
    _measured, source = setup_bench.run_benchmark(
        bench=bench,
        config=CONFIG,
        profile_id="small",
        command=_command(fake),
        model_name="fake-model.gguf",
        running_url=free,
        progress=lambda phase: None,
        server_env={"HF_HUB_OFFLINE": "1"},
        key_env="LLAMA_API_KEY",
        popen=popen,
    )
    assert source == "started"
    (proc,) = popen.procs
    assert proc.poll() is not None


def test_a_started_server_ignores_inherited_llama_arg_variables(
    bench, fake, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("LLAMA_ARG_CACHE_DISK", "1")
    monkeypatch.setenv("llama_arg_tools", "all")
    seen: list[dict[str, str]] = []
    recorder = Recorder()

    def popen(*args: Any, **kwargs: Any) -> subprocess.Popen[bytes]:
        seen.append(dict(kwargs["env"]))
        return recorder(*args, **kwargs)

    setup_bench.run_benchmark(
        bench=bench,
        config=CONFIG,
        profile_id="small",
        command=_command(fake),
        model_name="fake-model.gguf",
        running_url=None,
        progress=lambda phase: None,
        server_env={"LLAMA_ARG_THREADS": "4"},
        key_env="LLAMA_API_KEY",
        popen=popen,
    )

    (env,) = seen
    assert env["LLAMA_ARG_THREADS"] == "4"
    assert "LLAMA_ARG_CACHE_DISK" not in env
    assert "llama_arg_tools" not in env


def test_a_server_that_exits_while_loading_fails_at_once(bench, tmp_path):
    quitter = tmp_path / "quitter.py"
    quitter.write_text("raise SystemExit(3)\n", encoding="utf-8")
    popen = Recorder()
    started = time.monotonic()
    with pytest.raises(setup_bench.BenchStepError, match="exit code 3") as raised:
        setup_bench.run_benchmark(
            bench=bench,
            config=CONFIG,
            profile_id="small",
            command=_command(quitter),
            model_name="fake-model.gguf",
            running_url=None,
            progress=lambda phase: None,
            popen=popen,
        )
    assert raised.value.code == "benchmark_server_exited"
    assert raised.value.params == {"exit_code": 3}
    assert time.monotonic() - started < 15, "it must not wait for the time limit"


@contextlib.contextmanager
def _hold_port() -> Iterator[int]:
    """A loopback port that is taken, so a server cannot bind it.

    Whoever connects is accepted and dropped at once, so a health check fails fast instead of
    waiting for an answer that never comes.
    """
    squatter = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)  # Windows only
    if exclusive is not None:
        squatter.setsockopt(socket.SOL_SOCKET, exclusive, 1)
    squatter.bind(("127.0.0.1", 0))
    squatter.listen()
    squatter.settimeout(0.05)
    stop = threading.Event()

    def drop_connections() -> None:
        while not stop.is_set():
            try:
                conn, _addr = squatter.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            conn.close()

    thread = threading.Thread(target=drop_connections, daemon=True)
    thread.start()
    try:
        yield int(squatter.getsockname()[1])
    finally:
        stop.set()
        thread.join(timeout=2)
        squatter.close()


def _on_port(command: list[str], port: int) -> list[str]:
    return setup_bench._with_port(command, port)


def test_a_server_that_lost_its_port_is_started_again_on_a_fresh_one(bench, fake):
    popen = Recorder()
    fresh = setup_bench.free_port()
    picks: list[int] = []

    def pick() -> int:
        picks.append(fresh)
        return fresh

    phases: list[str] = []
    with _hold_port() as taken:
        _measured, source = setup_bench.run_benchmark(
            bench=bench,
            config=CONFIG,
            profile_id="small",
            command=_on_port(_command(fake), taken),
            model_name="fake-model.gguf",
            running_url=None,
            progress=phases.append,
            popen=popen,
            pick_port=pick,
        )
    assert source == "started"
    assert picks == [fresh]
    assert phases == ["loading", "measuring"]
    assert len(popen.procs) == 2
    assert all(proc.poll() is not None for proc in popen.procs)


def test_a_lost_port_is_retried_a_bounded_number_of_times(bench, fake):
    popen = Recorder()
    picks: list[int] = []

    with _hold_port() as taken:

        def pick() -> int:
            picks.append(taken)
            return taken

        with pytest.raises(setup_bench.BenchStepError, match="taken by another program") as raised:
            setup_bench.run_benchmark(
                bench=bench,
                config=CONFIG,
                profile_id="small",
                command=_on_port(_command(fake), taken),
                model_name="fake-model.gguf",
                running_url=None,
                progress=lambda phase: None,
                popen=popen,
                pick_port=pick,
            )
        assert raised.value.code == "benchmark_port_taken"
    assert len(popen.procs) == setup_bench.START_ATTEMPTS
    assert len(picks) == setup_bench.START_ATTEMPTS - 1
    assert all(proc.poll() is not None for proc in popen.procs)


def test_a_server_that_exits_for_another_reason_is_not_started_again(bench, tmp_path):
    quitter = tmp_path / "quitter.py"
    quitter.write_text("raise SystemExit(3)\n", encoding="utf-8")
    popen = Recorder()

    def pick() -> int:
        raise AssertionError("no new port may be picked")

    with pytest.raises(setup_bench.BenchStepError, match="exit code 3") as raised:
        setup_bench.run_benchmark(
            bench=bench,
            config=CONFIG,
            profile_id="small",
            command=_command(quitter),
            model_name="fake-model.gguf",
            running_url=None,
            progress=lambda phase: None,
            popen=popen,
            pick_port=pick,
        )
    assert raised.value.code == "benchmark_server_exited"
    assert raised.value.params == {"exit_code": 3}
    assert len(popen.procs) == 1


@pytest.mark.parametrize("fails", ["create", "assign"])
def test_without_a_kill_on_close_job_the_server_is_stopped_and_the_test_refused(
    fake, monkeypatch, fails
):
    closed: list[int] = []
    if fails == "create":
        monkeypatch.setattr(
            setup_bench.win_supervision, "create_kill_on_close_job", lambda: (None, "denied")
        )
    else:
        monkeypatch.setattr(
            setup_bench.win_supervision, "create_kill_on_close_job", lambda: (42, "")
        )
        monkeypatch.setattr(
            setup_bench.win_supervision, "assign_pid_to_job", lambda handle, pid: (False, "denied")
        )
    monkeypatch.setattr(setup_bench.win_supervision, "close_handle", closed.append)
    popen = Recorder()
    with (
        pytest.raises(setup_bench.BenchStepError, match="denied") as raised,
        setup_bench.started_server(_command(fake), dict(os.environ), popen=popen, platform="win32"),
    ):
        pytest.fail("the test must not run without the job object")
    assert raised.value.code == "benchmark_server_not_tied"
    (proc,) = popen.procs
    assert proc.poll() is not None, "the server must be stopped"
    assert closed == ([42] if fails == "assign" else [])


def test_a_request_never_waits_past_the_deadline(bench):
    server = bench.LlamaServer("http://127.0.0.1:9", 60.0, deadline=time.monotonic() - 1)
    with pytest.raises(bench.BenchError, match="time limit"):
        server.health()


def test_a_server_not_on_loopback_is_never_started(fake):
    popen = Recorder()
    command = _command(fake, host="0.0.0.0")
    with (
        pytest.raises(setup_bench.BenchStepError, match=r"127\.0\.0\.1") as raised,
        setup_bench.started_server(command, {}, popen=popen),
    ):
        pass
    assert raised.value.code == "benchmark_not_loopback"
    assert popen.procs == []


# --- the job and state.json ----------------------------------------------------------------------


def _ctx(root: Path) -> JobContext:
    return JobContext(root=root, python=PY, profiles=lambda: ["small", "big-ingest"], role=_role)


def _role(profile: str) -> str:
    return "ingest" if profile == "big-ingest" else "serving"


def test_the_benchmark_job_is_planned_with_a_time_limit():
    plan = setup_jobs.plan_job("benchmark", {}, _ctx(TOOLS.parent))
    (step,) = plan.steps
    assert step.argv == (*PY, str(TOOLS / "setup_jobs.py"), "benchmark")
    config = setup_bench.load_bench_config(TOOLS.parent)
    assert step.timeout_s == config.timeout_s + setup_bench.RUNNER_GRACE_S
    assert "benchmark" not in setup_jobs.INSTALLING_KINDS
    assert "benchmark" in setup_jobs.SETUP_ONLY_KINDS
    plan = setup_jobs.plan_job("benchmark", {"profile": "small"}, _ctx(TOOLS.parent))
    assert plan.steps[0].argv[-2:] == ("--profile", "small")


@pytest.mark.parametrize("args", [{"profile": "big-ingest"}, {"profile": "x;y"}, {"other": 1}])
def test_the_benchmark_job_refuses_bad_arguments(args):
    with pytest.raises(JobError):
        setup_jobs.plan_job("benchmark", args, _ctx(TOOLS.parent))


def test_the_result_is_recorded_next_to_the_profile(tmp_path):
    path = tmp_path / "state.json"
    path.write_text(json.dumps({STATE_KEY: {"id": "small"}, "ports": {"x": 1}}), encoding="utf-8")
    record_benchmark(
        {"profile": "small", "ttft_s": 2.0, "verdict": "keep"},
        HardwareReport(os="linux", platform="Linux"),
        path=path,
    )
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document[STATE_KEY] == {"id": "small"}
    assert document["ports"] == {"x": 1}
    assert document["benchmark"]["verdict"] == "keep"
    assert document["benchmark"]["hardware_fingerprint"].startswith("sha256:")


# --- the codes the wizard says in the page language (#261) ---------------------------------------


def _step_with(monkeypatch, tmp_path, error):
    """The benchmark step with a run that raises ``error``; its stdout lines as JSON."""
    monkeypatch.setenv("POLDER_PROFILES_DIR", str(PROFILES))
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "data"))
    report = _mac(64)
    monkeypatch.setattr("polder_sdk.hardware.detect_hardware", lambda: report)
    monkeypatch.setattr(setup_jobs, "installed_models_present", lambda tools, profile: True)
    stub = SimpleNamespace(BenchError=ValueError, default_url=lambda tools, profile: None)
    monkeypatch.setattr(setup_jobs, "_load_tool", lambda *args: stub)
    target = SimpleNamespace(model_file=Path("fake.gguf"), command=[], env={}, key_env="KEY")
    monkeypatch.setattr(setup_bench, "inference_spec", lambda root, profile: {})
    monkeypatch.setattr(setup_bench, "build_target", lambda *args: target)

    def run(**kwargs):
        raise error

    monkeypatch.setattr(setup_bench, "run_benchmark", run)


def test_a_step_error_of_the_test_carries_its_code_and_values(tmp_path, monkeypatch, capsys):
    error = setup_bench.ServerExitedError("it stopped", "benchmark_server_exited", exit_code=3)
    _step_with(monkeypatch, tmp_path, error)

    assert setup_jobs._step_benchmark(TOOLS.parent, "apple-silicon-16gb") == 1

    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line == {
        "error": "it stopped",
        "code": "benchmark_server_exited",
        "params": {"exit_code": 3},
    }


def test_a_request_error_of_the_server_is_coded_with_its_message(tmp_path, monkeypatch, capsys):
    _step_with(monkeypatch, tmp_path, ValueError("/props: HTTP 500"))

    assert setup_jobs._step_benchmark(TOOLS.parent, "apple-silicon-16gb") == 1

    line = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert line["code"] == "benchmark_request_failed"
    assert line["params"] == {"detail": "/props: HTTP 500"}


def test_every_step_error_of_the_test_has_a_code():
    """A BenchStepError raised without a code would show in English on a Dutch page."""
    import ast

    tree = ast.parse(Path(setup_bench.__file__).read_text(encoding="utf-8"))
    raised = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") in ("BenchStepError", "ServerExitedError")
    ]
    assert len(raised) >= 10
    assert all(len(node.args) >= 2 for node in raised)
